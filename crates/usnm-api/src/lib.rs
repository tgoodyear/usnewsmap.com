//! US News Map public search API (06).

use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

use arc_swap::{ArcSwap, ArcSwapOption};
use axum::extract::{ConnectInfo, Request, State};
use axum::http::{header, HeaderValue, Method};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post, MethodRouter, Route};
use axum::Router;
use moka::future::Cache;
use tokio::sync::{Mutex, OwnedMutexGuard, Semaphore};
use tower::layer::layer_fn;
use tower::{service_fn, Layer, ServiceExt};
use tower_http::compression::predicate::{DefaultPredicate, NotForContentType, Predicate};
use tower_http::compression::CompressionLayer;
use tower_http::cors::{AllowOrigin, CorsLayer};
use tower_http::set_header::SetResponseHeaderLayer;
use usnm_search::SearchBackend;
use usnm_store::ObjectStore;

pub mod config;
pub(crate) mod edge;
pub mod error;
pub mod flights;
pub mod layout_index;
pub mod loc_alto;
mod mcp;
pub mod ocr_requests;
pub mod openapi;
pub mod prewarm;
pub mod ratelimit;
pub mod refdata;
mod routes;
pub mod searcher_metrics;
pub mod searchlog;
pub mod site;
pub mod status;
pub mod telemetry;
pub mod version;
pub mod versions;
pub mod word_feedback;

use config::Config;
use error::ApiError;
use ratelimit::Limiter;
use refdata::{Current, RefData};

/// One published version: its reference data and the backend that serves its
/// index set. Swapped atomically so a request never mixes versions.
pub struct Snapshot {
    pub refdata: RefData,
    pub backend: Arc<dyn SearchBackend>,
    /// The version names a Congress set this API would search, but it
    /// couldn't be loaded or prepared, so the snapshot serves without it
    /// (#229). A refresh of the same version tries it again
    /// ([`reload_if_changed`]), so a one-off engine error doesn't turn
    /// Congress search off on this replica for the version's whole life.
    pub congress_dropped: bool,
    /// The index of LoC's ALTO this version is served with (#1907): the
    /// label named after the version, when `USNM_LOC_ALTO_DIR` has one.
    /// Held here and not in [`AppState`] so that a request reads the index
    /// of the version it captured. Shared by the snapshots of one version
    /// (a same-version reload), so what was decided for the version, a
    /// refusal included, holds for as long as the version is loaded.
    pub loc_alto: Arc<loc_alto::Pinned>,
}

/// How a snapshot's search backend is obtained.
pub enum Engine {
    /// Load exactly the JSONL indexes the version names from `{dir}/{id}.jsonl`.
    Memory { indexes_dir: PathBuf },
    /// A shared engine (Quickwit): the index set travels with the reference data.
    Shared(Arc<dyn SearchBackend>),
}

/// Why a version couldn't be loaded.
#[derive(Debug)]
pub enum LoadError {
    /// The search engine has no index the version needs: Quickwit's
    /// metastore (on Blob or a local directory) or the memory engine's
    /// index directory lacks it. A Congress index that's missing never
    /// holds a version back (#229), so it isn't one of these.
    MissingIndex(String),
    Other(String),
}

impl std::fmt::Display for LoadError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::MissingIndex(id) => write!(f, "the search engine has no index `{id}`"),
            Self::Other(e) => f.write_str(e),
        }
    }
}

impl From<String> for LoadError {
    fn from(e: String) -> Self {
        Self::Other(e)
    }
}

impl From<usnm_search::SearchError> for LoadError {
    fn from(e: usnm_search::SearchError) -> Self {
        match e {
            usnm_search::SearchError::MissingIndex(id) => Self::MissingIndex(id),
            e => Self::Other(e.to_string()),
        }
    }
}

/// Builds snapshots from the reference store (Blob or a local directory).
pub struct Loader {
    pub reference: Arc<dyn ObjectStore>,
    pub engine: Engine,
    /// `USNM_CONGRESS_SEARCH` ([`Config::congress_search`], #229), applied
    /// before a version's Congress index set is loaded or prepared, so
    /// switching it off keeps a broken Congress index from holding back the
    /// newspapers.
    pub congress_search: bool,
}

