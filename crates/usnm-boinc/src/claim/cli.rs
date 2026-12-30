//! The `usnm-boinc claim` command line (#296): its clap definitions and the dispatch to
//! this module's functions. `main.rs` only names the group.
use anyhow::Context;
use clap::Subcommand;
use futures::StreamExt;
use std::{path::PathBuf, sync::Arc};
use usnm_ocr_local::page_mirror;
use usnm_ocr_local::page_table::{Asked, ClaimChange};
use usnm_state::{
    docs::{DocStore, FileDocs},
    state::State,
};

/// How long `claim pull` waits for the `ocr-sync` lock. The controller's claim step holds the
/// shared hand-off lock meanwhile, and another plan's step that needs that lock alone gives up
/// after 100 s by default. The claim itself then takes about a minute (64 s at the 90th
/// percentile, docs/boinc/server/host-locking-design.md), so the wait leaves room for it. A pull
/// that gives up took nothing, and the next tick claims again.
const PULL_LOCK_WAIT: std::time::Duration = std::time::Duration::from_secs(30);

/// How long `claim retire-settled` waits for the `ocr-sync` lock. Its hand-off step holds the
/// hand-off lock alone, so every other step on the BOINC host waits with it. A run that gives up
/// changed nothing and says `sync_lock_busy` in its summary; the controller waits with no
/// hand-off lock held and asks again.
const RETIRE_LOCK_WAIT: std::time::Duration = std::time::Duration::from_secs(30);

/// The summary `claim pull` writes for the controller.
fn pull_summary(
    nonce: &str,
    report: &crate::claim::Report,
    claims: &[serde_json::Value],
    sync_lock_busy: bool,
) -> serde_json::Value {
    serde_json::json!({
        "schema_version": 1,
        "nonce": nonce,
        "created_at": chrono::Utc::now().timestamp(),
        "received": report.received,
        "released": report.released,
        "stale": report.stale,
        "held": report.held,
        "hidden": report.hidden,
        "skipped": report.skipped,
        "budget_spent": report.budget_spent,
        "sync_lock_busy": sync_lock_busy,
        "claims": claims,
    })
}

