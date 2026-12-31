//! Published version pointer and its reference snapshot (04 §4.3).
//!
//! `current.json` names the sealed index set and the reference snapshot that
//! were published together; both are immutable, so the API can hot-swap to a
//! new version atomically. The same layout is read from a Blob container (via
//! the managed identity) or a local directory, and every reference file is
//! checked against the snapshot's `manifest.json` before it is used.

use std::collections::{BTreeMap, HashMap};
use std::sync::Arc;

use chrono::NaiveDate;
use schemars::JsonSchema;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use usnm_core::digest::hex;
use usnm_core::params::{ParamError, RawParams, SearchRequest, Source};
use usnm_core::query::Node;
use usnm_core::text::{Analyzer, Analyzers};
use usnm_core::text_layout::TextLayout;
use usnm_core::time::{date_from_day, day_number, BucketSpec};
use usnm_search::{IndexSet, PageLanguageSets, PageLanguageSide};
use usnm_state::ocr_local::{OcrLocalPages, OCR_LOCAL_DOC_IDS_FILE, OCR_LOCAL_PAGES_FILE};
use usnm_state::state::{
    JaLatin, JaLatinPage, LanguageBaselines, LanguageSet, TitleDates, DUPLICATES_FILE,
    JA_LATIN_FILE, LANGUAGE_BASELINES_FILE, PAGE_LANGUAGE_BASELINES_FILE, TITLE_DATES_FILE,
    TITLE_PAGES_FILE,
};
use usnm_store::{is_safe_segment, ObjectStore};

/// Appended to a search's cache key when `USNM_AMERICAN_STORIES_SEARCH`
/// leaves out the version's American Stories text ([`RefData::search_key`]).
/// A canonical query is form-encoded, so it never contains `|`.
pub const AMERICAN_STORIES_OFF_KEY: &str = "|american_stories=off";

/// The reference files the API loads from each snapshot.
const FILES: [&str; 3] = ["places.json", "titles.json", "baselines.json"];

#[derive(Debug, Clone, Deserialize, Serialize, schemars::JsonSchema)]
pub struct Bounds {
    pub from: NaiveDate,
    pub to: NaiveDate,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct Current {
    pub index_version: String,
    pub indexes: Vec<String>,
    /// Reference snapshot directory name.
    pub reference: String,
    pub bounds: Bounds,
    pub published_at: String,
    #[serde(default)]
    pub synthetic: bool,
    /// The Japanese pages' index (#139, 04 §4.8), when the version has one.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ja: Option<JaIndexes>,
    /// The `usnm_core::common_grams` version every index was built with
    /// (05 §5.5.3), which names their analyzer (#168); absent for versions
    /// without `text_cg`, whose analyzer is version 1.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub common_grams: Option<u32>,
    /// The `usnm_core::american_stories::VERSION` every index was built
    /// with (05 §5.5.4); absent for versions without `text_as`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub american_stories: Option<u32>,
    /// The `usnm_core::decade::VERSION` every index's `decade` field was
    /// written with (05 §5.5.5): the base is partitioned by decade, and its
    /// deltas tag their splits with theirs. Absent for versions without it.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub decades: Option<u32>,
    /// The `usnm_core::text_layout::TextLayout` of every main index (05
    /// §5.5.7, #283, #925): absent for a searched field per text (1), 2 for
    /// one field for both texts, 3 for one field that also holds LoC's
    /// original text of the pages our OCR replaced it on. A layout this API
    /// doesn't know isn't loaded.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub text_layout: Option<u32>,
    /// The `usnm_core::page_language::VERSION` every main index's page
    /// languages were found with (05 §5.5.8, #289): `lang=` then means page
    /// language, and the baselines count pages by theirs. Absent for
    /// versions without them, where `lang=` means title language. Fixed for
    /// a version: the API reads it only when the version changes, and its
    /// caches key on the version.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub page_language: Option<u32>,
    /// The Congress index set (#229), when the version has one: the
    /// Congressional Globe, the Serial Set, the Annals and the Register,
    /// searched only with `source=congress`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub congress: Option<CongressIndexes>,
}

/// `current.json`'s `congress`: the Congress pages' index set (#229).
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Eq)]
pub struct CongressIndexes {
    pub indexes: Vec<String>,
    /// The `usnm_core::common_grams` version the set was built with. A
    /// Congress search parses its query once, with the main indexes'
    /// analyzer, so the set is searched only when this matches the main
    /// indexes' `common_grams` (the release rebuilds it with them).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub common_grams: Option<u32>,
    /// Each series the set holds, with its pages and dates.
    #[serde(default)]
    pub series: Vec<CongressSeries>,
}

/// One Congress series in a version: `globe`, `serialset`, `annals` or
/// `register` (`usnm_core::params::CONGRESS_SERIES`).
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Eq, schemars::JsonSchema)]
pub struct CongressSeries {
    pub series: String,
    pub pages: u64,
    pub from: NaiveDate,
    pub to: NaiveDate,
}

/// The reserved place every Congress page sits at for now (#229 design §3):
/// Washington, DC, apart from DC's newspapers' place.
pub const CONGRESS_PLACE: &str = "PC001";

/// The Congress place's name in `/v1/meta` and `/v1/hits`, which the site
/// shows as "{name}, {state}": "Congress, DC" (#229).
pub const CONGRESS_PLACE_NAME: &str = "Congress";

