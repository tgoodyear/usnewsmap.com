//! The withdrawals of our own readings (`ocr-local/revoked/*.json`), as the routes that serve a
//! page's newest stored reading apply them.
//!
//! A release leaves out the rows a revocation matches (`usnm_ocr_local::replace::Revocation`,
//! whose fields and checks [`Revocation`] repeats: change them together). The routes serve ALTO
//! files, not rows, so each selector is answered from the file's name or, for the engine, the
//! host and the re-read list, from the file itself. Three things a file can't always answer:
//!
//! - `run`: the import run isn't in the file.
//! - `engine` for a BOINC read, whose header names the program but not the profile.
//! - `from` for a read stamped before it and stored after it. The release compares the row's
//!   `ocred_at`, when the read was uploaded, which is between the two.
//!
//! Such a selector counts as matching when another selector of the revocation does match, so a
//! withdrawn reading isn't served for want of an answer. Alone it withdraws nothing here, and
//! loading it logs a warning. The page holds of the quality database aren't applied: the API has
//! no connection to it.
//!
//! Four answers differ from the release's, each because the careful one would withdraw good
//! readings by the thousand:
//!
//! - `from` is after the time the file was stored: not in the window. An import that stopped after
//!   it stored the file, and was run again on a part the node had uploaded anew, gives its row the
//!   later time. Counting every older file of a node as unanswered would withdraw them all.
//! - `to` is compared with the stamp, unless the file was stored before `to`. So a read stamped
//!   before it and uploaded after it is withdrawn only here, and one stamped at or after it by a
//!   clock that ran ahead is withdrawn only in the release.
//! - A BOINC read's header names a program other than `engine`'s: not that engine's. A revocation
//!   of one engine's reading of a page must leave another engine's reading of it.
//! - A BOINC read names a host that isn't in `hosts`: not a held host's. The release also holds a
//!   job that ran on several hosts when any of them is listed, which only the quality database
//!   knows. List those pages by id to withdraw them here.

use std::collections::HashSet;
use std::sync::{Arc, Mutex, PoisonError};
use std::time::{Duration, Instant};

use chrono::{DateTime, NaiveDateTime, TimeDelta, Utc};
use moka::future::Cache;
use serde::Deserialize;
use usnm_alto::marks::{is_sha256, reading, Reading};
use usnm_state::ocr_local::doc_hash;
use usnm_store::ObjectStore;

use crate::error::ApiError;
use crate::routes::layout::{holding, read_capped, Builds};

const DIR: &str = "ocr-local/revoked";

/// How long a loaded set is used before the files are read again.
const REFRESH: Duration = Duration::from_secs(300);

/// How long a failed first load is answered from memory before the files are tried again.
const RETRY: Duration = Duration::from_secs(10);

/// The largest file read for its notes: the import's own limit (`usnm_ocr_local::checks`), over
/// the routes' `MAX_ALTO_BYTES`, so a withdrawn file too large to serve doesn't hide an older one.
const MAX_READ_BYTES: usize = 32 * 1024 * 1024;

/// How many files' stored times are remembered. A file never changes.
const FILES: u64 = 50_000;

