//! The page table in shadow (docs/boinc/server/page-table.md): one row per page and piece of
//! work in the queue database, filled from the ledger's files and compared with the ledger.
//! Nothing takes work from it. [`crate::page_mirror`] writes to it from the steps that change
//! today's records.
//!
//! [`apply`] is the whole rule for how a ledger row changes a page's rows. It has no database in
//! it. [`PageTable::apply_files`] reads the pages a group of ledger files names, applies their
//! rows, and writes the result and the files' names in one transaction, so a file is applied
//! once however often it is offered.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::Path;
use std::time::Duration;

use anyhow::Context;
use chrono::{DateTime, Utc};
use futures::{StreamExt, TryStreamExt};
use serde::{Deserialize, Serialize};
use tokio_postgres::Client;
use usnm_store::ObjectStore;

use crate::ledger::{
    self, Ledger, LedgerFile, Outcome, Queued, Rows, Tracked, ALREADY_IMPORTED, DEAD_LETTERED,
    IMPORTED, UNROUTABLE, WITHDRAWN,
};

/// The `work` of a page's first reading. A re-read's is its list's sha256.
pub const FIRST: &str = "first";

/// One writer at a time: `pg_advisory_xact_lock`'s key for the table.
const WRITER_LOCK: i64 = 0x7061_6765_7461_626c;
/// Rows of ledger files applied in one transaction, unless one file alone has more.
const GROUP_ROWS: usize = 10_000;
/// Files applied in one transaction.
const GROUP_FILES: usize = 1_000;
const FILE_READS: usize = 16;
const MESSAGES: i64 = 10_000;
/// Pages named in a report for each kind of difference.
const SAMPLES: usize = 5;
/// How often a check looks again at the pages that differ, for changes made while it ran.
const LOOK_AGAIN: usize = 3;
/// How long a page the claim step dead-lettered may wait for its ledger row.
const DEAD_LETTER_HOURS: i64 = 24;
/// [`difference`]'s name for such a page.
const DEAD_LETTER: &str = "dead_letter_without_outcome";
/// The cause the claim step's dead letters carry (`Cause::Permanent`).
const PERMANENT: &str = "permanent";

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum State {
    Waiting,
    Assigned,
    Submitted,
    Done,
    Failed,
    Withdrawn,
    Superseded,
}

impl State {
    pub fn open(self) -> bool {
        matches!(self, State::Waiting | State::Assigned | State::Submitted)
    }
}

/// A row of `usnm_pages.pages`. The field names are the columns'.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PageRow {
    pub page: String,
    pub work: String,
    pub state: State,
    pub blocked: Option<String>,
    pub message: Option<String>,
    pub request: Option<String>,
    pub message_at: DateTime<Utc>,
    pub batch: String,
    pub batch_version: i32,
    pub language: String,
    pub reason: String,
    pub queued_at: DateTime<Utc>,
    pub queued_by: String,
    pub attempt: i32,
    pub timeout_secs: Option<i32>,
    pub plan: Option<String>,
    pub generation: Option<i64>,
    pub job: Option<String>,
    pub answered_at: Option<DateTime<Utc>>,
    pub outcome: Option<String>,
    pub cause: Option<String>,
    pub outcome_at: Option<DateTime<Utc>>,
    pub changed_at: DateTime<Utc>,
}

impl PageRow {
    fn waiting(q: &Queued, now: DateTime<Utc>) -> Self {
        // Only a re-read's row keeps the whole message. The others get theirs from the queue.
        let message = q.marked_message().map(|m| m.encode());
        PageRow {
            page: q.doc_id.clone(),
            work: work_of(q).to_owned(),
            state: State::Waiting,
            blocked: None,
            request: message
                .as_ref()
                .map(|m| usnm_ocr_contract::boinc::sha256(m.as_bytes())),
            message,
            message_at: q.retry_message_at.unwrap_or(q.queued_at),
            batch: q.batch.clone(),
            batch_version: i32::from(q.batch_version),
            language: q.language.clone(),
            reason: q.reason.clone(),
            queued_at: q.queued_at,
            queued_by: q.plan.clone(),
            attempt: i32::try_from(q.attempt).unwrap_or(i32::MAX),
            timeout_secs: None,
            plan: None,
            generation: None,
            job: None,
            answered_at: None,
            outcome: None,
            cause: None,
            outcome_at: None,
            changed_at: now,
        }
    }
}

impl PageRow {
    /// Takes over what `new`, a request of the same time and work, asks for. What has happened
    /// to the request since stays.
    fn ask_as(&mut self, new: PageRow) -> Applied {
        let asked = PageRow {
            state: self.state,
            blocked: self.blocked.clone(),
            // The queue's own message, which `store_messages` stored, is that of the new request
            // only if the request is the same.
            message: new.message.clone().or_else(|| self.message.clone()),
            request: new.request.clone().or_else(|| self.request.clone()),
            timeout_secs: self.timeout_secs,
            plan: self.plan.clone(),
            generation: self.generation,
            job: self.job.clone(),
            answered_at: self.answered_at,
            outcome: self.outcome.clone(),
            cause: self.cause.clone(),
            outcome_at: self.outcome_at,
            changed_at: self.changed_at,
            ..new.clone()
        };
        if asked == *self {
            return Applied::Older;
        }
        *self = PageRow {
            message: new.message,
            request: new.request,
            changed_at: new.changed_at,
            ..asked
        };
        Applied::Changed
    }
}

fn work_of(q: &Queued) -> &str {
    q.column_cut_reread.as_deref().unwrap_or(FIRST)
}

/// A ledger row, as an event of its page.
#[derive(Debug, Clone)]
pub enum Event {
    Queued(Queued),
    Outcome(Outcome),
}

impl Event {
    pub fn page(&self) -> &str {
        match self {
            Event::Queued(q) => &q.doc_id,
            Event::Outcome(o) => &o.doc_id,
        }
    }

    /// Its place in the page's history. A request comes before an outcome of the same time,
    /// because that outcome settles it ([`Ledger::outstanding`]).
    fn order(&self) -> (DateTime<Utc>, u8) {
        match self {
            Event::Queued(q) => (q.queued_at, 0),
            Event::Outcome(o) => (o.at, 1),
        }
    }
}

/// What [`apply`] did with a ledger row.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Applied {
    Changed,
    /// The table has a later row for the same thing, or this one already.
    Older,
    /// An outcome of a page with no request before it.
    NoRequest,
}

/// The state and block an outcome gives its request.
fn settled(outcome: &str, cause: Option<&str>) -> (State, Option<String>) {
    match (outcome, cause) {
        // No node could route the page. The seeder asks again later, and until then the
        // request is outstanding.
        (DEAD_LETTERED, Some(UNROUTABLE)) => (State::Waiting, Some(UNROUTABLE.to_owned())),
        (IMPORTED | ALREADY_IMPORTED, _) => (State::Done, None),
        (WITHDRAWN, _) => (State::Withdrawn, None),
        _ => (State::Failed, None),
    }
}

/// Gives a request the outcome that settled it. A request with a later one after it (`last` is
/// false) is over, even if the outcome alone would leave it open.
fn settle(r: &mut PageRow, outcome: String, cause: Option<String>, at: DateTime<Utc>, last: bool) {
    (r.state, r.blocked) = settled(&outcome, cause.as_deref());
    if r.state.open() && !last {
        r.state = State::Superseded;
    }
    r.outcome = Some(outcome);
    r.cause = cause;
    r.outcome_at = Some(at);
}

