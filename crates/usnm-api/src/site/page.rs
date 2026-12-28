//! The server-rendered head and text of `/page/<doc_id>` (#2026): the
//! newspaper, place, date and page in the title, the start of the text in
//! the description, the bare `/page/<doc_id>` as the canonical URL, and the
//! page's whole text in the static content crawlers read before (or
//! without) the app.
//!
//! A page is indexable only at its canonical address and only when the
//! release holds text for it: parameter variants and pages without text
//! carry `noindex`.

use chrono::{Datelike, NaiveDate};
use usnm_core::ids::{PageKey, PSU_BATCH_PREFIX};
use usnm_core::page_id::{PageId, Source};

use super::escape_html;
use super::head::{self, Head};
use crate::refdata::RefData;
use crate::routes::page_text::PlainText;

/// The longest description, in characters, before the ellipsis.
const DESCRIPTION_CHARS: usize = 155;
/// The most text put in the static content, in bytes: a dense page holds
/// about this much, and a crawler reads no further.
const TEXT_BYTES: usize = 100_000;
/// About how long a paragraph of the static text is, in bytes. ALTO lines
/// carry no paragraph breaks this view keeps, so it breaks the text into
/// readable runs at line ends.
const PARAGRAPH_BYTES: usize = 800;

/// The site path a page is indexed at: a LoC page by its bare `doc_id`,
/// any other by its source-qualified id. Matches `pagePath` in
/// web/src/route.ts.
pub(super) fn canonical_path(id: &PageId) -> String {
    let doc = match id.source() {
        Source::Loc => id.local().to_owned(),
        _ => id.to_string(),
    };
    let encoded: String = form_urlencoded::byte_serialize(doc.as_bytes()).collect();
    format!("/page/{}", encoded.replace("%3A", ":"))
}

/// What the page's head and heading say about it.
pub(super) struct Label {
    /// "The Evening Star (Washington, DC), December 3, 1932, page 14".
    pub(super) name: String,
    /// The newspaper's title alone, when the snapshot knows it.
    paper: Option<String>,
}

pub(super) fn label(key: &PageKey, rd: &RefData) -> Label {
    let date = long_date(key.date);
    let Some(title) = rd.titles.get(&key.lccn) else {
        return Label {
            name: format!("Newspaper page {}, {date}", key.seq),
            paper: None,
        };
    };
    let place_id = title
        .place_periods
        .iter()
        .find(|p| p.from.is_none_or(|f| f <= key.date) && p.to.is_none_or(|t| key.date <= t))
        .map_or(title.place_id.as_str(), |p| p.place_id.as_str());
    let place = rd
        .place(place_id)
        .map(|p| format!(" ({}, {})", p.name, p.state))
        .unwrap_or_default();
    Label {
        name: format!("{}{place}, {date}, page {}", title.name, key.seq),
        paper: Some(title.name.clone()),
    }
}

/// "December 3, 1932".
fn long_date(date: NaiveDate) -> String {
    format!("{} {}, {}", date.format("%B"), date.day(), date.year())
}

/// The page's lines as running text: a word hyphenated across a line end
/// (a letter, a hyphen, and a letter starting the next line) is joined, and
/// every other line end is a space, so `1896-` / `97` keeps its hyphen.
pub(super) fn running_text(lines: &[String]) -> String {
    let mut text = String::new();
    for line in lines {
        let line = line.trim();
        if line.is_empty() {
            continue;
        }
        let mut end = text.chars().rev();
        let broken = end.next() == Some('-')
            && end.next().is_some_and(char::is_alphabetic)
            && line.chars().next().is_some_and(char::is_alphabetic);
        if broken {
            text.pop();
        } else if !text.is_empty() {
            text.push(' ');
        }
        text.push_str(line);
    }
    text
}

/// The head of a page with text.
pub(super) fn head(label: &Label, text: &str) -> Head {
    let start: String = text.chars().take(DESCRIPTION_CHARS).collect();
    let start = if start.len() < text.len() {
        // Cut at a word boundary so the description doesn't end mid-word.
        let cut = start.rfind(' ').unwrap_or(start.len());
        format!("{}…", start[..cut].trim_end())
    } else {
        start
    };
    let description = match &label.paper {
        Some(_) => format!("Full text of {}: {start}", label.name),
        None => format!("Full text of a {}: {start}", label.name.to_lowercase()),
    };
    Head {
        title: format!("{}{}", label.name, head::SUFFIX),
        description,
    }
}

