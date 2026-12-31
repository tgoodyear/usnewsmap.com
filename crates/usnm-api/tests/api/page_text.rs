//! `GET /v1/pages/{doc_id}/alto` and `/words` (06 §6.3.14, #1907) against
//! the synthetic curated store in `fixtures/curated`.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use axum::body::Body;
use axum::http::{header, HeaderMap, Request, StatusCode};
use http_body_util::BodyExt;
use serde_json::json;
use tower::ServiceExt;
use usnm_api::{app, loc_alto::LocAlto, AppState};
use usnm_state::ocr_local::{doc_hash, read_hash, Engine, Entry, OcrLocalPages};
use usnm_store::pack::{KIND_LOC_ALTO, KIND_LOC_ALTO_NO_WORDS};
use usnm_store::page_text::{PageTable, Place};
use usnm_store::LocalStore;

use crate::common::{
    config, curated_dir, fixture_backend, get, header_str, layout_state, refdata, temp_data_dir,
    LAYOUT_DOC,
};

const STAMP: &str = "20261101T120000Z";
const VERSION: &str = "fixture-v1";

fn uri(doc: &str, route: &str) -> String {
    format!("/v1/pages/{doc}/{route}")
}

fn header_of<'a>(h: &'a HeaderMap, name: &str) -> &'a str {
    h.get(name).and_then(|v| v.to_str().ok()).unwrap_or("")
}

async fn bytes(
    s: &Arc<AppState>,
    uri: &str,
    if_none_match: Option<&str>,
) -> (StatusCode, HeaderMap, Vec<u8>) {
    let mut req = Request::builder().uri(uri);
    if let Some(etag) = if_none_match {
        req = req.header(header::IF_NONE_MATCH, etag);
    }
    let resp = app(s.clone())
        .oneshot(req.body(Body::empty()).unwrap())
        .await
        .unwrap();
    let (status, headers) = (resp.status(), resp.headers().clone());
    let body = resp
        .into_body()
        .collect()
        .await
        .unwrap()
        .to_bytes()
        .to_vec();
    (status, headers, body)
}

/// The fixture state whose release holds our text for the fixture page,
/// read by `engine`, from the batch `batch_fixture_ver01`.
async fn state_holding(engine: &str) -> Arc<AppState> {
    let mut rd = refdata().await;
    rd.batches = vec!["batch_fixture_ver01".into()];
    rd.ocr_local = OcrLocalPages {
        engines: vec![Engine {
            source: "usnm-tesseract".into(),
            engine: engine.into(),
        }],
        entries: vec![Entry {
            hash: doc_hash(LAYOUT_DOC),
            engine: 0,
            batch: 0,
            read: None,
        }],
    };
    Arc::new(
        AppState::new(config(), Arc::new(fixture_backend()), rd)
            .with_alto_store(Arc::new(LocalStore::new(curated_dir()))),
    )
}

/// A profile of the engine catalog that reads lines only, as the release's
/// short engine key.
fn line_job_engine() -> String {
    let (family, profile) = usnm_ocr_route::ENGINES
        .engine
        .iter()
        .find_map(|e| {
            let p = e.profile.iter().find(|p| p.lines_only)?;
            Some((e.family.clone(), p.id.clone()))
        })
        .expect("the catalog has a lines-only profile");
    format!("{family}/5.5.0 {profile}")
}

#[tokio::test]
async fn our_reading_is_served_as_words_with_boxes_in_image_pixels() {
    let s = layout_state().await;
    let (status, headers, body) = get(&s, &uri(LAYOUT_DOC, "words?source=ours")).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(
        header_str(&headers, header::CONTENT_TYPE),
        "application/json"
    );
    assert_eq!(
        header_str(&headers, header::CACHE_CONTROL),
        "public, max-age=86400"
    );
    assert_eq!(
        header_str(&headers, header::ETAG),
        format!("\"w3.node1.{STAMP}.{VERSION}\"")
    );
    assert_eq!(header_of(&headers, "x-usnm-release"), VERSION);
    assert_eq!(header_of(&headers, "x-usnm-source"), "ours");
    // The release doesn't hold our text for the page, so it names no engine.
    assert!(!headers.contains_key("x-usnm-engine"));
    assert_eq!(
        body,
        json!({
            "doc_id": format!("loc:{LAYOUT_DOC}"),
            "release": VERSION,
            "source": {"kind": "ours", "engine": null, "batch": null,
                       "stamp": STAMP, "node": "node1"},
            "image": null,
            "units": "image_px",
            "width": 1000,
            "height": 1400,
            "lines": [
                {"box": [100, 100, 800, 60], "source": "ours", "words": [
                    {"t": "Fixture", "box": [100, 100, 300, 60], "wc": 0.93},
                    {"t": "Gazette", "box": [420, 100, 480, 60], "wc": 0.5},
                ]},
                {"box": [100, 180, 400, 60], "source": "ours", "words": [
                    {"t": "gold", "box": [100, 180, 400, 60], "wc": null},
                ]},
                {"box": [100, 800, 800, 60], "source": "ours", "words": [
                    {"t": "silver", "box": [100, 800, 800, 60], "wc": 1.0},
                ]},
            ],
        })
    );
}

#[tokio::test]
async fn our_alto_is_served_as_stored() {
    let s = layout_state().await;
    let stored = std::fs::read(
        curated_dir()
            .join("ocr-local/alto")
            .join(format!("{LAYOUT_DOC}.node1.{STAMP}.xml")),
    )
    .unwrap();
    for doc in [LAYOUT_DOC.to_owned(), format!("loc:{LAYOUT_DOC}")] {
        let (status, headers, body) = bytes(&s, &uri(&doc, "alto?source=ours"), None).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(
            header_str(&headers, header::CONTENT_TYPE),
            "application/xml"
        );
        assert_eq!(header_of(&headers, "x-usnm-release"), VERSION);
        assert_eq!(header_of(&headers, "x-usnm-source"), "ours");
        assert_eq!(body, stored);
    }
}

