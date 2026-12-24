//! `usnm-ocr-worker publish-fetched` (12 Step 11, #368): relays the scan
//! server's index to the exchange container, so the seeder, which runs in
//! Azure and can't reach the LAN, queues only pages whose scans are on
//! the storage host.
//!
//! It reads `GET <scan server>/index/full.jsonl` (the fetcher's index, one
//! JSON line per scan written), keeps the full-size scans' (batch, doc_id),
//! and writes them as `usnm_ocr_contract::fetched`'s list to
//! `ocr-out/fetched/<manifest version>/<node>.<stamp>.parquet`, create-only,
//! with the node's own identity. `ocr-sync`'s pickup never lists
//! `fetched/`, and `ocr-out`'s lifecycle rule deletes old lists after 30
//! days. `run --publish-fetched <version>` does the same every
//! `--publish-every-secs` beside the queue loop, on one node.
//!
//! The index is read as a stream, a line at a time, with caps on the line
//! length, the line count and the time, so a large index never sits in
//! memory as text. Lines that aren't a full-size scan with a valid page id
//! and batch are counted and left out.
//!
//! With `--scans-root`, a page is listed only while its scan is still a file
//! under `<root>/{keep,buffer}/<batch>/<lccn>/<date>/<ed>/<seq>.{jp2,jpg}`.
//! The index is append-only. Buffer scans used to be deleted once read,
//! leaving a `.done` marker (a DELETE now leaves the scan in place), so the
//! index still names pages with no file; listing them made the controller
//! claim them, find no scan, release them and claim them again every tick.
//! This only filters out those stale claims. It does not fetch them again:
//! `prefetch` treats a `.done` marker as consumed and skips the page, so a
//! page OCR still wants whose scan was deleted needs its marker dealt with
//! by a separate recovery step.
//!
//! With `--scans-db` (#2351), the pages come from the scan inventory in
//! PostgreSQL instead: every `usnm_fetch.scans` row whose state is `held`,
//! read as the read-only `fetch_publisher` role. The scan server is then not
//! asked at all. The index still names pages whose files were deleted; the
//! inventory names only scans that are there. A database error, or an
//! inventory with no held scan, fails the publish rather than writing an
//! empty or partial list. `--scans-root` still filters the result when set.

pub mod behind;

use std::collections::{HashMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use anyhow::{bail, Context};
use serde::Deserialize;
use tokio::sync::watch;
use usnm_core::ids::PageKey;
use usnm_ocr_contract::fetched::{self, Fetched};
use usnm_ocr_contract::prefetch::Set;
use usnm_store::ObjectStore;

use crate::loc::{ScanFormat, USER_AGENT};

/// The longest index line read (a sidecar is under 1 KiB).
const MAX_LINE: usize = 64 * 1024;
/// The most index lines read: every fetch of both sets, with room.
const MAX_LINES: u64 = 40_000_000;
/// The whole read of the index.
const READ_TIMEOUT: Duration = Duration::from_secs(600);

/// The longest the inventory query may run.
const DB_STATEMENT_TIMEOUT_MS: u64 = 600_000;
/// Rows fetched from the inventory per round trip.
const DB_ROWS_PER_FETCH: i32 = 50_000;

/// Where the list of fetched pages comes from.
#[derive(Clone, PartialEq, Eq)]
pub enum Source {
    /// The scan server, `http://<host>:8380`: its `/index/full.jsonl`.
    Index(String),
    /// The scan inventory's database, a `postgres://` location as
    /// `USNM_FETCH_DB` takes it: its held scans.
    ScansDb(String),
}

impl Source {
    /// The name the summary gives the source.
    pub fn name(&self) -> &'static str {
        match self {
            Source::Index(_) => "index",
            Source::ScansDb(_) => "scans-db",
        }
    }
}

// The database location names key files only, but keep it out of logs anyway.
impl std::fmt::Debug for Source {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Source::Index(url) => f.debug_tuple("Index").field(url).finish(),
            Source::ScansDb(_) => f.write_str("ScansDb(..)"),
        }
    }
}

/// What `publish-fetched` reads and writes.
#[derive(Debug, Clone)]
pub struct Options {
    /// Where the pages come from.
    pub source: Source,
    /// The prefetch manifest's index version the scans were fetched from.
    pub manifest: String,
    /// This node's name, in the list's path.
    pub node_id: String,
    /// The scan server's directory (holding `keep/` and `buffer/`). When
    /// set, pages whose scan is no longer on disk are left out.
    pub scans_root: Option<PathBuf>,
}

