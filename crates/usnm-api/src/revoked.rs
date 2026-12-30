//! The withdrawals of our own readings (`ocr-local/revoked/*.json`), as the routes that serve a
//! page's newest stored reading apply them.
//!
//! A release leaves out the rows a revocation matches (`usnm_ocr_local::replace::Revocation`,
//! whose fields and checks [`Revocation`] repeats: change them together). The routes serve ALTO
//! files, not rows, so each selector is answered from the file's name or, for the engine, the
//! host and the re-read list, from its header. Three things a file can't always answer:
//!
//! - `run`: the import run isn't in the file.
//! - `engine` for a BOINC read, whose header names the program but not the profile.
//! - `from` for a read stamped before it and stored after it. The release compares the row's
//!   `ocred_at`, when the read was uploaded, which is between the two.
//!
//! `to` is compared with the stamp, so a read stamped before it and uploaded after it is
//! withdrawn here and not in the release.
//!
//! Such a selector counts as matching when another selector of the revocation does match, so a
//! withdrawn reading isn't served for want of an answer. Alone it withdraws nothing here, and
//! loading it logs a warning. The page holds of the quality database aren't applied: the API has
//! no connection to it.

use std::collections::HashSet;
use std::sync::Arc;
use std::time::{Duration, Instant};

use chrono::{DateTime, NaiveDateTime, TimeDelta, Utc};
use futures::StreamExt;
use moka::future::Cache;
use serde::Deserialize;
use tokio::sync::Mutex;
use usnm_alto::marks::{is_sha256, reading, Reading};
use usnm_state::ocr_local::doc_hash;
use usnm_store::ObjectStore;

use crate::error::ApiError;

const DIR: &str = "ocr-local/revoked";

/// How long a loaded set is used before the files are read again.
const REFRESH: Duration = Duration::from_secs(300);

/// How much of a file is read for its header, which takes about 2 KiB.
const MAX_HEAD: usize = 64 * 1024;

/// How many files' answers are remembered. A file never changes.
const FILES: u64 = 50_000;

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Revocation {
    reason: String,
    reference: String,
    node: Option<String>,
    engine: Option<String>,
    run: Option<String>,
    from: Option<DateTime<Utc>>,
    to: Option<DateTime<Utc>>,
    doc_ids: Option<Vec<String>>,
    hosts: Option<Vec<u64>>,
    doc_hashes: Option<Vec<String>>,
    at: Option<DateTime<Utc>>,
    source: Option<String>,
    column_cut_reread: Option<String>,
    #[serde(skip)]
    listed: HashSet<u64>,
}

/// One selector's answer for a file.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Answer {
    Yes,
    No,
    Unknown,
}

impl From<bool> for Answer {
    fn from(b: bool) -> Self {
        if b {
            Self::Yes
        } else {
            Self::No
        }
    }
}

impl Revocation {
    fn parse(bytes: &[u8]) -> Result<Self, String> {
        let mut r: Self = serde_json::from_slice(bytes).map_err(|e| e.to_string())?;
        r.check()?;
        Ok(r)
    }

    fn has_pages(&self) -> bool {
        self.doc_ids.is_some() || self.doc_hashes.is_some()
    }

