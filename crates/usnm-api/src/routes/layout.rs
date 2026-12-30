//! `GET /v1/pages/{doc_id}/layout` (06 §6.3.12, #2026): a page's words and
//! their boxes from our own OCR's stored ALTO, so the site can redraw the
//! page in the layout of the scan.
//!
//! With `fallback=loc`, a page with no stored ALTO of ours gets its layout
//! from LoC's ALTO in the packs (`crate::loc_alto`, #1907), on a replica
//! that has them. That layout is labelled `loc` in the body and in
//! `X-Usnm-Source`, and its boxes are in the unit of LoC's file. LoC's ALTO
//! is a fallback source of layout here and nothing compares it with ours.
//!
//! The ALTO is at `curated/ocr-local/alto/<doc_id>.<node>.<stamp>.xml`
//! (12 §12.5 Step 8), one create-only blob per import, so a page re-read
//! has several. One listing by the name stem `<doc_id>.` finds them (a
//! single request, with no read of the directory), and the newest stamp that
//! isn't withdrawn (`crate::revoked`) is the one served. Everything after the
//! listing is keyed on that blob's path, which never changes content, so the parsed body is cached by path
//! and the served version (the engine comes from it), and the ETag is the
//! node, stamp and version.

use std::collections::HashMap;
use std::num::NonZeroU64;
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Duration;

use crate::telemetry::ServedVersion;
use axum::extract::{OriginalUri, Path, State};
use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use futures::future::{BoxFuture, FutureExt, Shared};
use futures::StreamExt;
use schemars::JsonSchema;
use serde::Serialize;
use tokio::sync::Semaphore;
use usnm_alto::{Granularity, ParseOptions};
use usnm_core::page_id::{PageId, Source};
use usnm_core::params::RawParams;
use usnm_state::ocr_local::read_hash;
use usnm_store::ObjectStore;

use super::page_text::SOURCE_HEADER;
use crate::error::ApiError;
use crate::loc_alto::{LocAlto, LocPage};
use crate::AppState;

/// The query key the route takes.
pub(crate) const KEYS: &[&str] = &["fallback"];

/// The largest ALTO file served. A newspaper page's is about 1 to 3 MB; the
/// ingest's own check allows 32 MiB, and so does `crate::revoked`.
pub(crate) const MAX_ALTO_BYTES: usize = 16 * 1024 * 1024;

/// The most words a response holds. A dense page has some 30,000 to 50,000.
pub(super) const MAX_WORDS: usize = 150_000;

/// How many ALTO files are read and parsed at once, across all requests. A
/// file is read whole (up to `MAX_ALTO_BYTES`) and parsed into a tree, so
/// this bounds the memory layout builds take within the replica's 0.5 GiB
/// budget (06 §6.6).
const MAX_CONCURRENT_BUILDS: usize = 2;

/// How long a build waits for one of those permits before the request is
/// refused as busy.
const BUILD_WAIT: Duration = Duration::from_secs(2);

use crate::layout_index::ALTO_DIR;

/// How long a response may be reused: a re-read page gets a new blob, so
/// the layout a visitor has stays consistent with itself (its word ids
/// carry its stamp), and the ETag lets a client check it cheaply.
const CACHE_CONTROL: &str = "public, max-age=86400";

type Build = Shared<BoxFuture<'static, Result<Arc<Vec<u8>>, ApiError>>>;

/// The layout builds in flight, by cache key, and the permits that bound
/// them. Requests that miss the cache for the same page share one build.
pub struct Builds {
    permits: Arc<Semaphore>,
    wait: Duration,
    running: Mutex<HashMap<String, Build>>,
}

impl Default for Builds {
    fn default() -> Self {
        Self::new(MAX_CONCURRENT_BUILDS, BUILD_WAIT)
    }
}

impl Builds {
    fn new(permits: usize, wait: Duration) -> Self {
        Self {
            permits: Arc::new(Semaphore::new(permits)),
            wait,
            running: Mutex::new(HashMap::new()),
        }
    }

    pub(crate) async fn acquire(&self) -> Result<tokio::sync::OwnedSemaphorePermit, ApiError> {
        match tokio::time::timeout(self.wait, self.permits.clone().acquire_owned()).await {
            Ok(Ok(permit)) => Ok(permit),
            _ => Err(ApiError::Busy),
        }
    }
}