/// What one publish did.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Published {
    pub path: String,
    /// [`Source::name`] of the source read.
    pub source: &'static str,
    /// Index lines, or inventory rows, read.
    pub lines: u64,
    pub pages: usize,
    /// Lines left out: scaled scans, unreadable lines, bad ids (for the
    /// inventory, rows whose batch or id the list can't take).
    pub skipped: u64,
    /// Indexed scans left out because their file is gone (for example,
    /// a buffer scan deleted after reading, before deletes were stopped).
    pub missing: usize,
}

#[derive(Deserialize)]
struct IndexLine {
    doc_id: String,
    batch: String,
    resolution: String,
}

/// Folds index lines into the set of full-size scans.
#[derive(Default)]
struct Fold {
    pages: HashSet<Fetched>,
    lines: u64,
    skipped: u64,
    partial: Vec<u8>,
}

impl Fold {
    fn line(&mut self, line: &[u8]) -> anyhow::Result<()> {
        if line.iter().all(u8::is_ascii_whitespace) {
            return Ok(());
        }
        self.lines += 1;
        if self.lines > MAX_LINES {
            bail!("the index has more than {MAX_LINES} lines");
        }
        let page = serde_json::from_slice::<IndexLine>(line)
            .ok()
            .filter(|l| l.resolution == "full")
            .map(|l| Fetched {
                batch: l.batch,
                doc_id: l.doc_id,
            })
            .filter(|p| p.check().is_ok());
        match page {
            Some(p) => {
                self.pages.insert(p);
                if self.pages.len() > fetched::MAX_PAGES {
                    bail!("the index lists more than {} scans", fetched::MAX_PAGES);
                }
            }
            None => self.skipped += 1,
        }
        Ok(())
    }

    fn chunk(&mut self, mut bytes: &[u8]) -> anyhow::Result<()> {
        while let Some(i) = bytes.iter().position(|&b| b == b'\n') {
            let (head, rest) = bytes.split_at(i);
            if self.partial.len() + head.len() > MAX_LINE {
                bail!("an index line is longer than {MAX_LINE} bytes");
            }
            if self.partial.is_empty() {
                self.line(head)?;
            } else {
                self.partial.extend_from_slice(head);
                let line = std::mem::take(&mut self.partial);
                self.line(&line)?;
            }
            bytes = &rest[1..];
        }
        if self.partial.len() + bytes.len() > MAX_LINE {
            bail!("an index line is longer than {MAX_LINE} bytes");
        }
        self.partial.extend_from_slice(bytes);
        Ok(())
    }

    fn finish(mut self) -> anyhow::Result<Self> {
        let rest = std::mem::take(&mut self.partial);
        self.line(&rest)?;
        Ok(self)
    }
}

/// The full-size scans the scan server's index lists.
pub async fn read_index(scan_server: &str) -> anyhow::Result<(HashSet<Fetched>, u64, u64)> {
    let url = format!("{}/index/full.jsonl", scan_server.trim_end_matches('/'));
    let http = reqwest::Client::builder()
        .user_agent(USER_AGENT)
        .connect_timeout(Duration::from_secs(5))
        .timeout(READ_TIMEOUT)
        .build()?;
    let mut resp = http
        .get(&url)
        .send()
        .await
        .with_context(|| format!("GET {url}"))?;
    if !resp.status().is_success() {
        bail!("GET {url}: HTTP {}", resp.status());
    }
    let mut fold = Fold::default();
    while let Some(chunk) = resp
        .chunk()
        .await
        .with_context(|| format!("reading {url}"))?
    {
        fold.chunk(&chunk)?;
    }
    let fold = fold.finish()?;
    Ok((fold.pages, fold.lines, fold.skipped))
}

/// The held scans the BOINC push can serve. `push-boinc-scan.sh` looks only
/// in the scan pool's `keep/` and `buffer/` for a `.jp2` or `.jpg` with its
/// `.json` sidecar, so a page whose one scan is a hand-off copy, another
/// format, or has no sidecar is left out: listing it would let a claim
/// through that the push then reports missing. The inventory records a
/// sha256 only from a sidecar that matched the file's size, so a scan
/// without one is taken as having no usable sidecar.
const HELD_IN_POOL: &str = "SELECT batch, doc_id FROM usnm_fetch.scans \
     WHERE state = 'held' AND store = 'ocr-scans' AND format IN ('jp2', 'jpg') \
     AND sha256 IS NOT NULL \
     AND (relpath LIKE 'keep/%' OR relpath LIKE 'buffer/%')";