impl Loader {
    pub async fn current(&self) -> Result<Current, String> {
        refdata::read_current(self.reference.as_ref()).await
    }

    /// The snapshot for whatever `current.json` names now.
    pub async fn snapshot(&self) -> Result<Snapshot, LoadError> {
        let current = self.current().await?;
        self.load(current).await
    }

    pub async fn load(&self, current: Current) -> Result<Snapshot, LoadError> {
        let mut refdata = RefData::load_for(self.reference.as_ref(), current).await?;
        // The setting applies before the Congress set is loaded or prepared,
        // which only the set the version will search is (#229).
        refdata.congress_search = self.congress_search;
        let congress = refdata.congress_index_set();
        let (backend, congress_loaded): (Arc<dyn SearchBackend>, Result<(), LoadError>) =
            match &self.engine {
                Engine::Shared(b) => (b.clone(), Ok(())),
                Engine::Memory { indexes_dir } => {
                    let dir = indexes_dir.clone();
                    let mut ids = refdata.current.indexes.clone();
                    if let Some(ja) = &refdata.current.ja {
                        ids.extend(ja.indexes.iter().cloned());
                    }
                    let congress_ids = congress
                        .as_ref()
                        .map(|c| c.ids().to_vec())
                        .unwrap_or_default();
                    tokio::task::spawn_blocking(move || {
                        let mut backend = usnm_search::memory::MemoryBackend::new();
                        add_memory_indexes(&mut backend, &dir, &ids)?;
                        // On their own: a Congress index that won't load
                        // leaves the newspapers' (#229).
                        let congress = add_memory_indexes(&mut backend, &dir, &congress_ids);
                        Ok::<_, LoadError>((Arc::new(backend) as Arc<dyn SearchBackend>, congress))
                    })
                    .await
                    .map_err(|e| e.to_string())??
                }
            };
        let set = refdata.index_set();
        backend.prepare(&set).await?;
        // A version goes live only with its Japanese index searchable too.
        if let Some(ja) = refdata.ja_index_set() {
            backend.prepare(&ja).await?;
        }
        // Its Congress index, when it has one, goes live only when it's
        // searchable, but never holds back the newspapers (#229).
        let mut congress_dropped = false;
        if let Some(congress) = congress {
            let ready = match congress_loaded {
                Ok(()) => backend.prepare(&congress).await.map_err(LoadError::from),
                Err(e) => Err(e),
            };
            if let Err(e) = ready {
                tracing::warn!(
                    version = refdata.version(),
                    error = %e,
                    "the Congress index set isn't searchable; serving the version without it"
                );
                refdata.current.congress = None;
                congress_dropped = true;
            }
        }
        Ok(Snapshot {
            refdata,
            backend,
            congress_dropped,
            loc_alto: Arc::default(),
        })
    }
}

/// Gives `snapshot` the index of LoC's ALTO that its version's label names
/// ([`loc_alto::pin`]), off the async workers. Nothing to do without
/// `USNM_LOC_ALTO_DIR`, or once the snapshot has its index.
async fn pin_loc_alto(config: &Config, snapshot: &Arc<Snapshot>) -> Result<(), LoadError> {
    let Some(dir) = config.loc_alto_dir.clone() else {
        return Ok(());
    };
    let snapshot = snapshot.clone();
    tokio::task::spawn_blocking(move || {
        loc_alto::pin(Some(&dir), snapshot.refdata.version(), &snapshot.loc_alto);
    })
    .await
    .map_err(|e| e.to_string())?;
    Ok(())
}

/// Apply the settings that change how a version is searched to a snapshot
/// before it serves or warms up.
fn configure(config: &Config, snapshot: &mut Snapshot) {
    snapshot.refdata.american_stories_search = config.american_stories_search;
    if snapshot.refdata.american_stories_setting_ignored() {
        tracing::warn!(
            version = snapshot.refdata.version(),
            "USNM_AMERICAN_STORIES_SEARCH=false has no effect on this version: its indexes \
             search LoC's and American Stories' text in one field (text_layout 2 or 3)"
        );
    }
    snapshot.refdata.congress_search = config.congress_search;
    snapshot
        .refdata
        .set_page_language_filter(config.page_language_filter);
}