/// `work`'s result, from a task of its own that keeps `permit` until `work`
/// ends: blocking reads and parses go on after the request that asked for
/// them has gone, and stay counted while they do.
pub(crate) async fn holding<T: Send + 'static>(
    permit: tokio::sync::OwnedSemaphorePermit,
    work: impl std::future::Future<Output = T> + Send + 'static,
) -> Result<T, ApiError> {
    tokio::spawn(async move {
        let out = work.await;
        drop(permit);
        out
    })
    .await
    .map_err(|e| ApiError::Backend(e.to_string()))
}

/// A page's layout from one ALTO file.
#[derive(Serialize, JsonSchema)]
#[schemars(rename = "PageLayout")]
struct LayoutResponse {
    /// The page's id, source-qualified (`loc:` and the LoC `doc_id`).
    doc_id: String,
    /// Who read the page, as `/v1/hits` names it in `ocr.source`: the
    /// engine the served index version holds for the page. `null` when the
    /// version doesn't hold our text for it (a page read after the version
    /// was built, or one whose text LoC's kept).
    engine: Option<String>,
    /// Whose ALTO the layout is from: `ours`; `merged` for a stored file
    /// that is LoC's page with some lines read again by us (the file
    /// has no mark on those lines); or `loc` for LoC's, which is given only
    /// when `fallback=loc` asked for it and we hold no stored ALTO for the
    /// page.
    source: &'static str,
    /// The ALTO file's stamp. A word's id is `{stamp}:{b}:{l}:{i}`, which
    /// names that word in this file only: a later reading has another stamp.
    /// `null` for LoC's ALTO, whose words have no id.
    stamp: Option<String>,
    /// The OCR node that wrote the file; `null` for LoC's ALTO.
    node: Option<String>,
    /// For LoC's ALTO, the pack file it was read from, named after the bulk
    /// OCR archive it was packed from.
    #[serde(skip_serializing_if = "Option::is_none")]
    pack: Option<String>,
    /// The unit of `width`, `height` and every `rect`. `image_px` (our
    /// ALTO): pixels of the IIIF full image. `alto_inch1200`, `alto_mm10` or
    /// `alto_pixel` (LoC's ALTO): the unit LoC's file is in, unconverted,
    /// because the scan's resolution isn't known for every page.
    units: &'static str,
    /// The page's size in that unit.
    width: u32,
    height: u32,
    /// The finest level at which the engine gave real boxes: `word`,
    /// `line`, `block` or `page`. Below `word`, a word's box is its line's.
    granularity: Granularity,
    /// The scan's image at LoC, from the address our OCR wrote into the
    /// stored ALTO when it read the page (the API never asks loc.gov for
    /// one while answering). `null` when the file names no LoC image, and
    /// for LoC's ALTO.
    image: Option<ImageOut>,
    /// The text lines in reading order, from blocks with text.
    lines: Vec<LineOut>,
}

#[derive(Serialize, JsonSchema)]
#[schemars(rename = "PageImage")]
struct ImageOut {
    /// The image's IIIF Image API base at `tile.loc.gov`: `info.json`,
    /// tiles and sized renditions are under it.
    iiif_base: String,
    /// The whole image at full size as a JPEG, the image `width`,
    /// `height` and every `rect` are in pixels of.
    full: String,
}

#[derive(Serialize, JsonSchema)]
#[schemars(rename = "PageLine")]
struct LineOut {
    /// The line's block, counting every block of the page in order.
    b: u32,
    /// The line's place in its block.
    l: u32,
    /// `[x, y, width, height]` in `units` from the top left.
    rect: [u32; 4],
    words: Vec<WordOut>,
}

#[derive(Serialize, JsonSchema)]
#[schemars(rename = "PageWord")]
struct WordOut {
    /// The word's place in its line.
    i: u32,
    /// The text.
    t: String,
    /// `[x, y, width, height]` in `units` from the top left.
    rect: [u32; 4],
    /// The engine's confidence, 0 to 1; `null` when it gave none.
    c: Option<f64>,
}

/// The schema of the response, for `/v1/openapi.json`.
pub(crate) fn schema(gen: &mut schemars::SchemaGenerator) -> schemars::Schema {
    gen.subschema_for::<LayoutResponse>()
}

/// `[x, y, width, height]` of `r`, in whole pixels (the stored ALTO has
/// nothing finer), clamped to the frame.
pub(super) fn rect(r: &usnm_alto::Rect, frame: (u32, u32)) -> [u32; 4] {
    let px = |v: f64, max: u32| (v.round().max(0.0) as u32).min(max);
    let (x0, y0) = (px(r.x0, frame.0), px(r.y0, frame.1));
    let (x1, y1) = (px(r.x1, frame.0), px(r.y1, frame.1));
    [x0, y0, x1.saturating_sub(x0), y1.saturating_sub(y0)]
}

