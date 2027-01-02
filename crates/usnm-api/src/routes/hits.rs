//! `GET /v1/hits` (06 §6.3.4): pages for one place or one title (`lccn`),
//! sorted by date (`sort=oldest`, the default, or `newest`) or by how often
//! they mention the query (`relevant`, #126), with snippets. With
//! `USNM_BROWSE_PAGES` on, one title's pages without a query (#274).

use std::collections::HashSet;
use std::sync::Arc;
use std::time::{Duration, Instant};

use axum::extract::{OriginalUri, State};
use axum::http::{HeaderMap, StatusCode, Uri};
use axum::response::Response;
use base64::engine::general_purpose::URL_SAFE_NO_PAD;
use base64::Engine;
use schemars::JsonSchema;
use serde::{Deserialize, Serialize};
use usnm_core::ids::PageKey;
use usnm_core::page_id::{PageId, Source};
use usnm_core::params::{BrowseRequest, RawParams, VIA_KEY};
use usnm_core::query::highlight_terms;
use usnm_core::time::date_from_day;
use usnm_search::{BrowseKey, Hit, HitSort, HitsPage, HitsQuery};

use super::{cached_body_if, uses_fuzzy, with_timeout, Job};
use crate::error::ApiError;
use crate::flights::Asker;
use crate::layout_index::LayoutIndex;
use crate::refdata::{RefData, CONGRESS_PLACE, CONGRESS_PLACE_NAME};
use crate::searchlog::{self, Admission};
use crate::{loc_alto, version, AppState};

pub const MAX_LIMIT: usize = 50;

/// Appended to the cache key of a page of hits computed with the packs of
/// LoC's ALTO, whose items can link LoC's layouts (#1907). A replica without
/// the packs keeps its responses under the plain key, so neither is served
/// for the other.
const LOC_LAYOUTS_KEY: &str = "|loc_layouts";
/// The parameters it takes besides the search's ([`usnm_core::params::COMMON_KEYS`]).
pub(crate) const EXTRA_KEYS: &[&str] = &["place", "cursor", "limit", "sort", VIA_KEY];

/// A search's cursor: the offset of its next page, at most
/// `Config::max_offset` (10,000).
#[derive(Serialize, Deserialize)]
struct Cursor {
    o: usize,
}

/// A list of a title's pages without `q` (#274) resumes after the last page
/// listed rather than at an offset, so it reaches every page however many
/// the title has: `d` and `k` are that page's [`BrowseKey`] (day and
/// `sort_key`), and `s` the order it was listed in, which a request must
/// repeat. It carries no count: anyone can write a cursor, so a later
/// page's `total` is what the backend counts after the key, never a number
/// the client sent. A search's cursor (`{"o":…}`)
/// isn't one, nor is this a search's.
#[derive(Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct BrowseCursor {
    d: u32,
    k: u64,
    s: String,
}

impl BrowseCursor {
    /// The cursor after `last`, listed in `sort` order.
    fn encode(last: BrowseKey, sort: HitSort) -> String {
        let c = BrowseCursor {
            d: last.day,
            k: last.sort_key,
            s: sort.as_str().to_owned(),
        };
        URL_SAFE_NO_PAD.encode(serde_json::to_vec(&c).unwrap_or_default())
    }

    /// The key to resume after; 400 for anything that isn't a browse cursor
    /// of `sort` order.
    fn decode(c: &str, sort: HitSort) -> Result<BrowseKey, ApiError> {
        URL_SAFE_NO_PAD
            .decode(c)
            .ok()
            .and_then(|b| serde_json::from_slice::<BrowseCursor>(&b).ok())
            .filter(|c| c.s == sort.as_str())
            .map(|c| BrowseKey {
                day: c.d,
                sort_key: c.k,
            })
            .ok_or_else(|| ApiError::BadRequest("invalid `cursor`".into()))
    }
}

#[derive(Serialize, JsonSchema)]
struct HitsResponse {
    index_version: String,
    synthetic: bool,
    place: Option<PlaceOut>,
    title: Option<TitleOut>,
    total: u64,
    /// Days with at least one of these pages (#127), on the first page of a
    /// list only; an estimate from Quickwit on the full index.
    #[serde(skip_serializing_if = "Option::is_none")]
    days: Option<u64>,
    items: Vec<Item>,
    next_cursor: Option<String>,
}