/// Applies one ledger row to its page's rows, `rows`. They stay in the order of their requests'
/// times only by those times, not by place. Applying a row again changes nothing. A row that
/// comes after later ones, from a file written or read late, still goes to its own place.
///
/// A row holds one outcome, the latest of its request. So if a late request takes that outcome,
/// the one it had replaced is not brought back, and the earlier row is `superseded` without an
/// outcome. The page's latest request, the only one that decides anything, is always right.
///
/// Of two different rows with the same time, the one applied last counts, as in [`Ledger`]. The
/// exception is a first reading and a re-read asked for at the same microsecond: the first one
/// applied stays the latest, and `--check` shows the difference.
pub fn apply(rows: &mut Vec<PageRow>, event: &Event, now: DateTime<Utc>) -> Applied {
    match event {
        Event::Queued(q) => {
            let mut new = PageRow::waiting(q, now);
            if let Some(r) = rows
                .iter_mut()
                .find(|r| r.queued_at == q.queued_at && r.work == new.work)
            {
                return r.ask_as(new);
            }
            if rows.iter().any(|r| {
                r.queued_at == q.queued_at || (r.work == new.work && r.queued_at > q.queued_at)
            }) {
                return Applied::Older;
            }
            let last = rows.iter().all(|r| r.queued_at < q.queued_at);
            if !last {
                new.state = State::Superseded;
            }
            // The request before this one may hold an outcome that came after this one, and so
            // is this one's.
            if let Some(before) = rows
                .iter_mut()
                .filter(|r| r.queued_at < q.queued_at)
                .max_by_key(|r| r.queued_at)
            {
                if let Some(at) = before.outcome_at.filter(|at| *at >= q.queued_at) {
                    before.outcome_at = None;
                    let outcome = before.outcome.take().unwrap_or_default();
                    settle(&mut new, outcome, before.cause.take(), at, last);
                    (before.state, before.blocked) = (State::Superseded, None);
                    before.changed_at = now;
                } else if before.state.open() {
                    before.state = State::Superseded;
                    before.changed_at = now;
                }
            }
            match rows.iter_mut().find(|r| r.work == new.work) {
                Some(r) => *r = new,
                None => rows.push(new),
            }
            Applied::Changed
        }
        Event::Outcome(o) => {
            let newest = rows.iter().map(|r| r.queued_at).max();
            let Some(r) = rows
                .iter_mut()
                .filter(|r| r.queued_at <= o.at)
                .max_by_key(|r| r.queued_at)
            else {
                return Applied::NoRequest;
            };
            let again = r.outcome.as_ref() == Some(&o.outcome) && r.cause == o.cause;
            if r.outcome_at
                .is_some_and(|at| at > o.at || (at == o.at && again))
            {
                return Applied::Older;
            }
            let last = newest == Some(r.queued_at);
            settle(r, o.outcome.clone(), o.cause.clone(), o.at, last);
            r.changed_at = now;
            Applied::Changed
        }
    }
}

/// How a page's rows differ from the ledger, if they do.
pub fn difference(rows: &[PageRow], ledger: &Ledger, page: &str) -> Option<&'static str> {
    let Some(q) = ledger.queued.get(page) else {
        return Some("not_in_ledger");
    };
    let Some(r) = rows.iter().max_by_key(|r| r.queued_at) else {
        return Some("not_in_table");
    };
    if r.queued_at != q.queued_at || r.queued_by != q.plan || r.work != work_of(q) {
        return Some("other_request");
    }
    // An outcome older than the request belongs to an earlier one.
    let last = ledger.outcomes.get(page).filter(|o| o.at >= q.queued_at);
    let outstanding = ledger.outstanding(page).is_some();
    if r.state.open() != outstanding {
        // The claim step closes the row when it sends the dead letter. The ledger has the
        // outcome once `ocr-sync` has read that letter.
        let sent = outstanding
            && r.state == State::Failed
            && r.cause.as_deref() == Some(PERMANENT)
            && r.outcome_at == last.map(|o| o.at);
        return Some(if sent { DEAD_LETTER } else { "open_differs" });
    }
    if r.outcome_at != last.map(|o| o.at) || r.outcome.as_ref() != last.map(|o| &o.outcome) {
        return Some("other_outcome");
    }
    if r.cause.as_ref() != last.and_then(|o| o.cause.as_ref()) {
        return Some("other_cause");
    }
    // Whether an open row is waiting or assigned is not the ledger's to say.
    if last.is_some_and(|o| !r.state.open() && r.state != settled(&o.outcome, o.cause.as_deref()).0)
    {
        return Some("other_state");
    }
    None
}

/// What one run applied.
#[derive(Debug, Default, Clone, PartialEq, Eq, Serialize)]
pub struct Loaded {
    pub files: usize,
    pub rows: usize,
    pub changed: usize,
    pub older: usize,
    pub no_request: usize,
    /// The first files applied. With the steps writing to both, a file the daily run still
    /// has to apply is one that no step applied.
    #[serde(skip_serializing_if = "Vec::is_empty")]
    pub samples: Vec<String>,
    /// All of them, for the log.
    #[serde(skip)]
    names: Vec<String>,
}

/// The messages in the work queues, held against the table's open rows.
#[derive(Debug, Default, Clone, PartialEq, Eq, Serialize)]
pub struct Messages {
    pub read: usize,
    /// Not a message this version can read.
    pub invalid: usize,
    /// The page's open request, by the message's time.
    pub matched: usize,
    /// Matched messages whose text the row did not hold yet.
    pub stored: usize,
    /// The page is open with a request of another time.
    pub other_time: usize,
    /// The page has rows, none of them open.
    pub closed: usize,
    pub no_page: usize,
}

/// One comparison of the table with the ledger.
#[derive(Debug, Default, Clone, PartialEq, Eq, Serialize)]
pub struct Check {
    pub ledger_pages: usize,
    pub table_pages: usize,
    pub open: usize,
    pub open_without_message: usize,
    pub states: BTreeMap<String, usize>,
    /// Pages that differed only because something changed while the check ran, or that wait
    /// for a ledger row that is on its way.
    pub explained: BTreeMap<&'static str, usize>,
    /// Pages that differ with no such reason.
    pub differences: BTreeMap<&'static str, usize>,
    pub samples: BTreeMap<&'static str, Vec<String>>,
}

impl Check {
    fn differs(&mut self, kind: &'static str, page: &str) {
        *self.differences.entry(kind).or_default() += 1;
        let samples = self.samples.entry(kind).or_default();
        if samples.len() < SAMPLES {
            samples.push(page.to_owned());
        }
    }

    fn explained(&mut self, kind: &'static str) {
        *self.explained.entry(kind).or_default() += 1;
    }

    /// Counts a page's rows, and returns whether they differ from the ledger.
    fn page(&mut self, rows: &[PageRow], ledger: &Ledger) -> bool {
        self.table_pages += 1;
        for r in rows {
            *self
                .states
                .entry(format!("{:?}", r.state).to_lowercase())
                .or_default() += 1;
            self.open += usize::from(r.state.open());
            self.open_without_message += usize::from(r.state.open() && r.message.is_none());
        }
        difference(rows, ledger, &rows[0].page).is_some()
    }

    /// Files a difference that stayed after the check looked again.
    fn stays(&mut self, kind: &'static str, rows: &[PageRow], page: &str, now: DateTime<Utc>) {
        let latest = rows.iter().max_by_key(|r| r.queued_at);
        let recent =
            latest.is_some_and(|r| now - r.changed_at < chrono::Duration::hours(DEAD_LETTER_HOURS));
        if kind == DEAD_LETTER && recent {
            self.explained("dead_letter_on_its_way");
        } else {
            self.differs(kind, page);
        }
    }
}

/// What `usnm-ingest page-table` prints.
#[derive(Debug, Default, Clone, PartialEq, Eq, Serialize)]
pub struct Report {
    pub loaded: Loaded,
    pub messages: Messages,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub check: Option<Check>,
}

/// What a claim step did to a page's request.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ClaimChange {
    /// To `assigned`, unless the row knows this claim or a later one.
    Claimed,
    /// To `waiting`, unless the row knows a later claim.
    Released,
    /// An open row to `failed`. Its outcome comes from the ledger.
    DeadLettered,
    /// Another try with this page deadline. The claim is still held, so the state stays.
    DeadlineRetry,
}

/// A request a claim step names: a page and the message's sha256, with the message when the step
/// has it. The row is found by the sha256, or by the message's time if the row has none yet.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Asked {
    page: String,
    request: String,
    at: Option<DateTime<Utc>>,
    message: Option<String>,
    timeout_secs: Option<i32>,
    /// Which claim of the message: it can be released and claimed again.
    claimed_at: Option<DateTime<Utc>>,
}