#[derive(Subcommand)]
// Parsed once per run; boxing the arguments would only add noise.
#[allow(clippy::large_enum_variant)]
pub enum ClaimCommands {
    /// Hand-off job: take usable pages off the work queues, writing one claim file each
    /// and a summary. Messages that can't be used here go back for the nodes.
    Pull {
        /// The exchange account's queue endpoint (https://<account>.queue.core.windows.net).
        #[arg(long)]
        queue_url: String,
        /// The exchange account's ocr-out, where the nodes' fetched-scans lists are.
        #[arg(long)]
        out_url: String,
        #[arg(long)]
        curated_url: String,
        #[arg(long)]
        reference_url: String,
        /// The prefetch manifest version the cohort uses (the fetched list is per version).
        #[arg(long)]
        manifest_version: String,
        /// A queue to take from; repeat for more, in order: the first fills the claims it
        /// can, the next fills the rest. Default: ocr-bulk only.
        #[arg(long = "queue", default_value = "ocr-bulk")]
        queues: Vec<String>,
        #[arg(long, default_value_t = 10)]
        max: usize,
        /// Most messages received from each queue, usable or not (default: ten times
        /// --max, and at least 5,000). Each queue has its own budget (#1057).
        #[arg(long)]
        max_receives: Option<usize>,
        /// The hand-off container: the plans' lists under `scheduler/held-pages/` name the
        /// pages whose held result is settled, and their messages are deleted, not claimed.
        #[arg(long)]
        handoff_url: Option<String>,
        /// Hours a claimed message stays hidden.
        #[arg(long, default_value_t = 96)]
        lease_hours: u64,
        /// A source language to take (`eng`); repeat for more. Pages in other languages go
        /// back for the nodes. Give the trust calibration's language, so no claimed page is
        /// held back at collect. Default: any language the worker image can read.
        #[arg(long = "language")]
        languages: Vec<String>,
        /// Where the claim files go.
        #[arg(long)]
        out: PathBuf,
        /// Where the summary goes.
        #[arg(long)]
        summary: PathBuf,
        /// Echoed in the summary, so a reader can tell this run's from an older one.
        #[arg(long)]
        nonce: String,
        #[arg(long, required_unless_present = "cosmos", conflicts_with = "cosmos")]
        state_file: Option<PathBuf>,
        #[arg(long)]
        cosmos: Option<String>,
    },
    /// Hand-off job: after `collect` published a job, delete its queue message.
    Finish {
        #[arg(long)]
        root: PathBuf,
        #[arg(long)]
        job: String,
        #[arg(long)]
        handoff_url: String,
        #[arg(long)]
        queue_url: String,
    },
    /// Hand-off job: a page whose BOINC workunit failed for good goes to `ocr-deadletter`
    /// and its message is deleted, so it isn't taken again (#1154).
    DeadLetter {
        #[arg(long)]
        handoff_url: String,
        #[arg(long)]
        queue_url: String,
        /// A failed job's id (its journal in the hand-off container's dispatch/ names the page
        /// and why it failed); repeat for more.
        #[arg(
            long = "job",
            required_unless_present_any = ["supersedes_failed_job", "source_truncated"],
            conflicts_with_all = ["supersedes_failed_job", "source_truncated"]
        )]
        jobs: Vec<String>,
        /// A claimed page whose JP2 LoC holds cut short (#1457), as `<doc id>:<message sha256>`,
        /// the sha256 being `claim pull`'s for the message claimed: never exported, so it has
        /// no job. Its dead letter says so. Repeat for more.
        #[arg(
            long = "source-truncated",
            value_name = "DOC_ID:MESSAGE_SHA256",
            conflicts_with = "supersedes_failed_job"
        )]
        source_truncated: Vec<String>,
        /// Operator only (#1417): a dead-lettered job whose page was claimed again with a newer
        /// message. That newer claim is dead-lettered, naming this job, and its message deleted.
        /// A dry run unless --confirm-message-sha256 is given.
        #[arg(long, requires = "curated_url")]
        supersedes_failed_job: Option<String>,
        /// The lake, for the ledger that must show the failed job dead-lettered and the newer
        /// claim outstanding.
        #[arg(long, requires = "supersedes_failed_job")]
        curated_url: Option<String>,
        /// The newer claim's message_sha256, as the dry run prints it: dead-letter it.
        #[arg(long, requires = "supersedes_failed_job")]
        confirm_message_sha256: Option<String>,
    },
    /// Operator only (#1417): a dead-lettered job whose page was claimed again with a newer
    /// message runs again with another page deadline. Records the retry, which the controller
    /// and `export --deadline-retry` need; the queue and the claim are left as they are. A dry
    /// run unless --confirm-message-sha256 is given.
    DeadlineRetry {
        #[arg(long)]
        handoff_url: String,
        /// The lake, for the ledger that must show the failed job dead-lettered and the newer
        /// claim outstanding.
        #[arg(long)]
        curated_url: String,
        /// The dead-lettered job (its journal in the hand-off container's dispatch/).
        #[arg(long)]
        supersedes_failed_job: String,
        /// The new job's page deadline (`engine.timeout_secs`): 1 to 3600, not the failed
        /// job's.
        #[arg(long, value_parser = clap::value_parser!(u32).range(1..=i64::from(super::MAX_TIMEOUT_SECS)))]
        timeout_secs: u32,
        /// The newer claim's message_sha256, as the dry run prints it: record the retry.
        #[arg(long)]
        confirm_message_sha256: Option<String>,
        /// The queues' location, only for the page table when `USNM_PAGE_TABLE_WRITE` is on.
        #[arg(long, env = "QUEUE_URL")]
        queue_url: Option<String>,
    },
    /// Hand-off job: extend held claims' leases to --lease-hours from now and save each claim
    /// with its new receipt (#2146), so a page a plan still holds doesn't come back to the queue
    /// for another plan. Writes a summary of the claims renewed and those no longer held.
    Renew {
        #[arg(long)]
        handoff_url: String,
        #[arg(long)]
        queue_url: String,
        /// A held claim, as `<doc id>:<message sha256>[:<claimed_at>]`: the sha256 of the message
        /// claimed and, when known, the claim's `claimed_at`, as `claim pull`'s summary gives
        /// them. A claim file that is another claim is left alone. Repeat for more, up to 500.
        #[arg(
            long = "claim",
            value_name = "DOC_ID:MESSAGE_SHA256[:CLAIMED_AT]",
            required = true
        )]
        claims: Vec<String>,
        /// Hours each message stays hidden from now.
        #[arg(long, value_parser = clap::value_parser!(u64).range(1..=168))]
        lease_hours: u64,
        /// Where the summary goes.
        #[arg(long)]
        summary: PathBuf,
        /// Echoed in the summary, so a reader can tell this run's from an older one.
        #[arg(long)]
        nonce: String,
    },
    /// Hand-off job: retire settled claims (stale-claim design, 13 Dec 2026): a claim whose
    /// job is published and whose page the ledger shows imported after the claim's message was
    /// queued. Without --confirm it is a dry run and writes nothing but the summary; with it,
    /// each such claim gets a receipt under `claims/retired/`. It never touches the queue.
    RetireSettled {
        #[arg(long)]
        handoff_url: String,
        /// The lake, for the ledger.
        #[arg(long)]
        curated_url: String,
        /// A settled claim, as `<doc id>:<message sha256>:<job id>`. Repeat, up to 100.
        #[arg(
            long = "claim",
            value_name = "DOC_ID:MESSAGE_SHA256:JOB",
            required_unless_present = "settled"
        )]
        claims: Vec<String>,
        /// Write the receipts.
        #[arg(long)]
        confirm: bool,
        /// A re-read of a retired claim's page to settle (with --confirm only), as
        /// `<doc id>:<message sha256>:<claimed_at>:<job id>`: its `already_imported` outcome goes
        /// in the ledger and its message is deleted. Repeat, up to 100.
        #[arg(long = "reread", value_name = "DOC_ID:MESSAGE_SHA256:CLAIMED_AT:JOB")]
        rereads: Vec<String>,
        /// A claim settled for good by a journal of its page (with --confirm only), as
        /// `<doc id>:<message sha256>:<claimed_at>:<job id>`: the job is published, or a first
        /// attempt the controller found published in the history archive, and the ledger's
        /// latest outcome for the page is an import. Its `already_imported` outcome goes in the
        /// ledger and its message is deleted. Repeat, up to 100.
        #[arg(long = "settled", value_name = "DOC_ID:MESSAGE_SHA256:CLAIMED_AT:JOB")]
        settled: Vec<String>,
        /// The queue, to delete the re-reads' and settled claims' messages; required with
        /// --reread or --settled.
        #[arg(long)]
        queue_url: Option<String>,
        /// Where the summary goes.
        #[arg(long)]
        summary: PathBuf,
        /// Echoed in the summary, so a reader can tell this run's from an older one.
        #[arg(long)]
        nonce: String,
        /// The state store holding the ocr-sync lock, taken while re-reads are settled;
        /// one of the two is required with --reread.
        #[arg(long, conflicts_with = "cosmos")]
        state_file: Option<PathBuf>,
        #[arg(long)]
        cosmos: Option<String>,
    },
    /// Hand-off job: give claimed pages back to the queue, for the nodes.
    Release {
        #[arg(long)]
        handoff_url: String,
        #[arg(long)]
        queue_url: String,
        /// A doc id (`sn83045462_1890-05-03_ed-1_seq-7`), whichever claim of the page the
        /// container holds; repeat for more.
        #[arg(long = "doc-id", required_unless_present = "claims")]
        doc_ids: Vec<String>,
        /// A held claim, as `claim renew --claim` takes it. A claim file that is another claim
        /// is left alone (#2667). Repeat for more.
        #[arg(long = "claim", value_name = "DOC_ID:MESSAGE_SHA256[:CLAIMED_AT]")]
        claims: Vec<String>,
    },
}

