//! The adapter side of the engine contract `usnm-ocr-engine/1` (ADR-0016,
//! 13 §13.4), for adapters written in Rust: an engine reads one image, and
//! [`serve`] does the rest. It sends `hello`, takes one `page` at a time
//! from stdin, refuses profiles and languages the image doesn't have,
//! writes the engine's output into `/out/<run_id>/` as regular files, and
//! answers with one `result` per page on stdout.
//!
//! An engine that returns text only gets one page-sized block in
//! `boxes.json` (granularity `page`), and the worker derives the stored
//! ALTO and text from it. Adapters never tile, merge tiles or strip
//! markup: the worker does.

pub mod ndlocr;

use std::io::{BufRead, Write};
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use usnm_alto::boxes::{BoxBlock, Boxes, Frame, ReadingOrder, Units, VERSION};
use usnm_alto::{BlockKind, Granularity, Markup};
use usnm_ocr_contract::engine::{
    decode_request, encode, FromAdapter, Hello, Layout, LayoutFile, PageRequest, PageResult,
    ResultError, Status, TextFile, ToAdapter,
};

/// What an engine read on a page.
#[derive(Debug, Clone, PartialEq)]
pub enum Reading {
    /// Engine ALTO, with its own plain text and resolution.
    Alto {
        alto: Vec<u8>,
        text: String,
        dpi: u32,
    },
    /// Plain text only, with its markup.
    Text { text: String, markup: Markup },
    /// Blocks, lines or words with boxes.
    Boxes { boxes: Boxes, markup: Markup },
}

/// Why an engine didn't read a page; never page text.
#[derive(Debug, Clone, PartialEq, thiserror::Error)]
pub enum ReadError {
    #[error("unsupported: {0}")]
    Unsupported(String),
    #[error("bad input: {0}")]
    BadInput(String),
    #[error("{kind}: {message}")]
    Failed {
        kind: String,
        message: String,
        /// The engine is in a bad state: the worker should restart the
        /// instance.
        restart: bool,
    },
    /// The deadline passed, and everything started for the page is
    /// stopped.
    #[error("timeout")]
    Timeout,
}

/// An engine behind the adapter.
pub trait Reader {
    /// Reads the image at `image` (the request's path, as the adapter
    /// sees it) for `req`, stopping by `deadline`.
    fn read(
        &mut self,
        req: &PageRequest,
        image: &Path,
        deadline: Instant,
    ) -> Result<Reading, ReadError>;
}

/// Where the request's `/in` and `/out` are for this process: `/` in a
/// container, or another directory for a test.
#[derive(Debug, Clone)]
pub struct Root(pub PathBuf);

impl Root {
    fn map(&self, path: &str) -> PathBuf {
        self.0.join(path.trim_start_matches('/'))
    }
}

/// The one page-sized text block of a text-only reading, in the image's
/// pixels.
pub fn page_boxes(text: &str, width: u32, height: u32) -> Boxes {
    let (w, h) = (f64::from(width), f64::from(height));
    Boxes {
        v: VERSION,
        units: Units::Px,
        frame: Frame {
            width: w,
            height: h,
        },
        granularity: Granularity::Page,
        reading_order: ReadingOrder::Engine,
        blocks: vec![BoxBlock {
            bbox: [0.0, 0.0, w, h],
            kind: BlockKind::Text,
            order: None,
            dir: None,
            lang: None,
            label: None,
            conf: None,
            text: Some(text.to_owned()),
            lines: Vec::new(),
            polygon: None,
        }],
    }
}

fn failure(
    req: &PageRequest,
    status: Status,
    kind: &str,
    message: &str,
    restart: bool,
) -> PageResult {
    // At most 2 KiB (13 §13.4.4), cut on a character boundary.
    let mut m = message.to_owned();
    while m.len() > usnm_ocr_contract::engine::MAX_ERROR_MESSAGE {
        m.pop();
    }
    PageResult {
        engine_stats: Default::default(),
        error: Some(ResultError {
            kind: kind.to_owned(),
            message: m,
        }),
        layout: None,
        markup: Markup::None,
        partial: false,
        restart,
        run_id: req.run_id.clone(),
        status,
        text: None,
        warnings: Vec::new(),
    }
}

