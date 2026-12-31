//! `GET /v1/pages/{doc_id}/alto` and `GET /v1/pages/{doc_id}/words`
//! (06 §6.3.14, #1907): a page's text with its layout, as ALTO XML or as
//! compact JSON, with the release and the source in response headers.
//!
//! `source=ours` is the same file as `/v1/pages/{doc_id}/layout` serves
//! (§6.3.12): the newest ALTO our own OCR stored for the page. `current` is
//! the one the release took the page's text from, which the release's page
//! list names (#2639). LoC's
//! ALTO comes from the packs (`crate::loc_alto`) on a replica that has
//! them, and is the fallback: `current` gives it only for a page whose text
//! in the release isn't ours, and it is always labelled `loc`. The API
//! never fetches from loc.gov while answering.
//!
//! A page whose text in the release is LoC's with some lines of ours is a
//! merged page: a line job (#1621) stored that text as one file, and
//! `current` serves it, labelled `merged`, with each line labelled `ours` or
//! `loc`. It is served only where the file tells the lines apart for certain
//! (`usnm_alto::line_merge_lines`). It is not a reading of ours, so
//! `source=ours` doesn't give it.

use std::sync::Arc;

use axum::extract::{OriginalUri, Path, State};
use axum::http::{header, HeaderMap, HeaderName, HeaderValue, StatusCode};
use axum::response::{IntoResponse, Response};
use schemars::JsonSchema;
use serde::Serialize;
use usnm_alto::ParseOptions;
use usnm_core::page_id::{PageId, Source};
use usnm_core::params::RawParams;
use usnm_state::ocr_local::read_hash;

use super::layout::{self, Fetch, Pick, Render, Stored, MAX_WORDS};
use crate::error::ApiError;
use crate::loc_alto::{LocAlto, LocPage};
use crate::telemetry::ServedVersion;
use crate::AppState;

/// The query keys both routes take.
pub(crate) const KEYS: &[&str] = &["source", "release"];

/// The index release a response's text belongs to.
pub(crate) const RELEASE_HEADER: HeaderName = HeaderName::from_static("x-usnm-release");
/// Whose text a response holds: `ours`, `loc` or `merged`.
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
    /// LoC's.
    Loc,
}

/// Where the text a request resolved to is.
enum Text {
    /// A stored ALTO of ours.
    Ours(Stored),
    /// A stored line merge: LoC's page with some lines of ours.
    Merged(Stored),
    /// LoC's ALTO, in the packs.
    Loc(LocPage),
}

/// The text of one page that a request resolved to.
struct Resolved {
    id: PageId,
    text: Text,
    /// The served index version, which is the release.
    release: String,
    /// The engine key the release holds for the page, when it holds our
    /// text for it and the file served is the one that text came from, as
    /// far as the release says which.
    engine: Option<String>,
    /// The batch the release took the page from, likewise.
    batch: Option<String>,
    etag: String,
    /// The file is the one the release names, so its text is the release's
    /// even if the file can't be found.
    recorded: bool,
}

