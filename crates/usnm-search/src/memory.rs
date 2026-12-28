//! Brute-force in-memory backend. It evaluates the AST exactly against
//! tokenized text, so it doubles as the oracle for engine count checks
//! (05 §5.8) and as the backend for local development on the fixture corpus.

use std::collections::{BTreeMap, HashMap};

use async_trait::async_trait;
use usnm_core::ocr_variants;
use usnm_core::params::Filters;
use usnm_core::query::{wildcard_matches, Node, Term};
use usnm_core::text::{fold, index_tokens, tokenize, Analyzer, MAX_TOKEN_CHARS, USNM_TEXT};
use usnm_core::text_layout::TextLayout;
use usnm_core::time::BucketSpec;

use crate::snippet::{matched_in, opening_snippet, page_snippets, OwnText};

mod phrase;
use crate::{
    browse_order, ja_snippets, rank, BrowseKey, Capabilities, CubeCell, Hit, HitSort, HitsPage,
    HitsQuery, IndexSet, KeyCount, PageDoc, PlaceSummary, SearchBackend, SearchError, Summary,
};
pub use phrase::Scoring;

/// One position of an indexed text: the word there, or none where the
/// engine drops a word but still counts its position, so no term matches it
/// and no phrase matches across it.
pub trait Position {
    fn word(&self) -> Option<&str>;
}

impl Position for String {
    fn word(&self) -> Option<&str> {
        Some(self)
    }
}

impl Position for Option<String> {
    fn word(&self) -> Option<&str> {
        self.as_deref()
    }
}

/// One text of a page as the main index's fields hold it, for each layout
/// (05 §5.5.7).
struct Words {
    /// As Quickwit's `usnm_text` indexes `text` and `text_as` (layout 1):
    /// a word of 255 bytes or more dropped, a shorter one kept however
    /// long ([`index_tokens`], #286).
    separate: Vec<Option<String>>,
    /// As the release writes `text_all` (every later layout,
    /// `usnm_core::text_layout::index_texts`), where that differs: words
    /// over [`MAX_TOKEN_CHARS`] dropped too, keeping their positions.
    single: Option<Vec<Option<String>>>,
}

impl Words {
    fn new(separate: Vec<Option<String>>) -> Self {
        let long = |w: &Option<String>| {
            w.as_ref()
                .is_some_and(|w| w.chars().count() > MAX_TOKEN_CHARS)
        };
        let single = separate.iter().any(long).then(|| {
            separate
                .iter()
                .map(|w| if long(w) { None } else { w.clone() })
                .collect()
        });
        Self { separate, single }
    }

    fn get(&self, layout: TextLayout) -> &[Option<String>] {
        if layout.searches_one_field() {
            self.single.as_deref().unwrap_or(&self.separate)
        } else {
            &self.separate
        }
    }
}

struct Indexed {
    doc: PageDoc,
    /// The page's words as Quickwit indexes them: `usnm_text`'s tokens of
    /// `text`, whatever analyzer version built the index (#168), with the
    /// positions of the ones it drops, or a Japanese page's tokens as
    /// written (`whitespace`).
    tokens: Words,
    /// American Stories' text's tokens (05 §5.5.4), when the page has it.
    as_tokens: Option<Words>,
    /// LoC's original text's tokens (#925), when the page has it. Searched
    /// only on a layout that keeps it.
    loc_tokens: Option<Words>,
    /// The page's tokens with their long-s misreads corrected (#2400), when
    /// it has any. Searched only on [`TextLayout::SingleWithLongS`].
    long_s_tokens: Option<Words>,
}

impl Indexed {
    /// The token streams a search of `indexes` reads, as its layout has
    /// them: the page's text, American Stories' when the index set searches
    /// it, LoC's original text when the layout keeps it, and the words with
    /// their long-s misreads corrected when it has those.
    fn texts(&self, indexes: &IndexSet) -> Vec<&[Option<String>]> {
        let layout = indexes.text_layout();
        let mut out = vec![self.tokens.get(layout)];
        if indexes.american_stories() {
            out.extend(self.as_tokens.as_ref().map(|t| t.get(layout)));
        }
        if layout.keeps_loc_original() {
            out.extend(self.loc_tokens.as_ref().map(|t| t.get(layout)));
        }
        if layout.keeps_long_s() {
            out.extend(self.long_s_tokens.as_ref().map(|t| t.get(layout)));
        }
        out
    }

    /// The query as the engine reads it on this page: analyzed again by
    /// `usnm_text` ([`as_analyzed`]) on a main-index page, as it is on a
    /// Japanese page, whose `whitespace` tokenizer keeps each term whole.
    fn reads<'q>(&self, query: &'q Node, analyzed: &'q Node) -> &'q Node {
        if self.doc.printed.is_some() {
            query
        } else {
            analyzed
        }
    }
}

/// `query` as Quickwit reads it on `text` and `text_as`, whose `usnm_text`
/// analyzer analyzes a query's words again: an exact term or a phrase's
/// words become the words the analyzer makes of them. A term the API folded
/// into several words (`1⁄2` with `Analyzer::V1`, #168) is then the phrase
/// of them ("1 2"), and one the analyzer drops matches nothing. For a query
/// parsed with the latest analyzer this changes nothing.
///
/// A word `Analyzer::V1` folded into words with spaces between them (`ﷺ`)
/// stays whole: a phrase requires it through the pairs, where it is the
/// page's one character, folded and run together ([`word_matches`]).
pub fn as_analyzed(query: &Node) -> Node {
    let words = |t: &str| {
        if t.contains(char::is_whitespace) {
            vec![t.to_owned()]
        } else {
            tokenize(t, USNM_TEXT)
        }
    };
    match query {
        Node::Term(t) if t.is_exact() => {
            let w = words(&t.text);
            if w.len() == 1 && w[0] == t.text {
                query.clone()
            } else {
                Node::Phrase { terms: w, slop: 0 }
            }
        }
        Node::Term(_) => query.clone(),
        Node::Phrase { terms, slop } => Node::Phrase {
            terms: terms.iter().flat_map(|t| words(t)).collect(),
            slop: *slop,
        },
        Node::And(c) => Node::And(c.iter().map(as_analyzed).collect()),
        Node::Or(c) => Node::Or(c.iter().map(as_analyzed).collect()),
        Node::AtLeast { min, of } => Node::AtLeast {
            min: *min,
            of: of.iter().map(as_analyzed).collect(),
        },
        Node::Not(n) => Node::Not(Box::new(as_analyzed(n))),
    }
}

/// Documents grouped by index id, so explicit index sets behave like the real engine.
#[derive(Default)]
pub struct MemoryBackend {
    indexes: HashMap<String, Vec<Indexed>>,
}

impl MemoryBackend {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn add_index(&mut self, index_id: &str, docs: impl IntoIterator<Item = PageDoc>) {
        let entry = self.indexes.entry(index_id.to_owned()).or_default();
        entry.extend(docs.into_iter().map(|doc| {
            Indexed {
                // A Japanese page's text is already its tokens (Quickwit's
                // `whitespace` tokenizer, pages-ja-index.yaml); folding them again
                // would strip dakuten (が → か).
                tokens: Words::new(if doc.printed.is_some() {
                    doc.text
                        .split_whitespace()
                        .map(|w| Some(w.to_owned()))
                        .collect()
                } else {
                    index_tokens(&doc.text, USNM_TEXT)
                }),
                as_tokens: doc
                    .text_as
                    .as_deref()
                    .map(|t| Words::new(index_tokens(t, USNM_TEXT))),
                loc_tokens: doc
                    .text_loc
                    .as_deref()
                    .map(|t| Words::new(index_tokens(t, USNM_TEXT))),
                long_s_tokens: doc
                    .text_long_s
                    .as_deref()
                    .map(|t| Words::new(index_tokens(t, USNM_TEXT))),
                doc,
            }
        }));
    }

    /// The pages `query` matches, as the engine finds them with `scoring`
    /// (a NEAR search of three or more words differs, [`Scoring`]).
    fn matching<'a>(
        &'a self,
        indexes: &'a IndexSet,
        query: &'a Node,
        filters: &'a Filters,
        scoring: Scoring,
    ) -> Result<impl Iterator<Item = &'a Indexed> + 'a, SearchError> {
        let analyzed = as_analyzed(query);
        Ok(self
            .selected(indexes, filters)?
            .filter(move |d| eval_scored(d.reads(query, &analyzed), &d.texts(indexes), scoring)))
    }

    /// The pages `filters` select, whatever their text, less the copies
    /// `indexes` hides.
    fn selected<'a>(
        &'a self,
        indexes: &'a IndexSet,
        filters: &'a Filters,
    ) -> Result<impl Iterator<Item = &'a Indexed> + 'a, SearchError> {
        let mut selected = Vec::new();
        for id in indexes.ids() {
            let docs = self
                .indexes
                .get(id)
                .ok_or_else(|| SearchError::Backend(format!("index `{id}` not found")))?;
            selected.push(docs);
        }
        let (from, to) = (filters.from_day(), filters.to_day());
        let language = indexes.language_match(&filters.langs);
        Ok(selected.into_iter().flatten().filter(move |d| {
            let doc = &d.doc;
            doc.day >= from
                && doc.day <= to
                && (filters.states.is_empty() || filters.states.contains(&doc.state))
                && (filters.lccns.is_empty() || filters.lccns.contains(&doc.lccn))
                && language.as_ref().is_none_or(|m| {
                    m.matches(
                        &doc.language,
                        &doc.page_language,
                        doc.page_language_set.as_deref(),
                    )
                })
                && (!filters.front_only || doc.front_page)
                && (filters.series.is_empty()
                    || doc
                        .congress
                        .series
                        .as_ref()
                        .is_some_and(|s| filters.series.contains(s)))
                && !indexes.hides(&doc.doc_id, &doc.batch)
        }))
    }
}