/// The longest a step waits to read again, for the page table, the claims it ended.
const CLAIM_FILES_WAIT: std::time::Duration = std::time::Duration::from_secs(5);
/// How many of them it reads at once.
const CLAIM_FILE_READS: usize = 16;

/// What a claim command changed, for the page table.
#[derive(Default)]
struct Touched {
    /// The text and `claimed_at` of the messages it claimed.
    claimed: Vec<(String, String)>,
    /// The pages whose claims it tried to end; the claim file says how each one ended.
    ended: Vec<String>,
    deadline: Option<Asked>,
}

/// How the page table takes a claim's end. A claim that is still held, ran out or finished
/// changes no row here: the ledger decides those.
fn ended_as(ended: Option<&str>) -> Option<ClaimChange> {
    match ended? {
        "released" => Some(ClaimChange::Released),
        "dead_lettered" | "dead_letter_lease_lost" => Some(ClaimChange::DeadLettered),
        _ => None,
    }
}

/// How the claim file of a page says its claim ended.
async fn ended(
    handoff: &dyn usnm_store::ObjectStore,
    doc_id: &str,
) -> Option<(ClaimChange, Asked)> {
    match super::load(handoff, doc_id).await {
        Ok(claim) => {
            let claim = claim?;
            let change = ended_as(claim.ended.as_deref())?;
            Some((change, Asked::claimed(&claim.text, &claim.claimed_at)?))
        }
        Err(e) => {
            eprintln!("page table: the claim for {doc_id} can't be read: {e:#}");
            None
        }
    }
}

/// The table changes for what a command did, from the claim files it left. Files not read
/// within `wait` are left out.
async fn table_changes(
    handoff: Option<&dyn usnm_store::ObjectStore>,
    touched: Touched,
    wait: std::time::Duration,
) -> Vec<(ClaimChange, Vec<Asked>)> {
    let claimed = touched
        .claimed
        .iter()
        .filter_map(|(text, at)| Asked::claimed(text, at));
    let mut changes = vec![(ClaimChange::Claimed, claimed.collect::<Vec<_>>())];
    let (mut released, mut dead) = (Vec::new(), Vec::new());
    if let Some(handoff) = handoff {
        let deadline = tokio::time::Instant::now() + wait;
        let mut unread = touched.ended.len();
        let mut reads = futures::stream::iter(&touched.ended)
            .map(|doc_id| ended(handoff, doc_id))
            .buffer_unordered(CLAIM_FILE_READS);
        while let Ok(Some(read)) = tokio::time::timeout_at(deadline, reads.next()).await {
            unread -= 1;
            match read {
                Some((ClaimChange::Released, asked)) => released.push(asked),
                Some((_, asked)) => dead.push(asked),
                None => {}
            }
        }
        if unread > 0 {
            eprintln!("page table: {unread} claim files took too long and are left out");
        }
    }
    changes.push((ClaimChange::Released, released));
    changes.push((ClaimChange::DeadLettered, dead));
    changes.push((
        ClaimChange::DeadlineRetry,
        touched.deadline.into_iter().collect(),
    ));
    changes.retain(|(_, pages)| !pages.is_empty());
    changes
}

/// Run a claim command, then tell the page table what it changed when
/// `USNM_PAGE_TABLE_WRITE` is on. The table never changes the command's result.
pub async fn run(command: ClaimCommands) -> anyhow::Result<()> {
    let (queue_url, handoff_url) = match &command {
        ClaimCommands::Pull { queue_url, .. } => (Some(queue_url.clone()), None),
        ClaimCommands::Release {
            queue_url,
            handoff_url,
            ..
        }
        | ClaimCommands::DeadLetter {
            queue_url,
            handoff_url,
            ..
        } => (Some(queue_url.clone()), Some(handoff_url.clone())),
        ClaimCommands::DeadlineRetry { queue_url, .. } => (queue_url.clone(), None),
        _ => (None, None),
    };
    let table = page_mirror::target_from_env(queue_url.as_deref());
    let mut touched = Touched::default();
    let result = run_command(command, &mut touched).await;
    if let Some(table) = table {
        let handoff = handoff_url.and_then(|url| usnm_store::open(&url).ok());
        let changes = table_changes(handoff.as_deref(), touched, CLAIM_FILES_WAIT).await;
        page_mirror::claims(table, &changes).await;
    }
    result
}

