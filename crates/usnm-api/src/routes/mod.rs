mod aggregate;
mod beacon;
mod coverage;
mod days;
mod hits;
pub(crate) mod layout;
mod meta;
pub(crate) mod page_text;
mod scan_image;
mod search_report;
mod titles;
mod word_feedback;

pub use aggregate::aggregate;
pub(crate) use aggregate::{aggregate_for, aggregate_in, cache_key as aggregate_key};
pub use beacon::beacon;
pub(crate) use beacon::is_bot;
pub use coverage::coverage;
pub(crate) use coverage::coverage_in;
pub use days::days;
pub use hits::hits;
pub(crate) use hits::hits_for;
pub use layout::layout;
pub use meta::{meta, places, readyz};
pub(crate) use meta::{meta_body, places_in};
pub use page_text::{page_alto, page_words};
pub use search_report::search_report;
pub use titles::{title, titles};
pub use word_feedback::word_feedback;

/// The response schemas and accepted parameters `/v1/openapi.json` describes.
pub(crate) mod spec {
    pub(crate) use super::aggregate::{schema as aggregate, EXTRA_KEYS as AGGREGATE_KEYS};
    pub(crate) use super::computing_schema as computing;
    pub(crate) use super::coverage::{schema as coverage, KEYS as COVERAGE_KEYS};
    pub(crate) use super::days::{schema as days, EXTRA_KEYS as DAYS_KEYS, MAX_PLACES};
    pub(crate) use super::hits::{schema as hits, EXTRA_KEYS as HITS_KEYS, MAX_LIMIT};
    pub(crate) use super::layout::schema as layout;
    pub(crate) use super::meta::{meta_schema as meta, places_schema as places};
    pub(crate) use super::page_text::{schema as page_words, KEYS as PAGE_TEXT_KEYS};
    pub(crate) use super::titles::{title_schema as title, titles_schema as titles};
    pub(crate) use super::VERSION_KEYS;
}

use std::future::Future;
use std::io::Read;
use std::sync::Arc;
use std::time::Duration;

