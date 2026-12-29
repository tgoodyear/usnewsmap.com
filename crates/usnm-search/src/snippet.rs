//! Snippets of a page's stored text (#126), the same for every backend:
//! up to [`MAX_FRAGMENTS`] fragments around the query's matches, HTML-escaped
//! with only `<mark>` as markup. Built in the API from the text Quickwit
//! already returns with each hit, so its single short fragment per field
//! (which its REST API can't lengthen) no longer decides what readers see.

use usnm_core::query::{Node, Term};
use usnm_core::text::{fold, index_tokens, MAX_TOKEN_CHARS, REMOVE_LONG_BYTES, USNM_TEXT};
use usnm_core::text_layout::TextLayout;

use crate::memory::{as_analyzed, eval_scored, term_matches, word_matches, Scoring};
use crate::{
    mark_html, SnippetLength, MATCHED_IN_LOC, MATCHED_IN_LONG_S, SNIPPETS_FROM_AMERICAN_STORIES,
    SNIPPETS_FROM_LOC_ORIGINAL,
};

/// Fragments per page.
pub const MAX_FRAGMENTS: usize = 3;
/// Characters of context on each side of a match, about a line of print:
/// [`SnippetLength::Standard`]'s.
pub const CONTEXT: usize = 80;

/// A page's own text, and the same words with their long-s misreads corrected
/// where the index searches them too (#2400): `long_s` is `text` with some
/// letters `f` made `s` and nothing else changed, so both have the same
/// characters at the same positions but for those.
#[derive(Debug, Clone, Copy)]
pub struct OwnText<'a> {
    pub text: &'a str,
    pub long_s: Option<&'a str>,
    /// How the search that found the page ran. It decides which texts match
    /// and whether the page is found without `long_s`: a NEAR search of three or more words
    /// matches differently when the hits are sorted by relevance.
    pub scoring: Scoring,
}

impl<'a> From<&'a str> for OwnText<'a> {
    fn from(text: &'a str) -> Self {
        Self {
            text,
            long_s: None,
            scoring: Scoring::Off,
        }
    }
}

impl<'a> From<&'a String> for OwnText<'a> {
    fn from(text: &'a String) -> Self {
        text.as_str().into()
    }
}

impl<'a> OwnText<'a> {
    /// The corrected words, only on a layout that searches them.
    fn kept_long_s(self, layout: TextLayout) -> Option<&'a str> {
        self.long_s.filter(|_| layout.keeps_long_s())
    }

    /// The page's text with its corrected words only where the query needs
    /// them: the texts as read, taken together as the engine takes them,
    /// don't match without. [`page_snippets`] and [`matched_in`] both ask
    /// here, so they always agree.
    fn where_needed(
        self,
        text_as: Option<&str>,
        text_loc: Option<&str>,
        query: &Node,
        layout: TextLayout,
    ) -> Self {
        let long_s = self.kept_long_s(layout).filter(|_| {
            let as_read: Vec<Vec<Option<String>>> = [
                Some(self.text),
                text_as,
                kept_loc_original(text_loc, layout),
            ]
            .into_iter()
            .flatten()
            .map(|t| searched_words(t, layout))
            .collect();
            let as_read: Vec<&[Option<String>]> = as_read.iter().map(Vec::as_slice).collect();
            !eval_scored(&as_analyzed(query), &as_read, self.scoring)
        });
        Self { long_s, ..self }
    }
}

/// A text's words as the searched field of `layout` holds them, by position.
fn searched_words(text: &str, layout: TextLayout) -> Vec<Option<String>> {
    index_tokens(text, USNM_TEXT)
        .into_iter()
        .map(|w| w.and_then(|w| single_keeps(w, layout)))
        .collect()
}

/// One word as the analyzer counts positions: its folded token, or `None`
/// for an over-long OCR run the index drops but still counts as a position
/// ([`indexed`]), and its character range in the text.
struct Word {
    token: Option<String>,
    start: usize,
    end: usize,
}

/// A word as the searched field of `layout` holds it (05 §5.5.7): on
/// `text` and `text_as` (layout 1) `None` for 255 bytes or more as split
/// ([`index_tokens`], #286), on `text_all` (every later layout) also for a
/// folded word over [`MAX_TOKEN_CHARS`].
fn indexed(raw: &str, layout: TextLayout) -> Option<String> {
    (raw.len() < REMOVE_LONG_BYTES)
        .then(|| fold(raw, USNM_TEXT))
        .and_then(|t| single_keeps(t, layout))
}

/// `None` for a word the one searched field of `layout` drops (over
/// [`MAX_TOKEN_CHARS`]).
fn single_keeps(word: String, layout: TextLayout) -> Option<String> {
    (!layout.searches_one_field() || word.chars().count() <= MAX_TOKEN_CHARS).then_some(word)
}

/// The text's words as the searched field of `layout` splits and folds
/// them, with positions.
fn words(chars: &[char], layout: TextLayout) -> Vec<Word> {
    let mut out = Vec::new();
    let mut i = 0;
    while i < chars.len() {
        if !chars[i].is_alphanumeric() {
            i += 1;
            continue;
        }
        let start = i;
        while i < chars.len() && chars[i].is_alphanumeric() {
            i += 1;
        }
        let raw: String = chars[start..i].iter().collect();
        // A dropped run keeps its position, so a phrase can't match across it.
        out.push(Word {
            token: indexed(&raw, layout),
            start,
            end: i,
        });
    }
    out
}

/// What to mark: a word matching a term, or an exact phrase as a whole.
enum Pattern {
    Term(Term),
    Phrase(Vec<String>),
}

