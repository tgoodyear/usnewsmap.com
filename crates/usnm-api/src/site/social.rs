//! Server-rendered sharing metadata, browser screenshots of search views,
//! and lightweight PNG cards for static pages.

use std::sync::{Arc, LazyLock};

use axum::extract::OriginalUri;
use axum::http::{header, StatusCode, Uri};
use axum::response::{IntoResponse, Response};
use resvg::{tiny_skia, usvg};
use sha2::{Digest, Sha256};

mod cache;
use crate::AppState;
pub(crate) use cache::Service;

const SITE: &str = "https://usnewsmap.com";
const IMAGE: &str = "/share-image.png";
/// `/search-preview/<revision>/<name>.png`: a cached search image whose URL
/// names its render, so the edge can keep it (06 §6.5).
pub(super) const PREVIEW: &str = "/search-preview/";
/// Hex digits of the render key that a preview URL carries.
const REVISION_LEN: usize = 16;
const FALLBACK: &[u8] = include_bytes!("../../../../web/public/og-image.png");
const RESPONSE_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(2);
/// How long a script-free page's map render waits for one of the two render
/// slots before the request is answered 503. An `<img>` cannot retry, so a
/// refusal leaves the map broken; a screenshot takes seconds, so a short queue
/// clears. Bounded so a burst cannot leave renders queued without end.
const STATIC_MAP_WAIT: std::time::Duration = std::time::Duration::from_secs(20);
/// The longest a screenshot may run once it holds a slot.
const SCREENSHOT_TIMEOUT: std::time::Duration = std::time::Duration::from_secs(40);
/// How long a script-free map request waits for its image: the queue for a slot,
/// then the render, with the 5 s margin the render has always had. The queue must
/// not come out of the render's time, or a request that queued for a while and then
/// rendered normally would be answered 503 just before its image was ready.
const STATIC_MAP_BUDGET: std::time::Duration =
    std::time::Duration::from_secs(STATIC_MAP_WAIT.as_secs() + SCREENSHOT_TIMEOUT.as_secs() + 5);
const VIEW_KEYS: &[&str] = &[
    "q", "source", "mode", "near", "from", "to", "state", "lang", "lccn", "series", "t", "win",
    "bucket", "layer", "norm", "place", "sort", "tab", "z", "c",
];

/// The one bundled face. Card text names it and no system font is loaded, so a
/// card renders the same on every host.
static FONTS: LazyLock<usvg::FontdbResolver> = LazyLock::new(|| {
    usvg::FontdbResolver::new(|| {
        let mut fonts = usvg::fontdb::Database::new();
        fonts.load_font_data(include_bytes!("../../assets/NotoSans-Regular.ttf").to_vec());
        fonts
    })
});

#[derive(Clone)]
struct Card {
    title: String,
    label: &'static str,
    details: String,
    url: String,
    image: String,
}

#[derive(Debug)]
struct Rendered {
    body: Vec<u8>,
    preview: Option<String>,
    /// Set when this call ran the render.
    timing: Option<cache::RenderTiming>,
}

/// Seconds to the millisecond, for a log field.
fn seconds(duration: std::time::Duration) -> f64 {
    (duration.as_secs_f64() * 1000.0).round() / 1000.0
}

fn clean(value: &str, limit: usize) -> String {
    value
        .chars()
        .take(limit)
        .map(|c| if c.is_control() { ' ' } else { c })
        .collect()
}

fn clean_view_value(key: &str, value: &str) -> String {
    // The UI accepts 60 LCCNs of up to 16 characters each.
    clean(value, if key == "lccn" { 60 * 17 - 1 } else { 256 })
}

fn escape(value: &str) -> String {
    value
        .replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
        .replace('\'', "&#39;")
}

impl Card {
    fn is_search(&self) -> bool {
        self.url.starts_with(&format!("{SITE}/?"))
            || self.url.starts_with(&format!("{SITE}/search/"))
            || self.url.starts_with(&format!("{SITE}/examples/"))
    }

    fn name(&self) -> String {
        let path = self.url.strip_prefix(SITE).unwrap_or_default();
        if let Some(example) = super::examples::for_path(path.split('?').next().unwrap_or(path)) {
            return example.id.clone();
        }
        let slug = self
            .title
            .split(|c: char| !c.is_ascii_alphanumeric())
            .filter(|part| !part.is_empty())
            .collect::<Vec<_>>()
            .join("-")
            .to_ascii_lowercase();
        let slug = slug[..slug.len().min(64)].trim_end_matches('-');
        if slug.is_empty() { "search" } else { slug }.to_owned()
    }

    fn new(path: &str, query: &str) -> Option<Self> {
        if let Some(example) = super::examples::for_path(path) {
            let mut card = Self::new("/", &super::examples::view_query(example, query))?;
            let query = form_urlencoded::Serializer::new(String::new())
                .extend_pairs(
                    form_urlencoded::parse(query.as_bytes())
                        .filter(|(key, _)| key != "q" && VIEW_KEYS.contains(&key.as_ref()))
                        .map(|(key, value)| {
                            let value = clean_view_value(&key, &value);
                            (key, value)
                        }),
                )
                .finish();
            card.url = format!(
                "{SITE}{}{}{}",
                super::examples::path(example),
                if query.is_empty() { "" } else { "?" },
                query
            );
            // Image requests must capture this route too, not a legacy URL that
            // normalizes the query's case or quotes before the browser reads it.
            let mut image_query = form_urlencoded::Serializer::new(String::new());
            image_query.append_pair("page", &super::examples::path(example));
            image_query.extend_pairs(
                form_urlencoded::parse(card.image.split_once('?')?.1.as_bytes())
                    .filter(|(key, _)| key != "page"),
            );
            card.image = format!("{SITE}{IMAGE}?{}", image_query.finish());
            return Some(card);
        }
        let phrase_mode =
            form_urlencoded::parse(query.as_bytes()).all(|(k, v)| k != "mode" || v == "phrase");
        let search = super::search_query_in_mode(path, phrase_mode);
        let search_path = search
            .as_ref()
            .map(|q| super::search_path_in_mode(q, phrase_mode));
        let path = if search.is_some() { "/" } else { path };
        let path = match path.trim_end_matches('/') {
            "" | "/index.html" => "/",
            "/datasets" => "/datasets",
            "/privacy" => "/privacy",
            _ => return None,
        };
        let mut params = Vec::new();
        if let Some(q) = search {
            params.push(("q".to_owned(), q));
        }
        for (key, value) in form_urlencoded::parse(query.as_bytes()) {
            if VIEW_KEYS.contains(&key.as_ref()) && !params.iter().any(|(k, _)| k == &key) {
                let value = clean_view_value(&key, &value);
                params.push((key.into_owned(), value));
            }
        }
        let get = |key: &str| {
            params
                .iter()
                .find(|(k, _)| k == key)
                .map_or("", |(_, v)| v.as_str())
        };
        let (title, label, details) = match path {
            "/privacy" => (
                "Privacy".to_owned(),
                "US NEWS MAP",
                "How US News Map handles your data and respects your privacy.".to_owned(),
            ),
            "/datasets" => (
                "Dataset details".to_owned(),
                "US NEWS MAP",
                "Explore the newspaper collections, coverage, and data behind US News Map."
                    .to_owned(),
            ),
            _ => {
                if params.is_empty() {
                    return None;
                }
                let congress = get("source") == "congress";
                let title = if get("q").trim().is_empty() {
                    "Explore the archive".to_owned()
                } else {
                    get("q").to_owned()
                };
                let mut details = Vec::new();
                let date = |key: &str| {
                    let v = get(key);
                    (v.len() == 10 && chrono::NaiveDate::parse_from_str(v, "%Y-%m-%d").is_ok())
                        .then_some(v)
                };
                if date("from").is_some() || date("to").is_some() {
                    details.push(format!(
                        "{} to {}",
                        date("from").unwrap_or("earliest"),
                        date("to").unwrap_or("latest")
                    ));
                }
                let mode = match get("mode") {
                    "all" => "All words".to_owned(),
                    "any" => "Any word".to_owned(),
                    "near" => format!(
                        "Words near each other ({} words)",
                        get("near")
                            .parse::<u8>()
                            .ok()
                            .filter(|n| (1..=20).contains(n))
                            .unwrap_or(5)
                    ),
                    _ => "Exact phrase".to_owned(),
                };
                details.push(mode);
                for (key, label) in if congress {
                    &[("series", "Series")][..]
                } else {
                    &[
                        ("state", "States"),
                        ("lang", "Languages"),
                        ("lccn", "Newspapers"),
                    ][..]
                } {
                    if !get(key).is_empty() {
                        details.push(format!("{label}: {}", get(key)));
                    }
                }
                for (key, label) in [
                    ("place", "Place"),
                    ("t", "Timeline"),
                    ("win", "Window"),
                    ("norm", "Measure"),
                    ("layer", "Layer"),
                    ("tab", "View"),
                ] {
                    if !get(key).is_empty() {
                        details.push(format!("{label}: {}", get(key)));
                    }
                }
                (
                    title,
                    if congress {
                        "SEARCH THE RECORDS OF CONGRESS"
                    } else {
                        "SEARCH HISTORIC NEWSPAPERS"
                    },
                    details.join(" | "),
                )
            }
        };
        let mut page_query = form_urlencoded::Serializer::new(String::new());
        // Static pages do not use search state or tracking parameters.
        if path == "/" {
            for key in VIEW_KEYS {
                if let Some((_, value)) = params.iter().find(|(k, _)| k == key) {
                    page_query.append_pair(key, value);
                }
            }
        }
        let query = page_query.finish();
        let mut url = format!(
            "{SITE}{path}{}{}",
            if query.is_empty() { "" } else { "?" },
            query
        );
        if let Some(path) = search_path {
            let query = form_urlencoded::Serializer::new(String::new())
                .extend_pairs(params.iter().filter(|(k, _)| k != "q"))
                .finish();
            url = format!(
                "{SITE}{path}{}{}",
                if query.is_empty() { "" } else { "?" },
                query
            );
        }
        let mut image_query = form_urlencoded::Serializer::new(String::new());
        image_query.append_pair("page", path);
        if !query.is_empty() {
            image_query.extend_pairs(form_urlencoded::parse(query.as_bytes()));
        }
        // Do not reuse previews cached before degraded basemaps were rejected.
        image_query.append_pair("v", "2");
        let image = format!("{SITE}{IMAGE}?{}", image_query.finish());
        Some(Self {
            title,
            label,
            details,
            url,
            image,
        })
    }

