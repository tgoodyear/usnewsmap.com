//! One reconnecting connection to the controller's schema, listening for new jobs.

use std::future::poll_fn;
use std::sync::Arc;
use std::time::Duration;

use anyhow::Context;
use tokio::sync::{Mutex, Notify};
use tokio_postgres::{AsyncMessage, Client, Config};
use tokio_postgres_rustls::MakeRustlsConnect;

/// The channel a new job is announced on.
pub const CHANNEL: &str = "usnm_controller";
/// How long one use of the database may take before the connection is given up: longer than the
/// server's own statement timeout, so it ends only a connection that stopped answering.
const LIMIT: Duration = Duration::from_secs(45);

struct Session {
    client: Client,
    task: tokio::task::JoinHandle<()>,
}

impl Drop for Session {
    fn drop(&mut self) {
        self.task.abort();
    }
}

pub struct Db {
    config: Config,
    tls: MakeRustlsConnect,
    what: String,
    session: Mutex<Option<Session>>,
    woken: Arc<Notify>,
}

impl std::fmt::Debug for Db {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.what)
    }
}

impl Db {
    /// `location` as the queue database takes it: `postgres://host/db?user=&sslcert=&sslkey=&sslrootcert=`.
    pub fn new(location: &str) -> anyhow::Result<Self> {
        let (mut config, tls, what) = usnm_store::pgmq::connection_options(location.trim())?;
        config
            .application_name("usnm-controller")
            .options("-c statement_timeout=30000 -c lock_timeout=15000 -c idle_in_transaction_session_timeout=30000");
        Ok(Self {
            config,
            tls,
            what,
            session: Mutex::new(None),
            woken: Arc::new(Notify::new()),
        })
    }

    async fn connect(&self) -> anyhow::Result<Session> {
        let (client, mut connection) = self
            .config
            .connect(self.tls.clone())
            .await
            .with_context(|| format!("connecting to {}", self.what))?;
        let woken = Arc::clone(&self.woken);
        let task = tokio::spawn(async move {
            loop {
                match poll_fn(|cx| connection.poll_message(cx)).await {
                    Some(Ok(AsyncMessage::Notification(_))) => woken.notify_one(),
                    Some(Ok(_)) => {}
                    Some(Err(error)) => {
                        tracing::warn!(%error, "controller database connection closed");
                        return;
                    }
                    None => return,
                }
            }
        });
        let session = Session { client, task };
        session
            .client
            .batch_execute(&format!("LISTEN {CHANNEL}"))
            .await
            .context("listening for jobs")?;
        Ok(session)
    }

    /// Runs `work` in one transaction. Any failure drops the connection: nothing is retried here,
    /// and the next call starts on a new one.
    pub async fn transaction<T>(
        &self,
        work: impl AsyncFnOnce(&tokio_postgres::Transaction<'_>) -> anyhow::Result<T>,
    ) -> anyhow::Result<T> {
        let mut slot = self.session.lock().await;
        // Taken out, so a failure, a timeout or a cancelled call leaves no half-used session.
        let open = slot.take().filter(|s| !s.client.is_closed());
        let (session, value) = tokio::time::timeout(LIMIT, async {
            let mut session = match open {
                Some(session) => session,
                None => self.connect().await?,
            };
            let transaction = session.client.transaction().await?;
            let value = work(&transaction).await?;
            transaction.commit().await?;
            anyhow::Ok((session, value))
        })
        .await
        .with_context(|| format!("{} did not answer in {LIMIT:?}", self.what))??;
        *slot = Some(session);
        Ok(value)
    }

    /// Waits for an announced job, or `at_most`.
    pub async fn wait(&self, at_most: Duration) {
        let _ = tokio::time::timeout(at_most, self.woken.notified()).await;
    }
}
