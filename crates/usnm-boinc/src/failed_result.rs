//! What the BOINC database says about the result of a unit that failed for good (#1869).
//!
//! The server's `spool-out` step reads the result's `exit_status` and its
//! `stderr_out`, and gives the row to `handoff put-spool --failed-result`. [`put`] makes one
//! small object from it, `spool/<job>/failed_result.json` in the hand-off container, next to
//! the job's spool files. `handoff get-spool` copies it down ([`get`]) and `collect` saves it
//! in the journal record when it first marks the job failed ([`read`]).
//!
//! Every reader here is tolerant. A row, a failure line or an object that can't be read is
//! treated as absent and logged. None of this decides whether a page failed, is retried or is
//! dead-lettered, so none of it may stop one.
use anyhow::Context;
use serde::{Deserialize, Serialize};
use std::path::Path;
use usnm_ocr_contract::message::MAX_ERROR_CHARS;
use usnm_ocr_worker::engine::EngineFailure;
use usnm_store::ObjectStore;

/// The object's name under `spool/<job>/` in the hand-off container.
pub const OBJECT: &str = "failed_result.json";
/// The largest object written or read. A failure at its bounds is under 4 KiB as JSON.
pub const MAX_OBJECT: usize = 16 * 1024;
/// The largest database row read: the exit status and `stderr_out` in hex. The column is a
/// BLOB, so at most 64 KiB before the hex.
pub const MAX_ROW: usize = 256 * 1024;

/// The object's name in a spool directory `collect` reads.
pub fn spool_name(workunit: &str) -> String {
    format!("{workunit}__failed_result.json")
}

/// What is known about the result that ended a unit for good. Private, like the journal.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
pub struct FailedResult {
    /// BOINC's `result.exit_status`: the task's status as the client reported it, which is not
    /// the engine's (a native unit exits 117 at its CPU limit and 1 for any other failure).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub exit_status: Option<i32>,
    /// The failure the worker printed on its stderr, or `no_output` for a unit that returned
    /// no files.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub engine_failure: Option<EngineFailure>,
}

impl FailedResult {
    fn known(self) -> Option<Self> {
        (self.exit_status.is_some() || self.engine_failure.is_some()).then_some(self)
    }

    /// From one row of `mysql --batch --skip-column-names`: `exit_status`, a tab, and
    /// `stderr_out` in hex. `no_output` says the unit's marker is `_no_output_files`: its
    /// class is the server's, whatever the result's stderr holds. A part that can't be read
    /// (no row, `NULL`, a status outside `i32`, bad hex, no valid failure line) is left out;
    /// none when nothing is left. The client's escapes in `stderr_out` are undone first
    /// ([`client_unescaped`]).
    pub fn from_row(row: &[u8], no_output: bool) -> Option<Self> {
        let text = String::from_utf8_lossy(row);
        let line = text.lines().next().unwrap_or_default();
        let (status, hex) = line.split_once('\t').unwrap_or((line, ""));
        let engine_failure = if no_output {
            Some(EngineFailure::no_output())
        } else {
            unhex(hex.trim()).and_then(|bytes| {
                EngineFailure::last_in(&String::from_utf8_lossy(&client_unescaped(&bytes)))
            })
        };
        Self {
            exit_status: status.trim().parse().ok(),
            engine_failure,
        }
        .known()
    }

    /// From the object's bytes. Each field is read on its own, so one that can't be read
    /// doesn't take the other with it, and a field a later writer adds is ignored.
    pub fn from_json(bytes: &[u8]) -> Option<Self> {
        let value: serde_json::Value = serde_json::from_slice(bytes).ok()?;
        let object = value.as_object()?;
        Self {
            exit_status: object
                .get("exit_status")
                .and_then(serde_json::Value::as_i64)
                .and_then(|status| i32::try_from(status).ok()),
            engine_failure: object
                .get("engine_failure")
                .filter(|failure| failure.is_object())
                .and_then(|failure| serde_json::from_value::<EngineFailure>(failure.clone()).ok())
                .filter(EngineFailure::is_valid),
        }
        .known()
    }
}

