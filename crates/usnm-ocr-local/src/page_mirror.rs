//! Writing to both (docs/boinc/server/page-table.md): the steps that change the ledger or a claim
//! change the [page table](crate::page_table) too.
//!
//! The ledger, the claims and the queues decide everything, and nothing here is read to make a
//! decision. So nothing here returns an error: a table that is down, slow or locked costs its
//! step a few seconds, is logged, and is then left alone for a while. The daily `page-table` run
//! applies the ledger files a step could not.
//!
//! Off unless [`SETTING`] is `1`.

use std::sync::{Mutex, OnceLock, PoisonError};
use std::time::Duration;

use tokio::time::Instant;

use crate::ledger::LedgerFile;
use crate::page_table::{Asked, ClaimChange, Limits, PageTable};

/// The setting that turns it on, for the steps that write the ledger and those of the claims.
pub const SETTING: &str = "USNM_PAGE_TABLE_WRITE";

const LIMITS: Limits = Limits {
    connect: Duration::from_secs(3),
    statement: Duration::from_secs(8),
    lock: Duration::from_secs(3),
};
/// The longest one ledger file, of up to 10,000 rows, may hold its step.
pub(crate) const FILE_WAIT: Duration = Duration::from_secs(10);
/// The longest a claim step waits.
const CLAIM_WAIT: Duration = Duration::from_secs(5);
/// How long the table is left alone after a write failed.
const REST: Duration = Duration::from_secs(300);

/// Where to write, if the setting is on and the queues are in PostgreSQL.
pub fn target(setting: Option<&str>, queue_url: Option<&str>) -> Option<String> {
    if setting != Some("1") {
        return None;
    }
    let url =
        queue_url.filter(|url| url.starts_with("postgres://") || url.starts_with("postgresql://"));
    if url.is_none() {
        tracing::warn!(
            "{SETTING} is on, but the queue location is not PostgreSQL's: page table not written"
        );
    }
    url.map(str::to_owned)
}

/// [`target`] with the setting from the environment.
pub fn target_from_env(queue_url: Option<&str>) -> Option<String> {
    target(std::env::var(SETTING).ok().as_deref(), queue_url)
}

static INSTALLED: OnceLock<Mirror> = OnceLock::new();

/// Makes this process write each ledger file it creates to the table as well. Called once, by
/// `usnm-ingest`.
pub fn install(location: String) {
    let _ = INSTALLED.set(Mirror::new(location, FILE_WAIT));
}

pub fn installed() -> Option<&'static Mirror> {
    INSTALLED.get()
}

/// Writes what a claim step did, over a connection of its own.
pub async fn claims(location: String, changes: &[(ClaimChange, Vec<Asked>)]) {
    if changes.iter().any(|(_, asked)| !asked.is_empty()) {
        Mirror::new(location, CLAIM_WAIT)
            .write(Write::Claims(changes))
            .await;
    }
}