use axum::http::{header, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::Json;
use futures::{FutureExt, TryFutureExt};
use serde::Serialize;
use serde_json::json;
use sha2::{Digest, Sha256};
use tokio::time::Instant;
use usnm_store::ObjectStore;

use crate::error::ApiError;
use crate::flights::{Asker, Entry, Interest, Landing, Made, SearchSlot, Spot};
use crate::telemetry::ServedVersion;
use crate::version::{self, Pinning};
use crate::{AppState, Snapshot};

/// What a version-scoped response is computed from. Visitors' requests use
/// the serving snapshot and the computation limit (`compute_cap`); a warm-up
/// (`crate::prewarm`) passes the version about to be published and its own
/// limit.
pub(crate) struct Ctx {
    pub snap: Arc<Snapshot>,
    /// Limit on the computation and on each backend call in it, including
    /// the wait for a backend permit. Not how long a visitor waits: that is
    /// [`visitor_wait`].
    pub timeout: Duration,
    /// A warm-up, not a visitor: always compute on an in-process miss (so the
    /// search engine's caches fill too), and leave the request metrics alone.
    pub warm_up: bool,
    /// Recompute searches even when the response caches are warm.
    pub refresh_search: bool,
    /// Who the request is from, which decides its search's turn for a slot.
    pub asker: Asker,
}

impl Ctx {
    pub(crate) fn serving(state: &AppState) -> Self {
        Self {
            snap: state.snapshot.load_full(),
            timeout: state.config.compute_cap,
            warm_up: false,
            refresh_search: false,
            asker: Asker::Reader,
        }
    }
}

/// Bump when a response body's shape changes, so a new release never serves
/// persisted bodies written by an older one for the same index version.
/// 3: Japanese queries search the Japanese pages, and hits carry `ocr` (#139).
/// 4: snippets built from the page text, up to three per page (#126);
/// the aggregate lists newspapers and languages (#121).
/// 5: hits say when their snippets come from American Stories' text (#218).
/// 6: hits say which texts the query matches (`matched_in`), and the
/// aggregate counts the pages only American Stories' text finds (#218).
/// 7: without `lang`, an English query's baselines count English pages, and
/// the aggregate says which pages its baselines count (`baseline`, #237).
/// 8: a number joined to a fraction (`61½`) also finds its slash spellings,
/// `61 1/2` and `611/2`, so the same request now returns other pages (#1067).
/// 9: a Cherokee word also finds the words OCR makes of it in the first
/// Cherokee type (ᎾᏍᎩ finds ᏩᏍᎩ), so the same request returns other pages
/// (#1620).
/// 10: hits say which pages have a stored layout (`links.layout`, #2026).
/// 11: which texts a hit's words come from (`matched_in`) follows the scored
/// match when hits are sorted by relevance, so a search for words near each
/// other can name fewer texts than before (#2400).
/// Also bump it when `usnm_core::query_language`'s rule or word lists change:
/// they decide a search's baselines from its canonical request, so a body
/// cached under the old rule would be wrong under the new one. The same goes
/// for a change to which pages a canonical request finds: the cache key holds
/// the index version, not the API's.
pub(crate) const RESPONSE_FORMAT: u32 = 11;

/// A persistent-cache read slower than this is abandoned and the response computed.
const PERSISTED_READ_TIMEOUT: Duration = Duration::from_secs(2);

/// Largest decompressed body read back from the persistent cache.
const MAX_PERSISTED_BYTES: u64 = 64 * 1024 * 1024;

/// Object path for a cache key: `{index_version}/f{format}/{sha256(key)}.json.zst`.
/// Keys contain search text, so only their hash appears in the path.
pub(crate) fn persisted_path(serving: &str, key: &str) -> String {
    let digest: String = Sha256::digest(key.as_bytes())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    format!("{serving}/f{RESPONSE_FORMAT}/{digest}.json.zst")
}

async fn read_persisted(store: &dyn ObjectStore, path: &str) -> Option<Vec<u8>> {
    let bytes = match tokio::time::timeout(PERSISTED_READ_TIMEOUT, store.get(path)).await {
        Ok(Ok(found)) => found?,
        Ok(Err(e)) => {
            tracing::warn!(error = %e, "persistent cache read failed");
            return None;
        }
        Err(_) => {
            tracing::warn!("persistent cache read timed out");
            return None;
        }
    };
    let mut body = Vec::new();
    let decoded = zstd::stream::read::Decoder::new(bytes.as_slice())
        .and_then(|d| d.take(MAX_PERSISTED_BYTES + 1).read_to_end(&mut body));
    match decoded {
        // Only a complete JSON document counts as a hit.
        Ok(n)
            if (n as u64) <= MAX_PERSISTED_BYTES
                && serde_json::from_slice::<serde::de::IgnoredAny>(&body).is_ok() =>
        {
            Some(body)
        }
        Ok(_) => {
            tracing::warn!("persistent cache entry is invalid; recomputing");
            None
        }
        Err(e) => {
            tracing::warn!(error = %e, "persistent cache entry is corrupt");
            None
        }
    }
}

/// The warm-up's read of a response a cache already holds (06 §6.5): the
/// in-process cache's body for `key`, else the persistent cache's, which is
/// then kept in process. `None` when neither holds it. Nothing is computed
/// and no metric recorded: a warm-up isn't a visitor.
pub(crate) async fn read_cached(
    state: &AppState,
    serving: &str,
    key: &str,
) -> Option<Arc<Vec<u8>>> {
    if let Some(body) = state.cache.get(key).await {
        return Some(body);
    }
    let store = state.responses.as_ref()?;
    let body = Arc::new(read_persisted(store.as_ref(), &persisted_path(serving, key)).await?);
    state.cache.insert(key.to_owned(), body.clone()).await;
    Some(body)
}

/// Compress and store a computed body in the background; failures only log.
fn persist(store: Arc<dyn ObjectStore>, path: String, body: Arc<Vec<u8>>) {
    tokio::spawn(async move {
        let compressed =
            tokio::task::spawn_blocking(move || zstd::encode_all(body.as_slice(), 3)).await;
        let result = match compressed {
            Ok(Ok(bytes)) => store
                .put_new(&path, bytes, "application/zstd")
                .await
                .map_err(|e| e.to_string()),
            Ok(Err(e)) => Err(e.to_string()),
            Err(e) => Err(e.to_string()),
        };
        if let Err(e) = result {
            tracing::warn!(error = %e, "persistent cache write failed");
        }
    });
}

/// How one cached response is computed and waited for.
#[derive(Debug, Clone, Copy)]
pub(crate) struct Job {
    /// The endpoint, for metrics (`aggregate`, `hits`, ...).
    pub endpoint: &'static str,
    /// A warm-up, not a visitor: skip the persistent read (so the backend
    /// runs and its caches warm), wait for the result however long it takes
    /// (within `limit`), and leave the visitor metrics alone.
    pub warm_up: bool,
    /// A search: it takes one of the `compute_concurrency` slots while it
    /// runs. The reference-data responses (places, titles, coverage) don't.
    pub search: bool,
    /// Refresh without removing the response visitors can still read.
    pub refresh: bool,
    /// Who a search is for, which decides its turn for a slot.
    pub asker: Asker,
    /// Limit on the whole computation, after which it is cancelled.
    pub limit: Duration,
}

impl Job {
    /// A search on the backend.
    pub(crate) fn search(endpoint: &'static str, warm_up: bool, limit: Duration) -> Self {
        Self {
            endpoint,
            warm_up,
            search: true,
            refresh: false,
            asker: Asker::Reader,
            limit,
        }
    }

    pub(crate) fn asked_by(mut self, asker: Asker) -> Self {
        self.asker = asker;
        self
    }

    /// A response computed from reference data alone.
    pub(crate) fn reference(endpoint: &'static str, warm_up: bool, limit: Duration) -> Self {
        Self {
            endpoint,
            warm_up,
            search: false,
            refresh: false,
            asker: Asker::Reader,
            limit,
        }
    }
}

/// The parameters of the endpoints whose only one is the version.
pub(crate) const VERSION_KEYS: &[&str] = &["v"];

/// Seconds a client waits before asking again for a response still being computed.
pub(crate) const COMPUTING_RETRY_SECS: u64 = 2;

/// How long a visitor's request waits for a response before the `202`: the
/// search timeout, plus the allowance for a persistent-cache read when
/// there is a persistent cache.
pub(crate) fn visitor_wait(state: &AppState) -> Duration {
    match state.responses {
        Some(_) => state.config.search_timeout + PERSISTED_READ_TIMEOUT,
        None => state.config.search_timeout,
    }
}

/// `202 Accepted`: the response is still being computed, or still waiting
/// for a slot behind `ahead` other searches; the same request later gets it
/// (06 §6.3.5). Never cached; carries nothing from the query.
fn computing(serving: &str, ahead: Option<usize>) -> Response {
    let body = match ahead {
        Some(ahead) => {
            json!({ "status": "queued", "ahead": ahead, "retry_after": COMPUTING_RETRY_SECS })
        }
        None => json!({ "status": "computing", "retry_after": COMPUTING_RETRY_SECS }),
    };
    let mut resp = (StatusCode::ACCEPTED, Json(body)).into_response();
    let headers = resp.headers_mut();
    headers.insert(header::RETRY_AFTER, HeaderValue::from(COMPUTING_RETRY_SECS));
    headers.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    resp.extensions_mut()
        .insert(ServedVersion(serving.to_owned()));
    resp
}

/// The schema of [`computing`]'s body, for `/v1/openapi.json`.
pub(crate) fn computing_schema() -> serde_json::Value {
    let retry_after = json!({
        "type": "integer",
        "const": COMPUTING_RETRY_SECS,
        "description": "Seconds to wait before sending the same request again, as in `Retry-After`."
    });
    json!({
        "oneOf": [
            {
                "type": "object",
                "description": "The response is being computed.",
                "properties": {
                    "status": { "const": "computing" },
                    "retry_after": retry_after,
                },
                "required": ["status", "retry_after"],
                "additionalProperties": false
            },
            {
                "type": "object",
                "description": "The search is waiting for a computation slot behind `ahead` others.",
                "properties": {
                    "status": { "const": "queued" },
                    "ahead": { "type": "integer", "minimum": 0 },
                    "retry_after": retry_after,
                },
                "required": ["status", "ahead", "retry_after"],
                "additionalProperties": false
            }
        ]
    })
}

/// Marks a response served from the in-process cache: nothing was computed
/// for it, nor was it waiting on another request's computation. The warm-up
/// reads it to report where each answer came from; it never leaves the API.
#[derive(Debug, Clone, Copy)]
pub(crate) struct FromCache;

/// Where a request's body comes from.
enum Source {
    Cached(Arc<Vec<u8>>),
    Refreshed(Made),
    /// A computation; `started` when this request started it.
    Flight {
        entry: Entry,
        started: bool,
    },
}

/// Serve `compute()` through the in-process cache, then the persistent
/// cache, with version-aware headers. Concurrent identical requests share one
/// computation, which runs in a task of its own (see [`crate::flights`]). A
/// visitor waits at most [`visitor_wait`], whether it computes the body or
/// waits on an identical computation (such as a warm-up's): past that it gets
/// `202 Accepted` and the computation carries on, up to `job.limit` and as
/// long as someone keeps asking, so that asking again later finds it running
/// or done. A warm-up skips the persistent read, so the backend runs and its
/// caches warm; the result is still persisted if it was slow. Restart
/// refreshes also bypass memory and flights, leaving cached visitor responses
/// available while computing on the warm-up slot.
#[allow(clippy::too_many_arguments)]
pub(crate) async fn cached<F, T>(
    state: &Arc<AppState>,
    job: Job,
    key: String,
    pinning: &Pinning,
    serving: &str,
    path: &str,
    canonical: &str,
    compute: F,
) -> Result<Response, ApiError>
where
    F: Future<Output = Result<T, ApiError>> + Send + 'static,
    T: Serialize + Send + 'static,
{
    cached_body(state, job, key, pinning, serving, path, canonical, compute)
        .await
        .map(|(resp, _)| resp)
}

/// [`cached`], also returning the body the response was built from; `None`
/// when the response is the `202`.
#[allow(clippy::too_many_arguments)]
pub(crate) async fn cached_body<F, T>(
    state: &Arc<AppState>,
    job: Job,
    key: String,
    pinning: &Pinning,
    serving: &str,
    path: &str,
    canonical: &str,
    compute: F,
) -> Result<(Response, Option<Arc<Vec<u8>>>), ApiError>
where
    F: Future<Output = Result<T, ApiError>> + Send + 'static,
    T: Serialize + Send + 'static,
{
    let compute = compute.map_ok(|value| (value, true));
    cached_body_if(state, job, key, pinning, serving, path, canonical, compute).await
}

/// [`cached_body`] of a computation that also says whether its body may be
/// kept. One that may not goes to the requests waiting for it with
/// `no-store`, and the next request computes it again. When it took longer
/// than a visitor waits, requests of the next `abandon_after` get it too.
#[allow(clippy::too_many_arguments)]
pub(crate) async fn cached_body_if<F, T>(
    state: &Arc<AppState>,
    job: Job,
    key: String,
    pinning: &Pinning,
    serving: &str,
    path: &str,
    canonical: &str,
    compute: F,
) -> Result<(Response, Option<Arc<Vec<u8>>>), ApiError>
where
    F: Future<Output = Result<(T, bool), ApiError>> + Send + 'static,
    T: Serialize + Send + 'static,
{
    let asked = Instant::now();
    let wait = (!job.warm_up).then(|| asked + visitor_wait(state));
    let persistent = state
        .responses
        .clone()
        .map(|store| (store, persisted_path(serving, &key)));
    let metrics = &state.metrics;
    let source = find_or_start(state, job, &key, persistent, compute).await?;
    let from_cache = matches!(source, Source::Cached(_));
    let Made { body, keep } = match source {
        Source::Cached(body) => {
            if !job.warm_up {
                metrics.cache("memory", true);
            }
            Made { body, keep: true }
        }
        Source::Refreshed(made) => made,
        Source::Flight { entry, started } => {
            if started && !job.warm_up {
                metrics.cache("memory", false);
            }
            // Keeps the computation from being abandoned while this waits.
            // One being abandoned right now is gone in a moment: ask again.
            let reader = (!job.warm_up && job.asker == Asker::Reader).then_some(asked);
            let Some(_watching) = entry.interest.watch(reader) else {
                return Ok((computing(serving, None), None));
            };
            let result = match wait {
                None => entry.flight.await,
                Some(at) => match tokio::time::timeout_at(at, entry.flight).await {
                    Ok(r) => r,
                    // Giving up drops only this request's wait: the
                    // computation carries on in its own task.
                    Err(_) => {
                        let ahead = state.flights.ahead(&entry.spot);
                        return Ok((computing(serving, ahead), None));
                    }
                },
            };
            // A request that waited on an identical one that failed counts as neither.
            if !started && !job.warm_up && result.is_ok() {
                metrics.cache("memory", true);
            }
            result?
        }
    };
    let mut resp = body.as_ref().clone().into_response();
    let headers = resp.headers_mut();
    headers.extend(version::cache_headers(
        pinning, serving, path, canonical, &body,
    ));
    headers.insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/json"),
    );
    if !keep {
        headers.insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
    }
    resp.extensions_mut()
        .insert(ServedVersion(serving.to_owned()));
    if from_cache {
        resp.extensions_mut().insert(FromCache);
    }
    Ok((resp, Some(body)))
}

