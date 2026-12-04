//! `GET /v1/pages/{doc_id}/alto` and `GET /v1/pages/{doc_id}/words`
//! (06 §6.3.14, #1907): a page's text with its layout, as ALTO XML or as
//! compact JSON, with the release and the source in response headers.
//!
//! Both read the same file as `/v1/pages/{doc_id}/layout` (§6.3.12): the
//! newest ALTO our own OCR stored for the page. The API holds no copy of
//! LoC's ALTO (the per-release pack of #1907 isn't built yet) and never
//! fetches one while answering, so `source=loc` isn't served, and neither
//! is the `current` text of a page whose text in the release is LoC's, or
//! LoC's with some lines replaced. A stored file that is itself such a merge
//! (a line job's, #1621) is not a reading of ours and isn't served either:
//! it doesn't say which of its lines are LoC's.

use std::sync::Arc;

use axum::extract::{OriginalUri, Path, State};
use axum::http::{header, HeaderMap, HeaderName, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use schemars::JsonSchema;
use serde::Serialize;
use usnm_alto::ParseOptions;
use usnm_core::params::RawParams;

use super::layout::{self, Render, Stored, MAX_ALTO_BYTES, MAX_WORDS};
use crate::error::ApiError;
use crate::telemetry::ServedVersion;
use crate::AppState;

/// The query keys both routes take.
pub(crate) const KEYS: &[&str] = &["source", "release"];

/// The index release a response's text belongs to.
pub(crate) const RELEASE_HEADER: HeaderName = HeaderName::from_static("x-usnm-release");
/// Whose text a response holds: `ours` (`loc` and `merged` once served).
pub(crate) const SOURCE_HEADER: HeaderName = HeaderName::from_static("x-usnm-source");
/// The engine that produced the text, when the release names it.
pub(crate) const ENGINE_HEADER: HeaderName = HeaderName::from_static("x-usnm-engine");

/// As the layout's: the file served for a page changes when it is read
/// again, so a response isn't immutable even with `release` given.
const CACHE_CONTROL: &str = "public, max-age=86400";

/// Which text was asked for.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Want {
    /// What the search index holds for the page in the release.
    Current,
    /// Our own OCR's reading.
    Ours,
}

/// The text of one page that a request resolved to.
struct Resolved {
    found: Stored,
    /// The served index version, which is the release.
    release: String,
    /// The engine key the release holds for the page, when it holds our
    /// text for it.
    engine: Option<String>,
    /// The batch the release took the page from, likewise.
    batch: Option<String>,
    etag: String,
}

/// Whether `key` (the release's short engine key, `<family>/<version>
/// <profile>`) is a line job's: one that read some lines of a page, the
/// rest of whose text in the release is LoC's (#1621).
fn reads_lines_only(key: &str) -> bool {
    let Some((family, rest)) = key.split_once('/') else {
        return false;
    };
    let Some((_, profile)) = rest.split_once(' ') else {
        return false;
    };
    usnm_ocr_route::ENGINES
        .engine
        .iter()
        .any(|e| e.family == family && e.profile.iter().any(|p| p.lines_only && p.id == profile))
}

fn no_reading(id: &usnm_core::page_id::PageId) -> ApiError {
    ApiError::NotFound(format!("no stored reading of ours for page `{id}`"))
}