/// `docs` in `sort` order by date: by day, then `sort_key` (title,
/// edition, page) and doc id, reversed for newest first. A `Relevant`
/// order puts more `mentions` first and ties in date order.
fn sort_hits(docs: &mut [(usize, &PageDoc)], sort: HitSort) {
    docs.sort_by(|(ma, a), (mb, b)| {
        let order = (a.day, a.sort_key, &a.doc_id).cmp(&(b.day, b.sort_key, &b.doc_id));
        match sort {
            HitSort::Oldest => order,
            HitSort::Newest => order.reverse(),
            HitSort::Relevant => mb.cmp(ma).then(order),
        }
    });
}

/// The days `docs` appeared on, when `page` asks (#127).
fn days_of(docs: &[(usize, &PageDoc)], page: &HitsQuery) -> Option<u64> {
    page.days.then(|| {
        docs.iter()
            .map(|(_, d)| d.day)
            .collect::<std::collections::BTreeSet<_>>()
            .len() as u64
    })
}

/// A hit for `d` with these snippets.
fn hit(
    d: &PageDoc,
    snippets: Vec<String>,
    snippet_source: Option<&'static str>,
    matched_in: Option<Vec<&'static str>>,
) -> Hit {
    Hit {
        doc_id: d.doc_id.clone(),
        day: d.day,
        sort_key: d.sort_key,
        batch: d.batch.clone(),
        lccn: d.lccn.clone(),
        place_id: d.place_id.clone(),
        edition: d.edition,
        seq: d.seq,
        front_page: d.front_page,
        snippets,
        snippet_source,
        matched_in,
        ocr_source: d.ocr_source.clone(),
        ocr_engine: d.ocr_engine.clone(),
        congress: d.congress.clone(),
    }
}

#[async_trait]
impl SearchBackend for MemoryBackend {
    fn capabilities(&self) -> Capabilities {
        Capabilities {
            fuzzy: true,
            max_slop: usnm_core::query::MAX_SLOP,
            nested_aggregations: true,
        }
    }

    async fn summary(
        &self,
        indexes: &IndexSet,
        query: &Node,
        filters: &Filters,
        spec: &BucketSpec,
    ) -> Result<Summary, SearchError> {
        let mut series = vec![0u64; spec.len()];
        let mut places: BTreeMap<&str, (u64, u32, u32)> = BTreeMap::new();
        let mut total = 0;
        let mut span: Option<(u32, u32)> = None;
        let mut days = std::collections::BTreeSet::new();
        let mut papers: BTreeMap<&str, u64> = BTreeMap::new();
        let mut languages: BTreeMap<&str, u64> = BTreeMap::new();
        let by_page = indexes.page_languages().is_some();
        for d in self.matching(indexes, query, filters, Scoring::Off)? {
            let day = d.doc.day;
            total += 1;
            days.insert(day);
            *papers.entry(&d.doc.lccn).or_default() += 1;
            let langs = if by_page {
                &d.doc.page_language
            } else {
                &d.doc.language
            };
            for l in langs {
                *languages.entry(l).or_default() += 1;
            }
            series[spec.index_of_day(day)] += 1;
            let e = places.entry(&d.doc.place_id).or_insert((0, u32::MAX, 0));
            e.0 += 1;
            e.1 = e.1.min(day);
            e.2 = e.2.max(day);
            span = Some(span.map_or((day, day), |(lo, hi)| (lo.min(day), hi.max(day))));
        }
        Ok(Summary {
            total_hits: total,
            first_day: span.map(|s| s.0),
            last_day: span.map(|s| s.1),
            series,
            places: places
                .into_iter()
                .map(|(id, (hits, first_day, last_day))| PlaceSummary {
                    place_id: id.to_owned(),
                    hits,
                    first_day,
                    last_day,
                })
                .collect(),
            papers: counts(papers),
            languages: counts(languages),
            days: days.len() as u64,
        })
    }

    async fn summary_with_cube(
        &self,
        indexes: &IndexSet,
        query: &Node,
        filters: &Filters,
        spec: &BucketSpec,
    ) -> Result<Option<(Summary, Vec<CubeCell>)>, SearchError> {
        let shards: Vec<u8> = (0..usnm_core::cube::PLACE_SHARDS).collect();
        let summary = self.summary(indexes, query, filters, spec).await?;
        let cells = self.cube(indexes, query, filters, spec, &shards).await?;
        Ok(Some((summary, cells)))
    }

    async fn cube(
        &self,
        indexes: &IndexSet,
        query: &Node,
        filters: &Filters,
        spec: &BucketSpec,
        shards: &[u8],
    ) -> Result<Vec<CubeCell>, SearchError> {
        Ok(cells(
            self.matching(indexes, query, filters, Scoring::Off)?
                .filter(|d| shards.contains(&d.doc.place_shard)),
            spec,
        ))
    }

    async fn place_cube(
        &self,
        indexes: &IndexSet,
        query: &Node,
        filters: &Filters,
        spec: &BucketSpec,
        places: &[String],
    ) -> Result<Vec<CubeCell>, SearchError> {
        Ok(cells(
            self.matching(indexes, query, filters, Scoring::Off)?
                .filter(|d| places.contains(&d.doc.place_id)),
            spec,
        ))
    }

    async fn hits(
        &self,
        indexes: &IndexSet,
        query: &Node,
        filters: &Filters,
        page: &HitsQuery,
    ) -> Result<HitsPage, SearchError> {
        let analyzed = as_analyzed(query);
        // Quickwit scores the search only to sort by relevance (`_score`),
        // and then finds the pages, and counts them, as it scores them.
        let scoring = match page.sort {
            HitSort::Relevant => Scoring::On,
            HitSort::Oldest | HitSort::Newest => Scoring::Off,
        };
        let mut docs: Vec<(usize, &PageDoc)> = self
            .matching(indexes, query, filters, scoring)?
            .filter(|d| page.place_id.as_ref().is_none_or(|p| &d.doc.place_id == p))
            .filter(|d| page.lccn.as_ref().is_none_or(|l| &d.doc.lccn == l))
            .map(|d| {
                let mentions: usize = d
                    .texts(indexes)
                    .into_iter()
                    .map(|t| mentions(d.reads(query, &analyzed), t))
                    .sum();
                (mentions, &d.doc)
            })
            .collect();
        sort_hits(&mut docs, page.sort);
        let days = days_of(&docs, page);
        Ok(HitsPage {
            total: docs.len() as u64,
            days,
            hits: docs
                .into_iter()
                .skip(page.offset)
                .take(page.limit)
                .map(|(_, d)| {
                    let own = OwnText {
                        text: &d.text,
                        long_s: d.text_long_s.as_deref(),
                    };
                    let (snippets, snippet_source) = match &d.printed {
                        Some(printed) => (
                            ja_snippets(printed, query, indexes.analyzer(), page.snippet_length),
                            None,
                        ),
                        None => page_snippets(
                            own,
                            d.text_as.as_deref(),
                            d.text_loc.as_deref(),
                            query,
                            indexes.american_stories(),
                            indexes.text_layout(),
                            page.snippet_length,
                        ),
                    };
                    let matched_in =
                        (indexes.reports_matched_in() && d.printed.is_none()).then(|| {
                            matched_in(
                                own,
                                d.text_as.as_deref(),
                                d.text_loc.as_deref(),
                                query,
                                indexes.text_layout(),
                            )
                        });
                    hit(d, snippets, snippet_source, matched_in)
                })
                .collect(),
        })
    }

    async fn browse(
        &self,
        indexes: &IndexSet,
        filters: &Filters,
        page: &HitsQuery,
        after: Option<BrowseKey>,
    ) -> Result<HitsPage, SearchError> {
        browse_order(page.sort)?;
        let mut docs: Vec<(usize, &PageDoc)> = self
            .selected(indexes, filters)?
            .filter(|d| page.place_id.as_ref().is_none_or(|p| &d.doc.place_id == p))
            .filter(|d| page.lccn.as_ref().is_none_or(|l| &d.doc.lccn == l))
            .filter(|d| {
                after.is_none_or(|a| {
                    a.precedes(
                        BrowseKey {
                            day: d.doc.day,
                            sort_key: d.doc.sort_key,
                        },
                        page.sort,
                    )
                })
            })
            .map(|d| (0, &d.doc))
            .collect();
        sort_hits(&mut docs, page.sort);
        let days = days_of(&docs, page);
        Ok(HitsPage {
            total: docs.len() as u64,
            days,
            hits: docs
                .into_iter()
                .skip(page.offset)
                .take(page.limit)
                .map(|(_, d)| {
                    let text = d.printed.as_deref().unwrap_or(&d.text);
                    hit(d, opening_snippet(text), None, None)
                })
                .collect(),
        })
    }

    async fn american_stories_only(
        &self,
        indexes: &IndexSet,
        query: &Node,
        filters: &Filters,
    ) -> Result<u64, SearchError> {
        // As the engine: one field for all the texts can't be searched for
        // LoC's alone (05 §5.5.7).
        if indexes.text_layout().searches_one_field() {
            return Err(SearchError::Unsupported(
                "counting the pages only American Stories' text matches, on these indexes".into(),
            ));
        }
        let both = indexes.clone().with_american_stories(true);
        let analyzed = as_analyzed(query);
        let only = self
            .matching(&both, query, filters, Scoring::Off)?
            .filter(|d| {
                let q = d.reads(query, &analyzed);
                let layout = TextLayout::Separate;
                !eval(q, d.tokens.get(layout))
                    && d.as_tokens.as_ref().is_some_and(|t| eval(q, t.get(layout)))
            })
            .count();
        Ok(only as u64)
    }

