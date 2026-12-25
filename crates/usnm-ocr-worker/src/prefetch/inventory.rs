//! The scan inventory (#2351) as `prefetch` uses it: a page is asked for once
//! and its scan recorded once, through the functions of
//! `scripts/onprem/fetch/setup.sql`.

use std::path::{Path, PathBuf};
use std::time::Duration;

use anyhow::Context;
use tokio_postgres::types::ToSql;
use tokio_postgres::Row;

use super::layout::Sidecar;
use super::Set;
use crate::fetcher::Db;
use crate::loc::ScanFormat;

/// Who records, in the inventory's rows; who asks adds the run.
const WHO: &str = "prefetch";
/// The source of a request. The bucket, a mirror and LoC are all tried under
/// one request, so it names what they all serve: LoC's file.
const SOURCE: &str = "loc";
/// How long a request is this run's. A fetch can wait out several push-backs
/// of up to an hour each, so this is far longer than any fetch takes. A page
/// whose run was killed waits this long at most.
const LEASE: &str = "1 day";
/// How long one call may take, connecting included. The server gives up on a
/// statement after 30 s, so a longer silence is a dead connection.
const CALL_LIMIT: Duration = Duration::from_secs(60);
/// Waits between tries when the database can't be reached.
const RETRY_WAITS: [Duration; 3] = if cfg!(test) {
    [Duration::from_millis(1); 3]
} else {
    [
        Duration::from_secs(1),
        Duration::from_secs(5),
        Duration::from_secs(20),
    ]
};

/// The inventory's database, and the store this run's scans are in.
#[derive(Debug)]
pub struct Inventory {
    db: Db,
    store: String,
    /// Who asks, one name a run, so a run knows its own requests.
    asker: String,
}

/// What the inventory said about asking for a page.
#[derive(Debug, PartialEq, Eq)]
pub(super) enum Asked {
    /// Ask: the request is this attempt's to settle.
    Go(String),
    /// Don't ask, and why: `held`, `in_flight`, `fetched`, `lost` or `exhausted`.
    No(String),
}

/// Why a call failed.
#[derive(Debug)]
enum CallError {
    /// The database answered and refused: asking again changes nothing.
    Refused(anyhow::Error),
    Unreachable(anyhow::Error),
}

impl From<CallError> for anyhow::Error {
    fn from(e: CallError) -> Self {
        match e {
            CallError::Refused(e) | CallError::Unreachable(e) => e,
        }
    }
}

impl Inventory {
    /// `location` is the fetch database as `USNM_FETCH_DB` takes it, for the
    /// `fetch_service` role; `store` is the inventory's name for the store
    /// whose root is the run's output directory.
    pub fn new(location: &str, store: &str) -> anyhow::Result<Self> {
        Ok(Self {
            db: Db::new(location)?,
            store: store.to_owned(),
            asker: format!(
                "{WHO}-{}-{}",
                chrono::Utc::now().timestamp_millis(),
                std::process::id()
            ),
        })
    }

    /// Fails unless the database answers and knows the store, so a wrong
    /// setting stops the run before it asks anyone for a page.
    pub(super) async fn check(&self) -> anyhow::Result<()> {
        let known: bool = self
            .row(
                "SELECT EXISTS (SELECT FROM usnm_fetch.scan_stores WHERE name = $1)",
                &[&self.store],
            )
            .await?
            .get(0);
        anyhow::ensure!(known, "the scan inventory has no store {:?}", self.store);
        Ok(())
    }

    /// Take the page's request. There is no limit on attempts: a page only LoC
    /// has fails in every no-LoC run, and `prefetch` has its own rules for
    /// when a page is asked for again.
    pub(super) async fn begin(&self, doc_id: &str, batch: &str) -> anyhow::Result<Asked> {
        let (row, tries) = self
            .call(
                "SELECT status, attempt::text FROM usnm_fetch.begin_request($1, $2, $3, $4, \
                 $5::text::interval, 2147483647)",
                &[&doc_id, &batch, &SOURCE, &self.asker, &LEASE],
            )
            .await?;
        if let Some(attempt) = row.get::<_, Option<String>>(1) {
            return Ok(Asked::Go(attempt));
        }
        let why: String = row.get(0);
        if tries > 1 && why == "in_flight" {
            // An earlier try may have taken the request and lost the answer.
            let mine: Option<String> = self
                .row(
                    "SELECT (SELECT attempt::text FROM usnm_fetch.page_requests \
                     WHERE doc_id = $1 AND requested_by = $2 AND state = 'requested')",
                    &[&doc_id, &self.asker],
                )
                .await?
                .get(0);
            if let Some(attempt) = mine {
                return Ok(Asked::Go(attempt));
            }
        }
        Ok(Asked::No(why))
    }