fn patterns(query: &Node) -> Vec<Pattern> {
    let mut out = Vec::new();
    let mut stack = vec![query];
    while let Some(node) = stack.pop() {
        // A fraction read with a slash is marked as a whole, as the phrase it
        // is (`611/2` for `61½`, #1067).
        out.extend(
            usnm_core::query::also_phrases(node)
                .into_iter()
                .map(Pattern::Phrase),
        );
        match node {
            Node::Term(t) => out.push(Pattern::Term(t.clone())),
            Node::Phrase { terms, slop: 0 } => out.push(Pattern::Phrase(terms.clone())),
            // A NEAR phrase's words can be far apart: mark them one by one.
            Node::Phrase { terms, .. } => out.extend(terms.iter().map(|t| {
                Pattern::Term(Term {
                    text: t.clone(),
                    fuzzy: 0,
                    prefix: false,
                    wildcard: false,
                    ocr: false,
                })
            })),
            Node::And(c) | Node::Or(c) | Node::AtLeast { of: c, .. } => stack.extend(c),
            Node::Not(_) => {}
        }
    }
    out
}

/// Character ranges of the matches, sorted and merged.
fn matches(words: &[Word], patterns: &[Pattern]) -> Vec<(usize, usize)> {
    let mut hits = Vec::new();
    for p in patterns {
        match p {
            Pattern::Term(t) => hits.extend(
                words
                    .iter()
                    .filter(|w| w.token.as_deref().is_some_and(|tok| term_matches(t, tok)))
                    .map(|w| (w.start, w.end)),
            ),
            Pattern::Phrase(terms) if !terms.is_empty() => {
                for run in words.windows(terms.len()) {
                    if run
                        .iter()
                        .zip(terms)
                        .all(|(w, t)| w.token.as_deref().is_some_and(|tok| word_matches(t, tok)))
                    {
                        hits.push((run[0].start, run[terms.len() - 1].end));
                    }
                }
            }
            Pattern::Phrase(_) => {}
        }
    }
    merge(hits)
}

/// Character ranges sorted, with those that touch or overlap made one.
fn merge(mut hits: Vec<(usize, usize)>) -> Vec<(usize, usize)> {
    hits.sort_unstable();
    let mut merged: Vec<(usize, usize)> = Vec::new();
    for (s, e) in hits {
        match merged.last_mut() {
            Some(last) if s <= last.1 => last.1 = last.1.max(e),
            _ => merged.push((s, e)),
        }
    }
    merged
}

/// Move `at` back to the start of the word it falls in.
fn word_start(chars: &[char], mut at: usize) -> usize {
    while at > 0
        && at < chars.len()
        && chars[at - 1].is_alphanumeric()
        && chars[at].is_alphanumeric()
    {
        at -= 1;
    }
    at
}

/// Move `at` forward to the end of the word it falls in.
fn word_end(chars: &[char], mut at: usize) -> usize {
    while at > 0
        && at < chars.len()
        && chars[at - 1].is_alphanumeric()
        && chars[at].is_alphanumeric()
    {
        at += 1;
    }
    at
}

/// Up to [`MAX_FRAGMENTS`] fragments of `text`, with `context` characters
/// either side of the matches of the query's positive words and phrases:
/// exact phrases marked as a whole, a NEAR phrase's words one by one, prefix,
/// wildcard and fuzzy terms on each word they match. A number with a fraction (`61½`) is also marked where
/// OCR read it with a slash (`611/2`, `61 1/2`), as a whole (#1067). Matches
/// closer together than `context` share a fragment, and fragments never
/// overlap. Line breaks (columns) become spaces; a fragment that doesn't
/// reach the text's start or end is marked with `…`. The words
/// are matched as the engine matches them: the text's as `usnm_text` reads
/// them, the query's analyzed again ([`as_analyzed`]), so with any analyzer
/// version the marks land on the words the engine found (#168), and with
/// either text layout on the words its searched field holds.
///
/// A match in the words with their long-s misreads corrected ([`OwnText`],
/// #2400) is marked at the same place in `text`, which is the text shown:
/// a search for Madison marks the `Madifon` that was read.
pub fn text_snippets<'a>(
    text: impl Into<OwnText<'a>>,
    query: &Node,
    layout: TextLayout,
    context: usize,
) -> Vec<String> {
    let own = text.into();
    let spaced = |t: &str| -> Vec<char> {
        t.chars()
            .map(|c| if c.is_whitespace() { ' ' } else { c })
            .collect()
    };
    let chars = spaced(own.text);
    let patterns = patterns(&as_analyzed(query));
    let mut hits = matches(&words(&chars, layout), &patterns);
    if let Some(long_s) = own.kept_long_s(layout) {
        let read = spaced(long_s);
        // Places in one are places in the other only while both have the
        // same number of characters, as every reading does.
        if read.len() == chars.len() {
            hits.extend(matches(&words(&read, layout), &patterns));
            hits = merge(hits);
        }
    }
    let mut out = Vec::new();
    let mut covered = 0;
    let mut k = 0;
    while k < hits.len() && out.len() < MAX_FRAGMENTS {
        let (s, _) = hits[k];
        let from = word_start(&chars, s.saturating_sub(context).max(covered)).max(covered);
        let mut pieces: Vec<(bool, String)> = Vec::new();
        if from > 0 {
            pieces.push((false, "… ".to_owned()));
        }
        let mut at = from;
        // Take every match that starts within the context of the last one.
        while k < hits.len() && hits[k].0 <= at.max(s) + context {
            let (hs, he) = hits[k];
            if hs > at {
                pieces.push((false, chars[at..hs].iter().collect()));
            }
            pieces.push((true, chars[hs..he].iter().collect()));
            at = he;
            k += 1;
        }
        let to = word_end(&chars, (at + context).min(chars.len()));
        if to > at {
            pieces.push((false, chars[at..to].iter().collect()));
        }
        if to < chars.len() {
            pieces.push((false, " …".to_owned()));
        }
        covered = to;
        // Collapse the spaces OCR leaves between columns.
        let pieces: Vec<(bool, String)> = pieces
            .into_iter()
            .map(|(m, s)| (m, collapse_spaces(&s)))
            .collect();
        let borrowed: Vec<(bool, &str)> = pieces.iter().map(|(m, s)| (*m, s.as_str())).collect();
        out.push(mark_html(&borrowed));
    }
    out
}

