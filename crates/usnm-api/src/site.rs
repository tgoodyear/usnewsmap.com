//! The web app, served by the API from its built files (`USNM_SITE_DIR`,
//! ADR-0009): same origin as `/v1`, deployed in the same image.
//!
//! - Files come from the directory, preferring the `.br` or `.gz` copy the
//!   image build wrote next to each one.
//! - Paths that look like app routes (no file extension, not under
//!   `/assets/`) get `index.html`, so client-side routes survive a reload.
//!   The app's own pages (`/`, `/datasets`, `/privacy`, `/credits`, `/blog` and its
//!   posts) are 200; any other
//!   such path gets the same shell with a 404, and the app shows a not-found
//!   page. Missing files are a plain 404, which no cache may keep
//!   (`no-store`): it can be a gap in a deploy. Each page gets its own title,
//!   description, canonical link and `og:url` in the shell, since it is
//!   indexed (`head`).
//! - `/status`, the dataset details page's old path, is redirected (301) to
//!   `/datasets` with its query, so existing links keep working.
//! - Hashed assets are cached for a year; `index.html` is revalidated on
//!   every load so a release shows up at once. The app's pages carry an
//!   `ETag` for that, as `ServeDir` gives the home page, so an unchanged page
//!   costs a `304`.
//! - Legacy search links redirect to `/search/<query>`. Curated `/examples/<id>`
//!   pages render their saved searches directly; other searches carry `noindex`.
//! - Requests for `www.` + the site's host are redirected to the host itself.

use std::path::PathBuf;
use std::sync::Arc;

use axum::extract::{Request, State};
use axum::handler::HandlerWithoutStateExt;
use axum::http::{header, HeaderMap, HeaderValue, Method, StatusCode, Uri};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::Router;
use chrono::Datelike;
use sha2::{Digest, Sha256};
use tower_http::services::ServeDir;

use crate::error::ApiError;
use crate::AppState;

mod blog;
mod examples;
mod head;
mod page;
mod page_sitemap;
pub(crate) mod sitemap;
pub(crate) mod social;

/// Headers on every response (the site's and the API's). `connect-src`
/// allows the same-origin API, the OpenFreeMap basemap and public BOINC counts.
/// `script-src` adds one hash: `index.html`'s inline script that marks
/// scripting as running, so blocked scripts leave the static fallback shown.
///
/// HSTS starts at five minutes, for the host that sends it alone (no
/// `includeSubDomains`) and without `preload`: a browser keeps it for
/// `max-age` even after a release removes it, so it grows in steps (#955).
pub const SECURITY_HEADERS: [(&str, &str); 5] = [
    (
        "content-security-policy",
        "default-src 'self'; \
         script-src 'self' 'sha256-ZnYJX5ypMaaAhxxWhSEjbMkhO2A9yPmbzEQH3LFaITA='; \
         style-src 'self' 'unsafe-inline'; \
         img-src 'self' data: blob: https:; font-src 'self' https://tiles.openfreemap.org; \
         connect-src 'self' https://tiles.openfreemap.org https://boinc.usnewsmap.com; \
         worker-src 'self' blob:; child-src blob:; object-src 'none'; base-uri 'self'; \
         form-action 'self'",
    ),
    ("referrer-policy", "strict-origin-when-cross-origin"),
    ("x-content-type-options", "nosniff"),
    (
        "permissions-policy",
        "geolocation=(), camera=(), microphone=()",
    ),
    ("strict-transport-security", "max-age=300"),
];

/// The longest file name the filesystem takes (Linux `NAME_MAX`).
const NAME_MAX: usize = 255;

/// The longest name `ServeDir` can look up: it also probes `<name>.br` and
/// `<name>.gz`, which must fit `NAME_MAX` too. The site has no names near it.
const NAME_LIMIT: usize = NAME_MAX - ".br".len();

/// The site as a service for the API router's fallback.
pub fn router(dir: PathBuf, state: Arc<AppState>) -> Router {
    let index = dir.join("index.html");
    let spa = {
        let index = index.clone();
        let state = state.clone();
        move |req: Request| {
            let index = index.clone();
            let state = state.clone();
            async move { app_route(req, index, state).await }
        }
    };
    let files = ServeDir::new(dir)
        .precompressed_br()
        .precompressed_gzip()
        .fallback(spa.into_service());
    // A path segment too long to be a file name (or to take the `.br` or `.gz`
    // suffix) can't name one of ours, and `ServeDir` answers the filesystem's
    // "file name too long" with a 500, so such paths skip it and are answered
    // like any other path with no file.
    let sharing = state.clone();
    let static_map = state.clone();
    let preview = state.clone();
    let robots = state.clone();
    let app_paths = move |req: Request, next: Next| {
        let index = index.clone();
        let state = state.clone();
        async move {
            if req.uri().path() == "/sitemap.xml" && state.config.sitemap_state_url().is_some() {
                return sitemap::response(&state, &req);
            }
            if req.uri().path().starts_with("/sitemap-pages") {
                let snap = state.snapshot.load_full();
                let unindexed = page_sitemap::unindexed(&state, snap.refdata.version());
                if let Some(resp) =
                    page_sitemap::response(req.uri().path(), &snap.refdata, &unindexed)
                {
                    return resp;
                }
            }
            if let Some(location) = matches!(*req.method(), Method::GET | Method::HEAD)
                .then(|| search_redirect(req.uri()))
                .flatten()
            {
                return match HeaderValue::from_str(&location) {
                    Ok(location) => (
                        StatusCode::MOVED_PERMANENTLY,
                        [(header::LOCATION, location)],
                    )
                        .into_response(),
                    Err(_) => (StatusCode::BAD_REQUEST, "bad request").into_response(),
                };
            }
            // Search terms can contain dots, encoded slashes or long segments;
            // they are routes, never files in the static directory.
            if examples::for_path(req.uri().path()).is_some()
                || search_query(req.uri().path()).is_some()
                || matches!(req.uri().path(), "/" | "/index.html")
                || req
                    .uri()
                    .path()
                    .split('/')
                    .any(|s| decoded_len(s) > NAME_LIMIT)
            {
                app_route(req, index, state).await
            } else {
                next.run(req).await
            }
        }
    };
    Router::new()
        .route(
            "/share-image.png",
            axum::routing::get(move |uri| social::image(uri, sharing.clone())),
        )
        .route(
            "/search-map.png",
            axum::routing::get(move |uri| social::search_map(uri, static_map.clone())),
        )
        .route(
            "/search-preview/{revision}/{file}",
            axum::routing::get(move |uri| social::search_preview(uri, preview.clone())),
        )
        .fallback_service(files)
        .layer(middleware::from_fn(app_paths))
        .layer(middleware::from_fn(cache_control))
        .layer(middleware::from_fn_with_state(robots, robots_tag))
}

/// How many bytes a path segment is once percent-decoded, as `ServeDir`
/// decodes it before it names a file: each valid `%XX` escape is one byte.
fn decoded_len(segment: &str) -> usize {
    let b = segment.as_bytes();
    let (mut i, mut n) = (0, 0);
    while i < b.len() {
        let escape = b[i] == b'%'
            && i + 2 < b.len()
            && b[i + 1].is_ascii_hexdigit()
            && b[i + 2].is_ascii_hexdigit();
        i += if escape { 3 } else { 1 };
        n += 1;
    }
    n
}

/// The paths the app renders a page for (`web/src/route.ts`), with or
/// without a trailing slash. `/index.html` is the home page's file, which
/// `ServeDir` serves directly; since tower-http 0.7 it no longer serves a
/// file at a path with a trailing slash, so `/index.html/` comes here.
fn is_app_page(path: &str) -> bool {
    examples::for_path(path).is_some()
        || search_query(path).is_some()
        || page_doc_id(path)
        || blog::is_index(path)
        || blog::for_path(path).is_some()
        || matches!(
            path.trim_end_matches('/'),
            "" | "/datasets" | "/privacy" | "/credits" | "/index.html"
        )
}

/// Whether `path` is `/page/<doc_id>` (#2026): one segment, at most 200
/// characters, no space or reserved character once decoded. The API answers
/// for ids it has no layout for, so this is only the shape. Mirrors
/// `docIdForPath` in web/src/route.ts.
fn page_doc_id(path: &str) -> bool {
    page_doc_id_of(path).is_some()
}

/// The decoded doc id of a `/page/<doc_id>` path, when it has that shape.
fn page_doc_id_of(path: &str) -> Option<String> {
    let segment = path.strip_prefix("/page/")?;
    let segment = segment.strip_suffix('/').unwrap_or(segment);
    if segment.is_empty() || segment.contains('/') {
        return None;
    }
    let mut bytes = Vec::new();
    let mut chars = segment.bytes();
    while let Some(b) = chars.next() {
        let byte = if b == b'%' {
            let (Some(hi), Some(lo)) = (chars.next(), chars.next()) else {
                return None;
            };
            let (Some(hi), Some(lo)) = (char::from(hi).to_digit(16), char::from(lo).to_digit(16))
            else {
                return None;
            };
            u8::try_from(hi * 16 + lo).unwrap_or(0)
        } else {
            b
        };
        bytes.push(byte);
    }
    let id = String::from_utf8(bytes).ok()?;
    (id.encode_utf16().count() <= 200
        && id != "."
        && id != ".."
        && !id
            .chars()
            .any(|c| c.is_whitespace() || matches!(c, '/' | '\\' | '?' | '#')))
    .then_some(id)
}