    /// Whether the page is held or being asked for, without taking its
    /// request: a page to leave alone needn't wait for room on disk first.
    pub(super) async fn taken(&self, doc_id: &str) -> anyhow::Result<bool> {
        Ok(self
            .row(
                "SELECT EXISTS (SELECT FROM usnm_fetch.scans \
                   WHERE doc_id = $1 AND state = 'held') \
                 OR EXISTS (SELECT FROM usnm_fetch.page_requests \
                   WHERE doc_id = $1 AND state = 'requested' AND lease_until > now())",
                &[&doc_id],
            )
            .await?
            .get(0))
    }

    /// Record the scan at `path`, under the store's root `out`; `source` is
    /// the URL its bytes came from.
    async fn try_record(
        &self,
        out: &Path,
        path: &Path,
        side: &Sidecar,
        source: &str,
    ) -> Result<(), CallError> {
        let rel = path
            .strip_prefix(out)
            .ok()
            .and_then(Path::to_str)
            .with_context(|| format!("{} isn't a path in the store", path.display()))
            .map_err(CallError::Refused)?;
        let size = i64::try_from(side.bytes).unwrap_or(i64::MAX);
        // The inventory names formats by extension.
        let format = if side.format == ScanFormat::Jp2.name() {
            "jp2"
        } else {
            "jpg"
        };
        self.call(
            "SELECT usnm_fetch.record_scan($1, $2, $3, $4, $5, $6, $7, $8, \
             $9::text::timestamptz, $10)",
            &[
                &side.doc_id,
                &side.batch,
                &self.store,
                &rel,
                &size,
                &side.sha256,
                &format,
                &source,
                &side.fetched_at.to_rfc3339(),
                &WHO,
            ],
        )
        .await
        .map(|_| ())
    }

    /// Move the page's scan from the path `from` to `to`, where `side` is its
    /// sidecar. `old_copy` is the size of a separate file still at `from`,
    /// which stays on record as a copy. A scan that isn't the one recorded at
    /// `from` is only logged.
    async fn try_move(
        &self,
        from: &str,
        to: &str,
        old_copy: Option<i64>,
        side: &Sidecar,
    ) -> Result<(), CallError> {
        let size = i64::try_from(side.bytes).unwrap_or(i64::MAX);
        let (row, _) = self
            .call(
                "SELECT usnm_fetch.move_scan($1, $2, $3, $4, $5, $6, $7, $8)",
                &[
                    &side.doc_id,
                    &self.store,
                    &from,
                    &to,
                    &size,
                    &side.sha256,
                    &old_copy,
                    &WHO,
                ],
            )
            .await?;
        if !row.get::<_, bool>(0) {
            tracing::warn!(
                doc_id = side.doc_id,
                from,
                to,
                "a promoted scan isn't the one the inventory holds; its path wasn't moved"
            );
        }
        Ok(())
    }

    /// Record a scan just written.
    pub(super) async fn record(
        &self,
        out: &Path,
        path: &Path,
        side: &Sidecar,
        source: &str,
    ) -> anyhow::Result<()> {
        Ok(self.try_record(out, path, side, source).await?)
    }

    /// Record a scan found on disk that the inventory doesn't hold: one from
    /// before the inventory was used, or written just before a run stopped.
    /// A page held at the buffer path of a scan now in the keep set is moved to
    /// the keep path, also when a run stopped between the two; one held at any
    /// other path is left as it is. Returns whether it recorded one. A scan
    /// whose row breaks the inventory's rules is only logged: nothing is asked
    /// of anyone for it. Any other refusal is an error.
    pub(super) async fn record_found(
        &self,
        out: &Path,
        path: PathBuf,
        doc_id: &str,
    ) -> anyhow::Result<bool> {
        let row = self
            .row(
                "SELECT s.store, s.relpath FROM (SELECT) one LEFT JOIN usnm_fetch.scans s \
                 ON s.doc_id = $1 AND s.state = 'held'",
                &[&doc_id],
            )
            .await?;
        let held: Option<(String, String)> = row
            .get::<_, Option<String>>(0)
            .zip(row.get::<_, Option<String>>(1));
        let promoted = match &held {
            Some((store, at)) if *store == self.store => promotion(out, &path, at),
            _ => None,
        };
        if held.is_some() && promoted.is_none() {
            return Ok(false);
        }
        let side = tokio::fs::read(super::sidecar_path(&path))
            .await
            .with_context(|| format!("reading the sidecar of {}", path.display()))?;
        let side: Sidecar = serde_json::from_slice(&side)
            .with_context(|| format!("the sidecar of {}", path.display()))?;
        let done = match &promoted {
            Some((from, to)) => {
                let old_copy = copy_left_at(&out.join(from), &path).await?;
                self.try_move(from, to, old_copy, &side)
                    .await
                    .map(|()| false)
            }
            None => self
                .try_record(out, &path, &side, &side.loc_url)
                .await
                .map(|()| true),
        };
        match done {
            Ok(recorded) => Ok(recorded),
            Err(CallError::Refused(e)) if breaks_a_rule(&e) => {
                tracing::error!(
                    doc_id,
                    path = %path.display(),
                    error = format!("{e:#}"),
                    "the scan inventory refused a scan on disk"
                );
                Ok(false)
            }
            Err(e) => Err(e.into()),
        }
    }