/// The texts of a page that `layout` keeps beside its own: LoC's original
/// text only where the layout keeps it (#925), so a caller can pass what
/// the index stores whatever the layout.
fn kept_loc_original(text_loc: Option<&str>, layout: TextLayout) -> Option<&str> {
    text_loc.filter(|_| layout.keeps_loc_original())
}

/// A page's snippets and, when they aren't from the page's own text, where
/// they come from (05 §5.5.4): its `text` first (LoC's, or our OCR's where it
/// replaced LoC's); when the query marks nothing there and the search covers
/// American Stories' text (`american_stories`), that text's, from
/// [`SNIPPETS_FROM_AMERICAN_STORIES`]; when it marks nothing in either and
/// the layout keeps LoC's original text of the page (`text_loc`, #925),
/// that text's, from [`SNIPPETS_FROM_LOC_ORIGINAL`]. Matches in the page's
/// words with their long-s misreads corrected are marked in its own `text`
/// ([`text_snippets`]), so those snippets have no other source. They are
/// marked only where [`matched_in`] says `long_s`, so a hit never shows a
/// corrected match without saying so. Both backends
/// use it, with as much context as `length` asks for.
pub fn page_snippets<'a>(
    text: impl Into<OwnText<'a>>,
    text_as: Option<&str>,
    text_loc: Option<&str>,
    query: &Node,
    american_stories: bool,
    layout: TextLayout,
    length: SnippetLength,
) -> (Vec<String>, Option<&'static str>) {
    let context = length.context(CONTEXT);
    let page = text.into().where_needed(text_as, text_loc, query, layout);
    let own = text_snippets(page, query, layout, context);
    if !own.is_empty() {
        return (own, None);
    }
    let others = [
        (
            text_as.filter(|_| american_stories),
            SNIPPETS_FROM_AMERICAN_STORIES,
        ),
        (
            kept_loc_original(text_loc, layout),
            SNIPPETS_FROM_LOC_ORIGINAL,
        ),
    ];
    for (other, source) in others {
        if let Some(other) = other {
            let snippets = text_snippets(other, query, layout, context);
            if !snippets.is_empty() {
                return (snippets, Some(source));
            }
        }
    }
    (own, None)
}