/// The held scans in the inventory at `location`. Fails on any database error
/// and when no scan is held, so a wrong or empty database never publishes an
/// empty list.
pub async fn read_scans_db(location: &str) -> anyhow::Result<(HashSet<Fetched>, u64, u64)> {
    let (pages, rows, skipped) = read_held(location).await?;
    if pages.is_empty() {
        bail!("the scan inventory has no held scan it can list ({rows} rows read)");
    }
    Ok((pages, rows, skipped))
}

/// The held scans in the inventory at `location`, read in one read-only
/// transaction. There may be none.
async fn read_held(location: &str) -> anyhow::Result<(HashSet<Fetched>, u64, u64)> {
    let (mut config, tls, what) = usnm_store::pgmq::connection_options(location)?;
    config
        .application_name("usnm-publish-fetched")
        .connect_timeout(Duration::from_secs(10))
        .options(format!(
            "-c statement_timeout={DB_STATEMENT_TIMEOUT_MS} -c default_transaction_read_only=on"
        ));
    let (mut client, connection) = config
        .connect(tls)
        .await
        .with_context(|| format!("connecting to the scan inventory ({what})"))?;
    let conn = tokio::spawn(async move {
        if let Err(error) = connection.await {
            tracing::warn!(%error, "scan inventory connection closed");
        }
    });
    let read = async {
        let tx = client
            .build_transaction()
            .read_only(true)
            .isolation_level(tokio_postgres::IsolationLevel::RepeatableRead)
            .start()
            .await?;
        let portal = tx.bind(HELD_IN_POOL, &[]).await?;
        let mut pages = HashSet::new();
        let (mut rows, mut skipped) = (0u64, 0u64);
        loop {
            let batch = tx.query_portal(&portal, DB_ROWS_PER_FETCH).await?;
            if batch.is_empty() {
                break;
            }
            for row in batch {
                rows += 1;
                let p = Fetched {
                    batch: row.try_get(0)?,
                    doc_id: row.try_get(1)?,
                };
                if p.check().is_err() {
                    skipped += 1;
                    continue;
                }
                pages.insert(p);
                if pages.len() > fetched::MAX_PAGES {
                    bail!(
                        "the scan inventory holds more than {} scans",
                        fetched::MAX_PAGES
                    );
                }
            }
        }
        tx.commit().await?;
        anyhow::Ok((pages, rows, skipped))
    }
    .await
    .with_context(|| format!("reading the held scans from the scan inventory ({what})"));
    drop(client);
    conn.abort();
    read
}

/// How many threads list the issue directories.
const STAT_THREADS: usize = 16;

/// An issue directory's name under a set: batch, LCCN, date, edition.
type IssueDir = (String, String, String, u16);

/// What an issue directory under one set holds: each entry's name and
/// type, from one listing (no stat per scan). Not found is empty; any
/// other error is returned, so an unreadable directory never drops pages.
/// A directory that lists but can't be searched (read without execute on
/// Unix) is an error too: its entry types would pass, but opening a scan
/// in it fails, so its pages couldn't be pushed.
fn list_issue(dir: &Path) -> std::io::Result<HashMap<String, std::fs::FileType>> {
    let mut names = HashMap::new();
    let entries = match std::fs::read_dir(dir) {
        Ok(entries) => entries,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(names),
        Err(e) => {
            return Err(std::io::Error::new(
                e.kind(),
                format!("list {}: {e}", dir.display()),
            ))
        }
    };
    std::fs::metadata(dir.join("."))
        .map_err(|e| std::io::Error::new(e.kind(), format!("search {}: {e}", dir.display())))?;
    for entry in entries {
        let entry = entry
            .map_err(|e| std::io::Error::new(e.kind(), format!("list {}: {e}", dir.display())))?;
        let Ok(name) = entry.file_name().into_string() else {
            continue;
        };
        // From the directory entry; only stats when the file system
        // doesn't give the type.
        let kind = entry
            .file_type()
            .map_err(|e| std::io::Error::new(e.kind(), format!("list {}: {e}", dir.display())))?;
        names.insert(name, kind);
    }
    Ok(names)
}

/// Whether the listing of `dir` holds `<seq>.<ext>` as a file (not a
/// symlink) with its `<seq>.<ext>.json` sidecar as a file (a symlinked
/// sidecar is followed): what `push-boinc-scan.sh` needs to push it.
fn scan_in(
    dir: &Path,
    names: &HashMap<String, std::fs::FileType>,
    seq: u16,
) -> std::io::Result<bool> {
    for f in [ScanFormat::Jp2, ScanFormat::Jpeg] {
        let scan = format!("{seq}.{}", f.ext());
        if !names.get(&scan).is_some_and(|t| t.is_file()) {
            continue;
        }
        let sidecar = format!("{scan}.json");
        match names.get(&sidecar) {
            Some(t) if t.is_file() => return Ok(true),
            Some(t) if t.is_symlink() && is_file(&dir.join(&sidecar))? => return Ok(true),
            _ => {}
        }
    }
    Ok(false)
}