/// The schema of the response, for `/v1/openapi.json`.
pub(crate) fn schema(gen: &mut schemars::SchemaGenerator) -> schemars::Schema {
    gen.subschema_for::<HitsResponse>()
}

#[derive(Serialize, JsonSchema)]
#[schemars(rename = "HitsPlace")]
struct PlaceOut {
    id: String,
    name: String,
    state: String,
}

#[derive(Serialize, JsonSchema)]
#[schemars(rename = "HitsTitle")]
struct TitleOut {
    lccn: String,
    name: String,
}

/// One page, as `/v1/hits` lists it and `/v1/aggregate` names the first and last.
#[derive(Serialize, JsonSchema)]
#[schemars(rename = "Page")]
pub(crate) struct Item {
    doc_id: String,
    date: String,
    lccn: String,
    title: Option<String>,
    place_id: String,
    edition: u16,
    seq: u16,
    front_page: bool,
    snippets: Vec<String>,
    /// Where the snippets come from when it isn't the page's own text:
    /// `american_stories` when the query matched only in American Stories'
    /// text (05 §5.5.4), `loc_original` when it matched only in the Library
    /// of Congress's text of a page our OCR replaced it on (05 §5.5.7).
    #[serde(skip_serializing_if = "Option::is_none")]
    snippet_source: Option<&'static str>,
    /// Which of the page's texts the whole query matches: `loc` (the page's
    /// own text, the Library of Congress's, or ours where it replaced it),
    /// `long_s` (the page is found only with the long s read as `f` corrected
    /// in that text, on some pages printed before 1810: the snippets show the
    /// text as it was read), `american_stories`, and `loc_original` (the Library of
    /// Congress's text of a page our OCR replaced it on), one or more (05
    /// §5.5.4, §5.5.7). Only when the version searches American Stories' text or
    /// keeps the original text, and not on Japanese pages.
    #[serde(skip_serializing_if = "Option::is_none")]
    matched_in: Option<Vec<&'static str>>,
    /// When the text is our own OCR, not LoC's: the Japanese index's pages
    /// (#139), the main index's pages with our OCR's Latin text (#203), and
    /// those with our OCR in place of LoC's (12 §12.5 Step 9).
    #[serde(skip_serializing_if = "Option::is_none")]
    ocr: Option<Ocr>,
    /// A Congress page's series and citation (#229). Its `title` is the
    /// document's or volume's, its `lccn` empty, and its viewer link the
    /// page in its source (GovInfo, UNT or Congress.gov).
    #[serde(skip_serializing_if = "Option::is_none")]
    congress: Option<CongressOut>,
    links: Links,
}

#[derive(Serialize, JsonSchema)]
#[schemars(rename = "PageCongress")]
struct CongressOut {
    series: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    citation: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    congress: Option<u16>,
    #[serde(skip_serializing_if = "Option::is_none")]
    session: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    chamber: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    printed_page: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    package_id: Option<String>,
    /// Who made the page's text: `govinfo`, `unt`, our OCR
    /// (`usnm-tesseract`) or `fixture`. Not `ocr`, which the site shows as
    /// our Japanese OCR (#229).
    #[serde(skip_serializing_if = "Option::is_none")]
    text_source: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    text_engine: Option<String>,
}

/// Who made a page's text when it isn't LoC's OCR.
#[derive(Serialize, JsonSchema)]
#[schemars(rename = "PageOcr")]
pub(crate) struct Ocr {
    source: String,
    pub(crate) engine: Option<String>,
}

fn ocr_for_hit(h: &Hit, rd: &RefData) -> Option<Ocr> {
    match &h.ocr_source {
        Some(source) => Some(Ocr {
            source: source.clone(),
            engine: h.ocr_engine.clone(),
        }),
        None => rd
            .ja_latin
            .get(&h.doc_id)
            .map(|p| Ocr {
                source: p.ocr_source.clone(),
                engine: Some(p.ocr_engine.clone()),
            })
            .or_else(|| {
                let e = rd.ocr_local.get(&h.doc_id)?;
                let engine = rd.ocr_local.engine(e)?;
                Some(Ocr {
                    source: engine.source.clone(),
                    engine: Some(engine.engine.clone()),
                })
            }),
    }
}

