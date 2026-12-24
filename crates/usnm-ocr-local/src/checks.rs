//! The checks on node output (12 §12.5 Step 8), cheapest first. Each
//! failure is a fixed reason code that holds none of the content.

use std::collections::HashMap;

use chrono::NaiveDate;
use sha2::{Digest, Sha256};
use usnm_ocr_contract::message::{decode_dead_letter, DeadLetter};
use usnm_overlay::NodeRow;

use super::ledger::Ledger;

/// The largest part, runs record and ALTO file read (check 1).
pub const MAX_PART_BYTES: u64 = 1024 * 1024;
pub const MAX_ALTO_BYTES: u64 = 32 * 1024 * 1024;
/// The longest text kept (check 4).
pub const MAX_TEXT_BYTES: usize = 512 * 1024;
/// The longest `ocr_engine` kept.
pub const MAX_ENGINE_CHARS: usize = 512;

/// `ocr_source` values of the engines 13 lists (`usnm-<family>`, 13
/// §13.8.1). The engine list in `ocr/engines/engines.toml` (13 §13.7.2)
/// replaces this when it lands.
///
/// `usnm-xiaomi` (Xiaomi-OCR-0 page mode, #1998) is accepted by this check but its engine is
/// `production = false` in `engines.toml`, so no page is published with it until the language
/// list in `ocr/engines/xiaomi-languages.toml` names the page's language.
///
/// `usnm-claude-haiku` rows come only from [`crate::readings`], for titles whose languages are
/// all in `ocr/engines/claude-languages.toml`.
pub const ENGINE_SOURCES: [&str; 5] = [
    "usnm-tesseract",
    "usnm-kraken",
    "usnm-doctr",
    "usnm-xiaomi",
    crate::readings::SOURCE,
];

/// `ocr/engines/xiaomi-languages.toml`: the languages Xiaomi-OCR-0 may replace LoC's text in
/// (#1997). Empty until the Science Coordinator adds `eng`.
pub const XIAOMI_LANGUAGES: &str = include_str!("../../../ocr/engines/xiaomi-languages.toml");

/// `ocr/engines/claude-languages.toml`: the title languages a Claude Haiku reading may replace
/// LoC's text in.
pub const CLAUDE_LANGUAGES: &str = include_str!("../../../ocr/engines/claude-languages.toml");

/// The languages in [`XIAOMI_LANGUAGES`] (or in `text`, a file of the same shape): the array
/// `languages` of ISO 639-3 codes.
pub fn xiaomi_languages_in(text: &str) -> Result<Vec<String>, String> {
    #[derive(serde::Deserialize)]
    #[serde(deny_unknown_fields)]
    struct File {
        schema: u32,
        languages: Vec<String>,
    }
    let f: File = toml::from_str(text).map_err(|e| e.to_string())?;
    if f.schema != 1 {
        return Err("unknown schema".into());
    }
    if let Some(bad) = f
        .languages
        .iter()
        .find(|l| l.len() != 3 || !l.bytes().all(|b| b.is_ascii_lowercase()))
    {
        return Err(format!("{bad:?} is not an ISO 639-3 code"));
    }
    Ok(f.languages)
}

/// Whether a `usnm-xiaomi` row of a title with `languages` may be accepted: every language the
/// title has is on the list, so with the list empty none is. The release does not take a
/// Xiaomi-OCR-0 page for a title it was not cleared for, whoever wrote the part.
fn xiaomi_may_read(languages: &[String]) -> bool {
    may_read(XIAOMI_LANGUAGES, languages)
}

/// The same test for a `usnm-claude-haiku` row, on [`CLAUDE_LANGUAGES`].
fn claude_may_read(languages: &[String]) -> bool {
    may_read(CLAUDE_LANGUAGES, languages)
}

fn may_read(list: &str, languages: &[String]) -> bool {
    let allowed = xiaomi_languages_in(list).unwrap_or_default();
    !languages.is_empty() && languages.iter().all(|l| allowed.contains(l))
}

/// Where scans come from: tile.loc.gov's IIIF image server (the page's
/// IIIF base, which the worker writes as `image_url`) and its storage
/// service (a batch's original JP2, which the fetcher reads since #368).
pub const IMAGE_PREFIX: &str = "https://tile.loc.gov/";