/// Checks the parameters and finds the file to serve.
async fn resolve(state: &AppState, raw_id: &str, query: &str) -> Result<Resolved, ApiError> {
    let params = RawParams::parse(query)?;
    params.reject_only(KEYS)?;
    let want = match params.get("source") {
        None | Some("current") => Want::Current,
        Some("ours") => Want::Ours,
        Some("loc") => {
            return Err(ApiError::Unsupported(
                "`source=loc` (this API holds no copy of LoC's ALTO)".to_owned(),
            ))
        }
        Some(other) => {
            return Err(ApiError::BadRequest(format!(
                "`source` is `current`, `ours` or `loc`, not `{other}`"
            )))
        }
    };
    // One snapshot for the whole request.
    let snap = state.snapshot.load_full();
    let release = snap.refdata.version().to_owned();
    if let Some(asked) = params.get("release") {
        if asked != release {
            return Err(ApiError::NotFound(format!(
                "release `{asked}` isn't the one served (`{release}`)"
            )));
        }
    }
    let found = layout::stored(state, raw_id, no_reading).await?;
    let ocr = &snap.refdata.ocr_local;
    let entry = ocr.get(&found.doc_id);
    let engine = entry.and_then(|e| ocr.engine(e)).map(|e| e.engine.clone());
    let batch = entry.and_then(|e| snap.refdata.batches.get(usize::from(e.batch)).cloned());
    if want == Want::Current {
        // The release's text for the page is ours only when its list of
        // our pages has it, and wholly ours only for a page job.
        match &engine {
            None => {
                return Err(ApiError::NotFound(format!(
                    "the text release `{release}` holds for page `{}` is LoC's, which this API \
                     doesn't serve; `source=ours` gives our stored reading",
                    found.id
                )))
            }
            Some(e) if reads_lines_only(e) => {
                return Err(ApiError::NotFound(format!(
                    "the text release `{release}` holds for page `{}` is LoC's with some lines \
                     of ours, which this API doesn't serve yet",
                    found.id
                )))
            }
            Some(_) => {}
        }
    }
    let etag = format!("\"{}.{}.{release}\"", found.node, found.stamp);
    Ok(Resolved {
        found,
        release,
        engine,
        batch,
        etag,
    })
}

/// The cache and provenance headers, on a body or a 304.
fn finish(mut resp: Response, r: &Provenance) -> Response {
    resp.extensions_mut()
        .insert(ServedVersion(r.release.clone()));
    let headers = resp.headers_mut();
    headers.insert(
        header::CACHE_CONTROL,
        HeaderValue::from_static(CACHE_CONTROL),
    );
    let mut put = |name: HeaderName, value: &str| {
        if let Ok(v) = HeaderValue::from_str(value) {
            headers.insert(name, v);
        }
    };
    put(header::ETAG, &r.etag);
    put(RELEASE_HEADER, &r.release);
    put(SOURCE_HEADER, "ours");
    if let Some(engine) = &r.engine {
        put(ENGINE_HEADER, engine);
    }
    resp
}

/// What [`finish`] needs once the file has gone to a build.
struct Provenance {
    release: String,
    engine: Option<String>,
    etag: String,
}

impl Resolved {
    fn provenance(&self) -> Provenance {
        Provenance {
            release: self.release.clone(),
            engine: self.engine.clone(),
            etag: self.etag.clone(),
        }
    }
}

fn with_type(body: Vec<u8>, media: &'static str) -> Response {
    let mut resp = body.into_response();
    resp.headers_mut()
        .insert(header::CONTENT_TYPE, HeaderValue::from_static(media));
    resp
}

/// One page's ALTO, as stored.
pub async fn page_alto(
    State(state): State<Arc<AppState>>,
    Path(raw): Path<String>,
    OriginalUri(uri): OriginalUri,
    request_headers: HeaderMap,
) -> Result<Response, ApiError> {
    let r = resolve(&state, &raw, uri.query().unwrap_or("")).await?;
    let provenance = r.provenance();
    if layout::not_modified(&request_headers, &r.etag) {
        // A 304 says the file may be served, and only the checks say so:
        // the words response is built, or found in the cache, which makes
        // them. A file that fails one is its 404 or 422 here too.
        words_body(&state, r).await?;
        return Ok(finish(
            StatusCode::NOT_MODIFIED.into_response(),
            &provenance,
        ));
    }
    // The file is read whole and parsed for the checks `/words` makes, so
    // it waits for a build permit. It isn't kept in the response cache: it
    // is several times the size of the JSON made from it.
    let permit = state.layouts.acquire().await?;
    let Some(xml) =
        layout::read_capped(r.found.store.as_ref(), &r.found.path, MAX_ALTO_BYTES).await?
    else {
        // Gone since the listing.
        return Err(no_reading(&r.found.id));
    };
    let doc = r.found.id.to_string();
    // The permit stays with the parse until it ends.
    let xml = tokio::task::spawn_blocking(move || {
        let _permit = permit;
        checked(&xml, &doc).map(|_| xml)
    })
    .await
    .map_err(|e| ApiError::Backend(e.to_string()))??;
    Ok(finish(with_type(xml, "application/xml"), &provenance))
}

