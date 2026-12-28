//! The long s of early printing, corrected for searching only (05 §5.5.7,
//! #2400).
//!
//! Until about 1800 printers set most s's inside a word as ſ, which an
//! English OCR model reads as f: a page prints "Madiſon" and its text says
//! "Madifon", so a search for Madison misses it. [`reading`] gives a page's
//! text again with the words that rule `longs-v1` changes put right. The
//! release adds it to the searched words of a page in layout 4
//! ([`usnm_core::text_layout::TextLayout::SingleWithLongS`]); the page's own
//! text is never changed, and the corrected one is never shown or exported.
//!
//! The rule was frozen before it was tested and is kept as it was, because
//! its result is known only as it is: a word of letters that has an f before
//! its last letter and is not in the dictionary becomes the first dictionary
//! word made by changing some of those f's to s, fewest changes first. On a
//! frozen sample of pages our own OCR read, about 9 of 10 words it changed
//! became the printed word. A dictionary word is never touched, so "fame"
//! printed for "same" stays unfound, and a word that is wrong after the
//! change can be found where it isn't printed.
//!
//! It was tested on one kind of page, and [`page_qualifies`] allows no other.

use std::collections::HashSet;
use std::sync::LazyLock;

use chrono::NaiveDate;
use usnm_core::page_language::{detect, Decision};

/// The rule's name, for logs.
pub const RULE: &str = "longs-v1";

/// The last day whose pages have the rule applied: the end of the 1800s
/// decade, the last one tested.
const LAST_DAY: NaiveDate = match NaiveDate::from_ymd_opt(1809, 12, 31) {
    Some(d) => d,
    None => panic!("a date"),
};

/// The engine whose reading the rule was tested on, as `ocr_source` names it.
const SOURCE: &str = "usnm-tesseract";

/// Its English profile, as a field of `ocr_engine`.
const PROFILE: &str = "profile=eng";

/// Characters taken off both ends of a word before it is looked up.
const STRIP: &[char] = &[
    '.', ',', ';', ':', '!', '?', '\'', '"', '(', ')', '[', ']', '*',
];

/// Letters a word needs, and the most f's the rule tries.
const MIN_LETTERS: usize = 3;
const MAX_F: usize = 6;

/// The dictionary: Debian's `wamerican` 2020.12.07-4, the words of letters
/// only, in lower case (`data/README.md`).
const WORDS_ZST: &[u8] = include_bytes!("../data/long-s-words.txt.zst");

static TEXT: LazyLock<String> = LazyLock::new(|| {
    let bytes = zstd::decode_all(WORDS_ZST).expect("the bundled word list decompresses");
    String::from_utf8(bytes).expect("the bundled word list is ASCII")
});

static WORDS: LazyLock<HashSet<&'static str>> = LazyLock::new(|| TEXT.lines().collect());

/// Whether the rule may be applied to a page: printed by the end of 1809,
/// read by our own Tesseract with its English profile, and detected as
/// English from its words (not only from its title's language).
pub fn page_qualifies(
    date: NaiveDate,
    ocr_source: &str,
    ocr_engine: &str,
    text: &str,
    title_languages: &[&str],
) -> bool {
    if date > LAST_DAY
        || ocr_source != SOURCE
        || !ocr_engine.split_whitespace().any(|f| f == PROFILE)
    {
        return false;
    }
    let d = detect(text, title_languages);
    d.decision == Decision::Detected && d.lang == "eng"
}

/// `text` with the words the rule changes put right, everything else as it
/// is; `None` when it changes no word. Only f's become s, so every word
/// keeps its place and its length.
pub fn reading(text: &str) -> Option<String> {
    let mut out = String::new();
    let mut copied = 0;
    for token in text.split_whitespace() {
        let word = token.trim_matches(STRIP);
        let Some(fixed) = corrected(word) else {
            continue;
        };
        // `word` is a slice of `text`, so its place is where it points.
        let at = word.as_ptr() as usize - text.as_ptr() as usize;
        out.push_str(&text[copied..at]);
        out.push_str(&fixed);
        copied = at + word.len();
    }
    if copied == 0 {
        return None;
    }
    out.push_str(&text[copied..]);
    Some(out)
}

/// The rule's form of `word`, in the word's own case; `None` when the rule
/// leaves it alone.
fn corrected(word: &str) -> Option<String> {
    if word.len() < MIN_LETTERS || !word.bytes().all(|b| b.is_ascii_alphabetic()) {
        return None;
    }
    let lower = word.to_ascii_lowercase();
    let (_, inner) = lower.as_bytes().split_last()?;
    let at: Vec<usize> = (0..inner.len()).filter(|&i| inner[i] == b'f').collect();
    if at.is_empty() || at.len() > MAX_F || WORDS.contains(lower.as_str()) {
        return None;
    }
    let changed = |places: &[usize], word: &str| -> String {
        word.char_indices()
            .map(|(i, c)| match c {
                'f' if places.contains(&i) => 's',
                'F' if places.contains(&i) => 'S',
                c => c,
            })
            .collect()
    };
    (1..=at.len())
        .flat_map(|n| combinations(&at, n))
        .find(|places| WORDS.contains(changed(places, &lower).as_str()))
        .map(|places| changed(&places, word))
}