    fn description(&self) -> String {
        format!("{}: {}. {}", self.label, self.title, self.details)
    }
}

/// What a page's card says about its view, such as its dates and filters.
pub(super) fn details(path: &str, query: &str) -> Option<String> {
    Card::new(path, query).map(|card| card.details)
}

pub(super) async fn shell(uri: &Uri, index: Vec<u8>, state: &AppState) -> Vec<u8> {
    let Some(card) = Card::new(uri.path(), uri.query().unwrap_or_default()) else {
        return index;
    };
    let mut html = match String::from_utf8(index) {
        Ok(html) => html,
        Err(error) => {
            tracing::error!(%error, "site index is not UTF-8");
            return error.into_bytes();
        }
    };
    let mut image = card.image.clone();
    if card.is_search() {
        match preview_key(state, &card).await {
            Ok(key) => {
                let path = preview_path(&key, &card);
                if state
                    .previews
                    .is_published(&path, stored_at(state, &path))
                    .await
                {
                    image = format!("{SITE}{path}");
                }
            }
            Err(error) => tracing::warn!(%error, "sharing preview identity unavailable"),
        }
    }
    // The alt text describes the card's own image, whatever the page says.
    let mut tags = vec![
        ("property", "og:url", escape(&card.url)),
        ("property", "og:image", escape(&image)),
        ("name", "twitter:image", escape(&image)),
        ("property", "og:image:alt", escape(&card.description())),
        ("name", "twitter:image:alt", escape(&card.description())),
    ];
    // A page with its own title and description has them from `shell_for`.
    if super::head::for_page(uri.path(), uri.query().unwrap_or_default()).is_none() {
        let title = escape(&format!("{} · US News Map", card.title));
        let description = escape(&card.description());
        tags.extend([
            ("property", "og:title", title.clone()),
            ("name", "twitter:title", title),
            ("name", "description", description.clone()),
            ("property", "og:description", description.clone()),
            ("name", "twitter:description", description),
        ]);
    }
    for (attribute, name, value) in tags {
        super::head::set_meta(&mut html, attribute, name, &value);
    }
    html.into_bytes()
}

fn lines(text: &str, width: usize, count: usize) -> Vec<String> {
    let mut remaining: Vec<char> = text.chars().collect();
    let mut lines = Vec::new();
    while !remaining.is_empty() && lines.len() < count {
        let end = if remaining.len() <= width {
            remaining.len()
        } else {
            remaining[..width]
                .iter()
                .rposition(|c| c.is_whitespace())
                .filter(|i| *i > 0)
                .unwrap_or(width)
        };
        lines.push(remaining[..end].iter().collect::<String>());
        remaining.drain(..end);
        while remaining.first().is_some_and(|c| c.is_whitespace()) {
            remaining.remove(0);
        }
    }
    if !remaining.is_empty() {
        if let Some(last) = lines.last_mut() {
            last.pop();
            last.push('…');
        }
    }
    lines
}