/// Which of a page's texts the query matches (05 §5.5.4), from the texts
/// the hit already carries for its snippets: [`MATCHED_IN_LOC`] when the
/// page's own `text` matches the whole query on its own,
/// [`SNIPPETS_FROM_AMERICAN_STORIES`] when American Stories' text does, and
/// [`SNIPPETS_FROM_LOC_ORIGINAL`] when LoC's original text of a page our OCR
/// replaced it on does (#925). A page found only by taking a word from each
/// of several texts (`a b` with `a` in one and `b` in the other) lists them
/// all. [`MATCHED_IN_LONG_S`], the page's own text with its long-s misreads
/// corrected (#2400), is listed when and only when the page isn't found
/// without the corrections: its texts as read, together, don't match. It can
/// stand next to `loc`, as in `(lords -war) OR president` where the page's
/// own text has `lords`, another text has `war`, and `president` is there
/// only corrected. Evaluated as the memory backend evaluates the search that
/// found the page ([`OwnText::scoring`]), so a page listed without `loc` is one a search of the page's own text alone
/// doesn't find: the pages `/v1/aggregate` counts in
/// `total.american_stories_only`, on a layout where that can be searched.
/// Both backends use it. The texts are read as the searched field of
/// `layout` holds them ([`indexed`]).
pub fn matched_in<'a>(
    text: impl Into<OwnText<'a>>,
    text_as: Option<&str>,
    text_loc: Option<&str>,
    query: &Node,
    layout: TextLayout,
) -> Vec<&'static str> {
    let own = text.into().where_needed(text_as, text_loc, query, layout);
    let others = [
        (own.kept_long_s(layout), MATCHED_IN_LONG_S),
        (text_as, SNIPPETS_FROM_AMERICAN_STORIES),
        (
            kept_loc_original(text_loc, layout),
            SNIPPETS_FROM_LOC_ORIGINAL,
        ),
    ];
    let texts: Vec<(&'static str, &str)> = std::iter::once((MATCHED_IN_LOC, own.text))
        .chain(
            others
                .into_iter()
                .filter_map(|(t, source)| t.map(|t| (source, t))),
        )
        .collect();
    if texts.len() == 1 {
        return vec![MATCHED_IN_LOC];
    }
    let query = as_analyzed(query);
    let texts: Vec<(&'static str, bool)> = texts
        .into_iter()
        .map(|(source, t)| {
            let words = searched_words(t, layout);
            (
                source,
                eval_scored(&query, &[words.as_slice()], own.scoring),
            )
        })
        .collect();
    // None alone: a word from each of several texts.
    let none = !texts.iter().any(|(_, matches)| *matches);
    texts
        .into_iter()
        .filter(|(source, matches)| none || *matches || *source == MATCHED_IN_LONG_S)
        .map(|(source, _)| source)
        .collect()
}

/// Characters of a page's opening excerpt when it is listed without a
/// query (#274): two lines of print, as a fragment around a match is.
pub const OPENING: usize = 2 * CONTEXT;

/// A page listed without a query (`/v1/hits?lccn=…` with no `q`, #274):
/// at most the first [`OPENING`] characters of its text, cut before the
/// word the limit falls in (or at the limit when that word is the first, as
/// an over-long OCR run can be), with columns' line breaks and runs of spaces as one space, `…` when the
/// text goes on, and HTML-escaped with no `<mark>`. No fragment for a page
/// with no text. Both backends use it, on the text the hit already carries.
pub fn opening_snippet(text: &str) -> Vec<String> {
    // Whitespace is made one space before the cut is chosen, so a long run
    // of spaces or line breaks in the OCR neither spends the budget nor
    // leaves `…` after nothing but trailing whitespace.
    let chars: Vec<char> = text
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
        .chars()
        .collect();
    if chars.is_empty() {
        return Vec::new();
    }
    // Back to the start of the word the limit falls in, never forward: an
    // OCR run with no break can go on for most of a page, and the excerpt
    // must stay within the limit whatever the text.
    let limit = OPENING.min(chars.len());
    let to = match word_start(&chars, limit) {
        0 => limit,
        start => start,
    };
    let mut excerpt = chars[..to].iter().collect::<String>().trim_end().to_owned();
    if to < chars.len() {
        excerpt.push_str(" …");
    }
    vec![mark_html(&[(false, excerpt.as_str())])]
}

fn collapse_spaces(s: &str) -> String {
    let mut out = String::with_capacity(s.len());
    let mut space = false;
    for c in s.chars() {
        if c == ' ' {
            if !space {
                out.push(' ');
            }
            space = true;
        } else {
            out.push(c);
            space = false;
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    use usnm_core::query::parse;

    fn snip(text: &str, q: &str) -> Vec<String> {
        text_snippets(text, &parse(q).unwrap(), TextLayout::Separate, CONTEXT)
    }

    #[test]
    fn long_snippets_show_three_times_the_context() {
        // `lead` and `tail` are about 150 characters from the match: past
        // a standard snippet's context, within a long one's.
        let filler = "far ".repeat(36);
        let text = format!(
            "{}lead {filler}gold {filler}tail{}",
            "far ".repeat(60),
            " far".repeat(60)
        );
        let q = parse("gold").unwrap();
        let of = |length| {
            let (snippets, _) =
                page_snippets(&text, None, None, &q, false, TextLayout::Separate, length);
            assert_eq!(snippets.len(), 1, "{snippets:?}");
            snippets[0].clone()
        };
        let standard = of(SnippetLength::Standard);
        assert!(
            !standard.contains("lead") && !standard.contains("tail"),
            "{standard}"
        );
        let long = of(SnippetLength::Long);
        assert!(long.contains("lead") && long.contains("tail"), "{long}");
        assert!(long.starts_with("… ") && long.ends_with(" …"), "{long}");
    }

    #[test]
    fn an_opening_excerpt_is_the_first_words_escaped_and_unmarked() {
        assert_eq!(
            opening_snippet("  The <Bee>\n\nOmaha  & Co."),
            ["The &lt;Bee&gt; Omaha &amp; Co."]
        );
        assert!(opening_snippet("").is_empty());
        assert!(opening_snippet(" \n ").is_empty());
        // A long text is cut between words, within the limit.
        let long = format!("{} tail", "word ".repeat(40));
        let cut = &opening_snippet(&long)[0];
        assert!(cut.ends_with("word …"), "{cut}");
        assert!(cut.chars().count() <= OPENING + 2, "{cut}");
        // The word the limit falls in is left out, not finished.
        let lead = "a".repeat(OPENING - 5);
        assert_eq!(
            opening_snippet(&format!("{lead} straddling words")),
            [format!("{lead} …")]
        );
        // An over-long OCR run after the first word is left out whole, and
        // one that starts the text is cut at the limit.
        let run = "x".repeat(100_000);
        assert_eq!(opening_snippet(&format!("The {run} y")), ["The …"]);
        assert_eq!(
            opening_snippet(&format!("{run} y")),
            [format!("{} …", "x".repeat(OPENING))]
        );
    }

    #[test]
    fn an_opening_excerpt_counts_a_run_of_whitespace_as_one_space() {
        // A long run of spaces and line breaks takes one character of the
        // budget, so the words after it are still in the excerpt.
        let gap = format!("{}{}", " ".repeat(OPENING * 3), "\n".repeat(OPENING));
        assert_eq!(
            opening_snippet(&format!("The{gap}Omaha\t\t\tBee")),
            ["The Omaha Bee"]
        );
        let words = "word ".repeat(OPENING / 5 - 2);
        let spaced = format!("lead{gap}{words}end");
        let want = format!("lead {words}end");
        assert!(want.chars().count() <= OPENING, "{want}");
        assert_eq!(opening_snippet(&spaced), [want]);
        // Trailing whitespace, however long, is not more text: no `…`.
        assert_eq!(
            opening_snippet(&format!("The Omaha Bee{}", " \n".repeat(OPENING * 2))),
            ["The Omaha Bee"]
        );
        let full = "x".repeat(OPENING);
        assert_eq!(
            opening_snippet(&format!("{full}{}", "\n ".repeat(OPENING))),
            [full.as_str()]
        );
        // Only the text after the cut makes `…`.
        assert_eq!(
            opening_snippet(&format!("{full}{} y", "\n".repeat(50))),
            [format!("{full} …")]
        );
    }

    #[test]
    fn marks_words_and_escapes_everything_else() {
        assert_eq!(
            snip("a <b> cross of Gold, & more", "gold"),
            ["a &lt;b&gt; cross of <mark>Gold</mark>, &amp; more"]
        );
    }

    #[test]
    fn marks_an_exact_phrase_as_a_whole_and_not_its_words_alone() {
        assert_eq!(
            snip(
                "gold here, and a cross\nof  gold there",
                "\"cross of gold\""
            ),
            ["gold here, and a <mark>cross of gold</mark> there"]
        );
    }

    #[test]
    fn marks_near_words_prefixes_and_fuzzy_matches_but_not_excluded_words() {
        assert_eq!(
            snip(
                "Bryan spoke; crucify mankind upon silver",
                "\"bryan mankind\"~5 cruci* mankimd~1 -silver"
            ),
            ["<mark>Bryan</mark> spoke; <mark>crucify</mark> <mark>mankind</mark> upon silver"]
        );
    }

    #[test]
    fn marks_each_word_a_wildcard_matches() {
        assert_eq!(
            snip(
                "The President and the Presidency, the Presidents; presi",
                "presi?ent*"
            ),
            ["The <mark>President</mark> and the Presidency, the <mark>Presidents</mark>; presi"]
        );
        assert_eq!(
            snip("Washington, Washinton, Washi. ton", "washi*ton"),
            ["<mark>Washington</mark>, <mark>Washinton</mark>, Washi. ton"]
        );
    }

    #[test]
    fn marks_each_ocr_spelling_and_each_item_of_at_least() {
        assert_eq!(
            snip(
                "The Presldent, the prefident and the presidents",
                "president~ocr"
            ),
            ["The <mark>Presldent</mark>, the <mark>prefident</mark> and the presidents"]
        );
        assert_eq!(
            snip(
                "gold and silver, not bryan",
                "2 OF (gold silver bryan) -orator"
            ),
            ["<mark>gold</mark> and <mark>silver</mark>, not <mark>bryan</mark>"]
        );
    }

    #[test]
    fn marks_what_the_engine_finds_for_a_version_1_query() {
        // With analyzer version 1, `½` is `1⁄2`, which the engine reads as
        // the phrase "1 2" (#168): the mark lands on `1/2`.
        let q = usnm_core::query::parse_with("½", usnm_core::text::Analyzer::V1).unwrap();
        assert_eq!(
            text_snippets("Oats closed 1/2 lower", &q, TextLayout::Separate, CONTEXT),
            ["Oats closed <mark>1/2</mark> lower"]
        );
        assert!(
            text_snippets("Wheat closed ½ higher", &q, TextLayout::Separate, CONTEXT).is_empty()
        );
    }

    #[test]
    fn marks_a_fraction_read_with_a_slash_as_a_whole() {
        // `61½` is also found as OCR prints it (#1067), and the mark covers
        // the whole spelling, not its digits one by one.
        let text = "Wheat 61½, then 61 1/2, then 611/2, then 61 and 1/2, then 62½.";
        assert_eq!(
            snip(text, "61½"),
            [
                "Wheat <mark>61½</mark>, then <mark>61 1/2</mark>, then <mark>611/2</mark>, \
              then 61 and 1/2, then 62½."
            ]
        );
        // A bare fraction is the glyph alone; so is a NEAR phrase.
        assert_eq!(
            snip("Wheat ½, then 1/2.", "½"),
            ["Wheat <mark>½</mark>, then 1/2."]
        );
        assert_eq!(
            snip("Wheat 61½, then wheat 611/2.", r#""wheat 61½"~2"#),
            ["<mark>Wheat</mark> <mark>61½</mark>, then <mark>wheat</mark> 611/2."]
        );
        // A phrase is marked as a whole in either spelling.
        assert_eq!(
            snip(text, r#""then 61½""#),
            [
                "Wheat 61½, <mark>then 61 1/2</mark>, <mark>then 611/2</mark>, \
              then 61 and 1/2, then 62½."
            ]
        );
        // An exclusion marks nothing.
        assert_eq!(
            snip("Wheat 611/2 and gold", "gold -61½"),
            ["Wheat 611/2 and <mark>gold</mark>"]
        );
    }

    #[test]
    fn folds_like_the_index() {
        assert_eq!(
            snip("the Ñoño café", "nono cafe"),
            ["the <mark>Ñoño</mark> <mark>café</mark>"]
        );
    }

    #[test]
    fn gives_up_to_three_fragments_with_ellipses_on_word_boundaries() {
        let filler = |n: usize| vec!["word"; n].join(" ");
        let text = [
            filler(40),
            "gold".into(),
            filler(60),
            "gold".into(),
            filler(60),
            "gold".into(),
            filler(60),
            "gold".into(),
            filler(10),
        ]
        .join(" ");
        let s = snip(&text, "gold");
        assert_eq!(s.len(), MAX_FRAGMENTS);
        for f in &s {
            assert_eq!(f.matches("<mark>gold</mark>").count(), 1, "{f}");
            assert!(f.starts_with("… word") && f.ends_with("word …"), "{f}");
        }
    }

    #[test]
    fn a_dropped_ocr_run_breaks_a_phrase() {
        // A run of 41 to 254 bytes is a word of `text`, and one of 255 or
        // more is dropped; both keep their positions (#286).
        for run in ["x".repeat(41), "x".repeat(254), "x".repeat(255)] {
            assert!(snip(&format!("cross {run} of gold"), "\"cross of gold\"").is_empty());
            assert_eq!(
                snip(&format!("{run} gold"), "gold"),
                [format!("{run} <mark>gold</mark>")]
            );
        }
        // A prefix reaches the first, as on `text`.
        let (kept, dropped) = ("y".repeat(254), "z".repeat(255));
        assert_eq!(
            snip(&format!("{kept} {dropped}"), "yyyyy* zzzzz*"),
            [format!("<mark>{kept}</mark> {dropped}")]
        );
        // On layout 2, `text_all` drops words over 40 characters, so a
        // prefix marks none of them, and an OR's other branch found the page.
        let q = parse("gold OR yyyyy*").unwrap();
        let long = "y".repeat(41);
        let text = format!("{long} gold");
        assert_eq!(
            text_snippets(&text, &q, TextLayout::Single, CONTEXT),
            [format!("{long} <mark>gold</mark>")]
        );
        assert_eq!(
            text_snippets(&text, &q, TextLayout::Separate, CONTEXT),
            [format!("<mark>{long}</mark> <mark>gold</mark>")]
        );
        let q = parse("yyyyy*").unwrap();
        assert!(text_snippets(&long, &q, TextLayout::Single, CONTEXT).is_empty());
        assert_eq!(
            matched_in("gold", Some(&long), None, &q, TextLayout::Separate),
            [SNIPPETS_FROM_AMERICAN_STORIES]
        );
        assert_eq!(
            matched_in("gold", Some(&long), None, &q, TextLayout::Single),
            [MATCHED_IN_LOC, SNIPPETS_FROM_AMERICAN_STORIES]
        );
    }

    #[test]
    fn nearby_matches_share_a_fragment() {
        let s = snip("gold and silver and gold again", "gold silver");
        assert_eq!(
            s,
            ["<mark>gold</mark> and <mark>silver</mark> and <mark>gold</mark> again"]
        );
    }

    #[test]
    fn no_match_no_fragment() {
        assert!(snip("nothing here", "gold").is_empty());
        assert!(snip("gold", "silver -gold").is_empty());
    }

    #[test]
    fn american_stories_text_only_when_loc_text_marks_nothing() {
        let q = parse("bryan").unwrap();
        let loc = "the boy orator spoke";
        let american = "BRYAN AT CHICAGO the boy orator spoke";
        // Off: LoC's text only.
        assert_eq!(
            page_snippets(
                loc,
                Some(american),
                None,
                &q,
                false,
                TextLayout::Separate,
                SnippetLength::Standard
            ),
            (Vec::new(), None)
        );
        assert_eq!(
            page_snippets(
                loc,
                Some(american),
                None,
                &q,
                true,
                TextLayout::Separate,
                SnippetLength::Standard
            ),
            (
                vec!["<mark>BRYAN</mark> AT CHICAGO the boy orator spoke".to_owned()],
                Some(SNIPPETS_FROM_AMERICAN_STORIES)
            )
        );
        // A match in LoC's text keeps its snippets.
        let q = parse("orator").unwrap();
        assert_eq!(
            page_snippets(
                loc,
                Some(american),
                None,
                &q,
                true,
                TextLayout::Separate,
                SnippetLength::Standard
            ),
            (vec!["the boy <mark>orator</mark> spoke".to_owned()], None)
        );
        // Nothing in either text, or no second text.
        let q = parse("silver").unwrap();
        assert_eq!(
            page_snippets(
                loc,
                Some(american),
                None,
                &q,
                true,
                TextLayout::Separate,
                SnippetLength::Standard
            ),
            (Vec::new(), None)
        );
        assert_eq!(
            page_snippets(
                loc,
                None,
                None,
                &q,
                true,
                TextLayout::Separate,
                SnippetLength::Standard
            ),
            (Vec::new(), None)
        );
    }

    #[test]
    fn matched_in_names_the_texts_that_match_the_whole_query() {
        let m = |q: &str, loc: &str, american: Option<&str>| {
            matched_in(
                loc,
                american,
                None,
                &parse(q).unwrap(),
                TextLayout::Separate,
            )
        };
        let loc = "a cross of goid, said the boy orator";
        let american = "BRYAN AT CHICAGO a cross of gold, said the boy oratar";
        assert_eq!(m("cross", loc, Some(american)), ["loc", "american_stories"]);
        assert_eq!(m("orator", loc, Some(american)), ["loc"]);
        assert_eq!(m("gold", loc, Some(american)), ["american_stories"]);
        assert_eq!(
            m(r#""cross of gold""#, loc, Some(american)),
            ["american_stories"]
        );
        // Every word of the query in one text: `boy` is in both, `gold` in one.
        assert_eq!(m("boy gold", loc, Some(american)), ["american_stories"]);
        // A word from each text: neither matches alone, so both are listed.
        assert_eq!(
            m("bryan orator", loc, Some(american)),
            ["loc", "american_stories"]
        );
        // An empty LoC text (a page only American Stories has text for).
        assert_eq!(m("gold", "", Some(american)), ["american_stories"]);
        // No American Stories text: LoC's.
        assert_eq!(m("orator", loc, None), ["loc"]);
    }

    // Our OCR's text with a line of the next column inside the sentence, and
    // LoC's original text of the same page (#925).
    const OURS: &str =
        "waren auf dem Wege Dubnaue, Jowa. ben ist ersichtlich nach Mailand begriffen";
    const LOC_ORIGINAL: &str = "waren auf dem Wege nach Mailand begriffen";

    #[test]
    fn loc_original_snippets_only_when_nothing_else_marks() {
        let layout = TextLayout::SingleWithLoc;
        let american = Some("BRYAN AT CHICAGO the boy orator spoke");
        // Ours marks the word: its snippets, whatever else matches.
        let q = parse("Mailand").unwrap();
        let (snippets, source) = page_snippets(
            OURS,
            None,
            Some(LOC_ORIGINAL),
            &q,
            true,
            layout,
            SnippetLength::Standard,
        );
        assert_eq!(source, None);
        assert!(snippets[0].contains("<mark>Mailand</mark>"), "{snippets:?}");
        assert!(snippets[0].contains("Dubnaue"), "{snippets:?}");
        // The phrase is only in LoC's original text.
        let q = parse(r#""Wege nach Mailand""#).unwrap();
        assert_eq!(
            page_snippets(
                OURS,
                None,
                Some(LOC_ORIGINAL),
                &q,
                true,
                layout,
                SnippetLength::Standard
            ),
            (
                vec!["waren auf dem <mark>Wege nach Mailand</mark> begriffen".to_owned()],
                Some(SNIPPETS_FROM_LOC_ORIGINAL)
            )
        );
        // American Stories' text comes before LoC's original.
        let q = parse("bryan").unwrap();
        let both = page_snippets(
            OURS,
            american,
            Some("bryan was here"),
            &q,
            true,
            layout,
            SnippetLength::Standard,
        );
        assert_eq!(both.1, Some(SNIPPETS_FROM_AMERICAN_STORIES));
        let q = parse("here").unwrap();
        let both = page_snippets(
            OURS,
            american,
            Some("bryan was here"),
            &q,
            true,
            layout,
            SnippetLength::Standard,
        );
        assert_eq!(both.1, Some(SNIPPETS_FROM_LOC_ORIGINAL));
        // With American Stories' text left out of the search it isn't marked.
        let q = parse("bryan").unwrap();
        assert_eq!(
            page_snippets(
                OURS,
                american,
                Some("bryan was here"),
                &q,
                false,
                layout,
                SnippetLength::Standard
            ),
            (
                vec!["<mark>bryan</mark> was here".to_owned()],
                Some(SNIPPETS_FROM_LOC_ORIGINAL)
            )
        );
        // Nothing marks in any text.
        let q = parse("silver").unwrap();
        assert_eq!(
            page_snippets(
                OURS,
                american,
                Some(LOC_ORIGINAL),
                &q,
                true,
                layout,
                SnippetLength::Standard
            ),
            (Vec::new(), None)
        );
    }

    #[test]
    fn a_layout_without_the_original_text_ignores_it() {
        // Layouts 1 and 2 never index the text, so a stray `text_loc` on a
        // document changes neither snippets nor `matched_in`.
        let q = parse(r#""Wege nach Mailand""#).unwrap();
        for layout in [TextLayout::Separate, TextLayout::Single] {
            assert_eq!(
                page_snippets(
                    OURS,
                    None,
                    Some(LOC_ORIGINAL),
                    &q,
                    true,
                    layout,
                    SnippetLength::Standard
                ),
                (Vec::new(), None)
            );
            assert_eq!(
                matched_in(OURS, None, Some(LOC_ORIGINAL), &q, layout),
                [MATCHED_IN_LOC]
            );
        }
    }

    #[test]
    fn matched_in_names_the_original_text_beside_ours_and_american_stories() {
        let m = |q: &str, american: Option<&str>, original: Option<&str>| {
            matched_in(
                OURS,
                american,
                original,
                &parse(q).unwrap(),
                TextLayout::SingleWithLoc,
            )
        };
        let american = Some("BRYAN AT CHICAGO the boy orator spoke");
        // Words in ours and in LoC's original, or in the original alone.
        assert_eq!(
            m("Mailand", None, Some(LOC_ORIGINAL)),
            ["loc", "loc_original"]
        );
        assert_eq!(
            m(r#""Wege nach Mailand""#, None, Some(LOC_ORIGINAL)),
            ["loc_original"]
        );
        assert_eq!(m("Dubnaue", None, Some(LOC_ORIGINAL)), ["loc"]);
        // Three texts, each found alone.
        assert_eq!(
            m("bryan", american, Some(LOC_ORIGINAL)),
            ["american_stories"]
        );
        assert_eq!(
            m("waren", american, Some(LOC_ORIGINAL)),
            ["loc", "loc_original"]
        );
        assert_eq!(
            m(r#""auf dem Wege""#, american, Some(LOC_ORIGINAL)),
            ["loc", "loc_original"]
        );
        // A word from each of two texts: neither matches alone, all are listed.
        assert_eq!(
            m("Dubnaue bryan", american, Some(LOC_ORIGINAL)),
            ["loc", "american_stories", "loc_original"]
        );
        // No original text: ours, as before.
        assert_eq!(m("Mailand", None, None), ["loc"]);
        assert_eq!(m("bryan", american, None), ["american_stories"]);
        // An original text with no word in common with the query.
        assert_eq!(m("Dubnaue", None, Some("")), ["loc"]);
    }

    // An early page as our OCR read it, and with its long-s misreads
    // corrected (#2400).
    const EARLY: &str = "Mr. Madifon,  the Prefident,\nfaid the bill was juft. Houfe of Lords";
    const CORRECTED: &str = "Mr. Madison,  the President,\nsaid the bill was just. House of Lords";

    fn early(long_s: Option<&str>) -> OwnText<'_> {
        OwnText {
            text: EARLY,
            long_s,
            scoring: Scoring::Off,
        }
    }

    #[test]
    fn long_s_matches_are_marked_in_the_text_as_read() {
        let snip = |q: &str, original: Option<&str>, layout| {
            page_snippets(
                early(Some(CORRECTED)),
                None,
                original,
                &parse(q).unwrap(),
                true,
                layout,
                SnippetLength::Standard,
            )
        };
        let four = TextLayout::SingleWithLongS;
        let own = |s: &str| (vec![s.to_owned()], None);
        // The word as read is shown, and the page's own text is the source.
        assert_eq!(
            snip("madison", None, four),
            own("Mr. <mark>Madifon</mark>, the Prefident, faid the bill was juft. Houfe of Lords")
        );
        // A phrase whose words the engine read both ways, across a line.
        assert_eq!(
            snip(r#""president said the bill""#, None, four),
            own("Mr. Madifon, the <mark>Prefident, faid the bill</mark> was juft. Houfe of Lords")
        );
        // The spelling as read is still found, once.
        assert_eq!(
            snip("president (madifon OR madison OR lords)", None, four),
            own("Mr. <mark>Madifon</mark>, the <mark>Prefident</mark>, faid the bill was juft. Houfe of <mark>Lords</mark>")
        );
        // Not needed: the text as read has a match, or LoC's original does.
        assert_eq!(
            snip("madison OR lords", None, four),
            own("Mr. Madifon, the Prefident, faid the bill was juft. Houfe of <mark>Lords</mark>")
        );
        assert_eq!(
            snip("madison", Some("Mr. Madison"), four),
            (
                vec!["Mr. <mark>Madison</mark>".to_owned()],
                Some(SNIPPETS_FROM_LOC_ORIGINAL)
            )
        );
        // The layout before it never reads the corrected words.
        assert_eq!(
            snip("madison", Some("Mr. Madison"), TextLayout::SingleWithLoc),
            (
                vec!["Mr. <mark>Madison</mark>".to_owned()],
                Some(SNIPPETS_FROM_LOC_ORIGINAL)
            )
        );
        // A reading of another length has no places in this text.
        assert!(text_snippets(
            early(Some("Mr Madison")),
            &parse("madison").unwrap(),
            four,
            CONTEXT
        )
        .is_empty());
    }

    #[test]
    fn long_s_words_decide_as_the_search_that_found_the_page_ran() {
        // LoC's text has the three words near each other as counts and hits
        // by date match them, but not as hits by relevance do (05 §5.6).
        let q = parse(r#""madison spoke today"~2"#).unwrap();
        let loc = Some("Madison x x spoke x x today");
        let layout = TextLayout::SingleWithLongS;
        let own = |scoring| OwnText {
            text: "Madifon spoke today",
            long_s: Some("Madison spoke today"),
            scoring,
        };
        let hit = |scoring| {
            let (snippets, _) = page_snippets(
                own(scoring),
                None,
                loc,
                &q,
                true,
                layout,
                SnippetLength::Standard,
            );
            let matched = matched_in(own(scoring), None, loc, &q, layout);
            (snippets[0].contains("<mark>Madifon</mark>"), matched)
        };
        assert_eq!(hit(Scoring::On), (true, vec![MATCHED_IN_LONG_S]));
        assert_eq!(hit(Scoring::Off), (false, vec![SNIPPETS_FROM_LOC_ORIGINAL]));
    }

    #[test]
    fn matched_in_names_the_long_s_words_only_where_they_decide() {
        let m = |q: &str, original: Option<&str>, layout| {
            matched_in(
                early(Some(CORRECTED)),
                None,
                original,
                &parse(q).unwrap(),
                layout,
            )
        };
        let four = TextLayout::SingleWithLongS;
        assert_eq!(m("madison", None, four), [MATCHED_IN_LONG_S]);
        assert_eq!(m("madison lords", None, four), [MATCHED_IN_LONG_S]);
        // Both match: the page's own text is enough.
        assert_eq!(m("lords", None, four), [MATCHED_IN_LOC]);
        assert_eq!(m("madifon", None, four), [MATCHED_IN_LOC]);
        assert_eq!(
            m("madison", Some("Madison"), four),
            [SNIPPETS_FROM_LOC_ORIGINAL]
        );
        // The page's own text matches alone, but the page isn't found by it:
        // another text has the excluded word.
        assert_eq!(
            m("(lords -war) OR president", Some("war"), four),
            [MATCHED_IN_LOC, MATCHED_IN_LONG_S]
        );
        assert_eq!(
            m("(lords -war) OR president", Some("peace"), four),
            [MATCHED_IN_LOC]
        );
        // One word from each, and one of them only corrected: all are listed.
        assert_eq!(
            m("madifon madison", None, four),
            [MATCHED_IN_LOC, MATCHED_IN_LONG_S]
        );
        assert_eq!(
            m("madifon president", Some("Madison"), four),
            [
                MATCHED_IN_LOC,
                MATCHED_IN_LONG_S,
                SNIPPETS_FROM_LOC_ORIGINAL
            ]
        );
        // One word from each, with no correction needed: LoC's original has
        // the word our text has only corrected.
        assert_eq!(
            m("madifon madison", Some("Madison"), four),
            [MATCHED_IN_LOC, SNIPPETS_FROM_LOC_ORIGINAL]
        );
        assert_eq!(
            m("madison", None, TextLayout::SingleWithLoc),
            [MATCHED_IN_LOC]
        );
    }
}
