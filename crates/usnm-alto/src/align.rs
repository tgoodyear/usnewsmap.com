//! Boxes for a reading that has none, taken from another reader's words.
//!
//! Qwen, Xiaomi-OCR and other text-only readers return a crop's text without saying where each
//! word is. [`align`] matches those words, in reading order, to the words of a reader that has
//! boxes (Tesseract, say) and gives each matched word that reader's box. It follows five rules:
//!
//! 1. The text is never changed.
//! 2. A word with no match gets no box. No box is made up by dividing the space between words.
//! 3. One box is never split between two words. Two boxes on one line may be joined for one word.
//! 4. If under [`MIN_SHARE`] of the words match, the two readings are probably not of the same
//!    text, and no word gets a box.
//! 5. The caller stores the boxes as aligned, with the name and version of the reader they came
//!    from. An aligned box says where the other reader saw the word, so it can't be used to rate
//!    the text reader's own sense of position.
//!
//! Words are compared as lowercase NFKC letters, digits and combining marks, with a long s as an s.
//! The matching is a weighted sequence alignment: of all pairings that keep both orders, it takes
//! the one with the highest sum of similarity times letters, so a long word outweighs a chance
//! match on a short one.

use std::borrow::Cow;

use unicode_normalization::char::is_combining_mark;
use unicode_normalization::UnicodeNormalization;

use crate::model::Rect;

/// Below this share of words matched, no word gets a box. On 198 regions read by two readers, 90%
/// passed; paired with another region's words, 0.3% did.
pub const MIN_SHARE: f64 = 0.4;

/// The most word pairs [`align`] compares. A dense whole page is about 10,000 words a side.
pub const MAX_PAIRS: usize = 100_000_000;

/// The most letter comparisons, joined boxes included. A dense whole page is about 60,000 letters
/// a side, and words of very different lengths are never compared.
pub const MAX_LETTER_PAIRS: usize = 5_000_000_000;

/// A longer word is never matched, which bounds the work on text without spaces.
pub const MAX_LETTERS: usize = 100;

/// A word that has a box, in its reader's reading order.
///
/// The box must be the word's own. A [`Word`](crate::model::Word) of a page whose granularity is
/// not [`Granularity::Word`](crate::model::Granularity::Word) can carry the box of its line, block
/// or page; don't make sources from such a page.
#[derive(Debug, Clone, PartialEq)]
pub struct Source<'a> {
    pub text: &'a str,
    pub rect: Rect,
    /// The word's line. Two words are joined only when this is the same.
    pub line: usize,
}

/// A word of the text and the box it was given.
#[derive(Debug, Clone, PartialEq)]
pub struct Placed {
    /// The word's place in `text.split_whitespace()`.
    pub word: usize,
    pub rect: Rect,
    /// The [`Source::line`] the box came from.
    pub line: usize,
}

#[derive(Debug, Clone, Default, PartialEq)]
pub struct Aligned {
    /// The words given a box, in reading order. Empty when [`Aligned::share`] is under
    /// [`MIN_SHARE`].
    pub words: Vec<Placed>,
    /// Words with at least one letter or digit: those that could have a box.
    pub total: usize,
    /// Words matched over `total`, before the [`MIN_SHARE`] test; 0 when there are none.
    pub share: f64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, thiserror::Error)]
#[error("too much text to align")]
pub struct TooLarge;

/// The part of a word that is compared. A combining mark counts with the letter before it, so a
/// word of marks alone, like one of punctuation, comes out empty. Stops once past
/// [`MAX_LETTERS`]: a word that long is never matched, so the rest needn't be kept.
fn letters(word: &str) -> Vec<char> {
    let mut out = Vec::new();
    // Composed again after lowercasing: `J̌` has no single character, but `ǰ` has.
    for c in word.nfkc().flat_map(char::to_lowercase).nfc() {
        // Some marks, such as Hebrew points, are also alphabetic.
        let mark = is_combining_mark(c);
        if (mark && !out.is_empty()) || (!mark && c.is_alphanumeric()) {
            match c {
                'ſ' => out.push('s'),
                'ς' => out.push('σ'),
                // In capitals `ß` is printed as `SS`.
                'ß' => out.extend(['s', 's']),
                c => out.push(c),
            }
            if out.len() > MAX_LETTERS {
                break;
            }
        }
    }
    out
}