#[tokio::test]
async fn current_is_served_only_where_the_release_holds_our_whole_reading() {
    // The release's text for the page is LoC's: `current` is not ours to give.
    let loc = layout_state().await;
    for route in ["alto", "words"] {
        let (status, _, body) = get(&loc, &uri(LAYOUT_DOC, route)).await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{route}");
        assert_eq!(body["type"], "/errors/not-found");
        assert!(body["detail"].as_str().unwrap().contains("source=ours"));
    }
    // The release holds a page job's reading: `current` is ours.
    let ours = state_holding("tesseract/5.5.0 eng").await;
    for route in ["words", "words?source=current", "alto"] {
        let (status, headers, _) = bytes(&ours, &uri(LAYOUT_DOC, route), None).await;
        assert_eq!(status, StatusCode::OK, "{route}");
        assert_eq!(header_of(&headers, "x-usnm-source"), "ours");
        assert_eq!(header_of(&headers, "x-usnm-engine"), "tesseract/5.5.0 eng");
    }
    let (_, _, body) = get(&ours, &uri(LAYOUT_DOC, "words")).await;
    assert_eq!(
        body["source"],
        json!({"kind": "ours", "engine": "tesseract/5.5.0 eng",
               "batch": "batch_fixture_ver01", "stamp": STAMP, "node": "node1"})
    );
    // The release holds LoC's text with some lines of a line job's, and the
    // stored file is another reading, not that merge: it isn't `current`.
    let merged = state_holding(&line_job_engine()).await;
    let (status, _, body) = get(&merged, &uri(LAYOUT_DOC, "words")).await;
    assert_eq!(status, StatusCode::NOT_FOUND, "{body}");
    // The fixture's stored file is a whole reading, not a merge, so it is still ours.
    let (status, _, body) = get(&merged, &uri(LAYOUT_DOC, "words?source=ours")).await;
    assert_eq!(status, StatusCode::OK, "{body}");
}

/// A page read again after the release was built has two stored files.
/// `current` is the one the release's text came from, `ours` the newer one,
/// which the release's engine and batch don't describe.
#[tokio::test]
async fn current_is_the_reading_the_release_took_and_ours_the_newest() {
    const LATER: &str = "20261201T120000Z";
    let later = String::from_utf8(fixture_xml())
        .unwrap()
        .replace("Gazette", "Later");
    let dir = tempfile::tempdir().unwrap();
    let alto = dir.path().join("ocr-local/alto");
    std::fs::create_dir_all(&alto).unwrap();
    let file = |node: &str, stamp: &str| alto.join(format!("{LAYOUT_DOC}.{node}.{stamp}.xml"));
    std::fs::write(file("node1", STAMP), fixture_xml()).unwrap();
    std::fs::write(file("node2", LATER), &later).unwrap();
    let state = |read| {
        let dir = dir.path().to_owned();
        async move {
            let mut rd = refdata().await;
            rd.batches = vec!["batch_fixture_ver01".into()];
            rd.ocr_local = OcrLocalPages {
                engines: vec![Engine {
                    source: "usnm-tesseract".into(),
                    engine: "tesseract/5.5.0 eng".into(),
                }],
                entries: vec![Entry {
                    hash: doc_hash(LAYOUT_DOC),
                    engine: 0,
                    batch: 0,
                    read,
                }],
            };
            Arc::new(
                AppState::new(config(), Arc::new(fixture_backend()), rd)
                    .with_alto_store(Arc::new(LocalStore::new(dir))),
            )
        }
    };
    let of_release = json!({"kind": "ours", "engine": "tesseract/5.5.0 eng",
        "batch": "batch_fixture_ver01", "stamp": STAMP, "node": "node1"});

    let s = state(Some(read_hash("node1", STAMP))).await;
    let (status, headers, body) = get(&s, &uri(LAYOUT_DOC, "words")).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["source"], of_release);
    assert_eq!(body["lines"][0]["words"][1]["t"], "Gazette");
    assert_eq!(header_of(&headers, "x-usnm-engine"), "tesseract/5.5.0 eng");
    let (_, headers, body) = bytes(&s, &uri(LAYOUT_DOC, "alto"), None).await;
    assert_eq!(body, fixture_xml());
    assert_eq!(header_of(&headers, "x-usnm-engine"), "tesseract/5.5.0 eng");
    let (status, headers, body) = get(&s, &uri(LAYOUT_DOC, "words?source=ours")).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(
        body["source"],
        json!({"kind": "ours", "engine": null, "batch": null, "stamp": LATER, "node": "node2"})
    );
    assert_eq!(body["lines"][0]["words"][1]["t"], "Later");
    assert!(!headers.contains_key("x-usnm-engine"));
    let (_, _, body) = bytes(&s, &uri(LAYOUT_DOC, "alto?source=ours"), None).await;
    assert_eq!(body, later.as_bytes());

    // Withdrawing both leaves the release's own reading, whose text is still in the index.
    let revoked = dir.path().join("ocr-local/revoked");
    std::fs::create_dir_all(&revoked).unwrap();
    let r = json!({"reason": "test", "reference": "#1", "to": "2027-01-01T00:00:00Z"});
    std::fs::write(revoked.join("1.json"), r.to_string()).unwrap();
    let withdrawn = state(Some(read_hash("node1", STAMP))).await;
    let (status, _, body) = get(&withdrawn, &uri(LAYOUT_DOC, "words")).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["source"], of_release);
    let (status, _, body) = get(&withdrawn, &uri(LAYOUT_DOC, "words?source=ours")).await;
    assert_eq!(status, StatusCode::NOT_FOUND, "{body}");
    // So does a release that doesn't say which file it read.
    let (status, _, body) = get(&state(None).await, &uri(LAYOUT_DOC, "words")).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["source"]["stamp"], LATER);
    std::fs::remove_file(revoked.join("1.json")).unwrap();

    // Withdrawing only the newest leaves the older one, which isn't named as the release's: a
    // release that doesn't say which file it read is taken to have read the newest.
    let r = json!({"reason": "test", "reference": "#1", "node": "node2"});
    std::fs::write(revoked.join("2.json"), r.to_string()).unwrap();
    let (status, headers, body) =
        get(&state(None).await, &uri(LAYOUT_DOC, "words?source=ours")).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(
        body["source"],
        json!({"kind": "ours", "engine": null, "batch": null, "stamp": STAMP, "node": "node1"})
    );
    assert!(!headers.contains_key("x-usnm-engine"));
    std::fs::remove_file(revoked.join("2.json")).unwrap();

    // The same server, before and after that newer file is stored: the older file's response loses
    // the release's engine, and a client's copy of it isn't confirmed as current.
    std::fs::write(revoked.join("2.json"), r.to_string()).unwrap();
    std::fs::remove_file(file("node2", LATER)).unwrap();
    let s = state(None).await;
    let ours = uri(LAYOUT_DOC, "words?source=ours");
    let (_, headers, body) = get(&s, &ours).await;
    assert_eq!(body["source"], of_release);
    let old = header_of(&headers, "etag").to_owned();
    let alto = uri(LAYOUT_DOC, "alto?source=ours");
    let (_, headers, _) = bytes(&s, &alto, None).await;
    let old_alto = header_of(&headers, "etag").to_owned();
    std::fs::write(file("node2", LATER), &later).unwrap();
    let (_, headers, body) = get(&s, &ours).await;
    assert_eq!(
        body["source"],
        json!({"kind": "ours", "engine": null, "batch": null, "stamp": STAMP, "node": "node1"})
    );
    assert_ne!(header_of(&headers, "etag"), old);
    for (uri, old) in [(&ours, &old), (&alto, &old_alto)] {
        let (status, headers, _) = bytes(&s, uri, Some(old)).await;
        assert_eq!(status, StatusCode::OK, "{uri}");
        let now = header_of(&headers, "etag").to_owned();
        let (status, headers, _) = bytes(&s, uri, Some(&now)).await;
        assert_eq!(status, StatusCode::NOT_MODIFIED, "{uri}");
        assert!(!headers.contains_key("x-usnm-engine"));
    }
    std::fs::remove_file(revoked.join("2.json")).unwrap();

    // A release that doesn't say which file it read: the newest, as before.
    let s = state(None).await;
    let (_, _, body) = get(&s, &uri(LAYOUT_DOC, "words?source=ours")).await;
    assert_eq!(body["source"]["stamp"], LATER);
    assert_eq!(body["source"]["engine"], "tesseract/5.5.0 eng");
    let (_, _, body) = get(&s, &uri(LAYOUT_DOC, "words")).await;
    assert_eq!(body["source"]["stamp"], LATER);
    assert_eq!(body["source"]["engine"], "tesseract/5.5.0 eng");

    // The file it read isn't there: a 404, never the other reading.
    std::fs::remove_file(file("node1", STAMP)).unwrap();
    let s = state(Some(read_hash("node1", STAMP))).await;
    for route in ["alto", "words"] {
        let (status, _, body) = get(&s, &uri(LAYOUT_DOC, route)).await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{route}: {body}");
        assert!(body["detail"].as_str().unwrap().contains("source=ours"));
    }
}