pub struct AppState {
    pub config: Config,
    pub snapshot: ArcSwap<Snapshot>,
    /// `None` disables hot reload.
    pub loader: Option<Loader>,
    /// Serialized responses keyed by `{index_version}|{endpoint}|{canonical}`.
    pub cache: Cache<String, Arc<Vec<u8>>>,
    /// Persistent response cache (06 §6.5), read on in-process misses.
    pub responses: Option<Arc<dyn ObjectStore>>,
    pub limiter: Option<Limiter>,
    /// Caps concurrent backend queries across all requests.
    pub permits: Semaphore,
    /// Response computations in flight, and the slots searches take.
    pub flights: flights::Flights,
    /// The pipeline status document (`/v1/status`).
    pub status: status::StatusService,
    pub metrics: telemetry::Metrics,
    /// Where `/v1/beacon` forwards the web app's page views; `None` (no
    /// Application Insights) accepts and drops them.
    pub page_views: Option<usnm_telemetry::PageViews>,
    /// Set while the first version warms up after a start: `/readyz` says
    /// not ready (see [`spawn_startup_warm_up`]).
    pub warming: AtomicBool,
    /// Pages of `/sitemap-pages.xml` whose view, served in the named
    /// release, had no text to show (a later line job's reading is the
    /// newest stored, say): the sitemap leaves them out until the view
    /// serves text again or the release changes.
    pub unindexed_pages: std::sync::Mutex<(String, std::collections::HashSet<String>)>,
    /// An index the published version (`current.json`) needs that the
    /// search engine doesn't have, as the last reload found
    /// ([`reload_if_changed`]). The replica keeps serving the version it
    /// has, but a restart couldn't load any: with
    /// `USNM_READY_REQUIRES_PUBLISHED_INDEXES`, `/readyz` says not ready.
    pub missing_index: ArcSwapOption<String>,
    /// Runs the warm-ups one at a time (see [`WarmUps`]).
    pub(crate) warm_ups: WarmUps,
    /// The anonymous search log (`None` records nothing).
    pub search_log: Option<Arc<searchlog::SearchLog>>,
    /// Page ids from qualifying hit responses, for on-prem OCR. `None`
    /// disables the request path.
    pub ocr_requests: Option<Arc<ocr_requests::OcrRequests>>,
    /// Readers' per-word marks (`/v1/word-feedback`). `None` answers 503.
    pub word_feedback: Option<Arc<word_feedback::WordFeedback>>,
    /// The curated store, read for `/v1/pages/{doc_id}/layout`. `None`
    /// makes every page's layout a 404.
    pub alto: Option<Arc<dyn ObjectStore>>,
    /// Which pages have stored ALTO, listed in the background (`links.layout`).
    pub layout_ids: layout_index::LayoutIndex,
    /// The layout builds in flight and the permits that bound them.
    pub(crate) layouts: routes::layout::Builds,
    /// `/v1/openapi.json`'s body, built on its first request.
    pub(crate) openapi: std::sync::OnceLock<Arc<Vec<u8>>>,
    pub(crate) sitemap: site::sitemap::Service,
    pub(crate) previews: site::social::Service,
}

impl AppState {
    pub fn new(config: Config, backend: Arc<dyn SearchBackend>, refdata: RefData) -> Self {
        Self::with_loader(
            config,
            Snapshot {
                refdata,
                backend,
                congress_dropped: false,
                loc_alto: Arc::default(),
            },
            None,
        )
    }