impl Asked {
    /// From a queue message's text; `None` if it can't be read.
    pub fn of(text: &str) -> Option<Self> {
        let (page, at) = parse(text)?;
        Some(Asked {
            page,
            request: usnm_ocr_contract::boinc::sha256(text.as_bytes()),
            at: Some(at),
            message: Some(text.to_owned()),
            timeout_secs: None,
            claimed_at: None,
        })
    }

    /// From a claim: its message's text and its `claimed_at`.
    pub fn claimed(text: &str, claimed_at: &str) -> Option<Self> {
        let at = DateTime::parse_from_rfc3339(claimed_at).ok()?;
        Some(Asked {
            claimed_at: Some(at.with_timezone(&Utc)),
            ..Self::of(text)?
        })
    }

    pub fn deadline(page: &str, message_sha256: &str, timeout_secs: u32) -> Self {
        Asked {
            page: page.to_owned(),
            request: message_sha256.to_owned(),
            at: None,
            message: None,
            timeout_secs: i32::try_from(timeout_secs).ok(),
            claimed_at: None,
        }
    }
}

/// How long a connection may keep its caller waiting.
#[derive(Debug, Clone, Copy)]
pub struct Limits {
    pub connect: Duration,
    pub statement: Duration,
    pub lock: Duration,
}

impl Limits {
    /// For the daily run, which nothing waits for.
    pub const RUN: Limits = Limits {
        connect: Duration::from_secs(15),
        statement: Duration::from_secs(60),
        lock: Duration::from_secs(10),
    };
}

/// The table, over one connection.
pub struct PageTable {
    client: Client,
    connection: tokio::task::JoinHandle<()>,
}

impl Drop for PageTable {
    fn drop(&mut self) {
        self.connection.abort();
    }
}

impl PageTable {
    /// Connects with a queue location (`USNM_OCR_QUEUE_URL`).
    pub async fn connect(location: &str) -> anyhow::Result<Self> {
        Self::connect_within(location, Limits::RUN).await
    }

    /// [`PageTable::connect`] with the caller's own limits.
    pub async fn connect_within(location: &str, limits: Limits) -> anyhow::Result<Self> {
        let (mut config, tls, label) = usnm_store::pgmq::connection_options(location)?;
        config
            .application_name("usnm-page-table")
            .connect_timeout(limits.connect);
        let (client, connection) = config
            .connect(tls)
            .await
            .with_context(|| format!("connecting to {label}"))?;
        let connection = tokio::spawn(async move {
            let _ = connection.await;
        });
        let table = PageTable { client, connection };
        // The queues share this server: a statement that takes long is given up, not waited for.
        table
            .client
            .batch_execute(&format!(
                "SET statement_timeout = {}; SET lock_timeout = {}; SET timezone = 'UTC'",
                limits.statement.as_millis(),
                limits.lock.as_millis()
            ))
            .await?;
        Ok(table)
    }

    /// Whether the connection has ended.
    pub fn is_closed(&self) -> bool {
        self.client.is_closed()
    }

