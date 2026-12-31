//! Where each page's stored text is (#1907): the table `loc_alto.pages` in
//! the PostgreSQL database `usnm_page_text`
//! (`scripts/onprem/page-text/setup.sql`, `docs/ocr/loc-alto-packs.md`).
//!
//! The packs hold the text ([`crate::pack`]); a row says which pack holds a
//! page and where. A page is found by its id's hash
//! ([`crate::pack::key_hash`]), so only the frame itself, which starts with
//! the id, tells whether a row is that page's.

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;

use anyhow::Context;
use async_trait::async_trait;
use tokio::time::{timeout_at, Instant};
use tokio_postgres::types::{ToSql, Type};
use tokio_postgres::Client;

/// One row: a page's frame in one pack.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Place {
    /// [`crate::pack::key_hash`] of the page's id.
    pub hash: u64,
    /// The pack's file name.
    pub pack: String,
    pub offset: u64,
    pub length: u32,
    /// The builder's kind (`KIND_LOC_ALTO`, `KIND_LOC_ALTO_NO_WORDS`).
    pub kind: u8,
}

/// The table, as a reader sees it.
#[async_trait]
pub trait PageTable: Send + Sync + std::fmt::Debug {
    /// Every row of the pages with these hashes, a pack whose name sorts
    /// later first: of two packs that hold a page, that one is served. An
    /// error when the table doesn't answer within `within`.
    async fn places(&self, hashes: &[u64], within: Duration) -> anyhow::Result<Vec<Place>>;
}

/// How long after a failed connection the next one is tried. Until then a
/// lookup fails at once, so a server that is away costs one request the
/// wait and not every one.
const RECONNECT_AFTER: Duration = Duration::from_secs(5);
/// The longest one connection may take.
const CONNECT_TIMEOUT: Duration = Duration::from_secs(3);

struct Connected {
    client: Client,
    /// Set by a lookup it didn't answer in time: the next one connects anew,
    /// and those still using it go on. A flag, so that a lookup already out
    /// of time never waits for the session, which another holds to connect.
    stalled: AtomicBool,
}

impl Connected {
    fn usable(&self) -> bool {
        !self.client.is_closed() && !self.stalled.load(Ordering::Relaxed)
    }
}

#[derive(Default)]
struct Session {
    connected: Option<Arc<Connected>>,
    /// Set when connecting fails or is given up.
    retry_at: Option<Instant>,
}

/// One attempt to connect. It holds the session, so a caller that gives up
/// sets `retry_at` as it drops this, without waiting for the lock.
struct Attempt<'a>(tokio::sync::MutexGuard<'a, Session>);

impl Drop for Attempt<'_> {
    fn drop(&mut self) {
        if self.0.connected.is_none() {
            self.0.retry_at = Some(Instant::now() + RECONNECT_AFTER);
        }
    }
}

/// The table in PostgreSQL: one connection, made on first use and again
/// after it drops. Lookups on it are read-only.
pub struct PgPageTable {
    location: String,
    session: tokio::sync::Mutex<Session>,
}

impl std::fmt::Debug for PgPageTable {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("PgPageTable")
    }
}

impl PgPageTable {
    /// `location` is a `postgres://` location as the queue database takes
    /// it: `?user=`, `sslcert=`, `sslkey=` and `sslrootcert=`, and no
    /// password. It is read at each connection, so a renewed certificate
    /// needs no restart, and a wrong location is an error of the lookup.
    pub fn new(location: &str) -> Self {
        Self {
            location: location.to_owned(),
            session: tokio::sync::Mutex::default(),
        }
    }

