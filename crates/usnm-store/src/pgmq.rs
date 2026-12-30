//! Work queues in PostgreSQL with the pgmq extension (#967): the on-prem
//! queue container (home-infra `scripts/lab/queue-ct.sh`, schema in
//! `scripts/onprem/queue/setup.sql`).
//!
//! The location is a libpq-style URL with the client certificate's files:
//!
//! ```text
//! postgres://queue-host.example/usnm_queue?user=boinc_claim
//!     &sslcert=/etc/usnm/queue/client.crt&sslkey=/etc/usnm/queue/client.key
//!     &sslrootcert=/etc/usnm/queue/ca.pem
//! ```
//!
//! TLS is always on and verifies the server's name against `sslrootcert`;
//! the role logs in with its certificate (CN = role). A password in the URL
//! is refused: the queue database has none.
//!
//! pgmq queue names are table names, so the queues' Azure names map by
//! turning `-` into `_` (`ocr-bulk` is `ocr_bulk`). A message's text is kept
//! as a JSON string, so it comes back byte for byte (a `jsonb` object would
//! reorder its keys, and consumers hash the text). A received message's pop
//! receipt is its visibility timestamp: [`Queue::delete`] removes it only
//! while that lease is still the current one, and otherwise fails with
//! [`LeaseLost`], as a stale Azure pop receipt does; [`Queue::extend`] moves
//! it on under the same guard and returns the new one. [`Queue::release`] keeps
//! the trait's default, a copy sent and then the original deleted: pgmq reads
//! visible messages in `msg_id` order, so a message given back in place would
//! stay at the front and stop a scan there each time (the copy goes to the back,
//! as on Azure).

use std::collections::HashMap;
use std::sync::Arc;
use std::time::Duration;

use anyhow::{bail, ensure, Context};
use async_trait::async_trait;
use rustls_pki_types::pem::PemObject;
use rustls_pki_types::{CertificateDer, PrivateKeyDer};
use tokio::sync::Mutex;
use tokio_postgres::{Client, Config};
use tokio_postgres_rustls::MakeRustlsConnect;

use crate::queue::{LeaseLost, Queue, Received};

/// A pgmq queue service: one database, connected on first use.
pub struct PgmqQueue {
    config: Config,
    tls: MakeRustlsConnect,
    label: String,
    client: Mutex<Option<Connected>>,
}

struct Connected {
    client: Arc<Client>,
    task: tokio::task::JoinHandle<()>,
}

impl Drop for Connected {
    fn drop(&mut self) {
        self.task.abort();
    }
}

impl std::fmt::Debug for PgmqQueue {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("PgmqQueue")
            .field("location", &self.label)
            .finish()
    }
}

/// What a `postgres://` location names.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Location {
    pub host: String,
    pub port: u16,
    pub database: String,
    pub user: String,
    pub cert: String,
    pub key: String,
    pub root: String,
}

impl Location {
    pub fn parse(location: &str) -> anyhow::Result<Self> {
        if !location.contains("://") {
            return Self::parse_keywords(location);
        }
        let url = reqwest::Url::parse(location).context("queue location")?;
        ensure!(
            matches!(url.scheme(), "postgres" | "postgresql"),
            "a pgmq location is postgres://"
        );
        ensure!(
            url.password().is_none(),
            "the queue database takes certificates, not passwords"
        );
        ensure!(
            url.username().is_empty(),
            "name the role with ?user=, not in the authority"
        );
        let host = url
            .host_str()
            .context("the location has no host")?
            .to_owned();
        let database = url.path().trim_start_matches('/').to_owned();
        ensure!(
            !database.is_empty() && !database.contains('/'),
            "the location names one database"
        );
        let (mut user, mut cert, mut key, mut root) = (None, None, None, None);
        for (k, v) in url.query_pairs() {
            let slot = match k.as_ref() {
                "user" => &mut user,
                "sslcert" => &mut cert,
                "sslkey" => &mut key,
                "sslrootcert" => &mut root,
                "sslmode" if v == "verify-full" => continue,
                other => bail!("unsupported queue location parameter `{other}`"),
            };
            ensure!(slot.is_none(), "`{k}` is given twice");
            *slot = Some(v.into_owned());
        }
        let need = |v: Option<String>, name: &str| {
            v.with_context(|| format!("the location needs ?{name}="))
        };
        Ok(Self {
            host,
            port: url.port().unwrap_or(5432),
            database,
            user: need(user, "user")?,
            cert: need(cert, "sslcert")?,
            key: need(key, "sslkey")?,
            root: need(root, "sslrootcert")?,
        })
    }
}

