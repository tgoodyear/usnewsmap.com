//! BOINC as a second consumer of the OCR exchange's work queues (#296).
//!
//! The on-prem nodes take pages from `ocr-priority` and `ocr-bulk` themselves.
//! This module lets the BOINC hand-off take pages from the same queues, so a
//! page has one place in line whichever pool reads it:
//!
//! 1. [`pull`] (the hand-off job's `claim` step) receives messages from the
//!    queues it is asked for, with a lease as long as a BOINC task can take
//!    plus a day to collect it ([`LEASE`]). A message it can use becomes a
//!    [`Claim`] file. One it can't use goes back where it was (a copy sent,
//!    the original deleted) on the priority queue, and stays hidden for the
//!    lease on a bulk queue, so it can't block the line. One whose page has
//!    been answered already, or whose held result is settled, is deleted.
//! 2. `usnm-boinc export --claims` turns the claim into a job whose message
//!    is the queue's own, and checks, without writing, that the page's ledger
//!    row is still the outstanding one ([`ocr_local::boinc::adopt`]). A page
//!    answered since it was claimed gets no job, and the others go on.
//! 3. After `collect` publishes the page, [`finish`] deletes the message.
//!    A job that fails, or is never collected, leaves the message hidden
//!    until the lease runs out; then it is visible to the nodes again. A
//!    claim is therefore at least once, like a node's.
//!
//! A message here is the same page-id-only message the nodes read; nothing
//! about a query or a person is added. The claim file holds the message's pop
//! receipt, which can only delete or release that one message, in the
//! private `boinc-handoff` container.
use crate::LedgerRow;
use anyhow::{bail, ensure, Context};
use chrono::{SecondsFormat, Utc};
use futures::StreamExt;
use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, BTreeSet, HashSet, VecDeque},
    path::Path,
    time::Duration,
};
use usnm_ocr_contract::{
    fetched,
    message::{self, Cause, DeadLetter, OcrMessage},
};
use usnm_ocr_local::{boinc::Snapshot, ledger::Ledger};
use usnm_ocr_worker::engine;
use usnm_store::{
    queue::{ExtendRefused, LeaseLost, Queue, Received, DEADLETTER, PRIORITY},
    ObjectStore,
};

pub mod cli;

/// How long a claimed message stays hidden: the workunits' `delay_bound`
/// (three days) and a day to collect. Azure's longest hide is seven days.
pub const LEASE: Duration = Duration::from_secs(4 * 24 * 3600);
// The held-pages lists' names, format and reader live in usnm-ocr-local, so the seeder reads
// the same lists the claim does (#1754).
pub use usnm_ocr_local::held_pages::{
    load_held_pages, parse_held_pages, HeldPages, HELD_PAGES_MAX_BYTES, HELD_PAGES_MAX_LISTS,
    HELD_PAGES_PREFIX,
};
/// The claim file's version.
pub const VERSION: u32 = 1;

/// The container path of a page's claim.
pub fn path(doc_id: &str) -> String {
    format!("claims/{doc_id}.json")
}

/// A queue message taken for BOINC, and the ledger row it must be imported
/// against. Written to the hand-off container as `claims/<doc_id>.json`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Claim {
    pub v: u32,
    pub queue: String,
    pub message_id: String,
    pub pop_receipt: String,
    pub dequeue_count: u32,
    /// The queue text as received.
    pub text: String,
    pub claimed_at: String,
    pub lease_until: String,
    pub ledger: LedgerRow,
    /// `finished`, `released`, `lease_lost` or `dead_lettered` once the message is gone;
    /// `dead_letter_lease_lost` while a dead-lettered page's message is back on its queue.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub ended: Option<String>,
}

impl Claim {
    pub fn message(&self) -> anyhow::Result<OcrMessage> {
        Ok(message::decode(&self.text)?.0)
    }

    /// Whether this is the claim its holder names: the same message and, when known, the same
    /// `claimed_at`, since a page can be claimed again under the same message.
    fn is_held_as(&self, message_sha256: &str, claimed_at: Option<&str>) -> bool {
        usnm_ocr_contract::boinc::sha256(self.text.as_bytes()) == message_sha256
            && claimed_at.is_none_or(|at| at == self.claimed_at)
    }

    fn received(&self) -> Received {
        Received {
            queue: self.queue.clone(),
            id: self.message_id.clone(),
            pop_receipt: self.pop_receipt.clone(),
            dequeue_count: self.dequeue_count,
            text: self.text.clone(),
        }
    }

    pub fn load(bytes: &[u8]) -> anyhow::Result<Self> {
        let claim: Self = serde_json::from_slice(bytes)?;
        ensure!(claim.v == VERSION, "unsupported claim version {}", claim.v);
        Ok(claim)
    }
}

/// What `pull` may use, read once for the whole run.
pub struct Sources<'a> {
    pub queue: &'a dyn Queue,
    pub snapshot: &'a Snapshot,
    pub ledger: &'a Ledger,
    /// The newest fetched-scans list for the manifest the cohort uses: BOINC
    /// volunteers never fetch from LoC, so a page without a cached scan stays
    /// with the nodes.
    pub fetched: &'a fetched::List,
    /// The Tesseract models the worker image holds.
    pub installed: &'a BTreeSet<String>,
    /// The source languages BOINC results can be trusted for (the gold calibration's
    /// scope, #866). A page in any other language would be held back at collect and
    /// stay hidden for the lease, so it stays with the nodes. `None` takes any
    /// routable language.
    pub languages: Option<&'a BTreeSet<String>>,
    /// Pages whose held result is settled already ([`HELD_PAGES_PREFIX`]): doc id -> the sha256s
    /// of their jobs' messages. That same message, back after its lease, is deleted rather
    /// than claimed again, so it neither takes a claim nor waits in line forever.
    pub held: Option<&'a HeldPages>,
}

/// Whether `text` is the message of a page whose held result is settled.
fn settled_held(src: &Sources<'_>, doc_id: Option<&String>, text: &str) -> bool {
    match (src.held, doc_id) {
        (Some(held), Some(doc_id)) => held.get(doc_id).is_some_and(|digests| {
            digests.contains(&usnm_ocr_contract::boinc::sha256(text.as_bytes()))
        }),
        _ => false,
    }
}

/// How long a priority message this claim can't use for want of a trusted host in its language
/// stays hidden (29 Nov 2026). Sent back, ~1000 of them came back on every claim step and took
/// most of its 30-40 s. An hour bounds how long such a request waits once its language is
/// trusted or added to the claim languages: it is in line again within the hour, untouched.
pub const PRIORITY_UNTRUSTED_HIDE: Duration = Duration::from_secs(3600);
/// How long a priority message whose scan isn't in the fetcher's cache yet stays hidden: the
/// fetcher caches a queued page's scan within minutes, so it is tried again soon after.
pub const PRIORITY_NO_SCAN_HIDE: Duration = Duration::from_secs(300);

/// The hide for a priority message [`judge`] skipped, when it is one that can only wait here:
/// nothing else reads the queues (BOINC alone does the OCR), so sending it back only puts it in
/// front of the next claim step again.
pub fn priority_hide(why: &str) -> Option<Duration> {
    match why {
        "untrusted_language" => Some(PRIORITY_UNTRUSTED_HIDE),
        "no_cached_scan" => Some(PRIORITY_NO_SCAN_HIDE),
        _ => None,
    }
}

/// The fewest messages a claim step reads from each queue before giving up, however few pages
/// it was asked for: what a full step of 500 pages reads.
pub const MIN_RECEIVES: usize = 5000;

/// The receive budget of a step asked for `max` pages: ten messages a page, and never under
/// [`MIN_RECEIVES`]. Unusable messages stand together at the front of a queue when their lease
/// runs out, thousands at a time. On 25 Dec 2026 a round that still wanted 24 pages read them
/// 240 a step, and spent 61 steps and 20 minutes without reaching the usable pages behind them.
pub fn receive_budget(max: usize) -> usize {
    max.saturating_mul(10).max(MIN_RECEIVES)
}

#[derive(Debug, Clone)]
pub struct Options {
    /// The queues to take from, in order. `ocr-bulk` alone by default:
    /// a page someone was shown should not wait for a volunteer.
    pub queues: Vec<String>,
    /// Most claims to make, across all the queues: filled in `queues` order.
    pub max: usize,
    /// Most messages to receive from each queue, claimed or not. Each queue has its
    /// own budget, so a queue of unusable messages can't use up the next one's (#1057).
    pub max_receives: usize,
    pub lease: Duration,
}

#[derive(Debug, Default)]
pub struct Report {
    pub claims: Vec<Claim>,
    pub received: usize,
    /// Messages sent back for the nodes: not usable here.
    pub released: usize,
    /// Messages deleted because their page was answered already.
    pub stale: usize,
    /// Messages deleted because their page's held result is settled ([`HELD_PAGES_PREFIX`]).
    pub held: usize,
    /// Bulk messages not usable here, left hidden for the lease so they don't stand in
    /// front of usable ones, and priority ones hidden for [`priority_hide`].
    pub hidden: usize,
    /// Why messages weren't usable: [`judge`]'s reason -> count.
    pub skipped: BTreeMap<&'static str, usize>,
    /// Whether a queue was read to its receive budget, so it may hold more usable pages
    /// than this run reached.
    pub budget_spent: bool,
    /// The same counts for each queue read, in the order read.
    pub queues: Vec<QueueReport>,
}

/// What `pull` did on one queue.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct QueueReport {
    pub queue: String,
    pub claimed: usize,
    pub received: usize,
    pub released: usize,
    pub stale: usize,
    pub held: usize,
    pub hidden: usize,
}