    pub fn with_loader(config: Config, mut snapshot: Snapshot, loader: Option<Loader>) -> Self {
        configure(&config, &mut snapshot);
        let cache = Cache::builder()
            .max_capacity(config.cache_bytes)
            .weigher(|k: &String, v: &Arc<Vec<u8>>| {
                u32::try_from(k.len() + v.len()).unwrap_or(u32::MAX)
            })
            .time_to_live(Duration::from_secs(24 * 3600))
            .build();
        Self {
            limiter: config
                .rate_limit
                .map(|l| Limiter::new(l, config.client_address())),
            permits: Semaphore::new(config.backend_concurrency),
            flights: flights::Flights::new(config.compute_concurrency, config.search_queue),
            status: status::StatusService::new(status::PipelineSource::None, config.status_refresh),
            config,
            snapshot: ArcSwap::from_pointee(snapshot),
            loader,
            cache,
            responses: None,
            metrics: telemetry::Metrics::global(),
            page_views: None,
            warming: AtomicBool::new(false),
            unindexed_pages: Default::default(),
            missing_index: ArcSwapOption::empty(),
            warm_ups: WarmUps::default(),
            search_log: None,
            ocr_requests: None,
            word_feedback: None,
            alto: None,
            layout_ids: layout_index::LayoutIndex::default(),
            layouts: routes::layout::Builds::default(),
            openapi: std::sync::OnceLock::new(),
            sitemap: site::sitemap::Service::default(),
            previews: site::social::Service::default(),
        }
    }

    pub fn with_response_store(mut self, store: Arc<dyn ObjectStore>) -> Self {
        self.responses = Some(store);
        self
    }

    /// Record visitors' searches in `log` (see [`searchlog`]).
    pub fn with_search_log(mut self, log: Arc<searchlog::SearchLog>) -> Self {
        self.search_log = Some(log);
        self
    }

    pub fn with_ocr_requests(mut self, requests: Arc<ocr_requests::OcrRequests>) -> Self {
        self.ocr_requests = Some(requests);
        self
    }

    /// Accept readers' per-word marks (`/v1/word-feedback`) into `feedback`.
    pub fn with_word_feedback(mut self, feedback: Arc<word_feedback::WordFeedback>) -> Self {
        self.word_feedback = Some(feedback);
        self
    }

    /// Serve the version loaded now with LoC's ALTO
    /// (`/v1/pages/{doc_id}/alto` and `/words`) from the packs `index`
    /// covers. A deployment's index comes from the release's label
    /// ([`loc_alto::pin`]); this is for a state built around one index.
    pub fn with_loc_alto(self, index: Arc<usnm_store::pack::PackIndex>) -> Self {
        self.snapshot.load().loc_alto.set(index);
        self
    }

    /// Serve page layouts (`/v1/pages/{doc_id}/layout`) from the ALTO in `store`.
    pub fn with_alto_store(mut self, store: Arc<dyn ObjectStore>) -> Self {
        self.alto = Some(store);
        self
    }

    /// Read the pipeline state (read-only) for `/v1/status`.
    pub fn with_pipeline(mut self, source: status::PipelineSource) -> Self {
        self.status = status::StatusService::new(source, self.config.status_refresh);
        self
    }

    /// Forward the web app's page views (`/v1/beacon`) to Application Insights.
    pub fn with_page_views(mut self, page_views: Option<usnm_telemetry::PageViews>) -> Self {
        self.page_views = page_views;
        self
    }

    /// Record metrics with these instruments instead of the global meter's.
    pub fn with_metrics(mut self, metrics: telemetry::Metrics) -> Self {
        self.metrics = metrics;
        self
    }
}

/// The routes under `/v1` (and `/api/v1`). `/v1/openapi.json` describes
/// each, except [`openapi::INTERNAL`]'s.
pub fn v1_routes() -> Vec<(&'static str, MethodRouter<Arc<AppState>>)> {
    vec![
        ("/meta", get(routes::meta)),
        ("/places", get(routes::places)),
        ("/titles", get(routes::titles)),
        ("/titles/{lccn}", get(routes::title)),
        ("/aggregate", get(routes::aggregate)),
        ("/hits", get(routes::hits)),
        ("/days", get(routes::days)),
        ("/coverage", get(routes::coverage)),
        ("/status", get(routes::status)),
        ("/versions", get(routes::versions)),
        ("/openapi.json", get(openapi::openapi)),
        ("/pages/{doc_id}/layout", get(routes::layout)),
        ("/pages/{doc_id}/alto", get(routes::page_alto)),
        ("/pages/{doc_id}/words", get(routes::page_words)),
        ("/beacon", post(routes::beacon)),
        ("/search-report", post(routes::search_report)),
        ("/word-feedback", post(routes::word_feedback)),
    ]
}