async fn run_command(command: ClaimCommands, touched: &mut Touched) -> anyhow::Result<()> {
    use crate::claim as x;
    match command {
        ClaimCommands::Pull {
            queue_url,
            out_url,
            curated_url,
            reference_url,
            manifest_version,
            queues,
            max,
            max_receives,
            handoff_url,
            lease_hours,
            languages,
            out,
            summary,
            nonce,
            state_file,
            cosmos,
        } => {
            anyhow::ensure!(
                usnm_store::is_safe_segment(&manifest_version),
                "invalid --manifest-version"
            );
            anyhow::ensure!(
                languages
                    .iter()
                    .all(|l| l.len() == 3 && l.bytes().all(|b| b.is_ascii_lowercase())),
                "--language is a three-letter lower-case code"
            );
            let languages: std::collections::BTreeSet<String> = languages.into_iter().collect();
            let docs: Arc<dyn DocStore> = if let Some(endpoint) = cosmos {
                usnm_state::docs::open_endpoint(&endpoint)?
            } else {
                Arc::new(FileDocs::open(
                    state_file.context("--state-file required")?,
                )?)
            };
            let state = State::new(docs);
            let curated = usnm_store::open(&curated_url)?;
            let reference = usnm_store::open(&reference_url)?;
            let exchange_out = usnm_store::open(&out_url)?;
            let queue = usnm_store::queue::open(&queue_url)?;
            let handoff = handoff_url.as_deref().map(usnm_store::open).transpose()?;
            let held = match &handoff {
                Some(h) => x::load_held_pages(h.as_ref()).await?,
                None => None,
            };
            // The lock keeps the ledger as it is while messages are judged against it.
            let mut report = x::Report::default();
            let Some(lock) =
                usnm_ocr_local::boinc::Held::take_within(&state, PULL_LOCK_WAIT).await?
            else {
                // No message was received: a summary with no claims lets the tick go on.
                let body = pull_summary(&nonce, &report, &[], true);
                crate::atomic(&summary, &serde_json::to_vec_pretty(&body)?)?;
                eprintln!(
                    "claimed nothing: another run still held the ocr-sync lock after {} s",
                    PULL_LOCK_WAIT.as_secs()
                );
                return Ok(());
            };
            let pulled = async {
                let snapshot =
                    usnm_ocr_local::boinc::Snapshot::load(&state, reference.as_ref()).await?;
                let ledger = usnm_ocr_local::ledger::load(curated.as_ref()).await?;
                let (_, fetched) =
                    usnm_ocr_local::seed::newest_fetched(exchange_out.as_ref(), &manifest_version)
                        .await?;
                let installed = crate::installed_models();
                x::pull(
                    &x::Sources {
                        queue: queue.as_ref(),
                        snapshot: &snapshot,
                        ledger: &ledger,
                        fetched: &fetched,
                        installed: &installed,
                        languages: (!languages.is_empty()).then_some(&languages),
                        held: held.as_ref(),
                    },
                    &x::Options {
                        queues,
                        max,
                        max_receives: max_receives
                            .unwrap_or_else(|| x::receive_budget(max))
                            .max(max),
                        lease: std::time::Duration::from_secs(lease_hours * 3600),
                    },
                    &out,
                    &mut report,
                )
                .await
            }
            .await;
            let unlocked = lock.release(&state).await;
            touched.claimed.extend(
                report
                    .claims
                    .iter()
                    .map(|c| (c.text.clone(), c.claimed_at.clone())),
            );
            let mut claims = Vec::new();
            for claim in &report.claims {
                let m = claim.message()?;
                let key = m.key()?;
                claims.push(serde_json::json!({
                    "page": m.page,
                    "doc_id": key.doc_id(),
                    "batch": m.batch,
                    "queue": claim.queue,
                    "scan": format!("keep/{}/{}/{}/{}/{}", m.batch, key.lccn, key.date, key.edition, key.seq),
                    "message_sha256": usnm_ocr_contract::boinc::sha256(claim.text.as_bytes()),
                    "claimed_at": claim.claimed_at,
                    "lease_until": claim.lease_until,
                }));
            }
            let body = pull_summary(&nonce, &report, &claims, false);
            crate::atomic(&summary, &serde_json::to_vec_pretty(&body)?)?;
            eprintln!(
                "claimed {}, sent back {}, deleted {} answered, deleted {} held, left {} hidden, of {} received",
                report.claims.len(),
                report.released,
                report.stale,
                report.held,
                report.hidden,
                report.received
            );
            for q in &report.queues {
                eprintln!(
                    "  {}: claimed {}, sent back {}, deleted {} answered, deleted {} held, left {} hidden, of {} received",
                    q.queue, q.claimed, q.released, q.stale, q.held, q.hidden, q.received
                );
            }
            if !report.skipped.is_empty() {
                eprintln!("  not usable here: {:?}", report.skipped);
            }
            // The summary says what was taken even when the run then failed.
            pulled?;
            unlocked?;
        }
        ClaimCommands::Finish {
            root,
            job,
            handoff_url,
            queue_url,
        } => {
            let record = crate::load(&root, &job)?;
            let handoff = usnm_store::open(&handoff_url)?;
            let queue = usnm_store::queue::open(&queue_url)?;
            let ended = x::finish(handoff.as_ref(), queue.as_ref(), &record).await?;
            println!("{ended:?}");
        }
        ClaimCommands::DeadLetter {
            handoff_url,
            queue_url,
            jobs,
            source_truncated,
            supersedes_failed_job,
            curated_url,
            confirm_message_sha256,
        } => {
            let handoff = usnm_store::open(&handoff_url)?;
            let queue = usnm_store::queue::open(&queue_url)?;
            if let Some(job) = supersedes_failed_job {
                if let Some(sha) = &confirm_message_sha256 {
                    anyhow::ensure!(
                        usnm_ocr_contract::boinc::is_sha256(sha),
                        "--confirm-message-sha256 is a sha256 (64 lower-case hex)"
                    );
                }
                let record = failed_record(handoff.as_ref(), &job).await?;
                let curated = usnm_store::open(&curated_url.context("--curated-url required")?)?;
                let ledger = usnm_ocr_local::ledger::load(curated.as_ref()).await?;
                touched.ended.push(record.job.message.key()?.doc_id());
                let s = x::dead_letter_superseding(
                    handoff.as_ref(),
                    queue.as_ref(),
                    &record,
                    &ledger,
                    confirm_message_sha256.as_deref(),
                )
                .await?;
                println!(
                    "{} claim from {}: message {} (id {}), queued_at {}, ledger attempt {}; supersedes dead-lettered job {job}",
                    s.doc_id, s.queue, s.message_sha256, s.message_id, s.queued_at, s.attempt
                );
                match s.done {
                    None => println!(
                        "dry run: nothing changed; to dead-letter this message and delete it, give --confirm-message-sha256 {}",
                        s.message_sha256
                    ),
                    Some(x::DeadLettered::Done) => println!("{} dead_lettered", s.doc_id),
                    Some(x::DeadLettered::Already) => println!("{} already ended", s.doc_id),
                    Some(x::DeadLettered::LeaseLost) => anyhow::bail!(
                        "the dead letter went, but {}'s message had come back to its queue; run this again after the next claim pull",
                        s.doc_id
                    ),
                }
                return Ok(());
            }
            // All checked before any dead letter goes.
            let source_truncated = source_truncated
                .iter()
                .map(|entry| {
                    entry
                        .split_once(':')
                        .filter(|(doc_id, sha)| {
                            usnm_core::ids::PageKey::from_doc_id(doc_id).is_ok()
                                && sha.len() == 64
                                && sha.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
                        })
                        .context("--source-truncated is <doc id>:<message sha256>")
                })
                .collect::<anyhow::Result<Vec<_>>>()?;
            let mut lost = 0;
            for (doc_id, message_sha256) in source_truncated {
                touched.ended.push(doc_id.to_owned());
                let done = x::dead_letter_source_truncated(
                    handoff.as_ref(),
                    queue.as_ref(),
                    doc_id,
                    message_sha256,
                )
                .await?;
                if done == x::DeadLettered::LeaseLost {
                    lost += 1;
                }
                println!("{doc_id} {}", done.word());
            }
            for job in jobs {
                let record = failed_record(handoff.as_ref(), &job).await?;
                let doc_id = record.job.message.key()?.doc_id();
                if record.retry.is_some() || record.ledger.is_none() {
                    let done = crate::retry::dead_letter(&record, handoff.as_ref(), queue.as_ref())
                        .await?;
                    println!("{doc_id} {done:?}");
                    continue;
                }
                // The reason and, when the journal has one, the engine failure's class (#1869).
                let error = crate::failed_result::dead_letter_error(
                    record
                        .error
                        .as_deref()
                        .unwrap_or("BOINC workunit failed for good"),
                    record.engine_failure.as_ref(),
                );
                touched.ended.push(doc_id.clone());
                let done = x::dead_letter(
                    handoff.as_ref(),
                    queue.as_ref(),
                    &doc_id,
                    &error,
                    Some(&record.job.message),
                )
                .await?;
                if done == x::DeadLettered::LeaseLost {
                    lost += 1;
                }
                println!("{doc_id} {}", done.word());
            }
            anyhow::ensure!(
                lost == 0,
                "{lost} dead-lettered messages had come back to their queue; delete the copies by hand"
            );
        }
        ClaimCommands::DeadlineRetry {
            handoff_url,
            curated_url,
            supersedes_failed_job: job,
            timeout_secs,
            confirm_message_sha256,
            queue_url: _,
        } => {
            if let Some(sha) = &confirm_message_sha256 {
                anyhow::ensure!(
                    usnm_ocr_contract::boinc::is_sha256(sha),
                    "--confirm-message-sha256 is a sha256 (64 lower-case hex)"
                );
            }
            let handoff = usnm_store::open(&handoff_url)?;
            let record = failed_record(handoff.as_ref(), &job).await?;
            let curated = usnm_store::open(&curated_url)?;
            let ledger = usnm_ocr_local::ledger::load(curated.as_ref()).await?;
            let r = x::deadline_retry(
                handoff.as_ref(),
                &record,
                &ledger,
                timeout_secs,
                confirm_message_sha256.as_deref(),
            )
            .await?;
            println!(
                "{} claim from {}: message {} (id {}), queued_at {}, ledger attempt {}; supersedes dead-lettered job {job}, which ran with a {} s page deadline: {}",
                r.doc_id,
                r.queue,
                r.message_sha256,
                r.message_id,
                r.queued_at,
                r.attempt,
                r.failed_timeout_secs,
                r.failed_error
                    .as_deref()
                    .unwrap_or("BOINC workunit failed for good")
            );
            if r.recorded.is_some() {
                touched.deadline = Some(Asked::deadline(
                    &r.doc_id,
                    &r.message_sha256,
                    r.timeout_secs,
                ));
            }
            match r.recorded {
                None => println!(
                    "dry run: nothing changed; to retry this message with a {} s page deadline, give --confirm-message-sha256 {}",
                    r.timeout_secs, r.message_sha256
                ),
                Some(true) => println!(
                    "{} deadline retry recorded: the controller takes the claim when it is claimed again and exports it with a {} s page deadline",
                    r.doc_id, r.timeout_secs
                ),
                Some(false) => println!(
                    "{} deadline retry already recorded ({} s)",
                    r.doc_id, r.timeout_secs
                ),
            }
        }
        ClaimCommands::Renew {
            handoff_url,
            queue_url,
            claims,
            lease_hours,
            summary,
            nonce,
        } => {
            anyhow::ensure!(
                (1..=64).contains(&nonce.len()) && nonce.bytes().all(|b| b.is_ascii_alphanumeric()),
                "--nonce is 1 to 64 letters or digits"
            );
            anyhow::ensure!(
                claims.len() <= x::RENEW_CLAIMS,
                "renew at most {} claims a run",
                x::RENEW_CLAIMS
            );
            // All checked before any lease moves.
            let claims = claims
                .iter()
                .map(|c| parse_renew_claim(c))
                .collect::<anyhow::Result<Vec<_>>>()?;
            let handoff = usnm_store::open(&handoff_url)?;
            let queue = usnm_store::queue::open(&queue_url)?;
            let body = x::renew_all(
                handoff.as_ref(),
                queue.as_ref(),
                &claims,
                std::time::Duration::from_secs(lease_hours * 3600),
            )
            .await;
            let failed = body.failed.len();
            let body = body.json(&nonce, lease_hours);
            crate::atomic(&summary, &serde_json::to_vec_pretty(&body)?)?;
            println!("{}", body["counts"]);
            anyhow::ensure!(
                failed == 0,
                "{failed} of the claims could not be renewed; the summary names them"
            );
        }
        ClaimCommands::RetireSettled {
            handoff_url,
            curated_url,
            claims,
            confirm,
            rereads,
            settled,
            queue_url,
            summary,
            nonce,
            state_file,
            cosmos,
        } => {
            anyhow::ensure!(
                (1..=64).contains(&nonce.len()) && nonce.bytes().all(|b| b.is_ascii_alphanumeric()),
                "--nonce is 1 to 64 letters or digits"
            );
            anyhow::ensure!(claims.len() <= 100, "retire at most 100 claims a run");
            let claims = claims
                .iter()
                .map(|c| parse_retire_claim(c))
                .collect::<anyhow::Result<Vec<_>>>()?;
            anyhow::ensure!(rereads.len() <= 100, "settle at most 100 re-reads a run");
            anyhow::ensure!(
                rereads.is_empty() || (confirm && queue_url.is_some()),
                "--reread needs --confirm and --queue-url"
            );
            let rereads = rereads
                .iter()
                .map(|c| parse_reread(c))
                .collect::<anyhow::Result<Vec<_>>>()?;
            anyhow::ensure!(
                settled.len() <= 100,
                "settle at most 100 settled claims a run"
            );
            anyhow::ensure!(
                settled.is_empty() || (confirm && queue_url.is_some()),
                "--settled needs --confirm and --queue-url"
            );
            let settled = settled
                .iter()
                .map(|c| parse_reread(c))
                .collect::<anyhow::Result<Vec<_>>>()?;
            let handoff = usnm_store::open(&handoff_url)?;
            let curated = usnm_store::open(&curated_url)?;
            let queue = queue_url
                .as_deref()
                .map(usnm_store::queue::open)
                .transpose()?;
            // With re-reads, the ocr-sync lock (as enqueue, seed and claim pull take it) from
            // before the ledger is read until the outcomes are written, so no reservation is
            // made in between.
            let locked = if rereads.is_empty() && settled.is_empty() {
                None
            } else {
                let docs: Arc<dyn DocStore> = if let Some(endpoint) = cosmos {
                    usnm_state::docs::open_endpoint(&endpoint)?
                } else {
                    Arc::new(FileDocs::open(state_file.context(
                        "--reread and --settled need --cosmos or --state-file",
                    )?)?)
                };
                let state = State::new(docs);
                let Some(lock) =
                    usnm_ocr_local::boinc::Held::take_within(&state, RETIRE_LOCK_WAIT).await?
                else {
                    let body = serde_json::json!({
                        "schema_version": 1,
                        "nonce": nonce,
                        "confirm": confirm,
                        "sync_lock_busy": true,
                        "counts": {},
                        "settled": [],
                        "refused": [],
                        "rereads": [],
                        "settled_claims": [],
                    });
                    crate::atomic(&summary, &serde_json::to_vec_pretty(&body)?)?;
                    eprintln!(
                        "retired nothing: another run still held the ocr-sync lock after {} s",
                        RETIRE_LOCK_WAIT.as_secs()
                    );
                    return Ok(());
                };
                Some((state, lock))
            };
            let body = async {
                let ledger = usnm_ocr_local::ledger::load(curated.as_ref()).await?;
                anyhow::Ok(
                    x::retire_all(
                        handoff.as_ref(),
                        &ledger,
                        &claims,
                        confirm,
                        &nonce,
                        queue.as_deref(),
                        Some(curated.as_ref()),
                        &rereads,
                        &settled,
                        locked.as_ref().map(|(_, held)| held),
                    )
                    .await,
                )
            }
            .await;
            if let Some((state, lock)) = locked {
                lock.release(&state).await?;
            }
            let body = body?;
            crate::atomic(&summary, &serde_json::to_vec_pretty(&body)?)?;
            println!("{}", body["counts"]);
        }
        ClaimCommands::Release {
            handoff_url,
            queue_url,
            doc_ids,
            claims,
        } => {
            let mut pages = Vec::new();
            for doc_id in &doc_ids {
                anyhow::ensure!(
                    usnm_core::ids::PageKey::from_doc_id(doc_id).is_ok(),
                    "invalid doc id"
                );
                pages.push((doc_id.as_str(), None));
            }
            for claim in &claims {
                let (doc_id, sha, claimed_at) = parse_renew_claim(claim)?;
                pages.push((doc_id, Some((sha, claimed_at))));
            }
            let handoff = usnm_store::open(&handoff_url)?;
            let queue = usnm_store::queue::open(&queue_url)?;
            for (doc_id, held) in pages {
                touched.ended.push(doc_id.to_owned());
                let released = x::release(handoff.as_ref(), queue.as_ref(), doc_id, held).await?;
                println!("{doc_id} {}", released.word());
            }
        }
    }
    Ok(())
}

