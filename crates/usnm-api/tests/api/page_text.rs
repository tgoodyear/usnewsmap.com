//! `GET /v1/pages/{doc_id}/alto` and `/words` (06 §6.3.14, #1907) against
//! the synthetic curated store in `fixtures/curated`.

use std::sync::Arc;

use axum::body::Body;
use axum::http::{header, HeaderMap, Request, StatusCode};
use http_body_util::BodyExt;
use serde_json::json;
use tower::ServiceExt;
use usnm_api::{app, AppState};
use usnm_state::ocr_local::{doc_hash, read_hash, Engine, Entry, OcrLocalPages};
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

    // A release that doesn't say which file it read: the newest, as before.
    let s = state(None).await;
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

/// A pack and its index as `usnm-ocr-worker loc-alto-pack` lays them out,
/// holding LoC's ALTO for the fixture page, a page we never read, a page
/// with no words and a page whose file isn't ALTO. The directory lives as long as the returned guard.
fn loc_packs() -> (Arc<usnm_store::pack::PackIndex>, tempfile::TempDir) {
    use usnm_store::pack::{KIND_LOC_ALTO, KIND_LOC_ALTO_NO_WORDS};
    packs_of(&[
        (LAYOUT_DOC, KIND_LOC_ALTO, LOC_ALTO),
        (LOC_ONLY_DOC, KIND_LOC_ALTO, LOC_ALTO),
        (NO_WORDS_DOC, KIND_LOC_ALTO_NO_WORDS, LOC_ALTO_NO_WORDS),
        (BROKEN_DOC, KIND_LOC_ALTO, "<alto><Layout>"),
    ])
}

/// A pack and its index of `pages` (id, kind and file), as [`loc_packs`].
pub(crate) fn packs_of(
    pages: &[(&str, u8, &str)],
) -> (Arc<usnm_store::pack::PackIndex>, tempfile::TempDir) {
    use usnm_store::pack::{self, PackWriter};
    let dir = tempfile::tempdir().unwrap();
    let (packs, index) = (dir.path().join("packs"), dir.path().join("index"));
    std::fs::create_dir_all(&packs).unwrap();
    std::fs::create_dir_all(&index).unwrap();
    let mut w = PackWriter::new(std::fs::File::create(packs.join(PACK)).unwrap()).unwrap();
    for &(id, kind, body) in pages {
        assert!(w.add(id, kind, body.as_bytes(), 3).unwrap());
    }
    w.finish(b"{}").unwrap();
    let names = vec![PACK.to_owned()];
    let (entries, _) = pack::merge(&packs, &names).unwrap();
    let idx = index.join("fixture.idx");
    pack::write_index(std::fs::File::create(&idx).unwrap(), &names, &entries).unwrap();
    (Arc::new(usnm_api::loc_alto::open(&idx).unwrap()), dir)
}