pub fn app(state: Arc<AppState>) -> Router {
    let origins: Vec<HeaderValue> = state
        .config
        .allowed_origins
        .iter()
        .filter_map(|o| HeaderValue::from_str(o).ok())
        .collect();
    let cors = CorsLayer::new()
        .allow_origin(AllowOrigin::list(origins))
        .allow_methods([Method::GET])
        // A page's text says where it came from in these (#1907).
        .expose_headers([
            routes::page_text::RELEASE_HEADER,
            routes::page_text::SOURCE_HEADER,
            routes::page_text::ENGINE_HEADER,
        ]);

    let v1 = v1_routes()
        .into_iter()
        .fold(Router::new(), |r, (path, method)| r.route(path, method))
        .route_layer(middleware::from_fn_with_state(state.clone(), rate_limit))
        // Unknown API paths are problem details, never the site's index.
        .fallback(|| async { ApiError::NotFound("no such endpoint".to_owned()) });

    let site = state.config.site_dir.clone();
    let hosts = Arc::new(site::RedirectHosts {
        site: state.config.site_host.clone(),
        api: state.config.api_host.clone(),
    });
    let mut router = Router::new()
        .route("/healthz", get(|| async { "ok" }))
        .route("/readyz", get(routes::readyz))
        .nest("/v1", v1.clone())
        // Kept for clients that used the same-origin `/api/v1` prefix.
        .nest("/api/v1", v1)
        .route_layer(middleware::from_fn(telemetry::record_route))
        .with_state(state.clone());
    if let Some(dir) = site {
        router = router.fallback_service(site::router(dir, state.clone()));
    }
    router = router.merge(mcp::router(state.clone()));
    // Inside the header layers, so redirects carry the security headers too.
    router = router.layer(middleware::from_fn_with_state(hosts, site::www_redirect));
    for (name, value) in site::SECURITY_HEADERS {
        router = router.layer(SetResponseHeaderLayer::if_not_present(
            header::HeaderName::from_static(name),
            HeaderValue::from_static(value),
        ));
    }
    // The REST/site CORS policy (GET-only) sits outside the redirect and header
    // layers so redirects carry it too. MCP has its own POST/preflight policy.
    let cors_except_mcp = layer_fn(move |plain: Route| {
        let with_cors = cors.layer(plain.clone());
        service_fn(move |req: Request| {
            let (plain, with_cors) = (plain.clone(), with_cors.clone());
            async move {
                if mcp::is_mcp_path(req.uri().path()) {
                    plain.oneshot(req).await
                } else {
                    with_cors.oneshot(req).await
                }
            }
        })
    });
    router
        .layer(cors_except_mcp)
        .layer(CompressionLayer::new().compress_when(
            DefaultPredicate::new().and(NotForContentType::new("application/vnd.pmtiles")),
        ))
        // One span per request with the route template, never the path or
        // query: query strings carry search text (09 §9.4.2).
        .layer(middleware::from_fn_with_state(state, telemetry::track))
}

async fn rate_limit(State(state): State<Arc<AppState>>, req: Request, next: Next) -> Response {
    if let Some(limiter) = &state.limiter {
        let peer = req
            .extensions()
            .get::<ConnectInfo<SocketAddr>>()
            .map(|c| c.0.ip());
        if let Err(wait) = limiter.check(req.headers(), peer) {
            return ApiError::RateLimited(wait).into_response();
        }
    }
    next.run(req).await
}

/// Add the named JSONL indexes to an in-memory backend.
fn add_memory_indexes(
    backend: &mut usnm_search::memory::MemoryBackend,
    dir: &std::path::Path,
    ids: &[String],
) -> Result<(), LoadError> {
    use std::io::BufRead;
    for id in ids {
        let path = dir.join(format!("{id}.jsonl"));
        let file = std::fs::File::open(&path).map_err(|e| match e.kind() {
            std::io::ErrorKind::NotFound => LoadError::MissingIndex(id.clone()),
            _ => LoadError::Other(format!("{}: {e}", path.display())),
        })?;
        let mut docs = Vec::new();
        for line in std::io::BufReader::new(file).lines() {
            let line = line.map_err(|e| format!("{}: {e}", path.display()))?;
            docs.push(
                serde_json::from_str::<usnm_search::PageDoc>(&line)
                    .map_err(|e| format!("{}: {e}", path.display()))?,
            );
        }
        tracing::info!(index = %id, docs = docs.len(), "loaded memory index");
        backend.add_index(id, docs);
    }
    Ok(())
}

