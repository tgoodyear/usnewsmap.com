//! `usnm-ocrdash`: a read-only dashboard of the on-prem OCR pipeline's
//! local side (12 §12.2.5), for the LAN only. It reads the scan fetcher's
//! files, polls each worker's status, and takes the Proxmox hosts' stats,
//! and serves one HTML page and the same data as JSON. It never shows page
//! text: pages appear by doc_id, with counts, sizes, times and engine tags.

pub mod boinc_week;
pub mod diagrams;
pub mod feed;
pub mod fetch;
pub mod hosts;
pub mod html;
pub mod languages;
pub mod net;
pub mod nodes;
pub mod pipeline;
pub mod public;
pub mod queues;
pub mod sset;
pub mod tail;
pub mod throughput;
pub mod view;

use std::collections::BTreeMap;
use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::{Arc, Mutex};

use axum::body::Bytes;
use axum::extract::{ConnectInfo, DefaultBodyLimit, Path, Request, State};
use axum::http::{header, StatusCode, Uri};
use axum::middleware::{self, Next};
use axum::response::{Html, IntoResponse, Redirect, Response};
use axum::routing::{get, put};
use axum::{Json, Router};
use chrono::Utc;

use crate::fetch::Fetch;
use crate::hosts::Hosts;
use crate::net::Allow;
use crate::nodes::Nodes;
use crate::sset::Ssets;
use crate::view::{Settings, View};

pub struct App {
    pub pipeline: Mutex<pipeline::Pipeline>,
    pub fetch: Mutex<Fetch>,
    pub nodes: Mutex<Nodes>,
    pub hosts: Mutex<Hosts>,
    pub ssets: Mutex<Ssets>,
    pub queues: Mutex<queues::Queues>,
    pub throughput: Mutex<throughput::Throughput>,
    /// The BOINC server's last seven days, as last pushed.
    pub boinc_week: Mutex<boinc_week::BoincWeek>,
    pub seed_plan_path: Option<PathBuf>,
    pub seed_plan: Mutex<Option<BTreeMap<String, String>>>,
    pub settings: Settings,
    /// Who may ask anything.
    pub allow: Allow,
    /// Host → the addresses that may push its stats (its own).
    pub pushers: BTreeMap<String, Allow>,
    /// Serial Set fetch → the addresses that may push its status (the
    /// node that runs it).
    pub sset_pushers: BTreeMap<String, Allow>,
    /// Throughput source → the addresses that may push it (its host's).
    pub throughput_pushers: BTreeMap<String, Allow>,
    pub feed_pushers: BTreeMap<String, Allow>,
    pub feed_source_dir: Mutex<Option<PathBuf>>,
}

impl App {
    /// Read the files: the fetcher's, the hosts', the seed plan. Blocking.
    /// One call at a time: the fetcher's files are read with the lock let
    /// go, so views aren't held up ([`Fetch::poll_locked`]).
    pub fn poll_files(&self) {
        let now = Utc::now();
        self.pipeline.lock().expect("pipeline lock").poll(now);
        Fetch::poll_locked(&self.fetch, now);
        self.hosts.lock().expect("hosts lock").poll(now);
        if let Some(p) = &self.seed_plan_path {
            let plan = match std::fs::read(p) {
                Ok(b) => match view::read_seed_plan(&b) {
                    Ok(m) => Some(m),
                    Err(e) => {
                        tracing::warn!(error = format!("{e:#}"), "can't read the seed plan");
                        None
                    }
                },
                Err(_) => None,
            };
            *self.seed_plan.lock().expect("seed lock") = plan;
        }
    }

    /// Ask every node, at once.
    pub async fn poll_nodes(self: &Arc<Self>, client: &reqwest::Client) {
        let targets: Vec<(usize, String, u64, String)> = {
            let n = self.nodes.lock().expect("nodes lock");
            n.nodes
                .iter()
                .enumerate()
                .map(|(i, n)| (i, n.url.clone(), n.offset, n.journal_id.clone()))
                .collect()
        };
        let mut set = tokio::task::JoinSet::new();
        for (i, url, offset, id) in targets {
            let client = client.clone();
            set.spawn(async move { (i, Nodes::poll(&client, &url, offset, &id).await) });
        }
        while let Some(r) = set.join_next().await {
            if let Ok((i, r)) = r {
                self.nodes
                    .lock()
                    .expect("nodes lock")
                    .apply(i, r, Utc::now());
            }
        }
    }

    pub async fn poll_queues(&self) {
        let source = self.queues.lock().expect("queues lock").source.clone();
        let Some(source) = source else {
            return;
        };
        let result = queues::read_counts(source.as_ref(), queues::POLL_TIMEOUT).await;
        if let Err(error) = &result {
            tracing::warn!(error = format!("{error:#}"), "can't read pgmq metrics");
        }
        self.queues
            .lock()
            .expect("queues lock")
            .apply(result, Utc::now());
    }

    pub fn view(&self) -> View {
        let mut fetch = self.fetch.lock().expect("fetch lock");
        let nodes = self.nodes.lock().expect("nodes lock");
        let hosts = self.hosts.lock().expect("hosts lock");
        let ssets = self.ssets.lock().expect("ssets lock");
        let seed = self.seed_plan.lock().expect("seed lock").clone();
        let now = Utc::now();
        let mut v = view::build(
            &mut fetch,
            &nodes,
            &hosts,
            &ssets,
            seed,
            &self.settings,
            now,
        );
        v.pipeline = self.pipeline.lock().expect("pipeline lock").view(now);
        v.boinc_week = self.boinc_week.lock().expect("boinc week lock").view(now);
        v.feed = feed::read(self.settings.feed_health_path.as_deref(), now);
        v.languages = languages::read(self.settings.languages_path.as_deref());
        v.throughput = throughput::view(
            &self.throughput.lock().expect("throughput lock"),
            &fetch.hourly,
            fetch.hours_covered(),
            now,
        );
        let (reasons, reasons_from) = fetch.failure_reasons(throughput::FETCH_REASONS);
        let last_full_day = now.timestamp().div_euclid(throughput::HOUR) * throughput::HOUR
            - throughput::DAY_HOURS * throughput::HOUR;
        v.throughput.add_fetch(
            throughput::FetchFacts {
                read_at: fetch.index_read_at,
                // The same hours as the pages, from a file of their own, which
                // may not be there.
                failed_day: fetch.failures_in_covered_hours(last_full_day),
                last_failed: fetch
                    .failures_read_at
                    .and(fetch.failures.back())
                    .map(|f| f.at),
                reasons,
                reasons_from,
                seconds: fetch.download_seconds(last_full_day, throughput::DAY_HOURS),
            },
            now,
        );
        // The queue counts are read on their own loop, so they can be newer than
        // `now` when building the view was slow. Take the time under the lock.
        let queues = self.queues.lock().expect("queues lock");
        queues.apply_to(&mut v.azure, Utc::now());
        drop(queues);
        v
    }
}

async fn allow_only(
    State(app): State<Arc<App>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    req: Request,
    next: Next,
) -> Response {
    let ip = peer.ip().to_canonical();
    if app.allow.contains(ip) {
        next.run(req).await
    } else {
        tracing::info!(peer = %ip, path = req.uri().path(), "refused: not on --allow");
        StatusCode::FORBIDDEN.into_response()
    }
}

/// Runs the blocking view work off the async threads.
async fn view_of(app: Arc<App>) -> Result<View, StatusCode> {
    tokio::task::spawn_blocking(move || app.view())
        .await
        .map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)
}

/// The LAN's headers: nothing cached.
const LAN_CACHE: &str = "no-store";
/// The public listener's: Cloudflare may keep a page for a minute.
const PUBLIC_CACHE: &str = "public, max-age=60";

async fn view_for(app: Arc<App>, public: bool) -> Result<View, StatusCode> {
    let mut v = view_of(app).await?;
    if public {
        public::redact(&mut v);
    }
    Ok(v)
}

async fn page_as(app: Arc<App>, public: bool) -> Response {
    let cache = if public { PUBLIC_CACHE } else { LAN_CACHE };
    match view_for(app, public).await {
        Ok(v) => ([(header::CACHE_CONTROL, cache)], Html(html::render(&v))).into_response(),
        Err(s) => s.into_response(),
    }
}

async fn page(State(app): State<Arc<App>>) -> Response {
    page_as(app, false).await
}

