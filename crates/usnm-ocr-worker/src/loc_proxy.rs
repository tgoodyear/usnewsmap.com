//! A read-through proxy for LoC requests that aren't whole pages (#2140):
//! IIIF tiles and crops, item JSON, METS, search and text API calls.
//!
//! `GET /loc?url=<https URL on loc.gov or a *.loc.gov host>`
//!
//! - Every upstream request takes a slot in the host's global LoC pacer, the
//!   same file the scan fetcher and `bulk-ocr` use, so the proxy spends the one
//!   LoC budget and never adds a second.
//! - While the pacer is slowed after a push-back, nothing goes upstream: a
//!   cached answer is still served, anything else gets 503 with `Retry-After`
//!   (the rule of 24 November 2026: no science fetches while slowed).
//! - A caller waits for its slot up to `max_wait`; past that it gets 503 with
//!   `Retry-After` and takes no slot.
//! - Answers are cached by URL, 404s and 410s included, so a retry loop costs
//!   one upstream request. A 5xx, a push-back or a challenge is never cached.
//! - A 403, a 429 or a challenge page from LoC holds and slows the whole
//!   budget, as the scan fetcher does, and the caller gets 503.
//! - Redirects aren't followed: the caller gets the 3xx and its `Location`,
//!   and asks the proxy again for the new URL, which takes its own slot.
//! - Each request is logged with its caller (`X-USNM-Caller`, else the peer
//!   address), and `GET /loc/stats` counts upstream requests and cache hits
//!   by caller since start.

use std::collections::BTreeMap;
use std::net::{IpAddr, SocketAddr};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use axum::extract::{ConnectInfo, Query, State};
use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::get;
use axum::{Json, Router};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::loc::global::{epoch_ms_in, GlobalPacer};

/// How long a push-back holds the whole budget, as `loc.toml` says.
const PUSH_BACK_HOLD: Duration = Duration::from_secs(3600);
/// How long a cached 404 or 410 stands before LoC is asked again.
const MISSING_TTL: Duration = Duration::from_secs(7 * 24 * 3600);

/// An address range: an address and how many leading bits must match.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Net {
    addr: IpAddr,
    bits: u8,
}

impl std::str::FromStr for Net {
    type Err = String;
    fn from_str(s: &str) -> Result<Self, String> {
        let (a, b) = s.split_once('/').unwrap_or((s, ""));
        let addr: IpAddr = a.trim().parse().map_err(|e| format!("{s}: {e}"))?;
        let max = if addr.is_ipv4() { 32 } else { 128 };
        let bits = if b.is_empty() {
            max
        } else {
            b.parse::<u8>().map_err(|e| format!("{s}: {e}"))?
        };
        if bits > max {
            return Err(format!("{s}: more than {max} bits"));
        }
        Ok(Self { addr, bits })
    }
}

impl Net {
    pub fn contains(&self, ip: &IpAddr) -> bool {
        let ip = ip.to_canonical();
        let keep = |n: u128, width: u32| {
            let drop = width - u32::from(self.bits);
            if drop >= 128 {
                0
            } else {
                n >> drop
            }
        };
        match (self.addr, ip) {
            (IpAddr::V4(a), IpAddr::V4(b)) => {
                keep(u128::from(u32::from(a)), 32) == keep(u128::from(u32::from(b)), 32)
            }
            (IpAddr::V6(a), IpAddr::V6(b)) => keep(u128::from(a), 128) == keep(u128::from(b), 128),
            _ => false,
        }
    }
}

/// Whether the proxy may ask `host`: `loc.gov` itself or one of its
/// subdomains, and nothing else.
pub fn loc_host(host: &str) -> bool {
    let h = host.trim_end_matches('.').to_ascii_lowercase();
    h == "loc.gov" || h.ends_with(".loc.gov")
}

#[derive(Debug, Clone)]
pub struct ProxyOptions {
    pub pacer: Arc<GlobalPacer>,
    pub cache: PathBuf,
    /// Clients allowed, by address range.
    pub allow: Vec<Net>,
    /// The longest a caller waits for its slot.
    pub max_wait: Duration,
    /// The largest answer passed on or cached.
    pub max_bytes: usize,
    pub client: reqwest::Client,
    /// Tests only: also allow `http` URLs.
    pub allow_http: bool,
}