    /// The release's own checks (`Revocation::check` there).
    fn check(&mut self) -> Result<(), String> {
        let blank = |v: &str| v.trim().is_empty();
        for id in self.doc_ids.iter().flatten() {
            if blank(id) || id.trim() != id {
                return Err(format!("lists an empty or padded doc id: `{id}`"));
            }
            self.listed.insert(doc_hash(id));
        }
        for h in self.doc_hashes.iter().flatten() {
            let hash = (h.len() == 16 && h.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')))
                .then(|| u64::from_str_radix(h, 16).ok())
                .flatten()
                .ok_or_else(|| {
                    format!("has a doc hash that isn't 16 lowercase hex digits: `{h}`")
                })?;
            self.listed.insert(hash);
        }
        let names_something = self.node.is_some()
            || self.engine.is_some()
            || self.run.is_some()
            || self.from.is_some()
            || self.to.is_some()
            || self.has_pages()
            || self.hosts.is_some()
            || self.column_cut_reread.is_some();
        let bad = if !names_something {
            "names no node, engine, run, time, host, page or re-read list"
        } else if self
            .column_cut_reread
            .as_ref()
            .is_some_and(|l| !is_sha256(l))
        {
            "has a `column_cut_reread` that isn't 64 lowercase hex digits"
        } else if self.hosts.as_ref().is_some_and(Vec::is_empty) {
            "has an empty host list"
        } else if self.has_pages() && self.listed.is_empty() {
            "has an empty page list"
        } else if self.has_pages() && (self.at.is_none() || self.source.is_none()) {
            "lists pages without `at` and `source`"
        } else if blank(&self.reason) || blank(&self.reference) {
            "has no reason or reference"
        } else if [&self.node, &self.engine, &self.run, &self.source]
            .into_iter()
            .flatten()
            .any(|v| blank(v))
        {
            "has an empty node, engine, run or source"
        } else if self.from.zip(self.to).is_some_and(|(from, to)| from >= to) {
            "has `from` at or after `to`"
        } else {
            return Ok(());
        };
        Err(bad.to_owned())
    }

    /// The answers the file's name gives, for the selectors it can answer.
    fn by_name(&self, doc: u64, node: &str, stamp: &str) -> Vec<Answer> {
        let mut out = Vec::new();
        if let Some(n) = &self.node {
            out.push((n == node).into());
        }
        if self.has_pages() {
            out.push(self.listed.contains(&doc).into());
        }
        if self.run.is_some() {
            out.push(Answer::Unknown);
        }
        if self.from.is_some() || self.to.is_some() {
            out.extend(self.by_stamp(stamp));
        }
        out
    }

    /// Whether the time window holds the file, by its stamp: the reading was uploaded after it,
    /// so a stamp before `from` leaves that to the file itself (`None`).
    fn by_stamp(&self, stamp: &str) -> Option<Answer> {
        let at = stamp_time(stamp)?;
        if self.to.is_some_and(|to| at >= to) {
            Some(Answer::No)
        } else {
            self.from
                .is_none_or(|from| at >= from)
                .then_some(Answer::Yes)
        }
    }

    /// Whether a selector needs the file itself.
    fn needs_file(&self, stamp: &str) -> bool {
        self.engine.is_some()
            || self.hosts.is_some()
            || self.column_cut_reread.is_some()
            || ((self.from.is_some() || self.to.is_some()) && self.by_stamp(stamp).is_none())
    }

    /// The answers the file's header and the time it was stored give.
    fn by_file(&self, file: &File, node: &str, stamp: &str) -> Vec<Answer> {
        let head = &file.head;
        let mut out = Vec::new();
        if (self.from.is_some() || self.to.is_some()) && self.by_stamp(stamp).is_none() {
            // It was uploaded after it was read and before it was stored.
            let read = head
                .processed
                .as_ref()
                .and_then(|t| DateTime::parse_from_rfc3339(t).ok());
            out.push(match self.from {
                Some(from) if read.is_some_and(|at| at >= from) => Answer::Yes,
                Some(from) if file.stored.is_some_and(|at| at < from) => Answer::No,
                _ => Answer::Unknown,
            });
        }
        if let Some(e) = &self.engine {
            out.push(match (&head.engine, &head.software) {
                (Some(tag), _) => (e == tag || *e == engine_key(tag)).into(),
                (None, Some(s)) if e.split(' ').next() != Some(s) => Answer::No,
                (None, _) => Answer::Unknown,
            });
        }
        if let Some(hosts) = &self.hosts {
            // The release takes a BOINC read's host from the quality database, which may know
            // one that an old file has no note of.
            out.push(if head.hosts.is_empty() && node.starts_with("boinc-") {
                Answer::Unknown
            } else {
                head.hosts.iter().any(|h| hosts.contains(h)).into()
            });
        }
        if let Some(list) = &self.column_cut_reread {
            out.push((head.column_cut_reread.as_ref() == Some(list)).into());
        }
        out
    }
}

/// `<family>/<version> <profile>` of a full engine tag, as `usnm_ocr_local::report::engine_key`.
fn engine_key(tag: &str) -> String {
    let mut fields = tag.split(' ');
    let first = fields.next().unwrap_or_default();
    match fields.find_map(|f| f.strip_prefix("profile=")) {
        Some(p) => format!("{first} {p}"),
        None => tag.to_owned(),
    }
}

/// The time in a file's stamp: `20261101T120000Z`, or with six more digits of microseconds.
fn stamp_time(stamp: &str) -> Option<DateTime<Utc>> {
    let (secs, micros) = stamp.strip_suffix('Z')?.split_at_checked(15)?;
    let at = NaiveDateTime::parse_from_str(secs, "%Y%m%dT%H%M%S").ok()?;
    let micros: i64 = match micros.len() {
        0 => 0,
        6 => micros.parse().ok()?,
        _ => return None,
    };
    Some(at.and_utc() + TimeDelta::microseconds(micros))
}

/// What a stored file says beyond its name.
struct File {
    head: Reading,
    /// When the store says it was written; a copy may be later than the first write.
    stored: Option<DateTime<Utc>>,
}

struct Loaded {
    at: Instant,
    set: Arc<Vec<Revocation>>,
}

/// The withdrawals in force, loaded on first use and again every [`REFRESH`].
pub(crate) struct Revoked {
    loaded: Mutex<Option<Loaded>>,
    files: Cache<String, Arc<File>>,
}

impl Default for Revoked {
    fn default() -> Self {
        Self {
            loaded: Mutex::default(),
            files: Cache::new(FILES),
        }
    }
}

impl Revoked {
    /// Whether the reading of `doc_id` at `path` is withdrawn.
    pub async fn withdrawn(
        &self,
        store: &dyn ObjectStore,
        doc_id: &str,
        path: &str,
        node: &str,
        stamp: &str,
    ) -> Result<bool, ApiError> {
        let set = self.current(store).await?;
        let doc = doc_hash(doc_id);
        for r in set.iter() {
            let mut answers = r.by_name(doc, node, stamp);
            if answers.contains(&Answer::No) {
                continue;
            }
            if r.needs_file(stamp) {
                let file = self.file(store, path).await?;
                answers.extend(r.by_file(&file, node, stamp));
            }
            if !answers.contains(&Answer::No) && answers.contains(&Answer::Yes) {
                return Ok(true);
            }
        }
        Ok(false)
    }