async fn public_page(State(app): State<Arc<App>>) -> Response {
    page_as(app, true).await
}

/// The link-preview card's image, built from `assets/og.svg` by
/// `scripts/ocr-dash/render-og.mjs`.
const OG_IMAGE: &[u8] = include_bytes!("../assets/og.png");

/// `GET /og.png` on the public listener: a day in Cloudflare and browsers.
async fn og_image() -> Response {
    (
        [
            (header::CONTENT_TYPE, "image/png"),
            (header::CACHE_CONTROL, OG_CACHE),
        ],
        OG_IMAGE,
    )
        .into_response()
}

/// The image never changes between builds: a day, not a minute.
const OG_CACHE: &str = "public, max-age=86400";

/// The JSON parts the public listener serves.
pub const PUBLIC_PARTS: &[&str] = &["view", "pipeline", "fetch", "languages"];

async fn api_as(app: Arc<App>, part: &str, public: bool) -> Response {
    let Some(part) = part.strip_suffix(".json") else {
        return StatusCode::NOT_FOUND.into_response();
    };
    if public && !PUBLIC_PARTS.contains(&part) {
        return StatusCode::NOT_FOUND.into_response();
    }
    let v = match view_for(app, public).await {
        Ok(v) => v,
        Err(s) => return s.into_response(),
    };
    let body = match part {
        "view" => serde_json::to_value(&v),
        "pipeline" => serde_json::to_value(&v.pipeline),
        "hosts" => serde_json::to_value(&v.hosts),
        "fetch" => serde_json::to_value(&v.fetch),
        "nodes" => serde_json::to_value(&v.nodes),
        "serialset" => serde_json::to_value(&v.serial_set),
        "next" => serde_json::to_value(&v.next),
        "ocred" => serde_json::to_value(&v.ocred),
        "throughput" => serde_json::to_value(&v.throughput),
        "languages" => serde_json::to_value(&v.languages),
        _ => return StatusCode::NOT_FOUND.into_response(),
    };
    let cache = if public { PUBLIC_CACHE } else { LAN_CACHE };
    match body {
        Ok(b) => ([(header::CACHE_CONTROL, cache)], Json(b)).into_response(),
        Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    }
}

async fn api(State(app): State<Arc<App>>, Path(part): Path<String>) -> Response {
    api_as(app, &part, false).await
}

async fn public_api(State(app): State<Arc<App>>, Path(part): Path<String>) -> Response {
    api_as(app, &part, true).await
}

/// A host pushes its stats: only from its own address, and only its own.
async fn put_host(
    State(app): State<Arc<App>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    Path(name): Path<String>,
    body: Bytes,
) -> Response {
    let ip = peer.ip().to_canonical();
    if !app.pushers.get(&name).is_some_and(|a| a.contains(ip)) {
        tracing::info!(peer = %ip, host = name, "refused a host push");
        return StatusCode::FORBIDDEN.into_response();
    }
    match hosts::parse(&body, Some(&name)) {
        Ok(s) => {
            app.hosts.lock().expect("hosts lock").put(s, Utc::now());
            StatusCode::NO_CONTENT.into_response()
        }
        Err(e) => (StatusCode::BAD_REQUEST, format!("{e:#}\n")).into_response(),
    }
}

/// The node running the Serial Set fetch pushes its progress: only from
/// its own address.
async fn put_sset(
    State(app): State<Arc<App>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    Path(name): Path<String>,
    body: Bytes,
) -> Response {
    let ip = peer.ip().to_canonical();
    if !app.sset_pushers.get(&name).is_some_and(|a| a.contains(ip)) {
        tracing::info!(peer = %ip, sset = name, "refused a Serial Set push");
        return StatusCode::FORBIDDEN.into_response();
    }
    match sset::parse(&body) {
        Ok(s) => {
            app.ssets
                .lock()
                .expect("ssets lock")
                .put(&name, s, Utc::now());
            StatusCode::NO_CONTENT.into_response()
        }
        Err(e) => (StatusCode::BAD_REQUEST, format!("{e:#}\n")).into_response(),
    }
}

/// A collector pushes its hourly counts: only from its own host's address,
/// and only its own source.
async fn put_throughput(
    State(app): State<Arc<App>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    Path(source): Path<String>,
    body: Bytes,
) -> Response {
    let ip = peer.ip().to_canonical();
    if !app
        .throughput_pushers
        .get(&source)
        .is_some_and(|a| a.contains(ip))
    {
        tracing::info!(peer = %ip, source, "refused a throughput push");
        return StatusCode::FORBIDDEN.into_response();
    }

    let now = Utc::now();
    let packet = match throughput::parse(&body, &source, now) {
        Ok(p) => p,
        Err(e) => return (StatusCode::BAD_REQUEST, format!("{e:#}\n")).into_response(),
    };
    let saved = tokio::task::spawn_blocking(move || {
        app.throughput
            .lock()
            .expect("throughput lock")
            .apply(packet, now)
    })
    .await;
    match saved {
        Ok(Ok(())) => StatusCode::NO_CONTENT.into_response(),
        Ok(Err(e)) => {
            tracing::error!(
                error = format!("{e:#}"),
                "can't save the throughput history"
            );
            StatusCode::INTERNAL_SERVER_ERROR.into_response()
        }
        Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    }
}

/// The BOINC server pushes its week: only from the address its `boinc`
/// throughput collector pushes from.
async fn put_boinc_week(
    State(app): State<Arc<App>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    body: Bytes,
) -> Response {
    let ip = peer.ip().to_canonical();
    if !app
        .throughput_pushers
        .get("boinc")
        .is_some_and(|a| a.contains(ip))
    {
        tracing::info!(peer = %ip, "refused a BOINC week push");
        return StatusCode::FORBIDDEN.into_response();
    }
    let now = Utc::now();
    let week = match boinc_week::parse(&body, now) {
        Ok(w) => w,
        Err(e) => return (StatusCode::BAD_REQUEST, format!("{e:#}\n")).into_response(),
    };
    let saved = tokio::task::spawn_blocking(move || {
        app.boinc_week
            .lock()
            .expect("boinc week lock")
            .put(week, now)
    })
    .await;
    match saved {
        Ok(Ok(())) => StatusCode::NO_CONTENT.into_response(),
        Ok(Err(e)) => {
            tracing::error!(error = format!("{e:#}"), "can't save the BOINC week");
            StatusCode::INTERNAL_SERVER_ERROR.into_response()
        }
        Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    }
}

async fn put_feed_source(
    State(app): State<Arc<App>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    Path(source): Path<String>,
    body: Bytes,
) -> StatusCode {
    if !app
        .feed_pushers
        .get(&source)
        .is_some_and(|a| a.contains(peer.ip().to_canonical()))
    {
        return StatusCode::FORBIDDEN;
    }
    tokio::task::spawn_blocking(move || {
        let root = app.feed_source_dir.lock().expect("feed source lock");
        let Some(root) = root.as_ref() else {
            return StatusCode::SERVICE_UNAVAILABLE;
        };
        match feed::save_source(root, &source, &body, Utc::now()) {
            Ok(()) => StatusCode::NO_CONTENT,
            Err(_) => StatusCode::BAD_REQUEST,
        }
    })
    .await
    .unwrap_or(StatusCode::INTERNAL_SERVER_ERROR)
}

/// 503 until the first read of the fetcher's files after a start is over,
/// while the counts are partial; `/healthz` says only that it answers.
async fn readyz(State(app): State<Arc<App>>) -> Response {
    let warming = tokio::task::spawn_blocking(move || {
        app.fetch.lock().expect("fetch lock").warming.is_some()
    })
    .await;
    match warming {
        Ok(false) => (StatusCode::OK, "ready\n").into_response(),
        Ok(true) => (StatusCode::SERVICE_UNAVAILABLE, "warming\n").into_response(),
        Err(_) => StatusCode::INTERNAL_SERVER_ERROR.into_response(),
    }
}

pub fn router(app: Arc<App>) -> Router {
    Router::new()
        .route("/", get(page))
        .route("/healthz", get(|| async { "ok\n" }))
        .route("/readyz", get(readyz))
        .route("/api/{part}", get(api))
        .route("/api/host/{name}", put(put_host))
        .route("/api/sset/{name}", put(put_sset))
        .route(
            "/api/throughput/{source}",
            put(put_throughput).layer(DefaultBodyLimit::max(throughput::MAX_THROUGHPUT_BYTES)),
        )
        .route("/api/boinc-week", put(put_boinc_week))
        .route(
            "/api/feed-source/{source}",
            put(put_feed_source).layer(DefaultBodyLimit::max(feed::MAX_SOURCE_BYTES)),
        )
        .layer(DefaultBodyLimit::max(hosts::MAX_HOST_BYTES))
        .layer(middleware::from_fn_with_state(app.clone(), allow_only))
        .with_state(app)
}

