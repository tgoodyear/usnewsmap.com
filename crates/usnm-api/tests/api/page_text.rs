//! `GET /v1/pages/{doc_id}/alto` and `/words` (06 §6.3.14, #1907) against
//! the synthetic curated store in `fixtures/curated`.

use std::sync::Arc;

use axum::body::Body;
use axum::http::{header, HeaderMap, Request, StatusCode};
use http_body_util::BodyExt;
use serde_json::json;
use tower::ServiceExt;
use usnm_api::{app, AppState};
use usnm_state::ocr_local::{doc_hash, Engine, Entry, OcrLocalPages};
use usnm_store::LocalStore;

use crate::common::{
    config, curated_dir, fixture_backend, get, header_str, layout_state, refdata, LAYOUT_DOC,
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
        format!("\"node1.{STAMP}.{VERSION}\"")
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
    // The release holds LoC's text with some lines of a line job's: the
    // merged page isn't built here, and our lines alone aren't `current`.
    let merged = state_holding(&line_job_engine()).await;
    let (status, _, body) = get(&merged, &uri(LAYOUT_DOC, "words")).await;
    assert_eq!(status, StatusCode::NOT_FOUND, "{body}");
    let (status, _, body) = get(&merged, &uri(LAYOUT_DOC, "words?source=ours")).await;
    assert_eq!(status, StatusCode::OK, "{body}");
}

#[tokio::test]
async fn the_parameters_are_checked() {
    let s = layout_state().await;
    for route in ["alto", "words"] {
        let get = |query: &'static str| {
            let s = s.clone();
            async move { get(&s, &uri(LAYOUT_DOC, &format!("{route}?{query}"))).await }
        };
        // LoC's ALTO isn't held.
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
    let etag = format!("\"node1.{STAMP}.{VERSION}\"");
    for route in ["alto?source=ours", "words?source=ours"] {
        let (status, headers, body) = bytes(&s, &uri(LAYOUT_DOC, route), Some(&etag)).await;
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