pub(crate) fn unhex(hex: &str) -> Option<Vec<u8>> {
    if !hex.len().is_multiple_of(2) || !hex.is_ascii() {
        return None;
    }
    hex.as_bytes()
        .chunks(2)
        .map(|pair| u8::from_str_radix(std::str::from_utf8(pair).ok()?, 16).ok())
        .collect()
}

/// The length of one of the client's escapes, `&#` and three digits and `;`.
const ESCAPE: usize = 6;

/// The byte a client escape at the start of `text` stands for.
fn escaped_byte(text: &[u8]) -> Option<u8> {
    let digits = text
        .get(..ESCAPE)?
        .strip_prefix(b"&#")?
        .strip_suffix(b";")?;
    let byte: u8 = std::str::from_utf8(digits).ok()?.parse().ok()?;
    (digits.iter().all(u8::is_ascii_digit) && byte > 127).then_some(byte)
}

/// `stderr_out` with the BOINC client's escapes undone. The client writes each byte over 127
/// of a task's stderr as `&#<decimal>;` before it reports the result (`non_ascii_escape` in
/// BOINC's `lib/parse.cpp`), so `é` is `&#195;&#169;` in the database, twelve characters for
/// one. A run of escapes goes back to its bytes where they are UTF-8. An escape whose byte is
/// not part of a character there stays as text, because the task may have printed those six
/// characters itself. The client doesn't mark its own escapes, so a task's own text that
/// spells a whole character this way is read as that character.
pub(crate) fn client_unescaped(stderr: &[u8]) -> Vec<u8> {
    let mut out = Vec::with_capacity(stderr.len());
    let mut at = 0;
    while at < stderr.len() {
        let mut run = Vec::new();
        while let Some(byte) = escaped_byte(&stderr[at + run.len() * ESCAPE..]) {
            run.push(byte);
        }
        if run.is_empty() {
            out.push(stderr[at]);
            at += 1;
            continue;
        }
        let text = &stderr[at..at + run.len() * ESCAPE];
        let mut done = 0;
        while done < run.len() {
            let (valid, bad) = match std::str::from_utf8(&run[done..]) {
                Ok(_) => (run.len() - done, 0),
                Err(e) => {
                    let valid = e.valid_up_to();
                    (valid, e.error_len().unwrap_or(run.len() - done - valid))
                }
            };
            out.extend_from_slice(&run[done..done + valid]);
            done += valid;
            out.extend_from_slice(&text[done * ESCAPE..(done + bad) * ESCAPE]);
            done += bad;
        }
        at += text.len();
    }
    out
}

/// Server side: writes `spool/<id>/failed_result.json` from the database `row` file, for a job
/// whose own unit left `_error` or `_no_output_files` in `spool`. Returns whether it wrote one.
/// A unit with neither marker, a page that ran in a bundle, or a row with nothing readable
/// writes nothing. A `row` that can't be read counts as empty, so a unit with no files still
/// gets its class.
pub async fn put(
    store: &dyn ObjectStore,
    spool: &Path,
    id: &str,
    row: &Path,
) -> anyhow::Result<bool> {
    anyhow::ensure!(usnm_ocr_contract::boinc::is_sha256(id), "invalid job id");
    let workunit = format!("usnm_{id}");
    let no_output = if spool.join(format!("{workunit}_error")).try_exists()? {
        false
    } else {
        let marker = spool.join(format!("{workunit}_no_output_files"));
        if !marker.try_exists()? {
            return Ok(false);
        }
        // A job refused for good had no unit, so no engine failed.
        let note = crate::read(&marker, usnm_ocr_contract::boinc::MAX_JSON)?;
        if crate::bundle::spool::refusal_reason(&note).is_some() {
            return Ok(false);
        }
        true
    };
    let row = crate::read(row, MAX_ROW).unwrap_or_else(|e| {
        eprintln!("failed result row for {id} not read ({e:#}); going on without it");
        Vec::new()
    });
    let Some(found) = FailedResult::from_row(&row, no_output) else {
        return Ok(false);
    };
    let bytes = serde_json::to_vec(&found)?;
    anyhow::ensure!(
        bytes.len() <= MAX_OBJECT,
        "failed result is over its size limit"
    );
    store
        .put(&format!("spool/{id}/{OBJECT}"), bytes, "application/json")
        .await
        .context("writing the failed result")?;
    Ok(true)
}