/// Every public response says how long it may be kept: a minute for a
/// success, not at all for an error (a 404, a 405, a 500).
async fn public_cache(mut r: Response) -> Response {
    if r.headers().contains_key(header::CACHE_CONTROL) && r.status().is_success() {
        // A route that set its own (the card's image).
        return r;
    }
    let v = if r.status().is_success() {
        PUBLIC_CACHE
    } else {
        LAN_CACHE
    };
    r.headers_mut()
        .insert(header::CACHE_CONTROL, header::HeaderValue::from_static(v));
    r
}

/// The public listener (`--public-listen`), for a tunnel to put on the
/// internet: GET and HEAD of the page, `/healthz`, `/og.png` and
/// `/api/{view,pipeline,fetch}.json`, all redacted ([`public::redact`]).
/// No push routes, no `--allow` check (only the tunnel reaches it), no
/// TLS. Anything else is a 404, or a 405 for another method on a route.
pub fn public_router(app: Arc<App>) -> Router {
    Router::new()
        .route("/", get(public_page))
        .route("/healthz", get(|| async { "ok\n" }))
        .route("/og.png", get(og_image))
        .route("/api/{part}", get(public_api))
        .layer(DefaultBodyLimit::max(1024))
        .layer(middleware::map_response(public_cache))
        .with_state(app)
}