/// `current.json`'s `ja`: the index of the Japanese pages we OCR ourselves.
#[derive(Debug, Clone, Deserialize, Serialize, PartialEq, Eq, schemars::JsonSchema)]
pub struct JaIndexes {
    pub indexes: Vec<String>,
    /// The `usnm_core::ja` fold version the index was built with, which
    /// names its analyzer (#168).
    pub fold: u32,
    #[serde(default)]
    pub pages: u64,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct Place {
    pub id: String,
    pub ordinal: u32,
    pub name: String,
    pub state: String,
    pub lat: f64,
    pub lon: f64,
    pub precision: String,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct Title {
    pub lccn: String,
    pub name: String,
    pub place_id: String,
    pub state: String,
    #[serde(default)]
    pub languages: Vec<String>,
    /// The first and last years of publication in LoC's title record
    /// (`dates`, such as "1883-1922"), as `geocode` reads them (04 §4.6):
    /// the paper's whole run, not the years of its pages in the version.
    /// Absent when the record gives none, or an open end ("1890-current").
    #[serde(default)]
    pub first_year: Option<u16>,
    #[serde(default)]
    pub last_year: Option<u16>,
    /// The places of a title that moved, by the dates of its pages, oldest
    /// first (`catalog/overrides/title-places.json`, #1066): a page dated
    /// in one of them is in that place, and one in none is in `place_id`.
    /// Empty for a title in one place and for a snapshot written before
    /// they were recorded.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub place_periods: Vec<PlacePeriod>,
}

/// A place a title is in for part of its run: its pages dated from `from`
/// to `to`, both days included. No `from` starts with the title, no `to`
/// runs to its end.
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct PlacePeriod {
    pub place_id: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub from: Option<NaiveDate>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub to: Option<NaiveDate>,
}

impl Title {
    /// Every place a page of the title can be in, each once: its periods'
    /// places, oldest first, then its own place if no period is there.
    /// Allocates nothing, for loops over every title.
    pub fn place_ids(&self) -> impl Iterator<Item = &str> + '_ {
        let periods = &self.place_periods;
        periods
            .iter()
            .enumerate()
            .filter(move |&(i, p)| !periods[..i].iter().any(|q| q.place_id == p.place_id))
            .map(|(_, p)| p.place_id.as_str())
            .chain(
                Some(self.place_id.as_str())
                    .filter(move |own| !periods.iter().any(|q| q.place_id == *own)),
            )
    }
}

/// Everything the API needs in memory for one published version.
#[derive(Debug)]
pub struct RefData {
    pub current: Current,
    pub places: Vec<Place>,
    pub place_index: HashMap<String, usize>,
    pub titles: HashMap<String, Title>,
    /// Pages published per place, as sorted `(day, pages)`.
    pub baselines: HashMap<String, Vec<(u32, u32)>>,
    /// Pages published per place and day for each set of title languages,
    /// from the snapshot's `language_baselines.json`; `None` for snapshots
    /// written before releases recorded it, which have no exact baselines
    /// under a language filter.
    pub language_baselines: Option<Vec<LanguageSet>>,
    /// The same pages per set of their own languages, from the snapshot's
    /// `page_language_baselines.json`, on a version with page languages at
    /// this API's `usnm_core::page_language::VERSION` (05 §5.5.8); `None`
    /// otherwise, and `lang=` then means title language.
    pub page_language_baselines: Option<Vec<LanguageSet>>,
    /// Each set of page languages with its pages, which picks the side a
    /// `lang=` filter is rendered as (06 §6.3.1); with the baselines above.
    pub page_language_sets: Option<Arc<PageLanguageSets>>,
    /// Every page in the published version (the sum of the baselines).
    pub pages: u64,
    /// Pages published per place (each place's baselines summed).
    pub place_pages: HashMap<String, u64>,
    /// Pages published per year, oldest first, years without pages left out
    /// (the baselines summed by year).
    pub year_pages: Vec<(i32, u64)>,
    /// Pages published per title, from the snapshot's `title_pages.json`;
    /// `None` for snapshots written before releases recorded it.
    pub title_pages: Option<HashMap<String, u64>>,
    /// The first and last dates of each title's pages, from the snapshot's
    /// `title_dates.json`; `None` for snapshots written before releases
    /// recorded them.
    pub title_dates: Option<HashMap<String, TitleDates>>,
    /// The batches (and their versions) the version was built from, from the
    /// snapshot manifest; `None` for snapshots that don't record them.
    pub published_batches: Option<HashMap<String, u16>>,
    /// Copies of pages that also ship in another batch, left out of `pages`
    /// (04 §4.7); `None` for snapshots that don't record them.
    pub duplicate_pages: Option<u64>,
    /// What the release that made this version took from American Stories
    /// for the main index it built (the manifest's
    /// `built_from.american_stories`, 04 §4.9); `None` when it built none
    /// with that text.
    pub american_stories_built: Option<AmericanStoriesBuilt>,
    /// The version's batches, pages and titles by where the scans are from
    /// (the manifest's `built_from.sources`, 04 §4.13); empty for snapshots
    /// that don't record them.
    pub scan_sources: Vec<ScanSource>,
    /// Copies of duplicated pages that an index of the version holds but
    /// searches must not see, from the snapshot's `duplicates.json`.
    pub hidden: Vec<HiddenCopy>,
    /// Pages whose main-index document holds our own OCR's Latin-script
    /// text, not LoC's (#203), from the snapshot's `ja_latin.json`: their
    /// hits are marked as our OCR. Empty for snapshots without it.
    pub ja_latin: HashMap<String, JaLatinPage>,
    /// Frozen attribution from this version, absent on older releases.
    pub ocr_credits: Option<serde_json::Value>,
    /// Pages whose main-index document holds our own OCR's text in place of
    /// LoC's (12 §12.5 Step 9), from the snapshot's `ocr_local_pages.bin`,
    /// less the copies the version hides: their hits are marked as our OCR.
    /// Empty for snapshots without it.
    pub ocr_local: OcrLocalPages,
    /// The doc_ids of `ocr_local`'s pages that the version knows by id
    /// (`ocr_local_doc_ids.json`), sorted, less the pages it no longer
    /// holds: the pages `/sitemap-pages.xml` lists. Empty for snapshots
    /// without the file.
    pub ocr_local_doc_ids: Vec<String>,
    /// The version's batch list, in the manifest's order: an `ocr_local`
    /// entry names its batch by its place here. Empty for snapshots that
    /// don't record it.
    pub batches: Vec<String>,
    /// Whether searches cover American Stories' text when the version has
    /// it (`USNM_AMERICAN_STORIES_SEARCH`, 05 §5.5.4). True when loaded; the
    /// API sets it from its configuration before the snapshot serves.
    pub american_stories_search: bool,
    /// Whether `source=congress` searches the version's Congress index set
    /// (`USNM_CONGRESS_SEARCH`, #229). True when loaded; the API sets it
    /// from its configuration before the snapshot serves.
    pub congress_search: bool,
}

/// One copy of a page to hide: the document `doc_id` from `batch`.
#[derive(Debug, Clone, Deserialize)]
pub struct HiddenCopy {
    pub doc_id: String,
    pub batch: String,
}

#[derive(Debug, Deserialize)]
struct Manifest {
    /// The published version this snapshot was built for.
    index_version: String,
    files: Vec<ManifestFile>,
    #[serde(default)]
    built_from: Option<BuiltFrom>,
    #[serde(default)]
    duplicate_pages: Option<u64>,
}

#[derive(Debug, Deserialize)]
struct BuiltFrom {
    batches: Vec<BuiltFromBatch>,
    #[serde(default)]
    american_stories: Option<AmericanStoriesBuilt>,
    #[serde(default)]
    sources: Vec<ScanSource>,
}

/// One source's scans in the version. Each page counts once, for the source
/// whose copy the version keeps; a title with pages from two sources counts
/// for both.
#[derive(Debug, Clone, PartialEq, Eq, Deserialize, Serialize, JsonSchema)]
pub struct ScanSource {
    /// Its id in `catalog/sources.toml` (`loc`, `psu`).
    pub id: String,
    pub batches: u64,
    pub pages: u64,
    pub titles: u64,
    /// The first and last dates of its pages, `null` when it has none.
    pub first: Option<NaiveDate>,
    pub last: Option<NaiveDate>,
}

/// The manifest's `built_from.american_stories`: what a release took from
/// American Stories for the one main index it built, not for the indexes it
/// kept (a delta's base).
#[derive(Debug, Clone, Default, PartialEq, Eq, Deserialize)]
pub struct AmericanStoriesBuilt {
    /// Years of American Stories' text the release could read.
    #[serde(default)]
    pub years: u64,
    /// Documents of the new index with American Stories' text.
    #[serde(default)]
    pub docs: u64,
    /// Of those, documents with no text of LoC's.
    #[serde(default)]
    pub only_american_stories: u64,
}

#[derive(Debug, Deserialize)]
struct BuiltFromBatch {
    batch: String,
    version: u16,
}

#[derive(Debug, Deserialize)]
struct ManifestFile {
    path: String,
    sha256: String,
    bytes: u64,
}

impl RefData {
    /// Load whatever `current.json` names now.
    pub async fn load(store: &dyn ObjectStore) -> Result<Self, String> {
        let current = read_current(store).await?;
        Self::load_for(store, current).await
    }