    /// A transaction that holds the table's writer lock. Every write takes it, so no writer
    /// overwrites what another wrote after the first had read the row.
    async fn writer(&mut self) -> anyhow::Result<tokio_postgres::Transaction<'_>> {
        let tx = self.client.transaction().await?;
        tx.execute("SELECT pg_advisory_xact_lock($1)", &[&WRITER_LOCK])
            .await
            .context("another writer holds the page table")?;
        Ok(tx)
    }

    /// The names of the ledger files the table holds.
    pub async fn applied(&self) -> anyhow::Result<HashSet<String>> {
        let rows = self
            .client
            .query("SELECT file FROM usnm_pages.ledger_applied", &[])
            .await
            .context("reading the applied ledger files")?;
        Ok(rows.iter().map(|r| r.get(0)).collect())
    }

    /// Applies ledger files in one transaction, leaving out those applied before.
    pub async fn apply_files(&mut self, files: &[LedgerFile]) -> anyhow::Result<Loaded> {
        self.apply_group(files, false).await
    }

    /// Applies one file as its writer does, right after writing it. An outcome whose request the
    /// table does not have yet would be lost for good, because the file is applied only once. So
    /// then nothing is written, `no_request` is not 0, and the file is left to [`run`], which
    /// applies the missing request first.
    pub async fn apply_new(&mut self, file: &LedgerFile) -> anyhow::Result<Loaded> {
        self.apply_group(std::slice::from_ref(file), true).await
    }

    async fn apply_group(&mut self, files: &[LedgerFile], whole: bool) -> anyhow::Result<Loaded> {
        let tx = self.writer().await?;
        let record: Vec<serde_json::Value> = files
            .iter()
            .map(|f| serde_json::json!({"file": f.path(), "rows": f.rows().len()}))
            .collect();
        let new: HashSet<String> = tx
            .query(
                "INSERT INTO usnm_pages.ledger_applied (file, rows) \
                 SELECT file, rows FROM jsonb_to_recordset($1) AS r(file text, rows integer) \
                 ON CONFLICT DO NOTHING RETURNING file",
                &[&serde_json::Value::from(record)],
            )
            .await?
            .iter()
            .map(|r| r.get(0))
            .collect();
        let mut events: Vec<Event> = Vec::new();
        for f in files.iter().filter(|f| new.contains(f.path())) {
            match f.rows() {
                Rows::Queued { rows, .. } => events.extend(rows.iter().cloned().map(Event::Queued)),
                Rows::Outcomes(rows) => events.extend(rows.iter().cloned().map(Event::Outcome)),
            }
        }
        events.sort_by_key(Event::order);
        let names: HashSet<&str> = events.iter().map(Event::page).collect();
        let names: Vec<&str> = names.into_iter().collect();
        let mut pages: HashMap<String, Vec<PageRow>> = HashMap::new();
        for r in tx
            .query(
                "SELECT to_jsonb(p) FROM usnm_pages.pages p WHERE page = ANY($1)",
                &[&names],
            )
            .await?
        {
            let row: PageRow = serde_json::from_value(r.get(0)).context("a page table row")?;
            pages.entry(row.page.clone()).or_default().push(row);
        }
        let mut done = Loaded {
            files: new.len(),
            rows: events.len(),
            names: files
                .iter()
                .map(|f| f.path())
                .filter(|p| new.contains(*p))
                .map(str::to_owned)
                .collect(),
            ..Loaded::default()
        };
        let now = Utc::now();
        let mut changed: HashSet<&str> = HashSet::new();
        for e in &events {
            match apply(pages.entry(e.page().to_owned()).or_default(), e, now) {
                Applied::Changed => {
                    done.changed += 1;
                    changed.insert(e.page());
                }
                Applied::Older => done.older += 1,
                Applied::NoRequest => done.no_request += 1,
            }
        }
        if whole && done.no_request > 0 {
            tx.rollback().await?;
            return Ok(done);
        }
        // Closed rows first, so that a page's new request never meets its old one still open.
        for open in [false, true] {
            let rows: Vec<&PageRow> = changed
                .iter()
                .flat_map(|page| &pages[*page])
                .filter(|r| r.state.open() == open && r.changed_at == now)
                .collect();
            if rows.is_empty() {
                continue;
            }
            tx.execute(UPSERT, &[&serde_json::to_value(rows)?])
                .await
                .context("writing pages")?;
        }
        tx.commit().await?;
        Ok(done)
    }

    /// Reads both work queues and stores each message in the open row it asked for. It takes
    /// and hides no message.
    pub async fn store_messages(&mut self) -> anyhow::Result<Messages> {
        let mut total = Messages::default();
        for queue in ["pgmq.q_ocr_priority", "pgmq.q_ocr_bulk"] {
            let sql = format!(
                "SELECT msg_id, message FROM {queue} WHERE msg_id > $1 ORDER BY msg_id LIMIT $2"
            );
            let mut after = 0i64;
            loop {
                let rows = self
                    .client
                    .query(&sql, &[&after, &MESSAGES])
                    .await
                    .with_context(|| format!("reading {queue}"))?;
                let Some(last) = rows.last() else { break };
                after = last.get(0);
                let texts = rows.iter().map(|r| match r.get(1) {
                    serde_json::Value::String(s) => s,
                    other => other.to_string(),
                });
                self.match_messages(texts, &mut total).await?;
            }
        }
        Ok(total)
    }

    async fn match_messages(
        &mut self,
        texts: impl Iterator<Item = String>,
        total: &mut Messages,
    ) -> anyhow::Result<()> {
        let mut found = Vec::new();
        for text in texts {
            total.read += 1;
            match Asked::of(&text) {
                Some(asked) => found.push(asked),
                None => total.invalid += 1,
            }
        }
        let found = serde_json::to_value(found)?;
        for r in self.client.query(CLASSIFY, &[&found]).await? {
            let n = usize::try_from(r.get::<_, i64>(1))?;
            match r.get::<_, &str>(0) {
                "matched" => total.matched += n,
                "other_time" => total.other_time += n,
                "closed" => total.closed += n,
                _ => total.no_page += n,
            }
        }
        total.stored += self.store(&found).await?;
        Ok(())
    }

    /// Stores messages just sent, or about to be, in the open rows they ask for. Returns how
    /// many rows took one.
    pub async fn store_sent(&mut self, asked: &[Asked]) -> anyhow::Result<usize> {
        self.store(&serde_json::to_value(asked)?).await
    }

    async fn store(&mut self, asked: &serde_json::Value) -> anyhow::Result<usize> {
        let tx = self.writer().await?;
        let stored = tx.execute(STORE, &[asked]).await?;
        tx.commit().await?;
        Ok(usize::try_from(stored)?)
    }

    /// Records what a claim step did, in one transaction. A row changes only if it is still in a
    /// state the change starts from and still asks for that request, so a change that is
    /// repeated, or comes after the row moved on, does nothing. Each row keeps the time of the
    /// latest claim it was told of, so changes that arrive out of order end as the latest one.
    /// Returns how many rows changed.
    pub async fn claim_changes(
        &mut self,
        changes: &[(ClaimChange, Vec<Asked>)],
    ) -> anyhow::Result<usize> {
        let tx = self.writer().await?;
        let mut changed = 0;
        for (change, asked) in changes {
            // `boinc_claim` may update only the columns named here (pages.sql).
            let (set, state) = match change {
                ClaimChange::Claimed => (
                    "state = 'assigned', message = coalesce(p.message, m.message), \
                     request = coalesce(p.request, m.request), claimed_at = m.claimed_at",
                    "p.state IN ('waiting', 'assigned') \
                     AND (p.claimed_at IS NULL OR p.claimed_at < m.claimed_at)",
                ),
                ClaimChange::Released => (
                    "state = 'waiting', plan = NULL, generation = NULL, job = NULL, \
                     claimed_at = m.claimed_at",
                    // Also a row that was never told of the claim: the claim's own write may
                    // still come.
                    "p.state IN ('waiting', 'assigned') \
                     AND (p.claimed_at IS NULL OR p.claimed_at < m.claimed_at \
                       OR (p.claimed_at = m.claimed_at AND p.state = 'assigned'))",
                ),
                ClaimChange::DeadLettered => (
                    "state = 'failed', cause = 'permanent'",
                    "p.state IN ('waiting', 'assigned', 'submitted') \
                     AND (p.claimed_at IS NULL OR p.claimed_at <= m.claimed_at)",
                ),
                ClaimChange::DeadlineRetry => (
                    "timeout_secs = m.timeout_secs",
                    "p.state IN ('waiting', 'assigned', 'submitted') \
                     AND p.timeout_secs IS DISTINCT FROM m.timeout_secs",
                ),
            };
            let sql = format!(
                "UPDATE usnm_pages.pages p SET changed_at = now(), {set} \
                 FROM jsonb_to_recordset($1) AS m(page text, request text, at timestamptz, \
                   message text, timeout_secs integer, claimed_at timestamptz) \
                 WHERE p.page = m.page AND {state} \
                   AND (p.request = m.request OR (p.request IS NULL AND p.message_at = m.at))"
            );
            changed += tx
                .execute(&sql, &[&serde_json::to_value(asked)?])
                .await
                .with_context(|| format!("writing {change:?}"))?;
        }
        tx.commit().await?;
        Ok(usize::try_from(changed)?)
    }

    /// The rows of some pages, by page.
    async fn rows_of(&self, pages: &[String]) -> anyhow::Result<HashMap<String, Vec<PageRow>>> {
        let mut found: HashMap<String, Vec<PageRow>> = HashMap::new();
        for r in self
            .client
            .query(
                "SELECT to_jsonb(p) FROM usnm_pages.pages p WHERE page = ANY($1)",
                &[&pages],
            )
            .await
            .context("reading pages again")?
        {
            let row: PageRow = serde_json::from_value(r.get(0)).context("a page table row")?;
            found.entry(row.page.clone()).or_default().push(row);
        }
        Ok(found)
    }

    /// Compares every page with the ledger. Returns the counts, and the pages that differ,
    /// which are not in the counts yet: a file written since the ledger was read is no fault.
    pub async fn check(&self, ledger: &Ledger) -> anyhow::Result<(Check, Vec<String>)> {
        let mut check = Check {
            ledger_pages: ledger.queued.len(),
            ..Check::default()
        };
        let mut differing = Vec::new();
        let mut found: HashSet<&str> = HashSet::new();
        let mut after = String::new();
        loop {
            // By page and not by row, so that all of a page's rows come together.
            let rows = self
                .client
                .query(
                    "SELECT to_jsonb(p) FROM usnm_pages.pages p WHERE page IN \
                     (SELECT DISTINCT page FROM usnm_pages.pages WHERE page > $1 ORDER BY page LIMIT 20000) \
                     ORDER BY page",
                    &[&after],
                )
                .await
                .context("reading the page table")?;
            let mut rows = rows
                .iter()
                .map(|r| serde_json::from_value::<PageRow>(r.get(0)).context("a page table row"))
                .collect::<anyhow::Result<Vec<_>>>()?;
            let Some(last) = rows.last() else { break };
            after = last.page.clone();
            for page in rows.chunk_by_mut(|a, b| a.page == b.page) {
                if let Some((name, _)) = ledger.queued.get_key_value(&page[0].page) {
                    found.insert(name);
                }
                if check.page(page, ledger) {
                    differing.push(page[0].page.clone());
                }
            }
        }
        differing.extend(
            ledger
                .queued
                .keys()
                .filter(|p| !found.contains(p.as_str()))
                .cloned(),
        );
        Ok((check, differing))
    }

    pub async fn record(&self, report: &Report) -> anyhow::Result<()> {
        self.client
            .execute(
                "INSERT INTO usnm_pages.checks (report) VALUES ($1)",
                &[&serde_json::to_value(report)?],
            )
            .await
            .context("recording the check")?;
        Ok(())
    }
}

// A message stored since the rows were read stays, if the row still asks for it: only
// `store_messages` learns a first reading's.
const UPSERT: &str = "INSERT INTO usnm_pages.pages AS p \
    SELECT r.* FROM jsonb_populate_recordset(NULL::usnm_pages.pages, $1) r \
    ON CONFLICT (page, work) DO UPDATE SET \
      state = excluded.state, blocked = excluded.blocked, \
      message = CASE WHEN (p.queued_at, p.message_at) IS NOT DISTINCT FROM \
          (excluded.queued_at, excluded.message_at) THEN coalesce(p.message, excluded.message) \
        ELSE excluded.message END, \
      request = CASE WHEN (p.queued_at, p.message_at) IS NOT DISTINCT FROM \
          (excluded.queued_at, excluded.message_at) THEN coalesce(p.request, excluded.request) \
        ELSE excluded.request END, \
      message_at = excluded.message_at, batch = excluded.batch, \
      batch_version = excluded.batch_version, language = excluded.language, \
      reason = excluded.reason, queued_at = excluded.queued_at, queued_by = excluded.queued_by, \
      attempt = excluded.attempt, timeout_secs = excluded.timeout_secs, plan = excluded.plan, \
      generation = excluded.generation, job = excluded.job, answered_at = excluded.answered_at, \
      outcome = excluded.outcome, cause = excluded.cause, outcome_at = excluded.outcome_at, \
      changed_at = excluded.changed_at";