impl Location {
    /// The libpq keyword form (`host=… dbname=… user=… sslmode=verify-full
    /// sslcert=… sslkey=… sslrootcert=…`) the role DSN files use. Values have
    /// no spaces or quotes; anything else is refused, with the key named and
    /// never the value.
    fn parse_keywords(dsn: &str) -> anyhow::Result<Self> {
        let (mut host, mut port, mut database, mut user) = (None, None, None, None);
        let (mut cert, mut key, mut root) = (None, None, None);
        for word in dsn.split_whitespace() {
            let (k, v) = word
                .split_once('=')
                .with_context(|| "a DSN word without `=`")?;
            ensure!(
                !v.is_empty() && !v.contains(['\'', '"', '\\']),
                "the DSN value of `{k}` is empty or quoted"
            );
            let slot = match k {
                "host" => &mut host,
                "port" => &mut port,
                "dbname" => &mut database,
                "user" => &mut user,
                "sslcert" => &mut cert,
                "sslkey" => &mut key,
                "sslrootcert" => &mut root,
                "sslmode" if v == "verify-full" => continue,
                other => bail!("unsupported DSN keyword `{other}`"),
            };
            ensure!(slot.is_none(), "`{k}` is given twice");
            *slot = Some(v.to_owned());
        }
        let need =
            |v: Option<String>, name: &str| v.with_context(|| format!("the DSN needs `{name}=`"));
        Ok(Self {
            host: need(host, "host")?,
            port: match port {
                Some(p) => p.parse().context("the DSN port")?,
                None => 5432,
            },
            database: need(database, "dbname")?,
            user: need(user, "user")?,
            cert: need(cert, "sslcert")?,
            key: need(key, "sslkey")?,
            root: need(root, "sslrootcert")?,
        })
    }
}

/// The pgmq name of a queue: `-` becomes `_`; then only `[a-z0-9_]`, as
/// pgmq names its tables after it. Checked here so it can go into SQL.
pub fn pg_name(queue: &str) -> anyhow::Result<String> {
    let name = queue.replace('-', "_");
    ensure!(
        !name.is_empty()
            && name.len() <= 47
            && name.starts_with(|c: char| c.is_ascii_lowercase())
            && name
                .chars()
                .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '_'),
        "`{queue}` isn't a queue name"
    );
    Ok(name)
}

impl PgmqQueue {
    pub fn new(location: &str) -> anyhow::Result<Self> {
        let (config, tls, label) = connection_options(location)?;
        Ok(Self {
            config,
            tls,
            label,
            client: Mutex::new(None),
        })
    }

    /// Apply a server-side deadline, reconnecting if already in use.
    pub fn with_statement_timeout(mut self, timeout: Duration) -> anyhow::Result<Self> {
        let millis =
            i32::try_from(timeout.as_millis()).context("statement timeout is too large")?;
        ensure!(
            millis > 0,
            "statement timeout must be at least one millisecond"
        );
        self.config
            .options(format!("-c statement_timeout={millis}"));
        drop(self.client.get_mut().take());
        Ok(self)
    }

    /// Abort the transport, rather than leaving cancelled requests in its queue.
    pub async fn discard_connection(&self) {
        drop(self.client.lock().await.take());
    }