    /// Load the reference snapshot `current` names, verifying each file
    /// against the snapshot manifest.
    pub async fn load_for(store: &dyn ObjectStore, current: Current) -> Result<Self, String> {
        let dir = &current.reference;
        let mut manifest: Manifest = parse(
            &format!("{dir}/manifest.json"),
            &fetch(store, &format!("{dir}/manifest.json")).await?,
        )?;
        // Each version publishes its own snapshot (04 §4.4), so the manifest
        // must name the version `current.json` pairs it with.
        if manifest.index_version != current.index_version {
            return Err(format!(
                "{dir}/manifest.json is for `{}`, not `{}`",
                manifest.index_version, current.index_version
            ));
        }
        let mut raw = Vec::with_capacity(FILES.len());
        for name in FILES {
            let entry = manifest
                .files
                .iter()
                .find(|f| f.path == name)
                .ok_or_else(|| format!("{dir}/manifest.json does not list {name}"))?;
            raw.push(fetch_checked(store, dir, entry).await?);
        }
        // Optional: only snapshots whose manifest lists it have it.
        let optional = |name: &str| manifest.files.iter().find(|f| f.path == name);
        let title_pages = match optional(TITLE_PAGES_FILE) {
            Some(entry) => Some(fetch_checked(store, dir, entry).await?),
            None => None,
        };
        let title_dates = match optional(TITLE_DATES_FILE) {
            Some(entry) => Some(fetch_checked(store, dir, entry).await?),
            None => None,
        };
        let hidden = match optional(DUPLICATES_FILE) {
            Some(entry) => {
                let (path, bytes) = fetch_checked(store, dir, entry).await?;
                parse(&path, &bytes)?
            }
            None => Vec::new(),
        };
        let language_baselines = match optional(LANGUAGE_BASELINES_FILE) {
            Some(entry) => Some(fetch_checked(store, dir, entry).await?),
            None => None,
        };
        // Only at this API's version: another's fields may mean something
        // else, so its `lang=` stays on title languages.
        let page_language_baselines =
            if current.page_language == Some(usnm_core::page_language::VERSION) {
                match optional(PAGE_LANGUAGE_BASELINES_FILE) {
                    Some(entry) => Some(fetch_checked(store, dir, entry).await?),
                    None => {
                        tracing::warn!(
                            "current.json has page languages, but the snapshot has no \
                         page_language_baselines.json; `lang=` filters by title language"
                        );
                        None
                    }
                }
            } else {
                if let Some(v) = current.page_language {
                    tracing::warn!(
                        index_page_language = v,
                        api_page_language = usnm_core::page_language::VERSION,
                        "the version's page languages are of another version; `lang=` filters by \
                     title language"
                    );
                }
                None
            };
        let ja_latin = match optional(JA_LATIN_FILE) {
            Some(entry) => Some(fetch_checked(store, dir, entry).await?),
            None => None,
        };
        let ocr_credits = match optional("credits.json") {
            Some(entry) => Some(fetch_checked(store, dir, entry).await?),
            None => None,
        };
        let ocr_local = match optional(OCR_LOCAL_PAGES_FILE) {
            Some(entry) => Some(fetch_checked(store, dir, entry).await?),
            None => None,
        };
        let ocr_local_doc_ids = match optional(OCR_LOCAL_DOC_IDS_FILE) {
            Some(entry) => Some(fetch_checked(store, dir, entry).await?),
            None => None,
        };
        // The version's batch list, in order: `ocr_local_pages.bin` names
        // batches by their place in it.
        let batch_order: Vec<String> = manifest
            .built_from
            .as_ref()
            .map(|b| b.batches.iter().map(|b| b.batch.clone()).collect())
            .unwrap_or_default();
        let american_stories_built = manifest
            .built_from
            .as_mut()
            .and_then(|b| b.american_stories.take());
        let scan_sources = manifest
            .built_from
            .as_mut()
            .map(|b| std::mem::take(&mut b.sources))
            .unwrap_or_default();
        let published_batches = manifest.built_from.map(|b| {
            b.batches
                .into_iter()
                .map(|b| (b.batch, b.version))
                .collect()
        });
        let batch_count = batch_order.len();
        // Parsing large snapshots is CPU-bound; keep it off the async workers.
        let mut refdata = tokio::task::spawn_blocking(move || {
            let mut rd = Self::build(current, &raw)?;
            if let Some((path, bytes)) = title_pages {
                rd.title_pages = Some(parse(&path, &bytes)?);
            }
            if let Some((path, bytes)) = title_dates {
                rd.title_dates = Some(parse(&path, &bytes)?);
            }
            if let Some((path, bytes)) = language_baselines {
                let mut lb: LanguageBaselines = parse(&path, &bytes)?;
                for series in lb.sets.iter_mut().flat_map(|s| s.baselines.values_mut()) {
                    series.sort_unstable();
                }
                rd.language_baselines = Some(lb.sets);
            }
            if let Some((path, bytes)) = page_language_baselines {
                let mut lb: LanguageBaselines = parse(&path, &bytes)?;
                for series in lb.sets.iter_mut().flat_map(|s| s.baselines.values_mut()) {
                    series.sort_unstable();
                }
                rd.page_language_sets = Some(Arc::new(page_language_sets(&lb.sets, rd.pages)));
                rd.page_language_baselines = Some(lb.sets);
            }
            if let Some((path, bytes)) = ocr_credits {
                rd.ocr_credits = Some(parse(&path, &bytes)?);
            }
            if let Some((path, bytes)) = ja_latin {
                let latin: JaLatin = parse(&path, &bytes)?;
                rd.ja_latin = latin.pages.into_iter().collect();
            }
            if let Some((path, bytes)) = ocr_local {
                rd.ocr_local = OcrLocalPages::decode(&bytes, batch_count)
                    .map_err(|e| format!("{path}: {e}"))?;
            }
            if let Some((path, bytes)) = ocr_local_doc_ids {
                rd.ocr_local_doc_ids = parse(&path, &bytes)?;
            }
            Ok::<_, String>(rd)
        })
        .await
        .map_err(|e| e.to_string())??;
        refdata.published_batches = published_batches;
        refdata.batches = batch_order.clone();
        refdata.duplicate_pages = manifest.duplicate_pages;
        refdata.american_stories_built = american_stories_built;
        refdata.scan_sources = scan_sources;
        // A copy of ours that the version hides isn't what its hits show.
        if !refdata.ja_latin.is_empty() {
            let hidden_ours: std::collections::HashSet<(&str, &str)> = hidden
                .iter()
                .filter(|h: &&HiddenCopy| refdata.ja_latin.contains_key(&h.doc_id))
                .map(|h| (h.doc_id.as_str(), h.batch.as_str()))
                .collect();
            refdata
                .ja_latin
                .retain(|doc_id, p| !hidden_ours.contains(&(doc_id.as_str(), p.batch.as_str())));
        }
        // Nor is a hidden copy of a page given our text from `ocr-local`.
        if !refdata.ocr_local.is_empty() {
            let drop: std::collections::HashSet<u64> = hidden
                .iter()
                .filter(|h| {
                    refdata
                        .ocr_local
                        .get(&h.doc_id)
                        .is_some_and(|e| batch_order.get(usize::from(e.batch)) == Some(&h.batch))
                })
                .map(|h| usnm_state::ocr_local::doc_hash(&h.doc_id))
                .collect();
            refdata
                .ocr_local
                .entries
                .retain(|e| !drop.contains(&e.hash));
        }
        // Only pages the version still holds with our text are listed.
        let ocr_local = &refdata.ocr_local;
        refdata
            .ocr_local_doc_ids
            .retain(|doc_id| ocr_local.get(doc_id).is_some());
        refdata.hidden = hidden;
        Ok(refdata)
    }