enum Write<'a> {
    File(&'a LedgerFile),
    Messages(Vec<Asked>),
    Claims(&'a [(ClaimChange, Vec<Asked>)]),
}

/// The table as a step writes to it.
pub struct Mirror {
    location: String,
    wait: Duration,
    /// The connection between writes. A write takes it out and puts it back when it is done, so
    /// one that fails or is given up drops it, and the server rolls back.
    table: tokio::sync::Mutex<Option<PageTable>>,
    rest_until: Mutex<Option<Instant>>,
}

impl Mirror {
    pub(crate) fn new(location: String, wait: Duration) -> Self {
        Mirror {
            location,
            wait,
            table: tokio::sync::Mutex::new(None),
            rest_until: Mutex::new(None),
        }
    }

    /// Applies a ledger file that was just created.
    pub async fn ledger_file(&self, file: &LedgerFile) {
        self.write(Write::File(file)).await;
    }

    /// Stores the messages of the pages asked for in the ledger file before.
    pub async fn messages(&self, texts: impl Iterator<Item = String>) {
        let asked: Vec<Asked> = texts.filter_map(|t| Asked::of(&t)).collect();
        if !asked.is_empty() {
            self.write(Write::Messages(asked)).await;
        }
    }

    async fn write(&self, write: Write<'_>) {
        let rests = *self
            .rest_until
            .lock()
            .unwrap_or_else(PoisonError::into_inner);
        if rests.is_some_and(|until| Instant::now() < until) {
            return;
        }
        let error = match tokio::time::timeout(self.wait, self.attempt(write)).await {
            Ok(Ok(())) => return,
            Ok(Err(e)) => format!("{e:#}"),
            Err(_) => format!("no answer within {} s", self.wait.as_secs()),
        };
        *self
            .rest_until
            .lock()
            .unwrap_or_else(PoisonError::into_inner) = Some(Instant::now() + REST);
        tracing::warn!(
            error,
            rest_secs = REST.as_secs(),
            "page table: write failed; the step goes on without it"
        );
    }

    async fn attempt(&self, write: Write<'_>) -> anyhow::Result<()> {
        let mut kept = self.table.lock().await;
        let mut table = match kept.take().filter(|t| !t.is_closed()) {
            Some(table) => table,
            None => PageTable::connect_within(&self.location, LIMITS).await?,
        };
        match write {
            Write::File(file) => {
                let done = table.apply_new(file).await?;
                if done.no_request > 0 {
                    tracing::info!(
                        file = file.path(),
                        outcomes = done.no_request,
                        "page table: a request is missing; the file is left to the daily run"
                    );
                }
            }
            Write::Messages(asked) => {
                table.store_sent(&asked).await?;
            }
            Write::Claims(changes) => {
                let asked: usize = changes.iter().map(|(_, asked)| asked.len()).sum();
                let changed = table.claim_changes(changes).await?;
                tracing::info!(asked, changed, "page table: claim changes written");
            }
        }
        *kept = Some(table);
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn it_is_off_unless_the_setting_is_1_and_the_queue_is_postgresql() {
        let queue = Some("postgres://queue/usnm_queue");
        assert_eq!(target(Some("1"), queue).as_deref(), queue);
        for off in [None, Some(""), Some("0"), Some("true")] {
            assert_eq!(target(off, queue), None);
        }
        for other in [None, Some("/srv/queue"), Some("https://queue.example/")] {
            assert_eq!(target(Some("1"), other), None);
        }
    }

    fn asked() -> Vec<(ClaimChange, Vec<Asked>)> {
        let page = Asked::deadline("sn83045462_1890-05-03_ed-1_seq-7", &"a".repeat(64), 60);
        vec![(ClaimChange::DeadlineRetry, vec![page])]
    }

    #[tokio::test]
    async fn a_table_that_does_not_answer_is_left_alone_for_a_while() {
        let dir = tempfile::tempdir().unwrap();
        let table = crate::silent::Silent::start(dir.path());
        let mirror = Mirror::new(table.location.clone(), Duration::from_secs(1));
        let changes = asked();
        mirror.write(Write::Claims(&changes)).await;
        let until = mirror.rest_until.lock().unwrap().expect("rests");
        assert!(until > Instant::now() + REST / 2);
        mirror.write(Write::Claims(&changes)).await;
        assert_eq!(*mirror.rest_until.lock().unwrap(), Some(until));
        assert_eq!(table.connections(), 1);
    }

    /// Another write that hangs must not hold this step past its limit.
    #[tokio::test(start_paused = true)]
    async fn a_write_is_given_up_at_its_limit() {
        let mirror = Mirror::new("postgres://127.0.0.1:1/none".into(), CLAIM_WAIT);
        let _hung = mirror.table.lock().await;
        let started = Instant::now();
        mirror.write(Write::Claims(&asked())).await;
        assert_eq!(started.elapsed(), CLAIM_WAIT);
        assert!(mirror.rest_until.lock().unwrap().is_some());
    }
}
