//! The page lists sent with the jobs, which say what a job was to read and how.
use anyhow::{ensure, Context};
use serde_json::Value;
use std::path::Path;
use usnm_core::ids::PageKey;

/// The largest page list read.
const MAX_LIST: usize = 64 << 20;

/// The page lists there are, by the end of their file names.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    /// Tesseract, several pages.
    Bundle,
    /// Tesseract, one page.
    Request,
    /// A vision-language model, on regions of one page or several.
    Qwen,
}

impl Kind {
    pub fn of(path: &str) -> Option<Self> {
        [
            ("_ocr_bundle_json", Self::Bundle),
            ("_request_json", Self::Request),
            ("_qwen_json", Self::Qwen),
        ]
        .into_iter()
        .find_map(|(end, kind)| path.ends_with(end).then_some(kind))
    }

    pub fn name(self) -> &'static str {
        match self {
            Self::Bundle => "ocr_bundle",
            Self::Request => "request",
            Self::Qwen => "qwen",
        }
    }
}

/// One page of a job. The words LoC has for a region, which some lists hold, are left out.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Page {
    pub kind: &'static str,
    pub doc_id: String,
    pub language: Option<String>,
    /// The campaign's name for a set of pages.
    pub group: Option<String>,
    /// Why the page was queued.
    pub queued_for: Option<String>,
    pub scan_sha256: Option<String>,
    /// The program that read: `tesseract` or `llama.cpp`.
    pub reader: &'static str,
    /// Tesseract's version, or the digest of the llama.cpp build.
    pub reader_version: Option<String>,
    pub model: Option<String>,
    pub settings: String,
    pub image_digest: Option<String>,
    pub weights_digest: Option<String>,
    pub prompt_version: Option<i64>,
    /// The regions the job gave, `[x0, y0, x1, y1]` in the scan's pixels. None for a page the
    /// reader divides itself.
    pub regions: Option<Vec<[i32; 4]>>,
}

#[derive(Debug, Clone, PartialEq)]
pub enum List {
    Pages(Vec<Page>),
    Gone,
    Unreadable,
}

fn text(v: &Value, at: &str) -> Option<String> {
    match v.pointer(at)? {
        Value::String(s) => Some(s.clone()),
        Value::Null => None,
        other => Some(other.to_string()),
    }
}

/// `name=value` for each setting the list holds.
fn settings(v: &Value, names: &[(&str, &str)]) -> String {
    let held: Vec<String> = names
        .iter()
        .filter_map(|(name, at)| Some(format!("{name}={}", text(v, at)?)))
        .collect();
    held.join(" ")
}

fn tesseract(job: &Value, kind: Kind) -> Option<Page> {
    let page = text(job, "/message/page")?;
    Some(Page {
        kind: kind.name(),
        doc_id: page.parse::<PageKey>().map_or(page, |k| k.doc_id()),
        language: text(job, "/message/language"),
        group: None,
        queued_for: text(job, "/message/reason"),
        scan_sha256: text(job, "/scan/sha256"),
        reader: "tesseract",
        reader_version: text(job, "/engine/version"),
        model: text(job, "/engine/profile"),
        settings: settings(
            job,
            &[
                ("psm", "/engine/psm"),
                ("dpi", "/engine/dpi"),
                ("timeout_secs", "/engine/timeout_secs"),
            ],
        ),
        image_digest: text(job, "/engine/image"),
        weights_digest: text(job, "/engine/models"),
        prompt_version: None,
        regions: None,
    })
}

fn region(crop: &Value) -> Option<[i32; 4]> {
    let sides = crop.get("box")?.as_array()?;
    let sides: Vec<i32> = sides
        .iter()
        .map(|s| s.as_i64().and_then(|n| i32::try_from(n).ok()))
        .collect::<Option<_>>()?;
    sides.try_into().ok()
}

fn qwen(list: &Value) -> Option<Vec<Page>> {
    let model = text(list, "/model").or_else(|| {
        let models = list.pointer("/engine/models")?.as_array()?;
        let names: Vec<&str> = models
            .iter()
            .filter_map(|m| m.get("name")?.as_str())
            .collect();
        (!names.is_empty()).then(|| names.join("|"))
    });
    let one = |page: &Value| -> Option<Page> {
        Some(Page {
            kind: Kind::Qwen.name(),
            doc_id: text(page, "/doc_id")?,
            language: text(page, "/language"),
            group: text(page, "/group"),
            queued_for: None,
            scan_sha256: text(page, "/input/sha256"),
            reader: "llama.cpp",
            reader_version: text(list, "/engine/llama"),
            model: model.clone(),
            settings: settings(
                list,
                &[("max_tokens_per_1000px2", "/max_tokens_per_1000px2")],
            ),
            image_digest: text(list, "/engine/image"),
            weights_digest: text(list, "/engine/weights"),
            prompt_version: list.pointer("/prompt_version").and_then(Value::as_i64),
            regions: Some(
                page.get("crops")?
                    .as_array()?
                    .iter()
                    .map(region)
                    .collect::<Option<_>>()?,
            ),
        })
    };
    match list.get("pages").and_then(Value::as_array) {
        Some(pages) => pages.iter().map(one).collect(),
        None => Some(vec![one(list)?]),
    }
}

/// The pages of a list of `kind`; none when it isn't one of those known here.
pub fn parse(kind: Kind, bytes: &[u8]) -> Option<Vec<Page>> {
    let v: Value = serde_json::from_slice(bytes).ok()?;
    let pages = match kind {
        Kind::Bundle => v
            .get("pages")?
            .as_array()?
            .iter()
            .map(|p| tesseract(p.get("job")?, kind))
            .collect::<Option<Vec<_>>>()?,
        Kind::Request => vec![tesseract(&v, kind)?],
        Kind::Qwen => qwen(&v)?,
    };
    (!pages.is_empty()).then_some(pages)
}

/// The list at `<fan-out directory>/<file>` below `download`.
///
/// A list counts as gone only when its fan-out directory is there: BOINC never removes those,
/// so without one the download directory itself is missing, and that is an error.
pub fn load(download: &Path, path: &str) -> anyhow::Result<List> {
    let kind = Kind::of(path).context("not a page list")?;
    let plain = |s: &str, ok: fn(u8) -> bool| !s.is_empty() && s.bytes().all(ok);
    let (dir, file) = path.split_once('/').context("a page list with no folder")?;
    ensure!(
        plain(dir, |b| b.is_ascii_hexdigit())
            && plain(file, |b| b.is_ascii_alphanumeric()
                || b == b'_'
                || b == b'-'),
        "unexpected page list name"
    );
    let dir = download.join(dir);
    let file = dir.join(file);
    match std::fs::symlink_metadata(&file) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            ensure!(
                std::fs::metadata(&dir).is_ok_and(|m| m.is_dir()),
                "{} is missing: is the download directory there?",
                dir.display()
            );
            return Ok(List::Gone);
        }
        other => {
            other.with_context(|| format!("reading {}", file.display()))?;
        }
    }
    Ok(parse(kind, &crate::read(&file, MAX_LIST)?).map_or(List::Unreadable, List::Pages))
}