/// A curated store in a temp directory whose only file is `xml`, stored as
/// the fixture page's reading, served with the fixture reference data.
async fn state_storing(name: &str, xml: &[u8]) -> Arc<AppState> {
    state_storing_held(name, xml, None).await
}

/// [`state_storing`], where the release took its text for the page from that
/// file, read by `engine`.
async fn state_storing_held(name: &str, xml: &[u8], engine: Option<&str>) -> Arc<AppState> {
    let dir = std::env::temp_dir().join(format!("usnm-page-text-{name}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    let alto = dir.join("ocr-local/alto");
    std::fs::create_dir_all(&alto).unwrap();
    std::fs::write(alto.join(format!("{LAYOUT_DOC}.node1.{STAMP}.xml")), xml).unwrap();
    let mut rd = refdata().await;
    if let Some(engine) = engine {
        rd.batches = vec!["batch_fixture_ver01".into()];
        rd.ocr_local = OcrLocalPages {
            engines: vec![Engine {
                source: "usnm-tesseract".into(),
                engine: engine.into(),
            }],
            entries: vec![Entry {
                hash: doc_hash(LAYOUT_DOC),
                engine: 0,
                batch: 0,
                read: Some(read_hash("node1", STAMP)),
            }],
        };
    }
    Arc::new(
        AppState::new(config(), Arc::new(fixture_backend()), rd)
            .with_alto_store(Arc::new(LocalStore::new(dir))),
    )
}

/// The fixture page as a line merge that counts `model` lines of ours. One
/// line has a merge's form (`gold`: its word has the line's box and no
/// confidence).
fn line_merge_xml(model: usize) -> String {
    let page = usnm_alto::parse(&fixture_xml(), &usnm_alto::ParseOptions::default()).unwrap();
    let step = |name: &str, settings: Vec<(String, String)>| usnm_alto::Step {
        software: usnm_alto::Software {
            creator: "usnewsmap.com".into(),
            name: name.into(),
            version: "0.1.0".into(),
        },
        settings,
        ..Default::default()
    };
    usnm_alto::write(
        &page,
        &usnm_alto::Description {
            file_name: "https://example.org/scan.jp2".into(),
            ocr: step("tesseract", vec![]),
            post: Some(step(
                usnm_alto::LINE_MERGE_SOFTWARE,
                vec![
                    ("lines_read".into(), "3".into()),
                    ("lines_model".into(), model.to_string()),
                ],
            )),
            ..Default::default()
        },
        "eng",
    )
}

#[tokio::test]
async fn a_merged_page_is_current_with_each_line_labelled() {
    let engine = line_job_engine();
    let xml = line_merge_xml(1);
    let s = state_storing_held("merged-current", xml.as_bytes(), Some(&engine)).await;
    let alto_etag = format!("\"node1.{STAMP}.{VERSION}\"");
    // Before anything is built, a condition that matches is checked too.
    let (status, headers, _) = bytes(&s, &uri(LAYOUT_DOC, "alto"), Some(&alto_etag)).await;
    assert_eq!(status, StatusCode::NOT_MODIFIED);
    assert_eq!(header_of(&headers, "x-usnm-source"), "merged");

    let (status, headers, body) = bytes(&s, &uri(LAYOUT_DOC, "alto"), None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(header_of(&headers, "x-usnm-source"), "merged");
    assert_eq!(header_of(&headers, "x-usnm-engine"), engine);
    assert_eq!(body, xml.as_bytes());

    let (status, headers, body) = get(&s, &uri(LAYOUT_DOC, "words?source=current")).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(header_of(&headers, "x-usnm-source"), "merged");
    assert_eq!(header_of(&headers, "x-usnm-engine"), engine);
    assert_eq!(
        body["source"],
        json!({"kind": "merged", "engine": engine, "batch": "batch_fixture_ver01",
               "stamp": STAMP, "node": "node1"})
    );
    assert_eq!(body["units"], "image_px");
    let lines: Vec<(&str, &str)> = body["lines"]
        .as_array()
        .unwrap()
        .iter()
        .map(|l| {
            (
                l["words"][0]["t"].as_str().unwrap(),
                l["source"].as_str().unwrap(),
            )
        })
        .collect();
    assert_eq!(
        lines,
        [("Fixture", "loc"), ("gold", "ours"), ("silver", "loc")]
    );

    // The file still isn't a reading of ours, though its body is cached.
    for route in ["alto?source=ours", "words?source=ours"] {
        for condition in [None, Some("*")] {
            let (status, headers, _) = bytes(&s, &uri(LAYOUT_DOC, route), condition).await;
            assert_eq!(status, StatusCode::NOT_FOUND, "{route}");
            assert!(!headers.contains_key("x-usnm-source"), "{route}");
        }
    }
}

#[tokio::test]
async fn a_merged_page_whose_lines_cant_be_told_apart_is_404() {
    let xml = line_merge_xml(2);
    let s = state_storing_held("merged-count", xml.as_bytes(), Some(&line_job_engine())).await;
    for route in ["alto", "words"] {
        for condition in [None, Some("*")] {
            let (status, headers, body) = bytes(&s, &uri(LAYOUT_DOC, route), condition).await;
            assert_eq!(status, StatusCode::NOT_FOUND, "{route}");
            assert!(!headers.contains_key("x-usnm-source"), "{route}");
            assert!(String::from_utf8_lossy(&body).contains("which lines are ours"));
        }
    }
}

fn fixture_xml() -> Vec<u8> {
    std::fs::read(
        curated_dir()
            .join("ocr-local/alto")
            .join(format!("{LAYOUT_DOC}.node1.{STAMP}.xml")),
    )
    .unwrap()
}

#[tokio::test]
async fn a_page_over_the_word_cap_is_a_422_on_both_routes() {
    // 150,001 more words in well under the byte cap.
    let words = String::from_utf8(fixture_xml()).unwrap().replace(
        "<String ID=\"ST3\"",
        &"<String ID=\"W\" HPOS=\"1\" VPOS=\"1\" WIDTH=\"1\" HEIGHT=\"1\" CONTENT=\"w\"/>"
            .repeat(150_001),
    );
    assert!(words.len() < 16 << 20);
    let s = state_storing("caps", words.as_bytes()).await;
    for route in ["alto?source=ours", "words?source=ours"] {
        let (status, headers, body) = get(&s, &uri(LAYOUT_DOC, route)).await;
        assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY, "{route}: {body}");
        assert_eq!(
            header_str(&headers, header::CONTENT_TYPE),
            "application/problem+json"
        );
        assert_eq!(body["type"], "/errors/page-too-large", "{route}");
        // A condition that matches doesn't turn the refusal into a 304.
        for condition in ["*".to_owned(), format!("\"node1.{STAMP}.{VERSION}\"")] {
            let (status, ..) = bytes(&s, &uri(LAYOUT_DOC, route), Some(&condition)).await;
            assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY, "{route}");
        }
    }
}

/// A reading of ours that keeps LoC's words for a block labels that block's
/// lines `loc` and the rest `ours`.
#[tokio::test]
async fn the_blocks_a_reading_keeps_from_locs_are_labelled_loc() {
    let block = |refs: &str, y: u32, word: &str| {
        format!(
            "<TextBlock {refs}><TextLine>\
             <String HPOS=\"100\" VPOS=\"{y}\" WIDTH=\"300\" HEIGHT=\"60\" CONTENT=\"{word}\"/>\
             </TextLine></TextBlock>"
        )
    };
    let xml = format!(
        "<alto xmlns=\"http://www.loc.gov/standards/alto/ns-v4#\"><Description>\
         <MeasurementUnit>pixel</MeasurementUnit></Description><Layout>\
         <Page WIDTH=\"1000\" HEIGHT=\"1400\"><PrintSpace>{}{}</PrintSpace></Page></Layout></alto>",
        block("", 100, "ecole"),
        block(
            &format!("PROCESSINGREFS=\"{}\"", usnm_alto::PROC_LOC),
            300,
            "batie"
        ),
    );
    let s = state_storing("loc-blocks", xml.as_bytes()).await;
    let (status, _, body) = bytes(&s, &uri(LAYOUT_DOC, "words?source=ours"), None).await;
    assert_eq!(status, StatusCode::OK);
    let body: serde_json::Value = serde_json::from_slice(&body).unwrap();
    let lines: Vec<(&str, &str)> = body["lines"]
        .as_array()
        .unwrap()
        .iter()
        .map(|l| {
            (
                l["words"][0]["t"].as_str().unwrap(),
                l["source"].as_str().unwrap(),
            )
        })
        .collect();
    assert_eq!(lines, [("ecole", "ours"), ("batie", "loc")]);
}

#[tokio::test]
async fn a_line_jobs_merged_file_is_not_served_as_ours() {
    // The fixture page written as a line merge writes its file: the same
    // writer, with the merge named in the postProcessingStep (#1621).
    let page = usnm_alto::parse(&fixture_xml(), &usnm_alto::ParseOptions::default()).unwrap();
    let step = |name: &str| usnm_alto::Step {
        software: usnm_alto::Software {
            creator: "usnewsmap.com".into(),
            name: name.into(),
            version: "0.1.0".into(),
        },
        ..Default::default()
    };
    let merged = usnm_alto::write(
        &page,
        &usnm_alto::Description {
            file_name: "https://example.org/scan.jp2".into(),
            ocr: step("tesseract"),
            post: Some(step(usnm_alto::LINE_MERGE_SOFTWARE)),
            ..Default::default()
        },
        "eng",
    );
    let s = state_storing("merged", merged.as_bytes()).await;
    for route in ["alto?source=ours", "words?source=ours"] {
        let (status, headers, body) = get(&s, &uri(LAYOUT_DOC, route)).await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{route}: {body}");
        assert_eq!(body["type"], "/errors/not-found", "{route}");
        assert!(
            body["detail"]
                .as_str()
                .unwrap()
                .contains("LoC's with some lines of ours"),
            "{route}: {body}"
        );
        assert!(!headers.contains_key("x-usnm-source"), "{route}");
        for condition in ["*".to_owned(), format!("\"node1.{STAMP}.{VERSION}\"")] {
            let (status, headers, _) = bytes(&s, &uri(LAYOUT_DOC, route), Some(&condition)).await;
            assert_eq!(status, StatusCode::NOT_FOUND, "{route}");
            assert!(!headers.contains_key("x-usnm-source"), "{route}");
        }
    }
    // The same page without the merge step is a reading of ours.
    let whole = usnm_alto::write(
        &page,
        &usnm_alto::Description {
            file_name: "https://example.org/scan.jp2".into(),
            ocr: step("tesseract"),
            ..Default::default()
        },
        "eng",
    );
    let s = state_storing("whole", whole.as_bytes()).await;
    for route in ["alto?source=ours", "words?source=ours"] {
        let (status, headers, _) = bytes(&s, &uri(LAYOUT_DOC, route), None).await;
        assert_eq!(status, StatusCode::OK, "{route}");
        assert_eq!(header_of(&headers, "x-usnm-source"), "ours", "{route}");
    }
}

#[tokio::test]
async fn the_parameters_are_checked() {
    let s = layout_state().await;
    for route in ["alto", "words"] {
        let get = |query: &'static str| {
            let s = s.clone();
            async move { get(&s, &uri(LAYOUT_DOC, &format!("{route}?{query}"))).await }
        };
        // This replica has no packs of LoC's ALTO.
        let (status, _, body) = get("source=loc").await;
        assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY, "{body}");
        assert_eq!(body["type"], "/errors/unsupported");
        let (status, _, body) = get("source=theirs").await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{body}");
        let (status, _, body) = get("source=ours&v=1").await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{body}");
        assert_eq!(body["detail"], "unknown parameter `v`");
        // Only the served release is held.
        let (status, ..) = get("source=ours&release=fixture-v1").await;
        assert_eq!(status, StatusCode::OK);
        let (status, _, body) = get("source=ours&release=pages-v20260101-1").await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{body}");
        assert_eq!(body["type"], "/errors/not-found");
    }
}