    fn build(current: Current, raw: &[(String, Vec<u8>)]) -> Result<Self, String> {
        let [(pp, places), (tp, titles), (bp, baselines)] = raw else {
            return Err("reference snapshot is incomplete".into());
        };
        let places: Vec<Place> = parse(pp, places)?;
        let titles: Vec<Title> = parse(tp, titles)?;
        let mut baselines: HashMap<String, Vec<(u32, u32)>> = parse(bp, baselines)?;
        for series in baselines.values_mut() {
            series.sort_unstable();
        }
        let place_index = places
            .iter()
            .enumerate()
            .map(|(i, p)| (p.id.clone(), i))
            .collect();
        // The fields a search names depend on the layout: one this API
        // doesn't know may not have them, so the loader keeps serving the
        // version it has (05 §5.5.7).
        match TextLayout::from_version(current.text_layout) {
            None => {
                return Err(format!(
                    "current.json's text_layout {:?} isn't one this API knows (up to {})",
                    current.text_layout,
                    TextLayout::ALL
                        .map(TextLayout::version)
                        .into_iter()
                        .max()
                        .unwrap_or(0)
                ))
            }
            // One field for all the texts holds the words as the version's
            // analyzer folded them, and American Stories' text if the
            // version has any: queries folded by another analyzer would
            // silently miss, and text of an unknown version would be
            // searched without `matched_in` saying so. So both versions must
            // be ones this API knows.
            Some(layout) if layout.searches_one_field() => {
                let n = layout.version();
                if current
                    .common_grams
                    .and_then(usnm_core::common_grams::analyzer)
                    .is_none()
                {
                    return Err(format!(
                        "current.json's text_layout {n} needs a common_grams version this API \
                         knows, not {:?}",
                        current.common_grams
                    ));
                }
                if current
                    .american_stories
                    .is_some_and(|v| v != usnm_core::american_stories::VERSION)
                {
                    return Err(format!(
                        "current.json's text_layout {n} holds American Stories' text of version \
                         {:?}, which this API doesn't know",
                        current.american_stories
                    ));
                }
            }
            Some(_) => {}
        }
        let place_pages: HashMap<String, u64> = baselines
            .iter()
            .map(|(id, series)| (id.clone(), series.iter().map(|&(_, n)| u64::from(n)).sum()))
            .collect();
        let pages = place_pages.values().sum();
        let mut years: std::collections::BTreeMap<i32, u64> = std::collections::BTreeMap::new();
        for &(day, n) in baselines.values().flatten() {
            *years
                .entry(chrono::Datelike::year(&date_from_day(day)))
                .or_default() += u64::from(n);
        }
        let year_pages = years.into_iter().filter(|&(_, n)| n > 0).collect();
        // Queries are folded as each index was built (#168): only a version
        // newer than this API's can't be.
        if let Some(v) = current
            .common_grams
            .filter(|v| usnm_core::common_grams::analyzer(*v).is_none())
        {
            tracing::warn!(
                index_common_grams = v,
                api_common_grams = usnm_core::common_grams::VERSION,
                "the indexes were built with common-word pairs this API doesn't know; phrases \
                 search `text`, and words this API folds differently may miss"
            );
        }
        if let Some(ja) = current
            .ja
            .as_ref()
            .filter(|ja| usnm_core::ja::analyzer(ja.fold).is_none())
        {
            tracing::warn!(
                index_fold = ja.fold,
                api_fold = usnm_core::ja::FOLD_VERSION,
                "the Japanese index was folded differently from this API; Japanese searches may miss"
            );
        }
        if current
            .congress
            .as_ref()
            .is_some_and(|c| c.series.is_empty())
        {
            tracing::warn!(
                "the Congress index set lists no series, so no dates; Congress searches answer 422"
            );
        }
        Ok(Self {
            current,
            places,
            place_index,
            titles: titles.into_iter().map(|t| (t.lccn.clone(), t)).collect(),
            baselines,
            language_baselines: None,
            page_language_baselines: None,
            page_language_sets: None,
            pages,
            place_pages,
            year_pages,
            title_pages: None,
            title_dates: None,
            published_batches: None,
            duplicate_pages: None,
            american_stories_built: None,
            scan_sources: Vec::new(),
            hidden: Vec::new(),
            ja_latin: HashMap::new(),
            ocr_credits: None,
            ocr_local: OcrLocalPages::default(),
            ocr_local_doc_ids: Vec::new(),
            batches: Vec::new(),
            american_stories_search: true,
            congress_search: true,
        })
    }

    pub fn version(&self) -> &str {
        &self.current.index_version
    }

    /// The analyzers the version's indexes were built with, from
    /// `common_grams` and `ja.fold` (#168): version 1 where they're absent
    /// (built before either existed), and this API's latest for a version it
    /// doesn't know.
    pub fn analyzers(&self) -> Analyzers {
        let main = match self.current.common_grams {
            None => Analyzer::V1,
            Some(v) => usnm_core::common_grams::analyzer(v).unwrap_or(Analyzer::LATEST),
        };
        let ja = self.current.ja.as_ref().map_or(main, |ja| {
            usnm_core::ja::analyzer(ja.fold).unwrap_or(Analyzer::LATEST)
        });
        Analyzers { main, ja }
    }