impl ProxyOptions {
    pub fn client() -> anyhow::Result<reqwest::Client> {
        Ok(reqwest::Client::builder()
            .user_agent(crate::loc::USER_AGENT)
            .connect_timeout(Duration::from_secs(20))
            .timeout(Duration::from_secs(180))
            .redirect(reqwest::redirect::Policy::none())
            .build()?)
    }
}

#[derive(Debug, Default, Clone, Serialize)]
pub struct CallerCounts {
    pub upstream: u64,
    pub cache_hits: u64,
    pub refused: u64,
}

struct Shared {
    opts: ProxyOptions,
    counts: Mutex<BTreeMap<String, CallerCounts>>,
    inflight: Mutex<std::collections::HashMap<String, Arc<tokio::sync::Mutex<()>>>>,
}

/// What a cached answer keeps besides its body.
#[derive(Debug, Serialize, Deserialize)]
struct Meta {
    url: String,
    status: u16,
    content_type: Option<String>,
    location: Option<String>,
    fetched_ms: u64,
}

#[derive(Deserialize)]
pub struct Ask {
    url: String,
    /// Seconds this caller will wait for a slot; `0` fails fast. Capped at
    /// `max_wait`, which is also the default.
    wait: Option<u64>,
}

pub fn router(opts: ProxyOptions) -> Router {
    routes(Arc::new(Shared {
        opts,
        counts: Mutex::new(BTreeMap::new()),
        inflight: Mutex::default(),
    }))
}

fn routes(shared: Arc<Shared>) -> Router {
    Router::new()
        .route("/loc", get(get_loc))
        .route("/loc/stats", get(get_stats))
        .with_state(shared)
}

pub async fn serve(listen: SocketAddr, opts: ProxyOptions) -> anyhow::Result<()> {
    std::fs::create_dir_all(&opts.cache)?;
    let listener = tokio::net::TcpListener::bind(listen).await?;
    tracing::info!(%listen, cache = %opts.cache.display(), "LoC proxy listening");
    axum::serve(
        listener,
        router(opts).into_make_service_with_connect_info::<SocketAddr>(),
    )
    .await?;
    Ok(())
}