/// The static content: the heading, where the scan is, and the text in
/// paragraphs, escaped.
pub(super) fn content(label: &Label, key: &PageKey, page: &PlainText, text: &str) -> String {
    let mut html = format!("<h1>{}</h1>", escape_html(&label.name));
    let whose = match page.kind.as_str() {
        "ours" => "Text from US News Map's own OCR of the scan.",
        "merged" => {
            "Text from the Library of Congress's OCR of the scan, with some lines read again by \
             US News Map."
        }
        _ => "Text from the Library of Congress's OCR of the scan.",
    };
    // LoC's text is of LoC's scan; ours names its batch, which says whose
    // scan it read (LoC's, or Penn State's).
    let (viewer, site) = match page.batch.as_deref() {
        Some(batch) if batch.starts_with(PSU_BATCH_PREFIX) => (
            key.source_viewer_url(batch, None),
            "Penn State University Libraries",
        ),
        _ => (key.viewer_url(None), "the Library of Congress"),
    };
    html.push_str(&format!(
        r#"<p>{whose} <a href="{}">View the scan at {site}</a>."#,
        escape_html(&viewer)
    ));
    html.push_str("</p><section aria-label=\"Page text\">");
    let mut kept = 0;
    let mut paragraph = String::new();
    for word in text.split(' ') {
        if kept + word.len() > TEXT_BYTES {
            break;
        }
        kept += word.len() + 1;
        if !paragraph.is_empty() {
            paragraph.push(' ');
        }
        paragraph.push_str(word);
        if paragraph.len() >= PARAGRAPH_BYTES && word.ends_with(['.', '!', '?']) {
            html.push_str(&format!("<p>{}</p>", escape_html(&paragraph)));
            paragraph.clear();
        }
    }
    if !paragraph.is_empty() {
        html.push_str(&format!("<p>{}</p>", escape_html(&paragraph)));
    }
    html.push_str("</section>");
    html
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_loc_page_is_indexed_at_its_bare_doc_id() {
        let id: PageId = "loc:sn83045462_1932-12-03_ed-1_seq-14".parse().unwrap();
        assert_eq!(
            canonical_path(&id),
            "/page/sn83045462_1932-12-03_ed-1_seq-14"
        );
        let bare: PageId = "sn83045462_1932-12-03_ed-1_seq-14".parse().unwrap();
        assert_eq!(canonical_path(&bare), canonical_path(&id));
    }

    #[test]
    fn line_end_hyphens_join_words() {
        let lines = [
            "The govern-",
            "ment met",
            "",
            "to-day --",
            "at noon in 1896-",
            "97, -",
            "said",
        ]
        .map(String::from);
        assert_eq!(
            running_text(&lines),
            "The government met to-day -- at noon in 1896- 97, - said"
        );
    }

    #[test]
    fn the_description_ends_at_a_word() {
        let label = Label {
            name: "The Star (Washington, DC), December 3, 1932, page 14".into(),
            paper: Some("The Star".into()),
        };
        let text = "word ".repeat(100);
        let head = head(&label, text.trim());
        assert!(head.description.ends_with("word…"), "{}", head.description);
        assert!(head
            .description
            .starts_with("Full text of The Star (Washington, DC), December 3, 1932, page 14: "));
        assert_eq!(
            head.title,
            format!(
                "The Star (Washington, DC), December 3, 1932, page 14{}",
                head::SUFFIX
            )
        );
        let short = super::head(&label, "Bank holiday declared");
        assert!(short.description.ends_with(": Bank holiday declared"));
    }

    #[test]
    fn the_text_is_escaped_and_capped() {
        let key = PageKey::from_doc_id("sn83045462_1932-12-03_ed-1_seq-14").unwrap();
        let label = Label {
            name: "Page".into(),
            paper: None,
        };
        let page = PlainText {
            lines: vec![],
            kind: "loc".into(),
            batch: None,
        };
        let html = content(&label, &key, &page, "<b>bold</b> & more");
        assert!(
            html.contains("<p>&lt;b&gt;bold&lt;/b&gt; &amp; more</p>"),
            "{html}"
        );
        assert!(html.contains("https://www.loc.gov/resource/sn83045462/1932-12-03/ed-1/?sp=14"));
        let long = "word ".repeat(TEXT_BYTES);
        let html = content(&label, &key, &page, long.trim());
        assert!(html.len() < TEXT_BYTES + 2_000, "{}", html.len());
        let ours = PlainText {
            lines: vec![],
            kind: "ours".into(),
            batch: Some("batch_dlc_x_ver01".into()),
        };
        let html = content(&label, &key, &ours, "x");
        assert!(html.contains("own OCR"));
        assert!(html.contains("www.loc.gov/resource/sn83045462"), "{html}");
        let merged = PlainText {
            lines: vec![],
            kind: "merged".into(),
            batch: Some("batch_dlc_x_ver01".into()),
        };
        let html = content(&label, &key, &merged, "x");
        assert!(
            html.contains("OCR of the scan, with some lines read again by US News Map."),
            "{html}"
        );
        let psu = PlainText {
            batch: Some(format!("{PSU_BATCH_PREFIX}pst_x_ver01")),
            ..ours
        };
        let html = content(&label, &key, &psu, "x");
        assert!(html.contains("Penn State"), "{html}");
        assert!(!html.contains("loc.gov"), "{html}");
    }
}
