//! Reading the XML `db_purge` writes: `result_archive_<time>.xml` and `wu_archive_<time>.xml`.
//!
//! The files are read line by line and not as XML: a stopped `db_purge` leaves one without its
//! end, and a result holds what a volunteer's computer sent, which need not be well formed.
//! Every column is on a line of its own at two spaces, `  <name>value</name>`. The columns that
//! hold documents are passed over, all but the job's file names and, for a failed attempt, its
//! log.
use crate::failed_result::client_unescaped;
use anyhow::{ensure, Context};
use std::{
    collections::BTreeMap,
    io::{BufRead, BufReader, Read, Seek, SeekFrom},
    path::Path,
};
use usnm_ocr_worker::engine::EngineFailure;

/// One attempt at a job (a BOINC result).
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Attempt {
    pub id: i64,
    pub workunit: i64,
    pub app: Option<i64>,
    pub app_version: Option<i64>,
    pub host: Option<i64>,
    pub outcome: &'static str,
    /// Why it failed; none for an attempt that didn't.
    pub reason: Option<&'static str>,
    pub exit_status: Option<i64>,
    pub validate_state: Option<i64>,
    pub sent: Option<i64>,
    pub received: Option<i64>,
    /// CPU time of the whole job, which may hold many pages.
    pub cpu_seconds: Option<f64>,
}

/// One job (a BOINC workunit).
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Workunit {
    pub id: i64,
    pub name: String,
    /// The attempt BOINC accepted.
    pub canonical: Option<i64>,
    /// The job's page list below the download directory, when it reads pages.
    pub list: Option<String>,
}

/// How a pass over a result export went.
#[derive(Debug, Default, PartialEq, Eq)]
pub struct Pass {
    /// Attempts by outcome, counted from the lines themselves and not from the records.
    pub source: BTreeMap<String, u64>,
    /// The records without an end, by the attempt's id where the record got that far.
    pub cut_off: Vec<Option<i64>>,
    /// Documents taken to end in a way that a computer could also have sent. The attempts read
    /// must then be the ones in the export's index, which holds nothing from a computer.
    pub uncertain_ends: u64,
}

/// The attempts in a result index, `<id> <time> <name>` a line. A last line without its end is
/// passed over.
pub fn index(path: &Path) -> anyhow::Result<Vec<i64>> {
    let text = std::fs::read(path).with_context(|| format!("reading {}", path.display()))?;
    String::from_utf8_lossy(&text)
        .split_inclusive('\n')
        .filter(|line| line.ends_with('\n'))
        .map(|line| {
            line.split_whitespace()
                .next()
                .and_then(|id| id.parse().ok())
                .with_context(|| format!("{}: a line without an id", path.display()))
        })
        .collect()
}

/// Whether the file ends as `db_purge` ends one.
pub fn is_closed(path: &Path) -> anyhow::Result<bool> {
    let mut f = std::fs::File::open(path).with_context(|| format!("reading {}", path.display()))?;
    let len = f.metadata()?.len();
    f.seek(SeekFrom::Start(len.saturating_sub(64)))?;
    let mut end = Vec::new();
    f.read_to_end(&mut end)?;
    Ok(end.trim_ascii_end().ends_with(b"</archive>"))
}

/// BOINC's `result.outcome`.
fn outcome(code: Option<&str>) -> &'static str {
    match code {
        Some("0") => "init",
        Some("1") => "ok",
        Some("2") => "could_not_send",
        Some("3") => "client_error",
        Some("4") => "no_reply",
        Some("5") => "not_needed",
        Some("6") => "validate_error",
        Some("7") => "client_detached",
        _ => "other",
    }
}

/// The status of a page too slow for its time limit.
/// `native::CPU_LIMIT_EXIT`, which isn't there on every platform this builds for.
pub(super) const CPU_LIMIT: i64 = 117;