/// A stored file parsed, if both routes may serve it: it has at most
/// [`MAX_WORDS`] words and is a reading of ours of the whole page. A line
/// job's file is LoC's page with some lines read again (#1621) and doesn't
/// say which, so it can't be labelled `ours`, as a whole or line by line.
fn checked(xml: &[u8], doc_id: &str) -> Result<usnm_alto::Page, ApiError> {
    // Our stored ALTO is in pixels of the full image already, so its boxes
    // need no conversion (LoC's `inch1200` would).
    let page = usnm_alto::parse(xml, &ParseOptions::default()).map_err(|e| {
        tracing::error!(%doc_id, error = %e, "stored ALTO doesn't parse");
        ApiError::Backend("a stored ALTO file doesn't parse".to_owned())
    })?;
    let words: usize = page
        .blocks
        .iter()
        .flat_map(|b| &b.lines)
        .map(|l| l.words.len())
        .sum();
    if words > MAX_WORDS {
        return Err(ApiError::PageTooLarge(format!(
            "this page has {words} words; the most served is {MAX_WORDS}"
        )));
    }
    if usnm_alto::is_line_merge(xml) {
        return Err(ApiError::NotFound(format!(
            "the stored text of page `{doc_id}` is LoC's with some lines of ours, which this \
             API doesn't serve yet"
        )));
    }
    Ok(page)
}

/// A page's words for clients that don't want ALTO.
#[derive(Serialize, JsonSchema)]
#[schemars(rename = "PageWords")]
struct WordsResponse {
    /// The page's id, source-qualified (`loc:` and the LoC `doc_id`).
    doc_id: String,
    /// The index release (`index_version`) the answer belongs to.
    release: String,
    source: SourceOut,
    /// The scan's image. `null`: the API holds no image address for a page
    /// (it never asks loc.gov for one while answering).
    image: Option<ImageOut>,
    /// The unit of every `box`: `image_px`, pixels of the IIIF full image.
    units: &'static str,
    /// The page's size in that unit.
    width: u32,
    height: u32,
    /// The text lines in reading order.
    lines: Vec<LineOut>,
}

#[derive(Serialize, JsonSchema)]
#[schemars(rename = "PageWordsSource")]
struct SourceOut {
    /// Whose text this is: `ours` (`loc` and `merged` once served).
    kind: &'static str,
    /// The engine the release holds for the page, as `<family>/<version>
    /// <profile>`; `null` when the
    /// release doesn't hold our text for it.
    engine: Option<String>,
    /// The batch the release took the page from; `null` likewise.
    batch: Option<String>,
    /// The stored ALTO file's stamp and the OCR node that wrote it.
    stamp: String,
    node: String,
}

#[derive(Serialize, JsonSchema)]
#[schemars(rename = "PageWordsImage")]
struct ImageOut {
    iiif: String,
    width: u32,
    height: u32,
}

#[derive(Serialize, JsonSchema)]
#[schemars(rename = "PageWordsLine")]
struct LineOut {
    /// `[x, y, width, height]` from the top left.
    #[serde(rename = "box")]
    rect: [u32; 4],
    words: Vec<WordOut>,
    /// Whose reading the line is.
    source: &'static str,
}