/// Refresh `key`, or join its computation, take its cached body, or start it.
async fn find_or_start<F, T>(
    state: &Arc<AppState>,
    job: Job,
    key: &str,
    persistent: Option<(Arc<dyn ObjectStore>, String)>,
    compute: F,
) -> Result<Source, ApiError>
where
    F: Future<Output = Result<(T, bool), ApiError>> + Send + 'static,
    T: Serialize + Send + 'static,
{
    if job.refresh {
        // Do not join a visitor's flight: it might only be reading Blob.
        // Keep the old body available while warming the backend, and leave
        // it intact if the refresh fails or is cancelled.
        let interest = Interest::new(job.asker, state.config.abandon_after);
        let spot = Spot::new(job.asker);
        let made = produce(state, job, &spot, &interest, persistent, compute).await?;
        if made.keep {
            state.cache.insert(key.to_owned(), made.body.clone()).await;
        }
        return Ok(Source::Refreshed(made));
    }
    let flights = &state.flights;
    let join = |entry: &Entry| {
        if job.search && !job.warm_up && job.asker == Asker::Reader {
            entry.interest.reader_asked();
            flights.asked_by_reader(&entry.spot);
        }
    };
    if let Some(entry) = flights.get(key) {
        join(&entry);
        return Ok(Source::Flight {
            entry,
            started: false,
        });
    }
    if let Some(body) = state.cache.get(key).await {
        return Ok(Source::Cached(body));
    }
    loop {
        {
            let mut running = flights.lock();
            if let Some(entry) = running.get(key) {
                join(entry);
                return Ok(Source::Flight {
                    entry: entry.clone(),
                    started: false,
                });
            }
            // A computation stores its body before it leaves the map, so
            // under the lock the body is either running or cached (unless
            // it failed, may not be kept or has been evicted, and then it's
            // computed again).
            if !state.cache.contains_key(key) {
                let entry = start(state, job, key.to_owned(), persistent, compute);
                running.insert(key.to_owned(), entry.clone());
                return Ok(Source::Flight {
                    entry,
                    started: true,
                });
            }
        }
        if let Some(body) = state.cache.get(key).await {
            return Ok(Source::Cached(body));
        }
    }
}