/// The engine's own text from its boxes, at the finest level that holds
/// text: words joined by spaces, a line per line, a blank line between
/// blocks.
pub fn boxes_text(boxes: &Boxes) -> String {
    let blocks: Vec<String> = boxes
        .blocks
        .iter()
        .filter_map(|b| {
            let lines: Vec<String> = b
                .lines
                .iter()
                .map(|l| {
                    if l.words.is_empty() {
                        l.text.clone().unwrap_or_default()
                    } else {
                        l.words
                            .iter()
                            .map(|w| w.text.as_str())
                            .collect::<Vec<_>>()
                            .join(" ")
                    }
                })
                .filter(|t| !t.is_empty())
                .collect();
            let t = if lines.is_empty() {
                b.text.clone().unwrap_or_default()
            } else {
                lines.join("\n")
            };
            (!t.is_empty()).then_some(t)
        })
        .collect();
    blocks.join("\n\n")
}

/// Writes a regular file, mode 0644, in the page's out directory.
fn write_file(dir: &Path, name: &str, bytes: &[u8]) -> std::io::Result<()> {
    let mut opts = std::fs::OpenOptions::new();
    opts.write(true).create_new(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.mode(0o644);
    }
    opts.open(dir.join(name))?.write_all(bytes)
}

/// Answers one page.
pub fn answer<R: Reader>(
    hello: &Hello,
    reader: &mut R,
    root: &Root,
    req: &PageRequest,
) -> PageResult {
    let start = Instant::now();
    let deadline = start + Duration::from_millis(req.deadline_ms);
    let Some(profile) = hello.profile(&req.profile) else {
        return failure(
            req,
            Status::Unsupported,
            "profile",
            &format!("no profile {}", req.profile),
            false,
        );
    };
    if !profile.languages.contains(&req.language) {
        return failure(
            req,
            Status::Unsupported,
            "language",
            &format!("profile {} doesn't read {}", req.profile, req.language),
            false,
        );
    }
    if let Some(k) = req.options.keys().find(|k| !profile.tunable.contains(k)) {
        return failure(
            req,
            Status::Unsupported,
            "option",
            &format!("profile {} has no option {k}", req.profile),
            false,
        );
    }
    let image = root.map(&req.image.path);
    let reading = match reader.read(req, &image, deadline) {
        Ok(r) => r,
        Err(ReadError::Unsupported(m)) => {
            return failure(req, Status::Unsupported, "unsupported", &m, false)
        }
        Err(ReadError::BadInput(m)) => {
            return failure(req, Status::BadInput, "bad_input", &m, false)
        }
        Err(ReadError::Failed {
            kind,
            message,
            restart,
        }) => return failure(req, Status::Failed, &kind, &message, restart),
        Err(ReadError::Timeout) => {
            return failure(
                req,
                Status::Timeout,
                "timeout",
                "the page passed its deadline",
                false,
            )
        }
    };
    let (layout, text, markup, name, kind, alto_dpi) = match reading {
        Reading::Alto { alto, text, dpi } => (
            alto,
            text,
            Markup::None,
            "layout.xml",
            Layout::Alto,
            Some(f64::from(dpi)),
        ),
        Reading::Text { text, markup } => (
            serde_json::to_vec(&page_boxes(&text, req.image.width, req.image.height))
                .expect("serializable boxes"),
            text,
            markup,
            "boxes.json",
            Layout::Boxes,
            None,
        ),
        Reading::Boxes { boxes, markup } => {
            let text = boxes_text(&boxes);
            (
                serde_json::to_vec(&boxes).expect("serializable boxes"),
                text,
                markup,
                "boxes.json",
                Layout::Boxes,
                None,
            )
        }
    };
    let out = root.map(&req.out);
    let out_str = req.out.trim_end_matches('/');
    let written = write_file(&out, name, &layout)
        .and_then(|()| write_file(&out, "page.txt", text.as_bytes()));
    if let Err(e) = written {
        return failure(
            req,
            Status::Failed,
            "output",
            &format!("writing the output: {e}"),
            false,
        );
    }
    PageResult {
        engine_stats: Default::default(),
        error: None,
        layout: Some(LayoutFile {
            alto_dpi,
            kind,
            path: format!("{out_str}/{name}"),
        }),
        markup,
        partial: false,
        restart: false,
        run_id: req.run_id.clone(),
        status: Status::Ok,
        text: Some(TextFile {
            path: format!("{out_str}/page.txt"),
        }),
        warnings: Vec::new(),
    }
}