/// The node and stamp in an ALTO path's name, given the page's stem.
fn node_and_stamp<'a>(path: &'a str, doc_id: &str) -> Option<(&'a str, &'a str)> {
    let name = path.strip_prefix(ALTO_DIR)?.strip_prefix('/')?;
    let rest = name.strip_prefix(doc_id)?.strip_prefix('.')?;
    let (node, stamp) = rest.strip_suffix(".xml")?.rsplit_once('.')?;
    (!node.is_empty() && !stamp.is_empty()).then_some((node, stamp))
}

/// The page's ALTO among `paths`, newest first: the greatest stamp (they are
/// UTC times of one width, so they order as text), then the greatest node.
fn newest_first<'a>(paths: &'a [String], doc_id: &str) -> Vec<(&'a str, &'a str, &'a str)> {
    let mut found: Vec<_> = paths
        .iter()
        .filter_map(|p| node_and_stamp(p, doc_id).map(|(n, s)| (p.as_str(), n, s)))
        .collect();
    found.sort_by(|a, b| (b.2.len(), b.2, b.1).cmp(&(a.2.len(), a.2, a.1)));
    found
}

/// The ALTO among `paths` that `read` names.
fn named<'a>(
    paths: &'a [String],
    doc_id: &str,
    read: NonZeroU64,
) -> Option<(&'a str, &'a str, &'a str)> {
    paths
        .iter()
        .filter_map(|p| node_and_stamp(p, doc_id).map(|(n, s)| (p.as_str(), n, s)))
        .find(|(_, node, stamp)| read_hash(node, stamp) == read)
}

/// A file read at most `max` bytes: `None` if it isn't there.
pub(crate) async fn read_capped(
    store: &dyn ObjectStore,
    path: &str,
    max: usize,
) -> Result<Option<Vec<u8>>, ApiError> {
    let Some(mut chunks) = store
        .get_stream(path)
        .await
        .map_err(|e| ApiError::Backend(e.to_string()))?
    else {
        return Ok(None);
    };
    let mut body = Vec::new();
    while let Some(chunk) = chunks.next().await {
        body.extend_from_slice(&chunk.map_err(|e| ApiError::Backend(e.to_string()))?);
        if body.len() > max {
            return Err(ApiError::PageTooLarge(format!(
                "this page's ALTO is over {max} bytes"
            )));
        }
    }
    Ok(Some(body))
}

/// Whether `If-None-Match` names `etag` (or is `*`).
pub(super) fn not_modified(headers: &HeaderMap, etag: &str) -> bool {
    headers
        .get(header::IF_NONE_MATCH)
        .and_then(|v| v.to_str().ok())
        .is_some_and(|v| {
            v.split(',').any(|t| {
                let t = t.trim();
                t == "*" || t.strip_prefix("W/").unwrap_or(t) == etag
            })
        })
}

fn with_cache(mut resp: Response, etag: &str, version: &str, source: &'static str) -> Response {
    // The snapshot's version, which the ETag carries: telemetry records it.
    resp.extensions_mut()
        .insert(ServedVersion(version.to_owned()));
    let headers = resp.headers_mut();
    headers.insert(SOURCE_HEADER, HeaderValue::from_static(source));
    headers.insert(
        header::CACHE_CONTROL,
        HeaderValue::from_static(CACHE_CONTROL),
    );
    if let Ok(v) = HeaderValue::from_str(etag) {
        headers.insert(header::ETAG, v);
    }
    resp
}

/// One of a page's stored ALTO files.
pub(super) struct Stored {
    pub id: PageId,
    /// The bare LoC id.
    pub doc_id: String,
    pub store: Arc<dyn ObjectStore>,
    pub path: String,
    pub node: String,
    pub stamp: String,
    /// Whether it is the newest of them, withdrawn ones included.
    pub newest: bool,
}

/// Which of a page's stored ALTO files is wanted.
#[derive(Debug, Clone, Copy)]
pub(super) enum Pick {
    /// The one the release's text came from (`usnm_state::ocr_local::read_hash`).
    Named(NonZeroU64),
    /// The newest, for a release that doesn't say which it took.
    Newest,
    /// The newest that isn't withdrawn (`crate::revoked`).
    NewestKept,
}

/// Finds `pick` among the stored ALTO of the page `raw` names. A malformed id
/// is a 400; an id of another source, a page without that ALTO and a replica
/// with no curated store are `not_found`'s 404.
pub(super) async fn stored(
    state: &AppState,
    raw: &str,
    pick: Pick,
    not_found: impl Fn(&PageId) -> ApiError,
) -> Result<Stored, ApiError> {
    let id = page_id(raw)?;
    match stored_of(state, &id, pick).await? {
        Some(found) => Ok(found),
        None => Err(not_found(&id)),
    }
}