/// The caller's name: `X-USNM-Caller` (letters, digits, `-`, `_`, `.`, at
/// most 64), else the peer address.
fn caller_of(headers: &HeaderMap, peer: &SocketAddr) -> String {
    headers
        .get("x-usnm-caller")
        .and_then(|v| v.to_str().ok())
        .map(str::trim)
        .filter(|v| {
            !v.is_empty()
                && v.len() <= 64
                && v.chars()
                    .all(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.'))
        })
        .map_or_else(
            || peer.ip().to_canonical().to_string(),
            |c| format!("{c}@{}", peer.ip().to_canonical()),
        )
}

fn plain(status: StatusCode, text: String) -> Response {
    (status, text).into_response()
}

fn retry_after(secs: u64, text: String) -> Response {
    let mut r = plain(StatusCode::SERVICE_UNAVAILABLE, text);
    r.headers_mut()
        .insert(header::RETRY_AFTER, HeaderValue::from(secs.max(1)));
    r
}

fn now_ms() -> u64 {
    epoch_ms_in(Duration::ZERO)
}

fn key_of(url: &str) -> String {
    Sha256::digest(url.as_bytes())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

fn paths(cache: &Path, key: &str) -> (PathBuf, PathBuf) {
    let dir = cache.join(&key[..2]);
    (
        dir.join(format!("{key}.json")),
        dir.join(format!("{key}.body")),
    )
}

/// A cached answer, or `Err(size)` when its body is over `max_bytes` (kept
/// under a larger cap than the one running now).
type Cached = (Meta, Result<Vec<u8>, u64>);

fn read_cached(cache: &Path, key: &str, max_bytes: usize) -> Option<Cached> {
    let (m, b) = paths(cache, key);
    let meta: Meta = serde_json::from_slice(&std::fs::read(m).ok()?).ok()?;
    if matches!(meta.status, 404 | 410)
        && now_ms().saturating_sub(meta.fetched_ms) > MISSING_TTL.as_millis() as u64
    {
        return None;
    }
    let file = std::fs::File::open(b).ok()?;
    let size = file.metadata().ok()?.len();
    if size > max_bytes as u64 {
        return Some((meta, Err(size)));
    }
    let mut body = Vec::with_capacity(size as usize);
    // One byte past the cap, so a file that grew since the stat is caught.
    std::io::Read::read_to_end(
        &mut std::io::Read::take(file, max_bytes as u64 + 1),
        &mut body,
    )
    .ok()?;
    if body.len() > max_bytes {
        return Some((meta, Err(body.len() as u64)));
    }
    Some((meta, Ok(body)))
}

/// Body first, then the meta, each through a temporary file and a rename,
/// so a reader never sees a meta without its whole body.
fn write_cached(cache: &Path, key: &str, meta: &Meta, body: &[u8]) -> std::io::Result<()> {
    let (m, b) = paths(cache, key);
    let dir = m.parent().expect("a cache path has a directory");
    std::fs::create_dir_all(dir)?;
    let put = |path: &Path, bytes: &[u8]| -> std::io::Result<()> {
        let mut tmp = tempfile::NamedTempFile::new_in(dir)?;
        std::io::Write::write_all(&mut tmp, bytes)?;
        tmp.persist(path).map_err(|e| e.error)?;
        Ok(())
    };
    put(&b, body)?;
    put(&m, &serde_json::to_vec(meta)?)
}

fn answer(meta: &Meta, body: Vec<u8>, cache: &str) -> Response {
    let mut r = (
        StatusCode::from_u16(meta.status).unwrap_or(StatusCode::BAD_GATEWAY),
        body,
    )
        .into_response();
    let h = r.headers_mut();
    if let Some(ct) = meta.content_type.as_deref().and_then(|v| v.parse().ok()) {
        h.insert(header::CONTENT_TYPE, ct);
    }
    if let Some(l) = meta.location.as_deref().and_then(|v| v.parse().ok()) {
        h.insert(header::LOCATION, l);
    }
    h.insert(
        "x-usnm-cache",
        HeaderValue::from_static(if cache == "hit" { "hit" } else { "miss" }),
    );
    r
}

impl Shared {
    fn count(&self, caller: &str, f: impl FnOnce(&mut CallerCounts)) {
        f(self
            .counts
            .lock()
            .unwrap()
            .entry(caller.to_owned())
            .or_default());
    }

    /// Wait for a slot that comes by `deadline_ms`. The deadline check and the
    /// reservation happen under the pacer's one lock, so a refusal takes no
    /// slot and no other client can push the reserved slot past the deadline.
    /// A slowed budget is not a refusal: slots come at the slow rate, as for
    /// every other client sharing the budget. On refusal, the seconds to tell
    /// the caller.
    async fn slot(&self, deadline_ms: u64) -> Result<(), (u64, String)> {
        let pacer = &self.opts.pacer;
        loop {
            let reserved = blocking(pacer, move |p| p.reserve_by(deadline_ms))
                .await
                .and_then(|r| r)
                .map_err(|e| (60, format!("the LoC budget can't be reached: {e}")))?;
            let (at, generation) = match reserved {
                Ok(slot) => slot,
                Err(free_at) => {
                    let wait = free_at.saturating_sub(now_ms());
                    let slowed = match blocking(pacer, |p| p.slowed()).await {
                        Ok(Ok(Some(s))) => format!(" ({s})"),
                        _ => String::new(),
                    };
                    return Err((
                        wait / 1000 + 1,
                        format!(
                            "the LoC budget's next slot is {}s away{slowed}; ask again later",
                            wait / 1000
                        ),
                    ));
                }
            };
            let wait = at.saturating_sub(now_ms());
            if wait > 0 {
                tokio::time::sleep(Duration::from_millis(wait)).await;
            }
            if blocking(pacer, move |p| p.is_still_good(generation))
                .await
                .unwrap_or(false)
            {
                return Ok(());
            }
        }
    }

    /// The per-URL lock that lets one request fetch a URL while others for
    /// the same URL wait and then read the cache.
    fn inflight(&self, key: &str) -> Arc<tokio::sync::Mutex<()>> {
        self.inflight
            .lock()
            .unwrap()
            .entry(key.to_owned())
            .or_default()
            .clone()
    }

    /// Give back this request's handle and, when only the map's is left,
    /// remove the entry. Both under the map lock, so two requests finishing
    /// together can't each see the other's handle and leave the entry behind.
    fn done(&self, key: &str, lock: Arc<tokio::sync::Mutex<()>>) {
        let mut map = self.inflight.lock().unwrap();
        drop(lock);
        if map.get(key).is_some_and(|l| Arc::strong_count(l) == 1) {
            map.remove(key);
        }
    }
}

/// Run a pacer call (file lock, fsync) on the blocking pool, off the
/// runtime's workers.
async fn blocking<T: Send + 'static>(
    pacer: &Arc<GlobalPacer>,
    f: impl FnOnce(&GlobalPacer) -> T + Send + 'static,
) -> std::io::Result<T> {
    let p = Arc::clone(pacer);
    tokio::task::spawn_blocking(move || f(&p))
        .await
        .map_err(std::io::Error::other)
}

fn allowed(opts: &ProxyOptions, peer: &SocketAddr) -> bool {
    let ip = peer.ip().to_canonical();
    opts.allow.iter().any(|n| n.contains(&ip))
}

async fn get_stats(
    State(shared): State<Arc<Shared>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
) -> Response {
    if !allowed(&shared.opts, &peer) {
        return plain(StatusCode::FORBIDDEN, "not an allowed client\n".into());
    }
    Json(shared.counts.lock().unwrap().clone()).into_response()
}

/// Whether LoC refused this answer: a Cloudflare challenge header on any
/// status, or a Cloudflare HTML page on a refusal status. An ordinary HTML
/// page (a 200 or a 404) is passed on, not taken as a push-back.
fn pushed_back(resp: &reqwest::Response) -> Option<String> {
    let status = resp.status().as_u16();
    let challenged = resp
        .headers()
        .get("cf-mitigated")
        .and_then(|v| v.to_str().ok())
        .is_some_and(|v| v.to_ascii_lowercase().contains("challenge"));
    let refusal = matches!(status, 403 | 429 | 503);
    if challenged || (refusal && crate::loc::fetch::challenge(resp).is_some()) {
        Some(format!("HTTP {status} (challenge page)"))
    } else if matches!(status, 403 | 429) {
        Some(format!("HTTP {status}"))
    } else {
        None
    }
}

async fn get_loc(
    State(shared): State<Arc<Shared>>,
    ConnectInfo(peer): ConnectInfo<SocketAddr>,
    headers: HeaderMap,
    Query(ask): Query<Ask>,
) -> Response {
    let opts = &shared.opts;
    if !allowed(opts, &peer) {
        return plain(StatusCode::FORBIDDEN, "not an allowed client\n".into());
    }
    let caller = caller_of(&headers, &peer);
    let url = match reqwest::Url::parse(&ask.url) {
        Ok(u) => u,
        Err(e) => return plain(StatusCode::BAD_REQUEST, format!("not a URL: {e}\n")),
    };
    let scheme_ok = url.scheme() == "https" || (opts.allow_http && url.scheme() == "http");
    if !scheme_ok || !url.host_str().is_some_and(loc_host) || !url.username().is_empty() {
        return plain(
            StatusCode::BAD_REQUEST,
            "only https URLs on loc.gov and its subdomains\n".into(),
        );
    }
    let mut url = url;
    url.set_fragment(None);
    let url_text = url.to_string();
    let key = key_of(&url_text);

    if let Some(r) = cache_hit(&shared, &caller, &url_text, &key) {
        return r;
    }

    let started = now_ms();
    let max_wait = ask
        .wait
        .map_or(opts.max_wait, |w| Duration::from_secs(w).min(opts.max_wait));
    let deadline = started + u64::try_from(max_wait.as_millis()).unwrap_or(u64::MAX);
    // One fetch per URL at a time; the others wait for it and read the cache.
    let lock = shared.inflight(&key);
    // The guard lives only for the match, so the handle is free for done().
    let resp = match tokio::time::timeout(max_wait, lock.lock()).await {
        Ok(_guard) => match cache_hit(&shared, &caller, &url_text, &key) {
            Some(r) => r,
            None => fetch(&shared, &caller, url, &url_text, &key, deadline, started).await,
        },
        Err(_) => {
            shared.count(&caller, |c| c.refused += 1);
            retry_after(
                60,
                "another request for this URL is still waiting on LoC; ask again later\n".into(),
            )
        }
    };
    shared.done(&key, lock);
    resp
}

fn cache_hit(shared: &Shared, caller: &str, url_text: &str, key: &str) -> Option<Response> {
    let max_bytes = shared.opts.max_bytes;
    let (meta, body) = read_cached(&shared.opts.cache, key, max_bytes)?;
    let body = match body {
        Ok(body) => body,
        Err(size) => {
            tracing::warn!(
                caller,
                url = url_text,
                size,
                max_bytes,
                "cached answer over the cap"
            );
            return Some(plain(
                StatusCode::BAD_GATEWAY,
                format!("the cached answer is {size} bytes, over the {max_bytes}-byte cap\n"),
            ));
        }
    };
    shared.count(caller, |c| c.cache_hits += 1);
    tracing::info!(
        caller,
        url = url_text,
        status = meta.status,
        bytes = body.len(),
        cache = "hit",
        "loc proxy"
    );
    Some(answer(&meta, body, "hit"))
}

async fn fetch(
    shared: &Shared,
    caller: &str,
    url: reqwest::Url,
    url_text: &str,
    key: &str,
    deadline: u64,
    started: u64,
) -> Response {
    let opts = &shared.opts;
    if let Err((secs, why)) = shared.slot(deadline).await {
        shared.count(caller, |c| c.refused += 1);
        tracing::warn!(caller, url = url_text, why, "loc proxy refused");
        return retry_after(secs, format!("{why}\n"));
    }
    shared.count(caller, |c| c.upstream += 1);
    let resp = match opts.client.get(url).send().await {
        Ok(r) => r,
        Err(e) => {
            tracing::warn!(caller, url = url_text, error = %e, "loc proxy upstream failed");
            return plain(StatusCode::BAD_GATEWAY, format!("LoC didn't answer: {e}\n"));
        }
    };
    let status = resp.status();
    if let Some(why) = pushed_back(&resp) {
        let reason = why.clone();
        if let Err(e) = blocking(&opts.pacer, move |p| {
            p.hold(PUSH_BACK_HOLD);
            p.slow_down(&reason);
        })
        .await
        {
            tracing::error!(error = %e, "the push-back hold could not be set");
        }
        tracing::error!(caller, url = url_text, why, "LoC pushed back at the proxy");
        return retry_after(
            3600,
            format!("LoC pushed back ({why}); the budget is held and slowed\n"),
        );
    }
    let header_text = |k: header::HeaderName| {
        resp.headers()
            .get(k)
            .and_then(|v| v.to_str().ok())
            .map(str::to_owned)
    };
    let meta = Meta {
        url: url_text.to_owned(),
        status: status.as_u16(),
        content_type: header_text(header::CONTENT_TYPE),
        location: header_text(header::LOCATION),
        fetched_ms: now_ms(),
    };
    // Stops reading once the cap is passed, with or without a Content-Length.
    let body = match crate::loc::read_limited(resp, opts.max_bytes).await {
        Ok(b) => b.to_vec(),
        Err(e) => {
            tracing::warn!(caller, url = url_text, error = %e, "loc proxy answer refused");
            return plain(
                StatusCode::BAD_GATEWAY,
                format!("LoC's answer can't be passed on: {e}\n"),
            );
        }
    };
    let cacheable =
        status.is_success() || status.is_redirection() || matches!(status.as_u16(), 404 | 410);
    if cacheable {
        if let Err(e) = write_cached(&opts.cache, key, &meta, &body) {
            tracing::warn!(error = %e, "can't cache a LoC answer");
        }
    }
    tracing::info!(
        caller,
        url = url_text,
        status = status.as_u16(),
        bytes = body.len(),
        waited_ms = now_ms().saturating_sub(started),
        cache = "miss",
        "loc proxy"
    );
    answer(&meta, body, "miss")
}

#[cfg(test)]
mod tests;