/// Spawn the computation for `key`. It ends once nobody has waited on it for
/// `abandon_after` (not a warm-up's), or at the limits in [`produce`],
/// stores a body that may be kept in the in-process cache, and leaves the map (see
/// [`Landing`]) after that. A body that may not be kept and that outlasted a
/// visitor's wait stays in the map for `abandon_after` instead, for the
/// visitor who polls for it.
fn start<F, T>(
    state: &Arc<AppState>,
    job: Job,
    key: String,
    persistent: Option<(Arc<dyn ObjectStore>, String)>,
    compute: F,
) -> Entry
where
    F: Future<Output = Result<(T, bool), ApiError>> + Send + 'static,
    T: Serialize + Send + 'static,
{
    let state = state.clone();
    let interest = Interest::new(job.asker, state.config.abandon_after);
    let watched = interest.clone();
    let spot = Arc::new(Spot::new(job.asker));
    let place = spot.clone();
    let task = tokio::spawn(async move {
        let landing = Landing {
            state: state.clone(),
            key,
        };
        let started = Instant::now();
        let work = produce(&state, job, &place, &watched, persistent, compute);
        let after = state.config.abandon_after;
        let abandoned = async {
            if job.warm_up {
                return std::future::pending().await;
            }
            let tick = (after / 4).clamp(Duration::from_millis(10), Duration::from_secs(1));
            loop {
                tokio::time::sleep(tick).await;
                if watched.abandon_if_idle() {
                    return;
                }
            }
        };
        let (result, outcome) = tokio::select! {
            r = work => match r {
                Ok(made) => (Ok(made), "ok"),
                Err(ApiError::Busy) => (Err(ApiError::Busy), "busy"),
                Err(ApiError::Timeout) => (Err(ApiError::Timeout), "timeout"),
                Err(e) => (Err(e), "error"),
            },
            () = abandoned => (Err(ApiError::Timeout), "abandoned"),
        };
        if let Ok(Made { body, keep: true }) = &result {
            state.cache.insert(landing.key.clone(), body.clone()).await;
        }
        // A visitor may have been told to ask again, and no cache has a body
        // that may not be kept: hold it for them, or each poll would start
        // the same search anew.
        if matches!(&result, Ok(made) if !made.keep) && started.elapsed() >= visitor_wait(&state) {
            tokio::spawn(async move {
                tokio::time::sleep(after).await;
                drop(landing);
            });
        } else {
            drop(landing);
        }
        if !job.warm_up && job.search {
            let slow = watched.slow_for(started, visitor_wait(&state), outcome == "busy");
            if let Some(asker) = slow {
                state.metrics.slow_search(job.endpoint, asker, outcome);
            }
        }
        result
    });
    let flight = async move {
        task.await.unwrap_or_else(|e| {
            // Logged once here, not by every waiter.
            tracing::error!(panicked = e.is_panic(), "a response computation failed");
            Err(ApiError::Backend("the computation failed".into()))
        })
    }
    .boxed()
    .shared();
    Entry {
        flight,
        interest,
        spot,
    }
}