    /// A search request's parameters, parsed for this version: dates within
    /// its bounds, words folded as its indexes were.
    pub fn search_request(&self, raw: &RawParams) -> Result<SearchRequest, ParamError> {
        SearchRequest::from_raw(raw, self.bounds_for(raw.get("source")), self.analyzers())
    }

    /// The dates a search's `from` and `to` are clamped to (#229): the
    /// newspapers' bounds, the Congress series' for `source=congress`
    /// (1789 to 1994 in full, past the newspapers at both ends), and the
    /// span of both for `source=all`. An unknown `source` gets the
    /// newspapers' bounds and is refused when the request is parsed.
    pub fn bounds_for(&self, source: Option<&str>) -> (NaiveDate, NaiveDate) {
        let news = self.bounds();
        let Some(congress) = self.congress_bounds() else {
            return news;
        };
        match source {
            Some("congress") => congress,
            Some("all") => (news.0.min(congress.0), news.1.max(congress.1)),
            _ => news,
        }
    }

    /// The earliest and latest dates of the version's Congress series.
    pub fn congress_bounds(&self) -> Option<(NaiveDate, NaiveDate)> {
        let series = &self.current.congress.as_ref()?.series;
        let from = series.iter().map(|s| s.from).min()?;
        let to = series.iter().map(|s| s.to).max()?;
        Some((from, to))
    }

    /// Whether the version was built with American Stories' text at this
    /// API's version: only such a version has `text_as` (05 §5.5.4).
    pub fn has_american_stories(&self) -> bool {
        self.current.american_stories == Some(usnm_core::american_stories::VERSION)
    }

    /// The version's text layout (05 §5.5.7): [`TextLayout::Separate`]
    /// when `current.json` has none. A version with one this API doesn't
    /// know is never loaded.
    pub fn text_layout(&self) -> TextLayout {
        TextLayout::from_version(self.current.text_layout).unwrap_or_default()
    }

    /// Whether searches cover American Stories' text: the version has it and
    /// `USNM_AMERICAN_STORIES_SEARCH` doesn't switch it off. With one field
    /// for all the texts the setting can't: the text is searched whatever it
    /// says (05 §5.5.7).
    pub fn searches_american_stories(&self) -> bool {
        self.has_american_stories()
            && (self.american_stories_search || self.text_layout().searches_one_field())
    }

    /// Whether the setting leaves out the American Stories' text the version
    /// has. Searches then answer as if it had none, and their cache keys say
    /// so ([`Self::search_key`]). Never with one field for both texts.
    pub fn american_stories_switched_off(&self) -> bool {
        self.has_american_stories() && !self.searches_american_stories()
    }

    /// Whether `USNM_AMERICAN_STORIES_SEARCH=false` asks for something the
    /// version can't do: leave out American Stories' text it holds in one
    /// field with LoC's (05 §5.5.7).
    pub fn american_stories_setting_ignored(&self) -> bool {
        self.has_american_stories()
            && !self.american_stories_search
            && self.text_layout().searches_one_field()
    }

    /// The response caches' key (in process and, hashed, in Blob, 06 §6.5)
    /// for a search on `endpoint` for `query`, whose canonical parameters
    /// are `canonical`: `{index_version}|{endpoint}|{canonical}`, with
    /// [`AMERICAN_STORIES_OFF_KEY`] appended when American Stories' text is
    /// switched off and `query` searches the main indexes, so responses
    /// computed without it and with it never stand in for each other. A
    /// Japanese query searches the Japanese pages, which have no American
    /// Stories text, so its key never changes. With the setting on the key
    /// is the same as before the setting existed, and responses cached then
    /// still serve.
    pub fn search_key(&self, endpoint: &str, canonical: &str, query: &Node) -> String {
        let mut key = format!("{}|{endpoint}|{canonical}", self.version());
        if self.american_stories_switched_off() && !usnm_core::query::is_japanese(query) {
            key.push_str(AMERICAN_STORIES_OFF_KEY);
        }
        key
    }

    pub fn index_set(&self) -> IndexSet {
        // Phrases search `text_cg` when every index has it at a version this
        // API knows: the query's words are then folded with that version's
        // analyzer, as the pairs were (#168). A version without the pairs,
        // or with a newer one, keeps them in `text` (05 §5.5.3).
        let grams = self
            .current
            .common_grams
            .and_then(usnm_core::common_grams::analyzer)
            .is_some();
        let american = self.searches_american_stories();
        // Date-limited searches name their decades, so Quickwit skips the
        // other decades' splits, only on a version laid out with this API's
        // decades (05 §5.5.5): another version has no `decade` field, or
        // other buckets.
        let decades = (self.current.decades == Some(usnm_core::decade::VERSION)).then(|| {
            usnm_core::decade::of_date(self.current.bounds.from)
                ..=usnm_core::decade::of_date(self.current.bounds.to)
        });
        IndexSet::new(self.current.indexes.clone())
            .with_analyzer(self.analyzers().main)
            .with_common_grams(grams)
            .with_american_stories(american)
            .with_text_layout(self.text_layout())
            .with_decades(decades)
            .with_page_languages(self.page_language_sets.clone())
            .hiding(
                self.hidden
                    .iter()
                    .map(|h| (h.doc_id.clone(), h.batch.clone())),
            )
    }

    /// The Japanese pages' index set, when the version has one. On a
    /// version with page languages its pages carry the languages the
    /// page-language baselines count them in (05 §5.5.8), so `lang=` and
    /// the counts by language use them, as the baselines do.
    pub fn ja_index_set(&self) -> Option<IndexSet> {
        self.current.ja.as_ref().map(|j| {
            IndexSet::new(j.indexes.clone())
                .with_analyzer(self.analyzers().ja)
                .with_page_languages(self.page_language_sets.clone())
        })
    }

    /// The Congress index set (#229), when the version has one built with
    /// the main indexes' analyzer, with the series that date its searches,
    /// and `USNM_CONGRESS_SEARCH` leaves it on.
    pub fn congress_index_set(&self) -> Option<IndexSet> {
        let c = self.current.congress.as_ref()?;
        // Without series a Congress search has no dates of its own
        // ([`Self::congress_bounds`]) and would be clamped to the
        // newspapers': refused instead.
        if !self.congress_search
            || c.series.is_empty()
            || c.common_grams != self.current.common_grams
        {
            return None;
        }
        let grams = c
            .common_grams
            .and_then(usnm_core::common_grams::analyzer)
            .is_some();
        Some(
            IndexSet::new(c.indexes.clone())
                .with_analyzer(self.analyzers().main)
                .with_common_grams(grams),
        )
    }