/// Runs the protocol until stdin closes: `hello`, then one `result` per
/// `page`. A line that isn't a contract request ends the adapter with an
/// error, as the worker treats a broken line from the adapter.
pub fn serve<R: Reader>(
    hello: &Hello,
    reader: &mut R,
    root: &Root,
    input: impl BufRead,
    mut output: impl Write,
) -> anyhow::Result<()> {
    output.write_all(&encode(&FromAdapter::Hello(hello.clone())))?;
    output.flush()?;
    for line in input.split(b'\n') {
        let line = line?;
        if line.iter().all(u8::is_ascii_whitespace) {
            continue;
        }
        let ToAdapter::Page(req) = decode_request(&line)?;
        let result = answer(hello, reader, root, &req);
        output.write_all(&encode(&FromAdapter::Result(result)))?;
        output.flush()?;
    }
    Ok(())
}

/// The sha256 of a file, as lowercase hex.
pub use usnm_core::digest::sha256_file;

#[cfg(test)]
mod tests {
    use super::*;
    use usnm_ocr_contract::engine::{
        Adapter, Cancel, DpiSource, EngineInfo, Image, ModelsLoaded, Profile, CONTRACT,
    };

    struct Fake;

    impl Reader for Fake {
        fn read(
            &mut self,
            req: &PageRequest,
            image: &Path,
            _: Instant,
        ) -> Result<Reading, ReadError> {
            let bytes = std::fs::read(image).map_err(|e| ReadError::BadInput(e.to_string()))?;
            if bytes == b"crash" {
                return Err(ReadError::Failed {
                    kind: "engine".into(),
                    message: "x".repeat(5000),
                    restart: true,
                });
            }
            Ok(Reading::Text {
                text: format!(
                    "read {} in {}",
                    String::from_utf8_lossy(&bytes),
                    req.language
                ),
                markup: Markup::None,
            })
        }
    }

    pub(crate) fn hello() -> Hello {
        Hello {
            adapter: Adapter {
                lang: "rust".into(),
                name: "fake".into(),
                version: "0".into(),
            },
            cancel: Cancel::Adapter,
            contract: CONTRACT,
            deterministic: true,
            engine: EngineInfo {
                components: None,
                family: "fake".into(),
                id: "fake-1".into(),
                version: "1".into(),
            },
            granularity: Granularity::Page,
            layout: Layout::Boxes,
            models: Vec::new(),
            models_loaded: ModelsLoaded::AtStart,
            profiles: vec![Profile {
                id: "eng".into(),
                languages: vec!["eng".into()],
                models: Vec::new(),
                tunable: vec!["psm".into()],
            }],
        }
    }

    fn request(run: &str, profile: &str, language: &str) -> String {
        let req = PageRequest {
            deadline_ms: 10_000,
            image: Image {
                dpi: 300,
                dpi_source: DpiSource::Assumed,
                height: 100,
                path: format!("/in/{run}.jpg"),
                sha256: "00".into(),
                width: 200,
            },
            language: language.into(),
            options: Default::default(),
            out: format!("/out/{run}/"),
            profile: profile.into(),
            run_id: run.into(),
            script: None,
        };
        String::from_utf8(encode(&ToAdapter::Page(req))).unwrap()
    }