/// Check 5's test of `image_url`: a short URL on tile.loc.gov with no
/// spaces or control characters.
pub fn image_url_ok(url: &str) -> bool {
    url.starts_with(IMAGE_PREFIX)
        && url.len() <= 512
        && !url.chars().any(|c| c.is_control() || c.is_whitespace())
}

/// Why a part or dead letter was refused.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Reject {
    /// Check 1: the name isn't the worker's pattern.
    Name,
    PartTooLarge,
    AltoMissing,
    AltoTooLarge,
    /// Check 2.
    PartUnreadable,
    Rows,
    IssueMismatch,
    /// Check 3.
    NotRequested,
    BatchMismatch,
    ReasonMismatch,
    RetryAttempt,
    /// Check 4.
    TextNull,
    TextTooLarge,
    TextControl,
    TextMismatch,
    /// Check 5.
    Engine,
    EngineTag,
    Reason,
    BatchUnpublished,
    TitleUnknown,
    TitleJapanese,
    ImageUrl,
    /// Check 5, for `usnm-xiaomi` and `usnm-claude-haiku` rows: a language of the page's title is
    /// not on the engine's language list ([`XIAOMI_LANGUAGES`], [`CLAUDE_LANGUAGES`]).
    EngineLanguage,
    /// Check 6.
    Alto(usnm_alto::AltoError),
    /// Check 7: the runs record is over 1 MiB, fails the strict reader,
    /// names another run or page, or its selected row another engine.
    RunsTooLarge,
    RunsUnreadable,
    RunsMismatch,
    RunsEngine,
    /// The ALTO's column-cut re-read note (#2122) differs from the page's
    /// reservation: a note on a page not queued as a re-read, none on one
    /// that is, another list's sha256, or a part not from a BOINC import.
    ColumnCutReread,
    /// A dead letter that fails its schema.
    DeadLetter(&'static str),
}

impl Reject {
    pub fn code(self) -> String {
        let s = match self {
            Reject::Name => "name",
            Reject::PartTooLarge => "part_too_large",
            Reject::AltoMissing => "alto_missing",
            Reject::AltoTooLarge => "alto_too_large",
            Reject::PartUnreadable => "part_unreadable",
            Reject::Rows => "rows",
            Reject::IssueMismatch => "issue_mismatch",
            Reject::NotRequested => "not_requested",
            Reject::BatchMismatch => "batch_mismatch",
            Reject::ReasonMismatch => "reason_mismatch",
            Reject::RetryAttempt => "retry_attempt",
            Reject::TextNull => "text_null",
            Reject::TextTooLarge => "text_too_large",
            Reject::TextControl => "text_control",
            Reject::TextMismatch => "text_mismatch",
            Reject::Engine => "engine",
            Reject::EngineTag => "engine_tag",
            Reject::Reason => "reason",
            Reject::BatchUnpublished => "batch_unpublished",
            Reject::TitleUnknown => "title_unknown",
            Reject::TitleJapanese => "title_japanese",
            Reject::ImageUrl => "image_url",
            Reject::EngineLanguage => "engine_language",
            Reject::Alto(e) => e.code(),
            Reject::RunsTooLarge => "runs_too_large",
            Reject::RunsUnreadable => "runs_unreadable",
            Reject::RunsMismatch => "runs_mismatch",
            Reject::RunsEngine => "runs_engine",
            Reject::ColumnCutReread => "column_cut_reread",
            Reject::DeadLetter(why) => {
                // DeadLetterError's texts, as codes.
                let code: String = why
                    .chars()
                    .map(|c| if c.is_ascii_alphanumeric() { c } else { '_' })
                    .collect();
                return format!("deadletter_{code}");
            }
        };
        s.to_owned()
    }
}

/// A part's name: `pages/<lccn>_<YYYY-MM-DD>_ed-<n>.<node>.<stamp>.parquet`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PartName {
    pub lccn: String,
    pub date: NaiveDate,
    pub edition: u16,
    pub node: String,
    /// `YYYYMMDDTHHMMSSffffffZ`.
    pub stamp: String,
}