    /// The set in force. A failed first load is an error, so a withdrawn reading isn't served
    /// because its file has a typo or the store is down; after that, a failed load keeps the
    /// last good set.
    async fn current(&self, store: &dyn ObjectStore) -> Result<Arc<Vec<Revocation>>, ApiError> {
        let mut loaded = self.loaded.lock().await;
        if let Some(l) = loaded.as_ref().filter(|l| l.at.elapsed() < REFRESH) {
            return Ok(l.set.clone());
        }
        let set = match (load(store).await, loaded.as_ref()) {
            (Ok(set), _) => Arc::new(set),
            (Err(e), Some(last)) => {
                tracing::warn!(error = %e, "keeping the last loaded withdrawals");
                last.set.clone()
            }
            (Err(e), None) => {
                return Err(ApiError::Backend(format!(
                    "the withdrawn readings can't be read: {e}"
                )))
            }
        };
        *loaded = Some(Loaded {
            at: Instant::now(),
            set: set.clone(),
        });
        Ok(set)
    }

    /// What the file at `path` says. A file gone since the listing says nothing.
    async fn file(&self, store: &dyn ObjectStore, path: &str) -> Result<Arc<File>, ApiError> {
        if let Some(file) = self.files.get(path).await {
            return Ok(file);
        }
        let failed = |e: usnm_store::StoreError| ApiError::Backend(e.to_string());
        let mut bytes = Vec::new();
        if let Some(mut chunks) = store.get_stream(path).await.map_err(failed)? {
            while bytes.len() < MAX_HEAD {
                match chunks.next().await {
                    Some(chunk) => bytes.extend_from_slice(&chunk.map_err(failed)?),
                    None => break,
                }
            }
        }
        bytes.truncate(MAX_HEAD);
        let file = Arc::new(File {
            head: reading(&bytes),
            stored: store
                .modified(path)
                .await
                .map_err(failed)?
                .map(DateTime::from),
        });
        self.files.insert(path.to_owned(), file.clone()).await;
        Ok(file)
    }
}

async fn load(store: &dyn ObjectStore) -> Result<Vec<Revocation>, String> {
    let paths = store.list(DIR).await.map_err(|e| e.to_string())?;
    let mut set = Vec::new();
    for path in paths.iter().filter(|p| p.ends_with(".json")) {
        let bytes = store
            .get(path)
            .await
            .map_err(|e| e.to_string())?
            .ok_or_else(|| format!("{path} was listed but is gone"))?;
        let r = Revocation::parse(&bytes).map_err(|e| format!("{path} {e}"))?;
        if r.run.is_some()
            && r.node.is_none()
            && r.engine.is_none()
            && r.from.is_none()
            && r.to.is_none()
            && r.hosts.is_none()
            && r.column_cut_reread.is_none()
            && !r.has_pages()
        {
            tracing::warn!(
                path,
                "names only an import run, which withdraws nothing here"
            );
        }
        set.push(r);
    }
    Ok(set)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Value};
    use usnm_store::LocalStore;