#[derive(Debug, PartialEq)]
enum Verdict {
    Use(LedgerRow),
    /// The page has an answer already: delete the message.
    Stale,
    /// Not for BOINC: leave it for a node.
    Skip(&'static str),
}

fn judge(text: &str, src: &Sources<'_>) -> Verdict {
    let Ok((msg, key)) = message::decode(text) else {
        return Verdict::Skip("invalid");
    };
    let doc_id = key.doc_id();
    if !src.ledger.queued.contains_key(&doc_id) {
        // Queued some other way (a test command): ocr-sync could not import
        // a page the ledger doesn't know either, so it is not ours to take.
        return Verdict::Skip("no_ledger_row");
    }
    let Some(row) = src.ledger.outstanding(&doc_id) else {
        return Verdict::Stale;
    };
    if row.retry_run.is_some() {
        return Verdict::Skip("deliberate_retry");
    }
    if row.retry_message_at.is_some_and(|expected| {
        !chrono::DateTime::parse_from_rfc3339(&msg.queued_at)
            .is_ok_and(|at| at.timestamp_micros() == expected.timestamp_micros())
    }) {
        return Verdict::Stale;
    }
    if row.batch != msg.batch || row.reason != msg.reason.as_str() || row.language != msg.language {
        return Verdict::Skip("ledger_mismatch");
    }
    if src.snapshot.batch_version(&msg.batch) != Some(row.batch_version) {
        return Verdict::Skip("batch_not_published");
    }
    if !src.snapshot.titles.contains_key(&key.lccn) || src.snapshot.is_japanese(&key.lccn) {
        return Verdict::Skip("title");
    }
    if engine::route(&msg.language, src.installed).is_none() {
        return Verdict::Skip("unroutable");
    }
    if src.languages.is_some_and(|l| !l.contains(&msg.language)) {
        return Verdict::Skip("untrusted_language");
    }
    if !src.fetched.contains(&msg.batch, &doc_id) {
        return Verdict::Skip("no_cached_scan");
    }
    Verdict::Use(LedgerRow::from_queued(row))
}

/// Take up to `opts.max` usable messages off the queues, in `opts.queues` order:
/// a later queue fills what the earlier ones left. Each queue is read for at most
/// `max_receives` messages of its own, so one queue's unusable messages never
/// use up another's budget.
///
/// No node reads the queues any more (BOINC alone does the OCR), so nothing would ever
/// move an unusable message off the front of a bulk queue. A bulk message that isn't
/// usable here is therefore left hidden for the lease, and the read goes on past it
/// (#1057's peek used to stop at an unusable front, which starved the claim once ~14,000
/// held Serbian pages stood ahead of the local English and German ones). A priority
/// message waiting for a trusted host or a cached scan is hidden for [`priority_hide`]
/// (an hour, or five minutes) and read past; any other unusable one goes back, as before. The message of a
/// page whose held result is settled ([`Sources::held`]) is deleted.
/// Claim files are written to `out`; the caller puts them in the container
/// before anything else, because the pop receipts exist nowhere else.
///
/// The report is filled in as it goes, so a caller that gets an error can
/// still say what was taken before it: those messages are hidden for the
/// lease, and their claim files are already in `out`.
///
/// A bulk queue is read [`BULK_READ`] messages at a time, never more than the claim still has
/// room for, so every message read is judged. If the claim fails part way through a read, the
/// messages it hadn't reached are put back in line before the error is returned, as far as
/// [`PUT_BACK_BUDGET`] allows. A claim's `lease_until` counts from before its read, and a message
/// whose lease ran out before it was judged is left to the queue.
pub async fn pull(
    src: &Sources<'_>,
    opts: &Options,
    out: &Path,
    report: &mut Report,
) -> anyhow::Result<()> {
    let mut read = VecDeque::new();
    let result = pull_read(src, opts, out, report, &mut read).await;
    let unread = read.len();
    let put_back = async {
        for msg in read {
            put_back_unread(src.queue, &msg).await;
        }
    };
    // After a lost connection every one of these could wait for a reconnect of its own, and the
    // caller holds its lock and has its summary to write.
    if tokio::time::timeout(PUT_BACK_BUDGET, put_back)
        .await
        .is_err()
    {
        eprintln!(
            "warning: gave up putting {unread} unread messages back after {} s; \
             the rest come back when their lease runs out",
            PUT_BACK_BUDGET.as_secs()
        );
    }
    result
}

/// The longest [`pull`] spends putting unread messages back before it returns its error.
const PUT_BACK_BUDGET: Duration = Duration::from_secs(15);

/// How many messages one read of a bulk queue takes. A pgmq read passes every hidden message
/// ahead of the first visible one: with 106,000 hidden (26 Dec 2026) that is 55 ms, for one
/// message or for a hundred.
const BULK_READ: usize = 100;

/// Make a message [`pull`] read but never judged visible again in a second, where it was.
/// Best effort: one that can't be comes back when its lease runs out.
async fn put_back_unread(queue: &dyn Queue, msg: &Received) {
    let put_back = match queue.extend(msg, Duration::from_secs(1)).await {
        Err(e) if e.downcast_ref::<ExtendRefused>().is_some() => send_back(queue, msg).await,
        other => other.map(|_| ()),
    };
    if let Err(e) = put_back {
        if e.downcast_ref::<LeaseLost>().is_none() {
            eprintln!(
                "warning: putting an unread message back failed ({e:#}); \
                 it comes back when its lease runs out"
            );
        }
    }
}

async fn pull_read(
    src: &Sources<'_>,
    opts: &Options,
    out: &Path,
    report: &mut Report,
    read: &mut VecDeque<Received>,
) -> anyhow::Result<()> {
    ensure!(
        (1..=500).contains(&opts.max) && opts.max_receives >= opts.max,
        "claim 1 to 500 pages, from at least that many receives"
    );
    ensure!(
        opts.lease <= Duration::from_secs(7 * 24 * 3600),
        "a queue message can be hidden for seven days at most"
    );
    // The queues count visibility in whole seconds, and would end a lease of 1.5 s after one.
    ensure!(
        opts.lease.subsec_nanos() == 0,
        "a lease is a whole number of seconds"
    );
    std::fs::create_dir_all(out)?;
    let mut claimed = HashSet::new();
    for queue in &opts.queues {
        if report.claims.len() >= opts.max {
            break;
        }
        report.queues.push(QueueReport {
            queue: queue.clone(),
            ..QueueReport::default()
        });
        let hide_unusable = queue != PRIORITY;
        let mut sent_back = HashSet::new();
        let mut received = 0;
        // Just before the read that took the messages in `read`, so their leases end no earlier
        // than this plus the lease.
        let mut read_at = (std::time::Instant::now(), Utc::now());
        while report.claims.len() < opts.max && received < opts.max_receives {
            if read.is_empty() {
                // The priority queue is short, and a message sent back to it can be read again
                // in the same claim: one at a time.
                let n = if hide_unusable {
                    BULK_READ
                        .min(opts.max - report.claims.len())
                        .min(opts.max_receives - received)
                } else {
                    1
                };
                let n = u32::try_from(n)?;
                read_at = (std::time::Instant::now(), Utc::now());
                *read = src.queue.receive_many(queue, opts.lease, n).await?.into();
            }
            let Some(msg) = read.pop_front() else {
                break;
            };
            received += 1;
            report.tally(Event::Received);
            if read_at.0.elapsed() >= opts.lease {
                // This message, and those read with it, may be in line again already: a claim on
                // one would hold nothing. Each was a delivery, and counts as one.
                received += read.len();
                for _ in read.drain(..) {
                    report.tally(Event::Received);
                }
                continue;
            }
            if sent_back.contains(&msg.text) {
                // The queue is short enough that we met a copy we sent back. Put it
                // back again, rather than leave it hidden for the lease, and stop.
                send_back(src.queue, &msg).await?;
                report.tally(Event::Released);
                break;
            }
            let doc = message::decode(&msg.text).ok().map(|(_, key)| key.doc_id());
            if settled_held(src, doc.as_ref(), &msg.text) {
                // Its OCR ran and its held result is archived: settled, not work, whether or
                // not this claim could use it. Its record and archive stay as they are;
                // restoring it later publishes from the archive, not from this message.
                match src.queue.delete(&msg).await {
                    Ok(()) => {}
                    Err(e) if e.downcast_ref::<LeaseLost>().is_some() => {}
                    Err(e) => return Err(e),
                }
                report.tally(Event::Held);
                continue;
            }
            match judge(&msg.text, src) {
                Verdict::Use(_) if doc.as_ref().is_some_and(|d| claimed.contains(d)) => {
                    // A second delivery of a page this pull already holds: the first claim
                    // covers it, and writing a second would replace the first's pop receipt.
                    src.queue.delete(&msg).await?;
                    report.tally(Event::Stale);
                }
                Verdict::Use(ledger) => {
                    claimed.extend(doc.clone());
                    let now = Utc::now();
                    let claim = Claim {
                        v: VERSION,
                        queue: msg.queue.clone(),
                        message_id: msg.id.clone(),
                        pop_receipt: msg.pop_receipt.clone(),
                        dequeue_count: msg.dequeue_count,
                        text: msg.text.clone(),
                        claimed_at: now.to_rfc3339_opts(SecondsFormat::Micros, true),
                        lease_until: (read_at.1 + chrono::Duration::from_std(opts.lease)?)
                            .to_rfc3339_opts(SecondsFormat::Micros, true),
                        ledger,
                        ended: None,
                    };
                    let doc_id = claim.message()?.key()?.doc_id();
                    crate::atomic(
                        &out.join(format!("{doc_id}.json")),
                        &serde_json::to_vec_pretty(&claim)?,
                    )?;
                    report.claims.push(claim);
                    report.tally(Event::Claimed);
                }
                Verdict::Stale => {
                    src.queue.delete(&msg).await?;
                    report.tally(Event::Stale);
                }
                Verdict::Skip(why) => {
                    *report.skipped.entry(why).or_default() += 1;
                    if hide_unusable {
                        // Hidden for the lease, then back in line: nobody else reads it.
                        report.tally(Event::Hidden);
                    } else if let Some(hide) = priority_hide(why) {
                        // Hidden for a while, not the lease, then back in line where it was.
                        // Only a queue that said it can't move the lease (ExtendRefused) sends
                        // it back, as before. Any other failure may have moved it with the
                        // response lost: a send-back then would make a second copy, so it is
                        // counted hidden and comes back when the lease it holds runs out.
                        match src.queue.extend(&msg, hide).await {
                            Err(e) if e.downcast_ref::<ExtendRefused>().is_some() => {
                                send_back(src.queue, &msg).await?;
                                sent_back.insert(msg.text.clone());
                                report.tally(Event::Released);
                            }
                            Ok(_) => report.tally(Event::Hidden),
                            Err(e) => {
                                if e.downcast_ref::<LeaseLost>().is_none() {
                                    eprintln!(
                                        "warning: hiding a priority message failed ({e:#}); \
                                         it comes back when its lease runs out"
                                    );
                                }
                                report.tally(Event::Hidden)
                            }
                        }
                    } else {
                        send_back(src.queue, &msg).await?;
                        sent_back.insert(msg.text.clone());
                        report.tally(Event::Released);
                    }
                }
            }
        }
        if received >= opts.max_receives {
            report.budget_spent = true;
        }
    }
    Ok(())
}

#[derive(Clone, Copy)]
enum Event {
    Received,
    Claimed,
    Released,
    Stale,
    Held,
    Hidden,
}

impl Report {
    /// Count `event` on the queue being read and in the run's totals.
    fn tally(&mut self, event: Event) {
        let queue = self.queues.last_mut().expect("a queue is being read");
        match event {
            Event::Received => {
                self.received += 1;
                queue.received += 1;
            }
            Event::Claimed => queue.claimed += 1,
            Event::Released => {
                self.released += 1;
                queue.released += 1;
            }
            Event::Stale => {
                self.stale += 1;
                queue.stale += 1;
            }
            Event::Held => {
                self.held += 1;
                queue.held += 1;
            }
            Event::Hidden => {
                self.hidden += 1;
                queue.hidden += 1;
            }
        }
    }
}

/// Put a message back for other receivers ([`Queue::release`]: a copy goes to
/// the back of the queue first, then the original goes; Azure and pgmq alike).
async fn send_back(queue: &dyn Queue, msg: &Received) -> anyhow::Result<()> {
    match queue.release(msg).await {
        Ok(()) => Ok(()),
        // Someone else holds or deleted the original; the copy stands.
        Err(e) if e.downcast_ref::<LeaseLost>().is_some() => Ok(()),
        Err(e) => Err(e),
    }
}

/// What `finish` did.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Ended {
    /// The job did not come off the queue (an explicit cohort).
    NotQueueFed,
    NoClaim,
    /// The claim was ended already.
    Already,
    Deleted,
    /// The lease had run out and the message was read again by someone else.
    LeaseLost,
    /// The result was kept, not published: its trust scope is held (#835). The message stays
    /// hidden until its lease runs out.
    Held,
}