/// The computation slot a computation holds while it runs, if any.
#[allow(dead_code)] // Held for its `Drop`, never read.
enum Held<'a> {
    Nothing,
    Search(SearchSlot<'a>),
    WarmUp(tokio::sync::OwnedSemaphorePermit),
}

/// The body: from the persistent cache (visitors only), else computed, and
/// persisted when it was slow. A search computes only once it has a slot:
/// a visitor's queues for one (holding its place in `spot`) for at most
/// `job.limit`, and is busy past that; the warm-up uses its own. The
/// computation itself then has `job.limit`, so a search that queued long
/// still gets its full time.
async fn produce<F, T>(
    state: &AppState,
    job: Job,
    spot: &Spot,
    interest: &Interest,
    persistent: Option<(Arc<dyn ObjectStore>, String)>,
    compute: F,
) -> Result<Made, ApiError>
where
    F: Future<Output = Result<(T, bool), ApiError>>,
    T: Serialize,
{
    if let Some((store, path)) = persistent.as_ref().filter(|_| !job.warm_up) {
        let found = read_persisted(store.as_ref(), path).await;
        state.metrics.cache("blob", found.is_some());
        if let Some(body) = found {
            return Ok(Made {
                body: Arc::new(body),
                keep: true,
            });
        }
    }
    let slot = async {
        match (job.search, job.warm_up) {
            (false, _) => Ok(Held::Nothing),
            (true, false) => state
                .flights
                .slot_within(spot, job.limit)
                .await
                .map(Held::Search),
            // The semaphore is never closed.
            (true, true) => {
                let slot = state.flights.warm_up_slot.clone().acquire_owned();
                match tokio::time::timeout(job.limit, slot).await {
                    Ok(slot) => slot
                        .map(Held::WarmUp)
                        .map_err(|e| ApiError::Backend(e.to_string())),
                    Err(_) => Err(ApiError::Busy),
                }
            }
        }
    };
    let slot = slot.await;
    if job.search && !job.warm_up {
        let got = !matches!(slot, Err(ApiError::Busy));
        // A reader's wait counts from that reader's request, whichever
        // queue the search waited in.
        let queued = spot.queued_for();
        let (asker, waited) = match interest.readers_wait() {
            Some(wait) => (Asker::Reader, wait.min(queued)),
            None => (Asker::Agent, queued),
        };
        state.metrics.queue_wait(job.endpoint, asker, waited, got);
    }
    let _slot = slot?;
    let started = Instant::now();
    let (value, keep) = tokio::time::timeout(job.limit, compute)
        .await
        .map_err(|_| ApiError::Timeout)??;
    let body = serde_json::to_vec(&value)
        .map(Arc::new)
        .map_err(|e| ApiError::Backend(e.to_string()))?;
    if let Some((store, path)) = persistent.filter(|_| keep) {
        if started.elapsed() >= state.config.persist_after {
            persist(store, path, body.clone());
        }
    }
    Ok(Made { body, keep })
}