fn is_node(s: &str) -> bool {
    (1..=32).contains(&s.len()) && s.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-')
}

fn is_stamp(s: &str) -> bool {
    let b = s.as_bytes();
    b.len() == 22
        && b[..8].iter().all(u8::is_ascii_digit)
        && b[8] == b'T'
        && b[9..21].iter().all(u8::is_ascii_digit)
        && b[21] == b'Z'
}

/// Parse a part's path as the worker names it (`output_paths`).
pub fn parse_part_name(path: &str) -> Option<PartName> {
    let name = path.strip_prefix("pages/")?.strip_suffix(".parquet")?;
    let mut it = name.splitn(3, '.');
    let (issue, node, stamp) = (it.next()?, it.next()?, it.next()?);
    if !is_node(node) || !is_stamp(stamp) {
        return None;
    }
    // `<lccn>_<date>_ed-<n>`; an LCCN has no `_`.
    let (lccn, rest) = issue.split_once('_')?;
    let (date, ed) = rest.split_once("_ed-")?;
    let date = NaiveDate::parse_from_str(date, "%Y-%m-%d").ok()?;
    if date.format("%Y-%m-%d").to_string() != rest.split_once("_ed-")?.0 {
        return None;
    }
    let edition: u16 = ed.parse().ok()?;
    if edition.to_string() != ed || edition == 0 {
        return None;
    }
    // The canonical page key form for its lccn.
    usnm_core::ids::PageKey::new(lccn, date, edition, 1).ok()?;
    Some(PartName {
        lccn: lccn.to_owned(),
        date,
        edition,
        node: node.to_owned(),
        stamp: stamp.to_owned(),
    })
}

/// The ALTO path in `ocr-out` that goes with a part's row.
pub fn source_alto_path(doc_id: &str, name: &PartName) -> String {
    format!("alto/{doc_id}.{}.{}.xml", name.node, name.stamp)
}

impl PartName {
    /// `<lccn>_<YYYY-MM-DD>_ed-<n>`.
    pub fn issue(&self) -> String {
        format!(
            "{}_{}_ed-{}",
            self.lccn,
            self.date.format("%Y-%m-%d"),
            self.edition
        )
    }

    /// The node's `run_id`, `<node>.<stamp>` (13 §13.8.4).
    pub fn run_id(&self) -> String {
        format!("{}.{}", self.node, self.stamp)
    }
}

/// The runs record in `ocr-out` that goes with a part (13 §13.8.3).
pub fn source_runs_path(name: &PartName) -> String {
    usnm_ocr_contract::runs::path(&name.issue(), &name.run_id())
}

/// Check 7 on a runs record's bytes (its size passed check 1): the strict
/// reader, the part's `run_id` and `doc_id` on every row, and the
/// selected row's `ocr_engine` the part's (which check 5 passed, so it has
/// no `image=local`).
pub fn check_runs(
    bytes: Vec<u8>,
    name: &PartName,
    row: &NodeRow,
) -> Result<Vec<usnm_ocr_contract::runs::RunRecord>, Reject> {
    let rows = usnm_ocr_contract::runs::read(bytes::Bytes::from(bytes))
        .map_err(|_| Reject::RunsUnreadable)?;
    let (run_id, doc_id) = (name.run_id(), row.key.doc_id());
    if rows
        .iter()
        .any(|r| r.run_id != run_id || r.doc_id != doc_id || r.node != name.node)
    {
        return Err(Reject::RunsMismatch);
    }
    // The reader checked there is exactly one.
    let selected = rows
        .iter()
        .find(|r| r.selected)
        .ok_or(Reject::RunsMismatch)?;
    if selected.ocr_engine != row.ocr_engine || !engine_tag_ok(&selected.ocr_engine) {
        return Err(Reject::RunsEngine);
    }
    Ok(rows)
}

/// What the checks need besides the part.
#[derive(Debug, Clone, Default)]
pub struct Context {
    /// The published version's base batch names and their curated versions.
    pub published: HashMap<String, u16>,
    /// Catalog languages (MARC codes) by lccn.
    pub titles: HashMap<String, Vec<String>>,
    pub ledger: Ledger,
}