async fn load(handoff: &dyn ObjectStore, doc_id: &str) -> anyhow::Result<Option<Claim>> {
    handoff
        .get(&path(doc_id))
        .await?
        .map(|b| Claim::load(&b))
        .transpose()
}

async fn save(handoff: &dyn ObjectStore, doc_id: &str, claim: &Claim) -> anyhow::Result<()> {
    handoff
        .put(
            &path(doc_id),
            serde_json::to_vec_pretty(claim)?,
            "application/json",
        )
        .await?;
    Ok(())
}

/// After `collect` has published a queue-fed job's page, delete its message.
/// The claim is read back and must be this job's message; a failed delete
/// leaves the message to come back, and the ledger's import makes a repeat
/// harmless. A job kept by a held scope ([`Ended::Held`]) leaves its message alone.
pub async fn finish(
    handoff: &dyn ObjectStore,
    queue: &dyn Queue,
    record: &crate::Record,
) -> anyhow::Result<Ended> {
    if record.ledger.is_none() {
        return Ok(Ended::NotQueueFed);
    }
    if record.held.is_some() && record.stage != crate::Stage::Published {
        return Ok(Ended::Held);
    }
    ensure!(
        record.stage == crate::Stage::Published,
        "job {} is {:?}, not published; its message stays hidden",
        record.job.id,
        record.stage
    );
    let doc_id = record.job.message.key()?.doc_id();
    let Some(mut claim) = load(handoff, &doc_id).await? else {
        return Ok(Ended::NoClaim);
    };
    if claim.ended.is_some() {
        return Ok(Ended::Already);
    }
    let m = claim.message()?;
    let j = &record.job.message;
    ensure!(
        m.page == j.page
            && m.batch == j.batch
            && m.reason == j.reason
            && m.language == j.language
            && m.queued_at == j.queued_at,
        "the claim for {doc_id} is not job {}'s message",
        record.job.id
    );
    let ended = match queue.delete(&claim.received()).await {
        Ok(()) => Ended::Deleted,
        Err(e) if e.downcast_ref::<LeaseLost>().is_some() => Ended::LeaseLost,
        Err(e) => return Err(e),
    };
    claim.ended = Some(
        match ended {
            Ended::Deleted => "finished",
            _ => "lease_lost",
        }
        .into(),
    );
    save(handoff, &doc_id, &claim).await?;
    Ok(ended)
}

/// What [`release`] did with one claim.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Released {
    /// The message is back in its queue.
    Released,
    /// The claim was ended already.
    Already,
    /// The claim file is another claim of the page's, as [`Renewed::ClaimedAgain`]. It is left
    /// as it is.
    ClaimedAgain,
    /// The claim's receipt no longer holds its message (deleted, or taken again after the lease
    /// ran out). The claim file is left as it is. Nothing was sent, unless the queue can't extend
    /// a lease: then a copy went in before the receipt was checked.
    LeaseLost,
}

impl Released {
    /// As `claim release` prints it.
    pub fn word(self) -> &'static str {
        match self {
            Released::Released => "released",
            Released::Already => "already ended",
            Released::ClaimedAgain => "claimed again",
            Released::LeaseLost => "lease lost",
        }
    }
}

/// How long [`release`] holds the message while it gives it back. If it stops half-way, the
/// message comes back by itself after this.
const RELEASE_HOLD: Duration = Duration::from_secs(60);

/// Give a claimed page back to the queue, for the nodes: its scan turned
/// out not to be on the scan server after all, or the cohort was abandoned.
/// `held` is the claim the caller holds, as [`renew`] takes it (its message's sha256 and, when
/// known, its `claimed_at`): a release tried again after the lease ran out must not give back
/// the claim another plan has made of the page since (#2667). Without it, whichever claim the
/// file holds is released.
pub async fn release(
    handoff: &dyn ObjectStore,
    queue: &dyn Queue,
    doc_id: &str,
    held: Option<(&str, Option<&str>)>,
) -> anyhow::Result<Released> {
    let Some(mut claim) = load(handoff, doc_id).await? else {
        bail!("no claim for {doc_id}");
    };
    if held.is_some_and(|(sha, at)| !claim.is_held_as(sha, at)) {
        return Ok(Released::ClaimedAgain);
    }
    if claim.ended.is_some() {
        return Ok(Released::Already);
    }
    // [`Queue::release`] may send its copy before it looks at the receipt, and another plan can
    // hold the message before its claim file is written: so prove the receipt first.
    let received = match queue.extend(&claim.received(), RELEASE_HOLD).await {
        Ok(received) => received,
        Err(e) if e.downcast_ref::<LeaseLost>().is_some() => return Ok(Released::LeaseLost),
        // This queue can't move a lease (on Azure, for want of the permission). Its delete
        // below still checks the receipt, after the copy is sent.
        Err(e) if e.downcast_ref::<ExtendRefused>().is_some() => claim.received(),
        Err(e) => return Err(e),
    };
    match queue.release(&received).await {
        Ok(()) => {}
        // Another holds or deleted the message. The copy stands, and is at worst a repeat read;
        // the claim file may be the other's by now, so it is not marked.
        Err(e) if e.downcast_ref::<LeaseLost>().is_some() => return Ok(Released::LeaseLost),
        Err(e) => return Err(e),
    }
    claim.ended = Some("released".into());
    save(handoff, doc_id, &claim).await?;
    Ok(Released::Released)
}

/// What [`renew`] did with one claim.
#[derive(Debug, Clone, PartialEq)]
pub enum Renewed {
    /// The message is hidden for the lease from now; the claim, saved, holds the new receipt.
    Renewed(Box<Claim>),
    /// The receipt no longer holds the message: it was deleted, or taken again after its
    /// lease ran out. The claim is left as it is.
    LeaseLost,
    /// The claim file is another claim of the page's: another message, or the same message
    /// claimed again (another `claimed_at`). It is left as it is.
    ClaimedAgain,
    /// The claim has ended (`finished`, `released`, ...): its message isn't held.
    Ended(String),
    NoClaim,
}

impl Renewed {
    /// As `claim renew`'s summary names it.
    pub fn word(&self) -> &'static str {
        match self {
            Renewed::Renewed(_) => "renewed",
            Renewed::LeaseLost => "lease_lost",
            Renewed::ClaimedAgain => "claimed_again",
            Renewed::Ended(_) => "ended",
            Renewed::NoClaim => "no_claim",
        }
    }
}

/// Extend a held claim's lease to `lease` from now (#2146): a plan that holds a page longer
/// than its lease (its scan is slow to come) would otherwise let the message come back, and
/// another plan would claim the same page. The claim must still be the one the plan holds:
/// its message's sha256 is `message_sha256` and, when given, its `claimed_at` is `claimed_at`
/// (a renewal keeps `claimed_at`, so it names the claim however often it is renewed). The
/// queue moves the lease under the claim's receipt ([`Queue::extend`]); then the claim is saved
/// with the new receipt and `lease_until`, since the old receipt holds nothing any more.
pub async fn renew(
    handoff: &dyn ObjectStore,
    queue: &dyn Queue,
    doc_id: &str,
    message_sha256: &str,
    claimed_at: Option<&str>,
    lease: Duration,
) -> anyhow::Result<Renewed> {
    ensure!(
        lease > Duration::ZERO && lease <= Duration::from_secs(7 * 24 * 3600),
        "a queue message can be hidden for seven days at most"
    );
    let Some(mut claim) = load(handoff, doc_id).await? else {
        return Ok(Renewed::NoClaim);
    };
    if !claim.is_held_as(message_sha256, claimed_at) {
        return Ok(Renewed::ClaimedAgain);
    }
    if let Some(ended) = &claim.ended {
        return Ok(Renewed::Ended(ended.clone()));
    }
    let now = Utc::now();
    let held = match queue.extend(&claim.received(), lease).await {
        Ok(held) => held,
        Err(e) if e.downcast_ref::<LeaseLost>().is_some() => return Ok(Renewed::LeaseLost),
        Err(e) => return Err(e),
    };
    claim.pop_receipt = held.pop_receipt;
    claim.lease_until =
        (now + chrono::Duration::from_std(lease)?).to_rfc3339_opts(SecondsFormat::Micros, true);
    // The new receipt exists nowhere else: try the write a few times before giving up.
    let mut tries = 0;
    loop {
        match save(handoff, doc_id, &claim).await {
            Ok(()) => return Ok(Renewed::Renewed(Box::new(claim))),
            Err(e) if tries < 2 => {
                tries += 1;
                eprintln!("saving the renewed claim for {doc_id} failed ({e:#}); trying again");
                tokio::time::sleep(Duration::from_secs(2 * tries)).await;
            }
            Err(e) => return Err(e.context(format!("{doc_id}'s renewed claim was not saved"))),
        }
    }
}