fn png(card: &Card) -> Result<Vec<u8>, String> {
    let mut svg = String::from(
        r##"<svg xmlns="http://www.w3.org/2000/svg" width="1200" height="630">
        <rect width="1200" height="630" fill="#f7f3e8"/>
        <rect width="16" height="630" fill="#b24c32"/>
        <g font-family="Noto Sans" fill="#242b30">
        <text x="64" y="83" font-size="32">US NEWS MAP</text>
        <path d="M64 110H1136" stroke="#b24c32" stroke-width="2"/>
        "##,
    );
    svg.push_str(&format!(
        r#"<text x="64" y="157" font-size="20">{}</text>"#,
        escape(card.label)
    ));
    // 24 characters at 44px also fits a line of the font's widest glyphs.
    for (i, line) in lines(&card.title, 24, 3).iter().enumerate() {
        svg.push_str(&format!(
            r#"<text x="64" y="{}" font-size="44">{}</text>"#,
            225 + i * 60,
            escape(line)
        ));
    }
    for (i, line) in lines(&card.details, 44, 4).iter().enumerate() {
        svg.push_str(&format!(
            r#"<text x="64" y="{}" font-size="23">{}</text>"#,
            410 + i * 33,
            escape(line)
        ));
    }
    svg.push_str(r#"<text x="64" y="588" font-size="22">usnewsmap.com</text></g></svg>"#);
    let resolvers = usvg::Resolvers {
        font: &*FONTS,
        ..Default::default()
    };
    let tree = usvg::Tree::from_str(&svg, &usvg::Options::default(), &resolvers)
        .map_err(|e| e.to_string())?;
    let mut pixels = tiny_skia::Pixmap::new(1200, 630).ok_or("cannot allocate share image")?;
    resvg::render(
        &tree,
        tiny_skia::Transform::identity(),
        &mut pixels.as_mut(),
    );
    pixels.encode_png().map_err(|e| e.to_string())
}

fn script() -> std::path::PathBuf {
    std::env::var_os("USNM_SHARE_SCRIPT")
        .map(std::path::PathBuf::from)
        .unwrap_or_else(|| {
            std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
                .join("../../web/scripts/render-share.mjs")
        })
}

async fn screenshot(card: &Card) -> Result<Vec<u8>, String> {
    let bind = std::env::var("USNM_BIND").unwrap_or_else(|_| "0.0.0.0:8080".to_owned());
    let port = bind.rsplit_once(':').ok_or("USNM_BIND has no port")?.1;
    let port: u16 = port.parse().map_err(|_| "USNM_BIND has an invalid port")?;
    // Only our own server is navigated, never an origin supplied by a visitor.
    let url = format!("http://127.0.0.1:{port}{}", &card.url[SITE.len()..]);
    let mut command = tokio::process::Command::new("node");
    command
        .arg(script())
        .arg("--url")
        .arg(url)
        .kill_on_drop(true);
    let output = tokio::time::timeout(SCREENSHOT_TIMEOUT, command.output())
        .await
        .map_err(|_| "share screenshot timed out")?
        .map_err(|_| "could not start share screenshot browser")?;
    if !output.status.success() {
        // Browser errors may contain the query; do not put them in telemetry.
        return Err("share screenshot browser failed".to_owned());
    }
    if !output.stdout.starts_with(b"\x89PNG\r\n\x1a\n") {
        return Err("share screenshot browser did not return a PNG".to_owned());
    }
    Ok(output.stdout)
}

pub(super) async fn image(OriginalUri(uri): OriginalUri, state: Arc<AppState>) -> Response {
    let query = uri.query().unwrap_or_default();
    if query.len() > 8192 {
        return (StatusCode::BAD_REQUEST, "share image query is too long").into_response();
    }
    let path = form_urlencoded::parse(query.as_bytes())
        .find(|(key, _)| key == "page")
        .map(|(_, value)| value.into_owned())
        .unwrap_or_else(|| "/".to_owned());
    let Some(card) = Card::new(&path, query) else {
        return (
            StatusCode::BAD_REQUEST,
            "share image needs a supported page or search view",
        )
            .into_response();
    };
    // Continue warming if the crawler stops waiting, as before.
    let render =
        tokio::spawn(async move { cached(&state, card, false, std::time::Duration::ZERO).await });
    render_response(render).await
}

/// The admitted example a static map may show, with its card.
fn admitted_example(
    state: &AppState,
    id: &str,
) -> Option<(&'static crate::prewarm::Example, Card)> {
    let path = format!("/examples/{id}");
    let example = super::examples::for_path(&path)?;
    let page: Uri = path.parse().ok()?;
    if super::noindex(&page, &state.sitemap) {
        return None;
    }
    Some((example, Card::new(&super::examples::path(example), "")?))
}

/// The old address of an example's map: a redirect to its current
/// [`PREVIEW`] URL, which is never kept, since that URL changes.
pub(super) async fn search_map(OriginalUri(uri): OriginalUri, state: Arc<AppState>) -> Response {
    if uri.query().is_some_and(|query| query.len() > 8192) {
        return (StatusCode::BAD_REQUEST, "search map query is too long").into_response();
    }
    let params: Vec<_> =
        form_urlencoded::parse(uri.query().unwrap_or_default().as_bytes()).collect();
    let [(key, query)] = params.as_slice() else {
        return (StatusCode::BAD_REQUEST, "search map requires one query").into_response();
    };
    if query.len() > 2048 {
        return (StatusCode::BAD_REQUEST, "invalid search map query").into_response();
    }
    if key == "q" {
        return StatusCode::NOT_FOUND.into_response();
    } else if key != "example" {
        return (StatusCode::BAD_REQUEST, "search map requires an example").into_response();
    }
    let Some((_, card)) = admitted_example(&state, query) else {
        return StatusCode::NOT_FOUND.into_response();
    };
    match preview_key(&state, &card).await {
        Ok(key) => (
            StatusCode::TEMPORARY_REDIRECT,
            [
                (header::LOCATION, preview_path(&key, &card)),
                (header::CACHE_CONTROL, "no-store".to_owned()),
            ],
        )
            .into_response(),
        Err(error) => {
            tracing::warn!(%error, "static search map identity unavailable");
            map_unavailable()
        }
    }
}

/// An admitted example's no-JavaScript map at its current revision.
pub(super) async fn search_map_path(
    state: &AppState,
    example: &crate::prewarm::Example,
) -> Option<String> {
    let card = Card::new(&super::examples::path(example), "")?;
    let key = preview_key(state, &card).await.ok()?;
    Some(preview_path(&key, &card))
}

fn preview_path(key: &str, card: &Card) -> String {
    format!("{PREVIEW}{}/{}.png", revision(key), card.name())
}

async fn published(state: &AppState, path: &str) -> Option<Vec<u8>> {
    state.previews.lookup(path, stored_at(state, path)).await
}

/// Where a public preview path is kept in the response store, if there is one.
fn stored_at(state: &AppState, path: &str) -> Option<(Arc<dyn usnm_store::ObjectStore>, String)> {
    state
        .responses
        .as_ref()
        .map(|store| (store.clone(), path.trim_start_matches('/').to_owned()))
}

fn preview_response(body: Vec<u8>) -> Response {
    let mut response = (
        [
            (header::CONTENT_TYPE, "image/png"),
            (header::CACHE_CONTROL, "public, max-age=86400"),
        ],
        body,
    )
        .into_response();
    crate::edge::keep(response.headers_mut(), true);
    response
}

/// Which render a preview URL names: a prefix of its cache key's digest, so
/// every replica serving one build, index and settings names it alike.
fn revision(key: &str) -> String {
    digest(key)[..REVISION_LEN].to_owned()
}

/// A published screenshot is served unchanged, including across releases.
/// Only admitted example base maps may render on a cache miss. Other views
/// are published by the bounded legacy sharing endpoint, never by guessed URLs.
pub(super) async fn search_preview(
    OriginalUri(uri): OriginalUri,
    state: Arc<AppState>,
) -> Response {
    // One URL per render: a query or an escaped name would be another edge entry.
    if uri.query().is_some() {
        return (
            StatusCode::BAD_REQUEST,
            [(header::CACHE_CONTROL, "no-store")],
            "search preview takes no query",
        )
            .into_response();
    }
    let Some((requested, id)) = uri
        .path()
        .strip_prefix(PREVIEW)
        .and_then(|rest| rest.strip_suffix(".png"))
        .and_then(|rest| rest.split_once('/'))
    else {
        return StatusCode::NOT_FOUND.into_response();
    };
    let well_formed = requested.len() == REVISION_LEN
        && requested
            .bytes()
            .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'));
    let valid_name = !id.is_empty()
        && id.len() <= 64
        && !id.starts_with('-')
        && !id.ends_with('-')
        && id
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-');
    if !well_formed || !valid_name {
        return (StatusCode::NOT_FOUND, [(header::CACHE_CONTROL, "no-store")]).into_response();
    }
    if let Some(body) = published(&state, uri.path()).await {
        return preview_response(body);
    }
    let admitted = admitted_example(&state, id).filter(|(example, _)| example.id == id);
    let Some((_, card)) = admitted else {
        return (StatusCode::NOT_FOUND, [(header::CACHE_CONTROL, "no-store")]).into_response();
    };
    let before = match preview_key(&state, &card).await {
        Ok(key) => key,
        Err(error) => {
            tracing::warn!(%error, "static search map identity unavailable");
            return map_unavailable();
        }
    };
    // The same name can now describe filtered views. Never substitute the
    // base example when a missing URL names some other render.
    if requested != revision(&before) {
        return (StatusCode::NOT_FOUND, [(header::CACHE_CONTROL, "no-store")]).into_response();
    }
    let requested_at = tokio::time::Instant::now();
    let render = {
        let (state, card) = (state.clone(), card.clone());
        tokio::spawn(async move { cached(&state, card, false, STATIC_MAP_WAIT).await })
    };
    let Some(body) = map_body(render, requested_at).await else {
        return map_unavailable();
    };
    let after = preview_key(&state, &card).await.ok();
    if after.as_deref() != Some(before.as_str()) {
        return map_unavailable();
    }
    preview_response(body)
}

/// A finished static map render; without one the caller answers
/// [`map_unavailable`], never another image.
async fn map_body(
    render: tokio::task::JoinHandle<Result<Rendered, Arc<RenderError>>>,
    requested_at: tokio::time::Instant,
) -> Option<Vec<u8>> {
    match tokio::time::timeout(STATIC_MAP_BUDGET, render).await {
        Ok(Ok(Ok(image))) => Some(image.body),
        Ok(Ok(Err(error))) if matches!(*error, RenderError::Busy) => {
            tracing::warn!(
                waited_seconds = seconds(requested_at.elapsed()),
                limit_seconds = STATIC_MAP_WAIT.as_secs(),
                "static search map busy"
            );
            None
        }
        _ => {
            tracing::warn!("static search map unavailable");
            None
        }
    }
}

fn map_unavailable() -> Response {
    (
        StatusCode::SERVICE_UNAVAILABLE,
        [
            (header::CACHE_CONTROL, "no-store"),
            (header::RETRY_AFTER, "10"),
        ],
        "Search map is temporarily unavailable",
    )
        .into_response()
}

fn digest(bytes: impl AsRef<[u8]>) -> String {
    Sha256::digest(bytes.as_ref())
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect()
}

async fn identity(state: &AppState) -> Result<String, RenderError> {
    let frontend = state
        .previews
        .frontend
        .get_or_try_init(|| async {
            let dir =
                state.config.site_dir.as_ref().ok_or_else(|| {
                    RenderError::Failed("share site is not configured".to_owned())
                })?;
            frontend_identity(dir, &script()).await
        })
        .await?;
    let snap = state.snapshot.load();
    let current = serde_json::to_vec(&snap.refdata.current)
        .map_err(|_| RenderError::Failed("share snapshot cannot be serialized".to_owned()))?;
    Ok(digest(format!(
        "{frontend}\0{}\0{}\0{}\0{:?}",
        digest(current),
        snap.refdata.searches_american_stories(),
        state.config.congress_search,
        state.config.page_language_filter
    )))
}

async fn frontend_identity(
    dir: &std::path::Path,
    script: &std::path::Path,
) -> Result<String, RenderError> {
    let index = tokio::fs::read(dir.join("index.html"))
        .await
        .map_err(|_| RenderError::Failed("share site index cannot be read".to_owned()))?;
    let renderer = tokio::fs::read(script)
        .await
        .map_err(|_| RenderError::Failed("share renderer script cannot be read".to_owned()))?;
    Ok(digest([index, renderer].concat()))
}

/// Default overview camera parameters are added to the URL after MapLibre
/// loads. They describe the same screenshot as a fresh example link.
fn overview_key(image: &str) -> String {
    let query = image.split_once('?').map_or("", |(_, query)| query);
    let mut params: Vec<_> = form_urlencoded::parse(query.as_bytes())
        .map(|(key, value)| (key.into_owned(), value.into_owned()))
        .collect();
    let default_zoom = params
        .iter()
        .find(|(k, _)| k == "z")
        .is_none_or(|(_, v)| v == "3.30");
    let default_center = params
        .iter()
        .find(|(k, _)| k == "c")
        .is_none_or(|(_, v)| v == "-96.000,38.500");
    if default_zoom && default_center {
        params.retain(|(k, _)| k != "z" && k != "c");
    }
    params.retain(|(k, v)| !(k == "mode" && v == "phrase"));
    form_urlencoded::Serializer::new(String::new())
        .extend_pairs(params)
        .finish()
}

static EXAMPLE_CARDS: LazyLock<Vec<(String, Card)>> = LazyLock::new(|| {
    crate::prewarm::examples()
        .iter()
        .filter_map(|example| {
            Card::new(&super::examples::path(example), "").map(|card| (example.id.clone(), card))
        })
        .collect()
});

/// The cache key of a browser card's render.
fn render_key(identity: &str, normalized: &str) -> String {
    format!("previews/{identity}/{}.png", digest(normalized))
}

async fn preview_key(state: &AppState, card: &Card) -> Result<String, RenderError> {
    Ok(render_key(
        &identity(state).await?,
        &overview_key(&card.image),
    ))
}

async fn cached(
    state: &AppState,
    card: Card,
    background: bool,
    patience: std::time::Duration,
) -> Result<Rendered, Arc<RenderError>> {
    if !card.is_search() {
        let body = state
            .previews
            .get(
                format!("static/{}", digest(&card.image)),
                None,
                background,
                async {
                    tokio::task::spawn_blocking(move || png(&card))
                        .await
                        .map_err(|_| RenderError::Failed("share card task failed".to_owned()))?
                        .map_err(RenderError::Failed)
                },
            )
            .await?;
        return Ok(Rendered {
            body,
            preview: None,
            timing: None,
        });
    }
    let identity = identity(state).await.map_err(Arc::new)?;
    let normalized = overview_key(&card.image);
    let key = preview_path(&render_key(&identity, &normalized), &card);
    let (result, timing) = state
        .previews
        .get_timed(
            key.clone(),
            stored_at(state, &key),
            background,
            patience,
            async {
                let body = screenshot(&card).await.map_err(RenderError::Failed)?;
                if self::identity(state).await? != identity {
                    return Err(RenderError::Failed(
                        "share snapshot changed during capture".to_owned(),
                    ));
                }
                Ok(body)
            },
        )
        .await;
    if let Some(timing) = timing {
        record_render(state, background, timing);
    }
    let body = result?;
    let preview = state
        .previews
        .is_published(&key, stored_at(state, &key))
        .await
        .then_some(key);
    Ok(Rendered {
        body,
        preview,
        timing,
    })
}

/// Logs and counts one render this process ran. Warm-up renders are logged by
/// [`record_warm_step`], which knows the step's outcome.
fn record_render(state: &AppState, background: bool, timing: cache::RenderTiming) {
    state.metrics.preview_render(
        background,
        timing.slot_wait,
        timing.render,
        timing.behind_warmup,
        timing.ok,
    );
    if !background {
        tracing::info!(
            outcome = if timing.ok { "ok" } else { "failed" },
            slot_wait_seconds = seconds(timing.slot_wait),
            render_seconds = seconds(timing.render),
            behind_warmup = timing.behind_warmup,
            "search screenshot rendered for a visitor"
        );
    }
}

/// Logs and counts one warm-up step.
fn record_warm_step(state: &AppState, result: &Result<Rendered, Arc<RenderError>>) {
    // This call's own render, not the process-wide counter, which a visitor's
    // render can also move.
    match result {
        Ok(done) if done.timing.is_some() => {
            tracing::info!(
                render_seconds = done.timing.map(|timing| seconds(timing.render)),
                "search screenshot warmed"
            );
            state.metrics.preview_warm_step("rendered");
        }
        Ok(_) => {
            tracing::debug!("search screenshot already warm");
            state.metrics.preview_warm_step("already_warm");
        }
        Err(error) => {
            tracing::warn!(%error, "search screenshot warm-up deferred");
            state.metrics.preview_warm_step("deferred");
        }
    }
}

fn can_warm(state: &AppState) -> bool {
    !state.warming.load(std::sync::atomic::Ordering::Acquire)
        && state.warm_ups.turn.try_lock().is_ok()
        && state.flights.visitor_searches() == 0
        && state.previews.idle()
}

/// Pause before the next warm-up step after one that found its preview already there: it cost a
/// read, not a render, so the walk does not wait for the renderer's sake.
const WARM_PRESENT_PAUSE: std::time::Duration = std::time::Duration::from_millis(250);
/// Rest after a full pass over the examples, which only keeps them from expiring.
const WARM_CYCLE_REST: std::time::Duration = std::time::Duration::from_secs(5 * 60);

/// How long the warm-up waits before its next step. A step that rendered held both of the
/// renderer's slots, so it waits the configured `interval`; one that found its preview already
/// stored did not (a restart, or an example seen twice in a pass), so the walk moves on at once.
fn warm_pause(interval: std::time::Duration, rendered: bool, ok: bool) -> std::time::Duration {
    if ok && !rendered {
        WARM_PRESENT_PAUSE.min(interval)
    } else {
        interval
    }
}

pub(crate) fn spawn(state: Arc<AppState>) {
    if state.config.site_dir.is_none() {
        return;
    }
    if state.responses.is_none() {
        tracing::warn!("example screenshot warm-up disabled: no persistent response store");
        return;
    }
    tokio::spawn(async move {
        let interval = state.config.preview_warm_interval;
        let mut pause = interval;
        let mut cursor = 0;
        let mut previous = String::new();
        loop {
            tokio::time::sleep(pause).await;
            pause = interval;
            if !can_warm(&state) {
                continue;
            }
            let current = match identity(&state).await {
                Ok(current) => current,
                Err(error) => {
                    tracing::warn!(%error, "example screenshot warm-up identity failed");
                    continue;
                }
            };
            if previous != current {
                previous = current;
                cursor = 0;
            }
            let searches = state.sitemap.search_paths();
            let card = if let Some(path) = searches.get(cursor) {
                Card::new(path, "")
            } else {
                EXAMPLE_CARDS
                    .get(cursor - searches.len())
                    .map(|(_, card)| card.clone())
            };
            let Some(card) = card else {
                cursor = 0;
                pause = WARM_CYCLE_REST.max(interval);
                continue;
            };
            let before = state.previews.renders_started();
            let result = cached(&state, card, true, std::time::Duration::ZERO).await;
            let rendered = state.previews.renders_started() != before;
            record_warm_step(&state, &result);
            pause = warm_pause(interval, rendered, result.is_ok());
            cursor += 1;
        }
    });
}

async fn render_response(
    render: tokio::task::JoinHandle<Result<Rendered, Arc<RenderError>>>,
) -> Response {
    // Dropping the timed-out JoinHandle detaches, rather than aborts, the render.
    // Only successful renders enter the cache; a later request can get the screenshot.
    match tokio::time::timeout(RESPONSE_TIMEOUT, render).await {
        Ok(Ok(Ok(Rendered {
            preview: Some(path),
            ..
        }))) => (
            StatusCode::TEMPORARY_REDIRECT,
            [
                (header::LOCATION, path),
                (header::CACHE_CONTROL, "no-store".to_owned()),
            ],
        )
            .into_response(),
        Ok(Ok(Ok(Rendered {
            body,
            preview: None,
            ..
        }))) => (
            [
                (header::CONTENT_TYPE, "image/png"),
                (header::CACHE_CONTROL, "public, max-age=86400"),
            ],
            body,
        )
            .into_response(),
        result => {
            tracing::warn!(?result, "serving static share image fallback");
            (
                [
                    (header::CONTENT_TYPE, "image/png"),
                    (header::CACHE_CONTROL, "no-store"),
                ],
                FALLBACK,
            )
                .into_response()
        }
    }
}

#[derive(Debug, thiserror::Error)]
enum RenderError {
    #[error("share image renderer is busy")]
    Busy,
    #[error("{0}")]
    Failed(String),
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Log lines from the JSON layer, parsed.
    #[derive(Clone, Default)]
    struct Captured(Arc<std::sync::Mutex<Vec<u8>>>);

    impl std::io::Write for Captured {
        fn write(&mut self, buf: &[u8]) -> std::io::Result<usize> {
            self.0.lock().unwrap().extend_from_slice(buf);
            Ok(buf.len())
        }
        fn flush(&mut self) -> std::io::Result<()> {
            Ok(())
        }
    }

    impl Captured {
        fn lines(&self) -> Vec<serde_json::Value> {
            String::from_utf8(self.0.lock().unwrap().clone())
                .unwrap()
                .lines()
                .map(|line| serde_json::from_str(line).unwrap())
                .collect()
        }
        fn fields(&self, message: &str) -> Vec<serde_json::Value> {
            self.lines()
                .into_iter()
                .map(|line| line["fields"].clone())
                .filter(|fields| fields["message"] == message)
                .collect()
        }
    }

    fn capture() -> (Captured, tracing::subscriber::DefaultGuard) {
        use tracing_subscriber::layer::SubscriberExt;
        let console = Captured::default();
        let subscriber = tracing_subscriber::registry()
            .with(tracing_subscriber::EnvFilter::new("info"))
            .with(tracing_subscriber::fmt::layer().json().with_writer({
                let console = console.clone();
                move || console.clone()
            }));
        (console, tracing::subscriber::set_default(subscriber))
    }

    fn timing(wait_ms: u64, render_ms: u64, behind_warmup: bool) -> cache::RenderTiming {
        cache::RenderTiming {
            slot_wait: std::time::Duration::from_millis(wait_ms),
            render: std::time::Duration::from_millis(render_ms),
            behind_warmup,
            ok: true,
        }
    }

    #[tokio::test]
    async fn a_busy_static_map_is_logged_with_how_long_it_waited() {
        let (console, _guard) = capture();
        let requested_at = tokio::time::Instant::now() - std::time::Duration::from_millis(20_250);
        let body = map_body(
            tokio::spawn(async { Err(Arc::new(RenderError::Busy)) }),
            requested_at,
        )
        .await;
        assert!(body.is_none());
        let lines = console.fields("static search map busy");
        assert_eq!(lines.len(), 1, "{:?}", console.lines());
        assert!(lines[0]["waited_seconds"].as_f64().unwrap() >= 20.25);
        assert_eq!(lines[0]["limit_seconds"], 20);
        assert!(console.fields("static search map unavailable").is_empty());
        // Only the busy refusal and its wait: nothing that names a visitor or a query.
        let mut names: Vec<_> = lines[0].as_object().unwrap().keys().cloned().collect();
        names.sort();
        assert_eq!(names, ["limit_seconds", "message", "waited_seconds"]);

        // A failed capture keeps its own line.
        let body = map_body(
            tokio::spawn(async { Err(Arc::new(RenderError::Failed("x".to_owned()))) }),
            requested_at,
        )
        .await;
        assert!(body.is_none());
        assert_eq!(console.fields("static search map unavailable").len(), 1);
        assert_eq!(console.fields("static search map busy").len(), 1);
    }

    #[tokio::test]
    async fn a_warmed_step_logs_the_render_time_without_the_slot_wait() {
        let (console, _guard) = capture();
        let state = state().await;
        let done = Ok(Rendered {
            body: vec![1],
            preview: None,
            timing: Some(timing(0, 2_345, false)),
        });
        record_warm_step(&state, &done);
        // Already warm stays at debug, so it is not in an info log.
        let present = Ok(Rendered {
            body: vec![1],
            preview: None,
            timing: None,
        });
        record_warm_step(&state, &present);
        let lines = console.fields("search screenshot warmed");
        assert_eq!(lines.len(), 1, "{:?}", console.lines());
        assert_eq!(lines[0]["render_seconds"], 2.345);
        assert!(console.fields("search screenshot already warm").is_empty());
        let deferred = Err(Arc::new(RenderError::Busy));
        record_warm_step(&state, &deferred);
        assert_eq!(
            console.fields("search screenshot warm-up deferred").len(),
            1
        );
    }

    #[tokio::test]
    async fn a_visitor_render_logs_render_time_wait_and_whether_it_was_behind_a_warm_up() {
        let (console, _guard) = capture();
        let state = state().await;
        record_render(&state, false, timing(1_500, 2_000, true));
        record_render(&state, false, timing(0, 2_250, false));
        // A warm-up render is logged by its own step, not here.
        record_render(&state, true, timing(0, 2_100, false));
        record_render(
            &state,
            false,
            cache::RenderTiming {
                ok: false,
                ..timing(0, 40_000, false)
            },
        );
        let lines = console.fields("search screenshot rendered for a visitor");
        assert_eq!(lines.len(), 3, "{:?}", console.lines());
        assert_eq!(lines[2]["outcome"], "failed");
        assert_eq!(lines[2]["render_seconds"], 40.0);
        assert_eq!(lines[0]["outcome"], "ok");
        assert_eq!(lines[0]["slot_wait_seconds"], 1.5);
        assert_eq!(lines[0]["render_seconds"], 2.0);
        assert_eq!(lines[0]["behind_warmup"], true);
        assert_eq!(lines[1]["slot_wait_seconds"], 0.0);
        assert_eq!(lines[1]["render_seconds"], 2.25);
        assert_eq!(lines[1]["behind_warmup"], false);
    }

    static IMAGES: LazyLock<moka::future::Cache<String, Vec<u8>>> =
        LazyLock::new(|| moka::future::Cache::new(1024));

    #[test]
    fn the_warm_up_waits_only_after_work_that_held_the_renderer() {
        let interval = std::time::Duration::from_secs(10);
        // A render, or a refusal or failure: the configured interval.
        assert_eq!(warm_pause(interval, true, true), interval);
        assert_eq!(warm_pause(interval, false, false), interval);
        assert_eq!(warm_pause(interval, true, false), interval);
        // A preview that was already there: on to the next almost at once.
        assert_eq!(warm_pause(interval, false, true), WARM_PRESENT_PAUSE);
        // Never longer than the interval itself.
        let short = std::time::Duration::from_millis(100);
        assert_eq!(warm_pause(short, false, true), short);
    }

    #[tokio::test]
    async fn static_maps_never_return_generic_images_when_capture_fails_or_is_busy() {
        use http_body_util::BodyExt;

        for error in [
            RenderError::Busy,
            RenderError::Failed("capture failed".to_owned()),
        ] {
            let body = map_body(
                tokio::spawn(async move { Err(Arc::new(error)) }),
                tokio::time::Instant::now(),
            )
            .await;
            assert!(body.is_none(), "never show another query's map");
        }
        let response = map_unavailable();
        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
        assert_eq!(response.headers()[header::CACHE_CONTROL], "no-store");
        assert_eq!(response.headers()[header::RETRY_AFTER], "10");
        let body = response.into_body().collect().await.unwrap().to_bytes();
        assert!(
            !body.starts_with(b"\x89PNG"),
            "never show another query's map"
        );
    }

    #[tokio::test]
    async fn static_map_endpoint_rejects_unlisted_searches_and_extra_parameters() {
        let state = state().await;
        for (uri, status) in [
            ("/search-map.png", StatusCode::BAD_REQUEST),
            (
                "/search-map.png?q=not-a-listed-search",
                StatusCode::NOT_FOUND,
            ),
            ("/search-map.png?q=whigs&state=NY", StatusCode::BAD_REQUEST),
            ("/search-map.png?q=whigs&q=gold", StatusCode::BAD_REQUEST),
            ("/search-map.png?example=unknown", StatusCode::NOT_FOUND),
            (
                "/search-map.png?example=whigs&state=NY",
                StatusCode::BAD_REQUEST,
            ),
        ] {
            let response = search_map(OriginalUri(uri.parse().unwrap()), state.clone()).await;
            assert_eq!(response.status(), status, "{uri}");
        }
    }

    #[tokio::test]
    async fn previews_are_kept_at_the_edge_only_at_the_served_revision() {
        use http_body_util::BodyExt;

        const EDGE: &str = "cloudflare-cdn-cache-control";
        let state = state().await;
        let example = crate::prewarm::examples()
            .iter()
            .find(|example| example.id == "whigs")
            .unwrap();
        let card = Card::new(&super::super::examples::path(example), "").unwrap();
        let rendered = b"\x89PNG\r\n\x1a\nwhigs".to_vec();
        let seeded = rendered.clone();
        state
            .previews
            .get(
                preview_path(&preview_key(&state, &card).await.unwrap(), &card),
                None,
                false,
                async move { Ok(seeded) },
            )
            .await
            .unwrap();
        let current = search_map_path(&state, example).await.unwrap();
        let revision = current
            .strip_prefix(PREVIEW)
            .and_then(|rest| rest.strip_suffix("/whigs.png"))
            .unwrap();
        assert_eq!(revision.len(), REVISION_LEN);

        let old = search_map(
            OriginalUri("/search-map.png?example=whigs".parse().unwrap()),
            state.clone(),
        )
        .await;
        assert_eq!(old.status(), StatusCode::TEMPORARY_REDIRECT);
        assert_eq!(old.headers()[header::LOCATION], current.as_str());
        assert_eq!(old.headers()[header::CACHE_CONTROL], "no-store");

        let response = search_preview(OriginalUri(current.parse().unwrap()), state.clone()).await;
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(response.headers()[header::CONTENT_TYPE], "image/png");
        assert_eq!(response.headers()[EDGE], "public, max-age=1209600");
        assert_eq!(
            response.headers()[header::CACHE_CONTROL],
            "public, max-age=86400"
        );
        let body = response.into_body().collect().await.unwrap().to_bytes();
        assert_eq!(body.as_ref(), rendered.as_slice());

        for (uri, status) in [
            (
                format!("{PREVIEW}{}/whigs.png", "0".repeat(REVISION_LEN)),
                StatusCode::NOT_FOUND,
            ),
            (format!("{current}?x=1"), StatusCode::BAD_REQUEST),
            (format!("{current}?"), StatusCode::BAD_REQUEST),
            (
                current.replace("/whigs.png", "/%77higs.png"),
                StatusCode::NOT_FOUND,
            ),
            (current.replace(".png", ".jpg"), StatusCode::NOT_FOUND),
            (
                current.replace(revision, &revision.to_uppercase()),
                StatusCode::NOT_FOUND,
            ),
            (
                current.replace(revision, &revision[1..]),
                StatusCode::NOT_FOUND,
            ),
            (
                current.replace("/whigs.png", "/unknown.png"),
                StatusCode::NOT_FOUND,
            ),
        ] {
            let response = search_preview(OriginalUri(uri.parse().unwrap()), state.clone()).await;
            assert_eq!(response.status(), status, "{uri}");
            assert!(!response.headers().contains_key(EDGE), "{uri}");
        }
    }

    #[tokio::test]
    async fn all_cached_search_views_publish_stable_images_and_sharing_metadata() {
        use http_body_util::BodyExt;

        for (page, query) in [
            ("/search/unlisted-phrase", "state=GA&z=4.30"),
            ("/examples/whigs", "state=GA&tab=table"),
            ("/", "q=gold&source=congress&series=globe"),
        ] {
            let dir = tempfile::tempdir().unwrap();
            let store: Arc<dyn usnm_store::ObjectStore> =
                Arc::new(usnm_store::LocalStore::new(dir.path()));
            let mut state = state().await;
            Arc::get_mut(&mut state).unwrap().responses = Some(store.clone());
            let card = Card::new(page, query).unwrap();
            let path = preview_path(&preview_key(&state, &card).await.unwrap(), &card);
            let uri: Uri = card.url[SITE.len()..].parse().unwrap();
            let index = std::fs::read(
                std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../web/index.html"),
            )
            .unwrap();
            let cold = String::from_utf8(shell(&uri, index.clone(), &state).await).unwrap();
            assert!(cold.contains(
                r#"property="og:image" content="https://usnewsmap.com/share-image.png?"#
            ));
            let body = png(&card).unwrap();
            state
                .previews
                .get(
                    path.clone(),
                    Some((store.clone(), path.trim_start_matches('/').to_owned())),
                    false,
                    async { Ok(body.clone()) },
                )
                .await
                .unwrap();

            let legacy = image(
                OriginalUri(card.image[SITE.len()..].parse().unwrap()),
                state.clone(),
            )
            .await;
            assert_eq!(legacy.status(), StatusCode::TEMPORARY_REDIRECT);
            assert_eq!(legacy.headers()[header::LOCATION], path);
            assert_eq!(legacy.headers()[header::CACHE_CONTROL], "no-store");
            let warm = String::from_utf8(shell(&uri, index, &state).await).unwrap();
            assert!(warm.contains(&format!(r#"property="og:image" content="{SITE}{path}""#)));
            assert!(warm.contains(&format!(r#"name="twitter:image" content="{SITE}{path}""#)));

            // A second replica/release needs only the published PNG, not a
            // query registry or the renderer that originally produced it.
            let mut restarted = self::state().await;
            Arc::get_mut(&mut restarted).unwrap().responses = Some(store);
            restarted
                .previews
                .frontend
                .set("new frontend".to_owned())
                .unwrap();
            let response = search_preview(OriginalUri(path.parse().unwrap()), restarted).await;
            assert_eq!(response.status(), StatusCode::OK);
            assert_eq!(
                response.headers()["cloudflare-cdn-cache-control"],
                "public, max-age=1209600"
            );
            assert_eq!(
                response
                    .into_body()
                    .collect()
                    .await
                    .unwrap()
                    .to_bytes()
                    .as_ref(),
                body
            );
        }
    }

    #[tokio::test]
    async fn unknown_search_previews_do_not_render_and_view_changes_get_distinct_urls() {
        let state = state().await;
        let card = Card::new("/search/unlisted-phrase", "").unwrap();
        let path = preview_path(&preview_key(&state, &card).await.unwrap(), &card);
        let missing = search_preview(OriginalUri(path.parse().unwrap()), state.clone()).await;
        assert_eq!(missing.status(), StatusCode::NOT_FOUND);
        assert_eq!(missing.headers()[header::CACHE_CONTROL], "no-store");
        assert!(published(&state, &path).await.is_none());
        for query in ["state=GA", "z=4.30", "tab=table", "source=congress"] {
            let changed = Card::new("/search/unlisted-phrase", query).unwrap();
            assert_eq!(changed.name(), card.name());
            assert_ne!(
                preview_path(&preview_key(&state, &changed).await.unwrap(), &changed),
                path
            );
        }
        let variant = Card::new("/examples/whigs", "state=GA").unwrap();
        let variant_path = preview_path(&preview_key(&state, &variant).await.unwrap(), &variant);
        let missing =
            search_preview(OriginalUri(variant_path.parse().unwrap()), state.clone()).await;
        assert_eq!(
            missing.status(),
            StatusCode::NOT_FOUND,
            "never substitute the base example"
        );
        for card in EXAMPLE_CARDS.iter().map(|(_, card)| card).chain([
            &Card::new("/", "q=%22%3Cscript%3E%22").unwrap(),
            &Card::new("/", "q=%E6%96%B0%E8%81%9E").unwrap(),
            &Card::new("/", &format!("q={}", "a".repeat(256))).unwrap(),
        ]) {
            let name = card.name();
            assert!(!name.is_empty() && name.len() <= 64);
            assert!(name
                .bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-'));
        }
    }

    /// A local store that fails every operation while `down` is set.
    #[derive(Debug)]
    struct Unavailable {
        inner: usnm_store::LocalStore,
        down: std::sync::atomic::AtomicBool,
    }

    impl Unavailable {
        fn check(&self) -> Result<(), usnm_store::StoreError> {
            if self.down.load(std::sync::atomic::Ordering::SeqCst) {
                Err(usnm_store::StoreError::Io("storage unavailable".to_owned()))
            } else {
                Ok(())
            }
        }
    }

    #[async_trait::async_trait]
    impl usnm_store::ObjectStore for Unavailable {
        async fn get(&self, path: &str) -> Result<Option<Vec<u8>>, usnm_store::StoreError> {
            self.check()?;
            self.inner.get(path).await
        }
        async fn put_new(
            &self,
            path: &str,
            body: Vec<u8>,
            content_type: &str,
        ) -> Result<bool, usnm_store::StoreError> {
            self.check()?;
            self.inner.put_new(path, body, content_type).await
        }
        async fn put(
            &self,
            path: &str,
            body: Vec<u8>,
            content_type: &str,
        ) -> Result<(), usnm_store::StoreError> {
            self.check()?;
            self.inner.put(path, body, content_type).await
        }
        async fn exists(&self, path: &str) -> Result<bool, usnm_store::StoreError> {
            self.check()?;
            self.inner.exists(path).await
        }
        async fn list(&self, prefix: &str) -> Result<Vec<String>, usnm_store::StoreError> {
            self.check()?;
            self.inner.list(prefix).await
        }
        async fn list_info(
            &self,
            prefix: &str,
        ) -> Result<Vec<usnm_store::ObjectInfo>, usnm_store::StoreError> {
            self.check()?;
            self.inner.list_info(prefix).await
        }
        async fn get_if_match(
            &self,
            path: &str,
            etag: &str,
            max_bytes: u64,
        ) -> Result<Option<Vec<u8>>, usnm_store::StoreError> {
            self.check()?;
            self.inner.get_if_match(path, etag, max_bytes).await
        }
        async fn delete_if_match(
            &self,
            path: &str,
            etag: &str,
        ) -> Result<bool, usnm_store::StoreError> {
            self.check()?;
            self.inner.delete_if_match(path, etag).await
        }
    }

    #[tokio::test]
    async fn unpublished_images_are_served_directly_until_shared_storage_recovers() {
        use http_body_util::BodyExt;

        let dir = tempfile::tempdir().unwrap();
        // Failures come from the store's own switch, not from the filesystem, so
        // a publish still running from an earlier request cannot race the recovery.
        let store = Arc::new(Unavailable {
            inner: usnm_store::LocalStore::new(dir.path().join("store")),
            down: std::sync::atomic::AtomicBool::new(true),
        });
        let mut state = state().await;
        Arc::get_mut(&mut state).unwrap().responses = Some(store.clone());
        let card = Card::new("/search/unlisted-phrase", "state=GA").unwrap();
        let path = preview_path(&preview_key(&state, &card).await.unwrap(), &card);
        let body = png(&card).unwrap();
        state
            .previews
            .get(path.clone(), None, false, async { Ok(body.clone()) })
            .await
            .unwrap();
        let index = std::fs::read(
            std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../web/index.html"),
        )
        .unwrap();
        let uri = card.url[SITE.len()..].parse().unwrap();
        let html = String::from_utf8(shell(&uri, index.clone(), &state).await).unwrap();
        assert!(
            html.contains(r#"property="og:image" content="https://usnewsmap.com/share-image.png?"#)
        );
        let response = image(
            OriginalUri(card.image[SITE.len()..].parse().unwrap()),
            state.clone(),
        )
        .await;
        assert_eq!(
            response.status(),
            StatusCode::OK,
            "no redirect to replica-local data"
        );
        assert_eq!(
            response.headers()[header::CACHE_CONTROL],
            "public, max-age=86400"
        );
        assert_eq!(
            response
                .into_body()
                .collect()
                .await
                .unwrap()
                .to_bytes()
                .as_ref(),
            body
        );
        assert!(
            !state
                .previews
                .is_published(&path, stored_at(&state, &path))
                .await
        );

        store.down.store(false, std::sync::atomic::Ordering::SeqCst);
        // A later sharing request retries publication while still serving the PNG.
        tokio::time::timeout(std::time::Duration::from_secs(3), async {
            while !state
                .previews
                .is_published(&path, stored_at(&state, &path))
                .await
            {
                let _ = image(
                    OriginalUri(card.image[SITE.len()..].parse().unwrap()),
                    state.clone(),
                )
                .await;
                tokio::time::sleep(std::time::Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap();
        let response = image(
            OriginalUri(card.image[SITE.len()..].parse().unwrap()),
            state.clone(),
        )
        .await;
        assert_eq!(response.status(), StatusCode::TEMPORARY_REDIRECT);
        assert_eq!(response.headers()[header::LOCATION], path);
        let html = String::from_utf8(shell(&uri, index, &state).await).unwrap();
        assert!(html.contains(&format!(r#"property="og:image" content="{SITE}{path}""#)));
    }

    #[tokio::test]
    async fn changing_the_selected_renderer_invalidates_persisted_identity() {
        let dir = tempfile::tempdir().unwrap();
        let renderer = dir.path().join("renderer.mjs");
        tokio::fs::write(dir.path().join("index.html"), b"same frontend")
            .await
            .unwrap();
        tokio::fs::write(&renderer, b"renderer version one")
            .await
            .unwrap();
        let before = frontend_identity(dir.path(), &renderer).await.unwrap();
        tokio::fs::write(&renderer, b"renderer version two")
            .await
            .unwrap();
        assert_ne!(
            before,
            frontend_identity(dir.path(), &renderer).await.unwrap()
        );
    }

    #[tokio::test]
    async fn detached_warm_up_blocks_previews_even_after_readiness_is_released() {
        let state = state().await;
        let turn = state.warm_ups.claim().turn().await;
        assert!(!state.warming.load(std::sync::atomic::Ordering::Acquire));
        assert!(!can_warm(&state));
        drop(turn);
        assert!(can_warm(&state));
    }

    #[test]
    fn every_example_has_an_exact_preview_and_only_default_camera_aliases_share_it() {
        assert_eq!(EXAMPLE_CARDS.len(), crate::prewarm::examples().len());
        for (_, card) in EXAMPLE_CARDS.iter() {
            let key = overview_key(&card.image);
            assert_eq!(
                key,
                overview_key(&format!("{}&z=3.30&c=-96.000%2C38.500", card.image))
            );
            assert_ne!(
                key,
                overview_key(&format!("{}&z=4.30&c=-96.000%2C38.500", card.image))
            );
            assert_ne!(key, overview_key(&format!("{}&state=IL", card.image)));
        }
        let example = EXAMPLE_CARDS.iter().find(|(id, _)| id == "whigs").unwrap();
        let preset = crate::prewarm::examples()
            .iter()
            .find(|example| example.id == "whigs")
            .unwrap();
        let path = super::super::examples::path(preset);
        assert_eq!(
            overview_key(&example.1.image),
            overview_key(&Card::new(&path, &preset.aggregate).unwrap().image)
        );
        let abolitionists = EXAMPLE_CARDS
            .iter()
            .find(|(id, _)| id == "abolitionists")
            .unwrap();
        let preset = crate::prewarm::examples()
            .iter()
            .find(|example| example.id == "abolitionists")
            .unwrap();
        let path = super::super::examples::path(preset);
        assert_ne!(
            overview_key(&abolitionists.1.image),
            overview_key(&Card::new(&path, "bucket=auto").unwrap().image)
        );
    }

    #[tokio::test]
    async fn slow_render_falls_back_and_still_populates_the_screenshot_cache() {
        use http_body_util::BodyExt;

        let key = "slow-render-fallback-test".to_owned();
        let (release, wait) = tokio::sync::oneshot::channel();
        let (finished, done) = tokio::sync::oneshot::channel();
        let cache_key = key.clone();
        let screenshot = b"completed screenshot".to_vec();
        let body = screenshot.clone();
        let render = tokio::spawn(async move {
            wait.await.unwrap();
            IMAGES.insert(cache_key, body.clone()).await;
            finished.send(()).unwrap();
            Ok(Rendered {
                body,
                preview: None,
                timing: None,
            })
        });
        let response = render_response(render).await;
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(response.headers()[header::CONTENT_TYPE], "image/png");
        assert_eq!(response.headers()[header::CACHE_CONTROL], "no-store");
        assert_eq!(
            response.into_body().collect().await.unwrap().to_bytes(),
            FALLBACK
        );
        assert!(IMAGES.get(&key).await.is_none());
        release.send(()).unwrap();
        done.await.unwrap();
        assert_eq!(IMAGES.get(&key).await.unwrap(), screenshot);
        let response = render_response(tokio::spawn(async move {
            Ok(Rendered {
                body: IMAGES.get(&key).await.unwrap(),
                preview: None,
                timing: None,
            })
        }))
        .await;
        assert_eq!(
            response.into_body().collect().await.unwrap().to_bytes(),
            screenshot
        );
    }

    #[tokio::test]
    async fn failed_and_busy_renders_return_an_uncached_static_png_through_middleware() {
        use http_body_util::BodyExt;
        use tower::ServiceExt;

        for error in [
            RenderError::Busy,
            RenderError::Failed("share screenshot browser failed".to_owned()),
        ] {
            let error = Arc::new(error);
            let app = axum::Router::new()
                .route(
                    "/share-image.png",
                    axum::routing::get(move || {
                        let error = error.clone();
                        async move { render_response(tokio::spawn(async move { Err(error) })).await }
                    }),
                )
                .layer(axum::middleware::from_fn(super::super::cache_control));
            let response = app
                .oneshot(
                    axum::http::Request::builder()
                        .uri("/share-image.png")
                        .body(axum::body::Body::empty())
                        .unwrap(),
                )
                .await
                .unwrap();
            assert_eq!(response.status(), StatusCode::OK);
            assert_eq!(response.headers()[header::CONTENT_TYPE], "image/png");
            assert_eq!(response.headers()[header::CACHE_CONTROL], "no-store");
            assert_eq!(
                response.into_body().collect().await.unwrap().to_bytes(),
                FALLBACK
            );
        }
    }

    #[tokio::test]
    async fn identical_cache_misses_share_one_render_slot() {
        let service = Service::default();
        let card = Card::new("/datasets", "").unwrap();
        let key = card.image.clone();
        let calls = std::sync::atomic::AtomicUsize::new(0);
        let render = || async {
            calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
            png(&card).map_err(RenderError::Failed)
        };
        let (a, b, c) = tokio::join!(
            service.get(key.clone(), None, false, render()),
            service.get(key.clone(), None, false, render()),
            service.get(key, None, false, render()),
        );
        assert_eq!(a.unwrap(), b.unwrap());
        assert_eq!(c.unwrap(), png(&card).unwrap());
        assert_eq!(calls.load(std::sync::atomic::Ordering::SeqCst), 1);
    }

    #[tokio::test]
    async fn metadata_uses_the_permalink_and_escapes_untrusted_text() {
        let index = std::fs::read(
            std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../web/index.html"),
        )
        .unwrap();
        let uri = "/?q=%22%3Cscript%3E%26%22&from=1896-01-01&state=GA&utm_source=test"
            .parse()
            .unwrap();
        let state = state().await;
        let html = String::from_utf8(shell(&uri, index, &state).await).unwrap();
        assert!(html.contains("&quot;&lt;script&gt;&amp;&quot;"));
        assert!(html.contains("share-image.png?page=%2F&amp;q="));
        assert!(html.contains("1896-01-01 to latest"));
        assert!(html.contains("States: GA"));
        assert!(!html.contains("cross of gold"));
        assert!(!html.contains("utm_source"));
        assert!(!html.contains("<script>&"));
        // Search permalinks retain the homepage's SEO canonical.
        assert!(html.contains(r#"rel="canonical" href="https://usnewsmap.com/""#));
    }

    #[test]
    fn full_newspaper_filter_survives_metadata_and_image_urls() {
        let lccns = (0..60)
            .map(|i| format!("sn{i:014}"))
            .collect::<Vec<_>>()
            .join(",");
        let query = form_urlencoded::Serializer::new(String::new())
            .append_pair("lccn", &lccns)
            .finish();
        for path in ["/search/gold", "/examples/whigs"] {
            let card = Card::new(path, &query).unwrap();
            for url in [&card.url, &card.image] {
                let query = url.split_once('?').unwrap().1;
                let filter = form_urlencoded::parse(query.as_bytes())
                    .find(|(k, _)| k == "lccn")
                    .unwrap()
                    .1
                    .into_owned();
                assert_eq!(filter, lccns);
            }
        }
    }

    #[test]
    fn bounded_example_image_keys_capture_the_same_bounded_view() {
        let prefix = "eng,".repeat(64);
        let card = |suffix| {
            let query = form_urlencoded::Serializer::new(String::new())
                .append_pair("lang", &format!("{prefix}{suffix}"))
                .finish();
            Card::new("/examples/whigs", &query).unwrap()
        };
        let a = card("ger");
        let b = card("fre");
        assert_eq!(a.image, b.image);
        assert_eq!(a.url, b.url);
        let query = a.url.split_once('?').unwrap().1;
        assert_eq!(Card::new("/examples/whigs", query).unwrap().image, a.image);
    }

    #[test]
    fn cards_cover_static_pages_and_congress_but_not_unknown_routes() {
        assert!(Card::new("/", "").is_none());
        assert!(Card::new("/missing", "q=gold").is_none());
        assert!(Card::new("/", "utm_source=test").is_none());
        let search = Card::new("/search/cross-of-gold", "state=GA").unwrap();
        assert_eq!(search.title, "cross of gold");
        assert_eq!(
            search.url,
            "https://usnewsmap.com/search/cross-of-gold?state=GA"
        );
        assert!(search.image.contains("q=cross+of+gold"));
        for (path, title) in [("/privacy/", "Privacy"), ("/datasets", "Dataset details")] {
            let card = Card::new(path, "").unwrap();
            assert_eq!(card.title, title);
            assert!(card.url.ends_with(path.trim_end_matches('/')));
        }
        let card = Card::new(
            "/index.html",
            "q=gold&source=congress&series=globe&state=GA",
        )
        .unwrap();
        assert_eq!(card.label, "SEARCH THE RECORDS OF CONGRESS");
        assert!(card.details.contains("Series: globe"));
        assert!(!card.details.contains("States"));
        assert!(card.url.starts_with("https://usnewsmap.com/?"));
    }

    #[test]
    fn example_cards_keep_the_simple_url_and_capture_the_saved_filters() {
        for example in crate::prewarm::examples() {
            let path = super::super::examples::path(example);
            let card = Card::new(&path, "").unwrap();
            assert_eq!(card.url, format!("{SITE}{path}"));
            let saved = Card::new("/", &super::super::examples::view_query(example, "")).unwrap();
            assert_eq!(card.details, saved.details, "{path}");
            let query = card.image.split_once('?').unwrap().1;
            let params: std::collections::BTreeMap<_, _> =
                form_urlencoded::parse(query.as_bytes()).collect();
            assert_eq!(params["page"], path);
            let captured = Card::new(&params["page"], query).unwrap();
            assert_eq!(captured.image, card.image);
            assert_eq!(captured.details, card.details);
        }
        let card = Card::new("/examples/cross-of-gold", "q=wrong&tab=table").unwrap();
        assert_eq!(card.url, format!("{SITE}/examples/cross-of-gold?tab=table"));
        assert!(card.image.contains("from=1896-06-01"));
        assert!(card.image.contains("to=1896-12-31"));
        assert!(card.image.contains("tab=table"));
        assert!(!card.image.contains("wrong"));
        assert!(Card::new("/examples/unknown", "").is_none());
    }

    #[test]
    fn png_is_a_real_image_and_changes_with_the_shared_view() {
        let a = png(&Card::new("/", "q=gold&state=GA").unwrap()).unwrap();
        let b = png(&Card::new("/", "q=silver&state=CA").unwrap()).unwrap();
        assert_eq!(&a[..8], b"\x89PNG\r\n\x1a\n");
        assert_eq!(u32::from_be_bytes(a[16..20].try_into().unwrap()), 1200);
        assert_eq!(u32::from_be_bytes(a[20..24].try_into().unwrap()), 630);
        assert_ne!(a, b);
        assert_eq!(lines(&"x".repeat(256), 24, 3).len(), 3);
    }

    async fn state() -> Arc<AppState> {
        let fixtures =
            std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../fixtures/data");
        let refdata = crate::refdata::RefData::load(&usnm_store::LocalStore::new(fixtures))
            .await
            .unwrap();
        let mut config = crate::config::Config::from_lookup(|_| None).unwrap();
        config.site_dir =
            Some(std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../web"));
        Arc::new(AppState::new(
            config,
            Arc::new(usnm_search::memory::MemoryBackend::new()),
            refdata,
        ))
    }

    #[tokio::test]
    async fn static_card_endpoint_serves_png_and_rejects_invalid_views() {
        use http_body_util::BodyExt;
        use tower::ServiceExt;

        let mut state = state().await;
        Arc::get_mut(&mut state).unwrap().config.site_dir = None;
        assert!(identity(&state).await.is_err());
        let app = axum::Router::new().route(
            "/share-image.png",
            axum::routing::get(move |uri| image(uri, state.clone())),
        );
        let request = |method, uri: &str| {
            axum::http::Request::builder()
                .method(method)
                .uri(uri)
                .body(axum::body::Body::empty())
                .unwrap()
        };
        let image = app
            .clone()
            .oneshot(request("GET", "/share-image.png?page=%2Fdatasets"))
            .await
            .unwrap();
        assert_eq!(image.status(), StatusCode::OK);
        assert_eq!(image.headers()[header::CONTENT_TYPE], "image/png");
        assert_eq!(
            image.headers()[header::CACHE_CONTROL],
            "public, max-age=86400"
        );
        let body = image.into_body().collect().await.unwrap().to_bytes();
        assert_eq!(
            body.as_ref(),
            png(&Card::new("/datasets", "").unwrap()).unwrap()
        );
        for uri in [
            "/share-image.png",
            "/share-image.png?page=%2Funknown&q=gold",
        ] {
            let response = app.clone().oneshot(request("GET", uri)).await.unwrap();
            assert_eq!(response.status(), StatusCode::BAD_REQUEST);
        }
    }
}