const CLASSIFY: &str = "SELECT CASE \
      WHEN NOT EXISTS (SELECT FROM usnm_pages.pages p WHERE p.page = m.page) THEN 'no_page' \
      WHEN o.page IS NULL THEN 'closed' \
      WHEN o.message_at = m.at THEN 'matched' ELSE 'other_time' END, count(*) \
    FROM jsonb_to_recordset($1) AS m(page text, at timestamptz) \
    LEFT JOIN usnm_pages.pages o ON o.page = m.page AND o.state IN ('waiting', 'assigned', 'submitted') \
    GROUP BY 1";

const STORE: &str = "UPDATE usnm_pages.pages p \
    SET message = m.message, request = m.request, changed_at = now() \
    FROM jsonb_to_recordset($1) AS m(page text, at timestamptz, message text, request text) \
    WHERE p.page = m.page AND p.message_at = m.at AND p.request IS NULL \
      AND p.state IN ('waiting', 'assigned', 'submitted')";

/// A queue message's doc id and time.
fn parse(text: &str) -> Option<(String, DateTime<Utc>)> {
    let (message, page) = usnm_ocr_contract::message::decode(text).ok()?;
    let at = DateTime::parse_from_rfc3339(&message.queued_at).ok()?;
    Some((page.doc_id(), at.with_timezone(&Utc)))
}

/// The ledger only ever gains files. One that lists none, or lacks a file the table holds, is a
/// wrong address or a missing mount, and must not pass for a ledger with nothing new.
fn whole(applied: &HashSet<String>, listed: &[ledger::Listed]) -> anyhow::Result<()> {
    anyhow::ensure!(!listed.is_empty(), "the ledger lists no files");
    let found: HashSet<&str> = listed.iter().map(|l| l.path()).collect();
    let missing = applied
        .iter()
        .filter(|p| !found.contains(p.as_str()))
        .count();
    anyhow::ensure!(
        missing == 0,
        "the ledger lacks {missing} files the page table was filled from"
    );
    Ok(())
}

/// The ledger's files. The outcomes are listed before the requests, so that a request made
/// between the two listings can't be missing for an outcome that is there.
async fn list(curated: &dyn ObjectStore) -> anyhow::Result<Vec<ledger::Listed>> {
    let mut listed = ledger::list_files(curated).await?;
    listed.retain(|l| !l.is_queued());
    let requests = ledger::list_files(curated).await?;
    listed.extend(requests.into_iter().filter(|l| l.is_queued()));
    Ok(listed)
}

/// Applies the ledger files the table does not hold, oldest first, then stores the queues'
/// messages. With `check` it reads the whole ledger and records how the table compares.
pub async fn run(
    curated: &dyn ObjectStore,
    table: &mut PageTable,
    cache: Option<&Path>,
    check: bool,
) -> anyhow::Result<Report> {
    let applied = table.applied().await?;
    let mut listed = list(curated).await?;
    listed.sort_by(|a, b| a.order().cmp(&b.order()));
    whole(&applied, &listed)?;
    let mut report = Report::default();
    let mut tracked = Tracked::default();
    let mut group: Vec<LedgerFile> = Vec::new();
    let mut files = futures::stream::iter(
        listed
            .into_iter()
            .filter(|l| check || !applied.contains(l.path())),
    )
    .map(|l| ledger::read_file(curated, l, cache))
    .buffered(FILE_READS);
    while let Some(file) = files.try_next().await? {
        if !applied.contains(file.path()) {
            if full(&group, &file) {
                flush(table, &mut group, &mut report.loaded, &mut tracked, check).await?;
            }
            group.push(file);
        } else {
            tracked.merge(file);
        }
    }
    flush(table, &mut group, &mut report.loaded, &mut tracked, check).await?;
    report.messages = table.store_messages().await?;
    if check {
        let (mut check, differing) = table.check(&tracked.ledger).await?;
        look_again(
            curated,
            table,
            cache,
            &mut tracked,
            &mut report.loaded,
            &mut check,
            differing,
        )
        .await?;
        report.check = Some(check);
        table.record(&report).await?;
    }
    Ok(report)
}

/// Compares the pages that differ again, each time with the ledger files written since. The
/// steps write while a check runs, so the ledger it read and the rows it read are not of one
/// moment. A page that no longer differs was one of those.
async fn look_again(
    curated: &dyn ObjectStore,
    table: &mut PageTable,
    cache: Option<&Path>,
    tracked: &mut Tracked,
    loaded: &mut Loaded,
    check: &mut Check,
    mut differing: Vec<String>,
) -> anyhow::Result<()> {
    for round in 1..=LOOK_AGAIN {
        if differing.is_empty() {
            break;
        }
        let mut new = tracked.unseen(list(curated).await?);
        new.sort_by(|a, b| a.order().cmp(&b.order()));
        let mut files = Vec::new();
        for listed in new {
            let file = ledger::read_file(curated, listed, cache).await?;
            // Those the table has are left out by `apply_files`, and merged here all the same.
            if full(&files, &file) {
                flush(table, &mut files, loaded, tracked, true).await?;
            }
            files.push(file);
        }
        flush(table, &mut files, loaded, tracked, true).await?;
        let mut left = Vec::new();
        for pages in differing.chunks(20_000) {
            let rows = table.rows_of(pages).await?;
            for page in pages {
                let rows = rows.get(page).map_or(&[][..], Vec::as_slice);
                match difference(rows, &tracked.ledger, page) {
                    None => check.explained("changed_during_check"),
                    Some(kind) if round == LOOK_AGAIN => check.stays(kind, rows, page, Utc::now()),
                    Some(_) => left.push(page.clone()),
                }
            }
        }
        differing = left;
    }
    Ok(())
}

/// Whether a group must be applied before `next` joins it.
fn full(group: &[LedgerFile], next: &LedgerFile) -> bool {
    let rows: usize = group.iter().map(|f| f.rows().len()).sum();
    !group.is_empty() && (rows + next.rows().len() > GROUP_ROWS || group.len() >= GROUP_FILES)
}