/// Most claims one `claim renew` run takes.
pub const RENEW_CLAIMS: usize = 500;

/// How many of them it renews at once. The step holds the hand-off lock on its own, so every
/// other hand-off step waits while it runs.
const RENEW_TOGETHER: usize = 8;

/// What `claim renew` did with each claim it was given.
#[derive(Debug, Default)]
pub struct RenewReport {
    /// Doc id, message sha256, `claimed_at` and the new `lease_until` of each claim renewed.
    pub renewed: Vec<serde_json::Value>,
    /// Claims no longer held, with why ([`Renewed::word`]); each is left as it is.
    pub lost: Vec<serde_json::Value>,
    /// Claims whose renewal failed for another reason (the queue or the container): tried
    /// again on a later run.
    pub failed: Vec<serde_json::Value>,
}

impl RenewReport {
    /// The summary `claim renew` writes.
    pub fn json(&self, nonce: &str, lease_hours: u64) -> serde_json::Value {
        serde_json::json!({
            "schema_version": 1,
            "nonce": nonce,
            "created_at": Utc::now().timestamp(),
            "lease_hours": lease_hours,
            "counts": {
                "renewed": self.renewed.len(),
                "lost": self.lost.len(),
                "failed": self.failed.len(),
            },
            "renewed": self.renewed,
            "lost": self.lost,
            "failed": self.failed,
        })
    }
}

/// [`renew`] each of `claims` (doc id, message sha256, `claimed_at`), a few at a time; the report
/// keeps their order. A claim that fails doesn't stop the rest.
pub async fn renew_all(
    handoff: &dyn ObjectStore,
    queue: &dyn Queue,
    claims: &[(&str, &str, Option<&str>)],
    lease: Duration,
) -> RenewReport {
    let mut report = RenewReport::default();
    // Two renewals of one page's claim must follow each other: the second needs the first's receipt.
    let mut pages = HashSet::new();
    let together = if claims.iter().all(|(doc_id, ..)| pages.insert(*doc_id)) {
        RENEW_TOGETHER
    } else {
        1
    };
    // As each one ends the next begins, so a slow one holds up only itself.
    let mut results: Vec<_> = futures::stream::iter(claims.iter().enumerate())
        .map(|(at, &(doc_id, message_sha256, claimed_at))| async move {
            let result = renew(handoff, queue, doc_id, message_sha256, claimed_at, lease).await;
            (at, doc_id, message_sha256, result)
        })
        .buffer_unordered(together)
        .collect()
        .await;
    results.sort_by_key(|(at, ..)| *at);
    for (_, doc_id, message_sha256, result) in results {
        match result {
            Ok(Renewed::Renewed(claim)) => {
                report.renewed.push(serde_json::json!({
                    "doc_id": doc_id,
                    "message_sha256": message_sha256,
                    "claimed_at": claim.claimed_at,
                    "lease_until": claim.lease_until,
                }));
            }
            Ok(other) => {
                let ended = match &other {
                    Renewed::Ended(how) => Some(how.clone()),
                    _ => None,
                };
                report.lost.push(serde_json::json!({
                    "doc_id": doc_id,
                    "message_sha256": message_sha256,
                    "why": other.word(),
                    "ended": ended,
                }));
            }
            Err(e) => {
                eprintln!("renewing the claim for {doc_id} failed: {e:#}");
                report.failed.push(serde_json::json!({
                    "doc_id": doc_id,
                    "message_sha256": message_sha256,
                }));
            }
        }
    }
    report
}

/// What `dead_letter` did.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DeadLettered {
    /// A dead letter went to `ocr-deadletter` and the message was deleted.
    Done,
    /// The claim was ended already: nothing to do.
    Already,
    /// The dead letter went, but the message had come back to its queue (the lease ran out):
    /// it is there twice now, and an operator decides which stays.
    LeaseLost,
}

impl DeadLettered {
    /// As `claim dead-letter` prints it.
    pub fn word(self) -> &'static str {
        match self {
            DeadLettered::Done => "dead_lettered",
            DeadLettered::Already => "already ended",
            DeadLettered::LeaseLost => "lease_lost",
        }
    }
}

/// The dead letter's `error` for a claimed page whose JP2 LoC holds cut short (#1457): the
/// bytes match LoC's checksums, so neither OCR nor fetching it again can help. The page keeps
/// LoC's text.
pub const SOURCE_TRUNCATED: &str =
    "source_truncated: LoC's JP2 is cut short at its source; not OCRed (#1457)";

/// A page whose BOINC workunit failed for good (#1154): put its message on `ocr-deadletter`
/// as a v2 `permanent` dead letter, then delete it with the claim's pop receipt, so the page
/// is not taken again. A release would not do: the copy is the same job, with the same
/// workunit name, which BOINC already has. The dead letter goes first, so a failed delete
/// leaves the page on both queues rather than on neither. A receipt ([`dead_letter_receipt_path`])
/// says that it went, so a retry after a failed delete only deletes.
pub async fn dead_letter(
    handoff: &dyn ObjectStore,
    queue: &dyn Queue,
    doc_id: &str,
    error: &str,
    failed: Option<&OcrMessage>,
) -> anyhow::Result<DeadLettered> {
    dead_letter_claim(handoff, queue, doc_id, error, |claim| {
        // The claim must be the failed job's message: a page claimed again after a failure
        // has a newer claim, which this must not take off its queue.
        if let Some(m) = failed {
            let c = claim.message()?;
            ensure!(
                c.page == m.page
                    && c.batch == m.batch
                    && c.reason == m.reason
                    && c.language == m.language
                    && c.queued_at == m.queued_at,
                "the claim for {doc_id} is not the failed job's message"
            );
        }
        Ok(())
    })
    .await
}

/// A claimed page whose JP2 LoC holds cut short (#1457), as [`dead_letter`] with the
/// [`SOURCE_TRUNCATED`] error. The claim must still be the message the controller claimed,
/// named by the sha256 of its text as `claim pull`'s summary gives it: a retry after the page
/// was claimed again must not take the newer message off its queue.
pub async fn dead_letter_source_truncated(
    handoff: &dyn ObjectStore,
    queue: &dyn Queue,
    doc_id: &str,
    message_sha256: &str,
) -> anyhow::Result<DeadLettered> {
    dead_letter_claim(handoff, queue, doc_id, SOURCE_TRUNCATED, |claim| {
        let claimed = usnm_ocr_contract::boinc::sha256(claim.text.as_bytes());
        ensure!(
            claimed == message_sha256,
            "the claim for {doc_id} is message {claimed}, not {message_sha256}; it was claimed again"
        );
        Ok(())
    })
    .await
}

/// How far a claim's dead letter got, kept with the letter in its receipt.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
enum LetterState {
    /// Written before the send. Found by a later try, it means the letter may have gone.
    Sending,
    /// The queue answered the send with an error, so a later try sends it.
    Failed,
    /// It went, so a later try only deletes the message.
    Sent,
}

#[derive(Debug, Serialize, Deserialize)]
struct LetterReceipt {
    state: LetterState,
    letter: serde_json::Value,
}

/// The receipt of a claim's dead letter, written before the letter is sent. Named by the sha256
/// of the message's queue, id and text, so the same message claimed again finds it and a page
/// queued again does not.
fn dead_letter_receipt_path(claim: &Claim) -> String {
    let message = format!("{}\n{}\n{}", claim.queue, claim.message_id, claim.text);
    format!(
        "claims/dead-letter-sent/{}.json",
        usnm_ocr_contract::boinc::sha256(message.as_bytes())
    )
}

/// Send a dead letter unless its receipt at `path` says that it went. The receipt says `sending`
/// before the send, so a step that dies in between can't send a second copy: the next try stops,
/// and an operator looks whether the letter is there. The inner error is a letter that went
/// without its receipt saying so. `what` names the page or job in errors.
pub(crate) async fn send_dead_letter(
    handoff: &dyn ObjectStore,
    queue: &dyn Queue,
    path: &str,
    letter: &DeadLetter,
    what: &str,
) -> anyhow::Result<anyhow::Result<()>> {
    const JSON: &str = "application/json";
    let body = |state| -> anyhow::Result<Vec<u8>> {
        let letter = serde_json::to_value(letter)?;
        Ok(serde_json::to_vec_pretty(&LetterReceipt { state, letter })?)
    };
    let sending = body(LetterState::Sending)?;
    let earlier = match handoff.get(path).await? {
        Some(bytes) => {
            let receipt: LetterReceipt = serde_json::from_slice(&bytes)
                .with_context(|| format!("the dead-letter receipt {path} for {what}"))?;
            Some(receipt.state)
        }
        None => None,
    };
    let ours = match earlier {
        Some(LetterState::Sent) => return Ok(Ok(())),
        Some(LetterState::Sending) => false,
        Some(LetterState::Failed) => {
            handoff.put(path, sending, JSON).await?;
            true
        }
        None => handoff.put_new(path, sending, JSON).await?,
    };
    ensure!(
        ours,
        "the dead letter for {what} may have been sent already: {path} says `sending`; look for \
         it, then set the state to `sent` or `failed`"
    );
    if let Err(e) = queue.send(DEADLETTER, &letter.encode()).await {
        if let Err(receipt) = handoff.put(path, body(LetterState::Failed)?, JSON).await {
            bail!("{e}; that it was not sent was not recorded: {receipt}");
        }
        return Err(e);
    }
    let sent = body(LetterState::Sent)?;
    Ok(handoff.put(path, sent, JSON).await.map_err(Into::into))
}

/// The receipt of a retry job's dead letter, which has no claim. It lies with the claims' receipts
/// because the archive moves `dispatch/jobs/<id>/`.
pub(crate) fn retry_dead_letter_receipt_path(job_id: &str) -> String {
    format!(
        "claims/dead-letter-sent/{}.json",
        usnm_ocr_contract::boinc::sha256(format!("retry\n{job_id}").as_bytes())
    )
}

