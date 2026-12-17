//! `/sitemap-pages.xml`: the `/page/<doc_id>` views of the pages the served
//! version holds with our own OCR's text, whose ids it knows
//! (`ocr_local_doc_ids.json`). Their text is ours, not a copy of LoC's, so
//! these are the page views worth indexing. The index names one sitemap per
//! [`PER_FILE`] pages, `/sitemap-pages-<n>.xml` from 1; a version without the
//! list has an index naming none.

use axum::http::{header, StatusCode};
use axum::response::{IntoResponse, Response};

use std::collections::HashSet;
use std::sync::Arc;

use crate::refdata::RefData;
use crate::routes::page_text::reads_lines_only;
use crate::AppState;

const ORIGIN: &str = "https://usnewsmap.com";
/// The sitemap protocol's most URLs in one file.
const PER_FILE: usize = 50_000;

/// The doc_ids listed: our text for the whole page (a line job's page is
/// LoC's text with some lines of ours, which the view doesn't serve), less
/// those whose view this release has served without text.
fn listed<'a>(rd: &'a RefData, unindexed: &HashSet<String>) -> Vec<&'a str> {
    rd.ocr_local_doc_ids
        .iter()
        .filter(|doc_id| {
            rd.ocr_local
                .get(doc_id)
                .and_then(|e| rd.ocr_local.engine(e))
                .is_some_and(|e| !reads_lines_only(&e.engine))
                && !unindexed.contains(doc_id.as_str())
        })
        .map(String::as_str)
        .collect()
}

/// The pages whose view `release` has served without text.
pub(super) fn unindexed(state: &AppState, release: &str) -> HashSet<String> {
    let seen = state
        .unindexed_pages
        .lock()
        .unwrap_or_else(|e| e.into_inner());
    if seen.0 == release {
        seen.1.clone()
    } else {
        HashSet::new()
    }
}

/// Note whether a page's view was served with text, for a page the
/// sitemap lists: the view reads the newest stored reading, which a later
/// line job can make one it doesn't show, so the sitemap follows the view.
/// `release` is the one served when the view started; an answer from a
/// release no longer served is dropped.
pub(super) fn note_view(state: &Arc<AppState>, doc: &str, release: &str, indexable: bool) {
    let Ok(id) = doc.parse::<usnm_core::page_id::PageId>() else {
        return;
    };
    let snap = state.snapshot.load_full();
    let rd = &snap.refdata;
    if rd.version() != release {
        return;
    }
    let local = id.local();
    if id.source() != usnm_core::page_id::Source::Loc || rd.ocr_local.get(local).is_none() {
        return;
    }
    let mut seen = state
        .unindexed_pages
        .lock()
        .unwrap_or_else(|e| e.into_inner());
    if seen.0 != rd.version() {
        *seen = (rd.version().to_owned(), HashSet::new());
    }
    if indexable {
        seen.1.remove(local);
    } else {
        seen.1.insert(local.to_owned());
    }
}

/// The response for `path`, when it is one of these sitemaps.
pub(super) fn response(path: &str, rd: &RefData, unindexed: &HashSet<String>) -> Option<Response> {
    if path == "/sitemap-pages.xml" {
        return Some(xml(index(listed(rd, unindexed).len())));
    }
    let n: usize = path
        .strip_prefix("/sitemap-pages-")?
        .strip_suffix(".xml")?
        .parse()
        .ok()
        .filter(|n| *n >= 1)?;
    let ids = listed(rd, unindexed);
    let chunk = ids.chunks(PER_FILE).nth(n - 1)?;
    Some(xml(urlset(chunk)))
}

fn index(pages: usize) -> String {
    let mut body = String::from(
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<sitemapindex xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\">\n",
    );
    for n in 1..=pages.div_ceil(PER_FILE) {
        body.push_str(&format!(
            "  <sitemap><loc>{ORIGIN}/sitemap-pages-{n}.xml</loc></sitemap>\n"
        ));
    }
    body.push_str("</sitemapindex>\n");
    body
}

fn urlset(doc_ids: &[&str]) -> String {
    let mut body = String::from(
        "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<urlset xmlns=\"http://www.sitemaps.org/schemas/sitemap/0.9\">\n",
    );
    for doc_id in doc_ids {
        let path: String = form_urlencoded::byte_serialize(doc_id.as_bytes()).collect();
        let path = path.replace("%3A", ":").replace('&', "&amp;");
        body.push_str(&format!("  <url><loc>{ORIGIN}/page/{path}</loc></url>\n"));
    }
    body.push_str("</urlset>\n");
    body
}

fn xml(body: String) -> Response {
    (
        StatusCode::OK,
        [
            (header::CONTENT_TYPE, "application/xml; charset=utf-8"),
            (header::CACHE_CONTROL, "public, max-age=3600"),
        ],
        body,
    )
        .into_response()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_index_names_one_file_per_fifty_thousand_pages() {
        assert!(!index(0).contains("<sitemap>"));
        assert_eq!(index(1).matches("<sitemap>").count(), 1);
        assert_eq!(index(PER_FILE).matches("<sitemap>").count(), 1);
        assert_eq!(index(PER_FILE + 1).matches("<sitemap>").count(), 2);
        assert!(index(1).contains("<loc>https://usnewsmap.com/sitemap-pages-1.xml</loc>"));
    }

    #[test]
    fn a_page_is_listed_at_its_bare_view() {
        let xml = urlset(&["sn83045462_1932-12-03_ed-1_seq-14"]);
        assert!(
            xml.contains("<loc>https://usnewsmap.com/page/sn83045462_1932-12-03_ed-1_seq-14</loc>")
        );
    }
}