    async fn health(&self) -> Result<(), SearchError> {
        Ok(())
    }
}

/// Matching pages per place and bucket, by place then bucket.
fn cells<'a>(docs: impl Iterator<Item = &'a Indexed>, spec: &BucketSpec) -> Vec<CubeCell> {
    let mut cells: BTreeMap<(&str, u32), u32> = BTreeMap::new();
    for d in docs {
        *cells
            .entry((&d.doc.place_id, spec.index_of_day(d.doc.day) as u32))
            .or_default() += 1;
    }
    cells
        .into_iter()
        .map(|((place, bucket), hits)| CubeCell {
            place_id: place.to_owned(),
            bucket,
            hits,
        })
        .collect()
}

/// Evaluate the AST against a document's token stream: its words, or its
/// positions ([`Position`]) where the engine drops some words.
pub fn eval<T: Position>(node: &Node, tokens: &[T]) -> bool {
    eval_texts(node, &[tokens])
}

/// Evaluate the AST against a document's texts (05 §5.5.4): a term or
/// phrase matches when it matches in any one of them (a phrase within one
/// text), and the operators combine those as usual, so `NOT x` excludes a
/// page with `x` in any text. Unscored, as the engine counts pages.
pub fn eval_texts<T: Position>(node: &Node, texts: &[&[T]]) -> bool {
    eval_scored(node, texts, Scoring::Off)
}

/// [`eval_texts`] as the engine runs it with `scoring`, which decides how a
/// NEAR search of three or more words matches (05 §5.6). A term or exact
/// phrase with a fraction joined to a number (`61½`) also matches where the
/// text has it with a slash (`611/2`), as the engine is sent the phrases
/// `OR`ed with the glyph (#1067).
pub fn eval_scored<T: Position>(node: &Node, texts: &[&[T]], scoring: Scoring) -> bool {
    match node {
        Node::Term(t) => {
            texts
                .iter()
                .any(|tokens| tokens.iter().any(|tok| term_at(t, tok)))
                || slash_matches(node, texts, scoring)
        }
        Node::Phrase { terms, slop } => {
            texts
                .iter()
                .any(|tokens| phrase_count(terms, *slop, tokens, scoring) > 0)
                || slash_matches(node, texts, scoring)
        }
        Node::And(c) => c.iter().all(|n| eval_scored(n, texts, scoring)),
        Node::Or(c) => c.iter().any(|n| eval_scored(n, texts, scoring)),
        // Each item may match in a different text, as in the engine's
        // `OR` of `AND`s (`quickwit::render`).
        Node::AtLeast { min, of } => {
            of.iter().filter(|n| eval_scored(n, texts, scoring)).count() >= usize::from(*min)
        }
        Node::Not(n) => !eval_scored(n, texts, scoring),
    }
}

/// Whether a term or phrase matches in any text as OCR reads a fraction in
/// it with a slash, or as a Cherokee word misread in the first Cherokee type
/// ([`usnm_core::query::also_phrases`], #1067, #1620): `61½` as the
/// phrases "61 1 2" and "611 2", which the engine is sent `OR`ed with the
/// glyph, and ᎾᏍᎩ as the words ᏩᏍᎩ, ᏣᏍᎩ, ᏳᏍᎩ and ᏀᏍᎩ. These are exact
/// phrases of folded words, so they match as they are.
fn slash_matches<T: Position>(node: &Node, texts: &[&[T]], scoring: Scoring) -> bool {
    usnm_core::query::also_phrases(node).iter().any(|phrase| {
        texts
            .iter()
            .any(|tokens| phrase_count(phrase, 0, tokens, scoring) > 0)
    })
}

/// Whether a term matches the word at a position: never where it was dropped.
fn term_at<T: Position>(t: &Term, tok: &T) -> bool {
    tok.word().is_some_and(|w| term_matches(t, w))
}

/// Whether a query's word matches the word at a position.
fn word_at<T: Position>(word: &str, tok: &T) -> bool {
    tok.word().is_some_and(|w| word_matches(word, w))
}

/// Whether a term matches one indexed word.
pub(crate) fn term_matches(t: &Term, token: &str) -> bool {
    if t.prefix {
        token.starts_with(&t.text)
    } else if t.wildcard {
        wildcard_matches(&t.text, token)
    } else if t.ocr {
        ocr_variants::is_variant(&t.text, token)
    } else if t.fuzzy > 0 {
        levenshtein_within(&t.text, token, usize::from(t.fuzzy))
    } else {
        word_matches(&t.text, token)
    }
}

/// Whether a query's word matches a page's word, as `usnm_text` has it. A
/// word with spaces in it is what `Analyzer::V1` folds one character into
/// (`ﷺ`, four Arabic words); the pairs of an index built with it hold that
/// character as those words run together, so it matches the character (#168).
pub(crate) fn word_matches(word: &str, token: &str) -> bool {
    if word.contains(char::is_whitespace) {
        fold(token, Analyzer::V1) == word
    } else {
        token == word
    }
}

/// How the engine matches a phrase in one text ([`phrase::phrase_count`]):
/// with scoring on, how often it occurs, and with it off, 1 when it does;
/// 0 when it doesn't. Words count by position, a dropped word's too, and
/// each term's positions are shifted by how many terms follow it, as
/// tantivy's phrase scorer reads them, so with slop the words may come out
/// of order, a swap costing 2. A one-word phrase is that word's occurrences.
fn phrase_count<T: Position>(terms: &[String], slop: u8, tokens: &[T], scoring: Scoring) -> u32 {
    let n = terms.len();
    let positions: Vec<Vec<u32>> = (0..n)
        .map(|i| {
            let shift = (n - 1 - i) as u32;
            (0u32..)
                .zip(tokens)
                .filter(|(_, tok)| word_at(&terms[i], *tok))
                .map(|(p, _)| p + shift)
                .collect()
        })
        .collect();
    match positions.as_slice() {
        [one] => one.len() as u32,
        _ => phrase::phrase_count(&positions, u32::from(slop), scoring),
    }
}

pub(crate) fn levenshtein_within(a: &str, b: &str, max: usize) -> bool {
    let a: Vec<char> = a.chars().collect();
    let b: Vec<char> = b.chars().collect();
    if a.len().abs_diff(b.len()) > max {
        return false;
    }
    let mut prev: Vec<usize> = (0..=b.len()).collect();
    for (i, ca) in a.iter().enumerate() {
        let mut cur = vec![i + 1; b.len() + 1];
        for (j, cb) in b.iter().enumerate() {
            cur[j + 1] = (prev[j] + usize::from(ca != cb))
                .min(prev[j + 1] + 1)
                .min(cur[j] + 1);
        }
        prev = cur;
    }
    prev[b.len()] <= max
}

/// A ~25-word window around the first highlighted word, HTML-escaped with `<mark>`.
fn counts(m: BTreeMap<&str, u64>) -> Vec<KeyCount> {
    rank(
        m.into_iter()
            .map(|(k, hits)| KeyCount {
                key: k.to_owned(),
                hits,
            })
            .collect(),
    )
}