#[derive(Serialize, JsonSchema)]
#[schemars(rename = "PageLinks")]
struct Links {
    viewer: Option<String>,
    /// The page's layout: `/v1/pages/{doc_id}/layout` when we have stored
    /// ALTO of ours for it (#2026). In `/v1/hits` it is
    /// `/v1/pages/{doc_id}/layout?fallback=loc` when we have none and hold
    /// LoC's ALTO for the page (#1907). Absent otherwise.
    #[serde(skip_serializing_if = "Option::is_none")]
    layout: Option<String>,
}

impl Item {
    /// `highlight` is the query's highlight terms, for the LoC viewer link.
    pub(crate) fn new(h: Hit, rd: &RefData, layouts: &LayoutIndex, highlight: &str) -> Self {
        if let Some(series) = h.congress.series.clone() {
            let c = h.congress;
            return Item {
                date: date_from_day(h.day).to_string(),
                title: c.title,
                // Its source's viewer can't highlight our words either.
                links: Links {
                    viewer: c.link,
                    layout: None,
                },
                // Who made its text goes with the citation (#229).
                ocr: None,
                congress: Some(CongressOut {
                    series,
                    citation: c.citation,
                    congress: c.congress,
                    session: c.session,
                    chamber: c.chamber,
                    printed_page: c.printed_page,
                    package_id: c.package_id,
                    text_source: h.ocr_source,
                    text_engine: h.ocr_engine,
                }),
                doc_id: h.doc_id,
                lccn: h.lccn,
                place_id: h.place_id,
                edition: h.edition,
                seq: h.seq,
                front_page: h.front_page,
                snippets: h.snippets,
                snippet_source: h.snippet_source,
                matched_in: h.matched_in,
            };
        }
        // A Japanese page says so itself; a main-index page with our Latin
        // text, or with our own OCR in place of LoC's (12 §12.5 Step 9), is
        // in the snapshot's lists.
        let ocr = ocr_for_hit(&h, rd);
        Item {
            date: date_from_day(h.day).to_string(),
            title: rd.titles.get(&h.lccn).map(|t| t.name.clone()),
            links: Links {
                // LoC has no text for a page we OCR'd, so its viewer can't
                // highlight the words: link the page without them. A page
                // from Penn State's site links there (04 §4.12).
                viewer: PageKey::from_doc_id(&h.doc_id)
                    .ok()
                    .map(|k| k.source_viewer_url(&h.batch, ocr.is_none().then_some(highlight))),
                layout: layouts
                    .has(&h.doc_id)
                    .then(|| format!("/v1/pages/{}/layout", h.doc_id)),
            },
            ocr,
            congress: None,
            doc_id: h.doc_id,
            lccn: h.lccn,
            place_id: h.place_id,
            edition: h.edition,
            seq: h.seq,
            front_page: h.front_page,
            snippets: h.snippets,
            snippet_source: h.snippet_source,
            matched_in: h.matched_in,
        }
    }
}

/// Select hits by `place=`, by title with a single `lccn=` (the same
/// parameter that filters the other endpoints), or by a single `state=`. With `place`, `lccn` stays a filter.
/// Without `q`, and with `USNM_BROWSE_PAGES` on, one title's pages ([`browse`]).
pub async fn hits(
    State(state): State<Arc<AppState>>,
    OriginalUri(uri): OriginalUri,
    headers: HeaderMap,
) -> Result<Response, ApiError> {
    hits_for(Asker::Reader, state, uri, headers).await
}