async fn dead_letter_claim(
    handoff: &dyn ObjectStore,
    queue: &dyn Queue,
    doc_id: &str,
    error: &str,
    check: impl FnOnce(&Claim) -> anyhow::Result<()>,
) -> anyhow::Result<DeadLettered> {
    let Some(mut claim) = load(handoff, doc_id).await? else {
        bail!("no claim for {doc_id}");
    };
    check(&claim)?;
    match claim.ended.as_deref() {
        Some("dead_lettered") => return Ok(DeadLettered::Already),
        // The dead letter went but its message had come back: still the operator's to settle.
        Some("dead_letter_lease_lost") => return Ok(DeadLettered::LeaseLost),
        // Released or lost: the message isn't held, so it can't be taken off its queue here.
        Some(other) => {
            bail!("the claim for {doc_id} ended {other}; its message isn't held to dead-letter")
        }
        None => {}
    }
    let msg = claim.message()?;
    let letter = DeadLetter::new(
        &claim.queue,
        &claim.message_id,
        Some(&msg),
        Cause::Permanent,
        None,
        None,
        error,
        claim.dequeue_count,
        "usnm-boinc",
    );
    letter
        .validate()
        .map_err(|e| anyhow::anyhow!("{e} for {doc_id}"))?;
    // A retry whose first try sent the letter and could not delete the message must not send it
    // again: `ocr-sync` would record each copy as an outcome of its own.
    let receipt = dead_letter_receipt_path(&claim);
    let recorded = send_dead_letter(handoff, queue, &receipt, &letter, doc_id).await?;
    let done = match queue.delete(&claim.received()).await {
        Ok(()) => DeadLettered::Done,
        Err(e) if e.downcast_ref::<LeaseLost>().is_some() => DeadLettered::LeaseLost,
        // With the message gone the receipt has no more use. Still held, it needs one.
        Err(e) => match recorded {
            Ok(()) => return Err(e),
            Err(receipt) => {
                bail!("{e}; its dead letter went, but that was not recorded: {receipt}")
            }
        },
    };
    claim.ended = Some(
        match done {
            DeadLettered::LeaseLost => "dead_letter_lease_lost",
            _ => "dead_lettered",
        }
        .into(),
    );
    save(handoff, doc_id, &claim).await?;
    Ok(done)
}

/// What [`dead_letter_superseding`] found, and what it did once confirmed.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Superseding {
    pub doc_id: String,
    /// The newer claim's queue, message id and ledger attempt.
    pub queue: String,
    pub message_id: String,
    pub attempt: u32,
    /// The newer message's `queued_at`.
    pub queued_at: String,
    /// The sha256 of the newer claim's queue text, as `claim pull`'s summary and the
    /// controller's state name it: the operator's confirmation must give it.
    pub message_sha256: String,
    /// `None` for a dry run: nothing was sent or deleted.
    pub done: Option<DeadLettered>,
}

/// The receipt of a superseding dead letter, at
/// `dispatch/jobs/<failed job>/superseding/<message digest>.json`, the digest being the
/// sha256 of the message's JSON as the ledger records its dead letter; `.sent` beside it holds
/// the sha256 of the dead letter's text once it went.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct SupersedingReceipt {
    v: u32,
    failed_job: String,
    doc_id: String,
    message_sha256: String,
    letter: DeadLetter,
}

/// A page whose job was dead-lettered and whose newer message was claimed again (#1417): the
/// enqueuer queued the next attempt with a new `queued_at`, `claim pull` overwrote the old
/// claim with it, and the controller stops on a page claimed twice. [`dead_letter`] refuses
/// the newer claim, as it should for the controller's own step. This is the operator's: it
/// dead-letters the newer claim as `permanent`, naming the failed job, then deletes its
/// message, so the page isn't claimed again and the controller's tick goes on.
///
/// It checks that the claim is the failed job's page (page, batch and language), newer than
/// the failed job's message, still live, and the page's outstanding ledger row; and that the
/// ledger's latest outcome for the page is the failed job's own `permanent` dead letter, or
/// the one this sent for an attempt queued after it. With
/// no `confirm` it changes nothing (a dry run). `confirm` must be the newer claim's
/// `message_sha256`. The dead letter is written as a receipt first and sent once, so a rerun
/// neither sends it twice nor takes another message off its queue.
pub async fn dead_letter_superseding(
    handoff: &dyn ObjectStore,
    queue: &dyn Queue,
    failed: &crate::Record,
    ledger: &Ledger,
    confirm: Option<&str>,
) -> anyhow::Result<Superseding> {
    let Newer {
        doc_id,
        mut claim,
        message: new,
        message_sha256,
    } = newer_claim(handoff, failed, confirm).await?;
    let id = &failed.job.id;
    let mut report = Superseding {
        doc_id: doc_id.clone(),
        queue: claim.queue.clone(),
        message_id: claim.message_id.clone(),
        attempt: claim.ledger.attempt,
        queued_at: new.queued_at.clone(),
        message_sha256: message_sha256.clone(),
        done: None,
    };
    let new_digest = message_digest(&new)?;
    let path = superseding_path(id, &new_digest);
    let sent = format!("{path}.sent");
    let was_sent = handoff.get(&sent).await?;
    match claim.ended.as_deref() {
        None => {}
        Some(ended @ ("dead_lettered" | "dead_letter_lease_lost")) if was_sent.is_some() => {
            report.done = Some(if ended == "dead_lettered" {
                DeadLettered::Already
            } else {
                DeadLettered::LeaseLost
            });
            return Ok(report);
        }
        Some(other) => {
            bail!("the claim for {doc_id} ended {other}; its message isn't held to dead-letter")
        }
    }
    // Once its dead letter went, the ledger may have settled the newer message too; only the
    // delete is left, and the receipt holds what was checked.
    let mut drained = false;
    if was_sent.is_none() {
        let settled = permanent_dead_letter(ledger, &doc_id);
        // The dead letter went but its marker wasn't written, and `ocr-sync` has drained it:
        // the ledger names this message, and its receipt is there.
        drained = settled == Some(new_digest.as_str()) && handoff.exists(&path).await?;
        if !drained {
            ensure!(
                !handoff
                    .exists(&deadline_retry_path(id, &message_sha256))
                    .await?,
                "an operator retries {doc_id}'s newer message with another deadline; it isn't dead-lettered too"
            );
            ensure_superseded(handoff, failed, &claim, ledger, settled).await?;
        }
    }
    if confirm.is_none() {
        return Ok(report);
    }
    let error = format!(
        "superseded failed BOINC job {}: {}",
        &id[..12],
        failed
            .error
            .as_deref()
            .unwrap_or("BOINC workunit failed for good")
    );
    let receipt = SupersedingReceipt {
        v: 1,
        failed_job: id.clone(),
        doc_id: doc_id.clone(),
        message_sha256: message_sha256.clone(),
        letter: DeadLetter::new(
            &claim.queue,
            &claim.message_id,
            Some(&new),
            Cause::Permanent,
            None,
            None,
            &error,
            claim.dequeue_count,
            "usnm-boinc",
        ),
    };
    receipt
        .letter
        .validate()
        .map_err(|e| anyhow::anyhow!("{e} for {doc_id}"))?;
    let letter = if handoff
        .put_new(
            &path,
            serde_json::to_vec_pretty(&receipt)?,
            "application/json",
        )
        .await?
    {
        receipt.letter
    } else {
        let saved: SupersedingReceipt = serde_json::from_slice(
            &handoff
                .get(&path)
                .await?
                .context("superseding receipt vanished")?,
        )?;
        ensure!(
            saved.v == receipt.v
                && saved.failed_job == receipt.failed_job
                && saved.doc_id == receipt.doc_id
                && saved.message_sha256 == receipt.message_sha256
                && saved.letter.message == receipt.letter.message,
            "{path} names another message"
        );
        saved.letter
    };
    let text = letter.encode();
    let digest = usnm_ocr_contract::boinc::sha256(text.as_bytes()).into_bytes();
    if let Some(receipt) = was_sent {
        ensure!(receipt == digest, "{sent} changed");
    } else {
        if !drained {
            queue.send(DEADLETTER, &text).await?;
        }
        if !handoff.put_new(&sent, digest.clone(), "text/plain").await? {
            ensure!(
                handoff.get(&sent).await?.as_ref() == Some(&digest),
                "{sent} differs"
            );
        }
    }
    let done = match queue.delete(&claim.received()).await {
        Ok(()) => DeadLettered::Done,
        Err(e) if e.downcast_ref::<LeaseLost>().is_some() => DeadLettered::LeaseLost,
        Err(e) => return Err(e),
    };
    claim.ended = Some(
        match done {
            DeadLettered::LeaseLost => "dead_letter_lease_lost",
            _ => "dead_lettered",
        }
        .into(),
    );
    save(handoff, &doc_id, &claim).await?;
    report.done = Some(done);
    Ok(report)
}

/// A dead-lettered job's page claimed again with a newer message (#1417), as both operator paths
/// for it find it.
struct Newer {
    doc_id: String,
    claim: Claim,
    message: OcrMessage,
    /// The sha256 of the claim's queue text, as `claim pull`'s summary and the controller's
    /// state name it.
    message_sha256: String,
}

/// The claim for `failed`'s page, checked to be that page (page, batch and language) with a
/// later `queued_at`; `failed` must be a failed queue-fed job, and `confirm`, when given, the
/// claim's message sha256.
async fn newer_claim(
    handoff: &dyn ObjectStore,
    failed: &crate::Record,
    confirm: Option<&str>,
) -> anyhow::Result<Newer> {
    failed.job.validate()?;
    crate::retry::validate(failed)?;
    let id = &failed.job.id;
    ensure!(
        failed.stage == crate::Stage::Failed && failed.ledger.is_some() && failed.retry.is_none(),
        "job {id} is not a failed queue-fed job"
    );
    let old = &failed.job.message;
    let doc_id = old.key()?.doc_id();
    let Some(claim) = load(handoff, &doc_id).await? else {
        bail!("no claim for {doc_id}");
    };
    let new = claim.message()?;
    ensure!(
        new.page == old.page && new.batch == old.batch && new.language == old.language,
        "the claim for {doc_id} is not job {id}'s page"
    );
    let at = |m: &OcrMessage| chrono::DateTime::parse_from_rfc3339(&m.queued_at);
    ensure!(
        at(&new)? > at(old)?,
        "the claim for {doc_id} doesn't supersede job {id}: it is that job's message or an older one"
    );
    let message_sha256 = usnm_ocr_contract::boinc::sha256(claim.text.as_bytes());
    if let Some(confirm) = confirm {
        ensure!(
            confirm == message_sha256,
            "the confirmation names message {confirm}, but the claim for {doc_id} is {message_sha256}"
        );
    }
    Ok(Newer {
        doc_id,
        claim,
        message: new,
        message_sha256,
    })
}