/// The readable path segment for a plain exact-phrase search: lowercase
/// words joined by hyphens, quotes dropped. Search is case-insensitive and a
/// hyphen inside a word is a word break, so it means what the query did.
/// `None` when the query has syntax or a mode other than the default, where
/// quotes matter. Mirrors `slugFor` in web/src/route.ts.
fn slug_for(q: &str, phrase_mode: bool) -> Option<String> {
    if !phrase_mode {
        return None;
    }
    let mut text = q.trim();
    match text.strip_prefix('"').and_then(|t| t.strip_suffix('"')) {
        Some(inner) if text.len() >= 2 && !inner.contains('"') => text = inner,
        _ if text
            .split_whitespace()
            .any(|w| matches!(w, "AND" | "OR" | "NOT") || w.starts_with('-')) =>
        {
            return None
        }
        _ => {}
    }
    let words: Vec<String> = text
        .split(|c: char| c.is_whitespace() || c == '-')
        .filter(|w| !w.is_empty())
        .map(|w| {
            // Lowercasing can add a combining mark (İ), which splits a token.
            let lower = w.to_lowercase();
            lower.chars().all(char::is_alphanumeric).then_some(lower)
        })
        .collect::<Option<_>>()?;
    (!words.is_empty()).then(|| words.join("-"))
}

fn is_slug(q: &str) -> bool {
    !q.is_empty()
        && q.split('-').all(|part| {
            !part.is_empty()
                && part
                    .chars()
                    .all(|c| c.is_alphanumeric() && !c.is_uppercase())
        })
}

fn search_path(q: &str) -> String {
    search_path_in_mode(q, true)
}

fn search_path_in_mode(q: &str, phrase_mode: bool) -> String {
    if let Some(slug) = slug_for(q, phrase_mode) {
        let encoded: String = form_urlencoded::byte_serialize(slug.as_bytes()).collect();
        return format!("/search/{encoded}");
    }
    let encoded: String = form_urlencoded::byte_serialize(q.as_bytes()).collect();
    // CDNs normalize percent-encoded unreserved characters before forwarding.
    // Encoding '~' again would make proximity searches redirect to themselves.
    format!(
        "/search/{}",
        encoded.replace('+', "%20").replace("%7E", "~")
    )
}

/// The query a search path names, read in the default phrase mode.
fn search_query(path: &str) -> Option<String> {
    search_query_in_mode(path, true)
}

/// Outside phrase mode a hyphen is kept: `well-known` is an adjacent phrase
/// there only as one word, and its terms would otherwise become separate ANDs.
fn search_query_in_mode(path: &str, phrase_mode: bool) -> Option<String> {
    let segment = path.strip_prefix("/search/")?;
    let segment = segment.strip_suffix('/').unwrap_or(segment);
    if segment.is_empty() || segment.contains('/') {
        return None;
    }
    let mut bytes = Vec::new();
    let mut chars = segment.bytes();
    while let Some(b) = chars.next() {
        bytes.push(if b == b'%' {
            let hi = char::from(chars.next()?).to_digit(16)?;
            let lo = char::from(chars.next()?).to_digit(16)?;
            u8::try_from(hi * 16 + lo).ok()?
        } else {
            b
        });
    }
    let mut q = String::from_utf8(bytes).ok()?;
    if phrase_mode && is_slug(&q) {
        q = q.replace('-', " ");
    }
    (q.encode_utf16().count() <= 256 && q != "." && q != "..").then_some(q)
}

fn search_redirect(uri: &Uri) -> Option<String> {
    let mut params: Vec<_> = form_urlencoded::parse(uri.query().unwrap_or("").as_bytes()).collect();
    let phrase_mode = params.iter().all(|(k, v)| k != "mode" || v == "phrase");
    let q = match uri.path().trim_end_matches('/') {
        "" | "/index.html" => params.iter().find(|(k, _)| k == "q")?.1.to_string(),
        _ => search_query_in_mode(uri.path(), phrase_mode)?,
    };
    if q.is_empty() || q == "." || q == ".." || q.encode_utf16().count() > 256 {
        return None;
    }
    params.retain(|(k, _)| k != "q");
    let query = form_urlencoded::Serializer::new(String::new())
        .extend_pairs(params)
        .finish();
    let path = search_path_in_mode(&q, phrase_mode);
    let target = if query.is_empty() {
        path
    } else {
        format!("{path}?{query}")
    };
    (uri.path_and_query()?.as_str() != target).then_some(target)
}

pub(crate) static CURATED_SEARCHES: std::sync::LazyLock<std::collections::HashSet<String>> =
    std::sync::LazyLock::new(|| {
        crate::prewarm::examples()
            .iter()
            .map(examples::path)
            .collect()
    });

/// The dataset details page's path before it was renamed (#294).
const OLD_DATASETS_PATH: &str = "/status";

/// Where a request for `/status` goes: `/datasets`, keeping the query.
fn datasets_redirect(uri: &Uri) -> Option<String> {
    (uri.path().trim_end_matches('/') == OLD_DATASETS_PATH).then(|| match uri.query() {
        Some(q) => format!("/datasets?{q}"),
        None => "/datasets".to_owned(),
    })
}