/// The page id `raw` names; a malformed one is a 400.
fn page_id(raw: &str) -> Result<PageId, ApiError> {
    raw.parse()
        .map_err(|e: usnm_core::page_id::PageIdError| ApiError::BadRequest(e.to_string()))
}

/// `pick` among our stored ALTO for `id`: `None` for an id of another source,
/// a page without that ALTO and a replica with no curated store.
async fn stored_of(state: &AppState, id: &PageId, pick: Pick) -> Result<Option<Stored>, ApiError> {
    // Only LoC pages have stored ALTO under their bare id.
    if id.source() != Source::Loc {
        return Ok(None);
    }
    let Some(store) = state.alto.clone() else {
        return Ok(None);
    };
    let doc_id = id.local().to_owned();
    let stem = format!("{ALTO_DIR}/{doc_id}.");
    let paths = store
        .list_stem(&stem)
        .await
        .map_err(|e| ApiError::Backend(e.to_string()))?;
    let found = match pick {
        Pick::Named(read) => named(&paths, &doc_id, read),
        Pick::Newest => newest_first(&paths, &doc_id).into_iter().next(),
        Pick::NewestKept => {
            let mut kept = None;
            for (path, node, stamp) in newest_first(&paths, &doc_id) {
                let gone = state
                    .revoked
                    .withdrawn(&store, &state.layouts, &doc_id, path, node, stamp)
                    .await?;
                if !gone {
                    kept = Some((path, node, stamp));
                    break;
                }
            }
            kept
        }
    };
    let Some((path, node, stamp)) = found else {
        return Ok(None);
    };
    let newest = newest_first(&paths, &doc_id)
        .first()
        .is_some_and(|(p, ..)| *p == path);
    let (path, node, stamp) = (path.to_owned(), node.to_owned(), stamp.to_owned());
    Ok(Some(Stored {
        id: id.clone(),
        doc_id,
        store,
        path,
        node,
        stamp,
        newest,
    }))
}

/// One page's layout.
pub async fn layout(
    State(state): State<Arc<AppState>>,
    Path(raw): Path<String>,
    OriginalUri(uri): OriginalUri,
    request_headers: HeaderMap,
) -> Result<Response, ApiError> {
    let params = RawParams::parse(uri.query().unwrap_or(""))?;
    params.reject_only(KEYS)?;
    // `get` reads an empty value as absent; here a `fallback` that was
    // sent is `loc` or a 400, `?fallback=` and `?fallback` included.
    let fallback = match params.get("fallback") {
        Some("loc") => true,
        None if !params.has("fallback") => false,
        other => {
            return Err(ApiError::BadRequest(format!(
                "`fallback` is `loc`, not `{}`",
                other.unwrap_or_default()
            )))
        }
    };
    let id = page_id(&raw)?;
    let Some(found) = stored_of(&state, &id, Pick::NewestKept).await? else {
        return match (fallback, &state.loc_alto) {
            (true, Some(packs)) => loc_layout(&state, packs, id, &request_headers).await,
            (true, None) => Err(ApiError::NotFound(format!(
                "no layout for page `{id}`: we hold no stored ALTO of ours for it, and this \
                 replica holds no copy of LoC's ALTO"
            ))),
            (false, _) => Err(ApiError::NotFound(format!("no layout for page `{id}`"))),
        };
    };
    let (node, stamp) = (found.node.clone(), found.stamp.clone());
    // One snapshot for the whole request: the engine below comes from it,
    // so its version is part of both identities.
    let snap = state.snapshot.load_full();
    let version = snap.refdata.version();
    let key = format!("layout|{version}|{}", found.path);
    // The file's label is cached beside its body, so a 304 needs neither
    // the file nor the body once the page has been built.
    let label_key = format!("layout-source|{version}|{}", found.path);
    let known = state.cache.get(&label_key).await.map(|l| facts(&l));
    if let Some(known) = known {
        let etag = layout_etag(&node, &stamp, version, known.image);
        if not_modified(&request_headers, &etag) {
            return Ok(with_cache(
                StatusCode::NOT_MODIFIED.into_response(),
                &etag,
                version,
                known.source,
            ));
        }
    }
    let engine = {
        let ocr = &snap.refdata.ocr_local;
        ocr.get(&found.doc_id)
            .and_then(|e| ocr.engine(e))
            .map(|e| e.source.clone())
    };
    let doc = found.id.to_string();
    // The build leaves the label here when it is this request's.
    let seen = Arc::new(OnceLock::new());
    let render: Render = {
        let (doc, seen) = (doc.clone(), seen.clone());
        let (stamp, node) = (stamp.clone(), node.clone());
        Box::new(move |xml: &[u8]| {
            let source = stored_label(xml);
            let image = super::scan_image::iiif_base(xml).is_some();
            let _ = seen.set(Facts { source, image });
            build(xml, doc, engine, source, stamp, node)
        })
    };
    let body = built(&state, key, found.into(), doc, render).await?;
    let facts = match known.or_else(|| seen.get().copied()) {
        Some(facts) => facts,
        // Built by another request, with the label not cached yet or
        // dropped from the cache since: read from the body, off the
        // async workers, and kept.
        None => {
            let body = body.clone();
            tokio::task::spawn_blocking(move || body_facts(&body))
                .await
                .map_err(|e| ApiError::Backend(e.to_string()))?
        }
    };
    let etag = layout_etag(&node, &stamp, version, facts.image);
    if known.is_none() {
        state
            .cache
            .insert(label_key, Arc::new(facts.cached()))
            .await;
        // Only the file says which it is and whether it names an image, so
        // without cached facts the 304 comes after the body.
        if not_modified(&request_headers, &etag) {
            return Ok(with_cache(
                StatusCode::NOT_MODIFIED.into_response(),
                &etag,
                version,
                facts.source,
            ));
        }
    }
    Ok(with_cache(json(&body), &etag, version, facts.source))
}