    /// Settle the request: `error` is why there is no scan, `None` when one
    /// was recorded. An attempt that was taken over is only logged.
    pub(super) async fn finish(
        &self,
        doc_id: &str,
        attempt: &str,
        error: Option<&str>,
    ) -> anyhow::Result<()> {
        let settled: bool = self
            .row(
                "SELECT usnm_fetch.finish_request($1, $2::text::uuid, $3, $4)",
                &[&doc_id, &attempt, &error.is_none(), &error],
            )
            .await?
            .get(0);
        if !settled {
            tracing::warn!(doc_id, "the page's request was no longer this attempt's");
        }
        Ok(())
    }

    async fn row(&self, sql: &str, params: &[&(dyn ToSql + Sync)]) -> anyhow::Result<Row> {
        Ok(self.call(sql, params).await?.0)
    }

    /// One statement returning one row, tried again while the database can't
    /// be reached, and how many tries it took. A try that failed may still have
    /// been carried out.
    async fn call(
        &self,
        sql: &str,
        params: &[&(dyn ToSql + Sync)],
    ) -> Result<(Row, u32), CallError> {
        let mut waits = RETRY_WAITS.iter();
        let mut tries = 0;
        loop {
            tries += 1;
            let error = match tokio::time::timeout(CALL_LIMIT, self.once(sql, params)).await {
                Ok(Ok(row)) => return Ok((row, tries)),
                Ok(Err(CallError::Unreachable(e))) => e,
                Ok(Err(refused)) => return Err(refused),
                Err(_) => {
                    self.db.discard().await;
                    anyhow::anyhow!("no answer in {} s", CALL_LIMIT.as_secs())
                }
            };
            let Some(wait) = waits.next() else {
                return Err(CallError::Unreachable(error));
            };
            tracing::warn!(
                error = format!("{error:#}"),
                wait_secs = wait.as_secs(),
                "the scan inventory can't be reached; trying again"
            );
            tokio::time::sleep(*wait).await;
        }
    }

    async fn once(&self, sql: &str, params: &[&(dyn ToSql + Sync)]) -> Result<Row, CallError> {
        let client = self.db.client().await.map_err(CallError::Unreachable)?;
        client.query_one(sql, params).await.map_err(|e| {
            // An error with an SQLSTATE is the database's answer, unless it says
            // the connection is going away (classes 08 and 57P).
            let refused = e
                .code()
                .is_some_and(|c| !c.code().starts_with("08") && !c.code().starts_with("57P"));
            let e = anyhow::Error::new(e).context("the scan inventory");
            if refused {
                CallError::Refused(e)
            } else {
                CallError::Unreachable(e)
            }
        })
    }
}

/// The paths, under `out`, that a promotion moved a scan between: `at`, where
/// the inventory holds it in the buffer, and `path`, the same name in the keep
/// set. `None` when `path` isn't that.
fn promotion(out: &Path, path: &Path, at: &str) -> Option<(String, String)> {
    let to = path.strip_prefix(out).ok()?.to_str()?;
    let name = to.strip_prefix(Set::Keep.dir())?;
    let from = at.strip_prefix(Set::Buffer.dir())?;
    (name == from).then(|| (at.to_owned(), to.to_owned()))
}

/// The size of the file at `old` when it isn't the file at `new`: a promotion
/// that couldn't make a hard link copied the scan, so there are two files. An
/// empty file is no copy of a scan.
async fn copy_left_at(old: &Path, new: &Path) -> anyhow::Result<Option<i64>> {
    let old = match tokio::fs::metadata(old).await {
        Ok(m) => m,
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => return Ok(None),
        Err(e) => return Err(e).with_context(|| format!("looking at {}", old.display())),
    };
    let new = tokio::fs::metadata(new)
        .await
        .with_context(|| format!("looking at {}", new.display()))?;
    if old.len() == 0 || same_file(&old, &new)? {
        return Ok(None);
    }
    Ok(Some(i64::try_from(old.len()).unwrap_or(i64::MAX)))
}

/// Whether two names are hard links to one file.
#[cfg(unix)]
fn same_file(a: &std::fs::Metadata, b: &std::fs::Metadata) -> std::io::Result<bool> {
    use std::os::unix::fs::MetadataExt as _;
    Ok((a.dev(), a.ino()) == (b.dev(), b.ino()))
}

#[cfg(not(unix))]
fn same_file(_: &std::fs::Metadata, _: &std::fs::Metadata) -> std::io::Result<bool> {
    Err(std::io::Error::new(
        std::io::ErrorKind::Unsupported,
        "hard links aren't told from copies on this platform",
    ))
}

/// Whether the database refused a row for what it says (classes 22 and 23, and
/// the functions' own exceptions), not for a missing privilege or function.
fn breaks_a_rule(e: &anyhow::Error) -> bool {
    e.chain()
        .filter_map(|c| c.downcast_ref::<tokio_postgres::Error>())
        .filter_map(tokio_postgres::Error::code)
        .any(|c| c.code().starts_with("22") || c.code().starts_with("23") || c.code() == "P0001")
}