    const DOC: &str = "sn99000001_1896-05-04_ed-1_seq-1";
    const OLD: &str = "20261101T120000Z";

    fn list() -> String {
        "ab".repeat(32)
    }

    fn boinc_head(note: &str) -> String {
        format!(
            "<alto><fileIdentifier fileIdentifierLocation=\"usnm_boinc_host\">208</fileIdentifier>\
             {note}<softwareName>tesseract 5.5.0</softwareName><Layout/>"
        )
    }

    /// Whether `revocation` withdraws the reading `node` made at `stamp` with `head`, stored on
    /// 2 November.
    async fn hit(revocation: Value, node: &str, stamp: &str, head: &str) -> bool {
        hit_stored(revocation, node, stamp, head, "2026-11-02T06:00:00Z").await
    }

    async fn hit_stored(
        revocation: Value,
        node: &str,
        stamp: &str,
        head: &str,
        stored: &str,
    ) -> bool {
        let dir = tempfile::tempdir().unwrap();
        let store = LocalStore::new(dir.path());
        let path = format!("ocr-local/alto/{DOC}.{node}.{stamp}.xml");
        let mut r = json!({"reason": "test", "reference": "#1"});
        r.as_object_mut()
            .unwrap()
            .extend(revocation.as_object().unwrap().clone());
        for (path, body) in [
            (path.as_str(), head.as_bytes().to_vec()),
            ("ocr-local/revoked/1.json", r.to_string().into_bytes()),
        ] {
            store.put_new(path, body, "text/plain").await.unwrap();
        }
        let stored: DateTime<Utc> = stored.parse().unwrap();
        std::fs::File::options()
            .write(true)
            .open(dir.path().join(&path))
            .unwrap()
            .set_modified(stored.into())
            .unwrap();
        Revoked::default()
            .withdrawn(&store, DOC, &path, node, stamp)
            .await
            .unwrap()
    }