    /// The connection, made again if it has closed.
    async fn client(&self) -> anyhow::Result<Arc<Client>> {
        let mut slot = self.client.lock().await;
        if let Some(connected) = slot.as_ref() {
            if !connected.client.is_closed() {
                return Ok(connected.client.clone());
            }
        }
        let (client, connection) = self
            .config
            .connect(self.tls.clone())
            .await
            .with_context(|| format!("connecting to {}", self.label))?;
        let label = self.label.clone();
        let task = tokio::spawn(async move {
            if let Err(e) = connection.await {
                tracing::warn!(queue = %label, error = %e, "queue connection closed");
            }
        });
        let client = Arc::new(client);
        *slot = Some(Connected {
            client: client.clone(),
            task,
        });
        Ok(client)
    }
}

/// Certificate-authenticated TLS 1.3 options shared by the queue and document stores.
pub fn connection_options(location: &str) -> anyhow::Result<(Config, MakeRustlsConnect, String)> {
    let loc = Location::parse(location)?;
    let roots = CertificateDer::pem_file_iter(&loc.root)
        .with_context(|| format!("reading {}", loc.root))?
        .collect::<Result<Vec<_>, _>>()
        .with_context(|| format!("parsing {}", loc.root))?;
    let mut store = rustls::RootCertStore::empty();
    for cert in roots {
        store.add(cert).context("adding the queue CA")?;
    }
    ensure!(!store.is_empty(), "{} holds no certificate", loc.root);
    let chain = CertificateDer::pem_file_iter(&loc.cert)
        .with_context(|| format!("reading {}", loc.cert))?
        .collect::<Result<Vec<_>, _>>()
        .with_context(|| format!("parsing {}", loc.cert))?;
    let key =
        PrivateKeyDer::from_pem_file(&loc.key).with_context(|| format!("reading {}", loc.key))?;
    // rustls 0.23.48 deprecates the ring provider because ring has no post-quantum key
    // exchange, and names no replacement. This connection is TLS 1.3 to our own queue
    // server, authenticated by certificate, so ring stays (aws-lc-rs would add a C build to
    // every target). Remove the allow when a replacement is documented.
    #[allow(deprecated)]
    let provider = rustls::crypto::ring::default_provider();
    let tls = rustls::ClientConfig::builder_with_provider(Arc::new(provider))
        .with_protocol_versions(&[&rustls::version::TLS13])
        .context("TLS 1.3")?
        .with_root_certificates(store)
        .with_client_auth_cert(chain, key)
        .context("the client certificate and key")?;
    let mut config = Config::new();
    config
        .host(&loc.host)
        .port(loc.port)
        .dbname(&loc.database)
        .user(&loc.user)
        .ssl_mode(tokio_postgres::config::SslMode::Require)
        .application_name("usnm-store")
        .connect_timeout(Duration::from_secs(15));
    Ok((
        config,
        MakeRustlsConnect::new(tls),
        format!(
            "postgres://{}:{}/{} as {}",
            loc.host, loc.port, loc.database, loc.user
        ),
    ))
}

/// A message's text: a JSON string's contents, or any other JSON as written.
fn text_of(value: serde_json::Value) -> String {
    match value {
        serde_json::Value::String(s) => s,
        other => other.to_string(),
    }
}

/// How long, in seconds, a read of several messages hides them before their lease is set.
const READ_HOLD: i32 = 300;

/// The longest a failed read spends putting its messages back in line.
const PUT_BACK_TIMEOUT: Duration = Duration::from_secs(30);

impl PgmqQueue {
    /// Moves the visibility time of every message in `read` that still has its receipt to `vt`
    /// seconds from now, and returns those with their new receipts, in the same order.
    async fn hold_all(
        &self,
        name: &str,
        read: &[Received],
        vt: i32,
    ) -> anyhow::Result<Vec<Received>> {
        let ids = message_ids(read)?;
        let receipts: Vec<&str> = read.iter().map(|m| m.pop_receipt.as_str()).collect();
        let sql = format!(
            "UPDATE pgmq.q_{name} q SET vt = clock_timestamp() + $3::integer * interval '1 second' \
             FROM unnest($1::bigint[], $2::text[]) r(id, receipt) \
             WHERE q.msg_id = r.id AND q.vt = r.receipt::timestamptz RETURNING q.msg_id, q.vt::text"
        );
        let client = self.client().await?;
        let held: HashMap<String, String> = client
            .query(&sql, &[&ids, &receipts, &vt])
            .await
            .with_context(|| format!("holding {} messages from {name}", read.len()))?
            .into_iter()
            .map(|row| (row.get::<_, i64>(0).to_string(), row.get(1)))
            .collect();
        Ok(read
            .iter()
            .filter_map(|m| {
                Some(Received {
                    pop_receipt: held.get(&m.id)?.clone(),
                    ..m.clone()
                })
            })
            .collect())
    }