/// The revision of the stored layout's body, the last part of its `ETag`:
/// it changes when the body gains or loses a field, so a client holding an
/// older body gets the new one instead of a 304. `l2` added `source` and
/// `units` (#1907); bodies before it had no revision in the `ETag`.
const FORMAT: &str = "l3";

/// The `ETag` of a stored layout. It names the file (node and stamp), the
/// snapshot's version and the body's revision, and whether the body carries
/// the scan's address: a client holding a body with `image: null` is not
/// told it is current once the same file's body has an address.
fn layout_etag(node: &str, stamp: &str, version: &str, image: bool) -> String {
    let image = if image { ".img" } else { "" };
    format!("\"{node}.{stamp}.{version}.{FORMAT}{image}\"")
}

/// `X-Usnm-Source` and the body's `source`: a reading of ours, a line
/// merge (LoC's page with some lines read again by us, #1621) and LoC's.
const OURS: &str = "ours";
const MERGED: &str = "merged";
const LOC: &str = "loc";

/// A stored file's label: `merged` for a line merge, which is LoC's page
/// with some lines of ours, and `ours` otherwise. The layout doesn't label
/// lines; `/words` does (`usnm_alto::line_merge_lines`).
fn stored_label(xml: &[u8]) -> &'static str {
    if usnm_alto::is_line_merge(xml) {
        MERGED
    } else {
        OURS
    }
}

/// What the `ETag` and the response's label need to know about a stored
/// file's body without building it: its `source` and whether `image` is set.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct Facts {
    source: &'static str,
    image: bool,
}

/// The suffix a cached entry carries when the body names an image.
const IMAGE_MARK: &[u8] = b"+image";

impl Facts {
    fn cached(self) -> Vec<u8> {
        let mut v = self.source.as_bytes().to_vec();
        if self.image {
            v.extend_from_slice(IMAGE_MARK);
        }
        v
    }
}

/// Cached facts as the constants they were written from.
fn facts(cached: &[u8]) -> Facts {
    let (label, image) = match cached.strip_suffix(IMAGE_MARK) {
        Some(label) => (label, true),
        None => (cached, false),
    };
    Facts {
        source: if label == MERGED.as_bytes() {
            MERGED
        } else {
            OURS
        },
        image,
    }
}

/// The `source` and whether `image` is set, as [`build`] wrote them into a
/// stored file's body.
fn body_facts(body: &[u8]) -> Facts {
    #[derive(serde::Deserialize)]
    struct Head<'a> {
        source: &'a str,
        image: Option<serde::de::IgnoredAny>,
    }
    match serde_json::from_slice::<Head>(body) {
        Ok(Head { source, image }) => Facts {
            source: if source == MERGED { MERGED } else { OURS },
            image: image.is_some(),
        },
        Err(_) => Facts {
            source: OURS,
            image: false,
        },
    }
}

fn json(body: &Arc<Vec<u8>>) -> Response {
    let mut resp = body.as_ref().clone().into_response();
    resp.headers_mut().insert(
        header::CONTENT_TYPE,
        HeaderValue::from_static("application/json"),
    );
    resp
}