#[tokio::test]
async fn pages_without_a_reading_of_ours_are_404_and_bad_ids_400() {
    let s = layout_state().await;
    for route in ["alto?source=ours", "words?source=ours"] {
        for doc in [
            "sn99000001_1896-05-04_ed-1_seq-2",
            "ghn:sn99000001_1896-05-04_ed-1_seq-1",
        ] {
            let (status, _, body) = get(&s, &uri(doc, route)).await;
            assert_eq!(status, StatusCode::NOT_FOUND, "{doc} {route}");
            assert_eq!(body["type"], "/errors/not-found");
        }
        let (status, _, body) = get(&s, &uri("not-a-page", route)).await;
        assert_eq!(status, StatusCode::BAD_REQUEST, "{route}");
        assert_eq!(body["type"], "/errors/bad-parameter");
    }
    // Without a curated store no page has one.
    let none = Arc::new(AppState::new(
        config(),
        Arc::new(fixture_backend()),
        refdata().await,
    ));
    let (status, ..) = get(&none, &uri(LAYOUT_DOC, "words?source=ours")).await;
    assert_eq!(status, StatusCode::NOT_FOUND);
}

#[tokio::test]
async fn the_etag_answers_a_conditional_request_with_a_304() {
    let s = layout_state().await;
    let file = format!("\"node1.{STAMP}.{VERSION}\"");
    // The words response's validator carries its format revision, so a copy
    // from before a format change is stale though the file is the same.
    let words = format!("\"w3.node1.{STAMP}.{VERSION}\"");
    for (route, etag, old) in [
        ("alto?source=ours", &file, None),
        ("words?source=ours", &words, Some(&file)),
    ] {
        if let Some(old) = old {
            let (status, ..) = bytes(&s, &uri(LAYOUT_DOC, route), Some(old)).await;
            assert_eq!(status, StatusCode::OK, "{route} with the file's validator");
        }
        let (status, headers, body) = bytes(&s, &uri(LAYOUT_DOC, route), Some(etag)).await;
        assert_eq!(status, StatusCode::NOT_MODIFIED, "{route}");
        assert!(body.is_empty());
        assert_eq!(header_str(&headers, header::ETAG), etag);
        assert_eq!(header_of(&headers, "x-usnm-release"), VERSION);
        let (status, ..) = bytes(&s, &uri(LAYOUT_DOC, route), Some("\"other\"")).await;
        assert_eq!(status, StatusCode::OK, "{route}");
    }
}