    async fn connected(&self) -> anyhow::Result<Arc<Connected>> {
        let mut session = self.session.lock().await;
        if let Some(connected) = session.connected.as_ref().filter(|c| c.usable()) {
            return Ok(connected.clone());
        }
        session.connected = None;
        if session.retry_at.is_some_and(|at| Instant::now() < at) {
            anyhow::bail!("the page-text database didn't answer a moment ago");
        }
        let mut attempt = Attempt(session);
        let (mut config, tls, what) = crate::pgmq::connection_options(&self.location)?;
        config
            .application_name("usnm-page-text")
            .options("-c default_transaction_read_only=on -c statement_timeout=5000")
            .connect_timeout(CONNECT_TIMEOUT)
            // A server that vanished without closing the connection.
            .tcp_user_timeout(Duration::from_secs(5))
            .keepalives_idle(Duration::from_secs(60));
        let (client, connection) = config
            .connect(tls)
            .await
            .with_context(|| format!("connecting to {what}"))?;
        // Ends when the last user of the client drops it.
        tokio::spawn(async move {
            if let Err(error) = connection.await {
                tracing::warn!(%error, "page-text database connection closed");
            }
        });
        let connected = Arc::new(Connected {
            client,
            stalled: AtomicBool::new(false),
        });
        *attempt.0 = Session {
            connected: Some(connected.clone()),
            retry_at: None,
        };
        Ok(connected)
    }
}