/// The layout of a page we hold no stored ALTO of ours for, from LoC's ALTO
/// in the packs. A page the packs don't hold, an id that isn't LoC's and a
/// file that can't be read as words are each a 404 that says which.
async fn loc_layout(
    state: &Arc<AppState>,
    packs: &LocAlto,
    id: PageId,
    request_headers: &HeaderMap,
) -> Result<Response, ApiError> {
    let none = |id: &PageId| {
        ApiError::NotFound(format!(
            "no layout for page `{id}`: we hold no stored ALTO of ours for it, and the packs \
             hold no ALTO of LoC's for it"
        ))
    };
    if id.source() != Source::Loc {
        return Err(none(&id));
    }
    let Some(page) = LocPage::find(packs, id.local()).await? else {
        return Err(none(&id));
    };
    let snap = state.snapshot.load_full();
    let version = snap.refdata.version();
    let etag = format!("\"loc.{}.{version}\"", page.place());
    // The page as well as the place: an entry found by its hash can be
    // another page's, which only the read tells.
    let key = format!("layout|{version}|loc|{id}|{}", page.place());
    let doc = id.to_string();
    let pack = Some(page.pack().to_owned());
    let render: Render = {
        let doc = doc.clone();
        Box::new(move |xml: &[u8]| build_loc(xml, doc, pack))
    };
    // Built, or found in the cache, before a 304: the read is what tells
    // that the packs' entry is this page's.
    let body = match built(state, key, Fetch::Loc(page), doc, render).await {
        Ok(body) => body,
        // The entry was another page's.
        Err(ApiError::NotFound(why)) if why.starts_with(NO_STORED) => return Err(none(&id)),
        Err(e) => return Err(e),
    };
    if not_modified(request_headers, &etag) {
        return Ok(with_cache(
            StatusCode::NOT_MODIFIED.into_response(),
            &etag,
            version,
            LOC,
        ));
    }
    Ok(with_cache(json(&body), &etag, version, LOC))
}

/// What turns a stored ALTO file into a response body.
pub(super) type Render = Box<dyn FnOnce(&[u8]) -> Result<Vec<u8>, ApiError> + Send>;

/// Where a build reads its ALTO.
pub(super) enum Fetch {
    /// A file of ours in the curated store.
    Stored {
        store: Arc<dyn ObjectStore>,
        path: String,
    },
    /// LoC's, in the packs (#1907).
    Loc(LocPage),
}

impl From<Stored> for Fetch {
    fn from(found: Stored) -> Self {
        Self::Stored {
            store: found.store,
            path: found.path,
        }
    }
}

impl Fetch {
    /// The ALTO, at most `MAX_ALTO_BYTES`: `None` if it isn't there.
    pub(super) async fn read(self) -> Result<Option<Vec<u8>>, ApiError> {
        match self {
            Self::Stored { store, path } => {
                read_capped(store.as_ref(), &path, MAX_ALTO_BYTES).await
            }
            Self::Loc(page) => page.read(MAX_ALTO_BYTES).await,
        }
    }
}

/// The body cached under `key`, or `render`'s of the ALTO `fetch` reads:
/// built once for the requests that miss the cache together, within the
/// build permits. `doc` names the page in a problem.
pub(super) async fn built(
    state: &Arc<AppState>,
    key: String,
    fetch: Fetch,
    doc: String,
    render: Render,
) -> Result<Arc<Vec<u8>>, ApiError> {
    if let Some(body) = state.cache.get(&key).await {
        return Ok(body);
    }
    let job = Job {
        state: state.clone(),
        fetch,
        key: key.clone(),
        doc,
        render,
    };
    let build = {
        let mut running = state
            .layouts
            .running
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        running
            .entry(key)
            .or_insert_with(|| {
                let task = tokio::spawn(job.run());
                async move { task.await.map_err(|e| ApiError::Backend(e.to_string()))? }
                    .boxed()
                    .shared()
            })
            .clone()
    };
    build.await
}

/// One build: it runs in a task of its own, so it finishes (and frees its
/// permit) even if every request waiting on it goes away.
struct Job {
    state: Arc<AppState>,
    fetch: Fetch,
    key: String,
    doc: String,
    render: Render,
}

impl Job {
    async fn run(self) -> Result<Arc<Vec<u8>>, ApiError> {
        let Job {
            state,
            fetch,
            key,
            doc,
            render,
        } = self;
        let result = Self::build(&state, fetch, &key, &doc, render).await;
        // The body is cached before the entry goes, so a request finds the
        // build or its result.
        if let Ok(body) = &result {
            state.cache.insert(key.clone(), body.clone()).await;
        }
        state
            .layouts
            .running
            .lock()
            .unwrap_or_else(|e| e.into_inner())
            .remove(&key);
        result
    }