#[tokio::test]
async fn a_browser_on_the_site_may_read_the_provenance_headers() {
    let mut cfg = config();
    cfg.allowed_origins = vec!["https://usnewsmap.com".into()];
    let s = Arc::new(
        AppState::new(cfg, Arc::new(fixture_backend()), refdata().await)
            .with_alto_store(Arc::new(LocalStore::new(curated_dir()))),
    );
    let resp = app(s)
        .oneshot(
            Request::builder()
                .uri(uri(LAYOUT_DOC, "words?source=ours"))
                .header(header::ORIGIN, "https://usnewsmap.com")
                .body(Body::empty())
                .unwrap(),
        )
        .await
        .unwrap();
    let exposed = header_str(resp.headers(), header::ACCESS_CONTROL_EXPOSE_HEADERS).to_owned();
    for name in ["x-usnm-release", "x-usnm-source", "x-usnm-engine"] {
        assert!(exposed.contains(name), "{exposed}");
    }
}

/// A page of LoC's ALTO as the bulk archives hold it: `inch1200`, one line.
pub(crate) const LOC_ALTO: &str = r#"<?xml version="1.0" encoding="UTF-8"?>
<alto xmlns="http://schema.ccs-gmbh.com/ALTO">
  <Description><MeasurementUnit>inch1200</MeasurementUnit></Description>
  <Layout><Page ID="P1" HEIGHT="26400" WIDTH="19200"><PrintSpace>
    <TextBlock ID="B1"><TextLine HPOS="1200" VPOS="2400" WIDTH="4800" HEIGHT="240">
      <String HPOS="1200" VPOS="2400" WIDTH="1800" HEIGHT="240" CONTENT="Liberty" WC="0.91"/>
      <SP/>
      <String HPOS="3300" VPOS="2400" WIDTH="2700" HEIGHT="240" CONTENT="Gazette" WC="0.5"/>
    </TextLine></TextBlock>
  </PrintSpace></Page></Layout>
</alto>
"#;

/// LoC's ALTO for a page it gave no words.
pub(crate) const LOC_ALTO_NO_WORDS: &str = r#"<?xml version="1.0" encoding="UTF-8"?>
<alto xmlns="http://schema.ccs-gmbh.com/ALTO">
  <Description><MeasurementUnit>inch1200</MeasurementUnit></Description>
  <Layout><Page ID="P1" HEIGHT="26400" WIDTH="19200"><PrintSpace/></Page></Layout>
</alto>
"#;

/// A LoC page that only the packs hold.
pub(crate) const LOC_ONLY_DOC: &str = "sn99000001_1896-05-04_ed-1_seq-2";
pub(crate) const NO_WORDS_DOC: &str = "sn99000001_1896-05-04_ed-1_seq-3";
/// A page whose ALTO in the packs isn't ALTO.
pub(crate) const BROKEN_DOC: &str = "sn99000001_1896-05-04_ed-1_seq-4";
pub(crate) const PACK: &str = "batch_fixture_ver01.pack";

/// The table of the pages in the packs, in memory.
#[derive(Debug, Default)]
pub(crate) struct Table {
    rows: Mutex<Vec<Place>>,
    /// Whether the database is away.
    down: AtomicBool,
}