    /// Makes the messages in `read` visible again, whichever receipt they have now, except those
    /// received again since: another reader's lease on them has a higher read count.
    async fn put_back(&self, name: &str, read: &[Received]) -> anyhow::Result<()> {
        let ids = message_ids(read)?;
        let counts: Vec<i64> = read.iter().map(|m| m.dequeue_count.into()).collect();
        let sql = format!(
            "UPDATE pgmq.q_{name} q SET vt = clock_timestamp() \
             FROM unnest($1::bigint[], $2::bigint[]) r(id, read_ct) \
             WHERE q.msg_id = r.id AND q.read_ct = r.read_ct AND q.vt > clock_timestamp()"
        );
        self.client().await?.execute(&sql, &[&ids, &counts]).await?;
        Ok(())
    }
}

fn message_ids(read: &[Received]) -> anyhow::Result<Vec<i64>> {
    read.iter()
        .map(|m| m.id.parse().context("message id"))
        .collect()
}

#[async_trait]
impl Queue for PgmqQueue {
    async fn receive(&self, queue: &str, visibility: Duration) -> anyhow::Result<Option<Received>> {
        Ok(self.receive_many(queue, visibility, 1).await?.pop())
    }

    /// One read, so one pass over the hidden messages at the front of the queue for all `n`.
    ///
    /// Several messages are read for [`READ_HOLD`] first and then moved to `visibility`
    /// together. If the read's answer is lost, nobody knows which messages it hid, and they come
    /// back after that rather than after a lease of days. If the move's answer is lost, the
    /// messages are known, and are put back in line.
    async fn receive_many(
        &self,
        queue: &str,
        visibility: Duration,
        n: u32,
    ) -> anyhow::Result<Vec<Received>> {
        let name = pg_name(queue)?;
        let vt = i32::try_from(visibility.as_secs()).context("visibility timeout")?;
        ensure!(vt > 0, "a visibility timeout of at least a second");
        let n = i32::try_from(n).context("messages to receive")?;
        ensure!(n > 0, "receive at least one message");
        let hold = if n > 1 { vt.min(READ_HOLD) } else { vt };
        let client = self.client().await?;
        let mut rows = client
            .query(
                "SELECT msg_id, read_ct, vt::text, message FROM pgmq.read($1, $2, $3)",
                &[&name, &hold, &n],
            )
            .await
            .with_context(|| format!("reading {name}"))?;
        // The read returns the rows of an UPDATE, in no promised order.
        rows.sort_by_key(|row| row.get::<_, i64>(0));
        let read: Vec<Received> = rows
            .into_iter()
            .map(|row| Received {
                queue: queue.to_owned(),
                id: row.get::<_, i64>(0).to_string(),
                pop_receipt: row.get(2),
                dequeue_count: u32::try_from(row.get::<_, i32>(1)).unwrap_or(0),
                text: text_of(row.get(3)),
            })
            .collect();
        if hold == vt || read.is_empty() {
            return Ok(read);
        }
        match self.hold_all(&name, &read, vt).await {
            // An empty answer would say that the queue is empty.
            Ok(held) if held.is_empty() => Err(anyhow::anyhow!(
                "all {} messages read from {name} were back in line before they could be held",
                read.len()
            )),
            Ok(held) => Ok(held),
            Err(e) => {
                // At most the hold remains, or the whole visibility if the move was made.
                let put_back = self.put_back(&name, &read);
                let put_back = tokio::time::timeout(PUT_BACK_TIMEOUT, put_back).await;
                if !matches!(put_back, Ok(Ok(()))) {
                    tracing::warn!(
                        queue = %name,
                        messages = read.len(),
                        "messages read but not held could not be put back in line"
                    );
                }
                Err(e)
            }
        }
    }