    async fn build(
        state: &AppState,
        fetch: Fetch,
        key: &str,
        doc: &str,
        render: Render,
    ) -> Result<Arc<Vec<u8>>, ApiError> {
        let permit = state.layouts.acquire().await?;
        // A build that finished while this one waited.
        if let Some(body) = state.cache.get(key).await {
            return Ok(body);
        }
        let Some(xml) = fetch.read().await? else {
            // Gone since the listing.
            return Err(ApiError::NotFound(format!("{NO_STORED} `{doc}`")));
        };
        // The permit stays with the parse until it ends.
        tokio::task::spawn_blocking(move || {
            let _permit = permit;
            render(&xml)
        })
        .await
        .map_err(|e| ApiError::Backend(e.to_string()))?
        .map(Arc::new)
    }
}

/// How the 404 of a file that wasn't there when it was read starts.
pub(super) const NO_STORED: &str = "no stored ALTO for page";

/// The response body for one ALTO file of ours.
fn build(
    xml: &[u8],
    doc_id: String,
    engine: Option<String>,
    source: &'static str,
    stamp: String,
    node: String,
) -> Result<Vec<u8>, ApiError> {
    let page = usnm_alto::parse(xml, &ParseOptions::default()).map_err(|e| {
        // The pickup checked the file, so this is ours to look at.
        tracing::error!(%doc_id, error = %e, "stored ALTO doesn't parse");
        ApiError::Backend("a stored ALTO file doesn't parse".to_owned())
    })?;
    let image = super::scan_image::iiif_base(xml).map(|iiif_base| ImageOut {
        full: super::scan_image::full(&iiif_base),
        iiif_base,
    });
    respond(
        page,
        LayoutResponse {
            doc_id,
            engine,
            source,
            stamp: Some(stamp),
            node: Some(node),
            pack: None,
            units: "image_px",
            width: 0,
            height: 0,
            granularity: Granularity::Word,
            image,
            lines: Vec::new(),
        },
    )
}

/// The response body for LoC's ALTO of a page: its boxes in the file's own
/// unit, which the response names, no engine, no word ids and no image.
fn build_loc(xml: &[u8], doc_id: String, pack: Option<String>) -> Result<Vec<u8>, ApiError> {
    // LoC's file, so a file that can't be read is a fact about the page and
    // not a fault of ours: a 404 that says why.
    let unreadable = |why: String| {
        tracing::warn!(%doc_id, why, "LoC's ALTO doesn't parse");
        ApiError::NotFound(format!(
            "no layout for page `{doc_id}`: we hold no stored ALTO of ours for it, and LoC's \
             ALTO for it can't be read as words ({why})"
        ))
    };
    let (page, unit) = usnm_alto::parse_in_file_units(xml, &ParseOptions::default())
        .map_err(|e| unreadable(e.to_string()))?;
    let Some(units) = super::page_text::loc_units(&unit) else {
        return Err(unreadable(format!("its unit is `{unit}`")));
    };
    respond(
        page,
        LayoutResponse {
            doc_id,
            engine: None,
            source: LOC,
            stamp: None,
            node: None,
            pack,
            units,
            width: 0,
            height: 0,
            granularity: Granularity::Word,
            image: None,
            lines: Vec::new(),
        },
    )
}

