//! `loc-alto-get` writes the page to stdout and nothing else, whatever the telemetry settings.

use std::io::Write;
use std::process::Command;

use usnm_ocr_worker::loc_alto_pack::{run, Options};

const ALTO: &str = r#"<?xml version="1.0"?><alto xmlns="http://www.loc.gov/standards/alto/ns-v2#">
<Layout><Page><PrintSpace><TextBlock><TextLine>
<String CONTENT="The" WC="0.9"/><SP/><String CONTENT="mayor" WC="0.3"/>
</TextLine></TextBlock></PrintSpace></Page></Layout></alto>"#;

#[test]
fn stdout_is_the_page_and_nothing_else() {
    let dir = tempfile::tempdir().unwrap();
    let archives = dir.path().join("in");
    std::fs::create_dir(&archives).unwrap();
    let mut tarbuf = tar::Builder::new(Vec::new());
    let mut h = tar::Header::new_gnu();
    h.set_size(ALTO.len() as u64);
    h.set_mode(0o644);
    h.set_cksum();
    tarbuf
        .append_data(&mut h, "sn1/1900/01/02/ed-1/seq-1/ocr.xml", ALTO.as_bytes())
        .unwrap();
    let mut bz = bzip2::write::BzEncoder::new(Vec::new(), bzip2::Compression::fast());
    bz.write_all(&tarbuf.into_inner().unwrap()).unwrap();
    std::fs::write(archives.join("a_x_ver01.tar.bz2"), bz.finish().unwrap()).unwrap();
    let out = dir.path().join("out");
    run(&Options {
        archives,
        out: out.clone(),
        label: Some("t1".into()),
        workers: 1,
        limit: None,
        min_free_bytes: 0,
        level: 3,
        expect: None,
        allow_partial: false,
    })
    .unwrap();

    let get = |doc: &str| {
        Command::new(env!("CARGO_BIN_EXE_usnm-ocr-worker"))
            // Set, and at the default log level, the worker's other commands log to stdout
            // when they start; a value that isn't a connection string is a warning there.
            .env(
                "APPLICATIONINSIGHTS_CONNECTION_STRING",
                "not a connection string",
            )
            .env_remove("RUST_LOG")
            .args(["loc-alto-get", "--index"])
            .arg(out.join("index/t1.idx"))
            .args(["--doc-id", doc])
            .output()
            .unwrap()
    };
    let found = get("sn1_1900-01-02_ed-1_seq-1");
    assert!(found.status.success());
    assert_eq!(found.stdout, ALTO.as_bytes());
    assert!(found.stderr.is_empty());

    let none = get("sn1_1900-01-02_ed-1_seq-2");
    assert!(!none.status.success());
    assert!(none.stdout.is_empty());
    assert!(String::from_utf8_lossy(&none.stderr).contains("doesn't hold"));

    // An index that isn't in an `index` directory: no packs are looked for beside it.
    let copy = out.join("t1.idx");
    std::fs::copy(out.join("index/t1.idx"), &copy).unwrap();
    let moved = Command::new(env!("CARGO_BIN_EXE_usnm-ocr-worker"))
        .args(["loc-alto-get", "--index"])
        .arg(&copy)
        .args(["--doc-id", "sn1_1900-01-02_ed-1_seq-1"])
        .output()
        .unwrap();
    assert!(!moved.status.success());
    assert!(moved.stdout.is_empty());
    assert!(String::from_utf8_lossy(&moved.stderr).contains("<out>/index/<label>.idx"));
}