    #[test]
    fn engine_text_from_the_finest_level() {
        let json = r#"{"v":1,"units":"px","frame":{"width":100,"height":100},"granularity":"word","reading_order":"engine","blocks":[
          {"bbox":[0,0,50,50],"kind":"text","lines":[{"bbox":[0,0,50,10],"words":[{"bbox":[0,0,10,10],"text":"Die"},{"bbox":[20,0,50,10],"text":"Zeitung"}]},{"bbox":[0,10,50,20],"text":"Seite zwei"}]},
          {"bbox":[50,0,100,50],"kind":"text","text":"Block"}]}"#;
        let b = usnm_alto::boxes::parse(json.as_bytes(), &Default::default()).unwrap();
        assert_eq!(boxes_text(&b), "Die Zeitung\nSeite zwei\n\nBlock");
    }

    #[test]
    fn serves_pages_over_json_lines() {
        let dir = tempfile::tempdir().unwrap();
        let root = Root(dir.path().to_owned());
        for (run, body) in [("r1", "hello"), ("r2", "crash")] {
            std::fs::create_dir_all(dir.path().join("out").join(run)).unwrap();
            std::fs::create_dir_all(dir.path().join("in")).unwrap();
            std::fs::write(dir.path().join(format!("in/{run}.jpg")), body).unwrap();
        }
        let input = [
            request("r1", "eng", "eng"),
            request("r2", "eng", "eng"),
            request("r3", "deu", "deu"),
            request("r4", "eng", "deu"),
        ]
        .concat();
        let mut out = Vec::new();
        serve(&hello(), &mut Fake, &root, input.as_bytes(), &mut out).unwrap();
        let lines: Vec<FromAdapter> = out
            .split(|b| *b == b'\n')
            .filter(|l| !l.is_empty())
            .map(|l| usnm_ocr_contract::engine::decode(l).unwrap())
            .collect();
        assert_eq!(lines.len(), 5);
        assert_eq!(lines[0], FromAdapter::Hello(hello()));
        let FromAdapter::Result(ok) = &lines[1] else {
            panic!()
        };
        assert_eq!(ok.status, Status::Ok);
        assert_eq!(ok.layout.as_ref().unwrap().path, "/out/r1/boxes.json");
        let boxes = usnm_alto::boxes::parse(
            &std::fs::read(dir.path().join("out/r1/boxes.json")).unwrap(),
            &Default::default(),
        )
        .unwrap();
        assert_eq!(boxes, page_boxes("read hello in eng", 200, 100));
        let FromAdapter::Result(failed) = &lines[2] else {
            panic!()
        };
        assert_eq!((failed.status, failed.restart), (Status::Failed, true));
        assert!(failed.error.as_ref().unwrap().message.len() <= 2048);
        for l in &lines[3..] {
            let FromAdapter::Result(r) = l else { panic!() };
            assert_eq!(r.status, Status::Unsupported);
        }
        // A line that isn't a request ends the adapter.
        assert!(serve(&hello(), &mut Fake, &root, &b"garbage\n"[..], Vec::new()).is_err());
    }

    /// A reader that answers with what the image file says: `unsupported`, `bad_input`,
    /// `timeout`, `fail` (not worth a restart), `alto`, `boxes`, or `unread` to panic.
    struct Scripted;

    impl Reader for Scripted {
        fn read(
            &mut self,
            _: &PageRequest,
            image: &Path,
            _: Instant,
        ) -> Result<Reading, ReadError> {
            match std::fs::read_to_string(image).unwrap().as_str() {
                "unsupported" => Err(ReadError::Unsupported("no such script".into())),
                "bad_input" => Err(ReadError::BadInput("not an image".into())),
                "timeout" => Err(ReadError::Timeout),
                "fail" => Err(ReadError::Failed {
                    kind: "engine".into(),
                    message: "it broke".into(),
                    restart: false,
                }),
                "alto" => Ok(Reading::Alto {
                    alto: b"<alto/>".to_vec(),
                    text: "alto text".into(),
                    dpi: 400,
                }),
                "boxes" => Ok(Reading::Boxes {
                    boxes: page_boxes("one\n\ntwo", 200, 100),
                    markup: Markup::None,
                }),
                other => panic!("the reader should not have been called for {other}"),
            }
        }
    }

    fn page(
        root: &Path,
        run: &str,
        image: &str,
        options: &[(&str, serde_json::Value)],
    ) -> PageRequest {
        std::fs::create_dir_all(root.join("in")).unwrap();
        std::fs::create_dir_all(root.join("out").join(run)).unwrap();
        std::fs::write(root.join("in").join(format!("{run}.jpg")), image).unwrap();
        PageRequest {
            deadline_ms: 10_000,
            image: Image {
                dpi: 300,
                dpi_source: DpiSource::Assumed,
                height: 100,
                path: format!("/in/{run}.jpg"),
                sha256: "00".into(),
                width: 200,
            },
            language: "eng".into(),
            options: options
                .iter()
                .map(|(k, v)| ((*k).to_owned(), v.clone()))
                .collect(),
            out: format!("/out/{run}/"),
            profile: "eng".into(),
            run_id: run.into(),
            script: None,
        }
    }

    #[test]
    fn each_reader_error_becomes_its_own_status_and_only_a_failure_can_ask_for_a_restart() {
        let dir = tempfile::tempdir().unwrap();
        let root = Root(dir.path().to_owned());
        for (image, status, kind) in [
            ("unsupported", Status::Unsupported, "unsupported"),
            ("bad_input", Status::BadInput, "bad_input"),
            ("timeout", Status::Timeout, "timeout"),
            ("fail", Status::Failed, "engine"),
        ] {
            let req = page(dir.path(), image, image, &[]);
            let r = answer(&hello(), &mut Scripted, &root, &req);
            assert_eq!(r.status, status, "{image}");
            assert_eq!(r.error.as_ref().unwrap().kind, kind, "{image}");
            assert!(
                r.layout.is_none() && r.text.is_none() && !r.restart,
                "{image}"
            );
            assert_eq!(r.run_id, image);
        }
    }

    #[test]
    fn engine_alto_and_boxes_are_written_beside_the_page_text() {
        let dir = tempfile::tempdir().unwrap();
        let root = Root(dir.path().to_owned());
        let req = page(dir.path(), "a1", "alto", &[]);
        let r = answer(&hello(), &mut Scripted, &root, &req);
        assert_eq!(r.status, Status::Ok);
        let layout = r.layout.unwrap();
        assert_eq!((layout.kind, layout.alto_dpi), (Layout::Alto, Some(400.0)));
        assert_eq!(layout.path, "/out/a1/layout.xml");
        assert_eq!(r.text.unwrap().path, "/out/a1/page.txt");
        assert_eq!(
            std::fs::read(dir.path().join("out/a1/layout.xml")).unwrap(),
            b"<alto/>"
        );
        assert_eq!(
            std::fs::read_to_string(dir.path().join("out/a1/page.txt")).unwrap(),
            "alto text"
        );

        let req = page(dir.path(), "b1", "boxes", &[]);
        let r = answer(&hello(), &mut Scripted, &root, &req);
        let layout = r.layout.unwrap();
        assert_eq!((layout.kind, layout.alto_dpi), (Layout::Boxes, None));
        assert_eq!(layout.path, "/out/b1/boxes.json");
        // The text is the engine's own, from its boxes.
        assert_eq!(
            std::fs::read_to_string(dir.path().join("out/b1/page.txt")).unwrap(),
            boxes_text(&page_boxes("one\n\ntwo", 200, 100))
        );
    }

    #[test]
    fn an_option_the_profile_does_not_tune_is_refused_before_the_engine_runs() {
        let dir = tempfile::tempdir().unwrap();
        let root = Root(dir.path().to_owned());
        // "unread" panics if the reader is called.
        let req = page(dir.path(), "o1", "unread", &[("beam", 5.into())]);
        let r = answer(&hello(), &mut Scripted, &root, &req);
        assert_eq!(r.status, Status::Unsupported);
        let e = r.error.unwrap();
        assert_eq!(e.kind, "option");
        assert!(e.message.contains("beam"), "{}", e.message);
        // A profile the adapter does not have is refused the same way.
        let mut req = page(dir.path(), "o2", "unread", &[]);
        req.profile = "fra".into();
        let r = answer(&hello(), &mut Scripted, &root, &req);
        assert_eq!(
            (r.status, r.error.unwrap().kind),
            (Status::Unsupported, "profile".to_owned())
        );
        // The tunable one is read.
        let req = page(dir.path(), "o3", "alto", &[("psm", 6.into())]);
        assert_eq!(
            answer(&hello(), &mut Scripted, &root, &req).status,
            Status::Ok
        );
    }

    #[test]
    fn output_is_never_written_over_an_existing_file() {
        let dir = tempfile::tempdir().unwrap();
        let root = Root(dir.path().to_owned());
        let req = page(dir.path(), "w1", "alto", &[]);
        std::fs::write(dir.path().join("out/w1/page.txt"), "planted").unwrap();
        let r = answer(&hello(), &mut Scripted, &root, &req);
        assert_eq!(r.status, Status::Failed);
        assert_eq!(r.error.unwrap().kind, "output");
        assert!(r.layout.is_none());
        assert_eq!(
            std::fs::read_to_string(dir.path().join("out/w1/page.txt")).unwrap(),
            "planted"
        );
    }
}