/// Hand-off job side: copies `spool/<id>/failed_result.json`, when the container has one, into
/// `spool` under [`spool_name`]. With none it removes a copy left there, so `collect` never
/// reads another round's. Never fails: what can't be copied is logged and left out.
pub async fn get(store: &dyn ObjectStore, id: &str, spool: &Path) {
    let target = spool.join(spool_name(&format!("usnm_{id}")));
    let copied = async {
        match store.get(&format!("spool/{id}/{OBJECT}")).await? {
            Some(bytes) => {
                anyhow::ensure!(bytes.len() <= MAX_OBJECT, "over its size limit");
                crate::atomic(&target, &bytes)
            }
            None => match std::fs::remove_file(&target) {
                Err(e) if e.kind() != std::io::ErrorKind::NotFound => Err(e.into()),
                _ => Ok(()),
            },
        }
    }
    .await;
    if let Err(e) = copied {
        eprintln!("failed result for {id} not copied ({e:#}); going on without it");
        let _ = std::fs::remove_file(&target);
    }
}

/// `collect` side: the failed result `get` left in `spool` for `workunit`, if it can be read.
pub fn read(spool: &Path, workunit: &str) -> Option<FailedResult> {
    let path = spool.join(spool_name(workunit));
    if !path.try_exists().unwrap_or(false) {
        return None;
    }
    let found = crate::read(&path, MAX_OBJECT)
        .ok()
        .and_then(|bytes| FailedResult::from_json(&bytes));
    if found.is_none() {
        eprintln!("failed result for {workunit} not readable; going on without it");
    }
    found
}