/// Indexable pages name themselves in the head, even without JavaScript.
fn shell_for(path: &str, query: &str, index: Vec<u8>) -> Vec<u8> {
    let example = examples::for_path(path);
    let search = search_query(path);
    let Some(head) = head::for_page(path, query) else {
        return index;
    };
    let canonical = match &search {
        Some(q) => search_path(q),
        None => path.trim_end_matches('/').to_owned(),
    };
    let canonical = format!("https://usnewsmap.com{canonical}");
    let Ok(mut html) = String::from_utf8(index) else {
        return Vec::new();
    };
    head::apply(&mut html, &head);
    head::set_meta(&mut html, "property", "og:url", &canonical);
    let html = html.replacen(
        r#"<link rel="canonical" href="https://usnewsmap.com/" />"#,
        &format!(r#"<link rel="canonical" href="{canonical}" />"#),
        1,
    );
    let heading = if example.is_some() {
        format!(
            "<h1>{}</h1><p>{}</p>",
            escape_html(head.title.trim_end_matches(head::SUFFIX)),
            escape_html(&head.description)
        )
    } else if let Some(q) = search {
        format!("<h1>Newspaper results for {}</h1>", escape_html(&q))
    } else {
        // A fixed page (privacy, datasets, credits) is named by its title.
        format!(
            "<h1>{}</h1>",
            escape_html(head.title.trim_end_matches(head::SUFFIX))
        )
    };
    set_heading(html, &heading).into_bytes()
}

/// The home page's heading in `index.html`'s static content, which crawlers read
/// before (or without) the app. Another page swaps it for its own.
const HOME_H1: &str = "<h1>Where and when did America's newspapers print it?</h1>";

/// Puts `heading` where `index.html`'s home heading is, or at the top of its
/// static `<main>` when it has none, so each page has exactly one `<h1>`.
fn set_heading(html: String, heading: &str) -> String {
    if html.contains(HOME_H1) {
        html.replacen(HOME_H1, heading, 1)
    } else {
        html.replacen(
            r#"<main class="empty">"#,
            &format!(r#"<main class="empty">{heading}"#),
            1,
        )
    }
}

/// A `/page/<doc_id>` shell with the page's own head, canonical URL and
/// text, and whether it may be indexed: only when the release holds text
/// for the page. Any other page keeps the home page's head, so it says
/// nothing of its own and is not indexed.
async fn page_view(
    state: &Arc<AppState>,
    doc: &str,
    body: Vec<u8>,
) -> Result<(Vec<u8>, bool), ApiError> {
    use usnm_core::page_id::PageId;
    let Ok(id) = doc.parse::<PageId>() else {
        return Ok((body, false));
    };
    let Some(key) = id.page_key() else {
        return Ok((body, false));
    };
    let text = match crate::routes::page_text::plain_text(state, doc).await {
        Ok(text) => text,
        // The release holds no text this view can show: a definite answer.
        Err(
            ApiError::NotFound(_)
            | ApiError::BadRequest(_)
            | ApiError::Unsupported(_)
            | ApiError::PageTooLarge(_),
        ) => return Ok((body, false)),
        Err(error) => return Err(error),
    };
    let running = page::running_text(&text.lines);
    if running.is_empty() {
        return Ok((body, false));
    }
    let Ok(mut html) = String::from_utf8(body) else {
        return Ok((Vec::new(), false));
    };
    let snap = state.snapshot.load_full();
    let label = page::label(&key, &snap.refdata);
    head::apply(&mut html, &page::head(&label, &running));
    let canonical = format!("https://usnewsmap.com{}", page::canonical_path(&id));
    head::set_meta(&mut html, "property", "og:url", &canonical);
    let html = html.replacen(
        r#"<link rel="canonical" href="https://usnewsmap.com/" />"#,
        &format!(r#"<link rel="canonical" href="{canonical}" />"#),
        1,
    );
    let html = set_heading(html, &page::content(&label, &key, &text, &running));
    Ok((html.into_bytes(), true))
}

fn escape_html(text: &str) -> String {
    text.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
        .replace('\'', "&#39;")
}

fn insert_content(body: Vec<u8>, content: &str) -> Vec<u8> {
    // The built shell is UTF-8. Preserve its bytes if an invalid file is deployed.
    match String::from_utf8(body) {
        Ok(html) => html
            .replacen("</main>", &format!("{content}</main>"), 1)
            .into_bytes(),
        Err(error) => {
            tracing::error!("site index is not UTF-8");
            error.into_bytes()
        }
    }
}

fn insert_before_body_end(body: Vec<u8>, content: &str) -> Vec<u8> {
    match String::from_utf8(body) {
        Ok(html) => html
            .replacen("</body>", &format!("{content}</body>"), 1)
            .into_bytes(),
        Err(error) => {
            tracing::error!("site index is not UTF-8");
            error.into_bytes()
        }
    }
}

fn site_metadata(body: Vec<u8>, state: &AppState) -> Vec<u8> {
    let snap = state.snapshot.load();
    let rd = &snap.refdata;
    let count = |n: u64, one: &str, many: &str| {
        let digits = n.to_string();
        let mut grouped = String::new();
        for (i, ch) in digits.chars().enumerate() {
            if i > 0 && (digits.len() - i).is_multiple_of(3) {
                grouped.push(',');
            }
            grouped.push(ch);
        }
        format!("{grouped} {}", if n == 1 { one } else { many })
    };
    let from = rd.current.bounds.from.year();
    let to = rd.current.bounds.to.year();
    let years = if from == to {
        from.to_string()
    } else {
        format!("{from}–{to}")
    };
    let summary = format!(
        "{} from {}, {years}.",
        count(rd.pages, "page", "pages"),
        count(rd.titles.len() as u64, "newspaper", "newspapers"),
    );
    // JSON in a script data block must not be able to close its HTML element.
    let meta = crate::routes::meta_body(state, &snap)
        .to_string()
        .replace('<', "\\u003c");
    match String::from_utf8(body) {
        Ok(html) => html
            .replacen(
                "</head>",
                &format!(
                    "<script id=\"site-meta\" type=\"application/json\">{meta}</script></head>"
                ),
                1,
            )
            .replacen(
                r#"<p id="index-summary"></p>"#,
                &format!(r#"<p id="index-summary">{}</p>"#, escape_html(&summary)),
                1,
            )
            .into_bytes(),
        Err(error) => {
            tracing::error!("site index is not UTF-8");
            error.into_bytes()
        }
    }
}

/// `map` is the example's revisioned map; the old address redirects to it
/// once the renderer's identity can be read.
fn search_landing(
    body: Vec<u8>,
    preview: &str,
    example: &crate::prewarm::Example,
    map: Option<&str>,
) -> Vec<u8> {
    let body = insert_content(body, preview);
    let src = map.map_or_else(
        || {
            let query = form_urlencoded::Serializer::new(String::new())
                .append_pair("example", &example.id)
                .finish();
            format!("/search-map.png?{query}")
        },
        str::to_owned,
    );
    let map = format!(
        "<figure class=\"static-search-map\"><img src=\"{}\" width=\"1200\" height=\"630\" alt=\"Map and timeline of newspaper matches for {}\" loading=\"lazy\" decoding=\"async\"><figcaption>The map and timeline for this search. Interactive controls load automatically when available.</figcaption></figure>",
        escape_html(&src),
        escape_html(&example.title),
    );
    match String::from_utf8(body) {
        Ok(html) => html
            .replacen(
                r#"<div id="root">"#,
                r#"<div id="root"></div><div id="search-landing">"#,
                1,
            )
            .replacen(r#"id="site-fallback""#, r#"id="search-content""#, 1)
            .replacen(
                "The search and the map need JavaScript.",
                "The map and interactive filters need JavaScript; the sample results below do not.",
                1,
            )
            .replacen(
                r#"<main class="empty">"#,
                &format!(r#"<main class="search-static">{map}<div class="empty">"#),
                1,
            )
            .replacen(
                "</main>",
                "</div></main><footer class=\"empty\" aria-label=\"Search landing information\"><nav aria-label=\"Site information\"><p><a href=\"/\">Search other newspaper topics</a> · <a href=\"/privacy\">Privacy</a> · <a href=\"/datasets\">Dataset details</a> · <a href=\"/credits\">OCR credits</a></p></nav></footer>",
                1,
            )
            .into_bytes(),
        Err(error) => {
            tracing::error!("site index is not UTF-8");
            error.into_bytes()
        }
    }
}

/// How many other examples an example page links to.
const RELATED_LIMIT: usize = 6;

/// Links from an example page to the next examples of its era (in
/// `examples.json` order, wrapping around), so each indexable example is
/// linked from several pages and not only the home page's list. Only
/// examples `listed` accepts (the sitemap's) are linked: the others are
/// `noindex`. Empty when no other example of the era is listed. The page puts
/// it at the end of `<body>`, outside the static landing and the app's root,
/// so it stays once the app replaces the landing.
pub(super) fn related_links(
    example: &crate::prewarm::Example,
    listed: impl Fn(&str) -> bool,
) -> String {
    let era: Vec<_> = crate::prewarm::examples()
        .iter()
        .filter(|other| other.era == example.era)
        .collect();
    let at = era
        .iter()
        .position(|other| other.id == example.id)
        .unwrap_or_default();
    let links: String = era[at..]
        .iter()
        .chain(&era[..at])
        .skip(1)
        .map(|other| (other, examples::path(other)))
        .filter(|(_, path)| listed(path))
        .take(RELATED_LIMIT)
        .map(|(other, path)| {
            format!(
                r#"<li><a href="{}">{}</a>{}</li>"#,
                escape_html(&path),
                escape_html(&other.title),
                language_note(other)
            )
        })
        .collect();
    if links.is_empty() {
        return String::new();
    }
    format!(
        "<nav id=\"related-searches\" aria-label=\"More newspaper searches\"><h2>More searches from {}</h2><ul>{links}</ul></nav>",
        escape_html(&example.era.replace('-', "–"))
    )
}

/// " (Slovenian papers)" after a related link whose search is limited to
/// languages, so a list that mixes languages says which each one searches.
/// Empty for a search of every language, or when the title names them.
fn language_note(example: &crate::prewarm::Example) -> String {
    let mut names: Vec<String> = example
        .view
        .get("lang")
        .and_then(|v| v.as_array())
        .into_iter()
        .flatten()
        .filter_map(|code| code.as_str())
        .map(usnm_core::names::language_name)
        .collect();
    names.dedup();
    // "Sarajevo in Slovenian papers" already says so. "Danish West Indies
    // sale" names the islands, not the papers, so it still gets the note.
    if names.is_empty()
        || names.iter().all(|name| {
            ["papers", "press"]
                .iter()
                .any(|noun| example.title.contains(&format!("{name} {noun}")))
        })
    {
        return String::new();
    }
    format!(" ({} papers)", escape_html(&names.join(" and ")))
}

fn search_links(sitemap: &sitemap::Service) -> String {
    let links: String = sitemap
        .search_paths()
        .into_iter()
        .map(|path| {
            let example = examples::for_path(&path).expect("sitemap example path");
            format!(
                r#"<li><a class="example" href="{}"><strong>{}</strong><span>{}</span></a></li>"#,
                escape_html(&path),
                escape_html(&example.title),
                escape_html(&example.blurb)
            )
        })
        .collect();
    format!("<nav id=\"common-searches\" aria-label=\"Common newspaper searches\"><details><summary>Show newspaper searches</summary><ul class=\"examples\">{links}</ul></details></nav>")
}

#[cfg(test)]
fn preview_query(q: &str) -> String {
    let mut params = form_urlencoded::Serializer::new(String::new());
    params.append_pair("q", q);
    if usnm_core::query::is_plain(q) {
        params.append_pair("mode", "phrase");
    }
    params.finish()
}

#[derive(serde::Deserialize, serde::Serialize)]
pub(super) struct SearchPreview {
    html: String,
    total_hits: u64,
    sample_hits: usize,
    /// The facts and sample pages of the "About this search" section, which
    /// stays on the page below the app (`about_section`).
    #[serde(default)]
    about: String,
}

#[cfg(test)]
pub(crate) async fn search_preview_snapshot(
    state: &Arc<AppState>,
    snap: Arc<crate::Snapshot>,
    q: &str,
    background: bool,
) -> Result<String, ApiError> {
    Ok(
        search_preview_data(state, snap, &preview_query(q), background)
            .await?
            .html,
    )
}

async fn search_preview_data(
    state: &Arc<AppState>,
    snap: Arc<crate::Snapshot>,
    raw: &str,
    background: bool,
) -> Result<SearchPreview, ApiError> {
    use crate::routes::{cached_body, with_timeout, Job};
    use crate::version::Pinning;
    use usnm_core::ids::PageKey;
    use usnm_core::params::RawParams;
    use usnm_core::time::date_from_day;
    use usnm_search::{HitsQuery, SnippetLength};

    let search = snap.refdata.search_request(&RawParams::parse(raw)?)?;
    let canonical = search.canonical();
    let version = snap.refdata.version().to_owned();
    let key = snap.refdata.search_key(
        &format!("site-preview-{}", sitemap::renderer()),
        &canonical,
        &search.query,
    );
    let st = state.clone();
    let compute = async move {
        let rd = &snap.refdata;
        let indexes = rd.index_set_for_request(&search)?;
        let summary = with_timeout(
            &st,
            st.config.compute_cap,
            snap.backend.summary(
                &indexes,
                &search.query,
                &search.filters,
                &search.bucket_spec(),
            ),
        )
        .await?;
        let demo = if rd.current.synthetic {
            "<p class=\"notice notice--demo\" role=\"note\">Demo data: this server is running on a small synthetic corpus, not real newspapers.</p>"
        } else {
            ""
        };
        let facts = about_facts(&summary, &search.bucket_spec(), rd);
        let top = summary.places.iter().max_by(|a, b| {
            a.hits
                .cmp(&b.hits)
                .then_with(|| b.place_id.cmp(&a.place_id))
        });
        let Some(top) = top else {
            return Ok(SearchPreview {
                html: format!("<section aria-label=\"Sample results\"><h2>Sample results</h2>{demo}<p>No matching newspaper pages.</p></section>"),
                total_hits: summary.total_hits,
                sample_hits: 0,
                about: facts,
            });
        };
        let place = rd
            .place(&top.place_id)
            .map(|p| format!("{}, {}", p.name, p.state))
            .unwrap_or_else(|| top.place_id.clone());
        let page = HitsQuery {
            place_id: Some(top.place_id.clone()),
            limit: 10,
            // Readers here see these pages' text, not the full list's.
            snippet_length: SnippetLength::Long,
            ..HitsQuery::default()
        };
        let result = with_timeout(
            &st,
            st.config.compute_cap,
            snap.backend
                .hits(&indexes, &search.query, &search.filters, &page),
        )
        .await?;
        let mut html = format!("<section aria-label=\"Sample results\"><h2>Sample results</h2>{demo}<p>{} matching newspaper pages in total. {} has the most hits ({} pages). Showing up to 10 earliest results from this city.</p><ol>", summary.total_hits, escape_html(&place), result.total);
        let sample_hits = result.hits.len();
        let mut samples = String::new();
        for hit in result.hits {
            let title = rd
                .titles
                .get(&hit.lccn)
                .map_or(hit.lccn.as_str(), |title| title.name.as_str());
            let date = date_from_day(hit.day);
            let label = format!("{} — {date}, page {}", escape_html(title), hit.seq);
            let citation = match (!rd.current.synthetic)
                .then(|| PageKey::from_doc_id(&hit.doc_id).ok())
                .flatten()
                .map(|key| key.source_viewer_url(&hit.batch, None))
            {
                Some(url) => format!(r#"<a href="{}">{label}</a>"#, escape_html(&url)),
                None => label,
            };
            // The page's own view, which holds its whole text; crawlers
            // find the indexable `/page/<doc_id>` pages through these links.
            let full_text = (!rd.current.synthetic)
                .then(|| hit.doc_id.parse::<usnm_core::page_id::PageId>().ok())
                .flatten()
                .map(|id| {
                    format!(
                        r#" · <a href="{}">Full text</a>"#,
                        escape_html(&page::canonical_path(&id))
                    )
                })
                .unwrap_or_default();
            samples.push_str(&format!("<li><p>{citation}{full_text}</p>"));
            samples.push_str(&preview_sources(&hit, rd));
            for snippet in hit.snippets {
                // Backend snippets already escape text; only highlight tags are markup.
                samples.push_str(&format!(
                    "<p>{}</p>",
                    snippet.replace("<mark>", "").replace("</mark>", "")
                ));
            }
            samples.push_str("</li>");
        }
        html.push_str(&samples);
        html.push_str(
            "</ol><p>The interactive map and full results require JavaScript.</p></section>",
        );
        let about = format!(
            "{facts}<details><summary>Sample pages: the {sample_hits} earliest from {}</summary><ol>{samples}</ol></details>",
            escape_html(&place)
        );
        Ok::<_, ApiError>(SearchPreview {
            html,
            total_hits: summary.total_hits,
            sample_hits,
            about,
        })
    };
    let job = Job::search("site-preview", background, state.config.compute_cap);
    let (_, body) = cached_body(
        state,
        job,
        key,
        &Pinning::Unversioned,
        &version,
        "/search",
        &canonical,
        compute,
    )
    .await?;
    let body = body.ok_or(ApiError::Busy)?;
    serde_json::from_slice(&body)
        .map_err(|error| ApiError::Backend(format!("invalid search preview cache: {error}")))
}

/// How many places the "About this search" section lists.
const ABOUT_PLACES: usize = 5;

/// The "About this search" section of an example page: what its pages say,
/// if a summary was written, then what the search finds, in figures, then
/// sample pages. The API puts it at
/// the end of `<body>`, below the app, so it stays once the app replaces the
/// static landing; `web/src/relatedSearches.ts` hides it when the address
/// leaves the example. Empty when there is nothing to say.
fn about_section(example: &crate::prewarm::Example, about: &str) -> String {
    if about.is_empty() {
        return String::new();
    }
    format!(
        "<section id=\"search-about\" aria-labelledby=\"search-about-title\"><h2 id=\"search-about-title\">About this search: {}</h2>{}{about}</section>",
        escape_html(&example.title),
        generated_summary(example)
    )
}

/// One example's written summary (`scripts/examples/SUMMARIES.md`).
#[derive(serde::Deserialize)]
#[serde(deny_unknown_fields)]
struct WrittenSummary {
    /// The example's `aggregate` query when its pages were sampled.
    aggregate: String,
    /// How many pages were sampled.
    pages: u64,
    summary: String,
}

static WRITTEN_SUMMARIES: std::sync::LazyLock<std::collections::HashMap<String, WrittenSummary>> =
    std::sync::LazyLock::new(|| {
        serde_json::from_str(include_str!("site/example_summaries.json")).unwrap_or_else(|error| {
            // Checked by this module's tests; never block serving over it.
            tracing::error!(%error, "example_summaries.json is unreadable; showing no summaries");
            Default::default()
        })
    });

/// What the example's sampled pages say, written ahead of time by Claude,
/// with a note that says so. Empty when the example has no summary, or its
/// query has changed since the pages were sampled.
fn generated_summary(example: &crate::prewarm::Example) -> String {
    WRITTEN_SUMMARIES
        .get(&example.id)
        .filter(|written| written.aggregate == example.aggregate)
        .map(|written| {
            format!(
                "<p>{}</p><p class=\"about-generated-note\">Written by Claude, an AI model, from the machine-read text of {}. It may contain errors.</p>",
                escape_html(&written.summary),
                plural(written.pages, "sampled page", "sampled pages")
            )
        })
        .unwrap_or_default()
}

/// The figures the "About this search" section gives, as HTML.
fn about_facts(
    summary: &usnm_search::Summary,
    buckets: &usnm_core::time::BucketSpec,
    rd: &crate::refdata::RefData,
) -> String {
    use usnm_core::time::date_from_day;

    let (Some(first), Some(last)) = (summary.first_day, summary.last_day) else {
        return "<p>No matching newspaper pages.</p>".to_owned();
    };
    let pages = plural(summary.total_hits, "matching page", "matching pages");
    let papers = plural(summary.papers.len() as u64, "newspaper", "newspapers");
    let days = plural(summary.days, "day", "days");
    let span = if first == last {
        format!("on {}", long_date(date_from_day(first)))
    } else {
        format!(
            "from {} to {}, on about {days}",
            long_date(date_from_day(first)),
            long_date(date_from_day(last))
        )
    };
    let mut html = format!("<p>{pages} in {papers}, {span}.");
    // The busiest bucket of the timeline; the earliest on a tie.
    let peak = summary
        .series
        .iter()
        .enumerate()
        .rev()
        .max_by_key(|(_, hits)| **hits)
        .filter(|(_, hits)| **hits > 0);
    if let Some((index, hits)) = peak {
        if summary.series.iter().filter(|h| **h > 0).count() > 1 {
            html.push_str(&format!(
                " The most came in {} ({}).",
                bucket_label(buckets, index),
                plural(*hits, "page", "pages")
            ));
        }
    }
    html.push_str("</p>");
    let mut places: Vec<_> = summary.places.iter().collect();
    places.sort_by(|a, b| {
        b.hits
            .cmp(&a.hits)
            .then_with(|| a.place_id.cmp(&b.place_id))
    });
    if !places.is_empty() {
        html.push_str("<p>Places with the most matching pages:</p><ol>");
        for place in places.iter().take(ABOUT_PLACES) {
            let name = rd.place(&place.place_id).map_or_else(
                || place.place_id.clone(),
                |p| format!("{}, {}", p.name, p.state),
            );
            html.push_str(&format!(
                "<li>{}: {}</li>",
                escape_html(&name),
                plural(place.hits, "page", "pages")
            ));
        }
        html.push_str("</ol>");
    }
    let languages: Vec<String> = summary
        .languages
        .iter()
        .map(|l| {
            format!(
                "{} ({})",
                escape_html(&usnm_core::names::language_name(&l.key)),
                plural(l.hits, "page", "pages")
            )
        })
        .collect();
    if languages.len() > 1 || summary.languages.iter().any(|l| l.key != "eng") {
        // Releases with page-language baselines count each page's detected
        // languages; older ones count the paper's catalogued languages. Either
        // way a page with several counts in each.
        let counted: u64 = summary.languages.iter().map(|l| l.hits).sum();
        let (heading, note) =
            languages_wording(rd.uses_page_language(), counted > summary.total_hits);
        html.push_str(&format!(
            "<p>{heading}: {}.{note}</p>",
            languages.join(", ")
        ));
    }
    html
}

/// "1 page", "4,210 pages".
/// The languages line's heading and overlap note: page-language releases
/// count each page's detected languages, older ones the paper's catalogue.
fn languages_wording(by_page: bool, overlap: bool) -> (&'static str, &'static str) {
    let heading = if by_page {
        "Languages of the pages"
    } else {
        "Languages of the papers"
    };
    let note = match (overlap, by_page) {
        (false, _) => "",
        (true, true) => " A page read as several languages counts in each.",
        (true, false) => " A paper catalogued in several languages counts in each.",
    };
    (heading, note)
}

fn plural(n: u64, one: &str, many: &str) -> String {
    if n == 1 {
        format!("1 {one}")
    } else {
        format!("{} {many}", group_digits(n))
    }
}

/// 4210 as "4,210".
fn group_digits(n: u64) -> String {
    let digits = n.to_string();
    let mut out = String::new();
    for (i, c) in digits.chars().enumerate() {
        if i > 0 && (digits.len() - i).is_multiple_of(3) {
            out.push(',');
        }
        out.push(c);
    }
    out
}

/// "April 15, 1912".
fn long_date(date: chrono::NaiveDate) -> String {
    date.format("%B %-d, %Y").to_string()
}

/// A timeline bucket in words: "1912", "April 1912", "the week of April 15,
/// 1912" or "April 15, 1912".
fn bucket_label(buckets: &usnm_core::time::BucketSpec, index: usize) -> String {
    use usnm_core::time::BucketUnit;
    let start = buckets.bucket_start(index);
    match buckets.unit {
        BucketUnit::Year => start.format("%Y").to_string(),
        BucketUnit::Month => start.format("%B %Y").to_string(),
        BucketUnit::Week => format!("the week of {}", long_date(start)),
        BucketUnit::Day => long_date(start),
    }
}

fn preview_sources(hit: &usnm_search::Hit, rd: &crate::refdata::RefData) -> String {
    let mut html = String::new();
    if let Some(ocr) = crate::routes::ocr_for_hit(hit, rd) {
        let href = ocr.engine.as_deref().map_or_else(
            || "/credits".to_owned(),
            |engine| {
                let fragment: String = form_urlencoded::byte_serialize(engine.as_bytes()).collect();
                format!("/credits#{}", fragment.replace('+', "%20"))
            },
        );
        html.push_str(&format!("<p>Our OCR: machine-read text replacing missing or poorly read Library of Congress text. Expect some misread characters. <a href=\"{}\">Engine and model credits</a>.</p>", escape_html(&href)));
    }
    let matched = hit.matched_in.as_deref().unwrap_or_default();
    if matched == [usnm_search::SNIPPETS_FROM_AMERICAN_STORIES] {
        html.push_str("<p>The Library of Congress text does not contain the match. It was found in American Stories (Dell et al. 2023), a second machine reading of the scans. <a href=\"/credits\">OCR credits</a>.</p>");
    }
    if matched.contains(&usnm_search::SNIPPETS_FROM_LOC_ORIGINAL)
        && !matched.contains(&usnm_search::MATCHED_IN_LOC)
    {
        html.push_str("<p>Our OCR text does not contain the match. It was found in the original Library of Congress OCR text retained beside ours.</p>");
    }
    match hit.snippet_source {
        Some(usnm_search::SNIPPETS_FROM_AMERICAN_STORIES) => {
            html.push_str("<p>These excerpts come from American Stories OCR.</p>");
        }
        Some(usnm_search::SNIPPETS_FROM_LOC_ORIGINAL) => {
            html.push_str("<p>These excerpts come from the original Library of Congress OCR.</p>");
        }
        _ => {}
    }
    html
}

/// A path with no file behind it: `index.html` for app routes (404 unless
/// the app has a page there), else a plain 404.
async fn app_route(req: Request, index: PathBuf, state: Arc<AppState>) -> Response {
    let path = req.uri().path();
    // The last segment ignoring a trailing slash, so `/favicon.svg/` is a
    // missing file (a plain 404), not an app route.
    let last = path
        .trim_end_matches('/')
        .rsplit('/')
        .next()
        .unwrap_or_default();
    if path.starts_with("/assets/") || (last.contains('.') && !is_app_page(path)) {
        // HEAD gets the status without a body.
        if req.method() == Method::HEAD {
            return StatusCode::NOT_FOUND.into_response();
        }
        return (StatusCode::NOT_FOUND, "not found").into_response();
    }
    if !matches!(*req.method(), Method::GET | Method::HEAD) {
        return StatusCode::METHOD_NOT_ALLOWED.into_response();
    }
    if let Some(location) = datasets_redirect(req.uri()) {
        return match HeaderValue::from_str(&location) {
            Ok(location) => (
                StatusCode::MOVED_PERMANENTLY,
                [(header::LOCATION, location)],
            )
                .into_response(),
            Err(_) => (StatusCode::BAD_REQUEST, "bad request").into_response(),
        };
    }
    let status = if is_app_page(path) {
        StatusCode::OK
    } else {
        StatusCode::NOT_FOUND
    };
    // Set for a `/page/<doc_id>` the release holds no text for.
    let mut page_noindex = false;
    let mut body = match tokio::fs::read(&index).await {
        Ok(body) => {
            social::shell(
                req.uri(),
                shell_for(path, req.uri().query().unwrap_or_default(), body),
                &state,
            )
            .await
        }
        Err(e) => {
            tracing::error!(error = %e, path = %index.display(), "site index missing");
            return (StatusCode::NOT_FOUND, "not found").into_response();
        }
    };
    if status == StatusCode::OK {
        if let Some(example) = examples::for_path(path) {
            // Only admitted examples add backend work on a page load.
            if !noindex(req.uri(), &state.sitemap) {
                match search_preview_data(
                    &state,
                    state.snapshot.load_full(),
                    &example.aggregate,
                    false,
                )
                .await
                {
                    Ok(preview) => {
                        let map = social::search_map_path(&state, example).await;
                        let related = related_links(example, |path| state.sitemap.contains(path));
                        body = search_landing(body, &preview.html, example, map.as_deref());
                        body =
                            insert_before_body_end(body, &about_section(example, &preview.about));
                        body = insert_before_body_end(body, &related);
                    }
                    Err(error) => {
                        tracing::warn!("search page preview unavailable");
                        return error.into_response();
                    }
                }
            }
        } else if matches!(path, "/" | "/index.html") {
            body = insert_content(body, &search_links(&state.sitemap));
        } else if let Some(doc) = page_doc_id_of(path) {
            // The view reads the store as `/v1/pages/{id}/words` does, so it
            // counts against the same per-client budget.
            if let Some(limiter) = &state.limiter {
                let peer = req
                    .extensions()
                    .get::<axum::extract::ConnectInfo<std::net::SocketAddr>>()
                    .map(|c| c.0.ip());
                if let Err(wait) = limiter.check(req.headers(), peer) {
                    return ApiError::RateLimited(wait).into_response();
                }
            }
            // The release the view starts in: a reload while it reads the
            // store makes its answer the old release's.
            let release = state.snapshot.load().refdata.version().to_owned();
            match page_view(&state, &doc, body).await {
                Ok((page_body, indexable)) => {
                    body = page_body;
                    page_noindex = !indexable;
                    page_sitemap::note_view(&state, &doc, &release, indexable);
                }
                // A failure that may pass (busy, storage) is retryable, so
                // a crawler keeps what it has rather than reading `noindex`.
                Err(error) => return error.into_response(),
            }
        }
    }
    body = site_metadata(body, &state);
    let mut headers = HeaderMap::new();
    headers.insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("text/html; charset=utf-8"),
    );
    if page_noindex {
        headers.insert(
            header::HeaderName::from_static("x-robots-tag"),
            HeaderValue::from_static("noindex"),
        );
    }
    // A page gets a validator; the not-found shell doesn't, since a 404
    // ignores preconditions (RFC 9110 §13.2.1).
    if status == StatusCode::OK {
        let etag = page_etag(&body);
        if not_modified(req.headers(), &etag) {
            // The 304 carries what a cache keeps from it, as the 200 would,
            // `Vary` included: the compression layer adds `Accept-Encoding`
            // to the 200 but never sees this empty body. (CORS adds its own.)
            return (
                StatusCode::NOT_MODIFIED,
                [
                    (header::ETAG, etag),
                    (header::CACHE_CONTROL, HeaderValue::from_static("no-cache")),
                    (header::VARY, HeaderValue::from_static("accept-encoding")),
                ],
            )
                .into_response();
        }
        headers.insert(header::ETAG, etag);
    }
    // HEAD: the headers GET would send, without sending the body.
    if req.method() == Method::HEAD {
        headers.insert(header::CONTENT_LENGTH, HeaderValue::from(body.len()));
        return (status, headers).into_response();
    }
    (status, headers, body).into_response()
}

/// A page's validator, from the bytes it sends, so every replica serving
/// one build sends the same one. Weak, because the compression layer sends
/// those bytes in more than one encoding.
fn page_etag(body: &[u8]) -> HeaderValue {
    let digest = Sha256::digest(body);
    let tag = format!(
        "W/\"{:016x}\"",
        u64::from_be_bytes(digest[..8].try_into().expect("8 bytes"))
    );
    HeaderValue::from_str(&tag).expect("hex is a valid header value")
}

/// Whether `If-None-Match` names `etag` (or is `*`), compared weakly as
/// RFC 9110 §13.1.2 asks: `W/"x"` and `"x"` match.
fn not_modified(headers: &HeaderMap, etag: &HeaderValue) -> bool {
    let Ok(ours) = etag.to_str() else {
        return false;
    };
    let ours = ours.strip_prefix("W/").unwrap_or(ours);
    headers
        .get_all(header::IF_NONE_MATCH)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .any(|v| v.trim() == "*" || entity_tags(v).any(|t| t == ours))
}

/// The tags in an `If-None-Match` list, each with its quotes and without
/// `W/`, up to anything malformed. A tag can hold commas (and `*`), so the
/// list is read tag by tag, not split.
fn entity_tags(list: &str) -> impl Iterator<Item = &str> {
    let mut rest = list;
    std::iter::from_fn(move || {
        rest = rest.trim_start_matches(|c: char| c == ',' || c.is_ascii_whitespace());
        let tag = rest.strip_prefix("W/").unwrap_or(rest);
        // The closing quote, counting the opening one.
        let end = tag.strip_prefix('"')?.find('"')? + 2;
        let (opaque, after) = tag.split_at(end);
        rest = after;
        Some(opaque)
    })
}

async fn cache_control(req: Request, next: Next) -> Response {
    let basemap = req.uri().path().starts_with("/basemap/");
    let archive = basemap && req.uri().path().ends_with(".pmtiles.bin");
    let immutable = req.uri().path().starts_with("/assets/") || basemap;
    let mut resp = next.run(req).await;
    let html = resp
        .headers()
        .get(header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .is_some_and(|v| v.starts_with("text/html"));
    // A missing file: a cache that kept it (the edge's, for one) could go on
    // answering 404 for a file the next deploy brings.
    if resp.status() == StatusCode::NOT_FOUND && !html {
        resp.headers_mut()
            .insert(header::CACHE_CONTROL, HeaderValue::from_static("no-store"));
        return resp;
    }
    // The 404 app shell names this release's assets, like the 200 one.
    if !resp.status().is_success() && !(html && resp.status() == StatusCode::NOT_FOUND) {
        return resp;
    }
    if resp.headers().contains_key(header::CACHE_CONTROL) {
        return resp;
    }
    if archive && resp.status().is_success() {
        resp.headers_mut().insert(
            header::CONTENT_TYPE,
            HeaderValue::from_static("application/vnd.pmtiles"),
        );
    }
    let value = if immutable && !html {
        "public, max-age=31536000, immutable"
    } else if html {
        "no-cache"
    } else {
        "public, max-age=3600"
    };
    resp.headers_mut()
        .insert(header::CACHE_CONTROL, HeaderValue::from_static(value));
    resp
}

/// Only admitted example pages are indexable; parameter variants are not.
/// A `/page/<doc_id>` view with parameters isn't either; the bare page is
/// unless the release holds no text for it (`page_view`).
fn noindex(uri: &Uri, sitemap: &sitemap::Service) -> bool {
    if page_doc_id(uri.path()) {
        // The bare page may be indexed; the view decides by its text.
        return uri.query().is_some_and(|q| !q.is_empty());
    }
    if let Some(example) = examples::for_path(uri.path()) {
        return !sitemap.contains(&examples::path(example))
            || uri.query().is_some_and(|q| !q.is_empty());
    }
    if uri.path().starts_with("/examples/") || search_query(uri.path()).is_some() {
        return true;
    }
    match uri.path().trim_end_matches('/') {
        OLD_DATASETS_PATH => true,
        "" | "/index.html" => uri
            .query()
            .is_some_and(|q| form_urlencoded::parse(q.as_bytes()).any(|(k, _)| k == "q")),
        _ => false,
    }
}

async fn robots_tag(State(state): State<Arc<AppState>>, req: Request, next: Next) -> Response {
    let noindex = noindex(req.uri(), &state.sitemap);
    let mut resp = next.run(req).await;
    if noindex {
        resp.headers_mut().insert(
            header::HeaderName::from_static("x-robots-tag"),
            HeaderValue::from_static("noindex"),
        );
    }
    resp
}

/// The hostnames the redirect middleware compares against, lowercase.
#[derive(Clone, Debug)]
pub struct RedirectHosts {
    /// The site's canonical hostname; the only host a redirect points at.
    pub site: String,
    /// The API hostname, when set: non-API paths on it redirect to `site`.
    pub api: Option<String>,
}

/// The request's host without a port, from the URI (HTTP/2) or `Host`.
fn requested_host(req: &Request) -> Option<&str> {
    req.uri().host().or_else(|| {
        req.headers()
            .get(header::HOST)
            .and_then(|h| h.to_str().ok())
            .map(|h| h.split(':').next().unwrap_or(h))
    })
}

/// Paths the API host keeps serving: the API, its probes, the MCP endpoint and
/// the files crawlers and clients fetch from it.
pub(crate) fn served_on_api_host(path: &str) -> bool {
    let under = |prefix: &str| {
        path == prefix
            || path
                .strip_prefix(prefix)
                .is_some_and(|rest| rest.starts_with('/'))
    };
    under("/v1")
        || under("/api/v1")
        || crate::mcp::is_mcp_path(path)
        || under("/.well-known")
        || matches!(path, "/healthz" | "/readyz" | "/robots.txt")
}

/// Redirects requests for `www.{site}` to `https://{site}` (301), and, when an
/// API host is set, requests on it for anything but the API surface (308),
/// keeping the path and query. The target is always the configured site host,
/// never the request's.
pub async fn www_redirect(
    State(hosts): State<Arc<RedirectHosts>>,
    req: Request,
    next: Next,
) -> Response {
    let host = hosts.site.as_str();
    // HTTP/2 carries the host in the URI's authority, HTTP/1.1 in `Host`.
    let requested = requested_host(&req);
    let is_www = requested.is_some_and(|h| {
        let (h, host) = (h.as_bytes(), host.as_bytes());
        h.len() == host.len() + 4
            && h[..4].eq_ignore_ascii_case(b"www.")
            && h[4..].eq_ignore_ascii_case(host)
    });
    let is_api_page = !is_www
        && hosts.api.as_deref().is_some_and(|api| {
            requested.is_some_and(|h| h.eq_ignore_ascii_case(api))
                && !served_on_api_host(req.uri().path())
        });
    if !is_www && !is_api_page {
        return next.run(req).await;
    }
    let path = req.uri().path_and_query().map_or("/", |p| p.as_str());
    let location = format!("https://{host}{path}");
    match HeaderValue::from_str(&location) {
        Ok(location) if is_www => (
            StatusCode::MOVED_PERMANENTLY,
            [(header::LOCATION, location)],
        )
            .into_response(),
        Ok(location) => (
            StatusCode::PERMANENT_REDIRECT,
            [
                (header::LOCATION, location),
                (
                    header::CACHE_CONTROL,
                    HeaderValue::from_static("public, max-age=300"),
                ),
            ],
        )
            .into_response(),
        Err(_) => (StatusCode::BAD_REQUEST, "bad request").into_response(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn example_pages_link_other_examples_of_their_era() {
        let sitemap = sitemap::Service::default();
        for example in crate::prewarm::examples() {
            let links = related_links(example, |path| sitemap.contains(path));
            let others = crate::prewarm::examples()
                .iter()
                .filter(|other| other.era == example.era && other.id != example.id)
                .count();
            assert_eq!(
                links.matches("<li>").count(),
                others.min(RELATED_LIMIT),
                "{}",
                example.id
            );
            let own = format!(r#"href="{}""#, examples::path(example));
            assert!(!links.contains(&own), "{}", example.id);
            for path in links.split(r#"href=""#).skip(1) {
                let path = path.split('"').next().unwrap();
                assert!(examples::for_path(path).is_some_and(|e| e.era == example.era));
            }
        }
    }

    #[test]
    fn about_figures_read_as_words() {
        use usnm_core::time::{BucketSpec, BucketUnit};
        assert_eq!(group_digits(0), "0");
        assert_eq!(group_digits(999), "999");
        assert_eq!(group_digits(4210), "4,210");
        assert_eq!(group_digits(1_234_567), "1,234,567");
        assert_eq!(plural(1, "page", "pages"), "1 page");
        assert_eq!(plural(1000, "page", "pages"), "1,000 pages");
        let d = |s| chrono::NaiveDate::parse_from_str(s, "%Y-%m-%d").unwrap();
        let spec = |unit| BucketSpec::new(unit, d("1912-01-01"), d("1913-12-31"));
        assert_eq!(bucket_label(&spec(BucketUnit::Year), 1), "1913");
        assert_eq!(bucket_label(&spec(BucketUnit::Month), 3), "April 1912");
        assert_eq!(
            bucket_label(&spec(BucketUnit::Week), 15),
            "the week of April 15, 1912"
        );
        assert_eq!(bucket_label(&spec(BucketUnit::Day), 0), "January 1, 1912");
        assert_eq!(
            languages_wording(true, true),
            (
                "Languages of the pages",
                " A page read as several languages counts in each."
            )
        );
        assert_eq!(
            languages_wording(false, true),
            (
                "Languages of the papers",
                " A paper catalogued in several languages counts in each."
            )
        );
        assert_eq!(languages_wording(true, false).1, "");
    }

    #[test]
    fn written_summaries_match_their_examples() {
        let written: std::collections::HashMap<String, WrittenSummary> =
            serde_json::from_str(include_str!("site/example_summaries.json")).unwrap();
        assert!(!written.is_empty());
        for (id, summary) in &written {
            assert!(
                crate::prewarm::examples().iter().any(|e| &e.id == id),
                "{id} is not an example"
            );
            assert!(summary.pages > 0, "{id}");
            let words = summary.summary.split_whitespace().count();
            assert!((40..=120).contains(&words), "{id}: {words} words");
        }
    }

    #[test]
    fn a_summary_shows_only_for_the_query_it_was_written_from() {
        let example = |aggregate: &str| -> crate::prewarm::Example {
            serde_json::from_value(serde_json::json!({
                "id": "cross-of-gold", "aggregate": aggregate, "title": "Gold & silver",
                "blurb": "", "view": {}, "era": "1877-1900",
            }))
            .unwrap()
        };
        let written = &WRITTEN_SUMMARIES["cross-of-gold"];
        let html = about_section(&example(&written.aggregate), "<p>Figures.</p>");
        assert!(
            html.contains(&format!(
                "Gold &amp; silver</h2><p>{}</p><p class=\"about-generated-note\">Written by Claude, an AI model, from the machine-read text of {} sampled pages. It may contain errors.</p><p>Figures.</p></section>",
                escape_html(&written.summary),
                written.pages
            )),
            "{html}"
        );
        let html = about_section(&example("q=other"), "<p>Figures.</p>");
        assert!(html.contains("</h2><p>Figures.</p></section>"), "{html}");
        assert_eq!(about_section(&example(&written.aggregate), ""), "");
    }

    #[test]
    fn related_links_name_a_limited_language() {
        let sarajevo = crate::prewarm::examples()
            .iter()
            .find(|e| e.id == "sarajevo-1914-slovenian")
            .unwrap();
        let links = related_links(sarajevo, |_| true);
        assert!(
            links.contains(r#"<li><a href="/examples/corfu-declaration-slovenian">Corfu Declaration, 1917</a> (Slovenian papers)</li>"#),
            "{links}"
        );
        assert!(
            links.contains(r#"<li><a href="/examples/canal-de-panama-spanish">Canal de Panamá</a> (Spanish papers)</li>"#),
            "{links}"
        );
        let calumet = crate::prewarm::examples()
            .iter()
            .find(|e| e.id == "calumet-strike-slovenian")
            .unwrap();
        let links = related_links(calumet, |_| true);
        assert!(
            links.contains(r#">Sarajevo in Slovenian papers</a></li>"#),
            "{links}"
        );
        let note = |id: &str| {
            language_note(
                crate::prewarm::examples()
                    .iter()
                    .find(|e| e.id == id)
                    .unwrap(),
            )
        };
        assert_eq!(note("danish-west-indies-sale-danish"), " (Danish papers)");
        assert_eq!(note("sarajevo-1914-slovenian"), "");
    }

    #[test]
    fn previews_match_the_default_interactive_search_mode() {
        use usnm_core::params::RawParams;

        for (q, expected) in [
            ("Spanish influenza", r#""spanish influenza""#),
            ("gold OR silver", "gold OR silver"),
            (r#""cross of gold""#, r#""cross of gold""#),
            ("copperhead*", "copperhead*"),
        ] {
            let raw = RawParams::parse(&preview_query(q)).unwrap();
            let query = usnm_core::query::build(
                raw.get("q").unwrap(),
                raw.get("mode")
                    .map(|mode| usnm_core::query::Mode::parse(mode).unwrap()),
                0,
                0,
                usnm_core::text::Analyzer::default(),
            )
            .unwrap();
            assert_eq!(query.to_string(), expected, "{q}");
        }
    }

    #[test]
    fn connect_src_allows_only_the_api_basemap_and_boinc() {
        let csp = SECURITY_HEADERS
            .iter()
            .find(|(name, _)| *name == "content-security-policy")
            .unwrap()
            .1;
        let connect = csp
            .split(';')
            .map(str::trim)
            .find(|directive| directive.starts_with("connect-src "))
            .unwrap();
        assert_eq!(
            connect,
            "connect-src 'self' https://tiles.openfreemap.org https://boinc.usnewsmap.com"
        );
        assert!(!csp.contains("blob.core.windows.net"));
    }

    #[test]
    fn script_src_allows_exactly_the_index_inline_scripts() {
        use base64::Engine;
        let csp = SECURITY_HEADERS
            .iter()
            .find(|(name, _)| *name == "content-security-policy")
            .unwrap()
            .1;
        let script_src = csp
            .split(';')
            .map(str::trim)
            .find(|directive| directive.starts_with("script-src "))
            .unwrap();
        let index = std::fs::read_to_string(
            std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../web/index.html"),
        )
        .unwrap();
        let hashes: Vec<String> = index
            .split("<script>")
            .skip(1)
            .map(|rest| {
                let body = &rest[..rest.find("</script>").unwrap()];
                let digest = base64::engine::general_purpose::STANDARD
                    .encode(Sha256::digest(body.as_bytes()));
                format!("'sha256-{digest}'")
            })
            .collect();
        assert_eq!(hashes.len(), 1, "{index}");
        let expected = format!("script-src 'self' {}", hashes.join(" "));
        assert_eq!(script_src, expected);
    }

    #[test]
    fn hsts_is_short_and_for_this_host_alone() {
        let hsts = SECURITY_HEADERS
            .iter()
            .find(|(name, _)| *name == "strict-transport-security")
            .unwrap()
            .1;
        assert_eq!(hsts, "max-age=300");
        let lower = hsts.to_ascii_lowercase();
        assert!(!lower.contains("includesubdomains") && !lower.contains("preload"));
    }

    #[test]
    fn if_none_match_compares_weakly_and_takes_a_list() {
        let etag = page_etag(b"<!doctype html>");
        let tag = etag.to_str().unwrap();
        assert!(tag.starts_with("W/\"") && tag.len() == 2 + 16 + 2, "{tag}");
        assert_eq!(page_etag(b"<!doctype html>"), etag);
        assert_ne!(page_etag(b"<!doctype html> "), etag);
        let strong = tag.trim_start_matches("W/");
        let matches = |values: &[&str]| {
            let mut h = HeaderMap::new();
            for v in values {
                h.append(header::IF_NONE_MATCH, HeaderValue::from_str(v).unwrap());
            }
            not_modified(&h, &etag)
        };
        assert!(matches(&[tag]));
        assert!(matches(&[strong]));
        assert!(matches(&["*"]));
        assert!(matches(&[&format!("\"other\", {tag}")]));
        assert!(matches(&[&format!("\"a,b\",W/\"c\" , {strong}")]));
        assert!(matches(&["\"other\"", tag]));
        assert!(!matches(&[]));
        assert!(!matches(&["\"other\""]));
        assert!(!matches(&["W/\"0000000000000000\""]));
        // One tag that holds commas and `*`, not a list with `*` in it.
        assert!(!matches(&["\"old,*,release\""]));
        // Nothing after a malformed entry counts.
        assert!(!matches(&[&format!("garbage, {tag}")]));
        assert!(!matches(&[&format!("\"unclosed, {tag}")]));
    }

    #[test]
    fn app_pages() {
        for path in [
            "/",
            "//",
            "/datasets",
            "/datasets/",
            "/privacy",
            "/privacy/",
            "/credits",
            "/credits/",
            "/blog",
            "/blog/",
            "/blog/2026-12-13-update",
            "/blog/2026-12-13-update/",
            "/index.html",
            "/index.html/",
            "/search/gold",
            "/search/%22cross%20of%20gold%22/",
            "/search/a%2Fb",
            "/page/loc:sn85055101_1917-04-03_ed-1_seq-3",
            "/page/loc%3Asn85055101_1917-04-03_ed-1_seq-3/",
            "/page/sn85055101_1917-04-03_ed-1_seq-3",
        ] {
            assert!(is_app_page(path), "{path}");
        }
        for path in [
            "/search/",
            "/search/gold/extra",
            "/search/%FF",
            "/search/%",
            "/statuses",
            "/does-not-exist",
            "/status",
            "/status/",
            "/datasets/x",
            "/status/x",
            "/privacy/x",
            "/blog/no-such-post",
            "/blog/2026-12-13-update/x",
            "/blogs",
            "/index.html/x",
            "/favicon.svg/",
            "/page",
            "/page/",
            "/page/a/b",
            "/page/a%2Fb",
            "/page/a%20b",
            "/page/%FF",
            "/page/%",
            "/page/..",
        ] {
            assert!(!is_app_page(path), "{path}");
        }
    }

    #[test]
    fn the_datasets_page_names_itself_in_the_head() {
        let index = br#"<title>US News Map</title><link rel="canonical" href="https://usnewsmap.com/" /><meta property="og:url" content="https://usnewsmap.com/" />"#;
        let html = String::from_utf8(shell_for("/datasets/", "", index.to_vec())).unwrap();
        assert!(html.contains("<title>Dataset details and index status · US News Map</title>"));
        assert!(html.contains(r#"href="https://usnewsmap.com/datasets""#));
        assert!(html.contains(r#"content="https://usnewsmap.com/datasets""#));
    }

    #[test]
    fn the_credits_page_names_itself_in_the_head() {
        let index = br#"<title>US News Map</title><link rel="canonical" href="https://usnewsmap.com/" /><meta property="og:url" content="https://usnewsmap.com/" />"#;
        let html = String::from_utf8(shell_for("/credits/", "", index.to_vec())).unwrap();
        assert!(html.contains("<title>OCR engine and model credits · US News Map</title>"));
        assert!(html.contains(r#"href="https://usnewsmap.com/credits""#));
        assert!(html.contains(r#"content="https://usnewsmap.com/credits""#));
    }

    #[test]
    fn the_privacy_page_names_itself_in_the_head() {
        let index = std::fs::read_to_string(
            std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../web/index.html"),
        )
        .unwrap();
        let home = String::from_utf8(shell_for("/", "", index.clone().into_bytes())).unwrap();
        assert_eq!(home, index);
        let privacy = String::from_utf8(shell_for("/privacy/", "", index.into_bytes())).unwrap();
        assert!(privacy.contains("<title>Privacy and data handling · US News Map</title>"));
        assert!(
            privacy.contains(r#"<link rel="canonical" href="https://usnewsmap.com/privacy" />"#)
        );
        assert!(privacy
            .contains(r#"<meta property="og:url" content="https://usnewsmap.com/privacy" />"#));
        assert!(!privacy.contains(r#"href="https://usnewsmap.com/" />"#));
    }

    #[test]
    fn every_shell_has_exactly_one_h1() {
        let index = std::fs::read_to_string(
            std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../web/index.html"),
        )
        .unwrap();
        assert_eq!(
            index.matches(HOME_H1).count(),
            1,
            "index.html's home heading"
        );
        for (path, h1) in [
            ("/", HOME_H1.to_owned()),
            ("/privacy", "<h1>Privacy and data handling</h1>".to_owned()),
            (
                "/datasets",
                "<h1>Dataset details and index status</h1>".to_owned(),
            ),
            (
                "/credits",
                "<h1>OCR engine and model credits</h1>".to_owned(),
            ),
            (
                &search_path("whigs"),
                "<h1>Newspaper results for whigs</h1>".to_owned(),
            ),
        ] {
            let html = String::from_utf8(shell_for(path, "", index.clone().into_bytes())).unwrap();
            assert_eq!(html.matches("<h1").count(), 1, "{path}");
            assert!(html.contains(&h1), "{path}");
        }
    }

    #[test]
    fn noindex_pages() {
        let yes = [
            "/?q=gold",
            "/?from=1896-06-01&q=%22cross+of+gold%22",
            "/status",
            "/status/?x=1",
            "/search/not-a-curated-search",
            "/page/sn83045462_1932-12-03_ed-1_seq-14?viewer=https://www.loc.gov/x",
        ];
        for uri in yes {
            assert!(
                noindex(&uri.parse().unwrap(), &sitemap::Service::default()),
                "{uri}"
            );
        }
        let no = [
            "/",
            "/?",
            "/?t=1896-07-01",
            "/?qq=1",
            "/privacy",
            "/privacy?utm_source=x",
            "/datasets",
            "/datasets/?x=1",
            "/credits",
            "/favicon.svg",
            "/search?q=gold",
            "/page/sn83045462_1932-12-03_ed-1_seq-14",
        ];
        for uri in no {
            assert!(
                !noindex(&uri.parse().unwrap(), &sitemap::Service::default()),
                "{uri}"
            );
        }
        for path in CURATED_SEARCHES.iter() {
            assert!(
                !noindex(&path.parse().unwrap(), &sitemap::Service::default()),
                "{path}"
            );
            let filtered = format!("{path}?tab=table");
            assert!(
                noindex(&filtered.parse().unwrap(), &sitemap::Service::default()),
                "{filtered}"
            );
        }
    }

    #[test]
    fn search_paths_preserve_syntax_and_legacy_filters() {
        for q in ["gold", "gold OR silver", "a/b + c? & # = %", "日本"] {
            assert_eq!(search_query(&search_path(q)).as_deref(), Some(q));
        }
        let to = |uri: &str| search_redirect(&uri.parse().unwrap());
        assert_eq!(
            to("/?q=%22cross+of+gold%22&from=1896-06-01&tab=table").as_deref(),
            Some("/search/cross-of-gold?from=1896-06-01&tab=table")
        );
        assert_eq!(to("/index.html/?q=a%2Bb").as_deref(), Some("/search/a%2Bb"));
        assert_eq!(to("/search/gold?q=silver").as_deref(), Some("/search/gold"));
        assert_eq!(to("/search/gold/").as_deref(), Some("/search/gold"));
        for uri in [
            "/search/gold",
            "/search/%22anthracite%20strike%22~5",
            "/?q=",
            "/?q=.",
            "/privacy?q=gold",
            "/v1/hits?q=gold",
        ] {
            assert_eq!(to(uri), None, "{uri}");
        }
        assert_eq!(
            to("/search/%22anthracite%20strike%22%7E5").as_deref(),
            Some("/search/%22anthracite%20strike%22~5")
        );
        for path in CURATED_SEARCHES.iter() {
            assert!(!path.contains("%7E"));
            assert_eq!(to(path), None, "every curated canonical must be stable");
        }
    }

    #[test]
    fn plain_phrases_get_readable_lowercase_paths() {
        for (q, path) in [
            ("\"Fifteenth Amendment\"", "/search/fifteenth-amendment"),
            ("Know-Nothing", "/search/know-nothing"),
            ("gold", "/search/gold"),
            ("\"gold OR silver\"", "/search/gold-or-silver"),
            ("gold OR silver", "/search/gold%20OR%20silver"),
            ("-gold", "/search/-gold"),
            (
                "\"Uncle Tom's Cabin\"",
                "/search/%22Uncle%20Tom%27s%20Cabin%22",
            ),
        ] {
            assert_eq!(search_path(q), path, "{q}");
        }
        assert_eq!(
            search_query("/search/fifteenth-amendment").as_deref(),
            Some("fifteenth amendment")
        );
        assert_eq!(
            search_query("/search/Know-Nothing").as_deref(),
            Some("Know-Nothing")
        );
        assert_eq!(
            search_path_in_mode("\"cross of gold\"", false),
            "/search/%22cross%20of%20gold%22"
        );

        let to = |uri: &str| search_redirect(&uri.parse().unwrap());
        assert_eq!(
            to("/search/%22Fifteenth%20Amendment%22").as_deref(),
            Some("/search/fifteenth-amendment")
        );
        assert_eq!(
            to("/search/Know-Nothing?tab=table").as_deref(),
            Some("/search/know-nothing?tab=table")
        );
        assert_eq!(to("/search/fifteenth-amendment"), None);
        assert_eq!(to("/search/%22cross%20of%20gold%22?mode=all"), None,);
        assert_eq!(to("/search/%E6%97%A5%E6%9C%AC"), None);
        assert_eq!(search_path("İstanbul"), "/search/%C4%B0stanbul");
        assert_eq!(to("/search/%C4%B0stanbul"), None);
        assert_eq!(search_path("日本"), "/search/%E6%97%A5%E6%9C%AC");
        assert_eq!(to("/search/well-known?mode=all"), None);
        assert_eq!(
            search_query_in_mode("/search/well-known", false).as_deref(),
            Some("well-known")
        );
    }

    #[test]
    fn search_metadata_is_specific_and_html_escaped() {
        let index = std::fs::read(
            std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../web/index.html"),
        )
        .unwrap();
        let html = String::from_utf8(shell_for(&search_path("<b> & \"gold\""), "", index)).unwrap();
        assert!(html.contains(
            "<title>Newspaper coverage of &lt;b&gt; &amp; &quot;gold&quot; · US News Map</title>"
        ));
        assert!(html.contains("https://usnewsmap.com/search/%3Cb%3E%20%26%20%22gold%22"));
        assert!(html.contains("<h1>Newspaper results for &lt;b&gt; &amp; &quot;gold&quot;</h1>"));
    }

    #[test]
    fn the_old_status_path_redirects_to_datasets() {
        let to = |uri: &str| datasets_redirect(&uri.parse().unwrap());
        assert_eq!(to("/status").as_deref(), Some("/datasets"));
        assert_eq!(to("/status/").as_deref(), Some("/datasets"));
        assert_eq!(to("/status?x=1&y=2").as_deref(), Some("/datasets?x=1&y=2"));
        for uri in ["/datasets", "/status/x", "/statuses", "/", "/v1/status"] {
            assert_eq!(to(uri), None, "{uri}");
        }
    }
}