/// [`hits`], for a reader or for a program using `/mcp`.
pub(crate) async fn hits_for(
    asker: Asker,
    state: Arc<AppState>,
    uri: Uri,
    headers: HeaderMap,
) -> Result<Response, ApiError> {
    let raw = RawParams::parse(uri.query().unwrap_or(""))?;
    raw.reject_unknown(EXTRA_KEYS)?;
    let from_agent_tag = raw.from_agent_tag()?;
    if raw.get("q").is_none() && state.config.browse_pages {
        let response = browse(asker, state.clone(), &uri, &raw, &headers).await?;
        if from_agent_tag {
            state.metrics.agent_tag("hits", response.status());
        }
        return Ok(response);
    }
    let snap = state.snapshot.load_full();
    let rd = &snap.refdata;
    let req = rd.search_request(&raw)?;
    if uses_fuzzy(&req.query) && !snap.backend.capabilities().fuzzy {
        return Err(ApiError::Unsupported(
            "OCR-tolerant (fuzzy) matching".into(),
        ));
    }
    let place = raw.get("place").map(str::to_owned);
    let title = match (&place, req.filters.lccns.as_slice()) {
        (Some(p), _) => {
            // Congress pages sit at their own reserved place (#229).
            if !rd.knows_place(p, req.source) {
                return Err(ApiError::NotFound(format!("unknown place `{p}`")));
            }
            None
        }
        (None, [lccn]) => {
            known_title(rd, lccn)?;
            Some(lccn.clone())
        }
        // One state's pages: the `state` filter says which; `lccn`s still narrow them.
        (None, _) if req.filters.states.len() == 1 => None,
        (None, _) => {
            return Err(ApiError::BadRequest(
                "give `place`, a single `lccn` to list one title's pages, or a single `state` to list one state's pages"
                    .into(),
            ))
        }
    };
    let PageParams {
        limit,
        sort,
        offset,
    } = PageParams::parse(&raw, state.config.max_offset)?;

    let canonical = {
        let mut canon = form_urlencoded::Serializer::new(req.canonical());
        if let Some(c) = raw.get("cursor") {
            canon.append_pair("cursor", c);
        }
        canon.append_pair("limit", &limit.to_string());
        if let Some(p) = &place {
            canon.append_pair("place", p);
        }
        // Only when not the default, so `sort=oldest` and no `sort` share a key.
        if sort != HitSort::default() {
            canon.append_pair("sort", sort.as_str());
        }
        canon.finish()
    };
    let serving = rd.version().to_owned();
    let pinning = match version::check(req.version.as_deref(), &serving, uri.path(), &canonical) {
        Ok(p) => p,
        Err(redirect) => return Ok(*redirect),
    };
    // After a stale `v` is redirected, which tells the client the version
    // changed, and before any cache, so a cached Congress response is never
    // served once the version can't search Congress pages (#229).
    rd.check_source(&req)?;
    let loc = LocLayouts::of(&state);
    let key = loc.key(rd.search_key("hits", &canonical, &req.query));
    let st = state.clone();
    let snap2 = snap.clone();
    let compute = async move {
        let rd = &snap2.refdata;
        let page = HitsQuery {
            place_id: place.clone(),
            lccn: title.clone(),
            sort,
            offset,
            limit,
            // The first page says on how many days the pages appeared (#127).
            days: offset == 0,
            ..HitsQuery::default()
        };
        let t = Instant::now();
        let result = with_timeout(
            &st,
            st.config.compute_cap,
            snap2.backend.hits(
                &rd.index_set_for_request(&req)?,
                &req.query,
                &req.filters,
                &page,
            ),
        )
        .await;
        st.metrics.backend("hits", t.elapsed(), &result);
        let result = result?;
        let highlight = highlight_terms(&req.query).join(" ");
        let place = place.as_deref().and_then(|p| match rd.place(p) {
            Some(p) => Some(PlaceOut {
                id: p.id.clone(),
                name: p.name.clone(),
                state: p.state.clone(),
            }),
            // The Congress place isn't in the newspapers' catalog (#229).
            None if req.source.congress() && p == CONGRESS_PLACE => Some(PlaceOut {
                id: CONGRESS_PLACE.to_owned(),
                name: CONGRESS_PLACE_NAME.to_owned(),
                state: "DC".to_owned(),
            }),
            None => None,
        });
        let next_cursor = offset_cursor(offset, &result, st.config.max_offset);
        // Without the lookup the links can be missing: not kept, so that the
        // next request asks again.
        let held = loc
            .held(
                &st.layout_ids,
                &result.hits,
                st.config.compute_cap.saturating_sub(t.elapsed()),
            )
            .await;
        let keep = held.is_some();
        let out = respond(
            rd,
            &st.layout_ids,
            &held.unwrap_or_default(),
            place,
            title.as_deref(),
            result,
            next_cursor,
            &highlight,
        );
        Ok::<_, ApiError>((out, keep))
    };
    let (response, body) = cached_body_if(
        &state,
        Job::search("hits", false, state.config.compute_cap).asked_by(asker),
        key,
        &pinning,
        &serving,
        uri.path(),
        &canonical,
        compute,
    )
    .await?;
    record_ocr_requests(&state, &headers, &response, body.as_deref());
    if from_agent_tag {
        state.metrics.agent_tag("hits", response.status());
    }
    Ok(response)
}