/// Why an attempt failed, as one fixed word, from its exit status and then its log. The log is
/// text from a volunteer's computer, so nothing of it is kept.
pub fn reason(outcome: &str, exit_status: Option<i64>, log: &str) -> Option<&'static str> {
    match outcome {
        "validate_error" => return Some("validate_error"),
        "no_reply" => return Some("no_reply"),
        "client_error" => {}
        _ => return None,
    }
    match exit_status {
        Some(-186) => return Some("download"),
        Some(-185) => return Some(start_failure(&plain(log))),
        // Windows could not start the program because a library it needs is not there
        // (`STATUS_DLL_NOT_FOUND`).
        Some(-1_073_741_515) => return Some("program_missing"),
        // BOINC's codes for any limit, the disk limit and the memory limit.
        Some(-177 | 196 | 198) => return Some("resource_limit"),
        Some(-226) => return Some("too_many_exits"),
        Some(197 | CPU_LIMIT) => return Some("timed_out"),
        Some(200) => return Some("not_started_in_time"),
        Some(202) => return Some("project_abort"),
        Some(203) => return Some("user_abort"),
        _ => {}
    }
    let log = plain(log);
    let said = worker_said(&log);
    if let Some(word) = said.filter(|word| *word != "reader_failure") {
        return Some(word);
    }
    // The first that matches counts: a cause comes before what it brings about.
    const SAID: [(&str, &[&str]); 11] = [
        (
            "timed_out",
            &[
                "tesseract took over ",
                "exceeded elapsed time limit",
                "deadline exceeded",
            ],
        ),
        ("bad_scan", &["source_truncated", "cut short"]),
        ("killed", &["sigkill"]),
        ("reader_crash", &["sigsegv", "sigabrt", "sigfpe"]),
        ("gpu_lost", &["errordevicelost", "vk::queue::submit"]),
        (
            "no_usable_gpu",
            &[
                "amd identity refusal",
                "device probe timed out",
                "lists no hardware vulkan device",
            ],
        ),
        (
            "model_start",
            &[
                "llama-server start failed",
                "exiting due to model loading error",
            ],
        ),
        ("token_limit", &["token_limit_reached"]),
        ("chat_failed", &["chat completion failed"]),
        (
            "container_start",
            &[
                "container state improper",
                "can only kill running containers",
            ],
        ),
        (
            "reader_failure",
            &["usnm_qwen_failure", "== unit error", "the unit failed"],
        ),
    ];
    let log = log.to_lowercase();
    Some(
        SAID.iter()
            .find(|(_, signs)| signs.iter().any(|s| log.contains(s)))
            .map(|(word, _)| *word)
            .or(said)
            .unwrap_or("unknown"),
    )
}

/// What kept BOINC from starting the program, from the line its client writes. Windows words the
/// message in the computer's language, so the number counts.
fn start_failure(log: &str) -> &'static str {
    // The client's `task_files_present`. It can also name an input file.
    let missing_file = || {
        let (_, rest) = log.split_once("couldn't start app: Task file ")?;
        let (name, _) = rest.split_once(": file missing")?;
        Some(name.ends_with(".exe") || name.ends_with(".dll"))
    };
    let code = |code: &str| {
        log.split_once("CreateProcess() failed")
            .is_some_and(|(_, rest)| rest.contains(code))
    };
    if code("(0x11c7)") {
        "program_blocked"
    } else if code("(0x2)") || missing_file() == Some(true) {
        "program_missing"
    } else {
        "start"
    }
}

/// The log as the worker wrote it. `db_purge` escapes it as XML, line ends included, over the
/// client's own escapes.
fn plain(log: &str) -> String {
    let log = log
        .replace("&#10;", "\n")
        .replace("&#13;", "\r")
        .replace("&#9;", "\t")
        .replace("&lt;", "<")
        .replace("&gt;", ">")
        .replace("&amp;", "&");
    String::from_utf8_lossy(&client_unescaped(log.as_bytes())).into_owned()
}

/// What the qwen worker's one line about a failed unit starts with (`usnm-qwen-app`'s report).
const QWEN_FAILURE: &str = "USNM_QWEN_FAILURE ";

/// The reason in the line a worker writes about its own failure. `reader_failure` when the line
/// says no more than that the reader failed; the rest of the log may then say why.
fn worker_said(log: &str) -> Option<&'static str> {
    if let Some(failure) = EngineFailure::last_in(log) {
        return Some(match (failure.class.as_str(), failure.signal) {
            ("timeout", _) => "timed_out",
            ("memory", _) => "out_of_memory",
            ("signal", Some(9)) => "killed",
            ("signal", _) => "reader_crash",
            _ => "reader_failure",
        });
    }
    let json = log.rsplit_once(QWEN_FAILURE)?.1;
    let report = serde_json::Deserializer::from_str(json)
        .into_iter::<serde_json::Value>()
        .next()?
        .ok()?;
    let is = |field: &str| report[field] == true;
    // One of our programs did not run at all: the one that lists the GPUs, or the reader.
    let program = match report["program"].as_str() {
        Some("blocked") => Some("program_blocked"),
        Some("missing") => Some("program_missing"),
        Some("not_started") => Some("start"),
        _ => None,
    };
    Some(match report["outcome"].as_str()? {
        "timeout" => "timed_out",
        "no_gpu" => program.unwrap_or("no_usable_gpu"),
        "failed" | "unit_error" if is("model_pin_refused") => "model_refused",
        "failed" | "unit_error" if is("out_of_memory") => "out_of_memory",
        "failed" | "unit_error" => program.unwrap_or("reader_failure"),
        _ => "reader_failure",
    })
}