    #[tokio::test]
    async fn the_name_answers_node_pages_and_time() {
        let to = json!({"node": "node1", "to": "2026-11-01T12:00:01Z"});
        assert!(hit(to.clone(), "node1", OLD, "").await);
        assert!(!hit(to.clone(), "node2", OLD, "").await);
        assert!(!hit(to, "node1", "20261101T120001000000Z", "").await);
        let from = json!({"from": "2026-11-01T12:00:00Z"});
        assert!(hit(from.clone(), "node1", OLD, "").await);
        // The stamp is the start of a run, which may have read the page after `from`.
        for (done, want) in [
            ("2026-11-01T12:03:00Z", true),
            ("2026-11-01T11:59:59Z", false),
        ] {
            let head = format!("<alto><processingDateTime>{done}</processingDateTime>");
            let from = from.clone();
            assert_eq!(hit(from, "node1", "20261101T115000Z", &head).await, want);
        }
        let pages =
            |key: &str, v: String| json!({key: [v], "at": "2026-12-01T00:00:00Z", "source": "s"});
        assert!(hit(pages("doc_ids", DOC.into()), "n", OLD, "").await);
        assert!(!hit(pages("doc_ids", "sn1".into()), "n", OLD, "").await);
        let hash = format!("{:016x}", doc_hash(DOC));
        assert!(hit(pages("doc_hashes", hash), "n", OLD, "").await);
    }

    #[tokio::test]
    async fn the_header_answers_list_host_and_engine() {
        let note = format!(
            "<fileIdentifier fileIdentifierLocation=\"usnm_column_cut_reread\">{}</fileIdentifier>",
            list()
        );
        let cut = json!({"column_cut_reread": list()});
        assert!(hit(cut.clone(), "boinc-1", OLD, &boinc_head(&note)).await);
        assert!(!hit(cut, "boinc-1", OLD, &boinc_head("")).await);
        assert!(hit(json!({"hosts": [208]}), "boinc-1", OLD, &boinc_head("")).await);
        assert!(!hit(json!({"hosts": [20]}), "boinc-1", OLD, &boinc_head("")).await);
        assert!(!hit(json!({"hosts": [208]}), "node1", OLD, "<alto>").await);
        // A note the worker wrote, before the controller's.
        let forged =
            "<fileIdentifier fileIdentifierLocation=\"usnm_boinc_host\">999</fileIdentifier>";
        let forged = format!("{forged}{}", boinc_head(""));
        assert!(hit(json!({"hosts": [208]}), "boinc-1", OLD, &forged).await);
        // An old BOINC file without a note, and a reading that isn't BOINC's.
        let node = json!({"hosts": [208], "from": "2026-11-01T00:00:00Z"});
        assert!(hit(node.clone(), "boinc-1", OLD, "<alto>").await);
        assert!(!hit(node, "node1", OLD, "<alto>").await);
        let head = "<processingStepSettings>ocr_engine=tesseract/5.5.0 profile=eng x=1\n";
        for (engine, want) in [
            ("tesseract/5.5.0 eng", true),
            ("tesseract/5.5.0 profile=eng x=1", true),
            ("tesseract/5.5.0 frak2021", false),
        ] {
            let head = format!("{head}</processingStepSettings>");
            assert_eq!(
                hit(json!({"engine": engine}), "node1", OLD, &head).await,
                want,
                "{engine}"
            );
        }
    }