/// The share of the longer word's letters that may differ, in tenths: for one word and one box,
/// and for one word and two joined boxes.
const PAIR: usize = 4;
const JOIN: usize = 2;

/// Whether words of `a` and `b` letters can match. The distance is at least the difference in
/// length, so other pairs need no letter comparisons.
fn comparable(a: usize, b: usize, tenths: usize) -> bool {
    let longest = a.max(b);
    a > 0 && b > 0 && longest <= MAX_LETTERS && 10 * a.abs_diff(b) <= tenths * longest
}

/// How many words have each length up to [`MAX_LETTERS`].
fn lengths<'a>(words: impl Iterator<Item = &'a [char]>) -> [usize; MAX_LETTERS + 1] {
    let mut count = [0; MAX_LETTERS + 1];
    for w in words {
        if let Some(n) = count.get_mut(w.len()) {
            *n += 1;
        }
    }
    count
}

/// The letter comparisons it takes to compare every pair that can match.
fn comparisons(words: &[usize], boxes: &[usize], tenths: usize) -> usize {
    let mut sum = 0usize;
    for (a, n) in words.iter().enumerate() {
        for (b, m) in boxes.iter().enumerate() {
            if comparable(a, b, tenths) {
                sum = sum.saturating_add((n * a).saturating_mul(m * b));
            }
        }
    }
    sum
}

/// The edit distance of `a` and `b`, with `row` as working space.
fn distance(a: &[char], b: &[char], row: &mut Vec<usize>) -> usize {
    row.clear();
    row.extend(0..=b.len());
    for (i, x) in a.iter().enumerate() {
        let mut diagonal = row[0];
        row[0] = i + 1;
        for (j, y) in b.iter().enumerate() {
            let substituted = diagonal + usize::from(x != y);
            diagonal = row[j + 1];
            row[j + 1] = substituted.min(row[j] + 1).min(diagonal + 1);
        }
    }
    row[b.len()]
}

/// Similarity (1 less the distance over the longer length) times the letters of `a`, when at most
/// `tenths` tenths of the longer word differ.
fn weight(a: &[char], b: &[char], tenths: usize, row: &mut Vec<usize>) -> Option<f32> {
    if !comparable(a.len(), b.len(), tenths) {
        return None;
    }
    let longest = a.len().max(b.len());
    let d = distance(a, b, row);
    (10 * d <= tenths * longest).then_some((1.0 - d as f32 / longest as f32) * a.len() as f32)
}

/// How the best alignment of two prefixes ends.
#[derive(Clone, Copy, PartialEq, Eq)]
enum Step {
    SkipWord,
    SkipBox,
    /// One word, one box: at most 4 letters in 10 differ.
    Pair,
    /// One word, two boxes of one line: at most 2 letters in 10 differ.
    Join,
}