    async fn delete(&self, msg: &Received) -> anyhow::Result<()> {
        let name = pg_name(&msg.queue)?;
        let id: i64 = msg.id.parse().context("message id")?;
        let client = self.client().await?;
        let sql =
            format!("DELETE FROM pgmq.q_{name} WHERE msg_id = $1 AND vt = $2::text::timestamptz");
        let n = client
            .execute(&sql, &[&id, &msg.pop_receipt])
            .await
            .with_context(|| format!("deleting {} from {name}", msg.id))?;
        if n == 0 {
            return Err(LeaseLost(msg.id.clone()).into());
        }
        Ok(())
    }

    async fn send(&self, queue: &str, text: &str) -> anyhow::Result<()> {
        let name = pg_name(queue)?;
        let client = self.client().await?;
        client
            .query_one("SELECT pgmq.send($1, to_jsonb($2::text))", &[&name, &text])
            .await
            .with_context(|| format!("sending to {name}"))?;
        Ok(())
    }

    async fn approximate_count(&self, queue: &str) -> anyhow::Result<u64> {
        let name = pg_name(queue)?;
        let client = self.client().await?;
        let row = client
            .query_one("SELECT queue_length FROM pgmq.metrics($1)", &[&name])
            .await
            .with_context(|| format!("counting {name}"))?;
        Ok(u64::try_from(row.get::<_, i64>(0)).unwrap_or(0))
    }

    async fn visible_count(&self, queue: &str) -> anyhow::Result<Option<u64>> {
        let name = pg_name(queue)?;
        let client = self.client().await?;
        let sql = format!("SELECT count(*) FROM pgmq.q_{name} WHERE vt <= clock_timestamp()");
        let row = client
            .query_one(&sql, &[])
            .await
            .with_context(|| format!("counting the visible messages of {name}"))?;
        Ok(Some(u64::try_from(row.get::<_, i64>(0)).unwrap_or(0)))
    }

    async fn peek(&self, queue: &str, n: u32) -> anyhow::Result<Vec<String>> {
        ensure!((1..=32).contains(&n), "peek takes 1 to 32 messages");
        let name = pg_name(queue)?;
        let client = self.client().await?;
        let sql = format!(
            "SELECT message FROM pgmq.q_{name} WHERE vt <= clock_timestamp() ORDER BY msg_id LIMIT $1"
        );
        let rows = client
            .query(&sql, &[&i64::from(n)])
            .await
            .with_context(|| format!("peeking {name}"))?;
        Ok(rows.into_iter().map(|r| text_of(r.get(0))).collect())
    }

    /// What `pgmq.set_vt` does, guarded by the receipt: one UPDATE that moves the visibility
    /// time only while it is still the receipt's, as [`Queue::delete`] deletes only then
    /// (`set_vt` itself takes no receipt). The new visibility time is the receipt from now on.
    async fn extend(&self, msg: &Received, visibility: Duration) -> anyhow::Result<Received> {
        let name = pg_name(&msg.queue)?;
        let id: i64 = msg.id.parse().context("message id")?;
        let vt = i32::try_from(visibility.as_secs()).context("visibility timeout")?;
        ensure!(vt > 0, "a visibility timeout of at least a second");
        let client = self.client().await?;
        let sql = format!(
            "UPDATE pgmq.q_{name} SET vt = clock_timestamp() + $3::integer * interval '1 second' \
             WHERE msg_id = $1 AND vt = $2::text::timestamptz RETURNING vt::text"
        );
        let row = client
            .query_opt(&sql, &[&id, &msg.pop_receipt, &vt])
            .await
            .with_context(|| format!("extending {} on {name}", msg.id))?;
        let Some(row) = row else {
            return Err(LeaseLost(msg.id.clone()).into());
        };
        Ok(Received {
            pop_receipt: row.get(0),
            ..msg.clone()
        })
    }
}