/// How many bytes of what files say about themselves are remembered. A worker's file can say
/// megabytes, so these are counted by size.
const HEAD_BYTES: u64 = 16 * 1024 * 1024;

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
    fn by_name(&self, doc: u64, node: &str) -> Vec<Answer> {
        let mut out = Vec::new();
        if let Some(n) = &self.node {
            out.push((n == node).into());
        }
        if self.has_pages() {
            out.push(self.listed.contains(&doc).into());
        }
        // Only a BOINC read has a host, or a mark that the import takes. Another node's file isn't
        // read to learn that.
        if (self.hosts.is_some() || self.column_cut_reread.is_some()) && !by_boinc(node) {
            out.push(Answer::No);
        }
        if self.run.is_some() {
            out.push(Answer::Unknown);
        }
        out
    }

    /// Whether a selector needs the time the file was stored.
    fn needs_stored(&self) -> bool {
        self.from.is_some() || self.to.is_some()
    }

    /// Whether a selector needs what the file of a reading by `node` says.
    fn needs_head(&self, node: &str) -> bool {
        self.engine.is_some()
            || self.hosts.is_some()
            || self.column_cut_reread.is_some()
            || (self.from.is_some() && !by_boinc(node))
    }

    /// The answers for the time window. The reading was uploaded after its stamp, and before
    /// the file was stored.
    fn by_time(&self, stored: Option<DateTime<Utc>>, stamp: &str) -> Vec<Answer> {
        let stamped = stamp_time(stamp);
        let mut out = Vec::new();
        if let Some(from) = self.from {
            out.push(if stored.is_some_and(|at| at < from) {
                Answer::No
            } else if stamped.is_some_and(|at| at >= from) {
                Answer::Yes
            } else {
                Answer::Unknown
            });
        }
        if let Some(to) = self.to {
            out.push(match stamped {
                _ if stored.is_some_and(|at| at < to) => Answer::Yes,
                Some(at) => (at < to).into(),
                None => Answer::Unknown,
            });
        }
        out
    }

    /// The answers the file's header and notes give.
    fn by_head(&self, head: &Reading, node: &str) -> Vec<Answer> {
        let mut out = Vec::new();
        // One of our own nodes uploads a page after reading it. A BOINC file's time is by the
        // volunteer's clock, which may run ahead.
        if let Some(from) = self.from.filter(|_| !by_boinc(node)) {
            let read = head
                .processed
                .as_ref()
                .and_then(|t| DateTime::parse_from_rfc3339(t).ok());
            if read.is_some_and(|at| at >= from) {
                out.push(Answer::Yes);
            }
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
            out.push(if head.hosts.is_empty() {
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

/// About how many bytes a remembered [`Reading`] takes.
fn head_size(path: &str, r: &Reading) -> u32 {
    let text = [&r.engine, &r.software, &r.processed, &r.column_cut_reread]
        .into_iter()
        .flatten()
        .map(String::capacity)
        .sum::<usize>();
    let hosts = r.hosts.capacity() * size_of::<u64>();
    u32::try_from(size_of::<Reading>() + path.len() + text + hosts).unwrap_or(u32::MAX)
}

/// Whether `node` stands for the BOINC project's reads.
fn by_boinc(node: &str) -> bool {
    node.starts_with("boinc-")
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

type Set = Arc<Vec<Revocation>>;

/// The last load: its set, or why there is none yet.
#[derive(Clone)]
struct Loaded {
    at: Instant,
    set: Result<Set, String>,
}

impl Loaded {
    fn fresh(&self) -> bool {
        self.at.elapsed() < if self.set.is_ok() { REFRESH } else { RETRY }
    }

    fn answer(&self) -> Result<Set, ApiError> {
        self.set
            .clone()
            .map_err(|e| ApiError::Backend(format!("the withdrawn readings can't be read: {e}")))
    }
}

/// The withdrawals in force, loaded on first use and again every [`REFRESH`].
pub(crate) struct Revoked {
    loaded: Mutex<Option<Loaded>>,
    /// Held by the one request that reads the files.
    loading: tokio::sync::Mutex<()>,
    /// What each file says.
    heads: Cache<String, Arc<Reading>>,
    /// When the store says each file was written; a copy may be later than the first write.
    stored: Cache<String, Option<DateTime<Utc>>>,
}

impl Default for Revoked {
    fn default() -> Self {
        Self {
            loaded: Mutex::default(),
            loading: tokio::sync::Mutex::default(),
            heads: Cache::builder()
                .max_capacity(HEAD_BYTES)
                .weigher(|path: &String, r: &Arc<Reading>| head_size(path, r))
                .build(),
            stored: Cache::new(FILES),
        }
    }
}

impl Revoked {
    /// Whether the reading of `doc_id` at `path` is withdrawn. A file that has to be read takes
    /// one of the permits of `builds`.
    pub async fn withdrawn(
        &self,
        store: &Arc<dyn ObjectStore>,
        builds: &Builds,
        doc_id: &str,
        path: &str,
        node: &str,
        stamp: &str,
    ) -> Result<bool, ApiError> {
        let set = self.current(store.as_ref()).await?;
        let doc = doc_hash(doc_id);
        for r in set.iter() {
            let mut answers = r.by_name(doc, node);
            if !answers.contains(&Answer::No) && r.needs_stored() {
                let stored = self.stored(store.as_ref(), path).await?;
                answers.extend(r.by_time(stored, stamp));
            }
            if !answers.contains(&Answer::No) && r.needs_head(node) {
                let head = self.head(store, builds, path).await?;
                answers.extend(r.by_head(&head, node));
            }
            if !answers.contains(&Answer::No) && answers.contains(&Answer::Yes) {
                return Ok(true);
            }
        }
        Ok(false)
    }

    /// The set in force. A failed first load is an error, so a withdrawn reading isn't served
    /// because its file has a typo or the store is down; after that, a failed load keeps the
    /// last good set. One request loads: with a set in hand the others use it meanwhile, and
    /// with none they wait for its result.
    async fn current(&self, store: &dyn ObjectStore) -> Result<Set, ApiError> {
        let last = self.last();
        let _loading = match &last {
            Some(l) if l.fresh() => return l.answer(),
            Some(l) if l.set.is_ok() => match self.loading.try_lock() {
                Ok(guard) => guard,
                Err(_) => return l.answer(),
            },
            _ => self.loading.lock().await,
        };
        // Another request may have loaded it since.
        let last = self.last();
        if let Some(l) = last.as_ref().filter(|l| l.fresh()) {
            return l.answer();
        }
        let set = match (load(store).await, last.map(|l| l.set)) {
            (Ok(set), _) => Ok(Arc::new(set)),
            (Err(e), Some(Ok(kept))) => {
                tracing::warn!(error = %e, "keeping the last loaded withdrawals");
                Ok(kept)
            }
            (Err(e), _) => {
                tracing::error!(error = %e, "the withdrawn readings can't be read");
                Err(e)
            }
        };
        let now = Loaded {
            at: Instant::now(),
            set,
        };
        *self.loaded.lock().unwrap_or_else(PoisonError::into_inner) = Some(now.clone());
        now.answer()
    }

    fn last(&self) -> Option<Loaded> {
        self.loaded
            .lock()
            .unwrap_or_else(PoisonError::into_inner)
            .clone()
    }

    /// When the file at `path` was stored.
    async fn stored(
        &self,
        store: &dyn ObjectStore,
        path: &str,
    ) -> Result<Option<DateTime<Utc>>, ApiError> {
        if let Some(at) = self.stored.get(path).await {
            return Ok(at);
        }
        let at = store
            .modified(path)
            .await
            .map_err(|e| ApiError::Backend(e.to_string()))?
            .map(DateTime::from);
        self.stored.insert(path.to_owned(), at).await;
        Ok(at)
    }

    /// What the file at `path` says. A file gone since the listing says nothing. It is read
    /// whole: the controller's notes come after whatever the worker wrote. Requests for the
    /// same file share one read, which holds a layout build's permit until it ends.
    async fn head(
        &self,
        store: &Arc<dyn ObjectStore>,
        builds: &Builds,
        path: &str,
    ) -> Result<Arc<Reading>, ApiError> {
        let read = async {
            let permit = builds.acquire().await?;
            let (store, path) = (store.clone(), path.to_owned());
            holding(permit, async move {
                let bytes = read_capped(store.as_ref(), &path, MAX_READ_BYTES)
                    .await?
                    .unwrap_or_default();
                tokio::task::spawn_blocking(move || Arc::new(reading(&bytes)))
                    .await
                    .map_err(|e| ApiError::Backend(e.to_string()))
            })
            .await?
        };
        self.heads
            .try_get_with_by_ref(path, read)
            .await
            .map_err(|e: Arc<ApiError>| (*e).clone())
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
        let store: Arc<dyn ObjectStore> = Arc::new(LocalStore::new(dir.path()));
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
            .withdrawn(&store, &Builds::default(), DOC, &path, node, stamp)
            .await
            .unwrap()
    }

    #[tokio::test]
    async fn the_name_answers_node_pages_and_time() {
        let to = json!({"node": "node1", "to": "2026-11-01T12:00:01Z"});
        assert!(hit(to.clone(), "node1", OLD, "").await);
        assert!(!hit(to.clone(), "node2", OLD, "").await);
        let late = "20261101T120001000000Z";
        assert!(!hit(to.clone(), "node1", late, "").await);
        // A clock that ran ahead: the file was stored before `to`, whatever its stamp says.
        assert!(hit_stored(to, "node1", late, "", "2026-11-01T12:00:00Z").await);
        let from = json!({"node": "node1", "from": "2026-11-01T12:00:00Z"});
        assert!(!hit_stored(from, "node1", late, "", "2026-11-01T11:59:59Z").await);
        let from = json!({"from": "2026-11-01T12:00:00Z"});
        assert!(hit(from.clone(), "node1", OLD, "").await);
        // The stamp is the start of a run, which may have read the page after `from`.
        for (done, want) in [
            ("2026-11-01T12:03:00Z", true),
            ("2026-11-01T11:59:59Z", false),
        ] {
            let head = format!("<alto><processingDateTime>{done}</processingDateTime>");
            let from = from.clone();
            assert_eq!(
                hit(from.clone(), "node1", "20261101T115000Z", &head).await,
                want
            );
            // A volunteer's clock proves nothing.
            assert!(!hit(from, "boinc-1", "20261101T115000Z", &head).await);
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
        // Notes after more of the worker's text than a header takes.
        let long = format!("<!--{}-->{}", "x".repeat(200_000), boinc_head(&note));
        assert!(hit(json!({"hosts": [208]}), "boinc-1", OLD, &long).await);
        assert!(hit(json!({"column_cut_reread": list()}), "boinc-1", OLD, &long).await);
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

    /// A withdrawn file over the routes' limit is still read, and a time selector alone reads
    /// no file.
    #[tokio::test]
    async fn a_file_is_read_up_to_the_imports_limit_and_only_when_needed() {
        let pad = "x".repeat(crate::routes::layout::MAX_ALTO_BYTES);
        let large = format!("<!--{pad}-->{}", boinc_head(""));
        assert!(hit(json!({"hosts": [208]}), "boinc-1", OLD, &large).await);
        let over = "x".repeat(MAX_READ_BYTES + 1);
        assert!(hit(json!({"to": "2026-12-01T00:00:00Z"}), "node1", OLD, &over).await);
    }

    /// Only a BOINC read can match a host or a re-read list, so another node's file isn't read.
    #[tokio::test]
    async fn another_nodes_file_is_not_read_for_a_host_or_a_list() {
        let over = "x".repeat(MAX_READ_BYTES + 1);
        for r in [
            json!({"hosts": [208]}),
            json!({"column_cut_reread": list()}),
        ] {
            assert!(!hit(r, "node1", OLD, &over).await);
        }
    }

    /// What is remembered of the files is limited by its size, not by the number of files.
    #[tokio::test]
    async fn large_headers_do_not_fill_the_memory() {
        let dir = tempfile::tempdir().unwrap();
        let store: Arc<dyn ObjectStore> = Arc::new(LocalStore::new(dir.path()));
        let time = "9".repeat(5 * 1024 * 1024);
        let head = format!("<alto><processingDateTime>{time}</processingDateTime>");
        let (revoked, builds) = (Revoked::default(), Builds::default());
        for i in 0..6 {
            let path = format!("{i}.xml");
            store
                .put_new(&path, head.clone().into_bytes(), "text/xml")
                .await
                .unwrap();
            let r = revoked.head(&store, &builds, &path).await.unwrap();
            assert_eq!(r.processed.as_deref(), Some(time.as_str()));
        }
        revoked.heads.run_pending_tasks().await;
        assert!(revoked.heads.entry_count() >= 1);
        assert!(revoked.heads.weighted_size() <= HEAD_BYTES);
        let hosts = Reading {
            hosts: vec![1; 1000],
            ..Reading::default()
        };
        assert!(head_size("", &hosts) >= 8000);
    }

    /// Requests for one file share its read, which takes one permit.
    #[tokio::test]
    async fn requests_for_a_file_share_one_read() {
        let dir = tempfile::tempdir().unwrap();
        let store: Arc<dyn ObjectStore> = Arc::new(LocalStore::new(dir.path()));
        store
            .put_new("a.xml", boinc_head("").into_bytes(), "text/xml")
            .await
            .unwrap();
        let (revoked, builds) = (Revoked::default(), Builds::default());
        let heads =
            futures::future::join_all((0..8).map(|_| revoked.head(&store, &builds, "a.xml"))).await;
        let first = heads[0].as_ref().unwrap();
        assert_eq!(first.hosts, [208]);
        assert!(heads
            .iter()
            .all(|h| Arc::ptr_eq(h.as_ref().unwrap(), first)));
        // With every permit taken a new file waits, and is refused as busy.
        let held = (
            builds.acquire().await.unwrap(),
            builds.acquire().await.unwrap(),
        );
        assert!(revoked.head(&store, &builds, "a.xml").await.is_ok());
        assert!(matches!(
            revoked.head(&store, &builds, "b.xml").await,
            Err(ApiError::Busy)
        ));
        drop(held);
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
        let stale = Loaded {
            at: Instant::now()
                .checked_sub(REFRESH)
                .expect("the host has been up for five minutes"),
            set: Ok(Arc::new(vec![Revocation::parse(
                good.to_string().as_bytes(),
            )
            .unwrap()])),
        };
        *revoked.loaded.lock().unwrap() = Some(stale.clone());
        assert_eq!(revoked.current(&store).await.unwrap().len(), 1);
        assert!(revoked.last().unwrap().fresh());
        // While another request reads the files, the stale set answers at once.
        *revoked.loaded.lock().unwrap() = Some(stale);
        let _loading = revoked.loading.lock().await;
        assert_eq!(revoked.current(&store).await.unwrap().len(), 1);
        assert!(!revoked.last().unwrap().fresh());
    }

    #[tokio::test]
    async fn a_failed_first_load_is_remembered_briefly() {
        let dir = tempfile::tempdir().unwrap();
        let store = LocalStore::new(dir.path());
        let path = dir.path().join("ocr-local/revoked/1.json");
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(&path, "{").unwrap();
        let revoked = Revoked::default();
        assert!(revoked.current(&store).await.is_err());
        std::fs::remove_file(&path).unwrap();
        assert!(revoked.current(&store).await.is_err());
        let past = Instant::now().checked_sub(RETRY).unwrap();
        revoked.loaded.lock().unwrap().as_mut().unwrap().at = past;
        assert!(revoked.current(&store).await.unwrap().is_empty());
    }
}