/// `  <name>value</name>`: a column on one line.
fn column(line: &str) -> Option<(&str, &str)> {
    let rest = line.strip_prefix("  <")?;
    let (name, rest) = rest.split_once('>')?;
    let value = rest.trim_end().strip_suffix('>')?;
    let value = value.strip_suffix(name)?.strip_suffix("</")?;
    (!name.is_empty() && name.bytes().all(|b| b.is_ascii_lowercase() || b == b'_'))
        .then_some((name, value))
}

/// The columns that hold a document, over many lines.
const DOCUMENTS: [&str; 4] = ["xml_doc", "xml_doc_in", "xml_doc_out", "stderr_out"];

/// The most `xml_doc_out` can hold: BOINC cuts it off there (`BLOB_SIZE` less its end mark).
const DOC_OUT_MAX: usize = 65_535;

/// Whether `xml_doc_out` ends where a closing tag stands.
#[derive(Clone, Copy, PartialEq, Eq)]
enum End {
    No,
    Yes,
    /// After a bare `<file_info>`. BOINC leaves that of an element too long for its buffer, but
    /// it can also be the start of an element whose text begins with a closing tag.
    Uncertain,
}

/// Judges a closing tag after `before`. `db_purge` writes `xml_doc_out` as the computer sent it,
/// unescaped: `<file_info>` elements, each copied up to its first `</file_info>`. A closing tag
/// anywhere else is the computer's own text.
fn doc_out_end(before: &[u8]) -> End {
    if before.is_empty() || before.ends_with(b"</file_info>") || before.len() == DOC_OUT_MAX {
        End::Yes
    } else if before.ends_with(b"<file_info>") {
        End::Uncertain
    } else {
        End::No
    }
}

/// One record: its columns, and the documents asked for.
#[derive(Default)]
struct Record {
    columns: BTreeMap<String, String>,
    document: String,
    /// Its `xml_doc_out` was taken to end at an uncertain place.
    uncertain: bool,
}

/// How a pass over an export's records went.
#[derive(Default)]
struct Records {
    /// The records without an end, by id where they got that far.
    cut_off: Vec<Option<i64>>,
    uncertain_ends: u64,
}

impl Record {
    fn text(&self, name: &str) -> Option<&str> {
        self.columns.get(name).map(String::as_str)
    }
    fn int(&self, name: &str) -> Option<i64> {
        self.text(name)?.parse().ok()
    }
}