/// `<doc id>:<message sha256>[:<claimed_at>]`, as `--claim` of `claim renew` and `claim release`
/// takes it.
pub(crate) fn parse_renew_claim(entry: &str) -> anyhow::Result<(&str, &str, Option<&str>)> {
    let mut parts = entry.splitn(3, ':');
    let (Some(doc_id), Some(sha), claimed_at) = (parts.next(), parts.next(), parts.next()) else {
        anyhow::bail!("--claim is <doc id>:<message sha256>[:<claimed_at>]");
    };
    anyhow::ensure!(
        usnm_core::ids::PageKey::from_doc_id(doc_id).is_ok()
            && usnm_ocr_contract::boinc::is_sha256(sha)
            && claimed_at.is_none_or(|at| chrono::DateTime::parse_from_rfc3339(at).is_ok()),
        "--claim is <doc id>:<message sha256>[:<claimed_at>], claimed_at as RFC 3339"
    );
    Ok((doc_id, sha, claimed_at))
}

/// `<doc id>:<message sha256>:<job id>`, as `claim retire-settled --claim` takes it.
pub(crate) fn parse_retire_claim(entry: &str) -> anyhow::Result<(&str, &str, &str)> {
    let parts: Vec<&str> = entry.split(':').collect();
    let [doc_id, sha, job] = parts[..] else {
        anyhow::bail!("--claim is <doc id>:<message sha256>:<job id>");
    };
    anyhow::ensure!(
        usnm_core::ids::PageKey::from_doc_id(doc_id).is_ok()
            && usnm_ocr_contract::boinc::is_sha256(sha)
            && usnm_ocr_contract::boinc::is_sha256(job),
        "--claim is <doc id>:<message sha256>:<job id>, the job id 64 lower-case hex"
    );
    Ok((doc_id, sha, job))
}