/// The pages of one issue whose scan is on disk, in either set and either
/// format, with its sidecar. Symlinked batch directories are followed.
fn issue_on_disk(
    root: &Path,
    issue: &IssueDir,
    pages: &[(Fetched, u16)],
) -> std::io::Result<Vec<Fetched>> {
    let (batch, lccn, date, edition) = issue;
    let mut kept = Vec::new();
    let mut left: Vec<&(Fetched, u16)> = pages.iter().collect();
    for set in [Set::Keep, Set::Buffer] {
        if left.is_empty() {
            break;
        }
        let dir = root
            .join(set.dir())
            .join(batch)
            .join(lccn)
            .join(date)
            .join(edition.to_string());
        let names = list_issue(&dir)?;
        let mut still = Vec::new();
        for page in left {
            if scan_in(&dir, &names, page.1)? {
                kept.push(page.0.clone());
            } else {
                still.push(page);
            }
        }
        left = still;
    }
    Ok(kept)
}

/// Whether `path` is a file (following a symlink); "not found" is false and
/// any other error is returned.
fn is_file(path: &Path) -> std::io::Result<bool> {
    match std::fs::metadata(path) {
        Ok(m) => Ok(m.is_file()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(false),
        Err(e) => Err(std::io::Error::new(
            e.kind(),
            format!("stat {}: {e}", path.display()),
        )),
    }
}

/// Keeps the pages whose scan is on disk; returns them and how many were
/// left out. Fails if `root` has neither set, so a missing mount never
/// empties the list.
fn keep_on_disk(root: &Path, pages: HashSet<Fetched>) -> anyhow::Result<(HashSet<Fetched>, usize)> {
    if ![Set::Keep, Set::Buffer]
        .into_iter()
        .any(|s| root.join(s.dir()).is_dir())
    {
        bail!(
            "--scans-root {} has neither keep/ nor buffer/",
            root.display()
        );
    }
    let total = pages.len();
    // One listing per issue directory and set, not a stat per scan.
    let mut issues: HashMap<IssueDir, Vec<(Fetched, u16)>> = HashMap::new();
    for p in pages {
        let Ok(key) = PageKey::from_doc_id(&p.doc_id) else {
            continue;
        };
        let dir = (
            p.batch.clone(),
            key.lccn.clone(),
            key.date.format("%Y-%m-%d").to_string(),
            key.edition,
        );
        issues.entry(dir).or_default().push((p, key.seq));
    }
    let issues: Vec<(IssueDir, Vec<(Fetched, u16)>)> = issues.into_iter().collect();
    let chunk = issues.len().div_ceil(STAT_THREADS).max(1);
    let kept: HashSet<Fetched> = std::thread::scope(|s| {
        let handles: Vec<_> = issues
            .chunks(chunk)
            .map(|c| {
                s.spawn(move || -> std::io::Result<Vec<Fetched>> {
                    let mut kept = Vec::new();
                    for (issue, pages) in c {
                        kept.extend(issue_on_disk(root, issue, pages)?);
                    }
                    Ok(kept)
                })
            })
            .collect();
        let mut kept = HashSet::new();
        for h in handles {
            kept.extend(h.join().expect("a listing thread panicked")?);
        }
        Ok::<_, std::io::Error>(kept)
    })
    .context("checking which fetched scans are still on disk")?;
    let missing = total - kept.len();
    Ok((kept, missing))
}

/// `YYYYMMDDTHHMMSSZ`, now.
fn stamp() -> String {
    chrono::Utc::now().format("%Y%m%dT%H%M%SZ").to_string()
}

/// Reads the source and writes the list once.
pub async fn publish(out: &dyn ObjectStore, opts: &Options) -> anyhow::Result<Published> {
    if !usnm_store::is_safe_segment(&opts.manifest) {
        bail!("unsafe manifest version {:?}", opts.manifest);
    }
    let (pages, lines, skipped) = match &opts.source {
        Source::Index(scan_server) => read_index(scan_server).await?,
        Source::ScansDb(location) => read_scans_db(location).await?,
    };
    let (pages, missing) = match opts.scans_root.clone() {
        Some(root) => tokio::task::spawn_blocking(move || keep_on_disk(&root, pages)).await??,
        None => (pages, 0),
    };
    let body = fetched::encode(&opts.manifest, &pages)?;
    let path = fetched::path(&opts.manifest, &opts.node_id, &stamp());
    if !out
        .put_new(&path, body, "application/vnd.apache.parquet")
        .await?
    {
        bail!("{path} already exists");
    }
    Ok(Published {
        path,
        source: opts.source.name(),
        lines,
        pages: pages.len(),
        skipped,
        missing,
    })
}

/// [`publish`] every `every` until `stop`; a failed publish is logged and
/// tried again at the next turn.
pub async fn every(
    out: Arc<dyn ObjectStore>,
    opts: Options,
    every: Duration,
    mut stop: watch::Receiver<bool>,
) {
    loop {
        match publish(out.as_ref(), &opts).await {
            Ok(p) => tracing::info!(
                path = p.path,
                source = p.source,
                lines = p.lines,
                pages = p.pages,
                skipped = p.skipped,
                missing = p.missing,
                "fetched list published"
            ),
            Err(e) => tracing::warn!(
                error = format!("{e:#}"),
                "publishing the fetched list failed"
            ),
        }
        tokio::select! {
            () = tokio::time::sleep(every) => {}
            _ = stop.wait_for(|s| *s) => return,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    pub(super) fn line(doc: &str, batch: &str, res: &str) -> String {
        format!(
            "{{\"doc_id\":\"{doc}\",\"batch\":\"{batch}\",\"batch_version\":1,\"loc_url\":\"u\",\"iiif_base\":\"b\",\"resolution\":\"{res}\",\"fetched_at\":\"2026-10-11T23:00:00Z\",\"bytes\":1,\"sha256\":\"x\",\"download_ms\":1,\"user_agent\":\"a\"}}\n"
        )
    }

    pub(super) async fn server(body: String) -> String {
        use axum::routing::get;
        let app = axum::Router::new().route("/index/full.jsonl", get(move || async move { body }));
        let l = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = l.local_addr().unwrap();
        tokio::spawn(async move { axum::serve(l, app).await.unwrap() });
        format!("http://{addr}")
    }

    #[tokio::test]
    async fn publishes_the_full_size_scans_once_each() {
        let body = [
            line("sn1_1890-05-03_ed-1_seq-1", "nbu_gage", "full"),
            line("sn1_1890-05-03_ed-1_seq-1", "nbu_gage", "full"),
            line("sn1_1890-05-03_ed-1_seq-2", "nbu_gage", "scaled:50"),
            line("sn1_1890-05-03_ed-1_seq-3", "../x", "full"),
            "not json\n\n".to_owned(),
            line("sn2_1901-01-01_ed-2_seq-9", "lu_Cypher", "full")
                .trim_end()
                .to_owned(),
        ]
        .concat();
        let url = server(body).await;
        let dir = tempfile::tempdir().unwrap();
        let out = usnm_store::open(dir.path().to_str().unwrap()).unwrap();
        let opts = Options {
            source: Source::Index(url),
            manifest: "pages-v20261010-2".into(),
            node_id: "node2".into(),
            scans_root: None,
        };
        let p = publish(out.as_ref(), &opts).await.unwrap();
        assert_eq!((p.lines, p.pages, p.skipped, p.missing), (6, 2, 3, 0));
        assert_eq!(p.source, "index");
        assert!(p.path.starts_with("fetched/pages-v20261010-2/node2."));
        let list = fetched::decode(out.get(&p.path).await.unwrap().unwrap().into()).unwrap();
        assert_eq!(list.manifest, "pages-v20261010-2");
        assert!(list.contains("lu_Cypher", "sn2_1901-01-01_ed-2_seq-9"));
        assert_eq!(list.len(), 2);
    }

    #[tokio::test]
    async fn a_scans_db_that_cannot_be_read_publishes_nothing() {
        // The scan server isn't asked: this one would fail the test if it were.
        let dir = tempfile::tempdir().unwrap();
        let out = usnm_store::open(dir.path().to_str().unwrap()).unwrap();
        let missing = dir.path().join("no-such.pem");
        let missing = missing.to_str().unwrap();
        let opts = Options {
            source: Source::ScansDb(format!(
                "postgres://localhost:1/usnm_fetch?user=fetch_publisher&sslcert={missing}&sslkey={missing}&sslrootcert={missing}"
            )),
            manifest: "pages-v20261010-2".into(),
            node_id: "node2".into(),
            scans_root: None,
        };
        assert_eq!(opts.source.name(), "scans-db");
        assert!(!format!("{opts:?}").contains("localhost:1"));
        assert!(publish(out.as_ref(), &opts).await.is_err());
        fn files(p: &Path) -> usize {
            std::fs::read_dir(p)
                .unwrap()
                .map(|e| e.unwrap().path())
                .map(|p| if p.is_dir() { files(&p) } else { 1 })
                .sum()
        }
        assert_eq!(files(dir.path()), 0, "nothing is written");
    }

    /// The live inventory test (`USNM_TEST_FETCH_PUBLISHER`, a location for
    /// `fetch_publisher`; `USNM_TEST_FETCH_DB`, one for `fetch_service`, which
    /// records the scans). Skips without them unless
    /// `USNM_TEST_FETCH_DB_REQUIRED` is set.
    #[tokio::test]
    async fn pg_fetch_publisher_lists_the_held_scans() {
        let (Ok(publisher), Ok(service)) = (
            std::env::var("USNM_TEST_FETCH_PUBLISHER"),
            std::env::var("USNM_TEST_FETCH_DB"),
        ) else {
            assert!(
                std::env::var_os("USNM_TEST_FETCH_DB_REQUIRED").is_none(),
                "USNM_TEST_FETCH_PUBLISHER and USNM_TEST_FETCH_DB are required"
            );
            eprintln!("skipping: USNM_TEST_FETCH_PUBLISHER and USNM_TEST_FETCH_DB not set");
            return;
        };
        let (config, tls, _) = usnm_store::pgmq::connection_options(&service).unwrap();
        let (client, connection) = config.connect(tls).await.unwrap();
        tokio::spawn(connection);
        // Pages no other test or run has recorded.
        let stamp = chrono::Utc::now().timestamp_millis();
        // An LCCN is at most 16 characters.
        let lccn = format!(
            "pt{:014}",
            (stamp as u64 * 1000 + u64::from(std::process::id() % 1000)) % 100_000_000_000_000
        );
        let batch = format!("pubt_{stamp}");
        let docs: Vec<String> = (1..=3)
            .map(|seq| format!("{lccn}_1890-05-03_ed-1_seq-{seq}"))
            .collect();
        for (i, doc) in docs.iter().enumerate() {
            client
                .execute(
                    "SELECT usnm_fetch.record_scan($1, $2, 'ocr-scans', $3, 10, $4, 'jp2', NULL, NULL, 'publish test')",
                    &[
                        doc,
                        &batch,
                        &format!("keep/{batch}/{lccn}/1890-05-03/1/{}.jp2", i + 1),
                        &format!("{:064x}", i + 1),
                    ],
                )
                .await
                .unwrap();
        }
        // Held, but where the BOINC push can't serve them: a hand-off copy and
        // a TIFF in the pool.
        let unserved = [
            (
                format!("{lccn}_1890-05-03_ed-1_seq-4"),
                "handoff-scans",
                format!("{batch}/{lccn}/1890-05-03/1/4.jp2"),
                "jp2",
            ),
            (
                format!("{lccn}_1890-05-03_ed-1_seq-5"),
                "ocr-scans",
                format!("keep/{batch}/{lccn}/1890-05-03/1/5.tif"),
                "tif",
            ),
        ];
        for (i, (doc, store, relpath, format)) in unserved.iter().enumerate() {
            client
                .execute(
                    "SELECT usnm_fetch.record_scan($1, $2, $3, $4, 10, $5, $6, NULL, NULL, 'publish test')",
                    &[
                        doc,
                        &batch,
                        store,
                        relpath,
                        &format!("{:064x}", i + 4),
                        format,
                    ],
                )
                .await
                .unwrap();
        }
        let (pages, rows, skipped) = read_scans_db(&publisher).await.unwrap();
        assert!(rows >= 3 && rows == pages.len() as u64 + skipped);
        for doc in &docs {
            assert!(pages.contains(&Fetched {
                batch: batch.clone(),
                doc_id: doc.clone(),
            }));
        }
        for (doc, ..) in &unserved {
            assert!(!pages.contains(&Fetched {
                batch: batch.clone(),
                doc_id: doc.clone(),
            }));
        }
        // Published, with the on-disk filter as an extra: only the first is a file.
        let scans = tempfile::tempdir().unwrap();
        touch(
            scans.path(),
            &format!("keep/{batch}/{lccn}/1890-05-03/1/1.jp2"),
        );
        touch(
            scans.path(),
            &format!("keep/{batch}/{lccn}/1890-05-03/1/1.jp2.json"),
        );
        let dir = tempfile::tempdir().unwrap();
        let out = usnm_store::open(dir.path().to_str().unwrap()).unwrap();
        let opts = Options {
            source: Source::ScansDb(publisher),
            manifest: "pages-v20261010-2".into(),
            node_id: "node2".into(),
            scans_root: Some(scans.path().to_owned()),
        };
        let p = publish(out.as_ref(), &opts).await.unwrap();
        assert_eq!(p.source, "scans-db");
        let list = fetched::decode(out.get(&p.path).await.unwrap().unwrap().into()).unwrap();
        assert!(list.contains(&batch, &docs[0]));
        assert!(!list.contains(&batch, &docs[1]));
        assert!(p.pages + p.missing >= docs.len());
    }

    #[test]
    fn lines_split_across_chunks_are_joined() {
        let l = line("sn1_1890-05-03_ed-1_seq-1", "nbu_gage", "full");
        let (a, b) = l.as_bytes().split_at(17);
        let mut f = Fold::default();
        f.chunk(a).unwrap();
        f.chunk(b).unwrap();
        let f = f.finish().unwrap();
        assert_eq!((f.lines, f.pages.len()), (1, 1));
        let mut f = Fold::default();
        assert!(f.chunk(&vec![b'x'; MAX_LINE + 1]).is_err());
        let mut long = vec![b'x'; MAX_LINE + 1];
        long.push(b'\n');
        let mut f = Fold::default();
        assert!(f.chunk(&long).is_err());
    }

    pub(super) fn touch(root: &Path, rel: &str) {
        let p = root.join(rel);
        std::fs::create_dir_all(p.parent().unwrap()).unwrap();
        std::fs::write(p, b"x").unwrap();
    }

    #[tokio::test]
    async fn leaves_out_scans_no_longer_on_disk() {
        let body = [
            line("sn1_1890-05-03_ed-1_seq-1", "b_keep", "full"),
            line("sn1_1890-05-03_ed-1_seq-2", "b_buf", "full"),
            line("sn1_1890-05-03_ed-1_seq-3", "b_buf", "full"),
            line("sn1_1890-05-03_ed-2_seq-4", "b_jpg", "full"),
            line("sn1_1890-05-03_ed-1_seq-5", "b_other", "full"),
            line("sn1_1890-05-03_ed-1_seq-6", "b_keep", "full"),
        ]
        .concat();
        let url = server(body).await;
        let scans = tempfile::tempdir().unwrap();
        let r = scans.path();
        touch(r, "keep/b_keep/sn1/1890-05-03/1/1.jp2");
        touch(r, "keep/b_keep/sn1/1890-05-03/1/1.jp2.json");
        touch(r, "buffer/b_buf/sn1/1890-05-03/1/2.jp2");
        touch(r, "buffer/b_buf/sn1/1890-05-03/1/2.jp2.json");
        // Read and deleted: only the marker and sidecar are left.
        touch(r, "buffer/b_buf/sn1/1890-05-03/1/3.jp2.done");
        touch(r, "buffer/b_buf/sn1/1890-05-03/1/3.jp2.json");
        touch(r, "buffer/b_jpg/sn1/1890-05-03/2/4.jpg");
        touch(r, "buffer/b_jpg/sn1/1890-05-03/2/4.jpg.json");
        // Another batch's copy isn't this one's.
        touch(r, "keep/b_keep/sn1/1890-05-03/1/5.jp2");
        touch(r, "keep/b_keep/sn1/1890-05-03/1/5.jp2.json");
        // A scan with no sidecar can't be pushed.
        touch(r, "keep/b_keep/sn1/1890-05-03/1/6.jp2");
        let dir = tempfile::tempdir().unwrap();
        let out = usnm_store::open(dir.path().to_str().unwrap()).unwrap();
        let opts = Options {
            source: Source::Index(url),
            manifest: "pages-v20261010-2".into(),
            node_id: "node2".into(),
            scans_root: Some(r.to_owned()),
        };
        let p = publish(out.as_ref(), &opts).await.unwrap();
        assert_eq!((p.lines, p.pages, p.skipped, p.missing), (6, 3, 0, 3));
        let list = fetched::decode(out.get(&p.path).await.unwrap().unwrap().into()).unwrap();
        assert!(list.contains("b_keep", "sn1_1890-05-03_ed-1_seq-1"));
        assert!(list.contains("b_buf", "sn1_1890-05-03_ed-1_seq-2"));
        assert!(list.contains("b_jpg", "sn1_1890-05-03_ed-2_seq-4"));
        assert!(!list.contains("b_buf", "sn1_1890-05-03_ed-1_seq-3"));
        assert!(!list.contains("b_keep", "sn1_1890-05-03_ed-1_seq-6"));
        // A root with neither set fails, rather than publishing nothing.
        let empty = tempfile::tempdir().unwrap();
        let opts = Options {
            scans_root: Some(empty.path().to_owned()),
            ..opts
        };
        assert!(publish(out.as_ref(), &opts).await.is_err());
        // A stat error other than "not found" fails too, rather than
        // dropping the pages it couldn't check. Here a batch path is a
        // file, so looking under it is "not a directory".
        let odd = tempfile::tempdir().unwrap();
        touch(odd.path(), "keep/b_keep/sn1/1890-05-03/1/1.jp2");
        touch(odd.path(), "keep/b_buf");
        let opts = Options {
            scans_root: Some(odd.path().to_owned()),
            ..opts
        };
        assert!(publish(out.as_ref(), &opts).await.is_err());
    }

    #[cfg(unix)]
    #[test]
    fn a_symlinked_scan_is_left_out_but_symlinked_dirs_and_sidecars_are_followed() {
        use std::os::unix::fs::symlink;
        let scans = tempfile::tempdir().unwrap();
        let r = scans.path();
        let cold = tempfile::tempdir().unwrap();
        // keep/b_cold is a symlink to the batch moved to cold storage.
        touch(cold.path(), "b_cold/sn1/1890-05-03/1/1.jp2");
        touch(cold.path(), "b_cold/sn1/1890-05-03/1/1.jp2.json");
        std::fs::create_dir_all(r.join("keep")).unwrap();
        symlink(cold.path().join("b_cold"), r.join("keep/b_cold")).unwrap();
        // A scan that is itself a symlink can't be pushed.
        touch(r, "keep/b_link/sn1/1890-05-03/1/real.jp2");
        touch(r, "keep/b_link/sn1/1890-05-03/1/2.jp2.json");
        symlink("real.jp2", r.join("keep/b_link/sn1/1890-05-03/1/2.jp2")).unwrap();
        // A symlinked sidecar is followed; a dangling one is no sidecar.
        touch(r, "keep/b_link/sn1/1890-05-03/1/3.jp2");
        touch(r, "keep/b_link/sn1/1890-05-03/1/side.json");
        symlink(
            "side.json",
            r.join("keep/b_link/sn1/1890-05-03/1/3.jp2.json"),
        )
        .unwrap();
        touch(r, "keep/b_link/sn1/1890-05-03/1/4.jp2");
        symlink(
            "gone.json",
            r.join("keep/b_link/sn1/1890-05-03/1/4.jp2.json"),
        )
        .unwrap();
        let page = |batch: &str, seq: u16| Fetched {
            batch: batch.into(),
            doc_id: format!("sn1_1890-05-03_ed-1_seq-{seq}"),
        };
        let pages: HashSet<Fetched> = [
            page("b_cold", 1),
            page("b_link", 2),
            page("b_link", 3),
            page("b_link", 4),
        ]
        .into_iter()
        .collect();
        let (kept, missing) = keep_on_disk(r, pages).unwrap();
        assert_eq!(missing, 2);
        assert!(kept.contains(&page("b_cold", 1)));
        assert!(kept.contains(&page("b_link", 3)));
    }

    #[cfg(unix)]
    #[test]
    fn an_issue_directory_that_lists_but_cant_be_searched_fails() {
        use std::os::unix::fs::PermissionsExt;
        let scans = tempfile::tempdir().unwrap();
        let r = scans.path();
        touch(r, "keep/b1/sn1/1890-05-03/1/1.jp2");
        touch(r, "keep/b1/sn1/1890-05-03/1/1.jp2.json");
        let dir = r.join("keep/b1/sn1/1890-05-03/1");
        let pages = || -> HashSet<Fetched> {
            [Fetched {
                batch: "b1".into(),
                doc_id: "sn1_1890-05-03_ed-1_seq-1".into(),
            }]
            .into_iter()
            .collect()
        };
        assert_eq!(keep_on_disk(r, pages()).unwrap().0.len(), 1);
        std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o444)).unwrap();
        // Root searches any directory; the check only means something
        // when the mode is enforced.
        let enforced = std::fs::metadata(dir.join("1.jp2")).is_err();
        let failed = keep_on_disk(r, pages()).is_err();
        std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o755)).unwrap();
        if enforced {
            assert!(failed);
        }
    }
}