/// If `current.json` names a different version than the one serving, build
/// the new snapshot, warm it up and swap it in atomically. Returns whether it
/// swapped. The old version serves until the swap; a warm-up that fails or
/// runs out of budget is logged and the swap goes ahead.
///
/// A load that fails because the search engine lacks one of the version's
/// indexes is kept in [`AppState::missing_index`] until a reload succeeds
/// (or `current.json` names the serving version again); other failures leave
/// it as it was.
pub async fn reload_if_changed(state: &Arc<AppState>) -> Result<bool, String> {
    let Some(loader) = &state.loader else {
        return Ok(false);
    };
    let result = reload(state, loader).await;
    match &result {
        Ok(true) => state.metrics.reload("published"),
        Ok(false) => {}
        Err(_) => state.metrics.reload("failed"),
    }
    match &result {
        Ok(_) => state.missing_index.store(None),
        Err(LoadError::MissingIndex(id)) => state.missing_index.store(Some(Arc::new(id.clone()))),
        Err(LoadError::Other(_)) => {}
    }
    result.map_err(|e| e.to_string())
}

async fn reload(state: &Arc<AppState>, loader: &Loader) -> Result<bool, LoadError> {
    let next = loader.current().await?;
    let serving = state.snapshot.load_full();
    if next.index_version == serving.refdata.version() {
        // A version's language filter is fixed (05 §5.5.8): cached
        // responses are keyed by the version alone.
        if next.page_language != serving.refdata.current.page_language {
            tracing::warn!(
                version = %next.index_version,
                serving = ?serving.refdata.current.page_language,
                published = ?next.page_language,
                "current.json changed page_language without a new version; ignored \
                 (roll back to a version without page languages instead)"
            );
            // Nor reloaded for a dropped Congress set: the new snapshot
            // would take the changed mode under the same cache keys.
            return Ok(false);
        }
        // A label written for the version since it went live (#1907).
        pin_loc_alto(&state.config, &serving).await?;
        // The same version: worth another load only to bring back a Congress
        // set it dropped (#229). It goes live only if that set is searchable
        // now, and without a warm-up: the version's newspaper searches are
        // already warm, under the same keys.
        if !serving.congress_dropped {
            return Ok(false);
        }
        let mut snapshot = loader.load(next).await?;
        if snapshot.congress_dropped {
            return Ok(false);
        }
        configure(&state.config, &mut snapshot);
        // The same version, so the same index of LoC's ALTO, or the same
        // refusal of its label.
        snapshot.loc_alto = serving.loc_alto.clone();
        tracing::info!(
            version = snapshot.refdata.version(),
            "the Congress index set is searchable now"
        );
        state.snapshot.store(Arc::new(snapshot));
        return Ok(true);
    }
    let mut snapshot = loader.load(next).await?;
    configure(&state.config, &mut snapshot);
    let snapshot = Arc::new(snapshot);
    // Before the swap: the version goes live with its own index of LoC's
    // ALTO, or with none, and never with the last version's.
    pin_loc_alto(&state.config, &snapshot).await?;
    // Held through the swap, so a searcher restart's warm-up waiting for
    // its turn warms the new version.
    let _turn = state.warm_ups.claim().turn().await;
    prewarm::run(state, snapshot.clone(), prewarm::Trigger::Publish).await;
    tracing::info!(
        version = snapshot.refdata.version(),
        american_stories = snapshot.refdata.searches_american_stories(),
        "publishing new index version"
    );
    state.snapshot.store(snapshot);
    Ok(true)
}