/// `<doc id>:<message sha256>:<claimed_at>:<job id>`; `claimed_at` (RFC 3339) has colons of its own.
pub(crate) fn parse_reread(entry: &str) -> anyhow::Result<(&str, &str, &str, &str)> {
    let usage = "--reread is <doc id>:<message sha256>:<claimed_at>:<job id>";
    let mut parts = entry.splitn(3, ':');
    let (Some(doc_id), Some(sha), Some(rest)) = (parts.next(), parts.next(), parts.next()) else {
        anyhow::bail!(usage);
    };
    let Some((claimed_at, job)) = rest.rsplit_once(':') else {
        anyhow::bail!(usage);
    };
    anyhow::ensure!(
        usnm_core::ids::PageKey::from_doc_id(doc_id).is_ok()
            && usnm_ocr_contract::boinc::is_sha256(sha)
            && usnm_ocr_contract::boinc::is_sha256(job)
            && chrono::DateTime::parse_from_rfc3339(claimed_at).is_ok(),
        "{usage}"
    );
    Ok((doc_id, sha, claimed_at, job))
}

/// A failed job's journal from the hand-off container's dispatch/.
async fn failed_record(
    handoff: &dyn usnm_store::ObjectStore,
    job: &str,
) -> anyhow::Result<crate::Record> {
    anyhow::ensure!(
        job.len() == 64 && job.bytes().all(|b| b.is_ascii_hexdigit()),
        "invalid job id"
    );
    let path = format!("dispatch/jobs/{job}/record.json");
    let bytes = handoff
        .get(&path)
        .await?
        .with_context(|| format!("no {path} in the hand-off container"))?;
    let record: crate::Record = serde_json::from_slice(&bytes)?;
    record.job.validate()?;
    crate::retry::validate(&record)?;
    anyhow::ensure!(
        record.job.id == job && record.stage == crate::Stage::Failed,
        "job {job} has not failed; nothing to dead-letter"
    );
    Ok(record)
}