impl Context {
    pub fn title_languages(&self, lccn: &str) -> Vec<&str> {
        self.titles
            .get(lccn)
            .map(|l| l.iter().map(String::as_str).collect())
            .unwrap_or_default()
    }
}

/// Text with no control characters but newline and tab.
fn clean_text(text: &str) -> bool {
    !text
        .chars()
        .any(|c| c.is_control() && c != '\n' && c != '\t')
}

/// An `ocr_engine` value we keep: short, printable, and not from an image
/// the engine lock doesn't pin (13 §13.8.1).
fn engine_tag_ok(tag: &str) -> bool {
    !tag.is_empty()
        && tag.chars().count() <= MAX_ENGINE_CHARS
        && !tag.chars().any(char::is_control)
        && !tag.split(' ').any(|f| f == "image=local")
}

/// Whether the tag's family is a Claude one.
fn claude_tag(tag: &str) -> bool {
    tag.split(['/', ' '])
        .next()
        .is_some_and(|family| family.to_ascii_lowercase().starts_with("claude"))
}

/// Checks 2 to 5 on a part's bytes (its name and size passed check 1).
/// The ALTO's existence and checks 6 and 7 are the caller's.
pub fn check_part(name: &PartName, bytes: Vec<u8>, ctx: &Context) -> Result<NodeRow, Reject> {
    // 2: the strict reader, one row, the row's issue is the name's.
    let rows = usnm_overlay::read_node_part(bytes::Bytes::from(bytes))
        .map_err(|_| Reject::PartUnreadable)?;
    let [row] = <[NodeRow; 1]>::try_from(rows).map_err(|_| Reject::Rows)?;
    let k = &row.key;
    if k.lccn != name.lccn || k.date != name.date || k.edition != name.edition {
        return Err(Reject::IssueMismatch);
    }
    let doc_id = k.doc_id();
    // 3: asked for, with the same batch and reason.
    let queued = ctx
        .ledger
        .outstanding(&doc_id)
        .ok_or(Reject::NotRequested)?;
    if queued.batch != row.batch {
        return Err(Reject::BatchMismatch);
    }
    if queued.reason != row.loc_text {
        return Err(Reject::ReasonMismatch);
    }
    if queued
        .retry_run
        .as_deref()
        .is_some_and(|run| run != name.run_id())
    {
        return Err(Reject::RetryAttempt);
    }
    // 4: the text is what its hash and length say, and plain.
    let text = row.text.as_deref().ok_or(Reject::TextNull)?;
    if text.len() > MAX_TEXT_BYTES {
        return Err(Reject::TextTooLarge);
    }
    if !clean_text(text) {
        return Err(Reject::TextControl);
    }
    let chars = i32::try_from(text.chars().count()).unwrap_or(i32::MAX);
    let status = usnm_overlay::status_str(usnm_core::text::text_status(text));
    if Sha256::digest(text.as_bytes()).as_slice() != row.text_sha256
        || chars != row.text_chars
        || status != row.text_status
    {
        return Err(Reject::TextMismatch);
    }
    // 5: provenance, batch, title and image.
    if !ENGINE_SOURCES.contains(&row.ocr_source.as_str()) {
        return Err(Reject::Engine);
    }
    if !engine_tag_ok(&row.ocr_engine) {
        return Err(Reject::EngineTag);
    }
    // The language checks below go by the source, so the tag must agree.
    if claude_tag(&row.ocr_engine) != (row.ocr_source == crate::readings::SOURCE) {
        return Err(Reject::EngineTag);
    }
    if !matches!(row.loc_text.as_str(), "bulk" | "user") {
        return Err(Reject::Reason);
    }
    if !ctx.published.contains_key(&row.batch) {
        return Err(Reject::BatchUnpublished);
    }
    let languages = ctx.titles.get(&k.lccn).ok_or(Reject::TitleUnknown)?;
    if languages.iter().any(|l| l == "jpn") {
        return Err(Reject::TitleJapanese);
    }
    if row.ocr_source == "usnm-xiaomi" && !xiaomi_may_read(languages) {
        return Err(Reject::EngineLanguage);
    }
    if row.ocr_source == crate::readings::SOURCE && !claude_may_read(languages) {
        return Err(Reject::EngineLanguage);
    }
    if !image_url_ok(&row.image_url) {
        return Err(Reject::ImageUrl);
    }
    Ok(row)
}