/// The ways to take `n` of `items`, in the order the rule tries them: by the
/// first item taken, then the second, and so on.
fn combinations(items: &[usize], n: usize) -> Vec<Vec<usize>> {
    if n == 0 {
        return vec![Vec::new()];
    }
    let mut out = Vec::new();
    for (i, &first) in items.iter().enumerate() {
        for rest in combinations(&items[i + 1..], n - 1) {
            out.push(std::iter::once(first).chain(rest).collect());
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use sha2::{Digest, Sha256};

    use super::*;

    /// The rule was tested with this list: another gives other words.
    #[test]
    fn the_word_list_is_the_one_the_rule_was_tested_with() {
        let sum: String = Sha256::digest(TEXT.as_bytes())
            .iter()
            .map(|b| format!("{b:02x}"))
            .collect();
        assert_eq!(
            sum,
            "0dbabac30046fff32a2fcc1cb68c308f4b63857239e796766646c5ef04e9a29a"
        );
        assert_eq!(WORDS.len(), 73_445);
        assert!(WORDS.contains("madison") && !WORDS.contains("madifon"));
    }

    /// What the frozen rule's own code gave for these words.
    #[test]
    fn words_change_as_the_frozen_rule_changes_them() {
        for (word, want) in [
            ("Madifon", "Madison"),
            ("MADIFON", "MADISON"),
            ("Congrefs", "Congress"),
            ("congreffional", "congressional"),
            ("poffeffion", "possession"),
            ("fuccefs", "success"),
            ("fuffer", "suffer"),
            ("fufficient", "sufficient"),
            ("fatisfaction", "satisfaction"),
            ("profeffor", "professor"),
            ("himfelf", "himself"),
            ("Fome", "Some"),
            ("firft", "first"),
            ("afsefsment", "assessment"),
            ("ftates", "states"),
            ("FTATES", "STATES"),
            ("ufe", "use"),
            ("lefs", "less"),
            ("wifhes", "wishes"),
            ("fifh", "fish"),
            ("Mafs", "Mass"),
            ("Miffiffippi", "Mississippi"),
        ] {
            assert_eq!(corrected(word).as_deref(), Some(want), "{word}");
        }
        for word in [
            // Words as they are, though a long s may have been printed.
            "fame",
            "fix",
            "off",
            "STATES",
            // Nothing in the dictionary, or no f before the last letter.
            "jufticc",
            "waf",
            "Philadelphia",
            // Too short, too many f's, or not letters only.
            "of",
            "fo",
            "tf",
            "",
            "ffffffff",
            "1f",
            "houfe-keeper",
            "Chrif—tian",
        ] {
            assert_eq!(corrected(word), None, "{word}");
        }
    }

    #[test]
    fn combinations_come_in_the_rules_order() {
        assert_eq!(
            combinations(&[1, 4, 6], 2),
            [vec![1, 4], vec![1, 6], vec![4, 6]]
        );
        assert_eq!(combinations(&[1, 4], 2), [vec![1, 4]]);
        assert!(combinations(&[1], 2).is_empty());
    }

    #[test]
    fn a_text_changes_only_in_the_words_the_rule_changes() {
        let text = "  Mr. Madifon, of the\n“Houfe” faid: (perfons) of  fame é \"Congrefs.\"\n";
        let got = reading(text).unwrap();
        // Curly quotes are not taken off a word, as in the frozen rule.
        assert_eq!(
            got,
            "  Mr. Madison, of the\n“Houfe” said: (persons) of  fame é \"Congress.\"\n"
        );
        assert_eq!(got.chars().count(), text.chars().count());
        // Every word keeps its position in the index.
        let a = usnm_core::text::Analyzer::LATEST;
        let count = |t| {
            usnm_core::common_grams::index_words(t, a)
                .split(' ')
                .count()
        };
        assert_eq!(count(&got), count(text));
        assert_eq!(reading("The fame of the town."), None);
        assert_eq!(reading(""), None);
    }

    #[test]
    fn only_the_pages_the_rule_was_tested_on_qualify() {
        const ENGLISH: &str = "The city council met on Tuesday and voted for the new school. \
            The mayor said the road would bring more trade to the town. Cotton prices rose in \
            the market and the farmers were glad. The weather was fair and the roads were dry. \
            A new church will be built on Main street next spring by the people of the town.";
        const GERMAN: &str = "Die Stadt hat gestern einen neuen Bürgermeister gewählt, und die \
            Bauern sind mit dem Wetter und den Preisen auf dem Markt sehr zufrieden. Die neue \
            Kirche wird im Frühjahr gebaut, sagte der Pfarrer nach der Versammlung im Rathaus.";
        let day = |s: &str| s.parse::<NaiveDate>().unwrap();
        let ok =
            |date, source, engine, text| page_qualifies(day(date), source, engine, text, &["eng"]);
        let engine = "tesseract/5.5.1 profile=eng";
        assert!(ok("1809-12-31", "usnm-tesseract", engine, ENGLISH));
        assert!(ok("1795-05-01", "usnm-tesseract", engine, ENGLISH));
        // A later page, another engine or profile, another language, and a
        // page too short to tell the language of.
        assert!(!ok("1810-01-01", "usnm-tesseract", engine, ENGLISH));
        assert!(!ok("1795-05-01", "loc", engine, ENGLISH));
        assert!(!ok("1795-05-01", "usnm-qwen", engine, ENGLISH));
        for other in ["tesseract/5.5.1", "tesseract/5.5.1 profile=eng-lines"] {
            assert!(
                !ok("1795-05-01", "usnm-tesseract", other, ENGLISH),
                "{other}"
            );
        }
        assert!(!ok("1795-05-01", "usnm-tesseract", engine, GERMAN));
        assert!(!ok("1795-05-01", "usnm-tesseract", engine, "Philadelphia"));
    }
}