impl Table {
    pub(crate) fn set_down(&self, down: bool) {
        self.down.store(down, Ordering::Relaxed);
    }
}

#[async_trait::async_trait]
impl PageTable for Table {
    async fn places(&self, hashes: &[u64], _within: Duration) -> anyhow::Result<Vec<Place>> {
        anyhow::ensure!(!self.down.load(Ordering::Relaxed), "the database is away");
        let mut found = self.rows.lock().unwrap().clone();
        found.retain(|p| hashes.contains(&p.hash));
        found.sort_by(|a, b| b.pack.cmp(&a.pack));
        Ok(found)
    }
}

/// Packs as `usnm-ocr-worker loc-alto-pack` lays them out, and the table of
/// the pages in them. The directory lives as long as this.
pub(crate) struct Packs {
    pub(crate) loc: Arc<LocAlto>,
    pub(crate) table: Arc<Table>,
    dir: tempfile::TempDir,
}

impl Packs {
    /// One pack, `PACK`, of `pages` (id, kind and file).
    pub(crate) fn of(pages: &[(&str, u8, &str)]) -> Self {
        let dir = tempfile::tempdir().unwrap();
        let packs = dir.path().join("packs");
        std::fs::create_dir_all(&packs).unwrap();
        let table = Arc::new(Table::default());
        let loc = Arc::new(LocAlto::new(packs, table.clone()));
        let packs = Self { loc, table, dir };
        packs.add(PACK, pages);
        packs
    }

    /// Write the pack `name` and load it into the table.
    fn add(&self, name: &str, pages: &[(&str, u8, &str)]) {
        use usnm_store::pack::{self, PackWriter};
        let packs = self.dir.path().join("packs");
        let mut w = PackWriter::new(std::fs::File::create(packs.join(name)).unwrap()).unwrap();
        for &(id, kind, body) in pages {
            assert!(w.add(id, kind, body.as_bytes(), 3).unwrap());
        }
        w.finish(b"{}").unwrap();
        let (entries, _) = pack::merge(&packs, &[name.to_owned()]).unwrap();
        let rows = entries.iter().map(|e| Place {
            hash: e.hash,
            pack: name.to_owned(),
            offset: e.offset,
            length: e.length,
            kind: e.kind,
        });
        self.table.rows.lock().unwrap().extend(rows);
    }
}

/// LoC's ALTO for the fixture page, a page we never read, a page with no
/// words and a page whose file isn't ALTO.
fn loc_packs() -> Packs {
    Packs::of(&[
        (LAYOUT_DOC, KIND_LOC_ALTO, LOC_ALTO),
        (LOC_ONLY_DOC, KIND_LOC_ALTO, LOC_ALTO),
        (NO_WORDS_DOC, KIND_LOC_ALTO_NO_WORDS, LOC_ALTO_NO_WORDS),
        (BROKEN_DOC, KIND_LOC_ALTO, "<alto><Layout>"),
    ])
}

/// The fixture state with the packs, whose release holds our text for the
/// fixture page when `engine` is given and LoC's for every page otherwise.
pub(crate) async fn state_with_packs(engine: Option<&str>) -> (Arc<AppState>, Packs) {
    let packs = loc_packs();
    let mut rd = refdata().await;
    if let Some(engine) = engine {
        rd.batches = vec!["batch_fixture_ver01".into()];
        rd.ocr_local = OcrLocalPages {
            engines: vec![Engine {
                source: "usnm-tesseract".into(),
                engine: engine.into(),
            }],
            entries: vec![Entry {
                hash: doc_hash(LAYOUT_DOC),
                engine: 0,
                batch: 0,
                read: None,
            }],
        };
    }
    let state = AppState::new(config(), Arc::new(fixture_backend()), rd)
        .with_alto_store(Arc::new(LocalStore::new(curated_dir())))
        .with_loc_alto(packs.loc.clone());
    (Arc::new(state), packs)
}

#[tokio::test]
async fn locs_alto_is_served_from_the_packs_byte_for_byte_and_labelled() {
    let (s, _dir) = state_with_packs(None).await;
    for doc in [LOC_ONLY_DOC.to_owned(), format!("loc:{LOC_ONLY_DOC}")] {
        let (status, headers, body) = bytes(&s, &uri(&doc, "alto?source=loc"), None).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body, LOC_ALTO.as_bytes());
        assert_eq!(
            header_str(&headers, header::CONTENT_TYPE),
            "application/xml"
        );
        assert_eq!(header_of(&headers, "x-usnm-source"), "loc");
        assert_eq!(header_of(&headers, "x-usnm-release"), VERSION);
        assert!(!headers.contains_key("x-usnm-engine"));
        // The pack and the offset in it name the bytes.
        let etag = header_str(&headers, header::ETAG).to_owned();
        assert!(etag.starts_with("\"loc.batch_fixture_ver01."), "{etag}");
        assert!(etag.ends_with(&format!(".{VERSION}\"")), "{etag}");
        let words_etag = format!("\"w3.{}", &etag[1..]);
        for (route, etag) in [
            ("alto?source=loc", &etag),
            ("words?source=loc", &words_etag),
        ] {
            let (status, headers, body) = bytes(&s, &uri(&doc, route), Some(etag)).await;
            assert_eq!(status, StatusCode::NOT_MODIFIED, "{route}");
            assert!(body.is_empty());
            assert_eq!(header_of(&headers, "x-usnm-source"), "loc");
        }
    }
    // Asked for by name, LoC's is served for a page we have read too, and
    // the release's engine for our text isn't put on it.
    let (ours, _dir) = state_with_packs(Some("tesseract/5.5.0 eng")).await;
    let (status, headers, body) = bytes(&ours, &uri(LAYOUT_DOC, "alto?source=loc"), None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body, LOC_ALTO.as_bytes());
    assert_eq!(header_of(&headers, "x-usnm-source"), "loc");
    assert!(!headers.contains_key("x-usnm-engine"));
}

/// Publish `version` in `data`: the fixture's reference snapshot under a
/// new name, over the same indexes.
fn publish(data: &std::path::Path, version: &str) {
    crate::snapshots::snapshot_copy(data, "fixture-v1", version);
    let path = data.join("current.json");
    let mut current: serde_json::Value =
        serde_json::from_str(&std::fs::read_to_string(&path).unwrap()).unwrap();
    current["index_version"] = version.into();
    current["reference"] = version.into();
    std::fs::write(path, current.to_string()).unwrap();
}