/// Reads `<tag>` … `</tag>` records and gives each to `each`, with the text of the document
/// column `wanted`. `line_seen` first sees every line that isn't inside a document: what a
/// computer sent may hold lines that look like a record's own.
fn records(
    from: impl Read,
    tag: &str,
    wanted: &str,
    mut line_seen: impl FnMut(&str),
    mut each: impl FnMut(Record) -> anyhow::Result<()>,
) -> anyhow::Result<Records> {
    let (begin, end) = (format!("<{tag}>"), format!("</{tag}>"));
    let mut from = BufReader::with_capacity(1 << 20, from);
    let (mut bytes, mut record, mut inside) = (Vec::new(), None::<Record>, None::<&str>);
    let mut done = Records::default();
    // `xml_doc_out` so far, in the bytes of the export.
    let mut doc_out = Vec::new();
    loop {
        bytes.clear();
        if from.read_until(b'\n', &mut bytes)? == 0 {
            break;
        }
        let line = String::from_utf8_lossy(&bytes);
        let bare = line.trim();
        if inside.is_none() {
            line_seen(&line);
            if bare == begin {
                done.cut_off.extend(record.take().map(|r| r.int("id")));
                record = Some(Record::default());
                continue;
            }
        }
        let Some(r) = record.as_mut() else { continue };
        if inside.is_none() {
            if bare == end {
                each(record.take().expect("a record is open"))?;
                continue;
            }
            inside = DOCUMENTS.into_iter().find(|d| {
                line.strip_prefix("  <")
                    .and_then(|l| l.strip_prefix(d))
                    .is_some_and(|l| l.starts_with('>'))
            });
            doc_out.clear();
        }
        match inside {
            Some(name) => {
                if name == wanted {
                    r.document.push_str(&line);
                }
                let ends = if name == "xml_doc_out" {
                    doc_out.extend_from_slice(&bytes);
                    let sent = doc_out.strip_prefix(b"  <xml_doc_out>").unwrap_or(&doc_out);
                    let end = sent
                        .strip_suffix(b"</xml_doc_out>\n")
                        .map_or(End::No, doc_out_end);
                    if end == End::Uncertain {
                        r.uncertain = true;
                        done.uncertain_ends += 1;
                    }
                    let ends = end != End::No;
                    ensure!(
                        ends || sent.len() <= DOC_OUT_MAX,
                        "an xml_doc_out longer than BOINC stores"
                    );
                    ends
                } else {
                    line.trim_end().ends_with(&format!("</{name}>"))
                };
                if ends {
                    inside = None;
                }
            }
            None => {
                let column = column(&line);
                // Had the document gone on, its real end would stand among the columns, and the
                // columns after it would come a second time.
                ensure!(
                    !r.uncertain || column.is_some_and(|(name, _)| !r.columns.contains_key(name)),
                    "it isn't clear where an xml_doc_out ends"
                );
                if let Some((name, value)) = column {
                    r.columns
                        .entry(name.to_owned())
                        .or_insert_with(|| value.to_owned());
                }
            }
        }
    }
    done.cut_off.extend(record.map(|r| r.int("id")));
    Ok(done)
}

/// Every attempt in a result export.
pub fn attempts(
    from: impl Read,
    mut each: impl FnMut(Attempt) -> anyhow::Result<()>,
) -> anyhow::Result<Pass> {
    let mut source: BTreeMap<String, u64> = BTreeMap::new();
    let mut last: Option<&'static str> = None;
    let read = records(
        from,
        "result_archive",
        "stderr_out",
        |line| {
            // The same count from the bare lines, as a check on the records.
            if let Some(("outcome", code)) = column(line) {
                last = Some(outcome(Some(code)));
            } else if line.trim_end() == "</result_archive>" {
                *source
                    .entry(last.take().unwrap_or("other").to_owned())
                    .or_default() += 1;
            }
        },
        |r| {
            let outcome = outcome(r.text("outcome"));
            let exit_status = r.int("exit_status");
            each(Attempt {
                id: r.int("id").context("a result without an id")?,
                workunit: r.int("workunitid").context("a result without its unit")?,
                app: r.int("appid"),
                app_version: r.int("app_version_num"),
                host: r.int("hostid").filter(|h| *h > 0),
                outcome,
                reason: reason(outcome, exit_status, &r.document),
                exit_status,
                validate_state: r.int("validate_state"),
                sent: r.int("sent_time").filter(|t| *t > 0),
                received: r.int("received_time").filter(|t| *t > 0),
                cpu_seconds: r.text("cpu_time").and_then(|t| t.parse().ok()),
            })
        },
    )?;
    Ok(Pass {
        source,
        cut_off: read.cut_off,
        uncertain_ends: read.uncertain_ends,
    })
}

/// Every job in a workunit export. Returns the records cut off.
pub fn workunits(
    from: impl Read,
    mut each: impl FnMut(Workunit) -> anyhow::Result<()>,
) -> anyhow::Result<u64> {
    let read = records(
        from,
        "workunit_archive",
        "xml_doc",
        |_| {},
        |r| {
            let mut lists: Vec<&str> = r
                .document
                // `<project>_download/` in the project's `config.xml`.
                .split("_download/")
                .skip(1)
                .filter_map(|rest| rest.split(['<', '\n', ' ']).next())
                .filter(|path| super::lists::Kind::of(path).is_some())
                .collect();
            lists.sort_unstable();
            lists.dedup();
            let id = r.int("id").context("a workunit without an id")?;
            ensure!(lists.len() <= 1, "workunit {id} names several page lists");
            each(Workunit {
                id,
                name: r
                    .text("name")
                    .context("a workunit without a name")?
                    .to_owned(),
                canonical: r.int("canonical_resultid").filter(|c| *c > 0),
                list: lists.first().map(|&l| l.to_owned()),
            })
        },
    )?;
    Ok(read.cut_off.len() as u64)
}