/// The sha256 of a message's JSON, as the ledger records its dead letter.
fn message_digest(m: &OcrMessage) -> anyhow::Result<String> {
    Ok(usnm_ocr_contract::boinc::sha256(&serde_json::to_vec(m)?))
}

/// A superseding dead letter's receipt. It is named by the message's digest as the ledger
/// records its dead letter, so a later attempt can find the one sent for the attempt before it.
fn superseding_path(failed_job: &str, digest: &str) -> String {
    format!("dispatch/jobs/{failed_job}/superseding/{digest}.json")
}

/// The message digest of the page's latest ledger outcome, when that is a `permanent` dead
/// letter.
fn permanent_dead_letter<'a>(ledger: &'a Ledger, doc_id: &str) -> Option<&'a str> {
    ledger
        .outcomes
        .get(doc_id)
        .filter(|o| {
            o.outcome == usnm_ocr_local::ledger::DEAD_LETTERED
                && o.cause.as_deref() == Some("permanent")
        })
        .and_then(|o| o.message_sha256.as_deref())
}

/// That the newer claim is all that's left of `failed`'s page: the ledger's latest outcome
/// (`settled`) is the failed job's own `permanent` dead letter, or one
/// [`dead_letter_superseding`] sent for an attempt queued after it, so each later attempt can be
/// settled the same way; and the claim is the page's outstanding ledger row.
async fn ensure_superseded(
    handoff: &dyn ObjectStore,
    failed: &crate::Record,
    claim: &Claim,
    ledger: &Ledger,
    settled: Option<&str>,
) -> anyhow::Result<()> {
    let id = &failed.job.id;
    let doc_id = failed.job.message.key()?.doc_id();
    let ours = match settled {
        Some(s) if s == message_digest(&failed.job.message)? => true,
        Some(s) if usnm_ocr_contract::boinc::is_sha256(s) => {
            handoff
                .exists(&format!("{}.sent", superseding_path(id, s)))
                .await?
        }
        _ => false,
    };
    ensure!(
        ours,
        "job {id} is not dead-lettered: the ledger's latest outcome for {doc_id} isn't its permanent dead letter or one this sent for a later attempt"
    );
    ensure!(
        ledger
            .outstanding(&doc_id)
            .is_some_and(|row| LedgerRow::from_queued(row) == claim.ledger),
        "the claim for {doc_id} isn't the page's outstanding ledger row; leave it to `claim pull`"
    );
    Ok(())
}

/// The version of a [`DeadlineRetry`].
pub const DEADLINE_RETRY_VERSION: u32 = 1;
/// The longest page deadline a job may have (`Job::validate`).
pub const MAX_TIMEOUT_SECS: u32 = 3600;

/// An operator's deliberate retry of a dead-lettered job's page with another page deadline
/// (#1417). It is written at `dispatch/jobs/<failed job>/deadline-retry/<message_sha256>.json`
/// for the page's newer claim. `export --deadline-retry <failed job>` then builds that claim's
/// job with this deadline in place of the one the plan journaled for the page: a new job and
/// workunit, since the deadline is part of the job's identity. The controller takes the newer
/// claim for the page only with this record.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DeadlineRetry {
    pub v: u32,
    pub failed_job: String,
    pub doc_id: String,
    /// The sha256 of the newer claim's queue text.
    pub message_sha256: String,
    /// The newer message's `queued_at`: the controller finds the new job by it.
    pub queued_at: String,
    /// The new job's `engine.timeout_secs`.
    pub timeout_secs: u32,
}

/// Where the deadline retry of `failed_job`'s page, for the newer message `message_sha256`, is.
pub fn deadline_retry_path(failed_job: &str, message_sha256: &str) -> String {
    format!("dispatch/jobs/{failed_job}/deadline-retry/{message_sha256}.json")
}

impl DeadlineRetry {
    /// That this is the retry of `failed`'s page for `claim`, with a deadline a job may have
    /// other than the failed job's.
    pub fn check(&self, failed: &crate::Record, claim: &Claim) -> anyhow::Result<()> {
        let doc_id = failed.job.message.key()?.doc_id();
        ensure!(
            self.v == DEADLINE_RETRY_VERSION
                && self.failed_job == failed.job.id
                && self.doc_id == doc_id
                && self.message_sha256 == usnm_ocr_contract::boinc::sha256(claim.text.as_bytes())
                && self.queued_at == claim.message()?.queued_at
                && (1..=MAX_TIMEOUT_SECS).contains(&self.timeout_secs)
                && self.timeout_secs != failed.job.engine.timeout_secs,
            "the deadline retry of job {} isn't for the claim for {doc_id}",
            failed.job.id
        );
        Ok(())
    }
}

/// What [`deadline_retry`] found and did.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DeadlineRetried {
    pub doc_id: String,
    /// The newer claim's queue, message id and ledger attempt.
    pub queue: String,
    pub message_id: String,
    pub attempt: u32,
    /// The newer message's `queued_at`.
    pub queued_at: String,
    /// The sha256 of the newer claim's queue text: the operator's confirmation must give it.
    pub message_sha256: String,
    /// The failed job's page deadline and why it failed (its error mask, #1159).
    pub failed_timeout_secs: u32,
    pub failed_error: Option<String>,
    pub timeout_secs: u32,
    /// `None` for a dry run: nothing was written. `Some(false)`: it was recorded already.
    pub recorded: Option<bool>,
}

/// A page whose job was dead-lettered and whose newer message was claimed again (#1417), retried
/// deliberately with another page deadline, up to [`MAX_TIMEOUT_SECS`]: the operator's other
/// choice beside [`dead_letter_superseding`]. A job that ran out of time on every host would
/// only run out again with the same deadline, and would be the same job and workunit.
///
/// It checks what [`dead_letter_superseding`] does: the claim is the failed job's page, newer,
/// live and the page's outstanding ledger row, and the failed job is the page's latest dead
/// letter. Then it writes a [`DeadlineRetry`] for the claim's message, once; it changes nothing
/// else, neither the queue nor the claim. With no `confirm` it changes nothing (a dry run);
/// `confirm` must be the claim's `message_sha256`. A rerun finds the same record and changes
/// nothing; one with another deadline is refused. So is a deadline that would build one of the
/// page's earlier jobs again, whose journal the hand-off container holds.
pub async fn deadline_retry(
    handoff: &dyn ObjectStore,
    failed: &crate::Record,
    ledger: &Ledger,
    timeout_secs: u32,
    confirm: Option<&str>,
) -> anyhow::Result<DeadlineRetried> {
    let Newer {
        doc_id,
        claim,
        message,
        message_sha256,
    } = newer_claim(handoff, failed, confirm).await?;
    let id = &failed.job.id;
    ensure!(
        (1..=MAX_TIMEOUT_SECS).contains(&timeout_secs),
        "a page deadline is 1 to {MAX_TIMEOUT_SECS} seconds"
    );
    ensure!(
        timeout_secs != failed.job.engine.timeout_secs,
        "job {id} ran with a {timeout_secs} s deadline already; the same deadline would be the same job and workunit"
    );
    let record = DeadlineRetry {
        v: DEADLINE_RETRY_VERSION,
        failed_job: id.clone(),
        doc_id: doc_id.clone(),
        message_sha256: message_sha256.clone(),
        queued_at: message.queued_at.clone(),
        timeout_secs,
    };
    record.check(failed, &claim)?;
    let mut report = DeadlineRetried {
        doc_id: doc_id.clone(),
        queue: claim.queue.clone(),
        message_id: claim.message_id.clone(),
        attempt: claim.ledger.attempt,
        queued_at: message.queued_at.clone(),
        message_sha256: message_sha256.clone(),
        failed_timeout_secs: failed.job.engine.timeout_secs,
        failed_error: failed.error.clone(),
        timeout_secs,
        recorded: None,
    };
    let path = deadline_retry_path(id, &message_sha256);
    let same = |bytes: &[u8]| -> anyhow::Result<()> {
        let saved: DeadlineRetry = serde_json::from_slice(bytes)?;
        ensure!(
            saved == record,
            "{path} retries {doc_id} with a {} s deadline already",
            saved.timeout_secs
        );
        Ok(())
    };
    if let Some(saved) = handoff.get(&path).await? {
        same(&saved)?;
        report.recorded = Some(false);
        return Ok(report);
    }
    ensure!(
        claim.ended.is_none(),
        "the claim for {doc_id} ended {}; its message isn't held to retry",
        claim.ended.as_deref().unwrap_or_default()
    );
    ensure!(
        !handoff
            .exists(&superseding_path(id, &message_digest(&message)?))
            .await?,
        "{doc_id}'s newer message is being dead-lettered as superseding job {id}; it isn't retried too"
    );
    ensure_superseded(
        handoff,
        failed,
        &claim,
        ledger,
        permanent_dead_letter(ledger, &doc_id),
    )
    .await?;
    // A job's identity holds its deadline but not its message's `queued_at`: a deadline one of
    // the page's earlier jobs ran with (600 → 3600 → 600) would build that job again, which
    // `export` keeps, not one for this message.
    let mut retried = failed.job.clone();
    retried.message = message.clone();
    retried.batch_version = claim.ledger.batch_version;
    retried.engine.timeout_secs = timeout_secs;
    let again = retried.identity()?;
    ensure!(
        !handoff
            .exists(&format!("dispatch/jobs/{again}/record.json"))
            .await?,
        "a {timeout_secs} s page deadline builds job {again} for {doc_id}, which the plan journaled for an earlier message; choose another deadline"
    );
    if confirm.is_none() {
        return Ok(report);
    }
    let bytes = serde_json::to_vec_pretty(&record)?;
    if !handoff.put_new(&path, bytes, "application/json").await? {
        same(
            &handoff
                .get(&path)
                .await?
                .context("deadline retry record vanished")?,
        )?;
        report.recorded = Some(false);
        return Ok(report);
    }
    report.recorded = Some(true);
    Ok(report)
}

/// The version of a [`Retired`] receipt.
pub const RETIRED_VERSION: u32 = 1;

/// Where the receipt that retires the claim of `job`'s page, for its message
/// `message_sha256`, is.
pub fn retired_path(job: &str, message_sha256: &str) -> String {
    format!("claims/retired/{job}/{message_sha256}.json")
}