/// A dead letter's `error` for a failed job: the journal's terminal reason and, when the record
/// has a valid engine failure, its class. Only the class goes in: dead letters are shown in
/// status documents, so the exit status, signal and stderr text stay in the journal. A reason
/// too long to take the class within the dead letter's bound is kept as it is.
pub fn dead_letter_error(error: &str, failure: Option<&EngineFailure>) -> String {
    let Some(failure) = failure.filter(|failure| failure.is_valid()) else {
        return error.to_owned();
    };
    let with_class = format!("{error}; engine failure class {}", failure.class);
    if with_class.chars().count() <= MAX_ERROR_CHARS {
        with_class
    } else {
        error.to_owned()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const ID: &str = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa";

    fn hex(text: &str) -> String {
        text.bytes().map(|b| format!("{b:02X}")).collect()
    }

    fn failure() -> EngineFailure {
        EngineFailure {
            class: "exit".into(),
            exit_status: Some(3),
            signal: None,
            stderr_tail: Some("Error in pixRead: not an image".into()),
        }
    }

    fn stderr() -> String {
        format!(
            "<core_client_version>8.0.2</core_client_version>\n<![CDATA[\n<stderr_txt>\n\
             Error: engine failed\n{}\ncleanup done\n</stderr_txt>\n]]>\n",
            failure().line()
        )
    }

    #[test]
    fn a_row_gives_the_task_status_and_the_failure_line() {
        let row = format!("1\t{}\n", hex(&stderr()));
        assert_eq!(
            FailedResult::from_row(row.as_bytes(), false),
            Some(FailedResult {
                exit_status: Some(1),
                engine_failure: Some(failure())
            })
        );
        // Lowercase hex, a negative status and a stderr cut inside a character at its start.
        let mut cut = "é".as_bytes()[1..].to_vec();
        cut.extend_from_slice(stderr().as_bytes());
        let lower: String = cut.iter().map(|b| format!("{b:02x}")).collect();
        assert_eq!(
            FailedResult::from_row(format!("-1073741819\t{lower}").as_bytes(), false),
            Some(FailedResult {
                exit_status: Some(-1073741819),
                engine_failure: Some(failure())
            })
        );
    }

    /// What the BOINC client does to a task's stderr before it reports it.
    fn client_escaped(text: &str) -> String {
        text.bytes()
            .map(|b| match b {
                128.. => format!("&#{b};"),
                _ => char::from(b).to_string(),
            })
            .collect()
    }

    #[test]
    fn the_clients_escapes_are_undone_before_the_line_is_checked() {
        use usnm_ocr_worker::engine::FAILURE_TAIL_CHARS;
        // A tail at its bound, all of it outside ASCII: 400 characters, 4,800 in the database.
        let longest = EngineFailure {
            stderr_tail: Some("é".repeat(FAILURE_TAIL_CHARS)),
            ..failure()
        };
        // Text the engine printed itself that looks like an escape, beside real ones.
        let literal = EngineFailure {
            stderr_tail: Some("Zeitungsköpfe &#233; &amp; &#38; é&#233; &#19 ß 語".into()),
            ..failure()
        };
        for failure in [longest, literal, failure()] {
            let stderr = client_escaped(&format!(
                "<stderr_txt>\nTür nicht gefunden\n{}\naufgeräumt\n</stderr_txt>\n",
                failure.line()
            ));
            assert!(stderr.is_ascii());
            assert_eq!(
                FailedResult::from_row(format!("1\t{}\n", hex(&stderr)).as_bytes(), false),
                Some(FailedResult {
                    exit_status: Some(1),
                    engine_failure: Some(failure)
                })
            );
        }
        for (escaped, text) in [
            ("&#195;&#169;", "é"),
            ("a&#195;&#169;b&#232;&#170;&#158;", "aéb語"),
            // Not a character: each stays as it is.
            ("&#233;", "&#233;"),
            ("&#195;", "&#195;"),
            ("&#195;&#169;&#233;", "é&#233;"),
            ("&#233;&#195;&#169;", "&#233;é"),
            ("&#255;&#195;&#169;&#128;x", "&#255;é&#128;x"),
            ("&#226;&#130;", "&#226;&#130;"),
            // Not the client's: under 128, over 255, another width, cut.
            ("&#38; &#127; &#256; &#999;", "&#38; &#127; &#256; &#999;"),
            ("&#0233; &#xE9; &#19", "&#0233; &#xE9; &#19"),
            ("&#195;&#16", "&#195;&#16"),
            ("&#195", "&#195"),
            ("&#+33;&# 33;", "&#+33;&# 33;"),
            ("", ""),
        ] {
            assert_eq!(
                String::from_utf8_lossy(&client_unescaped(escaped.as_bytes())),
                text,
                "{escaped}"
            );
        }
        // Bytes the client would have escaped are passed on as they are.
        assert_eq!(
            client_unescaped(b"\xff&#195;&#169;\xc3"),
            b"\xff\xc3\xa9\xc3"
        );
    }

    #[test]
    fn a_row_without_a_valid_line_keeps_what_the_database_gives() {
        let only_status = Some(FailedResult {
            exit_status: Some(117),
            engine_failure: None,
        });
        for rest in [
            String::new(),
            "\t".into(),
            "\tNULL".into(),
            "\tnot hex".into(),
            "\tABC".into(),
            format!("\t{}", hex("Error: engine failed\n")),
            format!(
                "\t{}",
                hex("usnm_engine_failure {\"class\":\"exit\",\"exit_st")
            ),
            format!("\t{}", hex("usnm_engine_failure {\"class\":\"crashed\"}\n")),
            format!(
                "\t{}",
                hex("usnm_engine_failure {\"class\":\"exit\",\"host\":\"x\"}\n")
            ),
        ] {
            assert_eq!(
                FailedResult::from_row(format!("117{rest}\n").as_bytes(), false),
                only_status,
                "{rest}"
            );
        }
        // No status either: nothing is known, so nothing is written.
        for row in [
            &b""[..],
            b"\n",
            b"NULL\tNULL\n",
            b"4294967296\t\n",
            b"\xff\xfe",
            b"one\ttwo\tthree",
        ] {
            assert_eq!(FailedResult::from_row(row, false), None, "{row:?}");
        }
        // A valid line with no readable status is still kept.
        assert_eq!(
            FailedResult::from_row(format!("NULL\t{}", hex(&stderr())).as_bytes(), false),
            Some(FailedResult {
                exit_status: None,
                engine_failure: Some(failure())
            })
        );
    }

    #[test]
    fn a_unit_with_no_files_has_the_servers_class() {
        let no_output = Some(EngineFailure::no_output());
        assert_eq!(
            FailedResult::from_row(b"", true),
            Some(FailedResult {
                exit_status: None,
                engine_failure: no_output.clone()
            })
        );
        // Its result's stderr is not read for a class.
        assert_eq!(
            FailedResult::from_row(format!("0\t{}", hex(&stderr())).as_bytes(), true),
            Some(FailedResult {
                exit_status: Some(0),
                engine_failure: no_output
            })
        );
    }

    #[test]
    fn the_object_is_read_field_by_field() {
        let whole = FailedResult {
            exit_status: Some(1),
            engine_failure: Some(failure()),
        };
        let bytes = serde_json::to_vec(&whole).unwrap();
        assert!(bytes.len() <= MAX_OBJECT);
        assert_eq!(FailedResult::from_json(&bytes), Some(whole));
        // The largest valid failure fits the object's bound.
        let largest = FailedResult {
            exit_status: Some(i32::MIN),
            engine_failure: Some(EngineFailure {
                class: "no_output".into(),
                exit_status: Some(i32::MIN),
                signal: Some(i32::MIN),
                stderr_tail: Some("\u{10ffff}".repeat(400)),
            }),
        };
        assert!(largest.engine_failure.as_ref().unwrap().is_valid());
        assert!(serde_json::to_vec(&largest).unwrap().len() <= MAX_OBJECT);
        let status = Some(FailedResult {
            exit_status: Some(1),
            engine_failure: None,
        });
        for text in [
            r#"{"exit_status":1}"#,
            r#"{"exit_status":1,"later_field":true}"#,
            r#"{"exit_status":1,"engine_failure":null}"#,
            r#"{"exit_status":1,"engine_failure":"exit"}"#,
            r#"{"exit_status":1,"engine_failure":["exit"]}"#,
            r#"{"exit_status":1,"engine_failure":{"class":"crashed"}}"#,
            r#"{"exit_status":1,"engine_failure":{"class":"exit","host":"x"}}"#,
            r#"{"exit_status":1,"engine_failure":{"class":"exit","stderr_tail":"a\nb"}}"#,
        ] {
            assert_eq!(FailedResult::from_json(text.as_bytes()), status, "{text}");
        }
        assert_eq!(
            FailedResult::from_json(br#"{"exit_status":"1","engine_failure":{"class":"memory"}}"#),
            Some(FailedResult {
                exit_status: None,
                engine_failure: Some(EngineFailure {
                    class: "memory".into(),
                    exit_status: None,
                    signal: None,
                    stderr_tail: None
                })
            })
        );
        for text in [
            "",
            "{",
            "[]",
            "null",
            "{}",
            r#"{"exit_status":4294967296}"#,
            r#"{"exit_status":1.5}"#,
        ] {
            assert_eq!(FailedResult::from_json(text.as_bytes()), None, "{text}");
        }
    }

    #[tokio::test]
    async fn put_and_get_carry_the_object_and_never_fail_on_its_content() {
        let dir = tempfile::tempdir().unwrap();
        let store = usnm_store::open(dir.path().join("store").to_str().unwrap()).unwrap();
        let store = store.as_ref();
        let spool = dir.path().join("spool");
        let down = dir.path().join("down");
        std::fs::create_dir_all(&spool).unwrap();
        std::fs::create_dir_all(&down).unwrap();
        let row = dir.path().join("row");
        std::fs::write(&row, format!("1\t{}\n", hex(&stderr()))).unwrap();
        let workunit = format!("usnm_{ID}");
        let object = format!("spool/{ID}/{OBJECT}");
        // A unit that didn't fail writes nothing.
        assert!(!put(store, &spool, ID, &row).await.unwrap());
        assert!(!store.exists(&object).await.unwrap());
        get(store, ID, &down).await;
        assert_eq!(read(&down, &workunit), None);

        std::fs::write(spool.join(format!("{workunit}_error")), "0x2\n").unwrap();
        assert!(put(store, &spool, ID, &row).await.unwrap());
        get(store, ID, &down).await;
        assert_eq!(
            read(&down, &workunit),
            Some(FailedResult {
                exit_status: Some(1),
                engine_failure: Some(failure())
            })
        );
        // A row with nothing readable, or no row file, writes nothing for a failed unit.
        std::fs::write(&row, "NULL\tNULL\n").unwrap();
        std::fs::remove_file(dir.path().join("store").join(&object)).unwrap();
        assert!(!put(store, &spool, ID, &row).await.unwrap());
        assert!(!put(store, &spool, ID, &dir.path().join("missing"))
            .await
            .unwrap());
        // With no object in the container, an earlier copy is removed.
        get(store, ID, &down).await;
        assert_eq!(read(&down, &workunit), None);
        assert!(!down.join(spool_name(&workunit)).exists());

        // A unit with no files gets its class even when the row can't be read.
        std::fs::remove_file(spool.join(format!("{workunit}_error"))).unwrap();
        std::fs::write(spool.join(format!("{workunit}_no_output_files")), "").unwrap();
        assert!(put(store, &spool, ID, &dir.path().join("missing"))
            .await
            .unwrap());
        get(store, ID, &down).await;
        assert_eq!(
            read(&down, &workunit),
            Some(FailedResult {
                exit_status: None,
                engine_failure: Some(EngineFailure::no_output())
            })
        );

        // An object that can't be used is left out, and nothing fails.
        for bytes in [b"not json".to_vec(), vec![b' '; MAX_OBJECT + 1]] {
            store.put(&object, bytes, "application/json").await.unwrap();
            get(store, ID, &down).await;
            assert_eq!(read(&down, &workunit), None);
        }
        assert!(put(store, &spool, "not-a-job", &row).await.is_err());
    }

    #[test]
    fn a_dead_letter_takes_the_class_and_nothing_else() {
        let reason = crate::terminal_reason(Some(b"0x2\n"), 1800);
        assert_eq!(dead_letter_error(&reason, None), reason);
        assert_eq!(
            dead_letter_error(&reason, Some(&failure())),
            format!("{reason}; engine failure class exit")
        );
        let text = dead_letter_error(&reason, Some(&failure()));
        assert!(!text.contains("pixRead") && !text.contains('3'), "{text}");
        assert_eq!(
            dead_letter_error(
                &crate::terminal_reason(None, 600),
                Some(&EngineFailure::no_output())
            ),
            "BOINC workunit returned no output files (page deadline 600 s); engine failure class no_output"
        );
        // An invalid failure (a record read without `load`) adds nothing.
        let mut unknown = failure();
        unknown.class = "crashed; see /home/x".into();
        assert_eq!(dead_letter_error(&reason, Some(&unknown)), reason);
        // A reason at the dead letter's bound stays as it is.
        let long = "x".repeat(MAX_ERROR_CHARS - 10);
        assert_eq!(dead_letter_error(&long, Some(&failure())), long);
        let every_bit = crate::terminal_reason(Some(b"0x3f\n"), 3600);
        assert!(
            dead_letter_error(&every_bit, Some(&failure()))
                .chars()
                .count()
                <= MAX_ERROR_CHARS
        );
    }
}