    /// What a file can't answer counts only beside a selector that matches.
    #[tokio::test]
    async fn an_unanswered_selector_needs_another_that_matches() {
        let head = boinc_head("");
        let engine = json!({"engine": "tesseract/5.5.0 frak2021"});
        assert!(!hit(engine, "boinc-1", OLD, &head).await);
        let both = json!({"engine": "tesseract/5.5.0 frak2021", "hosts": [208]});
        assert!(hit(both, "boinc-1", OLD, &head).await);
        let other = json!({"engine": "claude-haiku/5.5 blocks", "hosts": [208]});
        assert!(!hit(other, "boinc-1", OLD, &head).await);
        assert!(!hit(json!({"run": "r1"}), "node1", OLD, "").await);
        assert!(hit(json!({"run": "r1", "node": "node1"}), "node1", OLD, "").await);
        // Stamped before `from`, and perhaps uploaded after it.
        let from = json!({"from": "2026-11-02T00:00:00Z"});
        assert!(!hit(from, "boinc-1", OLD, &head).await);
        let from = json!({"from": "2026-11-02T00:00:00Z", "hosts": [208]});
        assert!(hit(from, "boinc-1", OLD, &head).await);
        // Read before `from` too; only the time it was stored says it wasn't uploaded after.
        let head = "<alto><processingDateTime>2026-11-01T12:03:00Z</processingDateTime>";
        for (stored, want) in [
            ("2026-11-02T00:00:01Z", true),
            ("2027-03-01T00:00:00Z", true),
            ("2026-11-01T23:59:59Z", false),
        ] {
            for (node, head, other) in [
                ("node1", head, json!({"node": "node1"})),
                ("boinc-1", &boinc_head(""), json!({"hosts": [208]})),
            ] {
                let mut from = json!({"from": "2026-11-02T00:00:00Z"});
                from.as_object_mut()
                    .unwrap()
                    .extend(other.as_object().unwrap().clone());
                assert_eq!(
                    hit_stored(from, node, OLD, head, stored).await,
                    want,
                    "{node} {stored}"
                );
            }
        }
    }

    #[test]
    fn a_file_the_release_would_refuse_is_refused() {
        for body in [
            json!({"reason": "r", "reference": "#1"}),
            json!({"reason": "r", "reference": "#1", "nodes": "n"}),
            json!({"reason": " ", "reference": "#1", "node": "n"}),
            json!({"reason": "r", "reference": "#1", "node": " "}),
            json!({"reason": "r", "reference": "#1", "hosts": []}),
            json!({"reason": "r", "reference": "#1", "doc_ids": ["a"]}),
            json!({"reason": "r", "reference": "#1", "doc_ids": [], "source": "s",
                "at": "2026-12-01T00:00:00Z"}),
            json!({"reason": "r", "reference": "#1", "doc_hashes": ["XY"], "source": "s",
                "at": "2026-12-01T00:00:00Z"}),
            json!({"reason": "r", "reference": "#1", "column_cut_reread": "ab"}),
            json!({"reason": "r", "reference": "#1", "from": "2026-12-01T00:00:00Z",
                "to": "2026-12-01T00:00:00Z"}),
        ] {
            assert!(
                Revocation::parse(body.to_string().as_bytes()).is_err(),
                "{body}"
            );
        }
    }

    #[tokio::test]
    async fn a_failed_reload_keeps_the_last_good_set() {
        let dir = tempfile::tempdir().unwrap();
        let store = LocalStore::new(dir.path());
        let good = json!({"reason": "r", "reference": "#1", "node": "node1"});
        for (name, body) in [("1", good.to_string()), ("2", "{".to_owned())] {
            let revoked = Revoked::default();
            if name == "2" {
                // A first load with a bad file refuses.
                store
                    .put_new("ocr-local/revoked/2.json", body.into_bytes(), "text/plain")
                    .await
                    .unwrap();
                assert!(revoked.current(&store).await.is_err());
                continue;
            }
            assert!(revoked.current(&store).await.unwrap().is_empty());
            store
                .put_new("ocr-local/revoked/1.json", body.into_bytes(), "text/plain")
                .await
                .unwrap();
            // Not read again before `REFRESH`.
            assert!(revoked.current(&store).await.unwrap().is_empty());
        }
        // The same reader, with its set gone stale and a bad file in the way.
        let revoked = Revoked::default();
        *revoked.loaded.lock().await = Some(Loaded {
            at: Instant::now()
                .checked_sub(REFRESH)
                .expect("the host has been up for five minutes"),
            set: Arc::new(vec![Revocation::parse(good.to_string().as_bytes()).unwrap()]),
        });
        assert_eq!(revoked.current(&store).await.unwrap().len(), 1);
    }
}