/// A settled claim retired (stale-claim design, 13 Dec 2026): the plan's journal for the page
/// is published, and the ledger shows the page imported after the claim's message was queued.
/// The claim's work is done; a newer message for the page is new work, not a second attempt.
/// Written at [`retired_path`]; the controller takes a newer claim for the page only with it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Retired {
    pub v: u32,
    pub doc_id: String,
    pub job: String,
    /// The sha256 of the retired claim's queue text, as the controller holds it.
    pub message_sha256: String,
    /// The retired job's ledger row's `queued_at`.
    pub queued_at: String,
    /// The ledger's import of the page after it, and where the import came from.
    pub imported_at: String,
    pub import_source: String,
}

/// Why the claim of `record`'s page can't be retired, or the receipt that retires it. It checks
/// only what the journal and the ledger say: the job is the page's, it is published and
/// queue-fed, and the page's latest ledger outcome is an import after the job's message was
/// queued. A page queued again since then must have been queued after that import, so the
/// newer message is new work and not a second attempt at the old one.
pub fn retirable(
    record: &crate::Record,
    ledger: &Ledger,
    doc_id: &str,
    message_sha256: &str,
) -> anyhow::Result<Retired> {
    let job = &record.job.id;
    ensure!(
        record.job.message.key()?.doc_id() == doc_id,
        "job {job} is not {doc_id}'s"
    );
    ensure!(
        record.stage == crate::Stage::Published,
        "job {job} is not published"
    );
    let row = record
        .ledger
        .as_ref()
        .with_context(|| format!("job {job} has no ledger row: it is not queue-fed"))?;
    let queued_at = chrono::DateTime::parse_from_rfc3339(&row.queued_at)?.with_timezone(&Utc);
    let outcome = ledger
        .outcomes
        .get(doc_id)
        .with_context(|| format!("the ledger has no outcome for {doc_id}"))?;
    ensure!(
        outcome.outcome == usnm_ocr_local::ledger::IMPORTED && outcome.at > queued_at,
        "the ledger's latest outcome for {doc_id} is not an import after job {job}'s message"
    );
    if let Some(latest) = ledger.queued.get(doc_id) {
        ensure!(
            latest.queued_at <= queued_at || latest.queued_at > outcome.at,
            "{doc_id} was queued again before its import: the newer message may be another attempt"
        );
    }
    Ok(Retired {
        v: RETIRED_VERSION,
        doc_id: doc_id.to_owned(),
        job: job.clone(),
        message_sha256: message_sha256.to_owned(),
        queued_at: row.queued_at.clone(),
        imported_at: outcome.at.to_rfc3339_opts(SecondsFormat::Micros, true),
        import_source: outcome.source.clone(),
    })
}

/// What [`retire_settled`] did with one claim.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum RetiredDone {
    /// A dry run: it could be retired; nothing was written.
    Retirable,
    /// Its receipt was written.
    Retired,
    /// Its receipt was there already, the same.
    Already,
}

impl RetiredDone {
    pub fn word(self) -> &'static str {
        match self {
            Self::Retirable => "retirable",
            Self::Retired => "retired",
            Self::Already => "already_retired",
        }
    }
}

/// Retire the settled claim of `job`'s page `doc_id`, held for the message `message_sha256`:
/// check it with [`retirable`] and, with `confirm`, write its [`Retired`] receipt once. It never
/// touches the queue, the claim file or a newer message: the newer message is the feeder's work.
/// A rerun finds the same receipt and changes nothing; a different one there is refused.
pub async fn retire_settled(
    handoff: &dyn ObjectStore,
    ledger: &Ledger,
    doc_id: &str,
    message_sha256: &str,
    job: &str,
    confirm: bool,
) -> anyhow::Result<RetiredDone> {
    ensure!(
        job.len() == 64 && job.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')),
        "invalid job id"
    );
    ensure!(
        usnm_ocr_contract::boinc::is_sha256(message_sha256),
        "invalid message sha256"
    );
    let path = retired_path(job, message_sha256);
    if let Some(saved) = handoff.get(&path).await? {
        let saved: Retired = serde_json::from_slice(&saved)?;
        ensure!(
            saved.v == RETIRED_VERSION
                && saved.doc_id == doc_id
                && saved.job == job
                && saved.message_sha256 == message_sha256,
            "{path} is not the receipt for {doc_id}"
        );
        return Ok(RetiredDone::Already);
    }
    let bytes = handoff
        .get(&format!("dispatch/jobs/{job}/record.json"))
        .await?
        .with_context(|| format!("no journal for job {job}"))?;
    let record: crate::Record = serde_json::from_slice(&bytes)?;
    record.job.validate()?;
    ensure!(
        record.job.id == job,
        "job {job}'s journal names another job"
    );
    let receipt = retirable(&record, ledger, doc_id, message_sha256)?;
    if !confirm {
        return Ok(RetiredDone::Retirable);
    }
    if handoff
        .put_new(
            &path,
            serde_json::to_vec_pretty(&receipt)?,
            "application/json",
        )
        .await?
    {
        Ok(RetiredDone::Retired)
    } else {
        Ok(RetiredDone::Already)
    }
}

/// What [`settle_reread`] did with a re-read's claim.
#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Reread {
    /// Its `already_imported` outcome is in the ledger and its message deleted.
    Deleted,
    /// Its outcome is in the ledger, but the receipt no longer held the message (deleted, or
    /// taken again after its lease): a copy that comes back is settled by the ledger.
    LeaseLost,
}

impl Reread {
    pub fn word(&self) -> &'static str {
        match self {
            Reread::Deleted => "deleted",
            Reread::LeaseLost => "lease_lost",
        }
    }
}

/// Settle a re-read of a retired claim's page (the maintainer's decision, 13 Dec 2026): the page
/// was imported, so no job is made. The claim file must still be this claim, by its message's
/// sha256 and `claimed_at` (as [`renew`] checks), and not ended. The ledger gets an
/// [`ALREADY_IMPORTED`](usnm_ocr_local::ledger::ALREADY_IMPORTED) outcome for it first, so the
/// seeder never queues it again, then its message is deleted and the claim ended
/// `reread_settled`. The caller holds the `ocr-sync` lock and loaded `ledger` under it: the
/// message must be the page's latest reservation there. The outcome is stamped after the page's
/// latest outcome in the ledger and the message's own `queued_at`, so it supersedes both, and is written to its
/// own file, `<run>-<first 16 of the sha256>`.
#[allow(clippy::too_many_arguments)]
pub async fn settle_reread(
    handoff: &dyn ObjectStore,
    queue: &dyn Queue,
    curated: &dyn ObjectStore,
    doc_id: &str,
    message_sha256: &str,
    claimed_at: &str,
    job: &str,
    run: &str,
    ledger: &Ledger,
    held: Option<&usnm_ocr_local::boinc::Held>,
) -> anyhow::Result<Reread> {
    settle_imported(
        handoff,
        queue,
        curated,
        (doc_id, message_sha256, claimed_at, job),
        run,
        ledger,
        held,
        ("retired", "reread_settled"),
    )
    .await
}

/// Why `job`'s journal can't settle the claim of `doc_id` for good, if it can't: the journal is
/// the page's and either published, or a first attempt still `reserved` that the controller
/// found published in the history archive (an archived run, which the archive took out of the
/// hand-off, so only the reserved journal of its export again is left here). The archive is
/// on-prem and out of this step's reach: for a reserved journal the controller vouches for it,
/// and the ledger's import of the page (checked in [`settle_settled`]) is what this step proves.
pub fn settles(record: &crate::Record, doc_id: &str) -> anyhow::Result<()> {
    let job = &record.job.id;
    ensure!(
        record.job.message.key()?.doc_id() == doc_id,
        "job {job} is not {doc_id}'s"
    );
    ensure!(
        record.stage == crate::Stage::Published
            || (record.stage == crate::Stage::Reserved && record.job.retry_of.is_none()),
        "job {job} is neither published nor a first attempt the archive holds published"
    );
    Ok(())
}

/// Settle a claim whose page's work is done for good (an archived run of this plan's, or a
/// journal of another plan's: published or archived): the page's latest ledger outcome must be
/// an import (`imported`, or `already_imported`, which follows one), `job`'s journal must pass
/// [`settles`], and the claim must be this claim and the page's latest reservation, as
/// [`settle_reread`] checks. Then, as for a re-read, its `already_imported` outcome goes in the
/// ledger and its message is deleted, so the lease never lapses for another plan to claim it.
#[allow(clippy::too_many_arguments)]
pub async fn settle_settled(
    handoff: &dyn ObjectStore,
    queue: &dyn Queue,
    curated: &dyn ObjectStore,
    doc_id: &str,
    message_sha256: &str,
    claimed_at: &str,
    job: &str,
    run: &str,
    ledger: &Ledger,
    held: Option<&usnm_ocr_local::boinc::Held>,
) -> anyhow::Result<Reread> {
    ensure!(
        job.len() == 64 && job.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f')),
        "invalid job id"
    );
    let bytes = handoff
        .get(&format!("dispatch/jobs/{job}/record.json"))
        .await?
        .with_context(|| format!("no journal for job {job}"))?;
    let record: crate::Record = serde_json::from_slice(&bytes)?;
    record.job.validate()?;
    ensure!(
        record.job.id == job,
        "job {job}'s journal names another job"
    );
    settles(&record, doc_id)?;
    let outcome = ledger
        .outcomes
        .get(doc_id)
        .with_context(|| format!("the ledger has no outcome for {doc_id}"))?;
    ensure!(
        outcome.outcome == usnm_ocr_local::ledger::IMPORTED
            || outcome.outcome == usnm_ocr_local::ledger::ALREADY_IMPORTED,
        "the ledger's latest outcome for {doc_id} is not an import"
    );
    settle_imported(
        handoff,
        queue,
        curated,
        (doc_id, message_sha256, claimed_at, job),
        run,
        ledger,
        held,
        ("settled", "settled_claim"),
    )
    .await
}