/// Queue only page ids from a successful, admitted hit response. The
/// serialized response is already cached and contains no request metadata;
/// only items without OCR provenance are eligible. In particular, the query
/// text is never passed to the request writer.
fn record_ocr_requests(
    state: &AppState,
    headers: &HeaderMap,
    response: &Response,
    body: Option<&Vec<u8>>,
) {
    let Some(requests) = &state.ocr_requests else {
        return;
    };
    if response.status() != StatusCode::OK
        || searchlog::admit(headers, &state.config.site_host) != Admission::Record
    {
        return;
    }
    let Some(body) = body else {
        return;
    };
    requests.record(chrono::Utc::now().date_naive(), request_ids(body));
}

fn request_ids(body: &[u8]) -> Vec<String> {
    #[derive(Deserialize)]
    struct HitItem {
        doc_id: String,
        #[serde(default)]
        ocr: Option<serde_json::Value>,
        #[serde(default)]
        congress: Option<serde_json::Value>,
    }
    #[derive(Deserialize)]
    struct HitPage {
        items: Vec<HitItem>,
    }
    serde_json::from_slice::<HitPage>(body)
        .ok()
        .into_iter()
        .flat_map(|page| page.items)
        .filter(|item| item.ocr.is_none() && item.congress.is_none())
        .map(|item| item.doc_id)
        .collect()
}

/// A title the version has, or 404.
fn known_title(rd: &RefData, lccn: &str) -> Result<(), ApiError> {
    if rd.titles.contains_key(lccn) {
        Ok(())
    } else {
        Err(ApiError::NotFound(format!("unknown title `{lccn}`")))
    }
}

/// Which part of a list to answer, in which order.
struct PageParams {
    limit: usize,
    sort: HitSort,
    offset: usize,
}

/// `limit` and `sort`, for a search or a browse list.
fn limit_and_sort(raw: &RawParams) -> Result<(usize, HitSort), ApiError> {
    let limit = match raw.get("limit") {
        None => MAX_LIMIT,
        Some(l) => l
            .parse::<usize>()
            .ok()
            .filter(|n| (1..=MAX_LIMIT).contains(n))
            .ok_or_else(|| ApiError::BadRequest(format!("`limit` must be 1–{MAX_LIMIT}")))?,
    };
    let sort = match raw.get("sort") {
        None => HitSort::default(),
        Some(s) => HitSort::parse(s).ok_or_else(|| {
            ApiError::BadRequest("`sort` must be `oldest`, `newest` or `relevant`".into())
        })?,
    };
    Ok((limit, sort))
}

impl PageParams {
    /// A search's: its cursor is an offset, at most `max_offset`.
    fn parse(raw: &RawParams, max_offset: usize) -> Result<Self, ApiError> {
        let (limit, sort) = limit_and_sort(raw)?;
        let offset = match raw.get("cursor") {
            None => 0,
            Some(c) => URL_SAFE_NO_PAD
                .decode(c)
                .ok()
                .and_then(|b| serde_json::from_slice::<Cursor>(&b).ok())
                .map(|c| c.o)
                .filter(|o| *o <= max_offset)
                .ok_or_else(|| ApiError::BadRequest("invalid `cursor`".into()))?,
        };
        Ok(Self {
            limit,
            sort,
            offset,
        })
    }
}