pub(crate) async fn with_timeout<T>(
    state: &AppState,
    timeout: Duration,
    fut: impl Future<Output = Result<T, usnm_search::SearchError>>,
) -> Result<T, ApiError> {
    // Waiting for a permit counts against the timeout, so a saturated
    // backend sheds load as 503s instead of queueing without bound.
    let run = async {
        let _permit = state.permits.acquire().await;
        fut.await
    };
    match tokio::time::timeout(timeout, run).await {
        Ok(r) => r.map_err(ApiError::from),
        Err(_) => Err(ApiError::Timeout),
    }
}

/// The mount prefix of a request path, e.g. `/api/v1` for `/api/v1/aggregate`.
pub(crate) fn mount_prefix<'a>(path: &'a str, endpoint: &str) -> &'a str {
    path.strip_suffix(endpoint).unwrap_or("/v1")
}

/// A Japanese query on a version without the Japanese pages' index (#139).
pub(crate) fn no_japanese() -> crate::error::ApiError {
    crate::error::ApiError::Unsupported(
        "Japanese text search on a version without Japanese pages".into(),
    )
}

pub(crate) fn uses_fuzzy(node: &usnm_core::query::Node) -> bool {
    use usnm_core::query::Node;
    match node {
        Node::Term(t) => t.fuzzy > 0,
        Node::Phrase { .. } => false,
        Node::And(c) | Node::Or(c) | Node::AtLeast { of: c, .. } => c.iter().any(uses_fuzzy),
        Node::Not(n) => uses_fuzzy(n),
    }
}