#[cfg(test)]
mod tests {
    use super::{
        parse_renew_claim, parse_reread, parse_retire_claim, run, table_changes, Asked,
        ClaimChange, ClaimCommands, Touched, CLAIM_FILES_WAIT, PULL_LOCK_WAIT, RETIRE_LOCK_WAIT,
    };
    use std::sync::Arc;
    use usnm_state::{docs::FileDocs, state::State};

    #[tokio::test(start_paused = true)]
    async fn a_pull_that_finds_the_sync_lock_held_takes_nothing_and_says_so() {
        let dir = tempfile::tempdir().unwrap();
        let path = |name: &str| dir.path().join(name);
        let url = |name: &str| {
            std::fs::create_dir_all(path(name)).unwrap();
            path(name).to_str().unwrap().to_string()
        };
        let state = State::new(Arc::new(FileDocs::open(path("state.json")).unwrap()));
        state
            .lock(
                usnm_ocr_local::LOCK,
                "ocr-sync-run",
                chrono::Duration::minutes(15),
            )
            .await
            .unwrap();
        let queue_url = url("queue");
        let queue = usnm_store::queue::open(&queue_url).unwrap();
        queue.send("ocr-bulk", "a message").await.unwrap();
        let started = tokio::time::Instant::now();
        run(ClaimCommands::Pull {
            queue_url,
            out_url: url("out"),
            curated_url: url("curated"),
            reference_url: url("reference"),
            manifest_version: "v1".into(),
            queues: vec!["ocr-bulk".into()],
            max: 10,
            max_receives: None,
            handoff_url: None,
            lease_hours: 96,
            languages: vec![],
            out: path("claims"),
            summary: path("claims.json"),
            nonce: "abcdefgh12".into(),
            state_file: Some(path("state.json")),
            cosmos: None,
        })
        .await
        .unwrap();
        let waited = started.elapsed();
        assert!(waited >= PULL_LOCK_WAIT, "{waited:?}");
        assert!(waited < PULL_LOCK_WAIT * 3 / 2, "{waited:?}");
        let body: serde_json::Value =
            serde_json::from_slice(&std::fs::read(path("claims.json")).unwrap()).unwrap();
        assert_eq!(body["nonce"], "abcdefgh12");
        assert_eq!(body["sync_lock_busy"], true);
        assert_eq!(body["budget_spent"], false);
        assert_eq!(body["received"], 0);
        assert_eq!(body["claims"], serde_json::json!([]));
        // The message is still there, and not hidden, for the next pull.
        assert_eq!(queue.peek("ocr-bulk", 32).await.unwrap(), ["a message"]);
    }

    #[tokio::test(start_paused = true)]
    async fn a_retire_that_finds_the_sync_lock_held_changes_nothing_and_says_so() {
        let dir = tempfile::tempdir().unwrap();
        let path = |name: &str| dir.path().join(name);
        let url = |name: &str| {
            std::fs::create_dir_all(path(name)).unwrap();
            path(name).to_str().unwrap().to_string()
        };
        let state = State::new(Arc::new(FileDocs::open(path("state.json")).unwrap()));
        state
            .lock(
                usnm_ocr_local::LOCK,
                "ocr-sync-run",
                chrono::Duration::minutes(15),
            )
            .await
            .unwrap();
        let queue_url = url("queue");
        let queue = usnm_store::queue::open(&queue_url).unwrap();
        queue.send("ocr-bulk", "a message").await.unwrap();
        let (sha, job) = ("a".repeat(64), "b".repeat(64));
        let started = tokio::time::Instant::now();
        run(ClaimCommands::RetireSettled {
            handoff_url: url("handoff"),
            curated_url: url("curated"),
            claims: vec![],
            confirm: true,
            rereads: vec![],
            settled: vec![format!(
                "sn83045462_1890-05-03_ed-1_seq-7:{sha}:2026-12-30T01:00:00Z:{job}"
            )],
            queue_url: Some(queue_url),
            summary: path("retire-settled.json"),
            nonce: "abcdefgh12".into(),
            state_file: Some(path("state.json")),
            cosmos: None,
        })
        .await
        .unwrap();
        let waited = started.elapsed();
        assert!(waited >= RETIRE_LOCK_WAIT, "{waited:?}");
        assert!(waited < RETIRE_LOCK_WAIT * 3 / 2, "{waited:?}");
        let body: serde_json::Value =
            serde_json::from_slice(&std::fs::read(path("retire-settled.json")).unwrap()).unwrap();
        assert_eq!(body["sync_lock_busy"], true);
        assert_eq!(body["nonce"], "abcdefgh12");
        assert_eq!(body["settled_claims"], serde_json::json!([]));
        assert_eq!(std::fs::read_dir(path("handoff")).unwrap().count(), 0);
        assert_eq!(queue.peek("ocr-bulk", 32).await.unwrap(), ["a message"]);
    }

