//! Pages and OCR reads per language: the table `scripts/corpus/language_reads.py`
//! writes from a release's catalog and the lake's imported readings. The
//! dashboard reads the file (`--languages`) on each view and takes only the
//! fields below, so nothing else in it can reach the page.

use std::io::Read as _;
use std::path::Path;

use anyhow::{ensure, Context};
use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};

pub const SCHEMA: u32 = 1;
const MAX_BYTES: u64 = 256 * 1024;
const MAX_ROWS: usize = 64;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Row {
    pub code: String,
    pub language: String,
    pub titles: u64,
    pub pages: u64,
    pub loc_reads: u64,
    pub our_reads: u64,
    pub pages_multi: u64,
    /// Pages with a check-site line or word reading of ours; null when not
    /// looked up.
    #[serde(default)]
    pub line_pages: Option<u64>,
    pub reads_per_page: Option<f64>,
    pub first_year: Option<i32>,
    pub last_year: Option<i32>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Table {
    pub schema: u32,
    pub generated_at: String,
    pub release: String,
    /// `page_language` (each page under each language detected on it) or
    /// `title_language` (its title's catalog languages); absent in older
    /// tables, which counted the title's first language.
    #[serde(default)]
    pub counted_by: Option<String>,
    /// Pages marked without LoC text that may have it from another batch:
    /// their LoC read is not counted. Served in the JSON; the page gives
    /// every language the same table and no note of its own.
    #[serde(default)]
    pub loc_text_uncertain: Option<u64>,
    pub languages: Vec<Row>,
}

#[derive(Debug, Clone, Default, Serialize)]
pub struct LanguagesView {
    pub configured: bool,
    pub table: Option<Table>,
    pub error: Option<String>,
    pub modified: Option<DateTime<Utc>>,
}

fn plain(s: &str, max: usize) -> bool {
    !s.is_empty()
        && s.len() <= max
        && s.chars()
            .all(|c| c.is_alphanumeric() || " -_.:()".contains(c))
}

pub fn parse(body: &[u8]) -> anyhow::Result<Table> {
    let t: Table = serde_json::from_slice(body).context("not a language table")?;
    ensure!(t.schema == SCHEMA, "schema {} is not {SCHEMA}", t.schema);
    ensure!(t.languages.len() <= MAX_ROWS, "too many languages");
    ensure!(plain(&t.release, 64), "release name");
    ensure!(plain(&t.generated_at, 32), "generated_at");
    ensure!(
        t.counted_by
            .as_deref()
            .is_none_or(|c| c == "page_language" || c == "title_language"),
        "counted_by"
    );
    for r in &t.languages {
        ensure!(
            r.code.len() == 3 && r.code.bytes().all(|b| b.is_ascii_lowercase()),
            "language code"
        );
        ensure!(plain(&r.language, 40), "language name");
        ensure!(
            r.pages_multi <= r.pages,
            "{}: more pages read twice than pages",
            r.code
        );
        ensure!(
            r.line_pages.is_none_or(|n| n <= r.pages),
            "{}: more pages with line readings than pages",
            r.code
        );
        if let Some(x) = r.reads_per_page {
            ensure!(
                x.is_finite() && (0.0..=1000.0).contains(&x),
                "{}: reads per page",
                r.code
            );
        }
    }
    Ok(t)
}

pub fn read(path: Option<&Path>) -> LanguagesView {
    let Some(path) = path else {
        return LanguagesView::default();
    };
    let mut v = LanguagesView {
        configured: true,
        ..Default::default()
    };
    let got = (|| -> anyhow::Result<(Table, Option<DateTime<Utc>>)> {
        let f = std::fs::File::open(path).context("can't open the language table")?;
        let modified = f
            .metadata()
            .ok()
            .and_then(|m| m.modified().ok())
            .map(DateTime::<Utc>::from);
        let mut body = Vec::new();
        f.take(MAX_BYTES + 1).read_to_end(&mut body)?;
        ensure!(
            body.len() as u64 <= MAX_BYTES,
            "the language table is too large"
        );
        Ok((parse(&body)?, modified))
    })();
    match got {
        Ok((t, m)) => {
            v.table = Some(t);
            v.modified = m;
        }
        Err(e) => v.error = Some(format!("{e:#}")),
    }
    v
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    pub(crate) fn document() -> serde_json::Value {
        serde_json::json!({
            "schema": 1, "generated_at": "2026-11-28T20:00:00Z", "release": "pages-v20261120-1",
            "languages": [
                {"code": "pol", "language": "Polish", "titles": 18, "pages": 115334, "loc_reads": 115334,
                 "our_reads": 2, "pages_multi": 2, "reads_per_page": 1.0, "first_year": 1886, "last_year": 1971,
                 "first": "1886-01-01", "last": "1971-12-31"}
            ]
        })
    }

    #[test]
    fn a_table_parses_and_extra_fields_are_dropped() {
        let t = parse(&serde_json::to_vec(&document()).unwrap()).unwrap();
        assert_eq!(t.languages[0].language, "Polish");
        let back = serde_json::to_value(&t).unwrap();
        assert!(back["languages"][0].get("first").is_none());
    }

    #[test]
    fn markup_and_bad_numbers_are_refused() {
        let mut d = document();
        d["languages"][0]["language"] = serde_json::json!("<b>Polish</b>");
        assert!(parse(&serde_json::to_vec(&d).unwrap()).is_err());
        let mut d = document();
        d["languages"][0]["pages_multi"] = serde_json::json!(200000);
        assert!(parse(&serde_json::to_vec(&d).unwrap()).is_err());
        let mut d = document();
        d["schema"] = serde_json::json!(2);
        assert!(parse(&serde_json::to_vec(&d).unwrap()).is_err());
    }

    #[test]
    fn line_pages_and_counted_by_are_checked() {
        let mut d = document();
        d["counted_by"] = serde_json::json!("page_language");
        d["languages"][0]["line_pages"] = serde_json::json!(52);
        let t = parse(&serde_json::to_vec(&d).unwrap()).unwrap();
        assert_eq!(t.languages[0].line_pages, Some(52));
        d["languages"][0]["line_pages"] = serde_json::json!(200000);
        assert!(parse(&serde_json::to_vec(&d).unwrap()).is_err());
        let mut d = document();
        d["counted_by"] = serde_json::json!("<b>");
        assert!(parse(&serde_json::to_vec(&d).unwrap()).is_err());
    }

    #[test]
    fn no_file_configured_is_not_an_error() {
        let v = read(None);
        assert!(!v.configured && v.error.is_none());
        let v = read(Some(Path::new("/nonexistent/language-reads.json")));
        assert!(v.configured && v.error.is_some());
    }
}