/// Every index version and what built it (see [`crate::versions`]).
pub async fn versions(
    axum::extract::State(state): axum::extract::State<Arc<AppState>>,
) -> Response {
    let reading = state.status.reading(&state).await;
    let serving = state.snapshot.load().refdata.version().to_owned();
    let doc = crate::versions::assemble(
        chrono::Utc::now(),
        &serving,
        reading.as_ref().map(|(at, s)| (*at, s.as_ref())),
    );
    let mut resp = Json(doc).into_response();
    resp.headers_mut().insert(
        header::CACHE_CONTROL,
        HeaderValue::from_static("public, max-age=30"),
    );
    resp.extensions_mut().insert(ServedVersion(serving));
    resp
}

/// The pipeline status document (see [`crate::status`]).
pub async fn status(axum::extract::State(state): axum::extract::State<Arc<AppState>>) -> Response {
    let (body, version) = state.status.get(&state).await;
    let mut resp = body.as_ref().clone().into_response();
    let headers = resp.headers_mut();
    headers.insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/json"),
    );
    headers.insert(
        header::CACHE_CONTROL,
        HeaderValue::from_static("public, max-age=30"),
    );
    // The version the document describes, which may be older than the
    // snapshot serving now if it was built before a reload.
    resp.extensions_mut().insert(ServedVersion(version));
    resp
}