/// `head` with `page`'s size, granularity and lines, as the response body:
/// a 422 if the page has more than [`MAX_WORDS`] words.
fn respond(page: usnm_alto::Page, mut head: LayoutResponse) -> Result<Vec<u8>, ApiError> {
    let frame = (page.width.round() as u32, page.height.round() as u32);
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
    let mut lines = Vec::new();
    for (b, block) in page.blocks.iter().enumerate() {
        for (l, line) in block.lines.iter().enumerate() {
            lines.push(LineOut {
                b: b as u32,
                l: l as u32,
                rect: rect(&line.rect, frame),
                words: line
                    .words
                    .iter()
                    .enumerate()
                    .map(|(i, w)| WordOut {
                        i: i as u32,
                        t: w.text.clone(),
                        rect: rect(&w.rect, frame),
                        c: w.conf
                            .map(|c| (c.clamp(0.0, 1.0) * 1000.0).round() / 1000.0),
                    })
                    .collect(),
            });
        }
    }
    (head.width, head.height) = frame;
    head.granularity = page.granularity;
    head.lines = lines;
    serde_json::to_vec(&head).map_err(|e| ApiError::Backend(e.to_string()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[tokio::test]
    async fn builds_past_the_permits_are_refused_as_busy() {
        let builds = Builds::new(1, Duration::from_millis(50));
        let held = builds.acquire().await.unwrap();
        assert!(matches!(builds.acquire().await, Err(ApiError::Busy)));
        drop(held);
        assert!(builds.acquire().await.is_ok());
    }

    #[tokio::test]
    async fn work_keeps_its_permit_after_the_request_has_gone() {
        let builds = Builds::new(1, Duration::from_millis(50));
        let permit = builds.acquire().await.unwrap();
        let (done, wait) = tokio::sync::oneshot::channel::<()>();
        let (started, running) = tokio::sync::oneshot::channel::<()>();
        let request = tokio::spawn(holding(permit, async move {
            started.send(()).ok();
            wait.await.ok();
        }));
        running.await.unwrap();
        // The request is cancelled while its work runs.
        request.abort();
        assert!(request.await.unwrap_err().is_cancelled());
        assert!(matches!(builds.acquire().await, Err(ApiError::Busy)));
        // The work ends, and only then is the permit free.
        done.send(()).unwrap();
        tokio::time::timeout(Duration::from_secs(5), async {
            while builds.permits.available_permits() == 0 {
                tokio::task::yield_now().await;
            }
        })
        .await
        .unwrap();
        assert!(builds.acquire().await.is_ok());
    }

    #[test]
    fn both_responses_carry_the_served_version() {
        for resp in [StatusCode::OK, StatusCode::NOT_MODIFIED] {
            let resp = with_cache(resp.into_response(), "\"n.s.v9\"", "v9", OURS);
            let served = resp.extensions().get::<ServedVersion>();
            assert_eq!(served.map(|v| v.0.as_str()), Some("v9"));
            assert_eq!(resp.headers()[SOURCE_HEADER], "ours");
        }
    }

    fn paths(names: &[&str]) -> Vec<String> {
        names
            .iter()
            .map(|n| format!("{ALTO_DIR}/{n}.xml"))
            .collect()
    }

    #[test]
    fn the_newest_stamp_wins_whatever_the_node() {
        let ps = paths(&[
            "a_1896-01-02_ed-1_seq-3.node2.20261101T000000Z",
            "a_1896-01-02_ed-1_seq-3.node1.20261102T000000Z",
            "a_1896-01-02_ed-1_seq-30.node1.20270101T000000Z",
        ]);
        let found = newest_first(&ps, "a_1896-01-02_ed-1_seq-3");
        assert_eq!(found.len(), 2);
        let (path, node, stamp) = found[0];
        assert_eq!((node, stamp), ("node1", "20261102T000000Z"));
        assert!(path.ends_with("node1.20261102T000000Z.xml"));
        assert!(newest_first(&ps, "a_1896-01-02_ed-1_seq-4").is_empty());
    }

    #[test]
    fn the_etag_changes_when_the_image_goes_from_null_to_an_address() {
        let without = layout_etag("node1", "20261101T000000Z", "v9", false);
        let with = layout_etag("node1", "20261101T000000Z", "v9", true);
        assert_ne!(without, with);
        let mut h = HeaderMap::new();
        h.insert(
            header::IF_NONE_MATCH,
            HeaderValue::from_str(&without).unwrap(),
        );
        assert!(not_modified(&h, &without));
        assert!(!not_modified(&h, &with));
    }

    #[test]
    fn the_body_and_the_cache_agree_on_the_image() {
        let null = br#"{"source":"ours","image":null,"lines":[]}"#;
        let set = br#"{"source":"merged","image":{"iiif_base":"x","full":"y"},"lines":[]}"#;
        assert!(!body_facts(null).image);
        let merged = Facts {
            source: MERGED,
            image: true,
        };
        assert_eq!(body_facts(set), merged);
        for f in [body_facts(null), body_facts(set)] {
            assert_eq!(facts(&f.cached()), f);
        }
        // An entry cached before the image mark existed reads as no image.
        assert!(!facts(b"merged").image);
    }

    #[test]
    fn rects_are_whole_pixels_inside_the_frame() {
        let r = usnm_alto::Rect::new(-3.0, 10.4, 120.6, 5000.0);
        assert_eq!(rect(&r, (100, 200)), [0, 10, 100, 190]);
    }

    #[test]
    fn if_none_match_lists() {
        let mut h = HeaderMap::new();
        h.insert(
            header::IF_NONE_MATCH,
            HeaderValue::from_static("\"x\", W/\"n.s\""),
        );
        assert!(not_modified(&h, "\"n.s\""));
        assert!(!not_modified(&h, "\"n.t\""));
    }
}