#[derive(Serialize, JsonSchema)]
#[schemars(rename = "PageWordsWord")]
struct WordOut {
    /// The text.
    t: String,
    /// `[x, y, width, height]` from the top left.
    #[serde(rename = "box")]
    rect: [u32; 4],
    /// The engine's confidence, 0 to 1; `null` when it gave none.
    wc: Option<f64>,
}

/// The schema of the words response, for `/v1/openapi.json`.
pub(crate) fn schema(gen: &mut schemars::SchemaGenerator) -> schemars::Schema {
    gen.subschema_for::<WordsResponse>()
}

/// One page's words and their boxes.
pub async fn page_words(
    State(state): State<Arc<AppState>>,
    Path(raw): Path<String>,
    OriginalUri(uri): OriginalUri,
    request_headers: HeaderMap,
) -> Result<Response, ApiError> {
    let r = resolve(&state, &raw, uri.query().unwrap_or("")).await?;
    let provenance = r.provenance();
    let etag = r.etag.clone();
    // Built, or found in the cache, before a 304: a file the checks refuse
    // is its 404 or 422 whatever the request's condition.
    let body = words_body(&state, r).await?;
    if layout::not_modified(&request_headers, &etag) {
        return Ok(finish(
            StatusCode::NOT_MODIFIED.into_response(),
            &provenance,
        ));
    }
    Ok(finish(
        with_type(body.as_ref().clone(), "application/json"),
        &provenance,
    ))
}

/// The words response of a resolved page, from the response cache or built.
async fn words_body(state: &Arc<AppState>, r: Resolved) -> Result<Arc<Vec<u8>>, ApiError> {
    let key = format!("words|{}|{}", r.release, r.found.path);
    let doc = r.found.id.to_string();
    let render: Render = {
        let head = (
            doc.clone(),
            r.release,
            SourceOut {
                kind: "ours",
                engine: r.engine,
                batch: r.batch,
                stamp: r.found.stamp.clone(),
                node: r.found.node.clone(),
            },
        );
        Box::new(move |xml: &[u8]| build(xml, head.0, head.1, head.2))
    };
    layout::built(state, key, r.found, doc, render).await
}

/// The words response for one ALTO file.
fn build(
    xml: &[u8],
    doc_id: String,
    release: String,
    source: SourceOut,
) -> Result<Vec<u8>, ApiError> {
    let page = checked(xml, &doc_id)?;
    let frame = (page.width.round() as u32, page.height.round() as u32);
    let lines = page
        .blocks
        .iter()
        .flat_map(|b| &b.lines)
        .map(|line| LineOut {
            rect: layout::rect(&line.rect, frame),
            words: line
                .words
                .iter()
                .map(|w| WordOut {
                    t: w.text.clone(),
                    rect: layout::rect(&w.rect, frame),
                    wc: w
                        .conf
                        .map(|c| (c.clamp(0.0, 1.0) * 1000.0).round() / 1000.0),
                })
                .collect(),
            source: "ours",
        })
        .collect();
    serde_json::to_vec(&WordsResponse {
        doc_id,
        release,
        source,
        image: None,
        units: "image_px",
        width: frame.0,
        height: frame.1,
        lines,
    })
    .map_err(|e| ApiError::Backend(e.to_string()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_line_job_is_told_from_a_page_job_by_its_profile() {
        let catalog = &usnm_ocr_route::ENGINES;
        let profiles = || {
            catalog
                .engine
                .iter()
                .flat_map(|e| e.profile.iter().map(move |p| (e, p)))
        };
        let tag = |family: &str, profile: &str| format!("{family}/1.0 {profile}");
        let (e, p) = profiles().find(|(_, p)| p.lines_only).unwrap();
        assert!(reads_lines_only(&tag(&e.family, &p.id)));
        let (e, p) = profiles().find(|(_, p)| !p.lines_only).unwrap();
        assert!(!reads_lines_only(&tag(&e.family, &p.id)));
        // A value from before the tag is a page job's.
        assert!(!reads_lines_only("tesseract/5 fixture"));
    }
}