/// Give the words of `text` the boxes of `boxes`. See the module's rules.
pub fn align(text: &str, boxes: &[Source<'_>]) -> Result<Aligned, TooLarge> {
    let words: Vec<Vec<char>> = text.split_whitespace().map(letters).collect();
    let boxes: Vec<(&Source<'_>, Vec<char>)> = boxes
        .iter()
        .map(|b| (b, letters(b.text)))
        .filter(|(_, l)| !l.is_empty())
        .collect();
    let total = words.iter().filter(|w| !w.is_empty()).count();
    if total == 0 || boxes.is_empty() {
        return Ok(Aligned {
            total,
            ..Aligned::default()
        });
    }
    let width = boxes.len() + 1;
    if words.len().saturating_mul(width) > MAX_PAIRS {
        return Err(TooLarge);
    }
    // joined[j]: the letters of boxes j and j + 1, when they share a line and could match a word.
    let joined: Vec<Cow<'_, [char]>> = boxes
        .windows(2)
        .map(|p| {
            if p[0].0.line == p[1].0.line && p[0].1.len() + p[1].1.len() <= MAX_LETTERS {
                Cow::Owned([p[0].1.as_slice(), p[1].1.as_slice()].concat())
            } else {
                Cow::Borrowed(&[][..])
            }
        })
        .collect();
    let by_length = lengths(words.iter().map(Vec::as_slice));
    let pairs = lengths(boxes.iter().map(|(_, l)| l.as_slice()));
    let joins = lengths(joined.iter().map(AsRef::as_ref));
    let work =
        comparisons(&by_length, &pairs, PAIR).saturating_add(comparisons(&by_length, &joins, JOIN));
    if work > MAX_LETTER_PAIRS {
        return Err(TooLarge);
    }

    let mut steps = vec![Step::SkipBox; words.len() * width];
    let mut above = vec![0f32; width];
    let mut best = vec![0f32; width];
    let mut row = Vec::new();
    for (i, w) in words.iter().enumerate() {
        for j in 1..width {
            let (mut score, mut step) = (above[j], Step::SkipWord);
            let mut offer = |s: f32, k: Step| {
                if s > score {
                    (score, step) = (s, k);
                }
            };
            offer(best[j - 1], Step::SkipBox);
            if let Some(x) = weight(w, &boxes[j - 1].1, PAIR, &mut row) {
                offer(above[j - 1] + x, Step::Pair);
            }
            if j > 1 {
                if let Some(x) = weight(w, &joined[j - 2], JOIN, &mut row) {
                    offer(above[j - 2] + x, Step::Join);
                }
            }
            best[j] = score;
            steps[i * width + j] = step;
        }
        std::mem::swap(&mut above, &mut best);
    }

    let mut placed = Vec::new();
    let (mut i, mut j) = (words.len(), boxes.len());
    while i > 0 && j > 0 {
        let b = boxes[j - 1].0;
        match steps[(i - 1) * width + j] {
            Step::SkipWord => i -= 1,
            Step::SkipBox => j -= 1,
            Step::Pair => {
                placed.push(Placed {
                    word: i - 1,
                    rect: b.rect,
                    line: b.line,
                });
                (i, j) = (i - 1, j - 1);
            }
            Step::Join => {
                placed.push(Placed {
                    word: i - 1,
                    rect: boxes[j - 2].0.rect.union(&b.rect),
                    line: b.line,
                });
                (i, j) = (i - 1, j - 2);
            }
        }
    }
    placed.reverse();
    let share = placed.len() as f64 / total as f64;
    if share < MIN_SHARE {
        placed.clear();
    }
    Ok(Aligned {
        words: placed,
        total,
        share,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Words ten pixels apart, five to a line.
    fn page(text: &str) -> Vec<Source<'_>> {
        text.split_whitespace()
            .enumerate()
            .map(|(i, text)| Source {
                text,
                rect: rect(i, i),
                line: i / 5,
            })
            .collect()
    }

    /// From the start of word `a` to the end of word `b`.
    fn rect(a: usize, b: usize) -> Rect {
        Rect::new(10.0 * a as f64, 0.0, 10.0 * b as f64 + 8.0, 5.0)
    }

    fn placed(a: &Aligned) -> Vec<(usize, Rect)> {
        a.words.iter().map(|p| (p.word, p.rect)).collect()
    }

    const FOX: &str = "the quick brown fox jumps over the lazy dog and the cat sat down";

    #[test]
    fn the_same_words_take_their_own_boxes() {
        let a = align(FOX, &page(FOX)).unwrap();
        assert_eq!((a.total, a.share), (14, 1.0));
        let want: Vec<_> = (0..14).map(|i| (i, rect(i, i))).collect();
        assert_eq!(placed(&a), want);
        assert_eq!(a.words[5].line, 1);
    }

    #[test]
    fn a_word_the_other_reader_lacks_gets_no_box() {
        let a = align("the quick brown fox zzzzzz jumps over", &page(FOX)).unwrap();
        assert_eq!(a.total, 7);
        let words: Vec<_> = a.words.iter().map(|p| p.word).collect();
        assert_eq!(words, [0, 1, 2, 3, 5, 6]);
        assert_eq!(a.words[4].rect, rect(4, 4), "jumps keeps its own box");
    }

    #[test]
    fn a_misread_word_still_matches() {
        let a = align("Tlie quick, brovvn fox", &page("the quick brown fox")).unwrap();
        // "tlie" is 2 edits from "the" over 4 letters: too far. "brovvn" is 2 over 6.
        assert_eq!(
            placed(&a),
            [(1, rect(1, 1)), (2, rect(2, 2)), (3, rect(3, 3))]
        );
    }

    #[test]
    fn two_boxes_join_only_on_one_line() {
        let mut p = page("quick brown fox");
        let a = align("quickbrown fox", &p).unwrap();
        assert_eq!(placed(&a), [(0, rect(0, 1)), (1, rect(2, 2))]);
        p[0].line = 9;
        let a = align("quickbrown fox", &p).unwrap();
        assert_eq!(placed(&a), [(1, rect(2, 2))]);
    }

    #[test]
    fn one_box_is_never_split() {
        let a = align("quick brown", &page("quickbrown")).unwrap();
        assert!(a.words.is_empty());
        let a = align("un believable", &page("unbelievable")).unwrap();
        assert_eq!(placed(&a), [(1, rect(0, 0))]);
    }

    #[test]
    fn different_text_gets_no_boxes() {
        let a = align(
            "completely different words here and entirely",
            &page("alpha beta and gamma"),
        )
        .unwrap();
        assert!(a.words.is_empty());
        assert!(a.share > 0.0 && a.share < MIN_SHARE, "{}", a.share);
    }

    #[test]
    fn letters_are_compared_without_case_marks_or_long_s() {
        let a = align("— Poſt, OFFICE. ﬁne", &page("post office | fine")).unwrap();
        assert_eq!((a.total, a.share), (3, 1.0));
        assert_eq!(
            placed(&a),
            [(1, rect(0, 0)), (2, rect(1, 1)), (3, rect(3, 3))]
        );
        // The same word in capitals and in small letters.
        for (capitals, small) in [
            ("DASS", "daß"),
            ("STRAẞE", "straße"),
            ("J\u{30c}", "\u{1f0}"),
        ] {
            assert_eq!(letters(capitals), letters(small), "{small}");
        }
        // A combining mark is part of its letter.
        assert_ne!(letters("שָׁ"), letters("ש"));
    }

    #[test]
    fn marks_without_a_letter_are_not_a_word() {
        let a = align("one \u{301} \u{301} \u{5b8} \u{301} two", &page("one two")).unwrap();
        assert_eq!((a.total, a.share), (2, 1.0));
        assert_eq!(placed(&a), [(0, rect(0, 0)), (5, rect(1, 1))]);
    }

    #[test]
    fn empty_and_oversized_input() {
        assert_eq!(align("", &page(FOX)).unwrap(), Aligned::default());
        let a = align("one two", &[]).unwrap();
        assert_eq!((a.words.len(), a.total, a.share), (0, 2, 0.0));
        let long = "x".repeat(MAX_LETTERS + 1);
        assert!(align(&long, &page(&long)).unwrap().words.is_empty());
        let many = "a ".repeat(10_001);
        assert_eq!(align(&many, &page(&many)), Err(TooLarge));
        // Few enough words, but too many letters in them.
        let wide = format!("{} ", "x".repeat(MAX_LETTERS)).repeat(1_000);
        assert_eq!(align(&wide, &page(&wide)), Err(TooLarge));
        // The pairs alone are within the limit; the joined boxes put it over.
        let text = format!("{} ", "x".repeat(80)).repeat(1_000);
        let half = format!("{} ", "x".repeat(50)).repeat(1_250);
        assert_eq!(align(&text, &page(&half)), Err(TooLarge));
    }

    #[test]
    fn only_words_that_can_match_count_as_work() {
        let of = |n: usize, len: usize| {
            let w = vec!['x'; len];
            lengths(std::iter::repeat_n(w.as_slice(), n))
        };
        assert_eq!(comparisons(&of(3, 10), &of(2, 8), PAIR), 3 * 10 * 2 * 8);
        // Too different in length, or too long.
        assert_eq!(comparisons(&of(3, 10), &of(2, 5), PAIR), 0);
        assert_eq!(comparisons(&of(3, 101), &of(2, 100), PAIR), 0);
        // 1,000 words of 80 letters and 1,250 boxes of 50: the limit, before any joining.
        assert_eq!(
            comparisons(&of(1_000, 80), &of(1_250, 50), PAIR),
            MAX_LETTER_PAIRS
        );
    }

    #[test]
    fn a_long_word_is_kept_only_to_the_limit() {
        assert_eq!(letters(&"x".repeat(5_000)).len(), MAX_LETTERS + 1);
        assert_eq!(letters("ΛΟΓΟΣ"), letters("λογος"));
    }
}