/// How often the page mentions the query's positive parts: each word a term
/// matches, and each time an exact or NEAR phrase matches as a phrase (not
/// its words one by one, so the `of` in "cross of gold" counts only there),
/// as the engine's scorer counts a phrase ([`Scoring::On`]). The reference
/// for "most mentions first" (`HitSort::Relevant`).
fn mentions<T: Position>(node: &Node, tokens: &[T]) -> usize {
    // A fraction read with a slash counts as its own mentions (#1067), as
    // the engine scores the `OR`ed phrases.
    let slash = || -> usize {
        usnm_core::query::also_phrases(node)
            .iter()
            .map(|phrase| phrase_count(phrase, 0, tokens, Scoring::On) as usize)
            .sum()
    };
    match node {
        Node::Term(t) => tokens.iter().filter(|tok| term_at(t, *tok)).count() + slash(),
        Node::Phrase { terms, slop } => {
            phrase_count(terms, *slop, tokens, Scoring::On) as usize + slash()
        }
        Node::And(c) | Node::Or(c) | Node::AtLeast { of: c, .. } => {
            c.iter().map(|n| mentions(n, tokens)).sum()
        }
        Node::Not(_) => 0,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use usnm_core::query::parse;

    fn toks(s: &str) -> Vec<String> {
        tokenize(s, USNM_TEXT)
    }

    #[test]
    fn evaluates_terms_phrases_and_operators() {
        let t = toks("You shall not crucify mankind upon a cross of gold said Bryan");
        assert!(eval(&parse(r#""cross of gold""#).unwrap(), &t));
        assert!(!eval(&parse(r#""gold of cross""#).unwrap(), &t));
        assert!(eval(&parse(r#""crucify gold"~5"#).unwrap(), &t));
        assert!(!eval(&parse(r#""crucify gold"~4"#).unwrap(), &t));
        assert!(eval(&parse("bryan -silver").unwrap(), &t));
        assert!(!eval(&parse("bryan -gold").unwrap(), &t));
        assert!(eval(&parse("silver OR mankind").unwrap(), &t));
        assert!(eval(&parse("cruci*").unwrap(), &t));
        assert!(eval(&parse("mankimd~1").unwrap(), &t));
        assert!(!eval(&parse("mankxxd~1").unwrap(), &t));
        // Wildcards match whole words (#124).
        assert!(eval(&parse("cruci?y").unwrap(), &t));
        assert!(eval(&parse("manki*d").unwrap(), &t));
        assert!(!eval(&parse("manki??d").unwrap(), &t));
        assert!(!eval(&parse("cross*ld").unwrap(), &t));
        // A word's OCR spellings, one misreading away (#124).
        let ocr = toks("Tlie Presldent spoke of goid");
        assert!(eval(
            &parse("the~ocr president~ocr gold~ocr").unwrap(),
            &ocr
        ));
        assert!(!eval(&parse("the").unwrap(), &ocr));
        assert!(!eval(&parse("spake~ocr").unwrap(), &ocr));
        // At least N of the items, each matched as usual.
        let q = |s: &str| eval(&parse(s).unwrap(), &t);
        assert!(q("2 OF (silver gold bryan)"));
        assert!(q(r#"3 OF (silver "cross of gold" bryan cruci*)"#));
        assert!(!q("3 OF (silver gold bryan coin)"));
        assert!(q("mankind -3 OF (silver gold bryan coin)"));
        assert_eq!(mentions(&parse("2 OF (gold bryan silver)").unwrap(), &t), 2);
        // In two texts, items may match in different ones, as in the engine.
        let (a, b) = (toks("gold"), toks("silver"));
        assert!(eval_texts(
            &parse("2 OF (gold silver bryan)").unwrap(),
            &[&a, &b]
        ));
    }

    /// NEAR searches as Quickwit 0.9.1's phrase scorer runs them (#243, 05
    /// §5.6): out of order once the slop allows, and with three or more
    /// words, counted where they aren't scored.
    #[test]
    fn near_searches_match_as_the_engine_does() {
        let t = toks("You shall not crucify mankind upon a cross of gold said Bryan");
        // `gold` 2 words after `cross`, swapped: 3.
        assert!(!eval(&parse(r#""gold cross"~2"#).unwrap(), &t));
        assert!(eval(&parse(r#""gold cross"~3"#).unwrap(), &t));
        assert!(!eval(&parse(r#""gold of cross""#).unwrap(), &t));

        let t = toks("Corn held firm, barley was quiet, rye dull.");
        assert!(!eval(&parse(r#""barley corn"~3"#).unwrap(), &t));
        assert!(eval(&parse(r#""barley corn"~4"#).unwrap(), &t));
        // Two words apart each time: the last word is checked against the
        // whole slop unscored, and charged the slop spent when scored.
        let q = parse(r#""corn barley rye"~2"#).unwrap();
        assert!(eval(&q, &t));
        assert!(!eval_scored(&q, &[&t], Scoring::On));
        assert_eq!(mentions(&q, &t), 0);
        let q = parse(r#""corn barley rye"~4"#).unwrap();
        assert!(eval_scored(&q, &[&t], Scoring::On));
        assert_eq!(mentions(&q, &t), 1);
        assert!(!eval(&parse(r#""corn barley rye"~1"#).unwrap(), &t));
        // Swapped.
        let q = parse(r#""barley corn rye"~4"#).unwrap();
        assert!(eval(&q, &t));
        assert!(!eval_scored(&q, &[&t], Scoring::On));

        // A dropped word keeps its position either way.
        let gapped = [Some("b".to_owned()), None, Some("a".to_owned())];
        assert!(!eval(&parse(r#""a b"~2"#).unwrap(), &gapped));
        assert!(eval(&parse(r#""a b"~3"#).unwrap(), &gapped));
        assert!(eval(&parse(r#""b a"~1"#).unwrap(), &gapped));
        assert!(!eval(&parse(r#""b a""#).unwrap(), &gapped));
    }

    #[test]
    fn mentions_count_matching_words_and_whole_phrases() {
        let q = parse("gold cruci* -silver").unwrap();
        assert_eq!(
            mentions(&q, &toks("gold, gold and crucify; silver gold")),
            4
        );
        assert_eq!(mentions(&q, &toks("silver")), 0);
        // A phrase counts where it occurs, not each of its words.
        let phrase = parse(r#""cross of gold""#).unwrap();
        assert_eq!(
            mentions(
                &phrase,
                &toks("cross of gold, of this and of that, cross of gold")
            ),
            2
        );
        let near = parse(r#""crucify gold"~5"#).unwrap();
        assert_eq!(
            mentions(&near, &toks("crucify mankind upon a cross of gold; gold")),
            1
        );
    }
}

#[cfg(test)]
mod shard_tests {
    use super::*;
    use chrono::NaiveDate;
    use usnm_core::params::Filters;
    use usnm_core::time::{BucketSpec, BucketUnit};

    fn doc(i: u32, place: u8) -> PageDoc {
        PageDoc {
            printed: None,
            ocr_source: None,
            ocr_engine: None,
            text_as: None,
            text_loc: None,
            text_long_s: None,
            page_language: Vec::new(),
            page_language_set: None,
            congress: Default::default(),
            doc_id: format!("sn99{i:06}_1896-07-10_ed-1_seq-1"),
            day: 71_000 + i,
            ym: 1896 * 12 + 6,
            year: 1896,
            place_id: format!("P{place:05}"),
            place_shard: place % 8,
            lccn: format!("sn99{place:06}"),
            state: "GA".into(),
            language: vec!["eng".into()],
            front_page: true,
            edition: 1,
            seq: 1,
            sort_key: u64::from(place) << 32 | 1 << 16 | 1,
            batch: "b".into(),
            text: "a cross of gold".into(),
        }
    }

    #[tokio::test]
    async fn sharded_cube_equals_unsharded_cube() {
        let mut b = MemoryBackend::new();
        b.add_index("i", (0..200).map(|i| doc(i, (i % 13) as u8)));
        let idx = IndexSet::new(vec!["i".into()]);
        let q = usnm_core::query::parse("gold").unwrap();
        let from = usnm_core::time::date_from_day(71_000);
        let to = usnm_core::time::date_from_day(71_300);
        let f = Filters {
            from,
            to,
            states: vec![],
            lccns: vec![],
            langs: vec![],
            front_only: false,
            series: Vec::new(),
        };
        let spec = BucketSpec::new(BucketUnit::Week, from, to);
        let all = b
            .cube(&idx, &q, &f, &spec, &(0..8).collect::<Vec<_>>())
            .await
            .unwrap();
        for n in 1..=8u8 {
            let mut merged = Vec::new();
            for k in 0..n {
                merged.extend(
                    b.cube(&idx, &q, &f, &spec, &usnm_core::cube::shards_for(k, n))
                        .await
                        .unwrap(),
                );
            }
            merged.sort_by(|a, b| (&a.place_id, a.bucket).cmp(&(&b.place_id, b.bucket)));
            assert_eq!(merged, all, "n = {n}");
        }
        let _ = NaiveDate::MIN;
    }

    /// A page matches when the query matches in either text, once (05 §5.5.4),
    /// and only when the index set searches American Stories' text.
    #[tokio::test]
    async fn american_stories_text_matches_a_page_once_when_searched() {
        let mut both = doc(1, 1);
        both.text = "a cross of goid".into();
        both.text_as = Some("BRYAN SPEAKS a cross of gold".into());
        let mut b = MemoryBackend::new();
        b.add_index("i", [both, doc(2, 1)]);
        let off = IndexSet::new(vec!["i".into()]);
        let on = off.clone().with_american_stories(true);
        let (from, to) = (
            usnm_core::time::date_from_day(71_000),
            usnm_core::time::date_from_day(71_300),
        );
        let f = Filters {
            from,
            to,
            states: vec![],
            lccns: vec![],
            langs: vec![],
            front_only: false,
            series: Vec::new(),
        };
        let spec = BucketSpec::new(BucketUnit::Year, from, to);
        let total = |set: &IndexSet, q: &str| {
            let (b, f, spec, set) = (&b, &f, &spec, set.clone());
            let q = usnm_core::query::parse(q).unwrap();
            async move { b.summary(&set, &q, f, spec).await.unwrap().total_hits }
        };
        // Doc 1 has the word in American Stories' text only; doc 2 in LoC's.
        assert_eq!(total(&off, "gold").await, 1);
        assert_eq!(total(&on, "gold").await, 2);
        assert_eq!(total(&on, r#""cross of gold""#).await, 2);
        assert_eq!(total(&on, "bryan").await, 1);
        assert_eq!(total(&off, "bryan").await, 0);
        // A term in each text, both in one page: still one page.
        assert_eq!(total(&on, "bryan goid").await, 1);
        // A phrase can't span the two texts.
        assert_eq!(total(&on, r#""speaks a cross of goid""#).await, 0);
        // NOT excludes a page with the word in either text.
        assert_eq!(total(&on, "cross -bryan").await, 1);
        assert_eq!(total(&off, "cross -bryan").await, 2);
        let page = HitsQuery {
            limit: 10,
            ..HitsQuery::default()
        };
        let q = usnm_core::query::parse("bryan").unwrap();
        let hits = b.hits(&on, &q, &f, &page).await.unwrap();
        assert_eq!(hits.hits.len(), 1);
        assert_eq!(
            hits.hits[0].snippets,
            ["<mark>BRYAN</mark> SPEAKS a cross of gold"]
        );
        assert_eq!(
            hits.hits[0].snippet_source,
            Some(crate::SNIPPETS_FROM_AMERICAN_STORIES)
        );
        assert_eq!(hits.hits[0].matched_in, Some(vec!["american_stories"]));
        let q = usnm_core::query::parse("cross").unwrap();
        let hits = b.hits(&on, &q, &f, &page).await.unwrap();
        assert!(hits.hits.iter().all(|h| h.snippet_source.is_none()));
        // Doc 1 has `cross` in both texts, doc 2 (no American Stories text) in LoC's.
        let matched: Vec<_> = hits.hits.iter().map(|h| h.matched_in.clone()).collect();
        assert_eq!(
            matched,
            [Some(vec!["loc", "american_stories"]), Some(vec!["loc"])]
        );
        // Not when the search covers LoC's text alone.
        let hits = b.hits(&off, &q, &f, &page).await.unwrap();
        assert!(hits.hits.iter().all(|h| h.matched_in.is_none()));
        // Doc 1 is found only through American Stories' text.
        let gold = usnm_core::query::parse("gold").unwrap();
        assert_eq!(b.american_stories_only(&on, &gold, &f).await.unwrap(), 1);
        assert_eq!(b.american_stories_only(&on, &q, &f).await.unwrap(), 0);

        // One field for both texts (05 §5.5.7) finds the same pages, with
        // the same snippets and `matched_in`, and can't count the pages
        // only American Stories' text matches.
        let single = on
            .clone()
            .with_text_layout(usnm_core::text_layout::TextLayout::Single);
        for q in [
            "gold",
            r#""cross of gold""#,
            "bryan",
            "bryan goid",
            r#""speaks a cross of goid""#,
            "cross -bryan",
        ] {
            assert_eq!(total(&single, q).await, total(&on, q).await, "{q}");
        }
        assert_eq!(
            b.hits(&single, &gold, &f, &page).await.unwrap(),
            b.hits(&on, &gold, &f, &page).await.unwrap()
        );
        assert!(matches!(
            b.american_stories_only(&single, &gold, &f).await,
            Err(SearchError::Unsupported(_))
        ));
    }

    /// On a page our OCR replaced LoC's text on, the layout that keeps LoC's
    /// original text searches it as a third text (#925): the page counts
    /// once, a phrase can't span two texts, and the hit says which texts
    /// matched and takes its snippets from LoC's text when ours marks nothing.
    /// Layouts 1 and 2 never search it, whatever the document holds.
    #[tokio::test]
    async fn the_original_text_is_a_third_text_when_the_layout_keeps_it() {
        // Ours has a line of the next column inside the sentence.
        let mut replaced = doc(1, 1);
        replaced.text =
            "waren auf dem Wege Dubnaue, Jowa. ben ist ersichtlich nach Mailand begriffen".into();
        replaced.text_loc = Some("Die Frauen waren auf dem Wege nach Mailand begriffen.".into());
        let mut plain = doc(2, 1);
        plain.text = "sie waren auf dem Wege nach Mailand".into();
        let mut stories = doc(3, 1);
        stories.text = "ours only".into();
        stories.text_as = Some("BRYAN SPEAKS in Chicago".into());
        stories.text_loc = Some("Bryan spoke at Chicago".into());
        let (one, two, three) = (
            replaced.doc_id.clone(),
            plain.doc_id.clone(),
            stories.doc_id.clone(),
        );
        let mut b = MemoryBackend::new();
        b.add_index("i", [replaced, plain, stories]);
        let layout2 = IndexSet::new(vec!["i".into()])
            .with_american_stories(true)
            .with_text_layout(TextLayout::Single);
        let layout3 = layout2.clone().with_text_layout(TextLayout::SingleWithLoc);
        let separate = layout2.clone().with_text_layout(TextLayout::Separate);
        let f = Filters {
            from: usnm_core::time::date_from_day(71_000),
            to: usnm_core::time::date_from_day(71_300),
            states: vec![],
            lccns: vec![],
            langs: vec![],
            front_only: false,
            series: Vec::new(),
        };
        let page = HitsQuery {
            limit: 10,
            sort: HitSort::Oldest,
            ..HitsQuery::default()
        };
        let hits = |set: &IndexSet, q: &str| {
            let (b, f, page, set) = (&b, &f, &page, set.clone());
            let q = usnm_core::query::parse(q).unwrap();
            async move { b.hits(&set, &q, f, page).await.unwrap() }
        };
        let ids = |p: &HitsPage| p.hits.iter().map(|h| h.doc_id.clone()).collect::<Vec<_>>();

        // The phrase LoC's text has intact is found on layout 3 only.
        let phrase = r#""Wege nach Mailand""#;
        for set in [&separate, &layout2] {
            assert_eq!(ids(&hits(set, phrase).await), std::slice::from_ref(&two));
        }
        let found = hits(&layout3, phrase).await;
        assert_eq!(ids(&found), [one.clone(), two.clone()]);
        assert_eq!(found.total, 2);
        assert_eq!(
            found.hits[0].snippets,
            ["Die Frauen waren auf dem <mark>Wege nach Mailand</mark> begriffen."]
        );
        assert_eq!(
            found.hits[0].snippet_source,
            Some(crate::SNIPPETS_FROM_LOC_ORIGINAL)
        );
        assert_eq!(found.hits[0].matched_in, Some(vec!["loc_original"]));
        // A page whose own text has it: nothing is said of another text.
        assert_eq!(found.hits[1].snippet_source, None);
        assert_eq!(found.hits[1].matched_in, Some(vec!["loc"]));

        // A word in both of a page's texts counts the page once, and ours
        // marks the snippet.
        let found = hits(&layout3, "Mailand").await;
        assert_eq!(ids(&found), [one.clone(), two.clone()]);
        assert_eq!(found.total, 2);
        assert_eq!(found.hits[0].snippet_source, None);
        assert_eq!(found.hits[0].matched_in, Some(vec!["loc", "loc_original"]));
        // The same word on layout 2 and layout 1: the same pages, and
        // LoC's original text is neither searched nor reported.
        for set in [&separate, &layout2] {
            let found = hits(set, "Mailand").await;
            assert_eq!(ids(&found), [one.clone(), two.clone()]);
            assert_eq!(found.hits[0].matched_in, Some(vec!["loc"]));
        }
        // American Stories' text and LoC's original are different texts.
        let found = hits(&layout3, "bryan").await;
        assert_eq!(ids(&found), std::slice::from_ref(&three));
        assert_eq!(
            found.hits[0].matched_in,
            Some(vec!["american_stories", "loc_original"])
        );
        assert_eq!(
            found.hits[0].snippet_source,
            Some(crate::SNIPPETS_FROM_AMERICAN_STORIES)
        );
        // Only LoC's original text has this word; the snippet comes from it.
        let found = hits(&layout3, "spoke").await;
        assert_eq!(ids(&found), std::slice::from_ref(&three));
        assert_eq!(found.hits[0].matched_in, Some(vec!["loc_original"]));
        assert_eq!(
            found.hits[0].snippets,
            ["Bryan <mark>spoke</mark> at Chicago"]
        );
        assert!(hits(&layout2, "spoke").await.hits.is_empty());

        // No phrase or NEAR search across two texts, in either order: a
        // word near the end of ours and one near the start of LoC's
        // original, and a word only American Stories' text has with one
        // only LoC's original has, are within the largest slop of each
        // other but for the gap.
        let slop = usnm_core::query::MAX_SLOP;
        for q in [
            r#""ersichtlich frauen""#.to_owned(),
            format!(r#""ersichtlich frauen"~{slop}"#),
            format!(r#""frauen ersichtlich"~{slop}"#),
            format!(r#""speaks spoke"~{slop}"#),
            format!(r#""spoke speaks"~{slop}"#),
        ] {
            assert!(hits(&layout3, &q).await.hits.is_empty(), "{q}");
        }
        // Within one text the same NEAR search finds the page.
        let q = format!(r#""wege mailand"~{slop}"#);
        assert_eq!(ids(&hits(&layout3, &q).await), [one.clone(), two.clone()]);
        // But a word from each of two texts finds the page, once, listing both.
        let found = hits(&layout3, "Dubnaue Frauen").await;
        assert_eq!(ids(&found), std::slice::from_ref(&one));
        assert_eq!(found.hits[0].matched_in, Some(vec!["loc", "loc_original"]));
        // NOT excludes a page with the word in any of its texts.
        let found = hits(&layout3, "Mailand -Frauen").await;
        assert_eq!(ids(&found), std::slice::from_ref(&two));
        assert_eq!(ids(&hits(&layout2, "Mailand -Frauen").await).len(), 2);

        // The count only American Stories' text matches is refused, as for
        // layout 2.
        let q = usnm_core::query::parse("bryan").unwrap();
        assert!(matches!(
            b.american_stories_only(&layout3, &q, &f).await,
            Err(SearchError::Unsupported(_))
        ));
    }

    /// With the third text but no American Stories' text in the version,
    /// hits still say which texts matched.
    #[tokio::test]
    async fn matched_in_is_reported_with_the_original_text_alone() {
        let mut replaced = doc(1, 1);
        replaced.text = "ours".into();
        replaced.text_loc = Some("the original".into());
        let mut b = MemoryBackend::new();
        b.add_index("i", [replaced, doc(2, 1)]);
        let set = IndexSet::new(vec!["i".into()]);
        assert!(!set.reports_matched_in());
        let kept = set.with_text_layout(TextLayout::SingleWithLoc);
        assert!(kept.reports_matched_in() && !kept.american_stories());
        let f = Filters {
            from: usnm_core::time::date_from_day(71_000),
            to: usnm_core::time::date_from_day(71_300),
            states: vec![],
            lccns: vec![],
            langs: vec![],
            front_only: false,
            series: Vec::new(),
        };
        let page = HitsQuery {
            limit: 10,
            sort: HitSort::Oldest,
            ..HitsQuery::default()
        };
        let q = usnm_core::query::parse("original").unwrap();
        let hits = b.hits(&kept, &q, &f, &page).await.unwrap().hits;
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].matched_in, Some(vec!["loc_original"]));
        // A page with no second text says it matched in its own.
        let q = usnm_core::query::parse("gold").unwrap();
        let hits = b.hits(&kept, &q, &f, &page).await.unwrap().hits;
        assert_eq!(hits[0].matched_in, Some(vec!["loc"]));
    }

    /// Layout 4 finds a page by its words with their long-s misreads
    /// corrected, and shows the text as read (#2400). No other layout does.
    #[tokio::test]
    async fn long_s_words_are_searched_on_their_layout_and_never_shown() {
        let mut early = doc(1, 1);
        early.text = "Mr. Madifon of the Houfe".into();
        early.text_long_s = Some("Mr. Madison of the House".into());
        let mut b = MemoryBackend::new();
        b.add_index("i", [early, doc(2, 1)]);
        let set = |layout| IndexSet::new(vec!["i".into()]).with_text_layout(layout);
        let f = Filters {
            from: usnm_core::time::date_from_day(71_000),
            to: usnm_core::time::date_from_day(71_300),
            states: vec![],
            lccns: vec![],
            langs: vec![],
            front_only: false,
            series: Vec::new(),
        };
        let page = HitsQuery {
            limit: 10,
            sort: HitSort::Oldest,
            ..HitsQuery::default()
        };
        let four = set(TextLayout::SingleWithLongS);
        assert!(four.reports_matched_in());
        for (q, source) in [
            ("madison", "long_s"),
            (r#""madison of the house""#, "long_s"),
            ("madifon", "loc"),
        ] {
            let node = usnm_core::query::parse(q).unwrap();
            let found = b.hits(&four, &node, &f, &page).await.unwrap();
            assert_eq!(found.total, 1, "{q}");
            assert_eq!(found.hits[0].matched_in, Some(vec![source]), "{q}");
            assert_eq!(found.hits[0].snippet_source, None, "{q}");
            assert!(found.hits[0].snippets[0].contains("Madifon"), "{q}");
            assert!(!found.hits[0].snippets[0].contains("Madison"), "{q}");
        }
        let q = usnm_core::query::parse("madison").unwrap();
        for layout in [
            TextLayout::Separate,
            TextLayout::Single,
            TextLayout::SingleWithLoc,
        ] {
            let found = b.hits(&set(layout), &q, &f, &page).await.unwrap();
            assert_eq!(found.total, 0, "{layout:?}");
        }
    }

    /// Pages are read as Quickwit's `usnm_text` reads them whatever the
    /// analyzer version, and query terms analyzed again as it does (#168):
    /// `½` is the word `½` with version 2, and with version 1 it is `1⁄2`,
    /// which the engine reads as the phrase "1 2", so it finds the page that
    /// prints `1/2`.
    #[tokio::test]
    async fn queries_are_read_as_the_engine_reads_them() {
        use usnm_core::text::Analyzer;
        let mut half = doc(1, 1);
        half.text = "Wheat closed ½ higher".into();
        let mut slash = doc(2, 1);
        slash.text = "Oats closed 1/2 lower".into();
        let mut b = MemoryBackend::new();
        b.add_index("i", [half, slash]);
        let (from, to) = (
            usnm_core::time::date_from_day(71_000),
            usnm_core::time::date_from_day(71_300),
        );
        let f = Filters {
            from,
            to,
            states: vec![],
            lccns: vec![],
            langs: vec![],
            front_only: false,
            series: Vec::new(),
        };
        let page = HitsQuery {
            limit: 10,
            ..HitsQuery::default()
        };
        let ids = |a: Analyzer, q: &str| {
            let (b, f, page) = (&b, &f, &page);
            let set = IndexSet::new(vec!["i".into()]).with_analyzer(a);
            let q = usnm_core::query::parse_with(q, a).unwrap();
            async move {
                let hits = b.hits(&set, &q, f, page).await.unwrap();
                hits.hits.into_iter().map(|h| h.doc_id).collect::<Vec<_>>()
            }
        };
        let (half, slash) = (doc(1, 1).doc_id, doc(2, 1).doc_id);
        assert_eq!(ids(Analyzer::V2, "½").await, std::slice::from_ref(&half));
        assert_eq!(ids(Analyzer::V1, "½").await, std::slice::from_ref(&slash));
        assert_eq!(
            ids(Analyzer::V1, r#""closed ½ lower""#).await,
            std::slice::from_ref(&slash)
        );
        for a in Analyzer::ALL {
            assert_eq!(ids(a, "1/2").await, std::slice::from_ref(&slash), "{a:?}");
            assert_eq!(ids(a, "wheat").await, std::slice::from_ref(&half), "{a:?}");
        }
        // Version 2 marks `½` in the snippet.
        let set = IndexSet::new(vec!["i".into()]);
        let q = usnm_core::query::parse("½").unwrap();
        let hits = b.hits(&set, &q, &f, &page).await.unwrap();
        assert_eq!(
            hits.hits[0].snippets,
            ["Wheat closed <mark>½</mark> higher"]
        );
    }

    /// A Cherokee word is also found as OCR misread the first Cherokee type
    /// (#1620): ᎾᏍᎩ on a page whose text has ᏩᏍᎩ, ᎦᏙᎯ where it has ᎦᎪᎯ.
    #[tokio::test]
    async fn a_cherokee_word_is_also_found_as_misread() {
        let texts = ["ᏩᏍᎩ ᎠᎴ", "ᎾᏍᎩ ᎦᎪᎯ", "ᎠᎴ ᎪᎱᏍᏗ"];
        let docs: Vec<PageDoc> = (1..)
            .zip(texts)
            .map(|(i, t)| PageDoc {
                text: t.into(),
                ..doc(i, 1)
            })
            .collect();
        let ids = |pages: &[u32]| pages.iter().map(|&i| doc(i, 1).doc_id).collect::<Vec<_>>();
        let mut b = MemoryBackend::new();
        b.add_index("i", docs);
        let f = Filters {
            from: usnm_core::time::date_from_day(71_000),
            to: usnm_core::time::date_from_day(71_300),
            states: vec![],
            lccns: vec![],
            langs: vec![],
            front_only: false,
            series: Vec::new(),
        };
        let page = HitsQuery {
            limit: 20,
            ..HitsQuery::default()
        };
        let set = IndexSet::new(vec!["i".into()]);
        let found = |q: &str| {
            let (b, f, page, set) = (&b, &f, &page, &set);
            let q = usnm_core::query::parse(q).unwrap();
            async move {
                let hits = b.hits(set, &q, f, page).await.unwrap();
                hits.hits.into_iter().map(|h| h.doc_id).collect::<Vec<_>>()
            }
        };
        assert_eq!(found("ᎾᏍᎩ").await, ids(&[1, 2]));
        assert_eq!(found("ᎦᏙᎯ").await, ids(&[2]));
        // A misreading is searched as typed: ᏩᏍᎩ finds only its page.
        assert_eq!(found("ᏩᏍᎩ").await, ids(&[1]));
        // Ꭺ in a word that is right stays Ꭺ: ᎪᎱᏍᏗ is not ᏙᎱᏍᏗ.
        assert_eq!(found("ᏙᎱᏍᏗ").await, ids(&[]));
    }

    /// A fraction joined to a number is also found as OCR prints it with a
    /// slash (#1067): `61½` finds `61 1/2` and `611/2`, as the engine does
    /// with the phrases "61 1 2" and "611 2" `OR`ed with the glyph. A bare
    /// `½` stays the glyph, and so does a NEAR search.
    #[tokio::test]
    async fn a_fraction_in_a_number_is_also_found_with_a_slash() {
        use usnm_core::text::Analyzer;
        let texts = [
            "Wheat closed at 61½ higher",            // 1: the glyph
            "Wheat closed at 611/2 higher",          // 2: joined
            "Wheat closed at 61 1/2 higher",         // 3: spaced
            "Wheat closed at 61 higher by 1/2",      // 4: the digits apart
            "Wheat closed at 62½ higher",            // 5: another number
            "Wheat closed ½ higher at 61",           // 6: a bare fraction
            "Wheat closed at 61 1/2 and 611/2 high", // 7: both spellings
            "Oats closed at 611/4 lower",            // 8: another fraction
        ];
        let docs: Vec<PageDoc> = (1..)
            .zip(texts)
            .map(|(i, t)| PageDoc {
                text: t.into(),
                ..doc(i, 1)
            })
            .collect();
        let id = |i: u32| doc(i, 1).doc_id;
        let ids = |pages: &[u32]| pages.iter().map(|&i| id(i)).collect::<Vec<_>>();
        let mut stories = doc(9, 1);
        stories.text = "Corn steady".into();
        stories.text_as = Some("Wheat closed at 611/2 higher".into());
        let mut b = MemoryBackend::new();
        b.add_index("i", docs.into_iter().chain([stories]));
        let f = Filters {
            from: usnm_core::time::date_from_day(71_000),
            to: usnm_core::time::date_from_day(71_300),
            states: vec![],
            lccns: vec![],
            langs: vec![],
            front_only: false,
            series: Vec::new(),
        };
        let page = HitsQuery {
            limit: 20,
            ..HitsQuery::default()
        };
        let found = |set: IndexSet, q: &str| {
            let (b, f, page) = (&b, &f, &page);
            let q = usnm_core::query::parse(q).unwrap();
            async move {
                let hits = b.hits(&set, &q, f, page).await.unwrap();
                let total = b
                    .summary(
                        &set,
                        &q,
                        f,
                        &BucketSpec::new(BucketUnit::Year, f.from, f.to),
                    )
                    .await
                    .unwrap()
                    .total_hits;
                assert_eq!(total, hits.total, "{q}");
                hits.hits.into_iter().map(|h| h.doc_id).collect::<Vec<_>>()
            }
        };
        let loc = IndexSet::new(vec!["i".into()]);
        // The glyph, either spelling, and both: pages 1, 2, 3 and 7.
        assert_eq!(found(loc.clone(), "61½").await, ids(&[1, 2, 3, 7]));
        // `61¼` has the one page that prints `611/4`.
        assert_eq!(found(loc.clone(), "61¼").await, ids(&[8]));
        // A bare fraction is the glyph.
        assert_eq!(found(loc.clone(), "½").await, ids(&[6]));
        // A phrase, from the query or from `mode=phrase`, is read word by word.
        assert_eq!(
            found(loc.clone(), r#""closed at 61½""#).await,
            ids(&[1, 2, 3, 7])
        );
        let phrase = usnm_core::query::build(
            "wheat closed at 61½",
            Some(usnm_core::query::Mode::Phrase),
            0,
            0,
            Analyzer::V2,
        )
        .unwrap();
        let hits = b.hits(&loc, &phrase, &f, &page).await.unwrap();
        assert_eq!(
            hits.hits
                .iter()
                .map(|h| h.doc_id.clone())
                .collect::<Vec<_>>(),
            ids(&[1, 2, 3, 7])
        );
        // The operators hold for either spelling.
        assert_eq!(found(loc.clone(), "wheat -61½").await, ids(&[4, 5, 6]));
        assert_eq!(
            found(loc.clone(), "61½ OR oats").await,
            ids(&[1, 2, 3, 7, 8])
        );
        assert_eq!(
            found(loc.clone(), "2 OF (61½ lower closed)").await,
            ids(&[1, 2, 3, 7, 8])
        );
        // A NEAR search leaves the slash spellings out.
        assert_eq!(found(loc.clone(), r#""wheat 61½"~3"#).await, ids(&[1]));
        assert_eq!(found(loc.clone(), r#""wheat 62½"~3"#).await, ids(&[5]));
        // American Stories' text, once the search covers it, and one field
        // for both.
        let both = loc.clone().with_american_stories(true);
        assert_eq!(found(both.clone(), "61½").await, ids(&[1, 2, 3, 7, 9]));
        let single = both
            .clone()
            .with_text_layout(usnm_core::text_layout::TextLayout::Single);
        assert_eq!(found(single, "61½").await, ids(&[1, 2, 3, 7, 9]));
        let q = usnm_core::query::parse("61½").unwrap();
        assert_eq!(b.american_stories_only(&both, &q, &f).await.unwrap(), 1);
        // Most mentions first: page 7 prints it twice, once of each kind.
        let relevant = HitsQuery {
            sort: HitSort::Relevant,
            ..page.clone()
        };
        let hits = b.hits(&loc, &q, &f, &relevant).await.unwrap();
        assert_eq!(hits.hits[0].doc_id, id(7));
        // The snippet marks each spelling whole.
        let by_id = |n: u32| hits.hits.iter().find(|h| h.doc_id == id(n)).unwrap();
        assert_eq!(
            by_id(1).snippets,
            ["Wheat closed at <mark>61½</mark> higher"]
        );
        assert_eq!(
            by_id(2).snippets,
            ["Wheat closed at <mark>611/2</mark> higher"]
        );
        assert_eq!(
            by_id(3).snippets,
            ["Wheat closed at <mark>61 1/2</mark> higher"]
        );
        assert_eq!(
            by_id(7).snippets,
            ["Wheat closed at <mark>61 1/2</mark> and <mark>611/2</mark> high"]
        );
        // With analyzer version 1 the engine already reads `61½` as the
        // phrase "611 2": the page that prints `611/2`, and no other.
        let v1 = IndexSet::new(vec!["i".into()]).with_analyzer(Analyzer::V1);
        let q = usnm_core::query::parse_with("61½", Analyzer::V1).unwrap();
        let hits = b.hits(&v1, &q, &f, &page).await.unwrap();
        assert_eq!(
            hits.hits
                .iter()
                .map(|h| h.doc_id.clone())
                .collect::<Vec<_>>(),
            ids(&[2, 7])
        );
    }

    /// A Japanese page's Latin runs are tokens as they are written, so a
    /// fraction printed with a slash there is found and marked too (#1067).
    #[tokio::test]
    async fn a_japanese_page_reads_a_fraction_with_a_slash_too() {
        use usnm_core::text::Analyzer;
        let printed = [
            "東京 wheat 61½ 日本",
            "東京 wheat 611/2 日本",
            "東京 wheat 62½ 日本",
        ];
        let docs: Vec<PageDoc> = (1..)
            .zip(printed)
            .map(|(i, p)| PageDoc {
                text: usnm_core::ja::index_text(p, Analyzer::V2),
                printed: Some(p.into()),
                ..doc(i, 1)
            })
            .collect();
        let mut b = MemoryBackend::new();
        b.add_index("ja", docs);
        let f = Filters {
            from: usnm_core::time::date_from_day(71_000),
            to: usnm_core::time::date_from_day(71_300),
            states: vec![],
            lccns: vec![],
            langs: vec![],
            front_only: false,
            series: Vec::new(),
        };
        let page = HitsQuery {
            limit: 10,
            ..HitsQuery::default()
        };
        let set = IndexSet::new(vec!["ja".into()]).with_analyzer(Analyzer::V2);
        let q = usnm_core::query::parse("61½").unwrap();
        let hits = b.hits(&set, &q, &f, &page).await.unwrap();
        assert_eq!(
            hits.hits.iter().map(|h| &h.snippets[0]).collect::<Vec<_>>(),
            [
                "東京 wheat <mark>61½</mark> 日本",
                "東京 wheat <mark>611/2</mark> 日本"
            ]
        );
    }

    #[tokio::test]
    async fn characters_that_fold_to_japanese_are_read_as_the_engine_reads_them() {
        // Quickwit 0.9.1's `usnm_text` keeps `㊀` as it is, and `a㊀` as one
        // token: the term `a㊀` finds only the page with `a㊀`, `a一` only
        // the one with `a一`, `㊀` only the one with `㊀` (#241).
        use usnm_core::text::Analyzer;
        let texts = [
            "Lot ㊀ sold",
            "Item a㊀ held",
            "Item a一 held",
            "Plain 一 here",
        ];
        let docs: Vec<PageDoc> = (1..)
            .zip(texts)
            .map(|(i, t)| PageDoc {
                text: t.into(),
                ..doc(i, 1)
            })
            .collect();
        let id = |i: u32| doc(i, 1).doc_id;
        let mut b = MemoryBackend::new();
        b.add_index("i", docs);
        let f = Filters {
            from: usnm_core::time::date_from_day(71_000),
            to: usnm_core::time::date_from_day(71_300),
            states: vec![],
            lccns: vec![],
            langs: vec![],
            front_only: false,
            series: Vec::new(),
        };
        let page = HitsQuery {
            limit: 10,
            ..HitsQuery::default()
        };
        let hits = |a: Analyzer, q: &str| {
            let (b, f, page) = (&b, &f, &page);
            let set = IndexSet::new(vec!["i".into()]).with_analyzer(a);
            let q = usnm_core::query::parse_with(q, a).unwrap();
            async move { b.hits(&set, &q, f, page).await.unwrap().hits }
        };
        let ids = |h: Vec<crate::Hit>| h.into_iter().map(|h| h.doc_id).collect::<Vec<_>>();
        // Version 2 keeps them, as the index has them.
        assert_eq!(ids(hits(Analyzer::V2, "㊀").await), [id(1)]);
        let a = hits(Analyzer::V2, "a㊀").await;
        assert_eq!(a[0].snippets, ["Item <mark>a㊀</mark> held"]);
        assert_eq!(ids(a), [id(2)]);
        // Version 1 folds them to Japanese characters, which the engine
        // finds only where they are printed: `a㊀` is the term `a一`.
        assert_eq!(ids(hits(Analyzer::V1, "a㊀").await), [id(3)]);
        assert_eq!(ids(hits(Analyzer::V1, "㊀").await), [id(4)]);
    }

    /// Quickwit's `text` and `text_as` keep a word of up to 254 bytes and
    /// drop a longer one, keeping its position; `text_all` (layout 2) drops
    /// a word over 40 characters, keeping its position too (#286).
    #[tokio::test]
    async fn long_words_are_kept_or_dropped_as_each_layout_indexes_them() {
        let (kept, dropped) = ("Qzxwy".repeat(12), "Vyxwz".repeat(51));
        assert_eq!((kept.len(), dropped.len()), (60, 255));
        let mut long = doc(1, 1);
        long.text = format!("cable garbled {kept} wharfage tolls; signal {dropped} semaphore");
        let mut american = doc(2, 1);
        american.text = "local news".into();
        american.text_as = Some(format!("lamps {kept} lit"));
        let mut b = MemoryBackend::new();
        b.add_index("i", [long, american]);
        let separate = IndexSet::new(vec!["i".into()]).with_american_stories(true);
        let single = separate.clone().with_text_layout(TextLayout::Single);
        let f = Filters {
            from: usnm_core::time::date_from_day(71_000),
            to: usnm_core::time::date_from_day(71_300),
            states: vec![],
            lccns: vec![],
            langs: vec![],
            front_only: false,
            series: Vec::new(),
        };
        let page = HitsQuery {
            limit: 10,
            ..HitsQuery::default()
        };
        let ids = |set: &IndexSet, q: &str| {
            let (b, f, page, set) = (&b, &f, &page, set.clone());
            let q = usnm_core::query::parse(q).unwrap();
            async move {
                let hits = b.hits(&set, &q, f, page).await.unwrap();
                hits.hits.into_iter().map(|h| h.doc_id).collect::<Vec<_>>()
            }
        };
        let (one, two) = (doc(1, 1).doc_id, doc(2, 1).doc_id);
        for set in [&separate, &single] {
            // No phrase across either word, in either layout: each keeps
            // its position, which a phrase with one word of slop spans.
            for q in [r#""garbled wharfage""#, r#""signal semaphore""#] {
                assert!(ids(set, q).await.is_empty(), "{q}");
            }
            for q in [r#""garbled wharfage"~1"#, r#""signal semaphore"~1"#] {
                assert_eq!(ids(set, q).await, std::slice::from_ref(&one), "{q}");
            }
            // The 255-byte word is in neither.
            assert!(ids(set, "vyxwz*").await.is_empty());
        }
        // The 60-letter word is a word of `text` and `text_as`, which a
        // prefix or a wildcard reaches, and not of `text_all`.
        for q in ["qzxwy*", "qzxwy*yqzxwy", "qzxwy?zxw*"] {
            assert_eq!(ids(&separate, q).await, [one.clone(), two.clone()], "{q}");
            assert!(ids(&single, q).await.is_empty(), "{q}");
        }
        // Only American Stories' text has it on the second page.
        let q = usnm_core::query::parse("qzxwy*").unwrap();
        assert_eq!(b.american_stories_only(&separate, &q, &f).await.unwrap(), 1);
        let hits = b.hits(&separate, &q, &f, &page).await.unwrap().hits;
        let mark = format!("cable garbled <mark>{kept}</mark> wharfage");
        assert!(
            hits[0].snippets[0].starts_with(&mark),
            "{:?}",
            hits[0].snippets
        );
        assert_eq!(hits[1].matched_in, Some(vec!["american_stories"]));
    }

    #[test]
    fn dropped_words_keep_their_positions_in_a_phrase() {
        use usnm_core::query::parse;
        let text = format!("cross of {} gold, cross of gold", "x".repeat(255));
        let t = index_tokens(&text, USNM_TEXT);
        assert_eq!(t.iter().filter(|w| w.is_none()).count(), 1);
        let phrase = parse(r#""of gold""#).unwrap();
        assert_eq!(mentions(&phrase, &t), 1);
        assert_eq!(mentions(&parse(r#""of gold"~1"#).unwrap(), &t), 2);
        assert!(!eval(&parse("xxxxx*").unwrap(), &t));
        // `tokenize` loses the position, so the phrase would match twice.
        assert_eq!(mentions(&phrase, &tokenize(&text, USNM_TEXT)), 2);
    }

    #[test]
    fn a_version_1_word_with_spaces_matches_its_character() {
        // `ﷺ` folds to four words with `Analyzer::V1`; the pairs of an index
        // built with it hold the character, so a phrase finds it (#168).
        let q = usnm_core::query::parse_with("\"of \u{fdfa} gold\"", Analyzer::V1).unwrap();
        let q = as_analyzed(&q);
        assert!(eval(&q, &tokenize("cross of \u{fdfa} gold", USNM_TEXT)));
        assert!(!eval(&q, &tokenize("cross of gold", USNM_TEXT)));
    }

    #[test]
    fn analyzing_again_changes_nothing_for_the_latest_analyzer() {
        for q in [
            r#""cross of gold" -bryan (silver OR freed*) "gold silver"~3"#,
            r#"½ "wheat 61¼" Æsop ﷺ presi?ent 東京"#,
            r#"㊀ "lot a㊀" abcd〸* 一"#,
        ] {
            let n = usnm_core::query::parse(q).unwrap();
            assert_eq!(as_analyzed(&n), n, "{q}");
        }
    }

    #[tokio::test]
    async fn hidden_copies_are_not_counted_or_listed() {
        let mut copy = doc(1, 1);
        copy.batch = "other".into();
        let mut b = MemoryBackend::new();
        b.add_index("base", [doc(1, 1), doc(2, 1)]);
        b.add_index("delta", [copy]);
        let both = IndexSet::new(vec!["base".into(), "delta".into()]);
        let hidden = both.clone().hiding([(doc(1, 1).doc_id, "b".to_owned())]);
        let q = usnm_core::query::parse("gold").unwrap();
        let (from, to) = (
            usnm_core::time::date_from_day(71_000),
            usnm_core::time::date_from_day(71_300),
        );
        let f = Filters {
            from,
            to,
            states: vec![],
            lccns: vec![],
            langs: vec![],
            front_only: false,
            series: Vec::new(),
        };
        let spec = BucketSpec::new(BucketUnit::Year, from, to);
        let total = |set: IndexSet| {
            let (b, q, f, spec) = (&b, &q, &f, &spec);
            async move { b.summary(&set, q, f, spec).await.unwrap().total_hits }
        };
        assert_eq!(total(both.clone()).await, 3);
        assert_eq!(total(hidden.clone()).await, 2);
        let page = HitsQuery {
            limit: 10,
            ..HitsQuery::default()
        };
        let hits = b.hits(&hidden, &q, &f, &page).await.unwrap();
        assert_eq!(hits.total, 2);
        assert_eq!(
            hits.hits
                .iter()
                .filter(|h| h.doc_id == doc(1, 1).doc_id)
                .count(),
            1
        );
        // Browsing without a query (#274) hides them too.
        let listed = b.browse(&hidden, &f, &page, None).await.unwrap();
        assert_eq!(listed.total, 2);
    }

    /// A title's pages without a query (#274): every page of the title the
    /// filters select, whatever its text, by date, with its opening.
    #[tokio::test]
    async fn browsing_lists_a_titles_pages_by_date_whatever_their_text() {
        let mut b = MemoryBackend::new();
        let mut blank = doc(5, 1);
        blank.text = String::new();
        b.add_index("i", [doc(3, 1), doc(1, 1), doc(2, 2), blank]);
        let set = IndexSet::new(vec!["i".into()]);
        let f = Filters {
            from: usnm_core::time::date_from_day(71_000),
            to: usnm_core::time::date_from_day(71_005),
            states: vec![],
            lccns: vec!["sn99000001".into()],
            langs: vec![],
            front_only: false,
            series: Vec::new(),
        };
        let page = HitsQuery {
            lccn: Some("sn99000001".into()),
            limit: 10,
            days: true,
            ..HitsQuery::default()
        };
        let listed = b.browse(&set, &f, &page, None).await.unwrap();
        // Place 2's page is another title's; a page with no text is listed
        // with no snippet.
        assert_eq!(listed.total, 3);
        assert_eq!(listed.days, Some(3));
        let days: Vec<u32> = listed.hits.iter().map(|h| h.day).collect();
        assert_eq!(days, [71_001, 71_003, 71_005]);
        assert_eq!(listed.hits[0].snippets, ["a cross of gold"]);
        assert!(listed.hits[2].snippets.is_empty());
        let newest = HitsQuery {
            sort: HitSort::Newest,
            ..page.clone()
        };
        let days: Vec<u32> = b
            .browse(&set, &f, &newest, None)
            .await
            .unwrap()
            .hits
            .iter()
            .map(|h| h.day)
            .collect();
        assert_eq!(days, [71_005, 71_003, 71_001]);
        let relevant = HitsQuery {
            sort: HitSort::Relevant,
            ..page
        };
        assert!(matches!(
            b.browse(&set, &f, &relevant, None).await,
            Err(SearchError::Unsupported(_))
        ));
    }

    /// Browsing resumes after the last page listed (#274): walking the
    /// keys a page at a time lists every page of the title once, in order,
    /// pages of the same day included, and each step's `total` counts what
    /// is left.
    #[tokio::test]
    async fn browsing_after_a_key_walks_every_page_once_including_same_day_ties() {
        let mut b = MemoryBackend::new();
        let mut docs = Vec::new();
        // Three days, each with pages of two editions; other titles' pages
        // on the same days in between.
        for i in [1, 2, 4] {
            for (edition, seq) in [(1u16, 1u16), (1, 2), (1, 3), (2, 1)] {
                let mut d = doc(i, 1);
                d.doc_id = format!("sn99000001_1896-07-1{i}_ed-{edition}_seq-{seq}");
                d.edition = edition;
                d.seq = seq;
                d.sort_key = 1 << 32 | u64::from(edition) << 16 | u64::from(seq);
                docs.push(d);
            }
            docs.push(doc(i, 2));
        }
        b.add_index("i", docs);
        let set = IndexSet::new(vec!["i".into()]);
        let f = Filters {
            from: usnm_core::time::date_from_day(71_000),
            to: usnm_core::time::date_from_day(71_005),
            states: vec![],
            lccns: vec!["sn99000001".into()],
            langs: vec![],
            front_only: false,
            series: Vec::new(),
        };
        for sort in [HitSort::Oldest, HitSort::Newest] {
            let page = HitsQuery {
                lccn: Some("sn99000001".into()),
                sort,
                limit: 3,
                ..HitsQuery::default()
            };
            let all = HitsQuery {
                limit: 100,
                ..page.clone()
            };
            let whole = b.browse(&set, &f, &all, None).await.unwrap();
            assert_eq!(whole.total, 12);
            let mut walked = Vec::new();
            let mut after = None;
            for _ in 0..whole.total {
                let step = b.browse(&set, &f, &page, after).await.unwrap();
                assert_eq!(step.total, whole.total - walked.len() as u64);
                walked.extend(step.hits.iter().map(|h| h.doc_id.clone()));
                match step.hits.last() {
                    Some(last) if walked.len() < whole.total as usize => {
                        after = Some(BrowseKey::of(last))
                    }
                    _ => break,
                }
            }
            let expected: Vec<String> = whole.hits.iter().map(|h| h.doc_id.clone()).collect();
            assert_eq!(walked, expected, "{sort:?}");
        }
    }
}