/// Whether `key` (the release's short engine key, `<family>/<version>
/// <profile>`) is a line job's: one that read some lines of a page, the
/// rest of whose text in the release is LoC's (#1621).
pub(crate) fn reads_lines_only(key: &str) -> bool {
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

fn no_release_reading(id: &PageId, release: &str) -> ApiError {
    ApiError::ReadingMissing(format!(
        "the stored reading that release `{release}` took the text of page `{id}` from isn't \
         there; `source=ours` gives our newest stored reading, if there is one"
    ))
}

fn no_loc(id: &PageId) -> ApiError {
    ApiError::NotFound(format!("the packs hold no ALTO of LoC's for page `{id}`"))
}

/// LoC's ALTO for `id`, if it is a LoC page the packs hold.
async fn loc_page(packs: &LocAlto, id: &PageId) -> Result<Option<LocPage>, ApiError> {
    if id.source() != Source::Loc {
        return Ok(None);
    }
    LocPage::find(packs, id.local()).await
}

/// Checks the parameters and finds the text to serve.
async fn resolve(state: &AppState, raw_id: &str, query: &str) -> Result<Resolved, ApiError> {
    let params = RawParams::parse(query)?;
    params.reject_only(KEYS)?;
    let want = match params.get("source") {
        None | Some("current") => Want::Current,
        Some("ours") => Want::Ours,
        Some("loc") => Want::Loc,
        Some(other) => {
            return Err(ApiError::BadRequest(format!(
                "`source` is `current`, `ours` or `loc`, not `{other}`"
            )))
        }
    };
    // One snapshot for the whole request.
    let snap = state.snapshot.load_full();
    let release = snap.refdata.version().to_owned();
    if want == Want::Loc && state.loc_alto.is_none() {
        return Err(ApiError::Unsupported(
            "`source=loc` (this replica holds no copy of LoC's ALTO)".into(),
        ));
    }
    if let Some(asked) = params.get("release") {
        if asked != release {
            return Err(ApiError::NotFound(format!(
                "release `{asked}` isn't the one served (`{release}`)"
            )));
        }
    }
    let id: PageId = raw_id
        .parse()
        .map_err(|e: usnm_core::page_id::PageIdError| ApiError::BadRequest(e.to_string()))?;
    // What the release holds for the page: an entry in its list of our
    // pages, or LoC's text.
    let ocr = &snap.refdata.ocr_local;
    let entry = (id.source() == Source::Loc)
        .then(|| ocr.get(id.local()))
        .flatten();
    let engine = entry.and_then(|e| ocr.engine(e)).map(|e| e.engine.clone());
    let batch = entry.and_then(|e| snap.refdata.batches.get(usize::from(e.batch)).cloned());
    // The release's other list of our text (#203): a page whose document
    // holds our Latin-script reading. Its hits are marked as ours whether or
    // not the first list has it.
    let latin = id.source() == Source::Loc && snap.refdata.ja_latin.contains_key(id.local());
    let ours = || layout::stored(state, raw_id, Pick::NewestKept, no_reading);
    // The stored file the release's text came from. None for a release that
    // doesn't say, whose text is taken to be the newest file's.
    let read = entry.and_then(|e| e.read);
    let text = match (want, &engine, &state.loc_alto) {
        (Want::Ours, ..) => Text::Ours(ours().await?),
        (Want::Loc, _, Some(packs)) => {
            Text::Loc(loc_page(packs, &id).await?.ok_or_else(|| no_loc(&id))?)
        }
        // Refused above.
        (Want::Loc, _, None) => return Err(no_loc(&id)),
        (Want::Current, Some(e), _) => {
            let pick = read.map_or(Pick::Newest, Pick::Named);
            let found = layout::stored(state, raw_id, pick, |id| match read {
                // A replica with no curated store never has the file.
                Some(_) if state.alto.is_some() => no_release_reading(id, &release),
                _ => no_reading(id),
            })
            .await?;
            // The release's text for the page is wholly ours only for a page
            // job. A line job's is LoC's text with some lines of ours, which
            // is what it stored.
            if reads_lines_only(e) {
                Text::Merged(found)
            } else {
                Text::Ours(found)
            }
        }
        // The release's text is that reading of ours, which no stored file
        // is known to be: not LoC's, so not the fallback either.
        (Want::Current, None, _) if latin => {
            return Err(ApiError::NotFound(format!(
                "the text release `{release}` holds for page `{id}` is our Latin-script reading, \
                 which this API doesn't serve yet; `source=ours` gives our newest stored \
                 reading, if there is one"
            )));
        }
        // The release's text is LoC's: the fallback, where the packs are.
        (Want::Current, None, Some(packs)) => match loc_page(packs, &id).await? {
            Some(page) => Text::Loc(page),
            None => {
                return Err(ApiError::NotFound(format!(
                    "the text release `{release}` holds for page `{id}` isn't ours, and the \
                     packs hold no ALTO of LoC's for it; `source=ours` gives our stored \
                     reading, if there is one"
                )))
            }
        },
        (Want::Current, None, None) => {
            ours().await?;
            return Err(ApiError::NotFound(format!(
                "the text release `{release}` holds for page `{id}` is LoC's, which this \
                 replica holds no copy of; `source=ours` gives our stored reading"
            )));
        }
    };
    let (etag, engine, batch) = match &text {
        Text::Ours(found) | Text::Merged(found) => {
            // The release's engine and batch describe the file it read, not
            // another one that `source=ours` serves. A release that doesn't
            // say which it read is taken to have read the newest.
            let same = match read {
                Some(r) => r == read_hash(&found.node, &found.stamp),
                None => found.newest,
            };
            // Storing a newer reading, withdrawn itself, can change that for a release that
            // doesn't say, with the file and the release as they were.
            let other = if engine.is_some() && !same {
                ".other"
            } else {
                ""
            };
            (
                format!("\"{}.{}.{release}{other}\"", found.node, found.stamp),
                engine.filter(|_| same),
                batch.filter(|_| same),
            )
        }
        // The release's engine and batch describe our text, not LoC's.
        Text::Loc(page) => (format!("\"loc.{}.{release}\"", page.place()), None, None),
    };
    Ok(Resolved {
        id,
        text,
        release,
        engine,
        batch,
        etag,
        recorded: want == Want::Current && read.is_some(),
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
    put(SOURCE_HEADER, r.source);
    if let Some(engine) = &r.engine {
        put(ENGINE_HEADER, engine);
    }
    resp
}

/// What [`finish`] needs once the file has gone to a build.
struct Provenance {
    release: String,
    /// `ours`, `merged` or `loc`.
    source: &'static str,
    engine: Option<String>,
    etag: String,
}

impl Resolved {
    fn provenance(&self) -> Provenance {
        Provenance {
            release: self.release.clone(),
            source: match self.text {
                Text::Ours(_) => "ours",
                Text::Merged(_) => "merged",
                Text::Loc(_) => "loc",
            },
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

/// One page's ALTO, as stored: our file, or LoC's byte for byte.
pub async fn page_alto(
    State(state): State<Arc<AppState>>,
    Path(raw): Path<String>,
    OriginalUri(uri): OriginalUri,
    request_headers: HeaderMap,
) -> Result<Response, ApiError> {
    let r = resolve(&state, &raw, uri.query().unwrap_or("")).await?;
    let provenance = r.provenance();
    let unchanged = layout::not_modified(&request_headers, &r.etag);
    if unchanged && matches!(r.text, Text::Ours(_) | Text::Merged(_)) {
        // A 304 says the file may be served, and only the checks say so:
        // the words response is built, or found in the cache, which makes
        // them. A file that fails one is its 404 or 422 here too.
        words_body(&state, r).await?;
        return Ok(finish(
            StatusCode::NOT_MODIFIED.into_response(),
            &provenance,
        ));
    }
    // The file is read whole, and ours is parsed for the checks `/words`
    // makes, so it waits for a build permit. It isn't kept in the response
    // cache: it is several times the size of the JSON made from it.
    let permit = state.layouts.acquire().await?;
    // A request that goes away part way leaves the read and the parse
    // running, so they keep the permit, not the request.
    let id = r.id;
    let text = r.text;
    let (recorded, release) = (r.recorded, r.release);
    let whose = match &text {
        Text::Merged(_) => Whose::Merged,
        Text::Ours(_) | Text::Loc(_) => Whose::Ours,
    };
    let xml = layout::holding(permit, async move {
        match text {
            Text::Ours(found) | Text::Merged(found) => {
                let Some(xml) = Fetch::from(found).read().await? else {
                    // Gone since the listing.
                    return Err(if recorded {
                        no_release_reading(&id, &release)
                    } else {
                        no_reading(&id)
                    });
                };
                let doc = id.to_string();
                tokio::task::spawn_blocking(move || checked(&xml, &doc, whose).map(|_| xml))
                    .await
                    .map_err(|e| ApiError::Backend(e.to_string()))?
            }
            // LoC's file is served as it is, parsed or not. Its one check
            // is the read's: that the packs' entry is this page's and not
            // another with the same hash. A 304 waits for it too.
            Text::Loc(page) => Fetch::Loc(page).read().await?.ok_or_else(|| no_loc(&id)),
        }
    })
    .await??;
    if unchanged {
        return Ok(finish(
            StatusCode::NOT_MODIFIED.into_response(),
            &provenance,
        ));
    }
    Ok(finish(with_type(xml, "application/xml"), &provenance))
}

/// A stored file parsed, if both routes may serve it as `whose`, and whether
/// each line of each block is LoC's: it has at most [`MAX_WORDS`] words, and
/// it is a line merge (LoC's page with some lines read again, #1621) exactly
/// when a merged page was asked for. A merge isn't a reading of ours, so it
/// can't be labelled `ours`, and it is served only where its lines are told
/// apart for certain. A reading that keeps LoC's words for whole blocks says
/// which.
fn checked(
    xml: &[u8],
    doc_id: &str,
    whose: Whose,
) -> Result<(usnm_alto::Page, Vec<Vec<bool>>), ApiError> {
    // Our stored ALTO is in pixels of the full image already, so its boxes
    // need no conversion (LoC's `inch1200` would).
    let (page, loc) =
        usnm_alto::parse_with_loc_blocks(xml, &ParseOptions::default()).map_err(|e| {
            tracing::error!(%doc_id, error = %e, "stored ALTO doesn't parse");
            ApiError::Backend("a stored ALTO file doesn't parse".to_owned())
        })?;
    let page = capped(page)?;
    let loc = match (whose, usnm_alto::is_line_merge(xml)) {
        (Whose::Merged, true) => usnm_alto::line_merge_lines(xml, &page)
            .ok_or_else(|| {
                tracing::warn!(%doc_id, "a line merge doesn't tell its lines apart");
                ApiError::NotFound(format!(
                    "the stored text of page `{doc_id}` is LoC's with some lines of ours, and \
                     the file doesn't tell for certain which lines are ours"
                ))
            })?
            .into_iter()
            .map(|lines| lines.into_iter().map(|ours| !ours).collect())
            .collect(),
        // The release doesn't say which file its text came from, and the
        // newest is another reading.
        (Whose::Merged, false) => {
            return Err(ApiError::NotFound(format!(
                "the release's text of page `{doc_id}` is LoC's with some lines of ours, and \
                 the stored file is another reading; `source=ours` gives it"
            )))
        }
        (_, true) => {
            return Err(ApiError::NotFound(format!(
                "the stored text of page `{doc_id}` is LoC's with some lines of ours, not a \
                 reading of ours; `source=current` gives it where the release holds it"
            )))
        }
        (_, false) => page
            .blocks
            .iter()
            .zip(loc)
            .map(|(b, loc)| vec![loc; b.lines.len()])
            .collect(),
    };
    Ok((page, loc))
}

/// `page`, if it has at most [`MAX_WORDS`] words.
fn capped(page: usnm_alto::Page) -> Result<usnm_alto::Page, ApiError> {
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
    /// The unit of every `box`. `image_px` (our text): pixels of the IIIF
    /// full image. `alto_inch1200`, `alto_mm10` or `alto_pixel` (LoC's
    /// text): the unit LoC's ALTO is in, unconverted, because the scan's
    /// resolution isn't known for every page. `x * image_width / width`
    /// places such a box on a rendering of the whole page.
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
    /// Whose text this is: `ours`, `loc`, or `merged` for LoC's page with
    /// some lines read again by us, where each line's `source` says whose
    /// it is.
    kind: &'static str,
    /// The engine the release holds for the page, as `<family>/<version>
    /// <profile>`; `null` when the
    /// release doesn't hold our text for it.
    engine: Option<String>,
    /// The batch the release took the page from; `null` likewise.
    batch: Option<String>,
    /// The stored ALTO file's stamp and the OCR node that wrote it; `null`
    /// for LoC's text.
    stamp: Option<String>,
    node: Option<String>,
    /// For LoC's text, the pack file it was read from, named after the
    /// bulk OCR archive it was packed from.
    #[serde(skip_serializing_if = "Option::is_none")]
    pack: Option<String>,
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
    /// The hyphen ALTO puts after the line's last word when that word runs
    /// on to the next line (its `HYP`), as printed; absent when it doesn't.
    #[serde(skip_serializing_if = "Option::is_none")]
    hyphen: Option<String>,
    /// Whose reading the line is: `ours` or `loc`. A reading of ours can keep
    /// LoC's words for some blocks, and their lines say `loc`, as do the lines
    /// of a merged page that we didn't read again.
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
    let etag = words_etag(&r.etag);
    let provenance = Provenance {
        etag: etag.clone(),
        ..r.provenance()
    };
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

/// A page's text as the release holds it, for the site's `/page/<doc_id>`
/// view: its lines in reading order, whose text it is (`ours`, `merged` or
/// `loc`), and for a file of ours the batch the release took the page from, which says whose
/// scan it is. Built from the words response, so it shares its cache.
pub(crate) struct PlainText {
    pub(crate) lines: Vec<String>,
    pub(crate) kind: String,
    pub(crate) batch: Option<String>,
}

pub(crate) async fn plain_text(state: &Arc<AppState>, raw_id: &str) -> Result<PlainText, ApiError> {
    let r = resolve(state, raw_id, "").await?;
    let batch = r.batch.clone();
    let body = words_body(state, r).await?;
    let words: serde_json::Value =
        serde_json::from_slice(&body).map_err(|e| ApiError::Backend(e.to_string()))?;
    let lines = words["lines"]
        .as_array()
        .map(|lines| {
            lines
                .iter()
                .map(line_text)
                .filter(|line| !line.trim().is_empty())
                .collect()
        })
        .unwrap_or_default();
    Ok(PlainText {
        lines,
        kind: words["source"]["kind"].as_str().unwrap_or("loc").to_owned(),
        batch,
    })
}

/// The words response's validator: the file's, marked with the response's
/// format revision, so a change in what the response holds (2: the line-end
/// `hyphen`; 3: `loc` on the lines a reading of ours keeps from LoC's) makes a client's copy stale though the file is the same.
const WORDS_FORMAT: u32 = 3;

fn words_etag(file_etag: &str) -> String {
    let inner = file_etag.trim_matches('"');
    format!("\"w{WORDS_FORMAT}.{inner}\"")
}

/// One line of a words response as text. ALTO keeps a line-end hyphen apart
/// from the word it breaks; it goes back on the end, so the running text can
/// join the word.
fn line_text(line: &serde_json::Value) -> String {
    let mut text = line["words"]
        .as_array()
        .map(|w| {
            w.iter()
                .filter_map(|w| w["t"].as_str())
                .collect::<Vec<_>>()
                .join(" ")
        })
        .unwrap_or_default();
    if line["hyphen"].is_string() {
        text.push('-');
    }
    text
}

/// The words response of a resolved page, from the response cache or built.
async fn words_body(state: &Arc<AppState>, r: Resolved) -> Result<Arc<Vec<u8>>, ApiError> {
    let doc = r.id.to_string();
    // Mapped after the build, which a `source=ours` request may share.
    let gone = r.recorded.then(|| no_release_reading(&r.id, &r.release));
    let whose = match &r.text {
        Text::Ours(_) => Whose::Ours,
        Text::Merged(_) => Whose::Merged,
        Text::Loc(_) => Whose::Loc,
    };
    let (key, source, fetch) = match r.text {
        Text::Ours(found) | Text::Merged(found) => (
            // A merged page's body isn't found by a `source=ours` request
            // for the same file, which refuses it. Nor is one that names the release's engine by
            // a request that finds a newer file stored.
            format!(
                "words|{}|{}|{}|{}",
                r.release,
                whose.kind(),
                r.engine.is_some(),
                found.path
            ),
            SourceOut {
                kind: whose.kind(),
                engine: r.engine,
                batch: r.batch,
                stamp: Some(found.stamp.clone()),
                node: Some(found.node.clone()),
                pack: None,
            },
            Fetch::from(found),
        ),
        Text::Loc(page) => (
            // The page as well as the place: an entry found by its hash can
            // be another page's, which only the read tells, and each page's
            // response has to come from a read of its own.
            format!("words|{}|loc|{}|{}", r.release, r.id, page.place()),
            SourceOut {
                kind: whose.kind(),
                engine: None,
                batch: None,
                stamp: None,
                node: None,
                pack: Some(page.pack().to_owned()),
            },
            Fetch::Loc(page),
        ),
    };
    let render: Render = {
        let head = (doc.clone(), r.release);
        Box::new(move |xml: &[u8]| build(xml, head.0, head.1, source, whose))
    };
    match (layout::built(state, key, fetch, doc, render).await, gone) {
        (Err(ApiError::NotFound(why)), Some(gone)) if why.starts_with(layout::NO_STORED) => {
            Err(gone)
        }
        (body, _) => body,
    }
}

/// Whose ALTO a words response is built from.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Whose {
    Ours,
    /// A line merge: LoC's page with some lines of ours.
    Merged,
    Loc,
}

impl Whose {
    /// `source.kind`.
    fn kind(self) -> &'static str {
        match self {
            Whose::Ours => "ours",
            Whose::Merged => "merged",
            Whose::Loc => "loc",
        }
    }
}

/// What the response calls LoC's ALTO's unit.
pub(super) fn loc_units(unit: &str) -> Option<&'static str> {
    match unit {
        "pixel" => Some("alto_pixel"),
        "inch1200" => Some("alto_inch1200"),
        "mm10" => Some("alto_mm10"),
        _ => None,
    }
}

/// The words response for one ALTO file.
fn build(
    xml: &[u8],
    doc_id: String,
    release: String,
    source: SourceOut,
    whose: Whose,
) -> Result<Vec<u8>, ApiError> {
    let (page, loc, units) = match whose {
        Whose::Ours | Whose::Merged => {
            let (page, loc) = checked(xml, &doc_id, whose)?;
            (page, loc, "image_px")
        }
        // LoC's is mostly in `inch1200`, and the scan's dpi, which would
        // turn that into pixels, isn't known for every page. The boxes are
        // served in the file's unit and the response says which: the unit
        // the parse read, by its own rules for what is the page's.
        Whose::Loc => {
            let unreadable = |why: String| {
                tracing::warn!(%doc_id, why, "LoC's ALTO doesn't parse");
                ApiError::NotFound(format!(
                    "LoC's ALTO for page `{doc_id}` can't be read as words ({why}); \
                     `/alto?source=loc` gives the file"
                ))
            };
            let (page, unit) = usnm_alto::parse_in_file_units(xml, &ParseOptions::default())
                .map_err(|e| unreadable(e.to_string()))?;
            let Some(units) = loc_units(&unit) else {
                return Err(unreadable(format!("its unit is `{unit}`")));
            };
            let page = capped(page)?;
            let loc = page
                .blocks
                .iter()
                .map(|b| vec![true; b.lines.len()])
                .collect();
            (page, loc, units)
        }
    };
    let frame = (page.width.round() as u32, page.height.round() as u32);
    let lines = page
        .blocks
        .iter()
        .zip(loc)
        .flat_map(|(b, loc): (_, Vec<bool>)| b.lines.iter().zip(loc))
        .map(|(line, loc)| LineOut {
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
            hyphen: line.hyphen.clone(),
            source: if loc { "loc" } else { "ours" },
        })
        .collect();
    serde_json::to_vec(&WordsResponse {
        doc_id,
        release,
        source,
        image: None,
        units,
        width: frame.0,
        height: frame.1,
        lines,
    })
    .map_err(|e| ApiError::Backend(e.to_string()))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn loc(description: &str) -> Result<serde_json::Value, ApiError> {
        words_of(&format!(
            "<alto xmlns=\"http://www.loc.gov/standards/alto/ns-v2#\">{description}<Layout>\
             <Page WIDTH=\"2400\" HEIGHT=\"3600\"><PrintSpace><TextBlock><TextLine>\
             <String HPOS=\"1200\" VPOS=\"600\" WIDTH=\"240\" HEIGHT=\"120\" CONTENT=\"word\"/>\
             </TextLine></TextBlock></PrintSpace></Page></Layout></alto>"
        ))
    }

    /// The words response for `xml` as LoC's ALTO.
    fn words_of(xml: &str) -> Result<serde_json::Value, ApiError> {
        let source = SourceOut {
            kind: "loc",
            engine: None,
            batch: None,
            stamp: None,
            node: None,
            pack: None,
        };
        build(
            xml.as_bytes(),
            "loc:p".into(),
            "r".into(),
            source,
            Whose::Loc,
        )
        .map(|body| serde_json::from_slice(&body).unwrap())
    }

    #[test]
    fn the_unit_of_locs_alto_is_the_one_the_parse_read() {
        let unit = |inner: &str| loc(&format!("<Description>{inner}</Description>")).unwrap();
        for (inner, units) in [
            (
                "<MeasurementUnit>inch1200</MeasurementUnit>",
                "alto_inch1200",
            ),
            ("<MeasurementUnit > mm10\n</MeasurementUnit >", "alto_mm10"),
            ("<MeasurementUnit>pixel</MeasurementUnit>", "alto_pixel"),
            ("", "alto_pixel"),
            // Another vocabulary's element, and a comment, aren't the page's.
            (
                "<x:MeasurementUnit xmlns:x=\"urn:x\">mm10</x:MeasurementUnit>\
                 <!-- <MeasurementUnit>mm10</MeasurementUnit> -->\
                 <MeasurementUnit>inch1200</MeasurementUnit>",
                "alto_inch1200",
            ),
        ] {
            let body = unit(inner);
            assert_eq!(body["units"], units, "{inner}");
            // The boxes are the file's numbers, whatever the unit.
            assert_eq!(
                (body["width"].as_u64(), body["height"].as_u64()),
                (Some(2400), Some(3600))
            );
            let rect = &body["lines"][0]["words"][0]["box"];
            assert_eq!(rect, &serde_json::json!([1200, 600, 240, 120]), "{inner}");
        }
        let odd = loc("<Description><MeasurementUnit>furlong</MeasurementUnit></Description>");
        assert!(matches!(odd, Err(ApiError::NotFound(_))));
    }

    #[test]
    fn a_line_end_hyphen_comes_back_on_the_lines_text() {
        let body = words_of(
            "<alto xmlns=\"http://www.loc.gov/standards/alto/ns-v2#\"><Layout>\
             <Page WIDTH=\"2400\" HEIGHT=\"3600\"><PrintSpace><TextBlock>\
             <TextLine><String HPOS=\"10\" VPOS=\"10\" WIDTH=\"100\" HEIGHT=\"20\" \
             CONTENT=\"govern\"/><HYP CONTENT=\"-\"/></TextLine>\
             <TextLine><String HPOS=\"10\" VPOS=\"40\" WIDTH=\"100\" HEIGHT=\"20\" \
             CONTENT=\"ment\"/></TextLine>\
             </TextBlock></PrintSpace></Page></Layout></alto>",
        )
        .unwrap();
        let lines = body["lines"].as_array().unwrap();
        assert_eq!(lines[0]["hyphen"], "-");
        assert!(lines[1].get("hyphen").is_none());
        let text: Vec<String> = lines.iter().map(line_text).collect();
        assert_eq!(text, ["govern-", "ment"]);
    }

    #[test]
    fn locs_alto_in_the_early_namespace_is_read_as_it_is() {
        const CCS: &str = "http://schema.ccs-gmbh.com/ALTO";
        let page = "<Page WIDTH=\"2400\" HEIGHT=\"3600\"><PrintSpace><TextBlock><TextLine>\
                    <String HPOS=\"1200\" VPOS=\"600\" WIDTH=\"240\" HEIGHT=\"120\" \
                    CONTENT=\"word\"/></TextLine></TextBlock></PrintSpace></Page>";
        let prefixed = page.replace("<", "<a:").replace("<a:/", "</a:");
        for xml in [
            // The namespace declared again on `Layout`.
            format!(
                "<alto xmlns=\"{CCS}\"><Description><MeasurementUnit>inch1200\
                 </MeasurementUnit></Description><Layout xmlns=\"{CCS}\">{page}</Layout></alto>"
            ),
            // The namespace under a prefix, on every element.
            format!(
                "<a:alto xmlns:a=\"{CCS}\"><a:Description><a:MeasurementUnit>inch1200\
                 </a:MeasurementUnit></a:Description><a:Layout>{prefixed}</a:Layout></a:alto>"
            ),
        ] {
            let body = words_of(&xml).unwrap();
            assert_eq!(body["units"], "alto_inch1200", "{xml}");
            let rect = &body["lines"][0]["words"][0]["box"];
            assert_eq!(rect, &serde_json::json!([1200, 600, 240, 120]), "{xml}");
        }
    }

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