    /// The indexes a request searches (#229): the newspapers' for
    /// `source=news` (main or Japanese by the query, [`Self::index_set_for`]),
    /// the Congress set for `source=congress`. Both at once (`source=all`)
    /// answers 422 until the API returns two result blocks.
    pub fn index_set_for_request(
        &self,
        req: &usnm_core::params::SearchRequest,
    ) -> Result<IndexSet, crate::error::ApiError> {
        use crate::error::ApiError::Unsupported;
        match req.source {
            Source::News => self
                .index_set_for(&req.query)
                .ok_or_else(crate::routes::no_japanese),
            Source::Congress if usnm_core::query::is_japanese(&req.query) => {
                Err(Unsupported("Japanese text search of Congress pages".into()))
            }
            Source::Congress => self
                .congress_index_set()
                .ok_or_else(|| Unsupported("Searching Congress pages".into())),
            Source::All => Err(Unsupported(
                "Searching newspapers and Congress together".into(),
            )),
        }
    }

    /// Refuse a request this version can't search before any cache is asked
    /// (#229): a Congress response cached while `USNM_CONGRESS_SEARCH` was on
    /// isn't served once it's off, and a refused search takes no flight,
    /// Blob read or search slot. A newspaper search passes without building
    /// anything; its index set is still chosen in the computation.
    pub fn check_source(&self, req: &SearchRequest) -> Result<(), crate::error::ApiError> {
        if req.source == Source::News {
            return Ok(());
        }
        self.index_set_for_request(req).map(|_| ())
    }

    /// The indexes a query searches: a query with a Japanese word searches
    /// the Japanese pages (#139), any other the main indexes. `None` for a
    /// Japanese query on a version without Japanese pages.
    pub fn index_set_for(&self, query: &usnm_core::query::Node) -> Option<IndexSet> {
        if usnm_core::query::is_japanese(query) {
            self.ja_index_set()
        } else {
            Some(self.index_set())
        }
    }

    pub fn bounds(&self) -> (NaiveDate, NaiveDate) {
        (self.current.bounds.from, self.current.bounds.to)
    }

    pub fn place(&self, id: &str) -> Option<&Place> {
        self.place_index.get(id).map(|&i| &self.places[i])
    }

    /// Whether a search on `source` can name the place `id`: a newspaper
    /// place, or the reserved Congress place, which isn't in the
    /// newspapers' catalog, when the search covers Congress pages (#229).
    pub fn knows_place(&self, id: &str, source: Source) -> bool {
        self.place(id).is_some() || (source.congress() && id == CONGRESS_PLACE)
    }

    /// Whether the baselines are exact under a language filter: always with
    /// none, otherwise only when the snapshot has them per language.
    pub fn has_baselines_for(&self, langs: &[String]) -> bool {
        langs.is_empty() || self.language_baselines.is_some() || self.uses_page_language()
    }

    /// Whether `lang=` means page language on this version (05 §5.5.8): its
    /// main indexes have them at this API's version, and its snapshot their
    /// baselines. Its Japanese index has them too, each page in the set the
    /// baselines count it in ([`Self::ja_index_set`]).
    pub fn uses_page_language(&self) -> bool {
        self.page_language_baselines.is_some()
    }

    /// Render page-language filters on `side` (`USNM_PAGE_LANGUAGE_FILTER`).
    pub fn set_page_language_filter(&mut self, side: PageLanguageSide) {
        if let Some(sets) = &self.page_language_sets {
            if sets.side() != side {
                self.page_language_sets = Some(Arc::new(sets.as_ref().clone().with_side(side)));
            }
        }
    }

    /// Pages in each language by page language (sets that have it), on a
    /// version with them.
    pub fn page_language_pages(&self) -> Option<BTreeMap<String, u64>> {
        let sets = self.page_language_sets.as_ref()?;
        let mut out: BTreeMap<String, u64> = BTreeMap::new();
        for (langs, pages) in sets.sets() {
            for l in langs {
                *out.entry(l.clone()).or_default() += pages;
            }
        }
        Some(out)
    }

    /// Pages published per bucket for one place: all of them, or only those of
    /// titles that list any of `langs`. Check [`Self::has_baselines_for`]
    /// first: without per-language counts a language filter gets zeros.
    pub fn place_baseline(&self, place_id: &str, spec: &BucketSpec, langs: &[String]) -> Vec<u64> {
        let mut out = vec![0u64; spec.len()];
        if langs.is_empty() {
            if let Some(series) = self.baselines.get(place_id) {
                add_series(&mut out, series, spec);
            }
        } else {
            for set in self.language_sets(langs) {
                if let Some(series) = set.baselines.get(place_id) {
                    add_series(&mut out, series, spec);
                }
            }
        }
        out
    }

    /// National pages published per bucket, restricted to `states` when
    /// non-empty and to titles that list any of `langs` when that is.
    pub fn national_baseline(
        &self,
        spec: &BucketSpec,
        states: &[String],
        langs: &[String],
    ) -> Vec<u64> {
        let mut out = vec![0u64; spec.len()];
        let in_scope = |id: &str| {
            states.is_empty() || self.place(id).is_some_and(|p| states.contains(&p.state))
        };
        if langs.is_empty() {
            for (_, series) in self.baselines.iter().filter(|(id, _)| in_scope(id)) {
                add_series(&mut out, series, spec);
            }
        } else {
            for set in self.language_sets(langs) {
                for (_, series) in set.baselines.iter().filter(|(id, _)| in_scope(id)) {
                    add_series(&mut out, series, spec);
                }
            }
        }
        out
    }