    /// Only the claim file says how a claim ended, whatever the step was asked to do.
    #[tokio::test]
    async fn the_page_table_takes_each_claim_as_its_file_says_it_ended() {
        let dir = tempfile::tempdir().unwrap();
        let handoff = usnm_store::open(dir.path().to_str().unwrap()).unwrap();
        let doc = |n: usize| format!("sn83045462_1890-05-03_ed-1_seq-{n}");
        let text = |n: usize| {
            serde_json::json!({
                "v": 1, "page": format!("sn83045462/1890-05-03/ed-1/seq-{n}"),
                "batch": "dlc_a", "language": "eng", "reason": "bulk",
                "queued_at": "2026-12-29T00:00:00.000000Z"
            })
            .to_string()
        };
        assert!(Asked::of(&text(1)).is_some());
        let ends = [
            Some("released"),
            Some("dead_lettered"),
            Some("dead_letter_lease_lost"),
            Some("lease_lost"),
            Some("finished"),
            None,
        ];
        for (n, ended) in ends.iter().enumerate() {
            let mut claim = serde_json::json!({
                "v": 1, "queue": "ocr-bulk", "message_id": "1", "pop_receipt": "r",
                "dequeue_count": 1, "text": text(n + 1),
                "claimed_at": "2026-12-29T00:00:00Z", "lease_until": "2027-01-02T00:00:00Z",
                "ledger": {"batch_version": 1, "reason": "bulk", "language": "eng", "plan": "p",
                           "attempt": 1, "request_day": null, "queued_at": "2026-12-29T00:00:00.000000Z"},
            });
            if let Some(ended) = ended {
                claim["ended"] = (*ended).into();
            }
            handoff
                .put(
                    &format!("claims/{}.json", doc(n + 1)),
                    claim.to_string().into_bytes(),
                    "application/json",
                )
                .await
                .unwrap();
        }
        let claimed_at = "2026-12-29T00:00:00Z";
        let asked = |n| Asked::claimed(&text(n), claimed_at).unwrap();
        let touched = Touched {
            claimed: [text(9), "not a message".into()]
                .map(|text| (text, claimed_at.into()))
                .into(),
            // The last one has no claim file.
            ended: (1..=7).map(doc).collect(),
            deadline: None,
        };
        let mut changes = table_changes(Some(handoff.as_ref()), touched, CLAIM_FILES_WAIT).await;
        // The files are read at once, so they come in any order.
        changes[2].1.sort_by_key(|a| *a != asked(2));
        assert_eq!(
            changes,
            [
                (ClaimChange::Claimed, vec![asked(9)]),
                (ClaimChange::Released, vec![asked(1)]),
                (ClaimChange::DeadLettered, vec![asked(2), asked(3)]),
            ]
        );
        assert!(table_changes(None, Touched::default(), CLAIM_FILES_WAIT)
            .await
            .is_empty());
    }

    #[test]
    fn a_reread_is_a_doc_id_a_message_sha256_a_claimed_at_and_a_job() {
        let doc = "sn83045462_1890-05-03_ed-1_seq-7";
        let (sha, job, at) = (
            "a".repeat(64),
            "b".repeat(64),
            "2026-11-25T01:02:03.456789Z",
        );
        assert_eq!(
            parse_reread(&format!("{doc}:{sha}:{at}:{job}")).unwrap(),
            (doc, sha.as_str(), at, job.as_str())
        );
        for bad in [
            format!("{doc}:{sha}:{job}"),
            format!("{doc}:{sha}:yesterday:{job}"),
            format!("{doc}:{sha}:{at}:{}", "B".repeat(64)),
            format!("../x:{sha}:{at}:{job}"),
        ] {
            assert!(parse_reread(&bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn a_retired_claim_is_a_doc_id_a_message_sha256_and_a_job() {
        let doc = "sn83045462_1890-05-03_ed-1_seq-7";
        let (sha, job) = ("a".repeat(64), "b".repeat(64));
        assert_eq!(
            parse_retire_claim(&format!("{doc}:{sha}:{job}")).unwrap(),
            (doc, sha.as_str(), job.as_str())
        );
        for bad in [
            format!("{doc}:{sha}"),
            format!("{doc}:{sha}:{job}:x"),
            format!("{doc}:{sha}:{}", "B".repeat(64)),
            format!("../x:{sha}:{job}"),
        ] {
            assert!(parse_retire_claim(&bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn a_renewed_claim_is_a_doc_id_a_message_sha256_and_maybe_claimed_at() {
        let doc = "sn83045462_1890-05-03_ed-1_seq-7";
        let sha = "a".repeat(64);
        assert_eq!(
            parse_renew_claim(&format!("{doc}:{sha}")).unwrap(),
            (doc, sha.as_str(), None)
        );
        let at = "2026-11-25T01:02:03.456789Z";
        let entry = format!("{doc}:{sha}:{at}");
        assert_eq!(
            parse_renew_claim(&entry).unwrap(),
            (doc, sha.as_str(), Some(at))
        );
        for bad in [
            doc.to_string(),
            format!("{doc}:{}", "A".repeat(64)),
            format!("../x:{sha}"),
            format!("{doc}:{sha}:yesterday"),
            format!("{doc}:{sha}:"),
        ] {
            assert!(parse_renew_claim(&bad).is_err(), "{bad}");
        }
    }
}