/// Warm up the serving version after a start, reporting not ready until it
/// finishes or `config.ready_cap` passes. The default cap is past the
/// warm-up's budget, so in a rollout the old revision keeps the traffic
/// until this replica is warm. Past the cap (a hung warm-up, or a short cap
/// set where nothing else serves) the replica becomes ready and the warm-up
/// carries on within its own budget.
pub fn spawn_startup_warm_up(state: Arc<AppState>) -> tokio::task::JoinHandle<()> {
    state.warming.store(true, Ordering::Relaxed);
    let claim = state.warm_ups.claim();
    tokio::spawn(async move {
        let run = tokio::spawn({
            let state = state.clone();
            async move {
                let _turn = claim.turn().await;
                let snapshot = state.snapshot.load_full();
                prewarm::run(&state, snapshot, prewarm::Trigger::Startup).await
            }
        });
        if tokio::time::timeout(state.config.ready_cap, run)
            .await
            .is_err()
        {
            tracing::warn!(
                cap_ms = state.config.ready_cap.as_millis() as u64,
                "warm-up still running at the readiness cap; reporting ready"
            );
        }
        state.warming.store(false, Ordering::Relaxed);
    })
}

/// Runs the warm-ups one at a time, whatever started them: a start, a
/// publish or a searcher restart (06 §6.5): two at once would only take
/// turns on the warm-up's one computation slot, and a restart's run must
/// come after a run that may have searched the old searcher. Each waits for
/// its turn, first come first served, and none is dropped, except that a
/// searcher restart seen while another restart's warm-up is still waiting
/// shares that one: at most one waits.
#[derive(Default)]
pub(crate) struct WarmUps {
    turn: Arc<Mutex<()>>,
    /// Set from a searcher restart until its warm-up's turn comes.
    restart_waiting: AtomicBool,
}

/// A place in [`WarmUps`]' line: the turn itself if it was free, else the
/// wait for it.
enum Claim {
    Now(OwnedMutexGuard<()>),
    Wait(Arc<Mutex<()>>),
}

impl WarmUps {
    /// Take the turn now if no warm-up holds it (and none is waiting for it),
    /// so a warm-up claimed before another is spawned runs first.
    fn claim(&self) -> Claim {
        match self.turn.clone().try_lock_owned() {
            Ok(turn) => Claim::Now(turn),
            Err(_) => Claim::Wait(self.turn.clone()),
        }
    }
}

impl Claim {
    /// The turn, held while the warm-up runs.
    async fn turn(self) -> OwnedMutexGuard<()> {
        match self {
            Self::Now(turn) => turn,
            Self::Wait(turn) => turn.lock_owned().await,
        }
    }
}

/// Warm up the serving version again after the searcher restarted under
/// this running replica (its own app, #267, or the sidecar alone): the new
/// searcher's caches are empty. The replica stays ready; it is warm itself.
/// A restart seen while another warm-up runs (a start's, a publish's or an
/// earlier restart's) is warmed after it: that run may have searched the
/// searcher before it restarted. `None` when a restart's warm-up is already
/// waiting for its turn, which warms this one too.
pub fn spawn_searcher_warm_up(state: Arc<AppState>) -> Option<tokio::task::JoinHandle<()>> {
    if state.warm_ups.restart_waiting.swap(true, Ordering::AcqRel) {
        tracing::info!("the searcher restarted again; the warm-up waiting for its turn covers it");
        return None;
    }
    let claim = state.warm_ups.claim();
    if matches!(claim, Claim::Wait(_)) {
        tracing::info!("the searcher restarted during a warm-up; warming it again after that one");
    }
    Some(tokio::spawn(async move {
        let _turn = claim.turn().await;
        state
            .warm_ups
            .restart_waiting
            .store(false, Ordering::Release);
        let snapshot = state.snapshot.load_full();
        prewarm::run(&state, snapshot, prewarm::Trigger::SearcherRestart).await;
    }))
}

/// Poll `current.json` every `refresh_interval` (no-op without a loader), and
/// prune idle rate-limit buckets.
pub fn spawn_background(state: Arc<AppState>) {
    layout_index::spawn(state.clone());
    site::sitemap::spawn(state.clone());
    site::social::spawn(state.clone());
    tokio::spawn(async move {
        let mut tick = tokio::time::interval(state.config.refresh_interval);
        tick.tick().await;
        loop {
            tick.tick().await;
            if let Some(limiter) = &state.limiter {
                limiter.housekeeping();
            }
            if let Err(e) = reload_if_changed(&state).await {
                tracing::warn!(error = %e, "reload failed; keeping current version");
            }
        }
    });
}