    /// The sets of languages that share one of `langs`, by page language on
    /// a version with them (05 §5.5.8) and by title language otherwise; each
    /// page is in one set, so summing them counts every matching page once.
    fn language_sets<'a>(&'a self, langs: &'a [String]) -> impl Iterator<Item = &'a LanguageSet> {
        let sets = if self.uses_page_language() {
            &self.page_language_baselines
        } else {
            &self.language_baselines
        };
        sets.iter()
            .flatten()
            .filter(move |set| set.languages.iter().any(|l| langs.contains(l)))
    }
}

/// Each set of page languages with its pages, every place and day summed,
/// and the pages with no language (`page_language_set` `none`): the
/// baselines leave that set out, as no filter matches it, but the
/// complement side names it, so its pages count on that side. They are the
/// version's pages (`total`, the sum of `baselines.json`) less every set's.
fn page_language_sets(sets: &[LanguageSet], total: u64) -> PageLanguageSets {
    let mut out: Vec<(Vec<String>, u64)> = sets
        .iter()
        .map(|s| {
            let pages = s
                .baselines
                .values()
                .flatten()
                .map(|&(_, n)| u64::from(n))
                .sum();
            (s.languages.clone(), pages)
        })
        .collect();
    let counted: u64 = out.iter().map(|(_, n)| n).sum();
    let none = total.saturating_sub(counted);
    if none > 0 {
        out.push((Vec::new(), none));
    }
    PageLanguageSets::new(out)
}

/// Add a place's sorted `(day, pages)` series that fall inside `spec` to `out`.
fn add_series(out: &mut [u64], series: &[(u32, u32)], spec: &BucketSpec) {
    let (from, to) = (day_number(spec.from), day_number(spec.to));
    let start = series.partition_point(|(d, _)| *d < from);
    for &(day, pages) in series[start..].iter().take_while(|(d, _)| *d <= to) {
        out[spec.index_of_day(day)] += u64::from(pages);
    }
}

/// Read only the version pointer. Its ids become object paths and cache
/// prefixes, so each must be a single safe path segment.
pub async fn read_current(store: &dyn ObjectStore) -> Result<Current, String> {
    let current: Current = parse("current.json", &fetch(store, "current.json").await?)?;
    let ja = current.ja.iter().flat_map(|j| &j.indexes);
    let congress = current.congress.iter().flat_map(|c| &c.indexes);
    for id in [&current.index_version, &current.reference]
        .into_iter()
        .chain(&current.indexes)
        .chain(ja)
        .chain(congress)
    {
        if !is_safe_segment(id) {
            return Err(format!("current.json: `{id}` is not a valid id"));
        }
    }
    if current.indexes.is_empty() {
        return Err("current.json lists no indexes".into());
    }
    if current.ja.as_ref().is_some_and(|j| j.indexes.is_empty()) {
        return Err("current.json names a Japanese index set with no indexes".into());
    }
    if let Some(c) = &current.congress {
        if c.indexes.is_empty() {
            return Err("current.json names a Congress index set with no indexes".into());
        }
        if let Some(s) = c
            .series
            .iter()
            .find(|s| !usnm_core::params::CONGRESS_SERIES.contains(&s.series.as_str()))
        {
            return Err(format!(
                "current.json: unknown Congress series `{}`",
                s.series
            ));
        }
        // Requests clamp their dates to these spans, which needs from ≤ to.
        if let Some(s) = c.series.iter().find(|s| s.from > s.to) {
            return Err(format!(
                "current.json: Congress series `{}` ends before it starts",
                s.series
            ));
        }
    }
    Ok(current)
}

/// `{dir}/{entry.path}`, checked against its manifest entry.
async fn fetch_checked(
    store: &dyn ObjectStore,
    dir: &str,
    entry: &ManifestFile,
) -> Result<(String, Vec<u8>), String> {
    let path = format!("{dir}/{}", entry.path);
    let bytes = fetch(store, &path).await?;
    let digest = hex(&Sha256::digest(&bytes));
    if bytes.len() as u64 != entry.bytes || !digest.eq_ignore_ascii_case(&entry.sha256) {
        return Err(format!("{path} does not match its manifest entry"));
    }
    Ok((path, bytes))
}

async fn fetch(store: &dyn ObjectStore, path: &str) -> Result<Vec<u8>, String> {
    store
        .get(path)
        .await
        .map_err(|e| e.to_string())?
        .ok_or_else(|| format!("{path} not found in {store:?}"))
}

fn parse<T: for<'de> Deserialize<'de>>(path: &str, bytes: &[u8]) -> Result<T, String> {
    serde_json::from_slice(bytes).map_err(|e| format!("{path}: {e}"))
}

#[cfg(test)]
mod tests {
    use super::*;
    use usnm_search::LanguageMatch;

    fn set(langs: &[&str], pages: u32) -> LanguageSet {
        LanguageSet {
            languages: langs.iter().map(|l| (*l).to_owned()).collect(),
            baselines: [("P1".to_owned(), vec![(70_000, pages)])].into(),
        }
    }

    /// Pages with no language aren't in the page-language baselines, but
    /// the complement side holds them: they come from the total, so the
    /// side is chosen on every page.
    #[test]
    fn pages_with_no_language_count_on_the_complement_side() {
        let sets = [set(&["eng"], 60), set(&["ger"], 10)];
        let eng = vec!["eng".to_owned()];
        // Without them English is the larger side, and the complement is rendered.
        assert!(matches!(
            page_language_sets(&sets, 70).matching(&eng),
            LanguageMatch::NotPageSets(_)
        ));
        // 55 pages with no language make the complement (65) the larger side.
        let s = page_language_sets(&sets, 125);
        assert!(s.sets().contains(&(Vec::new(), 55)), "{:?}", s.sets());
        assert_eq!(s.matching(&eng), LanguageMatch::Page(eng.clone()));
        assert_eq!(s.pages_in("eng"), 60);
        // Never fewer than none.
        assert!(!page_language_sets(&sets, 50)
            .sets()
            .iter()
            .any(|(l, _)| l.is_empty()));
    }

    use crate::error::ApiError;

    fn date(y: i32, m: u32, d: u32) -> NaiveDate {
        NaiveDate::from_ymd_opt(y, m, d).unwrap()
    }

    /// A version with the newspapers' bounds 1836-1963 and one main index,
    /// from `current.json` text with `extra` keys merged in.
    fn refdata(extra: serde_json::Value) -> RefData {
        let mut current = serde_json::json!({
            "index_version": "pages-v7",
            "indexes": ["main-1"],
            "reference": "ref-1",
            "bounds": {"from": "1836-01-01", "to": "1963-12-31"},
            "published_at": "2026-01-01T00:00:00Z",
        });
        current
            .as_object_mut()
            .unwrap()
            .extend(extra.as_object().unwrap().clone());
        let current: Current = serde_json::from_value(current).unwrap();
        let raw = [
            ("places.json".to_owned(), b"[]".to_vec()),
            ("titles.json".to_owned(), b"[]".to_vec()),
            ("baselines.json".to_owned(), b"{}".to_vec()),
        ];
        RefData::build(current, &raw).unwrap()
    }

    fn congress(series: &[(&str, NaiveDate, NaiveDate)]) -> serde_json::Value {
        serde_json::json!({"congress": {
            "indexes": ["congress-1"],
            "series": series
                .iter()
                .map(|(s, from, to)| serde_json::json!({
                    "series": s, "pages": 10, "from": from, "to": to,
                }))
                .collect::<Vec<_>>(),
        }})
    }

    fn request(rd: &RefData, query: &str) -> SearchRequest {
        rd.search_request(&RawParams::parse(query).unwrap())
            .unwrap()
    }

    fn unsupported(r: Result<IndexSet, ApiError>) -> String {
        match r {
            Err(ApiError::Unsupported(what)) => what,
            other => panic!("expected Unsupported, got {other:?}"),
        }
    }

    #[test]
    fn bounds_without_a_congress_series_are_the_newspapers_for_any_source() {
        let rd = refdata(serde_json::json!({}));
        let news = (date(1836, 1, 1), date(1963, 12, 31));
        for source in [
            None,
            Some("news"),
            Some("congress"),
            Some("all"),
            Some("bogus"),
        ] {
            assert_eq!(rd.bounds_for(source), news, "{source:?}");
        }
    }