/// The fixture state with the packs, whose release holds our text for the
/// fixture page when `engine` is given and LoC's for every page otherwise.
pub(crate) async fn state_with_packs(engine: Option<&str>) -> (Arc<AppState>, tempfile::TempDir) {
    let (index, dir) = loc_packs();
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
        .with_loc_alto(index);
    (Arc::new(state), dir)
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

/// A pack of one page of LoC's ALTO, in the builder's layout under `out`.
fn one_page_pack(out: &std::path::Path, name: &str, doc: &str) {
    use usnm_store::pack::{PackWriter, KIND_LOC_ALTO};
    std::fs::create_dir_all(out.join("packs")).unwrap();
    let file = std::fs::File::create(out.join("packs").join(name)).unwrap();
    let mut w = PackWriter::new(file).unwrap();
    assert!(w.add(doc, KIND_LOC_ALTO, LOC_ALTO.as_bytes(), 3).unwrap());
    w.finish(b"{}").unwrap();
}

/// The label `label` over the packs `names`, with the manifest the
/// builder writes last.
fn write_label(out: &std::path::Path, label: &str, names: &[&str]) {
    use usnm_store::pack;
    std::fs::create_dir_all(out.join("index")).unwrap();
    let names: Vec<String> = names.iter().map(|n| (*n).to_owned()).collect();
    let (entries, _) = pack::merge(&out.join("packs"), &names).unwrap();
    let idx = out.join("index").join(format!("{label}.idx"));
    pack::write_index(std::fs::File::create(&idx).unwrap(), &names, &entries).unwrap();
    let manifest = json!({
        "label": label,
        "complete": true,
        "index_bytes": std::fs::metadata(&idx).unwrap().len(),
    });
    std::fs::write(idx.with_extension("json"), manifest.to_string()).unwrap();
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

/// #1907: the index of LoC's ALTO is the release's own label, never the
/// newest one on disk.
#[tokio::test]
async fn each_version_is_served_with_the_label_named_after_it() {
    use usnm_api::{reload_if_changed, Loader};
    const SECOND: &str = "batch_fixture_ver02.pack";
    let data = temp_data_dir("loc-labels");
    let out = tempfile::tempdir().unwrap();
    one_page_pack(out.path(), PACK, LOC_ONLY_DOC);
    one_page_pack(out.path(), SECOND, LAYOUT_DOC);
    write_label(out.path(), "fixture-v1", &[PACK]);
    write_label(out.path(), "fixture-v2", &[PACK, SECOND]);
    // A label of another name, newer than both, is never looked at.
    write_label(out.path(), "2026-12", &[PACK, SECOND]);

    let mut cfg = config();
    cfg.loc_alto_dir = Some(out.path().to_owned());
    let loader = Loader {
        reference: Arc::new(LocalStore::new(&data)),
        engine: usnm_api::Engine::Memory {
            indexes_dir: data.join("indexes"),
        },
        congress_search: true,
    };
    let snapshot = loader.snapshot().await.unwrap();
    usnm_api::loc_alto::pin(
        cfg.loc_alto_dir.as_deref(),
        snapshot.refdata.version(),
        &snapshot.loc_alto,
    );
    let s = Arc::new(AppState::with_loader(cfg, snapshot, Some(loader)));
    let first = uri(LOC_ONLY_DOC, "alto?source=loc");
    let second = uri(LAYOUT_DOC, "alto?source=loc");

    // v1's label covers the first pack only.
    let (status, headers, _) = bytes(&s, &first, None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(header_of(&headers, "x-usnm-release"), "fixture-v1");
    let (status, _, _) = bytes(&s, &second, None).await;
    assert_eq!(status, StatusCode::NOT_FOUND);

    // v2 goes live with its own label, which covers both.
    publish(&data, "fixture-v2");
    assert!(reload_if_changed(&s).await.unwrap());
    let (status, headers, body) = bytes(&s, &second, None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(body, LOC_ALTO.as_bytes());
    assert_eq!(header_of(&headers, "x-usnm-release"), "fixture-v2");
    assert!(header_str(&headers, header::ETAG).ends_with(".fixture-v2\""));

    // v3 has no label: it is served without LoC's ALTO, and not with v2's.
    publish(&data, "fixture-v3");
    assert!(reload_if_changed(&s).await.unwrap());
    let (status, _, body) = get(&s, &first).await;
    assert_eq!(status, StatusCode::UNPROCESSABLE_ENTITY, "{body}");
    assert!(
        body["detail"].as_str().unwrap().contains("fixture-v3"),
        "{body}"
    );

    // Its label, written after it went live, is found at the next refresh.
    write_label(out.path(), "fixture-v3", &[PACK]);
    assert!(!reload_if_changed(&s).await.unwrap());
    let (status, headers, _) = bytes(&s, &first, None).await;
    assert_eq!(status, StatusCode::OK);
    assert_eq!(header_of(&headers, "x-usnm-release"), "fixture-v3");
    let (status, _, _) = bytes(&s, &second, None).await;
    assert_eq!(status, StatusCode::NOT_FOUND);
    let _ = std::fs::remove_dir_all(&data);
}

/// A same-version reload (a Congress set that comes back, #229) keeps what
/// was decided for the version: its index, or the refusal of its label.
#[tokio::test]
async fn a_same_version_reload_keeps_the_versions_index_and_its_refusal() {
    use usnm_api::{reload_if_changed, Loader};
    let first = uri(LOC_ONLY_DOC, "alto?source=loc");
    for refused in [false, true] {
        let data = temp_data_dir(&format!("loc-labels-congress-{refused}"));
        let pointer = data.join("current.json");
        let mut current: serde_json::Value =
            serde_json::from_str(&std::fs::read_to_string(&pointer).unwrap()).unwrap();
        current["congress"] = json!({
            "indexes": ["congress-late"],
            "series": [{"series": "globe", "pages": 78, "from": "1850-01-07", "to": "1850-09-30"}],
        });
        std::fs::write(&pointer, current.to_string()).unwrap();
        let out = tempfile::tempdir().unwrap();
        one_page_pack(out.path(), PACK, LOC_ONLY_DOC);
        write_label(out.path(), VERSION, &[PACK]);
        let manifest = out.path().join("index").join(format!("{VERSION}.json"));
        let good = std::fs::read_to_string(&manifest).unwrap();
        if refused {
            // The manifest of another label under this name.
            std::fs::write(&manifest, good.replace(VERSION, "fixture-v0")).unwrap();
        }

        let mut cfg = config();
        cfg.loc_alto_dir = Some(out.path().to_owned());
        let loader = || Loader {
            reference: Arc::new(LocalStore::new(&data)),
            engine: usnm_api::Engine::Memory {
                indexes_dir: data.join("indexes"),
            },
            congress_search: true,
        };
        let snapshot = loader().snapshot().await.unwrap();
        assert!(snapshot.congress_dropped);
        usnm_api::loc_alto::pin(
            cfg.loc_alto_dir.as_deref(),
            snapshot.refdata.version(),
            &snapshot.loc_alto,
        );
        let s = Arc::new(AppState::with_loader(cfg, snapshot, Some(loader())));
        let want = if refused {
            StatusCode::UNPROCESSABLE_ENTITY
        } else {
            StatusCode::OK
        };
        let (status, _, _) = bytes(&s, &first, None).await;
        assert_eq!(status, want);
        let before = s.snapshot.load().loc_alto.get();

        // The label is put right on disk and the Congress index arrives:
        // the refresh swaps in a new snapshot of the same version.
        std::fs::write(&manifest, &good).unwrap();
        std::fs::copy(
            data.join("indexes").join("congress-fixture.jsonl"),
            data.join("indexes").join("congress-late.jsonl"),
        )
        .unwrap();
        assert!(reload_if_changed(&s).await.unwrap());
        assert!(!s.snapshot.load().congress_dropped);
        // And a refresh after the swap changes nothing either.
        assert!(!reload_if_changed(&s).await.unwrap());
        let (status, _, _) = bytes(&s, &first, None).await;
        assert_eq!(status, want, "refused: {refused}");
        match (before, s.snapshot.load().loc_alto.get()) {
            (Some(a), Some(b)) => assert!(Arc::ptr_eq(&a, &b)),
            (None, None) => assert!(refused),
            _ => panic!("the version's index changed under it"),
        }
        let _ = std::fs::remove_dir_all(&data);
    }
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
    let (index, _dir) = loc_packs();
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
            .with_loc_alto(index),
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
    use usnm_store::pack::{self, key_hash, PackWriter, KIND_LOC_ALTO};
    // An index in which a second page's hash leads to the first page's
    // bytes, as two ids with one hash would.
    const OTHER: &str = "sn99000001_1896-05-04_ed-1_seq-7";
    let dir = tempfile::tempdir().unwrap();
    let (packs, index) = (dir.path().join("packs"), dir.path().join("index"));
    std::fs::create_dir_all(&packs).unwrap();
    std::fs::create_dir_all(&index).unwrap();
    let mut w = PackWriter::new(std::fs::File::create(packs.join(PACK)).unwrap()).unwrap();
    assert!(w
        .add(LOC_ONLY_DOC, KIND_LOC_ALTO, LOC_ALTO.as_bytes(), 3)
        .unwrap());
    w.finish(b"{}").unwrap();
    let names = vec![PACK.to_owned()];
    let (mut entries, _) = pack::merge(&packs, &names).unwrap();
    entries.push(pack::Entry {
        hash: key_hash(OTHER),
        ..entries[0]
    });
    entries.sort_by_key(|e| e.hash);
    let idx = index.join("fixture.idx");
    pack::write_index(std::fs::File::create(&idx).unwrap(), &names, &entries).unwrap();
    let s = Arc::new(
        AppState::new(config(), Arc::new(fixture_backend()), refdata().await)
            .with_alto_store(Arc::new(LocalStore::new(curated_dir())))
            .with_loc_alto(Arc::new(usnm_api::loc_alto::open(&idx).unwrap())),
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