/// Check 6, the column-cut re-read mark (#2122): the release serves a marked
/// read over the page's other reads, so the mark is taken only where the
/// controller asked for it. The ALTO's note must name exactly the list
/// sha256 the page's outstanding ledger row was reserved with (`ocr-enqueue
/// --column-cut-reread`, or the BOINC controller's own reservation), and a
/// marked part must come from a BOINC import (node `boinc-<12 hex>`). A page
/// reserved without a mark takes no note, and a re-read reservation is
/// settled only by its marked read.
pub fn check_reread(
    name: &PartName,
    doc_id: &str,
    alto: &[u8],
    ctx: &Context,
) -> Result<(), Reject> {
    let note = crate::pages::COLUMN_CUT_REREAD_NOTE.as_bytes();
    let named = alto.windows(note.len()).any(|w| w == note);
    let reserved = ctx
        .ledger
        .outstanding(doc_id)
        .and_then(|q| q.column_cut_reread.as_deref());
    match reserved {
        None if named => Err(Reject::ColumnCutReread),
        None => Ok(()),
        Some(list) => {
            let boinc = name.node.strip_prefix("boinc-").is_some_and(|id| {
                id.len() == 12 && id.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
            });
            if boinc && crate::pages::column_cut_reread(alto).as_deref() == Some(list) {
                Ok(())
            } else {
                Err(Reject::ColumnCutReread)
            }
        }
    }
}

/// Check 6: the ALTO, with `usnm-alto`'s bounded reader.
pub fn check_alto(bytes: &[u8]) -> Result<usnm_alto::AltoPage, Reject> {
    let limits = usnm_alto::Limits {
        max_bytes: MAX_ALTO_BYTES as usize,
        ..usnm_alto::Limits::default()
    };
    usnm_alto::check(bytes, &limits).map_err(Reject::Alto)
}