/// The common end of [`settle_reread`] and [`settle_settled`]: `source` names the outcome's
/// source (`<source>:<job>`) and `ended` the claim's end.
#[allow(clippy::too_many_arguments)]
async fn settle_imported(
    handoff: &dyn ObjectStore,
    queue: &dyn Queue,
    curated: &dyn ObjectStore,
    (doc_id, message_sha256, claimed_at, job): (&str, &str, &str, &str),
    run: &str,
    ledger: &Ledger,
    held: Option<&usnm_ocr_local::boinc::Held>,
    (source, ended): (&str, &str),
) -> anyhow::Result<Reread> {
    let Some(mut claim) = load(handoff, doc_id).await? else {
        bail!("no claim for {doc_id}");
    };
    ensure!(
        usnm_ocr_contract::boinc::sha256(claim.text.as_bytes()) == message_sha256
            && claim.claimed_at == claimed_at,
        "the claim for {doc_id} is another claim"
    );
    ensure!(claim.ended.is_none(), "the claim for {doc_id} has ended");
    // After the page's latest outcome and this message's own ledger row, whatever the clock
    // says, so this outcome is the page's from now on and the row is no longer outstanding.
    let queued_at = chrono::DateTime::parse_from_rfc3339(&claim.ledger.queued_at)
        .with_context(|| format!("the claim for {doc_id} has an invalid queued_at"))?
        .with_timezone(&Utc);
    // The message must be the page's latest reservation (the caller holds the ocr-sync lock,
    // so no newer one can appear before the outcome is written).
    let reserved = ledger
        .queued
        .get(doc_id)
        .filter(|q| q.queued_at == queued_at)
        .with_context(|| {
            format!("the ledger's latest reservation for {doc_id} is not this message's")
        })?;
    // A column-cut re-read (#2122) is queued for a page read before: an older import, or
    // another plan's retired claim, does not settle it. Only an import since this message was
    // queued does.
    ensure!(
        reserved.column_cut_reread.is_none() || ledger.imported_for(reserved),
        "{doc_id}'s latest reservation is a column-cut re-read that no import since it settles"
    );
    let latest_outcome = ledger.outcomes.get(doc_id).map(|o| o.at);
    let floor = latest_outcome.map_or(queued_at, |at| at.max(queued_at));
    let now = Utc::now().max(floor + chrono::Duration::microseconds(1));
    // One outcomes file per message: a run settles many re-reads, maybe on one day.
    let run = format!("{run}-{}", &message_sha256[..16]);
    let run = run.as_str();
    // The ocr-sync lease still held, or the ledger read under it may be stale.
    if let Some(held) = held {
        held.check()?;
    }
    usnm_ocr_local::ledger::write_outcomes(
        curated,
        &[usnm_ocr_local::ledger::Outcome {
            doc_id: doc_id.to_string(),
            outcome: usnm_ocr_local::ledger::ALREADY_IMPORTED.into(),
            cause: None,
            kind: None,
            source: format!("{source}:{job}"),
            at: now,
            run: run.to_string(),
            message_sha256: Some(message_sha256.to_string()),
        }],
        now,
        run,
    )
    .await?;
    let done = match queue.delete(&claim.received()).await {
        Ok(()) => Reread::Deleted,
        Err(e) if e.downcast_ref::<LeaseLost>().is_some() => Reread::LeaseLost,
        Err(e) => return Err(e),
    };
    claim.ended = Some(ended.into());
    save(handoff, doc_id, &claim).await?;
    Ok(done)
}

/// [`retire_settled`] each of `claims` (doc id, message sha256, job), in order, for the step's
/// summary. A claim that can't be retired is listed with why and doesn't stop the rest. With
/// `confirm`, each of `rereads` (doc id, message sha256, `claimed_at`, job) whose doc's claim in
/// `claims` is retired here, under that job, is settled with [`settle_reread`].
#[allow(clippy::too_many_arguments)]
pub async fn retire_all(
    handoff: &dyn ObjectStore,
    ledger: &Ledger,
    claims: &[(&str, &str, &str)],
    confirm: bool,
    nonce: &str,
    queue: Option<&dyn Queue>,
    curated: Option<&dyn ObjectStore>,
    rereads: &[(&str, &str, &str, &str)],
    settled: &[(&str, &str, &str, &str)],
    held: Option<&usnm_ocr_local::boinc::Held>,
) -> serde_json::Value {
    let (mut done, mut refused) = (Vec::new(), Vec::new());
    let mut retired = std::collections::BTreeSet::new();
    for &(doc_id, message_sha256, job) in claims {
        let entry =
            serde_json::json!({"doc_id": doc_id, "message_sha256": message_sha256, "job": job});
        match retire_settled(handoff, ledger, doc_id, message_sha256, job, confirm).await {
            Ok(how) => {
                if confirm && how != RetiredDone::Retirable {
                    retired.insert((doc_id, job));
                }
                let mut entry = entry;
                entry["done"] = how.word().into();
                done.push(entry);
            }
            Err(e) => {
                let mut entry = entry;
                entry["why"] = format!("{e:#}")
                    .chars()
                    .take(300)
                    .collect::<String>()
                    .into();
                refused.push(entry);
            }
        }
    }
    let mut settled_rereads = Vec::new();
    for &(doc_id, message_sha256, claimed_at, job) in rereads {
        let mut entry = serde_json::json!({"doc_id": doc_id, "message_sha256": message_sha256,
                                           "claimed_at": claimed_at, "job": job});
        let result = match (queue, curated) {
            _ if !retired.contains(&(doc_id, job)) => Err(anyhow::anyhow!(
                "its page's claim isn't retired in this run"
            )),
            (Some(queue), Some(curated)) => {
                settle_reread(
                    handoff,
                    queue,
                    curated,
                    doc_id,
                    message_sha256,
                    claimed_at,
                    job,
                    nonce,
                    ledger,
                    held,
                )
                .await
            }
            _ => Err(anyhow::anyhow!("no queue to settle it on")),
        };
        match result {
            Ok(how) => entry["done"] = how.word().into(),
            Err(e) => {
                entry["why"] = format!("{e:#}")
                    .chars()
                    .take(300)
                    .collect::<String>()
                    .into()
            }
        }
        settled_rereads.push(entry);
    }
    // Claims settled for good by a journal of the page (with `confirm` only): each with
    // `done` (deleted or lease_lost) or `why` not.
    let mut settled_claims = Vec::new();
    for &(doc_id, message_sha256, claimed_at, job) in settled {
        let mut entry = serde_json::json!({"doc_id": doc_id, "message_sha256": message_sha256,
                                           "claimed_at": claimed_at, "job": job});
        let result = match (queue, curated) {
            _ if !confirm => Err(anyhow::anyhow!(
                "settled claims are settled only when confirmed"
            )),
            (Some(queue), Some(curated)) => {
                settle_settled(
                    handoff,
                    queue,
                    curated,
                    doc_id,
                    message_sha256,
                    claimed_at,
                    job,
                    nonce,
                    ledger,
                    held,
                )
                .await
            }
            _ => Err(anyhow::anyhow!("no queue to settle it on")),
        };
        match result {
            Ok(how) => entry["done"] = how.word().into(),
            Err(e) => {
                entry["why"] = format!("{e:#}")
                    .chars()
                    .take(300)
                    .collect::<String>()
                    .into()
            }
        }
        settled_claims.push(entry);
    }
    serde_json::json!({
        "schema_version": 1,
        "nonce": nonce,
        "settled_claims": settled_claims,
        "created_at": Utc::now().timestamp(),
        "confirm": confirm,
        "rereads": settled_rereads,
        "counts": {"settled": done.len(), "refused": refused.len()},
        "settled": done,
        "refused": refused,
    })
}

/// The claim file for `job`'s page in a local directory (the hand-off job
/// downloads the selected pages' claims there before `export`).
pub fn read_local(dir: &Path, doc_id: &str) -> anyhow::Result<Claim> {
    let bytes = crate::read(&dir.join(format!("{doc_id}.json")), 64 * 1024)
        .with_context(|| format!("no claim for {doc_id}"))?;
    Claim::load(&bytes)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_small_claim_still_reads_past_a_long_run_of_unusable_messages() {
        assert_eq!(receive_budget(1), MIN_RECEIVES);
        assert_eq!(receive_budget(24), MIN_RECEIVES);
        // A full step reads what it always did.
        assert_eq!(receive_budget(500), 5000);
    }

    #[test]
    fn a_claim_lives_under_claims_by_doc_id() {
        assert_eq!(
            path("sn1-1900-01-01-1_0001"),
            "claims/sn1-1900-01-01-1_0001.json"
        );
    }

    #[test]
    fn receipts_are_named_by_job_and_message_digest() {
        assert_eq!(
            superseding_path("job1", "abc"),
            "dispatch/jobs/job1/superseding/abc.json"
        );
        assert_eq!(
            deadline_retry_path("job1", "abc"),
            "dispatch/jobs/job1/deadline-retry/abc.json"
        );
        assert_eq!(retired_path("job1", "abc"), "claims/retired/job1/abc.json");
    }

    #[test]
    fn a_priority_message_that_only_waits_here_is_hidden_for_its_reason() {
        assert_eq!(
            priority_hide("untrusted_language"),
            Some(PRIORITY_UNTRUSTED_HIDE)
        );
        assert_eq!(priority_hide("no_cached_scan"), Some(PRIORITY_NO_SCAN_HIDE));
        // A fetched scan shows up within minutes; a language is not trusted for an hour.
        assert!(PRIORITY_NO_SCAN_HIDE < PRIORITY_UNTRUSTED_HIDE);
    }

    #[test]
    fn a_priority_message_skipped_for_any_other_reason_is_not_hidden() {
        for why in ["", "no_route", "UNTRUSTED_LANGUAGE", "untrusted_language "] {
            assert_eq!(priority_hide(why), None, "{why:?}");
        }
    }

    #[test]
    fn outcome_words_are_the_ones_the_summaries_print() {
        assert_eq!(DeadLettered::Done.word(), "dead_lettered");
        assert_eq!(DeadLettered::Already.word(), "already ended");
        assert_eq!(DeadLettered::LeaseLost.word(), "lease_lost");
        assert_eq!(RetiredDone::Retirable.word(), "retirable");
        assert_eq!(RetiredDone::Retired.word(), "retired");
        assert_eq!(RetiredDone::Already.word(), "already_retired");
        assert_eq!(Reread::Deleted.word(), "deleted");
        assert_eq!(Reread::LeaseLost.word(), "lease_lost");
        assert_eq!(Renewed::LeaseLost.word(), "lease_lost");
        assert_eq!(Renewed::ClaimedAgain.word(), "claimed_again");
        assert_eq!(Renewed::Ended("finished".into()).word(), "ended");
        assert_eq!(Renewed::NoClaim.word(), "no_claim");
    }
}