    #[test]
    fn bounds_follow_the_source_when_the_version_has_congress_pages() {
        let rd = refdata(congress(&[
            ("globe", date(1833, 12, 2), date(1873, 3, 3)),
            ("serialset", date(1789, 3, 4), date(1994, 12, 31)),
        ]));
        let news = (date(1836, 1, 1), date(1963, 12, 31));
        let congress = (date(1789, 3, 4), date(1994, 12, 31));
        assert_eq!(rd.bounds_for(Some("congress")), congress);
        assert_eq!(rd.bounds_for(Some("all")), congress);
        for source in [None, Some("news"), Some("bogus")] {
            assert_eq!(rd.bounds_for(source), news, "{source:?}");
        }
    }

    #[test]
    fn all_spans_both_series_even_when_each_reaches_past_the_other_on_one_side() {
        let rd = refdata(congress(&[("globe", date(1850, 1, 1), date(1999, 1, 1))]));
        assert_eq!(
            rd.bounds_for(Some("all")),
            (date(1836, 1, 1), date(1999, 1, 1))
        );
    }

    #[test]
    fn congress_bounds_come_from_the_earliest_and_latest_series_dates() {
        let rd = refdata(congress(&[
            ("annals", date(1789, 3, 4), date(1824, 5, 27)),
            ("register", date(1824, 12, 6), date(1837, 10, 16)),
        ]));
        assert_eq!(
            rd.congress_bounds(),
            Some((date(1789, 3, 4), date(1837, 10, 16)))
        );
    }

    #[test]
    fn a_congress_set_with_no_series_has_no_bounds() {
        let rd = refdata(congress(&[]));
        assert_eq!(rd.congress_bounds(), None);
        assert_eq!(
            rd.bounds_for(Some("congress")),
            (date(1836, 1, 1), date(1963, 12, 31))
        );
    }

    fn key(rd: &RefData, query: &str) -> String {
        rd.search_key("hits", "q=x", &usnm_core::query::parse(query).unwrap())
    }

    #[test]
    fn a_search_key_is_version_endpoint_and_canonical_query() {
        let rd = refdata(serde_json::json!({}));
        assert_eq!(key(&rd, "x"), "pages-v7|hits|q=x");
    }

    fn with_american_stories(search: bool, layout: Option<u32>) -> RefData {
        let mut extra = serde_json::json!({
            "american_stories": usnm_core::american_stories::VERSION,
        });
        if let Some(layout) = layout {
            extra["text_layout"] = layout.into();
            extra["common_grams"] = usnm_core::common_grams::VERSION.into();
        }
        let mut rd = refdata(extra);
        rd.american_stories_search = search;
        rd
    }

    #[test]
    fn switching_american_stories_off_changes_the_key_of_a_main_index_search() {
        let off = with_american_stories(false, None);
        let on = with_american_stories(true, None);
        assert_eq!(
            key(&off, "x"),
            format!("pages-v7|hits|q=x{AMERICAN_STORIES_OFF_KEY}")
        );
        // On, the key is what it was before the setting existed.
        assert_eq!(key(&on, "x"), "pages-v7|hits|q=x");
    }

    #[test]
    fn a_japanese_query_keeps_its_key_whatever_the_setting() {
        let off = with_american_stories(false, None);
        assert_eq!(key(&off, "真珠湾"), "pages-v7|hits|q=x");
    }

    #[test]
    fn a_version_without_american_stories_text_keeps_its_key_when_the_setting_is_off() {
        let mut rd = refdata(serde_json::json!({}));
        rd.american_stories_search = false;
        assert_eq!(key(&rd, "x"), "pages-v7|hits|q=x");
    }

    #[test]
    fn with_one_text_field_the_setting_cannot_change_the_key() {
        let rd = with_american_stories(false, Some(TextLayout::Single.version()));
        assert!(rd.american_stories_setting_ignored());
        assert_eq!(key(&rd, "x"), "pages-v7|hits|q=x");
    }

    #[test]
    fn a_news_search_uses_the_main_indexes() {
        let rd = refdata(serde_json::json!({}));
        let set = rd.index_set_for_request(&request(&rd, "q=gold")).unwrap();
        assert_eq!(set.ids(), ["main-1"]);
    }

    #[test]
    fn a_japanese_news_search_uses_the_japanese_indexes() {
        let rd = refdata(
            serde_json::json!({"ja": {"indexes": ["ja-1"], "fold": usnm_core::ja::FOLD_VERSION}}),
        );
        let set = rd
            .index_set_for_request(&request(&rd, "q=%E7%9C%9F%E7%8F%A0%E6%B9%BE"))
            .unwrap();
        assert_eq!(set.ids(), ["ja-1"]);
    }

    #[test]
    fn a_japanese_news_search_without_japanese_pages_is_unsupported() {
        let rd = refdata(serde_json::json!({}));
        let what =
            unsupported(rd.index_set_for_request(&request(&rd, "q=%E7%9C%9F%E7%8F%A0%E6%B9%BE")));
        assert_eq!(
            what,
            "Japanese text search on a version without Japanese pages"
        );
    }

    #[test]
    fn a_congress_search_uses_the_congress_indexes() {
        let rd = refdata(congress(&[("globe", date(1833, 12, 2), date(1873, 3, 3))]));
        let set = rd
            .index_set_for_request(&request(&rd, "q=gold&source=congress"))
            .unwrap();
        assert_eq!(set.ids(), ["congress-1"]);
    }

    #[test]
    fn a_japanese_congress_search_is_unsupported_even_with_congress_pages() {
        let rd = refdata(congress(&[("globe", date(1833, 12, 2), date(1873, 3, 3))]));
        let what = unsupported(rd.index_set_for_request(&request(
            &rd,
            "q=%E7%9C%9F%E7%8F%A0%E6%B9%BE&source=congress",
        )));
        assert_eq!(what, "Japanese text search of Congress pages");
    }

    #[test]
    fn a_congress_search_is_unsupported_without_a_usable_congress_set() {
        let no_set = refdata(serde_json::json!({}));
        let no_series = refdata(congress(&[]));
        let mut switched_off = refdata(congress(&[("globe", date(1833, 12, 2), date(1873, 3, 3))]));
        switched_off.congress_search = false;
        let mut other_grams = refdata(congress(&[("globe", date(1833, 12, 2), date(1873, 3, 3))]));
        other_grams.current.common_grams = Some(usnm_core::common_grams::VERSION);
        for rd in [&no_set, &no_series, &switched_off, &other_grams] {
            let what =
                unsupported(rd.index_set_for_request(&request(rd, "q=gold&source=congress")));
            assert_eq!(what, "Searching Congress pages");
        }
    }

    #[test]
    fn a_search_of_both_corpora_is_unsupported() {
        let rd = refdata(congress(&[("globe", date(1833, 12, 2), date(1873, 3, 3))]));
        let what = unsupported(rd.index_set_for_request(&request(&rd, "q=gold&source=all")));
        assert_eq!(what, "Searching newspapers and Congress together");
    }
}