/// Held by each live test while it uses the shared `ocr-deadletter` queue.
#[cfg(test)]
pub(crate) static LIVE_DEADLETTER: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

#[cfg(test)]
mod tests {
    use super::*;

    const GOOD: &str = "postgres://queue-host.example/usnm_queue?user=boinc_claim&sslcert=/c/client.crt&sslkey=/c/client.key&sslrootcert=/c/ca.pem";

    #[test]
    fn parses_a_certificate_location() {
        let loc = Location::parse(GOOD).unwrap();
        assert_eq!(loc.host, "queue-host.example");
        assert_eq!(
            (loc.port, loc.database.as_str(), loc.user.as_str()),
            (5432, "usnm_queue", "boinc_claim")
        );
        assert_eq!(
            (loc.cert.as_str(), loc.key.as_str(), loc.root.as_str()),
            ("/c/client.crt", "/c/client.key", "/c/ca.pem")
        );
        assert!(Location::parse(&format!("{GOOD}&sslmode=verify-full")).is_ok());
    }

    #[test]
    fn parses_the_keyword_dsn_of_a_role_file() {
        let dsn = "host=queue-replica.example dbname=usnm_quality user=quality_reader sslmode=verify-full sslcert=/c/client.crt sslkey=/c/client.key sslrootcert=/c/ca.pem\n";
        let loc = Location::parse(dsn).unwrap();
        assert_eq!(loc.host, "queue-replica.example");
        assert_eq!(
            (loc.port, loc.database.as_str(), loc.user.as_str()),
            (5432, "usnm_quality", "quality_reader")
        );
        assert_eq!(loc.root, "/c/ca.pem");
        for bad in [
            "host=h dbname=d user=u sslcert=a sslkey=b",
            "host=h dbname=d user=u sslcert=a sslkey=b sslrootcert=c password=x",
            "host=h dbname=d user=u sslcert=a sslkey=b sslrootcert=c sslmode=disable",
            "host=h dbname=d user=u user=v sslcert=a sslkey=b sslrootcert=c",
            "host=h dbname=d user='u v' sslcert=a sslkey=b sslrootcert=c",
        ] {
            assert!(Location::parse(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn refuses_passwords_weaker_tls_and_missing_files() {
        for bad in [
            "postgres://boinc_claim:pw@usnm-queue/usnm_queue?sslcert=a&sslkey=b&sslrootcert=c",
            "postgres://usnm-queue/usnm_queue?user=u&sslcert=a&sslkey=b&sslrootcert=c&sslmode=disable",
            "postgres://usnm-queue/usnm_queue?user=u&sslcert=a&sslkey=b",
            "postgres://usnm-queue/usnm_queue?user=u&sslcert=a&sslkey=b&sslrootcert=c&password=x",
            "postgres://usnm-queue/?user=u&sslcert=a&sslkey=b&sslrootcert=c",
            "https://usnm-queue/usnm_queue?user=u&sslcert=a&sslkey=b&sslrootcert=c",
            "postgres://usnm-queue/usnm_queue?user=u&user=v&sslcert=a&sslkey=b&sslrootcert=c",
        ] {
            assert!(Location::parse(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn maps_and_checks_queue_names() {
        assert_eq!(pg_name("ocr-bulk").unwrap(), "ocr_bulk");
        assert_eq!(pg_name("ocr-deadletter").unwrap(), "ocr_deadletter");
        for bad in [
            "",
            "OCR",
            "ocr bulk",
            "ocr;drop",
            "1ocr",
            "ocr.bulk",
            &"q".repeat(48),
        ] {
            assert!(pg_name(bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn keeps_a_messages_text() {
        assert_eq!(
            text_of(serde_json::json!("{\"b\":1,\"a\":2}")),
            "{\"b\":1,\"a\":2}"
        );
        assert_eq!(text_of(serde_json::json!({"a": 1})), "{\"a\":1}");
    }

    fn live_database_location() -> Option<String> {
        let location = std::env::var("USNM_TEST_PGMQ").ok();
        assert!(
            location.is_some() || std::env::var("USNM_TEST_PGMQ_REQUIRED").is_err(),
            "USNM_TEST_PGMQ_REQUIRED is set but USNM_TEST_PGMQ isn't"
        );
        location
    }

    #[tokio::test]
    async fn server_deadline_and_discard_allow_a_fresh_connection() {
        let Some(location) = live_database_location() else {
            return;
        };
        let q = PgmqQueue::new(&location)
            .unwrap()
            .with_statement_timeout(Duration::from_millis(50))
            .unwrap();
        let client = q.client().await.unwrap();
        let error = tokio::time::timeout(
            Duration::from_secs(5),
            client.simple_query("SELECT pg_sleep(30)"),
        )
        .await
        .expect("server statement deadline did not fire")
        .expect_err("blocked statement should be cancelled");
        assert_eq!(
            error.code(),
            Some(&tokio_postgres::error::SqlState::QUERY_CANCELED)
        );
        q.discard_connection().await;
        tokio::time::timeout(Duration::from_secs(1), async {
            while !client.is_closed() {
                tokio::task::yield_now().await;
            }
        })
        .await
        .expect("discarded transport remained open");
        let next = q.client().await.unwrap();
        assert!(!Arc::ptr_eq(&client, &next));
        next.simple_query("SELECT 1").await.unwrap();
    }

    /// Against a real queue database: set USNM_TEST_PGMQ to a location whose
    /// role may send, read and delete on `ocr_deadletter` (CI's queue job uses
    /// scripts/onprem/queue/ci-fixture.sh with ingest_producer).
    #[tokio::test]
    async fn round_trip_against_a_live_database() {
        let Some(location) = live_database_location() else {
            return;
        };
        let _queue = LIVE_DEADLETTER.lock().await;
        let q = PgmqQueue::new(&location).unwrap();
        let text = format!(
            "{{\"z\":1,\"a\":\"usnm-store test {}\"}}",
            std::process::id()
        );
        q.send("ocr-deadletter", &text).await.unwrap();
        assert!(q.peek("ocr-deadletter", 32).await.unwrap().contains(&text));
        assert!(q.visible_count("ocr-deadletter").await.unwrap() >= Some(1));
        let mut got = None;
        while let Some(m) = q
            .receive("ocr-deadletter", Duration::from_secs(30))
            .await
            .unwrap()
        {
            if m.text == text {
                got = Some(m);
                break;
            }
        }
        let m = got.expect("the sent message comes back");
        assert_eq!(m.dequeue_count, 1);
        // A release sends a copy to the back and deletes the original: the copy comes
        // back with a new id, read once; releasing the original again is a lost lease.
        q.release(&m).await.unwrap();
        assert!(q
            .delete(&m)
            .await
            .unwrap_err()
            .downcast_ref::<LeaseLost>()
            .is_some());
        let mut again = None;
        while let Some(r) = q
            .receive("ocr-deadletter", Duration::from_secs(30))
            .await
            .unwrap()
        {
            if r.text == text {
                again = Some(r);
                break;
            }
        }
        let copy = again.expect("the released copy comes back");
        assert_ne!(copy.id, m.id);
        assert_eq!(copy.dequeue_count, 1);
        // Extended: a new receipt holds it, the message and its count stay, and the old
        // receipt can neither extend nor delete it.
        let m = q.extend(&copy, Duration::from_secs(60)).await.unwrap();
        assert_ne!(m.pop_receipt, copy.pop_receipt);
        assert_eq!(
            (m.id.as_str(), m.text.as_str()),
            (copy.id.as_str(), text.as_str())
        );
        let ancient = Received {
            pop_receipt: "2000-01-01 00:00:00+00".into(),
            ..copy.clone()
        };
        for old in [&copy, &ancient] {
            assert!(q
                .extend(old, Duration::from_secs(60))
                .await
                .unwrap_err()
                .downcast_ref::<LeaseLost>()
                .is_some());
        }
        assert!(q
            .delete(&copy)
            .await
            .unwrap_err()
            .downcast_ref::<LeaseLost>()
            .is_some());
        let stale = Received {
            pop_receipt: "2000-01-01 00:00:00+00".into(),
            ..m.clone()
        };
        assert!(q
            .delete(&stale)
            .await
            .unwrap_err()
            .downcast_ref::<LeaseLost>()
            .is_some());
        q.delete(&m).await.unwrap();
        assert!(q
            .delete(&m)
            .await
            .unwrap_err()
            .downcast_ref::<LeaseLost>()
            .is_some());
        // One read takes several messages, in the order they were sent, each with its own
        // receipt. (In this test, not its own: both would read the same queue.)
        let texts: Vec<String> = (0..5)
            .map(|i| format!("{{\"many\":\"{} {i}\"}}", std::process::id()))
            .collect();
        for text in &texts {
            q.send("ocr-deadletter", text).await.unwrap();
        }
        let sent = q.visible_count("ocr-deadletter").await.unwrap().unwrap();
        let total = q.approximate_count("ocr-deadletter").await.unwrap();
        assert!(sent >= 5);
        let mut got = Vec::new();
        let mut first = true;
        loop {
            let read = q
                .receive_many("ocr-deadletter", Duration::from_secs(600), 3)
                .await
                .unwrap();
            assert!(read.len() <= 3);
            // At least five are visible, so the first read is a full one.
            assert!(!first || read.len() == 3);
            first = false;
            if read.is_empty() {
                break;
            }
            got.extend(read.into_iter().filter(|m| texts.contains(&m.text)));
        }
        assert_eq!(
            got.iter().map(|m| m.text.clone()).collect::<Vec<_>>(),
            texts
        );
        // Received messages are no longer visible, and are still in the queue.
        let hidden = q.visible_count("ocr-deadletter").await.unwrap().unwrap();
        assert!(hidden + 5 <= sent, "{hidden} visible of {sent}");
        assert_eq!(q.approximate_count("ocr-deadletter").await.unwrap(), total);
        // Each is hidden for the time asked for, longer than the read itself hides it, under the
        // receipt it came with.
        let client = q.client().await.unwrap();
        for m in &got {
            let sql = "SELECT $1::text::timestamptz > clock_timestamp() + interval '400 seconds'";
            let row = client.query_one(sql, &[&m.pop_receipt]).await.unwrap();
            assert!(row.get::<_, bool>(0));
        }
        // Putting messages back leaves one that was received again since: its lease still holds.
        let earlier: Vec<Received> = got
            .iter()
            .map(|m| Received {
                dequeue_count: m.dequeue_count - 1,
                ..m.clone()
            })
            .collect();
        q.put_back("ocr_deadletter", &earlier).await.unwrap();
        for m in &got[1..] {
            q.delete(m).await.unwrap();
        }
        // One that was not is visible again, and its receipt is spent.
        let before = q.visible_count("ocr-deadletter").await.unwrap().unwrap();
        q.put_back("ocr_deadletter", &got[..1]).await.unwrap();
        let after = q.visible_count("ocr-deadletter").await.unwrap().unwrap();
        assert!(after > before, "{after} visible, {before} before");
        let lost = q.delete(&got[0]).await.unwrap_err();
        assert!(lost.downcast_ref::<LeaseLost>().is_some());
        let again = q
            .receive_many("ocr-deadletter", Duration::from_secs(600), 3)
            .await
            .unwrap();
        let m = again.iter().find(|m| m.id == got[0].id).unwrap();
        assert_eq!(m.dequeue_count, got[0].dequeue_count + 1);
        // Messages that all lost their receipts are not held.
        assert!(q
            .hold_all("ocr_deadletter", &got[..1], 600)
            .await
            .unwrap()
            .is_empty());
        q.delete(m).await.unwrap();
        assert!(q
            .receive_many("ocr-deadletter", Duration::from_secs(30), 0)
            .await
            .is_err());
    }
}