/// A search's next cursor after `result`, its page from `offset`: none at
/// the end, or past `max_offset`.
fn offset_cursor(offset: usize, result: &HitsPage, max_offset: usize) -> Option<String> {
    let next = offset + result.hits.len();
    (next < result.total as usize && next <= max_offset).then(|| {
        URL_SAFE_NO_PAD.encode(serde_json::to_vec(&Cursor { o: next }).unwrap_or_default())
    })
}

/// The packs of LoC's ALTO, if this replica has them.
struct LocLayouts(Option<Arc<loc_alto::LocAlto>>);

impl LocLayouts {
    fn of(state: &AppState) -> Self {
        Self(state.loc_alto.clone())
    }

    /// `key`, marked when the packs are there.
    fn key(&self, mut key: String) -> String {
        if self.0.is_some() {
            key.push_str(LOC_LAYOUTS_KEY);
        }
        key
    }

    /// The hits whose only layout is LoC's: pages of LoC's that `ours`
    /// doesn't list and the packs hold with words. `left` is what remains of
    /// the computation's time. `None` when the packs' table didn't answer.
    async fn held(
        &self,
        ours: &LayoutIndex,
        hits: &[Hit],
        left: Duration,
    ) -> Option<HashSet<String>> {
        let Some(packs) = &self.0 else {
            return Some(HashSet::new());
        };
        let ask = hits
            .iter()
            .filter(|h| h.congress.series.is_none() && !ours.has(&h.doc_id))
            .filter(|h| {
                h.doc_id
                    .parse::<PageId>()
                    .is_ok_and(|id| id.source() == Source::Loc)
            })
            .map(|h| h.doc_id.clone())
            .collect();
        loc_alto::held(packs, ask, left).await
    }
}

/// The response for a page of `result`, with `next_cursor`. `loc` has the
/// hits whose only layout is LoC's.
#[allow(clippy::too_many_arguments)]
fn respond(
    rd: &RefData,
    layouts: &LayoutIndex,
    loc: &HashSet<String>,
    place: Option<PlaceOut>,
    title: Option<&str>,
    result: HitsPage,
    next_cursor: Option<String>,
    highlight: &str,
) -> HitsResponse {
    HitsResponse {
        index_version: rd.version().to_owned(),
        synthetic: rd.current.synthetic,
        place,
        title: title.and_then(|t| rd.titles.get(t)).map(|t| TitleOut {
            lccn: t.lccn.clone(),
            name: t.name.clone(),
        }),
        total: result.total,
        days: result.days,
        items: result
            .hits
            .into_iter()
            .map(|h| {
                let mut item = Item::new(h, rd, layouts, highlight);
                if item.links.layout.is_none() && loc.contains(&item.doc_id) {
                    item.links.layout =
                        Some(format!("/v1/pages/{}/layout?fallback=loc", item.doc_id));
                }
                item
            })
            .collect(),
        next_cursor,
    }
}