/// Plain HTTP when the page itself is served over HTTPS: every request is
/// redirected to `https://<authority>` (the name, and the port unless 443)
/// with the same path and query, except
/// the hosts' stats pushes (`PUT /api/host/{name}`), the Serial Set status
/// push (`PUT /api/sset/{name}`) and the throughput counters
/// (`PUT /api/throughput/{source}`) and the BOINC week (`PUT /api/boinc-week`),
/// which carry no secret,
/// are checked by address, and come from `curl` that doesn't follow
/// redirects. The same `--allow` as the page.
pub fn redirect_router(app: Arc<App>, authority: &str) -> Router {
    let base = format!("https://{authority}");
    let redirect = move |uri: Uri| async move {
        let path = uri.path_and_query().map_or("/", |p| p.as_str());
        Redirect::permanent(&format!("{base}{path}"))
    };
    Router::new()
        // Any other method on the push path is redirected too, not a 405.
        .route("/api/host/{name}", put(put_host).fallback(redirect.clone()))
        .route("/api/sset/{name}", put(put_sset).fallback(redirect.clone()))
        .route(
            "/api/throughput/{source}",
            put(put_throughput)
                .fallback(redirect.clone())
                .layer(DefaultBodyLimit::max(throughput::MAX_THROUGHPUT_BYTES)),
        )
        .route(
            "/api/boinc-week",
            put(put_boinc_week).fallback(redirect.clone()),
        )
        .route(
            "/api/feed-source/{source}",
            put(put_feed_source).layer(DefaultBodyLimit::max(feed::MAX_SOURCE_BYTES)),
        )
        .fallback(redirect)
        .layer(DefaultBodyLimit::max(hosts::MAX_HOST_BYTES))
        .layer(middleware::from_fn_with_state(app.clone(), allow_only))
        .with_state(app)
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::body::Body;
    use axum::extract::connect_info::MockConnectInfo;
    use axum::http::Request as HttpRequest;
    use tower::ServiceExt;

    fn app(dir: &std::path::Path) -> Arc<App> {
        Arc::new(App {
            pipeline: Mutex::new(pipeline::Pipeline::new(None, 900)),
            fetch: Mutex::new(Fetch::new(dir.to_owned(), None)),
            nodes: Mutex::new(Nodes::open(dir.join("state"), &[]).unwrap()),
            hosts: Mutex::new(Hosts::new(Vec::new())),
            ssets: Mutex::new(Ssets::default()),
            queues: Mutex::new(queues::Queues::default()),
            throughput: Mutex::new(throughput::Throughput::default()),
            boinc_week: Mutex::new(boinc_week::BoincWeek::default()),
            feed_pushers: BTreeMap::new(),
            feed_source_dir: Mutex::new(None),
            seed_plan_path: None,
            seed_plan: Mutex::new(None),
            settings: Settings {
                next_n: 10,
                refresh_secs: 30,
                guest_prefix: "usnm-".into(),
                workbook_url: None,
                feed_health_path: None,
                languages_path: None,
            },
            allow: Allow::new(vec!["198.51.100.0/24".parse().unwrap()]),
            throughput_pushers: [(
                "ship".to_owned(),
                Allow::new(vec!["198.51.100.14".parse().unwrap()]),
            )]
            .into(),
            pushers: [(
                "pve".to_owned(),
                Allow::new(vec!["198.51.100.12".parse().unwrap()]),
            )]
            .into(),
            sset_pushers: [(
                "sset".to_owned(),
                Allow::new(vec!["198.51.100.13".parse().unwrap()]),
            )]
            .into(),
        })
    }

    /// The queue loop can store counts after `view` has read the clock and
    /// before it takes the queue lock.
    #[test]
    fn counts_stored_while_the_view_is_being_built_are_fresh() {
        let dir = std::env::temp_dir().join(format!("usnm-queue-race-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let a = app(&dir);
        let mut queues = a.queues.lock().unwrap();
        queues.source = Some(Arc::new(queues::tests::Metrics { fail: false }));
        let view = std::thread::spawn({
            let a = a.clone();
            move || a.view()
        });
        // `view` keeps the fetch lock to its end, and it can't end without the
        // queue lock held here.
        while a.fetch.try_lock().is_ok() {
            std::thread::yield_now();
        }
        // Ages are in whole seconds, so the counts must be over a second newer.
        std::thread::sleep(std::time::Duration::from_millis(1500));
        queues.apply(Ok(BTreeMap::new()), Utc::now());
        drop(queues);
        let v = view.join().unwrap();
        assert!(v.azure.queues.is_some());
        assert!(!v.azure.queues_stale);
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[tokio::test]
    async fn feed_pushes_are_source_scoped_private_and_drive_the_stale_panel() {
        let dir = std::env::temp_dir().join(format!("usnm-feed-route-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let mut a = app(&dir);
        {
            let a = Arc::get_mut(&mut a).unwrap();
            a.feed_pushers.insert(
                "client-own".into(),
                Allow::new(vec!["198.51.100.14".parse().unwrap()]),
            );
            *a.feed_source_dir.get_mut().unwrap() = Some(dir.join("feed-sources"));
            a.settings.feed_health_path = Some(dir.join("feed-health.json"));
        }
        let envelope = serde_json::json!({"schema_version":1,"source":"client",
            "observed_at":Utc::now().timestamp(),"host_id":9});
        let body = envelope.to_string();
        let route = "/api/feed-source/client-own";
        assert_eq!(
            call(a.clone(), "198.51.100.15", "PUT", route, &body)
                .await
                .0,
            StatusCode::FORBIDDEN
        );
        assert_eq!(
            call(
                a.clone(),
                "198.51.100.14",
                "PUT",
                "/api/feed-source/server",
                &body
            )
            .await
            .0,
            StatusCode::FORBIDDEN
        );
        assert_eq!(
            call(a.clone(), "198.51.100.14", "PUT", route, &body)
                .await
                .0,
            StatusCode::NO_CONTENT
        );
        assert!(dir.join("feed-sources/client-own.json").exists());
        let public = public_router(a.clone())
            .oneshot(
                HttpRequest::builder()
                    .method("PUT")
                    .uri(route)
                    .body(Body::from(body))
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(public.status(), StatusCode::NOT_FOUND);
        let (_, html) = call(a.clone(), "198.51.100.14", "GET", "/", "").await;
        assert!(html.contains("BOINC feed / stale data"));
        assert!(html.contains("BOINC feed evidence is unavailable or invalid"));
        let (_, json) = call(a.clone(), "198.51.100.14", "GET", "/api/view.json", "").await;
        assert_eq!(
            serde_json::from_str::<serde_json::Value>(&json).unwrap()["feed"]["stale"],
            true
        );
        let checks = [
            "qwen_refill_window",
            "usnm_ocr_no_work",
            "usnm_qwen_no_work",
            "cpu_shortage",
            "gpu_shortage",
            "controller_tick",
            "collection",
            "feeder_allocation",
            "controller_cap",
            "general_admission",
            "tick_trend",
            "gpu_unusable",
            "unsendable_work",
        ]
        .map(|code| {
            let mut check = serde_json::json!({
                "code": code, "state": "healthy", "duration_s": 0, "threshold_s": 0
            });
            if code == "cpu_shortage" {
                check["idle_slots"] = 2.into();
                check["eligible_results"] = 2.into();
                check["excluded_hosts"] = serde_json::json!([{
                    "source": "client_2", "host_id": 10,
                    "reason": "active_task_resource_usage_unavailable"
                }]);
            } else if code == "gpu_shortage" {
                check["state"] = "unknown".into();
                check["reason"] = "gpu_memory_packing".into();
            } else if code == "feeder_allocation" {
                check["state"] = "pending".into();
                check["reason"] = "registry_changed".into();
                check["app_ids"] = serde_json::json!([3, 7]);
            } else if code == "controller_cap" {
                check["state"] = "firing".into();
                check["cap"] = "dispatch_journals".into();
                check["percent"] = 96.1.into();
                check["per_hour"] = 120.5.into();
                check["hours_to_cap"] = 3.2.into();
            } else if code == "general_admission" {
                check["state"] = "firing".into();
                check["reason"] = "closed_without_journal".into();
                check["plan_classes"] = serde_json::json!(["intel_vulkan_8b"]);
            } else if code == "tick_trend" {
                check["threshold_s"] = 3600.into();
                check["seconds"] = 1501.into();
                check["p50_s"] = 998.into();
                check["threshold_p50_s"] = 1320.into();
            } else if code == "controller_tick" {
                // Firing on the hourly count across a good tick: a reason, no repeats.
                check["state"] = "firing".into();
                check["reason"] = "handoff_failed".into();
                check["same_error_in_a_row"] = 0.into();
            } else if code == "gpu_unusable" {
                check["state"] = "firing".into();
                check["missing_gpus"] = serde_json::json!(["host 9: NVIDIA"]);
            } else if code == "unsendable_work" {
                check["state"] = "firing".into();
                check["workunits"] = 121.into();
                check["seconds"] = (35 * 86400).into();
                check["batches"] = serde_json::json!(["usnm_qwen batch 108: 121"]);
            } else if code == "usnm_ocr_no_work" {
                check["state"] = "unknown".into();
                check["cause"] = "source:server".into();
            }
            check
        });
        std::fs::write(
            dir.join("feed-health.json"),
            serde_json::json!({
                "schema_version": 1, "event": "boinc_feed_health",
                "observed_at": Utc::now().timestamp(), "checks": checks
            })
            .to_string(),
        )
        .unwrap();
        let (_, html) = call(a, "198.51.100.14", "GET", "/", "").await;
        assert!(html.contains("2 modeled candidates / 2 resource-eligible own slots; excludes unproven host 10 (active_task_resource_usage_unavailable)"));
        assert!(html.contains("not guaranteed scheduler dispatch"));
        assert!(html.contains("gpu_memory_packing"));
        assert!(html.contains("registry_changed: app IDs 3, 7"));
        assert!(html.contains("not found by BOINC: host 9: NVIDIA"));
        assert!(html.contains(
            "121 unsent workunits no app version can take, oldest 35.0 days: usnm_qwen batch 108: 121"
        ));
        assert!(html.contains("closed_without_journal: intel_vulkan_8b"));
        assert!(html.contains(
            "dispatch_journals at 96.1% (alert at 85%); +120.5 an hour, 3.2 h to the cap at that rate"
        ));
        assert!(html.contains("p50 998s (fires over 1,320s); p90 1,501s"));
        assert!(!html.contains("warn over 630s"));
        assert!(html.contains("waits on source:server"));
        assert!(html.contains("handoff_failed"));
        assert!(!html.contains("0 in a row"));
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[tokio::test]
    async fn the_page_refreshes_in_the_background_without_a_reload() {
        let dir = std::env::temp_dir().join(format!("usnm-dash-refresh-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let (_, body) = call(app(&dir), "198.51.100.50", "GET", "/", "").await;
        assert!(body.contains("<body data-refresh=\"30\">"));
        assert!(body.contains("fetch(location.pathname"));
        assert!(body.contains("setInterval(update, every)"));
        // Without script the page still reloads itself, and only then.
        let meta = "<meta http-equiv=\"refresh\" content=\"30\">";
        assert_eq!(body.matches(meta).count(), 1);
        assert!(body.contains(&format!("<noscript>{meta}</noscript>")));
        std::fs::remove_dir_all(&dir).ok();
    }

    async fn call(
        app: Arc<App>,
        from: &str,
        method: &str,
        uri: &str,
        body: &str,
    ) -> (StatusCode, String) {
        call_on(router(app), from, method, uri, body).await.0
    }

    #[tokio::test]
    async fn pgmq_metrics_errors_stay_visible_without_public_host_or_key_paths() {
        let dir = tempfile::tempdir().unwrap();
        let a = app(dir.path());
        {
            let mut queues = a.queues.lock().unwrap();
            queues.source = Some(Arc::new(queues::tests::Metrics { fail: false }));
            queues.apply(
                Ok([
                    ("ocr-priority".into(), 7),
                    ("ocr-bulk".into(), 0),
                    ("ocr-deadletter".into(), 3),
                ]
                .into()),
                Utc::now(),
            );
            queues.apply(
                Err(anyhow::anyhow!(
                    "pve-lab.lab.example: cannot read /etc/usnm/queue/client.key"
                )),
                Utc::now(),
            );
        }
        let (status, body) = call_on(
            public_router(a.clone()),
            "203.0.113.9",
            "GET",
            "/api/view.json",
            "",
        )
        .await
        .0;
        assert_eq!(status, StatusCode::OK);
        let v: serde_json::Value = serde_json::from_str(&body).unwrap();
        assert_eq!(v["azure"]["queues"]["counts"]["ocr-deadletter"], 3);
        assert_eq!(v["azure"]["queues_from"], queues::SOURCE);
        assert_eq!(v["azure"]["queues_stale"], true);
        assert_eq!(v["azure"]["queues_metrics_only"], true);
        assert!(v["azure"]["queues_error"]
            .as_str()
            .unwrap()
            .contains("a local path"));
        assert!(!body.contains("pve-lab"));
        assert!(!body.contains("/etc/usnm"));
        let (status, html) = call_on(public_router(a.clone()), "203.0.113.9", "GET", "/", "")
            .await
            .0;
        assert_eq!(status, StatusCode::OK);
        // The queues are an operational panel: on the LAN page only.
        assert!(!html.contains("Dead-letter"));
        let (_, lan) = call(a, "198.51.100.50", "GET", "/", "").await;
        assert!(lan.contains("Dead-letter message bodies are not read"));
        assert!(!lan.contains("No dead letters visible"));
    }

    #[tokio::test]
    async fn pipeline_api_is_read_only_and_matches_the_view() {
        let dir = tempfile::tempdir().unwrap();
        let a = app(dir.path());
        let now = Utc::now();
        let path = dir.path().join("pipeline.json");
        std::fs::write(
            &path,
            serde_json::to_vec(&pipeline::tests::healthy(now)).unwrap(),
        )
        .unwrap();
        *a.pipeline.lock().unwrap() = pipeline::Pipeline::new(Some(path), 900);
        a.poll_files();
        let (status, body) =
            call(a.clone(), "198.51.100.50", "GET", "/api/pipeline.json", "").await;
        assert_eq!(status, StatusCode::OK);
        let mut p: serde_json::Value = serde_json::from_str(&body).unwrap();
        assert_eq!(p["stale"], false);
        assert_eq!(p["snapshot"]["stages"][0]["count"], 1234);
        assert!(p["retrieved_at"].is_string());
        let (_, view) = call(a.clone(), "198.51.100.50", "GET", "/api/view.json", "").await;
        let mut view: serde_json::Value = serde_json::from_str(&view).unwrap();
        for pipeline in [&mut p, &mut view["pipeline"]] {
            pipeline.as_object_mut().unwrap().remove("age_secs");
            for stage in pipeline["stage_freshness"].as_array_mut().unwrap() {
                stage.as_object_mut().unwrap().remove("age_secs");
            }
        }
        assert_eq!(view["pipeline"], p);
        assert_eq!(
            call(
                a.clone(),
                "198.51.100.50",
                "PUT",
                "/api/pipeline.json",
                "{}"
            )
            .await
            .0,
            StatusCode::METHOD_NOT_ALLOWED
        );
        assert_eq!(
            call(a, "203.0.113.3", "GET", "/api/pipeline.json", "")
                .await
                .0,
            StatusCode::FORBIDDEN
        );
    }

    async fn call_on(
        r: Router,
        from: &str,
        method: &str,
        uri: &str,
        body: &str,
    ) -> ((StatusCode, String), Option<String>) {
        let peer: SocketAddr = format!("{from}:40000").parse().unwrap();
        let r = r
            .layer(MockConnectInfo(peer))
            .oneshot(
                HttpRequest::builder()
                    .method(method)
                    .uri(uri)
                    .body(Body::from(body.to_owned()))
                    .unwrap(),
            )
            .await
            .unwrap();
        let status = r.status();
        let location = r
            .headers()
            .get(header::LOCATION)
            .map(|v| v.to_str().unwrap().to_owned());
        let b = axum::body::to_bytes(r.into_body(), 1 << 20).await.unwrap();
        ((status, String::from_utf8_lossy(&b).into_owned()), location)
    }

    #[tokio::test]
    async fn readiness_waits_for_the_first_read_of_the_files_and_health_does_not() {
        let dir = tempfile::tempdir().unwrap();
        let a = app(dir.path());
        let get = |uri: &'static str| call(a.clone(), "198.51.100.50", "GET", uri, "");
        let view = || async {
            serde_json::from_str::<serde_json::Value>(&get("/api/view.json").await.1).unwrap()
        };
        let warming = (StatusCode::SERVICE_UNAVAILABLE, "warming\n".to_owned());
        assert_eq!(get("/readyz").await, warming);
        assert_eq!(get("/healthz").await, (StatusCode::OK, "ok\n".to_owned()));
        assert!(view().await["warming"]["since"].is_string());
        assert!(get("/")
            .await
            .1
            .contains("<section class=\"wide\" id=\"warming\">"));
        // The public listener has no readiness route.
        let ((s, _), _) = call_on(
            public_router(a.clone()),
            "203.0.113.3",
            "GET",
            "/readyz",
            "",
        )
        .await;
        assert_eq!(s, StatusCode::NOT_FOUND);

        let polled = a.clone();
        tokio::task::spawn_blocking(move || polled.poll_files())
            .await
            .unwrap();
        assert_eq!(get("/readyz").await, (StatusCode::OK, "ready\n".to_owned()));
        assert_eq!(get("/healthz").await, (StatusCode::OK, "ok\n".to_owned()));
        assert!(view().await["warming"].is_null());
        assert!(!get("/").await.1.contains("id=\"warming\""));
    }

    #[tokio::test]
    async fn plain_http_redirects_to_https_but_takes_host_pushes() {
        let dir = tempfile::tempdir().unwrap();
        let a = app(dir.path());
        let plain = || redirect_router(a.clone(), "ocr.example.org");
        let ((s, _), to) = call_on(plain(), "198.51.100.50", "GET", "/", "").await;
        assert_eq!(s, StatusCode::PERMANENT_REDIRECT);
        assert_eq!(to.as_deref(), Some("https://ocr.example.org/"));
        let ((s, _), to) =
            call_on(plain(), "198.51.100.50", "GET", "/api/fetch.json?x=1", "").await;
        assert_eq!(s, StatusCode::PERMANENT_REDIRECT);
        assert_eq!(
            to.as_deref(),
            Some("https://ocr.example.org/api/fetch.json?x=1")
        );
        let ((s, _), to) = call_on(plain(), "198.51.100.50", "GET", "/api/host/pve", "").await;
        assert_eq!(s, StatusCode::PERMANENT_REDIRECT);
        assert_eq!(to.as_deref(), Some("https://ocr.example.org/api/host/pve"));
        let ((s, _), _) = call_on(plain(), "203.0.113.3", "GET", "/", "").await;
        assert_eq!(s, StatusCode::FORBIDDEN);
        let stats = r#"{"schema":1,"host":"pve","pools":[]}"#;
        let ((s, _), _) = call_on(plain(), "198.51.100.12", "PUT", "/api/host/pve", stats).await;
        assert_eq!(s, StatusCode::NO_CONTENT);
        let ((s, _), _) = call_on(plain(), "198.51.100.50", "PUT", "/api/host/pve", stats).await;
        assert_eq!(s, StatusCode::FORBIDDEN);
    }

    #[tokio::test]
    async fn serves_the_lan_only_and_takes_a_host_push_from_that_host_only() {
        let dir = tempfile::tempdir().unwrap();
        let a = app(dir.path());
        let (s, body) = call(a.clone(), "198.51.100.50", "GET", "/", "").await;
        assert_eq!(s, StatusCode::OK);
        assert!(body.contains("Scan downloads"));
        assert_eq!(
            call(a.clone(), "203.0.113.3", "GET", "/", "").await.0,
            StatusCode::FORBIDDEN
        );
        assert_eq!(
            call(a.clone(), "198.51.100.50", "GET", "/api/fetch.json", "")
                .await
                .0,
            StatusCode::OK
        );
        assert_eq!(
            call(a.clone(), "198.51.100.50", "GET", "/api/other.json", "")
                .await
                .0,
            StatusCode::NOT_FOUND
        );
        let stats = r#"{"schema":1,"host":"pve","pools":[{"name":"<script>","health":"ONLINE"}]}"#;
        assert_eq!(
            call(a.clone(), "198.51.100.50", "PUT", "/api/host/pve", stats)
                .await
                .0,
            StatusCode::FORBIDDEN
        );
        assert_eq!(
            call(a.clone(), "198.51.100.12", "PUT", "/api/host/pve", stats)
                .await
                .0,
            StatusCode::NO_CONTENT
        );
        assert_eq!(
            call(
                a.clone(),
                "198.51.100.12",
                "PUT",
                "/api/host/pve",
                r#"{"host":"pve-lab"}"#
            )
            .await
            .0,
            StatusCode::BAD_REQUEST
        );
        let (_, body) = call(a.clone(), "198.51.100.50", "GET", "/", "").await;
        assert!(body.contains("&lt;script&gt;"));
        assert!(!body.contains("<code><script>"));
        let (_, json) = call(a.clone(), "198.51.100.50", "GET", "/api/hosts.json", "").await;
        assert!(json.contains("\"name\":\"pve\""));
        let sset = r#"{"unit":"usnm-sset.service","active":"active","to_fetch":900,"curated":120}"#;
        let put_sset =
            |from: &'static str, name: &'static str| call(a.clone(), from, "PUT", name, sset);
        assert_eq!(
            put_sset("198.51.100.50", "/api/sset/sset").await.0,
            StatusCode::FORBIDDEN
        );
        assert_eq!(
            put_sset("198.51.100.13", "/api/sset/other").await.0,
            StatusCode::FORBIDDEN
        );
        assert_eq!(
            put_sset("198.51.100.13", "/api/sset/sset").await.0,
            StatusCode::NO_CONTENT
        );
        let (_, json) = call(a.clone(), "198.51.100.50", "GET", "/api/serialset.json", "").await;
        assert!(json.contains("\"curated\":120"));
        let (_, page) = call(a, "198.51.100.50", "GET", "/", "").await;
        assert!(page.contains("Serial Set"));
    }

    fn throughput_push() -> String {
        let hour = (Utc::now().timestamp() / 3600 - 1) * 3600;
        format!(
            r#"{{"schema":1,"source":"ship","observed_at":"{}","first_hour":{hour},"hours":1,
                "series":{{"quality_load_pages":[200]}},
                "limits":{{"quality_ship":"1 chunk a run on pve-lab"}}}}"#,
            Utc::now().to_rfc3339()
        )
    }

    #[tokio::test]
    async fn a_throughput_push_has_its_own_larger_body_limit() {
        let dir = tempfile::tempdir().unwrap();
        let a = app(dir.path());
        // Valid JSON padded with whitespace: past the host limit, under the throughput one.
        let padded = |n: usize| format!("{}{}", throughput_push(), " ".repeat(n));
        let big = padded(600_000);
        assert!(big.len() > hosts::MAX_HOST_BYTES);
        let uri = "/api/throughput/ship";
        assert_eq!(
            call(a.clone(), "198.51.100.14", "PUT", uri, &big).await.0,
            StatusCode::NO_CONTENT
        );
        let ((s, _), _) = call_on(
            redirect_router(a.clone(), "ocr.example.org"),
            "198.51.100.14",
            "PUT",
            uri,
            &big,
        )
        .await;
        assert_eq!(s, StatusCode::NO_CONTENT);
        let huge = padded(throughput::MAX_THROUGHPUT_BYTES);
        assert_eq!(
            call(a, "198.51.100.14", "PUT", uri, &huge).await.0,
            StatusCode::PAYLOAD_TOO_LARGE
        );
    }

    #[tokio::test]
    async fn a_throughput_source_pushes_from_its_own_address_only() {
        let dir = tempfile::tempdir().unwrap();
        let a = app(dir.path());
        let body = throughput_push();
        let push = |from, uri| call(a.clone(), from, "PUT", uri, &body);
        assert_eq!(
            push("198.51.100.50", "/api/throughput/ship").await.0,
            StatusCode::FORBIDDEN
        );
        assert_eq!(
            push("198.51.100.14", "/api/throughput/boinc").await.0,
            StatusCode::FORBIDDEN
        );
        assert_eq!(
            push("203.0.113.3", "/api/throughput/ship").await.0,
            StatusCode::FORBIDDEN
        );
        let (s, _) = call(
            a.clone(),
            "198.51.100.14",
            "PUT",
            "/api/throughput/ship",
            "{}",
        )
        .await;
        assert_eq!(s, StatusCode::BAD_REQUEST);
        assert_eq!(
            push("198.51.100.14", "/api/throughput/ship").await.0,
            StatusCode::NO_CONTENT
        );
        // Plain HTTP takes the push too.
        let ((s, _), _) = call_on(
            redirect_router(a.clone(), "ocr.example.org"),
            "198.51.100.14",
            "PUT",
            "/api/throughput/ship",
            &body,
        )
        .await;
        assert_eq!(s, StatusCode::NO_CONTENT);
        let (_, json) = call(
            a.clone(),
            "198.51.100.50",
            "GET",
            "/api/throughput.json",
            "",
        )
        .await;
        let v: serde_json::Value = serde_json::from_str(&json).unwrap();
        let step = v["steps"]
            .as_array()
            .unwrap()
            .iter()
            .find(|s| s["id"] == "quality_load")
            .unwrap();
        assert_eq!(step["last_hour"], 200.0);
        assert!(json.contains("1 chunk a run on pve-lab"));
        let (_, page) = call(a.clone(), "198.51.100.50", "GET", "/", "").await;
        assert!(page.contains("id=\"step-throughput\""));
        // On the public listener: in the view, scrubbed; no push and no part of its own.
        let ((_, public), _) = call_on(
            public_router(a.clone()),
            "203.0.113.3",
            "GET",
            "/api/view.json",
            "",
        )
        .await;
        assert!(public.contains("\"quality_load\""));
        assert!(public.contains("1 chunk a run on a lab host"));
        assert!(leaks(&public).is_empty(), "{:?}", leaks(&public));
        let ((s, _), _) = call_on(
            public_router(a.clone()),
            "203.0.113.3",
            "GET",
            "/api/throughput.json",
            "",
        )
        .await;
        assert_eq!(s, StatusCode::NOT_FOUND);
        let ((s, _), _) = call_on(
            public_router(a),
            "198.51.100.14",
            "PUT",
            "/api/throughput/ship",
            &body,
        )
        .await;
        assert_eq!(s, StatusCode::NOT_FOUND);
    }

    #[tokio::test]
    async fn the_boinc_week_comes_from_the_boinc_collector_address_only() {
        let dir = tempfile::tempdir().unwrap();
        let mut a = app(dir.path());
        Arc::get_mut(&mut a).unwrap().throughput_pushers.insert(
            "boinc".to_owned(),
            Allow::new(vec!["198.51.100.15".parse().unwrap()]),
        );
        let body = serde_json::to_string(&boinc_week::tests::document(Utc::now())).unwrap();
        let push = |from| call(a.clone(), from, "PUT", "/api/boinc-week", &body);
        // The ship collector's address isn't the BOINC server's.
        assert_eq!(push("198.51.100.14").await.0, StatusCode::FORBIDDEN);
        assert_eq!(push("203.0.113.3").await.0, StatusCode::FORBIDDEN);
        let named = body.replacen(
            "\"volunteers\":4",
            "\"volunteers\":4,\"users\":[\"tgoodyear\"]",
            1,
        );
        assert_eq!(
            call(a.clone(), "198.51.100.15", "PUT", "/api/boinc-week", &named)
                .await
                .0,
            StatusCode::BAD_REQUEST
        );
        assert_eq!(push("198.51.100.15").await.0, StatusCode::NO_CONTENT);
        // Plain HTTP takes it too.
        let ((s, _), _) = call_on(
            redirect_router(a.clone(), "ocr.example.org"),
            "198.51.100.15",
            "PUT",
            "/api/boinc-week",
            &body,
        )
        .await;
        assert_eq!(s, StatusCode::NO_CONTENT);
        let (_, page) = call(a.clone(), "198.51.100.50", "GET", "/", "").await;
        assert!(page.contains("id=\"volunteers\""));
        assert!(page.contains("class=\"boinc-week\""));
        assert!(page.contains("Queued jobs"));
        let (_, json) = call(a.clone(), "198.51.100.50", "GET", "/api/view.json", "").await;
        let v: serde_json::Value = serde_json::from_str(&json).unwrap();
        assert_eq!(
            v["boinc_week"]["week"]["buckets"].as_array().unwrap().len(),
            56
        );
        // Never pushed on the public listener.
        let ((s, _), _) = call_on(
            public_router(a),
            "198.51.100.15",
            "PUT",
            "/api/boinc-week",
            &body,
        )
        .await;
        // `/api/{part}` is GET only there.
        assert_eq!(s, StatusCode::METHOD_NOT_ALLOWED);
    }

    #[tokio::test]
    async fn failure_reasons_and_limits_are_scrubbed_on_the_public_listener() {
        let dir = tempfile::tempdir().unwrap();
        let a = app(dir.path());
        let now = Utc::now();
        let hour = (now.timestamp() / 3600 - 1) * 3600;
        {
            let mut t = a.throughput.lock().unwrap();
            let body = format!(
                r#"{{"schema":1,"source":"ship","observed_at":"{}","first_hour":{hour},"hours":1,
                    "series":{{"reason.controller.pve-lab-unreachable":[2],
                               "reason.controller.usnm-ocr-node9-unreachable":[2],
                               "reason.controller.bridge-submit-failed":[1],"ticks_failed":[3]}},
                    "limits":{{"usnm_ocr.now":"225 runnable on usnm-ocr-node9 at 192.0.2.7:8381"}}}}"#,
                now.to_rfc3339()
            );
            t.apply(
                throughput::parse(body.as_bytes(), "ship", now).unwrap(),
                now,
            )
            .unwrap();
            let at = (now - chrono::Duration::hours(2)).to_rfc3339();
            std::fs::write(
                dir.path().join("index-full.jsonl"),
                format!(
                    "{{\"doc_id\":\"sn1\",\"fetched_at\":\"{at}\",\"bytes\":1,\"download_ms\":5}}\n"
                ),
            )
            .unwrap();
            std::fs::write(
                dir.path().join("failures-full.jsonl"),
                format!(
                    "{{\"doc_id\":\"sn1\",\"kind\":\"transient\",\"error\":\"pve-lab at 192.0.2.7 refused from CT 999\",\"at\":\"{at}\"}}\n"
                ),
            )
            .unwrap();
            a.fetch.lock().unwrap().poll(now);
        }
        let (_, lan) = call(a.clone(), "198.51.100.50", "GET", "/", "").await;
        assert!(lan.contains("bridge submit failed"));
        assert!(lan.contains("pve lab unreachable"));
        for path in ["/", "/api/view.json"] {
            let ((s, body), _) =
                call_on(public_router(a.clone()), "203.0.113.3", "GET", path, "").await;
            assert_eq!(s, StatusCode::OK);
            assert!(leaks(&body).is_empty(), "{path}: {:?}", leaks(&body));
            for bad in ["pve lab", "pve-lab", "192.0.2", "CT 999"] {
                assert!(!body.contains(bad), "{bad} in {path}");
            }
            // The public page is the overview: the reasons are in its JSON only.
            if path == "/" {
                assert!(!body.contains("bridge submit failed"));
                continue;
            }
            assert!(body.contains("bridge submit failed"));
            assert!(!body.contains("node9"), "{path}");
            assert!(body.contains("a lab host"));
            assert!(body.contains("an OCR node"));
            assert!(body.contains("transient: a lab host at an address refused from a container"));
            assert!(body.contains("225 runnable on an OCR node at an address"));
        }
    }

    /// The lab's names, numbers, paths and addresses, as the LAN sees them.
    fn realistic(dir: &std::path::Path) -> Arc<App> {
        use usnm_ocr_contract::status::{
            Completion, Dataset, DeadLetterView, HostStats, Pool, PveGuest, QueueStats,
            WorkerStatus,
        };
        let now = Utc::now();
        let at = (now - chrono::Duration::minutes(2)).to_rfc3339();
        let scans = dir.join("scans");
        std::fs::create_dir_all(&scans).unwrap();
        std::fs::write(
            scans.join("status-full.json"),
            format!(
                "{{\"state\":\"running\",\"updated_at\":\"{at}\",\"started_at\":\"{at}\",\
                 \"manifest\":\"/tank/ocr/manifests/queue-ocr-20261025t015125/manifest.parquet\",\
                 \"out\":\"/tank/ocr/scans\",\"pid\":4242,\
                 \"error\":\"can't write /var/lib/usnm/x on pve-lab\"}}"
            ),
        )
        .unwrap();
        std::fs::write(
            scans.join("failures-full.jsonl"),
            format!(
                "{{\"doc_id\":\"sn1_1890-01-01_ed-1_seq-1\",\"kind\":\"transient\",\
                 \"error\":\"http://192.0.2.10:8390/scan: refused (CT 912, /srv/usnm/cache)\",\"at\":\"{at}\"}}\n"
            ),
        )
        .unwrap();
        let mut workbook =
            "https://portal.azure.com/#@00000000-0000-0000-0000-000000000001".to_owned();
        workbook.push_str("/resource/subscriptions/00000000-0000-0000-0000-000000000002/workbook");
        let a = Arc::new(App {
            pipeline: Mutex::new(pipeline::Pipeline::new(None, 900)),
            fetch: Mutex::new(Fetch::new(
                scans,
                Some(dir.join("etc-manifest").join("manifest.parquet")),
            )),
            nodes: Mutex::new(
                Nodes::open(
                    dir.join("state"),
                    &[(
                        "usnm-ocr-node3".to_owned(),
                        "http://192.0.2.10:8381".to_owned(),
                    )],
                )
                .unwrap(),
            ),
            hosts: Mutex::new(Hosts::new(Vec::new())),
            ssets: Mutex::new(Ssets::default()),
            queues: Mutex::new(queues::Queues::default()),
            throughput: Mutex::new(throughput::Throughput::default()),
            boinc_week: Mutex::new(boinc_week::BoincWeek::default()),
            feed_pushers: BTreeMap::new(),
            feed_source_dir: Mutex::new(None),
            seed_plan_path: None,
            seed_plan: Mutex::new(Some(
                [("pve-lab".to_owned(), "/etc/usnm/seed.env".to_owned())].into(),
            )),
            settings: Settings {
                next_n: 10,
                refresh_secs: 30,
                guest_prefix: "usnm-".into(),
                workbook_url: Some(workbook),
                feed_health_path: None,
                languages_path: None,
            },
            allow: Allow::new(vec!["198.51.100.0/24".parse().unwrap()]),
            pushers: BTreeMap::new(),
            sset_pushers: BTreeMap::new(),
            throughput_pushers: BTreeMap::new(),
        });
        {
            let week = boinc_week::tests::document(now);
            let week = boinc_week::parse(&serde_json::to_vec(&week).unwrap(), now).unwrap();
            a.boinc_week.lock().unwrap().put(week, now).unwrap();
        }
        let guest = |vmid, kind: &str, name: &str, node: &str| PveGuest {
            vmid,
            kind: kind.into(),
            name: name.into(),
            node: node.into(),
            status: "running".into(),
            ..PveGuest::default()
        };
        {
            let mut h = a.hosts.lock().unwrap();
            h.put(
                HostStats {
                    schema: 1,
                    host: "pve-lab".into(),
                    collected_at: now,
                    resources: vec![
                        guest(912, "lxc", "usnm-ocrdash", "pve-lab"),
                        guest(915, "lxc", "usnm-release", "pve-lab"),
                        guest(905, "qemu", "usnm-gpu1", "pve-lab"),
                    ],
                    pools: vec![Pool {
                        name: "tank".into(),
                        health: "ONLINE".into(),
                        status_x: "pool 'tank' is healthy".into(),
                        ..Pool::default()
                    }],
                    datasets: vec![Dataset {
                        name: "tank/ocr/scans".into(),
                        ..Dataset::default()
                    }],
                    ..HostStats::default()
                },
                now,
            );
            h.put(
                HostStats {
                    schema: 1,
                    host: "pve".into(),
                    collected_at: now,
                    resources: vec![guest(930, "lxc", "usnm-boinc", "pve")],
                    ..HostStats::default()
                },
                now,
            );
        }
        {
            let mut n = a.nodes.lock().unwrap();
            let node = &mut n.nodes[0];
            node.last_ok = Some(now);
            node.status = Some(WorkerStatus {
                node_id: "usnm-ocr-node3".into(),
                started_at: now,
                now,
                scan_cache_url: Some("http://pve-lab.lab.example:8390".into()),
                routes: [("scan".to_owned(), "http://192.0.2.11:8390".to_owned())].into(),
                recent: vec![Completion {
                    doc_id: "sn1_1890-01-01_ed-1_seq-1".into(),
                    outcome: "done".into(),
                    scan: "/tank/ocr/scans/sn1.jp2".into(),
                    finished_at: now,
                    started_at: now,
                    ..Completion::default()
                }],
                queues: Some(QueueStats {
                    checked_at: now,
                    dead_letters: vec![DeadLetterView {
                        message_id: "m1".into(),
                        node: "usnm-ocr-node3".into(),
                        error: "timed out reaching ocr.lab.example".into(),
                        ..DeadLetterView::default()
                    }],
                    ..QueueStats::default()
                }),
                ..WorkerStatus::default()
            });
        }
        a.ssets.lock().unwrap().put(
            "usnm-ocr-node4",
            sset::SsetStatus {
                unit: "usnm-sset.service".into(),
                active: "active".into(),
                current_volume: Some("/srv/usnm/sset/vol-1".into()),
                ..sset::SsetStatus::default()
            },
            now,
        );
        let mut snap = pipeline::tests::fixture(now);
        snap["stages"][0]["id"] = "local_usnm-ocr-node3_completed_hour".into();
        snap["stages"][0]["detail"] = "read /data/scans/status-full.json on pve-lab".into();
        snap["issues"][0]["code"] = "usnm-ocr-node3-stale".into();
        snap["issues"][0]["detail"] =
            "tank/ocr/scans/index-full.jsonl from [2001:db8::7]:8381".into();
        let snap_path = dir.join("pipeline.json");
        std::fs::write(&snap_path, serde_json::to_vec(&snap).unwrap()).unwrap();
        *a.pipeline.lock().unwrap() = pipeline::Pipeline::new(Some(snap_path), 900);
        a.poll_files();
        a
    }

    /// What must never reach the internet.
    fn leaks(body: &str) -> Vec<String> {
        let mut found: Vec<String> = [
            "pve",
            "lab.example",
            "CT 9",
            "VM 9",
            "usnm-ocr-node",
            "/tank",
            "tank/",
            "/var/",
            "/srv/",
            "/etc/",
            "/tmp/",
            "portal.azure",
            "subscriptions",
            "192.0.2.",
            "198.51.100.",
            "usnm-ocrdash",
            "usnm-release",
            "usnm-sset.service",
            "seed.env",
            // Any BOINC account name or host id.
            "tgoodyear",
            "boinc-test",
            "boinc-volunteer",
            "Issue559",
            "userid",
            "hostid",
            "user_id",
            "host_id",
        ]
        .iter()
        .filter(|p| body.contains(*p))
        .map(|p| (*p).to_owned())
        .collect();
        // Any dotted quad at all.
        let b = body.as_bytes();
        for i in 0..b.len() {
            if !body.is_char_boundary(i)
                || (i > 0 && (b[i - 1].is_ascii_digit() || b[i - 1] == b'.'))
            {
                continue;
            }
            let rest = &body[i..];
            let quad: String = rest
                .chars()
                .take_while(|c| c.is_ascii_digit() || *c == '.')
                .collect();
            let parts: Vec<&str> = quad.trim_end_matches('.').split('.').collect();
            if parts.len() == 4 && parts.iter().all(|p| p.parse::<u8>().is_ok()) {
                found.push(quad);
            }
        }
        found
    }

    #[tokio::test]
    async fn the_public_view_names_no_host_container_path_or_address() {
        let dir = tempfile::tempdir().unwrap();
        let a = realistic(dir.path());
        // The fixture has them all on the LAN.
        let (s, lan) = call(a.clone(), "198.51.100.50", "GET", "/", "").await;
        assert_eq!(s, StatusCode::OK);
        for p in [
            "pve-lab",
            "CT 912",
            "/tank",
            "portal.azure",
            "usnm-ocr-node3",
        ] {
            assert!(lan.contains(p), "the LAN page lacks {p}");
        }
        for uri in [
            "/",
            "/api/view.json",
            "/api/pipeline.json",
            "/api/fetch.json",
        ] {
            let ((s, body), _) =
                call_on(public_router(a.clone()), "203.0.113.3", "GET", uri, "").await;
            assert_eq!(s, StatusCode::OK, "{uri}");
            let found = leaks(&body);
            assert!(found.is_empty(), "{uri} shows {found:?}");
        }
        let ((_, page), _) = call_on(public_router(a.clone()), "203.0.113.3", "GET", "/", "").await;
        // The public page is the overview: six sections, in order, and
        // none of the operational panels.
        let at = |id: &str| {
            page.find(&format!("id=\"{id}\""))
                .unwrap_or_else(|| panic!("no {id}"))
        };
        let order = [
            "collection",
            "fetching",
            "volunteers",
            "results",
            "accuracy",
            "throughput",
        ];
        assert!(order.windows(2).all(|w| at(w[0]) < at(w[1])));
        assert_eq!(page.matches("<section").count(), order.len());
        for gone in [
            "Operational details",
            "step-throughput",
            "Across the ecosystem",
            "replica",
            "workunit",
            "controller",
            "bridge",
            "scan server",
            "OCR node",
            // App ids: the page names kinds of job in words.
            "usnm_",
        ] {
            assert!(!page.contains(gone), "the public page shows {gone}");
        }
        // The BOINC week: as counts, its jobs in words.
        assert_eq!(page.matches("<svg class=\"wk wide\"").count(), 3);
        assert_eq!(page.matches("<svg class=\"wk narrow\"").count(), 3);
        assert!(page.contains("AI snippet reading"));
        assert!(page.contains("jobs checking quality with an AI vision model"));
        // The LAN keeps the operational panels under the same overview.
        let (_, lan) = call(a.clone(), "198.51.100.50", "GET", "/", "").await;
        assert!(lan.contains("id=\"volunteers\""));
        assert!(lan.contains("Operational details"));
        let ((_, p), _) = call_on(
            public_router(a.clone()),
            "203.0.113.3",
            "GET",
            "/api/pipeline.json",
            "",
        )
        .await;
        assert!(p.contains("local_worker1_completed_hour"), "{p}");
    }

    #[tokio::test]
    async fn the_public_listener_serves_reads_only_and_lets_them_be_cached() {
        let dir = tempfile::tempdir().unwrap();
        let a = app(dir.path());
        let send = |method: &str, uri: &str| {
            let r = public_router(a.clone()).layer(MockConnectInfo(
                "203.0.113.3:40000".parse::<SocketAddr>().unwrap(),
            ));
            let req = HttpRequest::builder()
                .method(method)
                .uri(uri)
                .body(Body::from("{}"))
                .unwrap();
            async move { r.oneshot(req).await.unwrap() }
        };
        for uri in [
            "/",
            "/api/view.json",
            "/api/pipeline.json",
            "/api/fetch.json",
        ] {
            for m in ["GET", "HEAD"] {
                let r = send(m, uri).await;
                assert_eq!(r.status(), StatusCode::OK, "{m} {uri}");
                assert_eq!(
                    r.headers()[header::CACHE_CONTROL],
                    "public, max-age=60",
                    "{m} {uri}"
                );
            }
        }
        for m in ["GET", "HEAD"] {
            let r = send(m, "/og.png").await;
            assert_eq!(r.status(), StatusCode::OK, "{m} /og.png");
            assert_eq!(r.headers()[header::CONTENT_TYPE], "image/png");
            assert_eq!(r.headers()[header::CACHE_CONTROL], "public, max-age=86400");
        }
        // The card's image: a 1200x630 PNG under 300 KB.
        assert_eq!(&OG_IMAGE[..8], b"\x89PNG\r\n\x1a\n");
        assert_eq!(&OG_IMAGE[16..24], &[0, 0, 4, 176, 0, 0, 2, 118]);
        assert!(OG_IMAGE.len() < 300_000);
        for (m, uri, want) in [
            ("POST", "/og.png", StatusCode::METHOD_NOT_ALLOWED),
            ("GET", "/og.svg", StatusCode::NOT_FOUND),
            ("PUT", "/api/host/pve", StatusCode::NOT_FOUND),
            ("PUT", "/api/sset/sset", StatusCode::NOT_FOUND),
            ("GET", "/api/host/pve", StatusCode::NOT_FOUND),
            ("GET", "/api/hosts.json", StatusCode::NOT_FOUND),
            ("GET", "/api/nodes.json", StatusCode::NOT_FOUND),
            ("GET", "/api/next.json", StatusCode::NOT_FOUND),
            ("POST", "/", StatusCode::METHOD_NOT_ALLOWED),
            ("PUT", "/api/view.json", StatusCode::METHOD_NOT_ALLOWED),
            ("DELETE", "/api/fetch.json", StatusCode::METHOD_NOT_ALLOWED),
        ] {
            let r = send(m, uri).await;
            assert_eq!(r.status(), want, "{m} {uri}");
            assert_eq!(r.headers()[header::CACHE_CONTROL], "no-store", "{m} {uri}");
        }
        // The LAN listener keeps its headers.
        let r = router(a.clone())
            .layer(MockConnectInfo(
                "198.51.100.50:40000".parse::<SocketAddr>().unwrap(),
            ))
            .oneshot(HttpRequest::builder().uri("/").body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(r.headers()[header::CACHE_CONTROL], "no-store");
    }

    #[tokio::test]
    async fn the_public_page_has_a_link_preview_card_and_the_lan_page_none() {
        let dir = tempfile::tempdir().unwrap();
        let a = app(dir.path());
        let (_, public) = call_on(public_router(a.clone()), "203.0.113.9", "GET", "/", "")
            .await
            .0;
        for tag in [
            r#"<meta name="description" content=""#,
            r#"<meta property="og:type" content="website">"#,
            r#"<meta property="og:url" content="https://ocr.usnewsmap.com/">"#,
            r#"<meta property="og:image" content="https://ocr.usnewsmap.com/og.png">"#,
            r#"<meta property="og:image:width" content="1200">"#,
            r#"<meta property="og:image:height" content="630">"#,
            r#"<meta property="og:image:alt" content=""#,
            r#"<meta name="twitter:card" content="summary_large_image">"#,
            r#"<meta name="twitter:image" content="https://ocr.usnewsmap.com/og.png">"#,
            r#"<meta name="twitter:image:alt" content=""#,
            r#"<meta property="og:title" content="US News Map: OCR status">"#,
            r#"<meta name="twitter:title" content="US News Map: OCR status">"#,
            r#"<meta property="og:site_name" content="US News Map">"#,
            r#"<meta property="og:description" content=""#,
            r#"<meta name="twitter:description" content=""#,
        ] {
            assert!(public.contains(tag), "{tag}");
        }
        assert!(leaks(&public).is_empty(), "{:?}", leaks(&public));
        let (_, lan) = call(a, "198.51.100.50", "GET", "/", "").await;
        assert!(!lan.contains("og:") && !lan.contains("twitter:"));
    }
}
