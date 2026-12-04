//! Early NDNP ALTO 1.x (#2169): the CCS namespace `http://schema.ccs-gmbh.com/ALTO` with NDNP's
//! `alto-1-4.xsd`, in 1/1200 inch. `tests/data/ndnp-alto-1x.xml` is a small page written in the
//! shape of those files (the root, `Description`, `Styles`, ids and attributes as an early batch
//! has them); it is not a copy of one.

use usnm_alto::{
    check, parse, parse_with_languages, text, AltoError, AltoVersion, Granularity, Limits,
    ParseError, ParseOptions, Rect,
};

const CCS: &str = "http://schema.ccs-gmbh.com/ALTO";

fn fixture() -> String {
    let path = std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/data/ndnp-alto-1x.xml");
    std::fs::read_to_string(path).unwrap()
}

fn at(dpi: f64) -> ParseOptions {
    ParseOptions {
        dpi: Some(dpi),
        ..ParseOptions::default()
    }
}

#[test]
fn the_ccs_namespace_is_alto_1x() {
    let p = check(fixture().as_bytes(), &Limits::default()).unwrap();
    assert_eq!(p.version, AltoVersion::V1);
    assert_eq!((p.width, p.height), (19200.0, 26400.0));
    // Only that exact namespace: a near miss is still refused.
    let other = fixture().replace(CCS, "http://schema.ccs-gmbh.com/ALTO/");
    assert_eq!(
        check(other.as_bytes(), &Limits::default()).unwrap_err(),
        AltoError::NotAlto
    );
}

#[test]
fn inch1200_is_scaled_by_the_dpi() {
    let xml = fixture();
    // Without a dpi the file is refused for its unit, not for its namespace.
    assert!(matches!(
        parse(xml.as_bytes(), &ParseOptions::default()),
        Err(ParseError::NeedsDpi(u)) if u == "inch1200"
    ));
    // At 300 dpi a pixel is 4 units.
    let p = parse(xml.as_bytes(), &at(300.0)).unwrap();
    assert_eq!((p.width, p.height), (4800.0, 6600.0));
    assert_eq!(p.granularity, Granularity::Word);
    assert_eq!(p.blocks.len(), 2);
    assert_eq!(p.blocks[0].rect, Rect::new(200.0, 200.0, 2200.0, 500.0));
    let line = &p.blocks[0].lines[0];
    assert_eq!(line.rect, Rect::new(200.0, 200.0, 2200.0, 300.0));
    let words: Vec<_> = line.words.iter().map(|w| w.text.as_str()).collect();
    assert_eq!(words, ["THE", "EVENING", "TIMES."]);
    assert_eq!(line.words[1].rect, Rect::new(650.0, 200.0, 1450.0, 300.0));
    assert_eq!(line.words[1].conf, Some(0.91));
    assert_eq!(p.blocks[0].lines[1].hyphen.as_deref(), Some("-"));
    assert_eq!(p.blocks[1].lines[0].words[1].text, "D.&C.");
    // At 400 dpi a pixel is 3 units.
    let q = parse(xml.as_bytes(), &at(400.0)).unwrap();
    assert_eq!((q.width, q.height), (6400.0, 8800.0));
}

/// The same page under the v2 namespace reads to the same blocks and text, which is how callers
/// read these files before the reader took the CCS namespace.
#[test]
fn reads_the_same_as_under_the_v2_namespace() {
    let v1 = fixture();
    let v2 = v1.replacen(CCS, "http://www.loc.gov/standards/alto/ns-v2#", 1);
    assert_ne!(v1, v2);
    let a = parse_with_languages(v1.as_bytes(), &at(300.0)).unwrap();
    let b = parse_with_languages(v2.as_bytes(), &at(300.0)).unwrap();
    let version = |x: &str| check(x.as_bytes(), &Limits::default()).unwrap().version;
    assert_eq!(
        (version(&v1), version(&v2)),
        (AltoVersion::V1, AltoVersion::V2)
    );
    assert_eq!(a.blocks, b.blocks);
    assert_eq!((a.width, a.height), (b.width, b.height));
    assert_eq!(text(&a), text(&b));
    assert!(text(&a).contains("THE EVENING TIMES."));
}

/// Elements of other namespaces inside a CCS file aren't the page's, as with v2 to v4.
#[test]
fn foreign_elements_in_a_ccs_file_are_not_counted() {
    let xml = fixture().replace(
        "</PrintSpace>",
        r#"<x:TextBlock xmlns:x="http://www.loc.gov/standards/alto/ns-v2#" HPOS="0" VPOS="0" WIDTH="4" HEIGHT="4"/></PrintSpace>"#,
    );
    assert_eq!(parse(xml.as_bytes(), &at(300.0)).unwrap().blocks.len(), 2);
}