/// One title's pages without a query (#274, `USNM_BROWSE_PAGES`): every
/// page of the single `lccn` the other filters select, by date (`sort` is
/// `oldest` or `newest`), each with the opening of its text as its snippet.
/// The response is a search's, with no `place`. Newspaper pages only, from
/// the main indexes, which hold every page of a title (a Japanese page's
/// copy in the Japanese index is searched by Japanese words only).
async fn browse(
    asker: Asker,
    state: Arc<AppState>,
    uri: &Uri,
    raw: &RawParams,
    headers: &HeaderMap,
) -> Result<Response, ApiError> {
    let snap = state.snapshot.load_full();
    let rd = &snap.refdata;
    let req = BrowseRequest::from_raw(raw, rd.bounds_for(None))?;
    if raw.get("place").is_some() {
        return Err(ApiError::BadRequest(
            "without `q`, give a single `lccn` and no `place` to list one title's pages".into(),
        ));
    }

    let title = match req.filters.lccns.as_slice() {
        [lccn] => lccn.clone(),
        _ => {
            return Err(ApiError::BadRequest(
                "without `q`, give a single `lccn` to list one title's pages".into(),
            ))
        }
    };
    let (limit, sort) = limit_and_sort(raw)?;
    if sort == HitSort::Relevant {
        return Err(ApiError::BadRequest(
            "`sort=relevant` needs `q`: without one, pages are listed by date (`oldest` or `newest`)"
                .into(),
        ));
    }
    // Not an offset: the last page's key, so no depth is out of reach.
    let after = raw
        .get("cursor")
        .map(|c| BrowseCursor::decode(c, sort))
        .transpose()?;
    // A search's canonical URL always has `q`; this one never does, so the
    // two never share a cache key.
    let canonical = {
        let mut canon = form_urlencoded::Serializer::new(req.canonical());
        if let Some(c) = raw.get("cursor") {
            canon.append_pair("cursor", c);
        }
        canon.append_pair("limit", &limit.to_string());
        if sort != HitSort::default() {
            canon.append_pair("sort", sort.as_str());
        }
        canon.finish()
    };
    let serving = rd.version().to_owned();
    let pinning = match version::check(req.version.as_deref(), &serving, uri.path(), &canonical) {
        Ok(p) => p,
        Err(redirect) => return Ok(*redirect),
    };
    // After a stale `v` is redirected: a title of an older version may be
    // gone from this one, and the client learns of the new version from the
    // redirect rather than a 404 at the old URL (as `/v1/titles/{lccn}`).
    known_title(rd, &title)?;
    // No query, so no American Stories mark: the list is the same whether
    // or not searches cover that text.
    let loc = LocLayouts::of(&state);
    let key = loc.key(format!("{serving}|hits|{canonical}"));
    let st = state.clone();
    let snap2 = snap.clone();
    let compute = async move {
        let rd = &snap2.refdata;
        let page = HitsQuery {
            place_id: None,
            lccn: Some(title.clone()),
            sort,
            offset: 0,
            limit,
            days: after.is_none(),
            ..HitsQuery::default()
        };
        let t = Instant::now();
        let result = with_timeout(
            &st,
            st.config.compute_cap,
            snap2
                .backend
                .browse(&rd.index_set(), &req.filters, &page, after),
        )
        .await;
        st.metrics.backend("hits", t.elapsed(), &result);
        let result = result?;
        // `total` is the backend's count from the key on: every page on the
        // first request, those not yet listed on a later one.
        let next_cursor = result
            .hits
            .last()
            .filter(|_| (result.hits.len() as u64) < result.total)
            .map(|last| BrowseCursor::encode(BrowseKey::of(last), sort));
        // Without the lookup the links can be missing: not kept, so that the
        // next request asks again.
        let held = loc
            .held(
                &st.layout_ids,
                &result.hits,
                st.config.compute_cap.saturating_sub(t.elapsed()),
            )
            .await;
        // No words to highlight: the viewer links have no `q`.
        let keep = held.is_some();
        let out = respond(
            rd,
            &st.layout_ids,
            &held.unwrap_or_default(),
            None,
            Some(&title),
            result,
            next_cursor,
            "",
        );
        Ok::<_, ApiError>((out, keep))
    };
    let (response, body) = cached_body_if(
        &state,
        Job::search("hits", false, state.config.compute_cap).asked_by(asker),
        key,
        &pinning,
        &serving,
        uri.path(),
        &canonical,
        compute,
    )
    .await?;
    record_ocr_requests(&state, headers, &response, body.as_deref());
    Ok(response)
}

#[cfg(test)]
mod tests {
    use super::request_ids;

    #[test]
    fn only_pages_without_our_ocr_or_congress_provenance_are_requested() {
        let body = serde_json::json!({
            "items": [
                {"doc_id": "sn83045462_1890-05-03_ed-1_seq-7"},
                {"doc_id": "sn83045462_1890-05-04_ed-1_seq-8", "ocr": {"source": "usnm-tesseract"}},
                {"doc_id": "sn83045462_1890-05-05_ed-1_seq-9", "congress": {"series": "globe"}}
            ]
        });
        assert_eq!(
            request_ids(&serde_json::to_vec(&body).unwrap()),
            ["sn83045462_1890-05-03_ed-1_seq-7"]
        );
    }
}