#[async_trait]
impl PageTable for PgPageTable {
    async fn places(&self, hashes: &[u64], within: Duration) -> anyhow::Result<Vec<Place>> {
        let deadline = Instant::now() + within;
        let late = || format!("the page-text database didn't answer in {within:?}");
        let connected = timeout_at(deadline, self.connected())
            .await
            .with_context(late)??;
        let keys: Vec<i64> = hashes.iter().map(|h| h.cast_signed()).collect();
        let params: [(&(dyn ToSql + Sync), Type); 1] = [(&keys, Type::INT8_ARRAY)];
        let rows = connected.client.query_typed(
            "SELECT p.doc_hash, k.name, p.frame_offset, p.frame_bytes, p.kind \
             FROM loc_alto.pages p JOIN loc_alto.packs k ON k.id = p.pack_id \
             WHERE p.doc_hash = ANY($1) ORDER BY k.name DESC",
            &params,
        );
        let rows = match timeout_at(deadline, rows).await {
            Ok(rows) => rows.context("looking pages up in the page-text database")?,
            Err(e) => {
                connected.stalled.store(true, Ordering::Relaxed);
                return Err(e).with_context(late);
            }
        };
        rows.iter()
            .map(|row| {
                Ok(Place {
                    hash: row.try_get::<_, i64>(0)?.cast_unsigned(),
                    pack: row.try_get(1)?,
                    offset: row.try_get::<_, i64>(2)?.try_into()?,
                    length: row.try_get::<_, i32>(3)?.try_into()?,
                    kind: row.try_get::<_, i16>(4)?.try_into()?,
                })
            })
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::pack::{key_hash, KIND_LOC_ALTO, KIND_LOC_ALTO_NO_WORDS};

    const WITHIN: Duration = Duration::from_secs(20);

    #[tokio::test]
    async fn a_failed_connection_isnt_tried_again_at_once() {
        let table = PgPageTable::new("postgres://db.invalid/x?user=u&sslcert=/no&sslkey=/no");
        assert!(table.places(&[1], WITHIN).await.is_err());
        let again = table.places(&[1], WITHIN).await.unwrap_err();
        assert!(again.to_string().contains("a moment ago"), "{again:#}");
    }

    #[tokio::test]
    async fn the_wait_after_an_attempt_that_is_given_up_starts_when_it_ends() {
        let session = tokio::sync::Mutex::new(Session::default());
        let attempt = async {
            let _attempt = Attempt(session.lock().await);
            std::future::pending::<()>().await;
        };
        let given_up = Instant::now() + Duration::from_millis(100);
        assert!(timeout_at(given_up, attempt).await.is_err());
        assert!(session.lock().await.retry_at.unwrap() >= given_up + RECONNECT_AFTER);
    }

    /// Against a real database (CI's queue job, or
    /// `scripts/onprem/queue/ci-fixture.sh`): `USNM_TEST_PAGE_TEXT_DB` is a
    /// location for `page_text_loader`, which adds the rows, and
    /// `USNM_TEST_PAGE_TEXT_READER` one for `page_text_reader`. Skips
    /// without them unless `USNM_TEST_PAGE_TEXT_DB_REQUIRED` is set.
    #[tokio::test]
    async fn pg_page_text_finds_a_pages_places_as_the_reader() {
        let location = |name| {
            let location = std::env::var(name).ok();
            assert!(
                location.is_some() || std::env::var_os("USNM_TEST_PAGE_TEXT_DB_REQUIRED").is_none(),
                "{name} is required"
            );
            location
        };
        let (Some(loader), Some(reader)) = (
            location("USNM_TEST_PAGE_TEXT_DB"),
            location("USNM_TEST_PAGE_TEXT_READER"),
        ) else {
            eprintln!("skipping: no page-text database");
            return;
        };
        // Names and pages no other run has added.
        let run = format!(
            "r{}_{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .unwrap()
                .as_millis()
        );
        let [first, second] = ["a", "b"].map(|n| format!("{run}_{n}_ver01.pack"));
        let [page, blank, absent] = ["1", "2", "3"].map(|n| key_hash(&format!("{run}_seq-{n}")));
        let place = |hash, pack: &str, offset, kind| Place {
            hash,
            pack: pack.to_owned(),
            offset,
            length: 70,
            kind,
        };
        let expected = [
            place(page, &second, 8, KIND_LOC_ALTO),
            place(page, &first, 8, KIND_LOC_ALTO),
            place(blank, &first, 78, KIND_LOC_ALTO_NO_WORDS),
        ];
        let (config, tls, _) = crate::pgmq::connection_options(&loader).unwrap();
        let (client, connection) = config.connect(tls).await.unwrap();
        tokio::spawn(connection);
        for p in &expected {
            client
                .execute(
                    "INSERT INTO loc_alto.packs (name, bytes, pages) VALUES ($1, 1000, 1) \
                     ON CONFLICT (name) DO NOTHING",
                    &[&p.pack],
                )
                .await
                .unwrap();
            client
                .execute(
                    "INSERT INTO loc_alto.pages (doc_hash, frame_offset, pack_id, frame_bytes, kind) \
                     SELECT $1, $2, id, $3, $4 FROM loc_alto.packs WHERE name = $5",
                    &[
                        &p.hash.cast_signed(),
                        &i64::try_from(p.offset).unwrap(),
                        &70i32,
                        &i16::from(p.kind),
                        &p.pack,
                    ],
                )
                .await
                .unwrap();
        }

        let table = PgPageTable::new(&reader);
        let mut found = table.places(&[page, blank, absent], WITHIN).await.unwrap();
        // The later pack first; within a pack the order isn't the table's to say.
        assert_eq!(found[0], expected[0]);
        found.sort_by_key(|p| (std::cmp::Reverse(p.pack.clone()), p.offset));
        assert_eq!(found, expected);
        assert_eq!(table.places(&[absent], WITHIN).await.unwrap(), []);
        assert_eq!(table.places(&[], WITHIN).await.unwrap(), []);

        // A connection the server closed is replaced at the next lookup.
        let old = table.connected().await.unwrap();
        assert!(Arc::ptr_eq(&old, &table.connected().await.unwrap()));
        let gone = old
            .client
            .batch_execute("SELECT pg_terminate_backend(pg_backend_pid())")
            .await;
        assert!(gone.is_err());
        while !old.client.is_closed() {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        assert_eq!(table.places(&[page], WITHIN).await.unwrap().len(), 2);

        // A connection that stalls: the lookup is an error at its limit,
        // also while another holds the session as it does to connect, and
        // the next lookup has a new connection.
        let stalled = table.connected().await.unwrap();
        let limit = Duration::from_millis(500);
        let late = async {
            let sleep = stalled.client.batch_execute("SELECT pg_sleep(4)");
            let lookup = async {
                tokio::time::sleep(limit / 5).await;
                table.places(&[page], limit).await
            };
            let connecting = async {
                tokio::time::sleep(limit / 2).await;
                table.session.lock().await
            };
            tokio::select! {
                _ = sleep => panic!("the lookup outlasted the stall"),
                (late, _held) = async { tokio::join!(lookup, connecting) } => late,
            }
        };
        assert!(late.await.is_err());
        assert!(!Arc::ptr_eq(&stalled, &table.connected().await.unwrap()));
        assert_eq!(table.places(&[page], WITHIN).await.unwrap().len(), 2);
    }
}