/// One table serves every release: LoC's text of a page stays when a version
/// goes live, and a page loaded later shows up without one.
#[tokio::test]
async fn locs_text_is_the_same_across_versions_and_grows_without_one() {
    use usnm_api::{reload_if_changed, Loader};
    let data = temp_data_dir("loc-versions");
    let packs = Packs::of(&[(LOC_ONLY_DOC, KIND_LOC_ALTO, LOC_ALTO)]);
    let loader = Loader {
        reference: Arc::new(LocalStore::new(&data)),
        engine: usnm_api::Engine::Memory {
            indexes_dir: data.join("indexes"),
        },
        congress_search: true,
    };
    let snapshot = loader.snapshot().await.unwrap();
    let s = Arc::new(
        AppState::with_loader(config(), snapshot, Some(loader)).with_loc_alto(packs.loc.clone()),
    );
    let first = uri(LOC_ONLY_DOC, "alto?source=loc");
    let second = uri(LAYOUT_DOC, "alto?source=loc");

    let (status, headers, _) = bytes(&s, &first, None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(header_of(&headers, "x-usnm-release"), "fixture-v1");
    let (status, _, _) = bytes(&s, &second, None).await;
    assert_eq!(status, StatusCode::NOT_FOUND);
    packs.add(
        "batch_fixture_ver02.pack",
        &[(LAYOUT_DOC, KIND_LOC_ALTO, LOC_ALTO)],
    );
    let (status, _, _) = bytes(&s, &second, None).await;
    assert_eq!(status, StatusCode::OK);

    publish(&data, "fixture-v2");
    assert!(reload_if_changed(&s).await.unwrap());
    for page in [&first, &second] {
        let (status, headers, body) = bytes(&s, page, None).await;
        assert_eq!(status, StatusCode::OK);
        assert_eq!(body, LOC_ALTO.as_bytes());
        assert_eq!(header_of(&headers, "x-usnm-release"), "fixture-v2");
        assert!(header_str(&headers, header::ETAG).ends_with(".fixture-v2\""));
    }
    let _ = std::fs::remove_dir_all(&data);
}

/// While the table can't be asked, only what needs LoC's text fails, and as
/// a 503: "not found" would say the packs lack the page.
#[tokio::test]
async fn without_the_table_locs_text_is_503_and_ours_is_served() {
    let (s, packs) = state_with_packs(Some("tesseract/5.5.0 eng")).await;
    packs.table.set_down(true);
    for (doc, route) in [
        (LAYOUT_DOC, "alto?source=loc"),
        (LAYOUT_DOC, "words?source=loc"),
        (LOC_ONLY_DOC, "words"),
        (LOC_ONLY_DOC, "alto?source=current"),
        (LOC_ONLY_DOC, "layout?fallback=loc"),
    ] {
        let (status, _, body) = get(&s, &uri(doc, route)).await;
        assert_eq!(
            status,
            StatusCode::SERVICE_UNAVAILABLE,
            "{doc} {route} {body}"
        );
    }
    for route in ["alto", "words", "alto?source=ours", "layout?fallback=loc"] {
        let (status, _, _) = bytes(&s, &uri(LAYOUT_DOC, route), None).await;
        assert_eq!(status, StatusCode::OK, "{route}");
    }
    // Nothing of the failure is kept.
    packs.table.set_down(false);
    for route in ["words", "layout?fallback=loc"] {
        let (status, _, _) = bytes(&s, &uri(LOC_ONLY_DOC, route), None).await;
        assert_eq!(status, StatusCode::OK, "{route}");
    }
}

/// Of two packs that hold a page, the one whose name sorts later is served.
/// Another page's frame under the same hash is passed over.
#[tokio::test]
async fn the_later_pack_that_holds_the_page_is_served() {
    let (s, packs) = state_with_packs(None).await;
    let newer = LOC_ALTO.replace("Liberty", "Freedom");
    packs.add(
        "batch_fixture_ver02.pack",
        &[(LOC_ONLY_DOC, KIND_LOC_ALTO, newer.as_str())],
    );
    let alto = uri(LOC_ONLY_DOC, "alto?source=loc");
    let (status, _, body) = bytes(&s, &alto, None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body, newer.as_bytes());
    let other = "sn99000001_1896-05-04_ed-1_seq-7";
    packs.add("batch_fixture_ver03.pack", &[(other, KIND_LOC_ALTO, "x")]);
    let mut rows = packs.table.rows.lock().unwrap().clone();
    rows.last_mut().unwrap().hash = doc_hash(LOC_ONLY_DOC);
    *packs.table.rows.lock().unwrap() = rows;
    let (status, _, body) = bytes(&s, &alto, None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body, newer.as_bytes());
}

#[tokio::test]
async fn locs_words_keep_the_units_of_locs_alto() {
    let (s, _dir) = state_with_packs(None).await;
    let (status, headers, body) = get(&s, &uri(LOC_ONLY_DOC, "words?source=loc")).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(header_of(&headers, "x-usnm-source"), "loc");
    assert_eq!(body["doc_id"], format!("loc:{LOC_ONLY_DOC}"));
    assert_eq!(body["release"], VERSION);
    assert_eq!(
        body["source"],
        json!({"kind": "loc", "engine": null, "batch": null, "stamp": null, "node": null,
               "pack": PACK})
    );
    // Nothing is converted: the file's own numbers, and the unit's name.
    assert_eq!(body["units"], "alto_inch1200");
    assert_eq!(
        (body["width"].as_u64(), body["height"].as_u64()),
        (Some(19200), Some(26400))
    );
    assert_eq!(
        body["lines"],
        json!([{"box": [1200, 2400, 4800, 240], "source": "loc", "words": [
            {"t": "Liberty", "box": [1200, 2400, 1800, 240], "wc": 0.91},
            {"t": "Gazette", "box": [3300, 2400, 2700, 240], "wc": 0.5},
        ]}])
    );
    // A page LoC gave no words is a page with no lines, not an error.
    let (status, _, body) = get(&s, &uri(NO_WORDS_DOC, "words?source=loc")).await;
    assert_eq!(status, StatusCode::OK, "{body}");
    assert_eq!(body["lines"], json!([]));
    let (status, _, alto) = bytes(&s, &uri(NO_WORDS_DOC, "alto?source=loc"), None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(alto, LOC_ALTO_NO_WORDS.as_bytes());
}

#[tokio::test]
async fn current_falls_back_to_locs_only_where_the_release_holds_no_text_of_ours() {
    // The release holds a page job's reading of the fixture page: ours,
    // although the packs have LoC's for it too.
    let (ours, _dir) = state_with_packs(Some("tesseract/5.5.0 eng")).await;
    for route in ["words", "alto?source=current"] {
        let (status, headers, _) = bytes(&ours, &uri(LAYOUT_DOC, route), None).await;
        assert_eq!(status, StatusCode::OK, "{route}");
        assert_eq!(header_of(&headers, "x-usnm-source"), "ours");
        assert_eq!(header_of(&headers, "x-usnm-engine"), "tesseract/5.5.0 eng");
    }
    let (_, _, body) = get(&ours, &uri(LAYOUT_DOC, "words")).await;
    assert_eq!(body["units"], "image_px");
    assert_eq!(body["source"]["kind"], "ours");
    // A page the release holds no text of ours for: LoC's, labelled.
    for route in ["words", "alto?source=current"] {
        let (status, headers, _) = bytes(&ours, &uri(LOC_ONLY_DOC, route), None).await;
        assert_eq!(status, StatusCode::OK, "{route}");
        assert_eq!(header_of(&headers, "x-usnm-source"), "loc");
        assert!(!headers.contains_key("x-usnm-engine"));
    }
    let (_, _, body) = get(&ours, &uri(LOC_ONLY_DOC, "words")).await;
    assert_eq!(body["source"]["kind"], "loc");
    assert_eq!(body["lines"][0]["source"], "loc");
    // A page read after the release was built: the release's text is still
    // LoC's, so `current` is, and `ours` gives the stored reading.
    let (later, _dir) = state_with_packs(None).await;
    let (status, headers, _) = bytes(&later, &uri(LAYOUT_DOC, "alto"), None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(header_of(&headers, "x-usnm-source"), "loc");
    let (status, headers, _) = bytes(&later, &uri(LAYOUT_DOC, "alto?source=ours"), None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(header_of(&headers, "x-usnm-source"), "ours");
    // The release's text is a merge and the stored file isn't one: neither
    // file is that text, with or without the packs.
    let (merged, _dir) = state_with_packs(Some(&line_job_engine())).await;
    let (status, _, body) = get(&merged, &uri(LAYOUT_DOC, "words")).await;
    assert_eq!(status, StatusCode::NOT_FOUND, "{body}");
}

#[tokio::test]
async fn pages_the_packs_lack_are_404() {
    let (s, _dir) = state_with_packs(None).await;
    for doc in [
        // No archive held it.
        "sn99000001_1896-05-04_ed-1_seq-9",
        // Not a LoC page: the packs are keyed by LoC's ids.
        "ghn:sn99000001_1896-05-04_ed-1_seq-2",
    ] {
        for route in ["alto?source=loc", "words?source=loc", "alto", "words"] {
            let (status, _, body) = get(&s, &uri(doc, route)).await;
            assert_eq!(status, StatusCode::NOT_FOUND, "{doc} {route}");
            assert_eq!(body["type"], "/errors/not-found");
        }
    }
    let (status, _, body) = get(&s, &uri("not-a-page", "alto?source=loc")).await;
    assert_eq!(status, StatusCode::BAD_REQUEST, "{body}");
}

#[tokio::test]
async fn current_is_not_locs_for_a_page_whose_release_text_is_our_latin_script_reading() {
    // The release's other list of our text names the page: its document
    // holds our reading, so LoC's file isn't the release's text for it.
    let packs = loc_packs();
    let mut rd = refdata().await;
    rd.ja_latin.insert(
        LOC_ONLY_DOC.to_owned(),
        usnm_state::state::JaLatinPage {
            batch: "batch_fixture_ver01".into(),
            loc_text: "garbled".into(),
            ocr_source: "usnm-tesseract".into(),
            ocr_engine: "tesseract/5.5.0 eng".into(),
        },
    );
    let s = Arc::new(
        AppState::new(config(), Arc::new(fixture_backend()), rd)
            .with_alto_store(Arc::new(LocalStore::new(curated_dir())))
            .with_loc_alto(packs.loc.clone()),
    );
    for route in ["words", "alto", "alto?source=current"] {
        let (status, _, body) = get(&s, &uri(LOC_ONLY_DOC, route)).await;
        assert_eq!(status, StatusCode::NOT_FOUND, "{route} {body}");
        assert!(
            body["detail"].as_str().unwrap().contains("Latin-script"),
            "{body}"
        );
    }
    // Asked for by name, LoC's is still served, labelled as LoC's.
    let (status, headers, _) = bytes(&s, &uri(LOC_ONLY_DOC, "alto?source=loc"), None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(header_of(&headers, "x-usnm-source"), "loc");
}

#[tokio::test]
async fn a_page_whose_hash_finds_another_pages_entry_is_404_whatever_is_cached() {
    // A table in which a second page's hash leads to the first page's
    // bytes, as two ids with one hash would.
    const OTHER: &str = "sn99000001_1896-05-04_ed-1_seq-7";
    let packs = Packs::of(&[(LOC_ONLY_DOC, KIND_LOC_ALTO, LOC_ALTO)]);
    let mut row = packs.table.rows.lock().unwrap()[0].clone();
    row.hash = doc_hash(OTHER);
    packs.table.rows.lock().unwrap().push(row);
    let s = Arc::new(
        AppState::new(config(), Arc::new(fixture_backend()), refdata().await)
            .with_alto_store(Arc::new(LocalStore::new(curated_dir())))
            .with_loc_alto(packs.loc.clone()),
    );
    // The first page's layout and words are built and cached.
    let (status, headers, _) = bytes(&s, &uri(LOC_ONLY_DOC, "layout?fallback=loc"), None).await;
    assert_eq!(status, StatusCode::OK);
    let layout_etag = header_str(&headers, header::ETAG).to_owned();
    for condition in [None, Some(layout_etag.as_str())] {
        let (status, _, _) = bytes(&s, &uri(OTHER, "layout?fallback=loc"), condition).await;
        assert_eq!(status, StatusCode::NOT_FOUND, "layout {condition:?}");
    }
    let (status, headers, _) = bytes(&s, &uri(LOC_ONLY_DOC, "words?source=loc"), None).await;
    assert_eq!(status, StatusCode::OK);
    let etag = header_str(&headers, header::ETAG).to_owned();
    // The second page's place is the same, and the read says the bytes
    // aren't its: a 404, not the first page's words or a 304.
    for route in ["words?source=loc", "alto?source=loc", "words", "alto"] {
        for condition in [None, Some(etag.as_str())] {
            let (status, _, _) = bytes(&s, &uri(OTHER, route), condition).await;
            assert_eq!(status, StatusCode::NOT_FOUND, "{route} {condition:?}");
        }
    }
}