async fn flush(
    table: &mut PageTable,
    group: &mut Vec<LedgerFile>,
    total: &mut Loaded,
    tracked: &mut Tracked,
    check: bool,
) -> anyhow::Result<()> {
    if group.is_empty() {
        return Ok(());
    }
    let n = table.apply_files(group).await?;
    total.files += n.files;
    total.rows += n.rows;
    total.changed += n.changed;
    total.older += n.older;
    total.no_request += n.no_request;
    for path in n.names {
        // Every one: the report names only a few, and with the steps writing to both, each is a
        // write that no step made.
        tracing::info!(file = path, "applied a ledger file");
        if total.samples.len() < SAMPLES {
            total.samples.push(path);
        }
    }
    tracing::info!(
        files = total.files,
        rows = total.rows,
        "applied ledger files"
    );
    for file in group.drain(..) {
        if check {
            tracked.merge(file);
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use usnm_store::LocalStore;

    #[test]
    fn a_ledger_that_lost_files_is_refused() {
        let file = |n: &str| ledger::Listed::new(n);
        let applied = HashSet::from(["a".to_owned()]);
        assert!(whole(&HashSet::new(), &[]).is_err());
        assert!(whole(&applied, &[file("b")]).is_err());
        assert!(whole(&applied, &[file("a"), file("b")]).is_ok());
        assert!(whole(&HashSet::new(), &[file("a")]).is_ok());
    }

    #[test]
    fn requests_are_applied_before_the_outcomes_of_their_day() {
        let sorted = [
            "ocr-local/queued/2026-12-08/20261208T231836924189Z-18dc4a54.parquet",
            "ocr-local/outcomes/2026-12-11/20261211T061700306791Z-97d2cfd8-0000.parquet",
            "ocr-local/queued/2026-12-13/20261213T004047159118Z-96dbf6e4.parquet",
            "ocr-local/queued/2026-12-14/boinc-retry-ff00.parquet",
            // Named by a hash that sorts before every time.
            "ocr-local/outcomes/2026-12-14/014852d49c6d43b7-c4a9f38fdee648b4.parquet",
        ];
        let mut listed: Vec<_> = sorted
            .iter()
            .rev()
            .map(|p| ledger::Listed::new(p))
            .collect();
        listed.sort_by(|a, b| a.order().cmp(&b.order()));
        assert_eq!(listed.iter().map(|l| l.path()).collect::<Vec<_>>(), sorted);
    }

    const PAGE: &str = "sn83045462_1890-05-03_ed-1_seq-7";

    fn at(secs: i64) -> DateTime<Utc> {
        DateTime::from_timestamp(1_790_000_000 + secs, 0).unwrap()
    }

    fn queued(page: &str, secs: i64) -> Queued {
        Queued {
            doc_id: page.into(),
            batch: "dlc_a".into(),
            batch_version: 1,
            reason: "bulk".into(),
            language: "eng".into(),
            plan: "p".into(),
            attempt: 1,
            request_day: None,
            queued_at: at(secs),
            retry_message_at: None,
            retry_run: None,
            column_cut_reread: None,
            message_score: None,
        }
    }

    fn outcome(page: &str, secs: i64, outcome: &str, cause: Option<&str>) -> Outcome {
        Outcome {
            doc_id: page.into(),
            outcome: outcome.into(),
            cause: cause.map(Into::into),
            kind: None,
            source: "s".into(),
            at: at(secs),
            run: "r".into(),
            message_sha256: None,
        }
    }

    fn replay_once(events: &[Event]) -> Vec<PageRow> {
        let mut rows = Vec::new();
        for e in events {
            apply(&mut rows, e, at(0));
        }
        rows
    }

    /// Applies the events in order, checks the table's answer against the ledger's after each,
    /// and that a second time changes nothing.
    fn replay(events: &[Event]) -> Vec<PageRow> {
        let (mut rows, mut ledger) = (Vec::new(), Ledger::default());
        for e in events {
            apply(&mut rows, e, at(0));
            match e.clone() {
                Event::Queued(q) => ledger.add_queued(q),
                Event::Outcome(o) => ledger.add_outcome(o),
            }
            assert_eq!(difference(&rows, &ledger, PAGE), None, "{e:?}");
            assert!(rows.iter().filter(|r| r.state.open()).count() <= 1);
        }
        let once = rows.clone();
        for e in events {
            apply(&mut rows, e, at(99));
        }
        assert_eq!(rows, once);
        rows
    }

    #[test]
    fn a_page_goes_from_waiting_to_its_outcome() {
        for (result, cause, state) in [
            (IMPORTED, None, State::Done),
            (ALREADY_IMPORTED, None, State::Done),
            (WITHDRAWN, None, State::Withdrawn),
            (ledger::NOT_SENT, None, State::Failed),
            (DEAD_LETTERED, Some("permanent"), State::Failed),
        ] {
            let rows = replay(&[
                Event::Queued(queued(PAGE, 1)),
                Event::Outcome(outcome(PAGE, 2, result, cause)),
            ]);
            assert_eq!(rows.len(), 1);
            assert_eq!(rows[0].state, state);
            assert_eq!(rows[0].outcome.as_deref(), Some(result));
        }
    }

    #[test]
    fn an_unroutable_page_stays_open_and_blocked_until_it_is_asked_for_again() {
        let mut events = vec![
            Event::Queued(queued(PAGE, 1)),
            Event::Outcome(outcome(PAGE, 2, DEAD_LETTERED, Some(UNROUTABLE))),
        ];
        let rows = replay(&events);
        assert_eq!(rows[0].state, State::Waiting);
        assert_eq!(rows[0].blocked.as_deref(), Some(UNROUTABLE));
        events.push(Event::Queued(queued(PAGE, 3)));
        let rows = replay(&events);
        assert_eq!((rows.len(), rows[0].state), (1, State::Waiting));
        assert_eq!((&rows[0].blocked, &rows[0].outcome), (&None, &None));
    }

    /// The ledger keeps the last of two rows with the same time.
    #[test]
    fn of_two_rows_with_the_same_time_the_last_counts() {
        let mut other = queued(PAGE, 1);
        other.plan = "q".into();
        let mut events = vec![
            Event::Queued(queued(PAGE, 1)),
            Event::Queued(other),
            Event::Outcome(outcome(PAGE, 2, DEAD_LETTERED, Some(UNROUTABLE))),
            Event::Outcome(outcome(PAGE, 2, IMPORTED, None)),
        ];
        let rows = replay_once(&events);
        assert_eq!(rows.len(), 1);
        assert_eq!(
            (rows[0].queued_by.as_str(), rows[0].state),
            ("q", State::Done)
        );
        let mut ledger = Ledger::default();
        ledger.add_queued(match &events[1] {
            Event::Queued(q) => q.clone(),
            Event::Outcome(_) => unreachable!(),
        });
        ledger.add_outcome(outcome(PAGE, 2, IMPORTED, None));
        assert_eq!(difference(&rows, &ledger, PAGE), None);
        // The same row again changes nothing.
        let (mut again, last) = (rows.clone(), events.pop().unwrap());
        assert_eq!(apply(&mut again, &events[1], at(9)), Applied::Older);
        assert_eq!(apply(&mut again, &last, at(9)), Applied::Older);
        assert_eq!(again, rows);
    }

    #[test]
    fn a_second_try_reuses_the_row_and_a_re_read_gets_its_own() {
        let mut again = queued(PAGE, 3);
        again.attempt = 2;
        let mut reread = queued(PAGE, 5);
        reread.column_cut_reread = Some("a".repeat(64));
        let rows = replay(&[
            Event::Queued(queued(PAGE, 1)),
            Event::Outcome(outcome(PAGE, 2, DEAD_LETTERED, Some("dequeue_count"))),
            Event::Queued(again),
            Event::Queued(reread),
            Event::Outcome(outcome(PAGE, 6, IMPORTED, None)),
        ]);
        assert_eq!(rows.len(), 2);
        assert_eq!((rows[0].attempt, rows[0].state), (2, State::Superseded));
        assert_eq!(rows[1].state, State::Done);
        assert!(rows[1].message.is_some() && rows[1].request.is_some());
    }

    #[test]
    fn an_outcome_of_the_same_time_settles_the_request() {
        let mut events = [
            Event::Outcome(outcome(PAGE, 1, IMPORTED, None)),
            Event::Queued(queued(PAGE, 1)),
        ];
        events.sort_by_key(Event::order);
        assert_eq!(replay(&events)[0].state, State::Done);
    }

    /// One request, a re-read of it, and an outcome of each: the rows are the same in whatever
    /// order the ledger's files bring them, as long as a request comes before its own outcome.
    #[test]
    fn rows_that_come_late_go_to_their_own_place() {
        let mut reread = queued(PAGE, 3);
        reread.column_cut_reread = Some("a".repeat(64));
        for (early, cause, state, blocked) in [
            (IMPORTED, None, State::Done, None),
            (
                DEAD_LETTERED,
                Some(UNROUTABLE),
                State::Superseded,
                Some(UNROUTABLE),
            ),
        ] {
            let events = [
                Event::Queued(queued(PAGE, 1)),
                Event::Outcome(outcome(PAGE, 2, early, cause)),
                Event::Queued(reread.clone()),
                Event::Outcome(outcome(PAGE, 4, WITHDRAWN, None)),
            ];
            for order in [[0, 1, 2, 3], [0, 2, 1, 3], [2, 0, 1, 3], [2, 3, 0, 1]] {
                let (mut rows, mut ledger) = (Vec::new(), Ledger::default());
                for i in order {
                    apply(&mut rows, &events[i], at(0));
                    match events[i].clone() {
                        Event::Queued(q) => ledger.add_queued(q),
                        Event::Outcome(o) => ledger.add_outcome(o),
                    }
                    assert_eq!(difference(&rows, &ledger, PAGE), None, "{order:?} {i}");
                    assert!(rows.iter().filter(|r| r.state.open()).count() <= 1);
                }
                rows.sort_by_key(|r| r.queued_at);
                assert_eq!(rows.len(), 2, "{order:?}");
                assert_eq!((rows[0].state, rows[0].outcome_at), (state, Some(at(2))));
                assert_eq!(rows[0].blocked.as_deref(), blocked);
                assert_eq!(rows[1].state, State::Withdrawn, "{order:?}");
            }
        }
    }

    #[test]
    fn a_late_request_takes_the_outcome_that_was_its_own() {
        let mut reread = queued(PAGE, 3);
        reread.column_cut_reread = Some("a".repeat(64));
        for late in [reread, queued(PAGE, 3)] {
            let same = late.column_cut_reread.is_none();
            let rows = replay_once(&[
                Event::Queued(queued(PAGE, 1)),
                Event::Outcome(outcome(PAGE, 4, IMPORTED, None)),
                Event::Queued(late),
            ]);
            let newest = rows.iter().max_by_key(|r| r.queued_at).unwrap();
            assert_eq!(
                (newest.state, newest.outcome_at),
                (State::Done, Some(at(4)))
            );
            assert_eq!(rows.len(), if same { 1 } else { 2 });
            if !same {
                assert_eq!(
                    (rows[0].state, &rows[0].outcome),
                    (State::Superseded, &None)
                );
            }
        }
    }

    #[test]
    fn a_late_request_after_several_outcomes_leaves_the_latest_request_right() {
        let mut second = queued(PAGE, 3);
        second.column_cut_reread = Some("a".repeat(64));
        let mut late = queued(PAGE, 5);
        late.column_cut_reread = Some("b".repeat(64));
        let mut rows = replay_once(&[
            Event::Queued(queued(PAGE, 1)),
            Event::Outcome(outcome(PAGE, 2, IMPORTED, None)),
            Event::Queued(second),
            Event::Outcome(outcome(PAGE, 4, DEAD_LETTERED, Some("permanent"))),
            Event::Outcome(outcome(PAGE, 6, IMPORTED, None)),
            Event::Queued(late),
        ]);
        rows.sort_by_key(|r| r.queued_at);
        let got: Vec<_> = rows.iter().map(|r| (r.state, r.outcome_at)).collect();
        // The second request's own outcome, at 4, was replaced before the third was known.
        assert_eq!(
            got,
            [
                (State::Done, Some(at(2))),
                (State::Superseded, None),
                (State::Done, Some(at(6)))
            ]
        );
    }

    #[test]
    fn differences_are_named() {
        let mut ledger = Ledger::default();
        let mut rows = Vec::new();
        assert_eq!(difference(&rows, &ledger, PAGE), Some("not_in_ledger"));
        ledger.add_queued(queued(PAGE, 1));
        assert_eq!(difference(&rows, &ledger, PAGE), Some("not_in_table"));
        apply(&mut rows, &Event::Queued(queued(PAGE, 1)), at(0));
        ledger.add_outcome(outcome(PAGE, 2, IMPORTED, None));
        assert_eq!(difference(&rows, &ledger, PAGE), Some("open_differs"));
        ledger.add_queued(queued(PAGE, 3));
        assert_eq!(difference(&rows, &ledger, PAGE), Some("other_request"));
        // An outcome with no request before it has no row to go to.
        let early = Event::Outcome(outcome(PAGE, 0, IMPORTED, None));
        assert_eq!(apply(&mut rows, &early, at(0)), Applied::NoRequest);
    }

    #[test]
    fn causes_and_states_are_compared_too() {
        let mut ledger = Ledger::default();
        ledger.add_queued(queued(PAGE, 1));
        ledger.add_outcome(outcome(PAGE, 2, DEAD_LETTERED, Some("dequeue_count")));
        let mut rows = replay_once(&[
            Event::Queued(queued(PAGE, 1)),
            Event::Outcome(outcome(PAGE, 2, DEAD_LETTERED, Some(PERMANENT))),
        ]);
        assert_eq!(difference(&rows, &ledger, PAGE), Some("other_cause"));
        rows[0].cause = Some("dequeue_count".into());
        assert_eq!(difference(&rows, &ledger, PAGE), None);
        rows[0].state = State::Withdrawn;
        assert_eq!(difference(&rows, &ledger, PAGE), Some("other_state"));
    }

    #[test]
    fn a_dead_letter_explains_an_open_ledger_row_for_a_day() {
        let mut ledger = Ledger::default();
        ledger.add_queued(queued(PAGE, 1));
        let mut rows = replay_once(&[Event::Queued(queued(PAGE, 1))]);
        rows[0].state = State::Assigned;
        assert_eq!(difference(&rows, &ledger, PAGE), None);
        rows[0].state = State::Failed;
        assert_eq!(difference(&rows, &ledger, PAGE), Some("open_differs"));
        rows[0].cause = Some(PERMANENT.into());
        assert_eq!(difference(&rows, &ledger, PAGE), Some(DEAD_LETTER));
        let changed = rows[0].changed_at;
        for (hours, explained, differs) in [(23, 1, 0), (24, 0, 1)] {
            let mut check = Check::default();
            let now = changed + chrono::Duration::hours(hours);
            check.stays(DEAD_LETTER, &rows, PAGE, now);
            assert_eq!(
                (check.explained.len(), check.differences.len()),
                (explained, differs)
            );
        }
        // The outcome closes it for good.
        let sent = outcome(PAGE, 2, DEAD_LETTERED, Some(PERMANENT));
        ledger.add_outcome(sent.clone());
        apply(&mut rows, &Event::Outcome(sent), at(3));
        assert_eq!(difference(&rows, &ledger, PAGE), None);
    }

    /// Against the fixture (scripts/onprem/queue/ci-fixture.sh), with pages of its own.
    #[tokio::test]
    async fn pg_pages_fill_once_and_match_the_ledger() {
        let Ok(location) = std::env::var("USNM_TEST_PAGES") else {
            assert!(
                std::env::var("USNM_TEST_PAGES_REQUIRED").is_err(),
                "USNM_TEST_PAGES is not set"
            );
            return;
        };
        let mut table = PageTable::connect(&location).await.unwrap();
        let dir = tempfile::tempdir().unwrap();
        let store = LocalStore::new(dir.path());
        let (a, b, c) = (
            "sn83045462_1890-05-03_ed-1_seq-1",
            "sn83045462_1890-05-03_ed-1_seq-2",
            "sn83045462_1890-05-03_ed-1_seq-3",
        );
        ledger::write_queued(
            &store,
            &[queued(a, 1), queued(b, 1)],
            at(1),
            "20260101T000000000001Z-a",
        )
        .await
        .unwrap();
        ledger::write_outcomes(
            &store,
            &[outcome(a, 2, IMPORTED, None)],
            at(2),
            "20260101T000000000002Z-b",
        )
        .await
        .unwrap();
        let first = run(&store, &mut table, None, true).await.unwrap();
        assert_eq!((first.loaded.files, first.loaded.changed), (2, 3));
        let check = first.check.unwrap();
        assert!(check.differences.is_empty(), "{check:?}");
        assert_eq!((check.table_pages, check.open), (2, 1));

        // Offered again, a file changes nothing; a new one is added.
        let mut reread = queued(a, 3);
        reread.column_cut_reread = Some("b".repeat(64));
        ledger::write_queued(
            &store,
            &[reread.clone(), queued(c, 3)],
            at(3),
            "20260101T000000000003Z-c",
        )
        .await
        .unwrap();
        let second = run(&store, &mut table, None, true).await.unwrap();
        assert_eq!((second.loaded.files, second.loaded.changed), (1, 2));
        let check = second.check.unwrap();
        assert!(check.differences.is_empty(), "{check:?}");
        assert_eq!((check.table_pages, check.open), (3, 3));
        assert_eq!(check.states["done"], 1);

        // The queue's messages go to the open rows they asked for, by their time.
        let message = |q: &Queued| q.message_with_score(Some(0.5)).unwrap().encode();
        let mut total = Messages::default();
        let texts = [
            message(&queued(b, 1)),
            message(&queued(c, 9)),
            message(&queued(PAGE, 1)),
            "x".into(),
        ];
        for _ in 0..2 {
            table
                .match_messages(texts.iter().cloned(), &mut total)
                .await
                .unwrap();
        }
        let expect = Messages {
            read: 8,
            invalid: 2,
            matched: 2,
            stored: 1,
            other_time: 2,
            closed: 0,
            no_page: 2,
        };
        assert_eq!(total, expect);
        let row = table
            .client
            .query_one(
                "SELECT message, request FROM usnm_pages.pages WHERE page = $1",
                &[&b],
            )
            .await
            .unwrap();
        assert_eq!(row.get::<_, String>(0), texts[0]);
        // A run that read the row before its message was stored doesn't take the message away.
        let stale = PageRow::waiting(&queued(b, 1), Utc::now());
        assert_eq!(stale.message, None);
        table
            .client
            .execute(UPSERT, &[&serde_json::to_value([stale]).unwrap()])
            .await
            .unwrap();
        let row = table
            .client
            .query_one(
                "SELECT message, request FROM usnm_pages.pages WHERE page = $1",
                &[&b],
            )
            .await
            .unwrap();
        assert_eq!(row.get::<_, String>(0), texts[0]);
        assert_eq!(
            row.get::<_, String>(1),
            usnm_ocr_contract::boinc::sha256(texts[0].as_bytes())
        );
        // One that asks for another message leaves the row to be given that one.
        let mut other = PageRow::waiting(&queued(b, 1), Utc::now());
        other.message_at = at(8);
        table
            .client
            .execute(UPSERT, &[&serde_json::to_value([other]).unwrap()])
            .await
            .unwrap();
        let row = table
            .client
            .query_one(
                "SELECT message, request FROM usnm_pages.pages WHERE page = $1",
                &[&b],
            )
            .await
            .unwrap();
        assert_eq!(row.get::<_, Option<String>>(0), None);
        assert_eq!(row.get::<_, Option<String>>(1), None);

        written_as_the_steps_do(&store, &mut table).await;
    }

    async fn new_file(store: &LocalStore, name: &str) -> LedgerFile {
        let listed = list(store).await.unwrap();
        let one = listed.into_iter().find(|l| l.path().contains(name));
        ledger::read_file(store, one.unwrap(), None).await.unwrap()
    }

    async fn clean(store: &LocalStore, table: &mut PageTable) -> (Loaded, Check) {
        let report = run(store, table, None, true).await.unwrap();
        let check = report.check.unwrap();
        assert!(check.differences.is_empty(), "{check:?}");
        (report.loaded, check)
    }

    /// The writes the steps make, on the table the test above has filled.
    async fn written_as_the_steps_do(store: &LocalStore, table: &mut PageTable) {
        use crate::page_mirror::{Mirror, FILE_WAIT};
        use ClaimChange::*;
        let location = std::env::var("USNM_TEST_PAGES").unwrap();
        let claims = std::env::var("USNM_TEST_PAGES_CLAIM").expect("USNM_TEST_PAGES_CLAIM");
        let mut claims = PageTable::connect(&claims).await.unwrap();
        let (d, e, f) = (
            "sn83045462_1890-05-03_ed-1_seq-4",
            "sn83045462_1890-05-03_ed-1_seq-5",
            "sn83045462_1890-05-03_ed-1_seq-6",
        );

        // A step that stops between the ledger file and the rows. The outcome after it is not
        // applied without its request, and the daily run then applies both, in order.
        let rows = [queued(d, 10), queued(e, 10), queued(f, 10)];
        ledger::write_queued(store, &rows, at(10), "20260101T000000000010Z-d")
            .await
            .unwrap();
        let answer = [outcome(d, 11, IMPORTED, None)];
        ledger::write_outcomes(store, &answer, at(11), "20260101T000000000011Z-d")
            .await
            .unwrap();
        let answer = new_file(store, "000011Z-d").await;
        let early = table.apply_new(&answer).await.unwrap();
        assert_eq!((early.changed, early.no_request), (0, 1));
        assert!(!table.applied().await.unwrap().contains(answer.path()));
        let (loaded, _) = clean(store, table).await;
        assert_eq!((loaded.files, loaded.samples.len()), (2, 2));
        // Applied again, by a step that was slower than the daily run.
        let again = table.apply_new(&answer).await.unwrap();
        assert_eq!((again.files, again.changed), (0, 0));

        // The claim steps, over their own role. Each change repeated does nothing.
        let claim = |page: &str, secs: i64| {
            let message = queued(page, 10).message_with_score(Some(0.5)).unwrap();
            Asked::claimed(&message.encode(), &at(secs).to_rfc3339()).unwrap()
        };
        let asked = |page: &str| claim(page, 20);
        assert_eq!(table.store_sent(&[asked(e)]).await.unwrap(), 1);
        assert_eq!(table.store_sent(&[asked(e)]).await.unwrap(), 0);
        let deadline = Asked::deadline(e, &asked(e).request, 900);
        for (change, asked, changed) in [
            // `d` is done: a claim, release or dead letter that comes late leaves it alone.
            (Claimed, vec![asked(d), asked(e), asked(f)], 2),
            (Released, vec![asked(d), asked(e)], 1),
            // The released claim's own write, late, does not take the page back.
            (Claimed, vec![asked(e)], 0),
            // Claimed again, and once more before the release in between arrives.
            (Claimed, vec![claim(e, 21)], 1),
            (Claimed, vec![claim(e, 22)], 1),
            (Released, vec![claim(e, 21)], 0),
            (DeadLettered, vec![claim(e, 21)], 0),
            // Its release arrives before its claim.
            (Released, vec![claim(e, 23)], 1),
            (Claimed, vec![claim(e, 23)], 0),
            (Claimed, vec![claim(e, 24)], 1),
            (DeadlineRetry, vec![deadline], 1),
            (DeadLettered, vec![asked(d), claim(e, 24)], 1),
        ] {
            let change = [(change, asked)];
            assert_eq!(claims.claim_changes(&change).await.unwrap(), changed);
            assert_eq!(claims.claim_changes(&change).await.unwrap(), 0);
        }
        // Another request of the page is not this one.
        let other = queued(f, 9).message_with_score(None).unwrap().encode();
        let other = Asked::claimed(&other, &at(30).to_rfc3339()).unwrap();
        let other = [(Released, vec![other])];
        assert_eq!(claims.claim_changes(&other).await.unwrap(), 0);
        let rows = table.rows_of(&[e.into(), f.into()]).await.unwrap();
        assert_eq!(
            (rows[e][0].state, rows[e][0].timeout_secs),
            (State::Failed, Some(900))
        );
        assert_eq!(rows[f][0].state, State::Assigned);
        assert_eq!(rows[f][0].message, asked(f).message);

        // The dead letter's ledger row is on its way, and then it is there.
        let (loaded, check) = clean(store, table).await;
        assert_eq!(loaded.files, 0);
        assert_eq!(
            check.explained,
            BTreeMap::from([("dead_letter_on_its_way", 1)])
        );
        let mirror = Mirror::new(location, FILE_WAIT);
        let rows = [
            outcome(e, 12, DEAD_LETTERED, Some(PERMANENT)),
            outcome(f, 12, IMPORTED, None),
        ];
        ledger::write_outcomes(store, &rows, at(12), "20260101T000000000012Z-e")
            .await
            .unwrap();
        mirror
            .ledger_file(&new_file(store, "000012Z-e").await)
            .await;
        let late = [(Released, vec![claim(e, 30), claim(f, 30)])];
        assert_eq!(claims.claim_changes(&late).await.unwrap(), 0);
        let (loaded, check) = clean(store, table).await;
        assert_eq!((loaded.files, check.explained.len()), (0, 0));

        // While another writer holds the table, a step gives up within its limit. The daily run
        // finds the file.
        ledger::write_queued(store, &[queued(d, 13)], at(13), "20260101T000000000013Z-d")
            .await
            .unwrap();
        let file = new_file(store, "000013Z-d").await;
        let held = table.writer().await.unwrap();
        let started = std::time::Instant::now();
        mirror.ledger_file(&file).await;
        assert!(started.elapsed() < FILE_WAIT + Duration::from_secs(1));
        held.rollback().await.unwrap();
        // Left alone for a while, even though the table is free again.
        mirror.ledger_file(&file).await;
        let (loaded, _) = clean(store, table).await;
        assert_eq!(loaded.samples, [file.path()]);
    }
}