/// A dead letter's text, checked (v1 or v2, unknown fields refused, every
/// field in its format; #338's rules).
pub fn check_dead_letter(text: &str) -> Result<DeadLetter, Reject> {
    decode_dead_letter(text).map_err(|e| Reject::DeadLetter(e.0))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// #2122: the re-read mark is taken only where the page's reservation
    /// names that list, and only from a BOINC import.
    #[test]
    fn the_re_read_mark_must_match_the_reservation() {
        let a = "a".repeat(64);
        let b = "b".repeat(64);
        let doc = "sn83045462_1890-05-03_ed-1_seq-7";
        let alto = |list: Option<&str>| {
            let note = list
                .map(|v| {
                    format!(
                        "<fileIdentifier fileIdentifierLocation=\"{}\">{v}</fileIdentifier>",
                        crate::pages::COLUMN_CUT_REREAD_NOTE
                    )
                })
                .unwrap_or_default();
            format!("<alto><Description>{note}</Description></alto>").into_bytes()
        };
        let ctx = |reserved: Option<&str>| {
            let mut ledger = Ledger::default();
            ledger.queued.insert(
                doc.into(),
                crate::ledger::Queued {
                    doc_id: doc.into(),
                    batch: "b".into(),
                    batch_version: 1,
                    reason: "bulk".into(),
                    language: "eng".into(),
                    plan: "p".into(),
                    attempt: 1,
                    request_day: None,
                    queued_at: chrono::Utc::now(),
                    retry_message_at: None,
                    retry_run: None,
                    column_cut_reread: reserved.map(str::to_owned),
                    message_score: None,
                },
            );
            Context {
                published: HashMap::new(),
                titles: HashMap::new(),
                ledger,
            }
        };
        let boinc = parse_part_name(
            "pages/sn83045462_1890-05-03_ed-1.boinc-0123456789ab.20261220T000000000000Z.parquet",
        )
        .expect("part name");
        let node = PartName {
            node: "node1".into(),
            ..boinc.clone()
        };
        let ok = |name: &PartName, list: Option<&str>, reserved: Option<&str>| {
            check_reread(name, doc, &alto(list), &ctx(reserved)).is_ok()
        };
        assert!(ok(&boinc, None, None));
        assert!(ok(&node, None, None));
        assert!(ok(&boinc, Some(&a), Some(&a)));
        // A forged note on an ordinary reservation, from any producer.
        assert!(!ok(&node, Some(&a), None));
        assert!(!ok(&boinc, Some(&a), None));
        // Another list, or none, against a re-read reservation: an old whole-page
        // read doesn't settle it.
        assert!(!ok(&boinc, Some(&b), Some(&a)));
        assert!(!ok(&boinc, None, Some(&a)));
        // A node's part never carries the mark, even the right one.
        assert!(!ok(&node, Some(&a), Some(&a)));
        assert_eq!(Reject::ColumnCutReread.code(), "column_cut_reread");
    }

    #[test]
    fn xiaomi_language_list_is_empty_and_gates_every_title() {
        assert_eq!(
            xiaomi_languages_in(XIAOMI_LANGUAGES).unwrap(),
            Vec::<String>::new()
        );
        assert!(!xiaomi_may_read(&["eng".to_owned()]));
        assert!(!xiaomi_may_read(&[]));
        let listed = "schema = 1\nlanguages = [\"eng\"]\n";
        assert_eq!(xiaomi_languages_in(listed).unwrap(), vec!["eng".to_owned()]);
        assert!(xiaomi_languages_in("schema = 1\nlanguages = [\"EN\"]\n").is_err());
        assert!(xiaomi_languages_in("schema = 2\nlanguages = []\n").is_err());
        assert!(xiaomi_languages_in("schema = 1\nlanguages = []\nx = 1\n").is_err());
        assert_eq!(Reject::EngineLanguage.code(), "engine_language");
    }

    #[test]
    fn claude_reads_only_titles_whose_languages_were_all_checked() {
        let of =
            |l: &[&str]| claude_may_read(&l.iter().map(|s| (*s).to_owned()).collect::<Vec<_>>());
        assert!(of(&["fin"]));
        assert!(of(&["spa", "eng"]));
        assert!(!of(&[]));
        for held in ["ger", "jpn", "yid", "srp", "chr", "nor"] {
            assert!(!of(&[held]), "{held}");
            assert!(!of(&["eng", held]), "eng+{held}");
        }
    }

    #[test]
    fn xiaomi_is_an_engine_source_and_alto_v4_with_processing_refs_passes() {
        assert!(ENGINE_SOURCES.contains(&"usnm-xiaomi"));
        let alto = r#"<?xml version="1.0" encoding="UTF-8"?>
<alto xmlns="http://www.loc.gov/standards/alto/ns-v4#"><Description><MeasurementUnit>pixel</MeasurementUnit><sourceImageInformation><fileName>https://tile.loc.gov/x</fileName></sourceImageInformation><Processing ID="PROC_X"><processingCategory>contentGeneration</processingCategory></Processing></Description><Layout><Page ID="P1" WIDTH="100" HEIGHT="100" PHYSICAL_IMG_NR="1"><PrintSpace><TextBlock ID="b.1" PROCESSINGREFS="PROC_X"><TextLine><String CONTENT="a"/></TextLine></TextBlock></PrintSpace></Page></Layout></alto>"#;
        let page = check_alto(alto.as_bytes()).unwrap();
        assert_eq!(page.version, usnm_alto::AltoVersion::V4);
    }

    #[test]
    fn image_urls_are_on_tile_loc_gov() {
        for ok in [
            "https://tile.loc.gov/image-services/iiif/service:ndnp:mdu:batch_mdu_garlic_ver02:data:sn83045081:0029602241A:1904072901:0812",
            "https://tile.loc.gov/storage-services/service/ndnp/mdu/batch_mdu_garlic_ver02/data/sn83045081/0029602241A/1904072901/0812.jp2",
        ] {
            assert!(image_url_ok(ok), "{ok}");
        }
        for bad in [
            "https://evil.example/x",
            "https://tile.loc.gov.evil.example/x",
            "http://tile.loc.gov/x",
            "https://tile.loc.gov/a b",
        ] {
            assert!(!image_url_ok(bad), "{bad}");
        }
    }
}
