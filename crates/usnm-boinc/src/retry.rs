//! Deliberate, journalled retry of a settled terminal single-page workunit.
use crate::{atomic, dir, load, read, save, LedgerRow, Lock, Record, Stage, TerminalFailure};
use anyhow::{bail, ensure, Context};
use chrono::{SecondsFormat, Utc};
use serde::{Deserialize, Serialize};
use std::path::Path;
use usnm_ocr_contract::boinc;
use usnm_ocr_contract::message::{Cause, DeadLetter};
use usnm_ocr_local::boinc::Snapshot;
use usnm_state::state::State;
use usnm_store::queue::{Queue, BULK, PRIORITY};
use usnm_store::ObjectStore;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Retry {
    pub previous_job: String,
    pub previous_attempt: u32,
    pub previous_workunit: String,
    pub previous_ledger: LedgerRow,
    pub terminal: TerminalFailure,
    pub previous_error: String,
    pub app_version_num: u32,
    pub reviewed_reason: String,
    /// Set for a retry of a `usnm_ocr_native` page (#1919): what the child must keep.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub native: Option<NativeRetry>,
    /// Why a controller-side retry (#1938) was made, which build it replaces and the hosts it
    /// may go to. Published with the page (`Provenance::alto_note`), so a rebuild counts re-reads.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub provenance: Option<Provenance>,
}

/// What a native retry keeps of its parent, so submission can check it without the parent's
/// journal: the build, a deadline that is not shorter, and the one host that reads it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct NativeRetry {
    pub previous_image: String,
    pub previous_timeout_secs: u32,
    /// The host the child is for: the spot-check draw reads it, and `submit` refuses another.
    pub target_host: u64,
}

/// Why a page was read again.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "kebab-case")]
pub enum Reason {
    /// It ran out of time on every host that tried it (SIGXCPU or the page deadline).
    SlowClass,
    /// The worker crashed (SIGSEGV) and the page gets one more read, same settings.
    SegfaultOnce,
    /// The page failed on another platform's build and is read again by a trusted native build
    /// on a host that is golded for it (`Provenance::parent_platform` names the original
    /// platform). The deadline is the parent's.
    PlatformReroute,
    /// The job id hashes the exact score, which no deployed worker accepts (#2600): the child,
    /// whose id hashes the legacy score as every retry's does, reads the page with the parent's
    /// settings.
    ExactIdentity,
}

impl Reason {
    pub fn as_str(self) -> &'static str {
        match self {
            Reason::SlowClass => "slow-class",
            Reason::SegfaultOnce => "segfault-once",
            Reason::PlatformReroute => "platform-reroute",
            Reason::ExactIdentity => "exact-identity",
        }
    }
}

impl std::str::FromStr for Reason {
    type Err = anyhow::Error;
    fn from_str(s: &str) -> anyhow::Result<Self> {
        match s {
            "slow-class" => Ok(Reason::SlowClass),
            "segfault-once" => Ok(Reason::SegfaultOnce),
            "platform-reroute" => Ok(Reason::PlatformReroute),
            "exact-identity" => Ok(Reason::ExactIdentity),
            _ => anyhow::bail!(
                "a retry reason is slow-class, segfault-once, platform-reroute or exact-identity"
            ),
        }
    }
}

/// The note a controller-side retry (#1938) carries from its journal to the published ALTO:
/// `retry_of` (the parent's job id), `parent_image` (the worker it ran on) and `reason`. The
/// request the worker reads is unchanged, so no worker release is needed for it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Provenance {
    pub retry_of: String,
    pub parent_image: String,
    pub reason: Reason,
    /// The hosts the child may go to, each one golded for the child's image. Empty: the pool.
    /// With hosts, `submit` creates the unit for one of them (`--target-host`) and never
    /// without one.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub target_hosts: Vec<u64>,
    /// The BOINC platform the parent ran on, for a native page re-read by another platform's
    /// build (`Reason::PlatformReroute`, #1919): the child's `engine.image` is then not the
    /// parent's, and the parent's build stays in `parent_image`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub parent_platform: Option<String>,
}

/// The `fileIdentifierLocation` values of a retry's note in the published ALTO.
pub const ALTO_RETRY_OF: &str = "usnm_retry_of";
pub const ALTO_PARENT_IMAGE: &str = "usnm_parent_image";
pub const ALTO_RETRY_REASON: &str = "usnm_retry_reason";
pub const ALTO_PARENT_PLATFORM: &str = "usnm_parent_platform";
/// The `fileIdentifierLocation` values of a container import's origin (#1956).
pub const ALTO_ENGINE_IMAGE: &str = "usnm_engine_image";
pub const ALTO_BOINC_HOST: &str = "usnm_boinc_host";
pub const ALTO_PLATFORM_FAMILY: &str = "usnm_platform_family";
pub const ALTO_JOB_ID: &str = "usnm_job_id";
/// The `fileIdentifierLocation` of a column-cut read's options (#2122): the read's
/// `options_json`, whose `column_cut` gives the cut positions, `none`, `right to left` or
/// `not decoded`, and whose `column_cut_slope` gives the page's tilt when it was looked at
/// for gutters, so a cut read and one read whole can be told apart.
pub const ALTO_READ_OPTIONS: &str = "usnm_read_options";

impl Provenance {
    /// The ALTO with the note as `fileIdentifier`s after the others in `sourceImageInformation`
    /// (where the scan's sha256 is, ADR-0015), so it is there on every published retry. They go
    /// before the element's real closing tag, in its namespace prefix if it has one: a closing
    /// tag inside a comment or CDATA section, or an element of another namespace, is not it. An
    /// ALTO without that element, or with it empty, is refused: a retry is never published
    /// without its note.
    pub fn alto_note(&self, alto: &str) -> anyhow::Result<String> {
        // The parent's id and image are hex, the reason one of a few words and the platform a
        // checked identifier; `splice_notes` escapes them all the same.
        let mut notes = vec![
            (ALTO_RETRY_OF, self.retry_of.as_str()),
            (ALTO_PARENT_IMAGE, self.parent_image.as_str()),
            (ALTO_RETRY_REASON, self.reason.as_str()),
        ];
        if let Some(platform) = &self.parent_platform {
            notes.push((ALTO_PARENT_PLATFORM, platform.as_str()));
        }
        splice_notes(alto, &notes)
    }

    fn valid(&self, record: &Record, retry_of: &str) -> bool {
        self.retry_of == retry_of
            && self
                .parent_image
                .strip_prefix("sha256:")
                .is_some_and(boinc::is_sha256)
            && self.target_hosts.windows(2).all(|w| w[0] < w[1])
            && self.target_hosts.iter().all(|h| *h > 0)
            && self.target_hosts.len() <= 64
            && record.job.lines.is_none()
            && self.parent_platform.as_ref().is_none_or(|platform| {
                (1..=32).contains(&platform.len())
                    && platform.bytes().all(|b| {
                        b.is_ascii_lowercase()
                            || b.is_ascii_digit()
                            || matches!(b, b'_' | b'-' | b'.')
                    })
            })
    }
}

/// `notes` as `fileIdentifier`s (location, value) at the end of `sourceImageInformation`, which
/// is how a retry's note and every container page's origin (#1956) are published. The values
/// are escaped; the locations are this crate's own constants.
pub fn splice_notes(alto: &str, notes: &[(&str, &str)]) -> anyhow::Result<String> {
    let (end, prefix) = source_image_information_end(alto)
        .context("the ALTO has no sourceImageInformation to carry the note")?;
    let ids: String = notes
        .iter()
        .map(|(location, value)| {
            let value = value
                .replace('&', "&amp;")
                .replace('<', "&lt;")
                .replace('>', "&gt;");
            format!(
                "<{prefix}fileIdentifier fileIdentifierLocation=\"{location}\">{value}</{prefix}fileIdentifier>"
            )
        })
        .collect();
    Ok(format!("{}{ids}{}", &alto[..end], &alto[end..]))
}

/// Where the closing tag of ALTO's own `sourceImageInformation` starts (`alto/Description/
/// sourceImageInformation`, all in an ALTO namespace), and its namespace prefix (`"alto:"` or
/// empty). Comments, CDATA sections and foreign elements of the same name are not it, and an
/// empty element has no closing tag to put the note before. `None` when there is no such element.
fn source_image_information_end(alto: &str) -> Option<(usize, String)> {
    use quick_xml::{events::Event, name::ResolveResult, NsReader};
    let mut reader = NsReader::from_str(alto);
    // The open elements: whether each is in an ALTO namespace, and its local name.
    let mut open: Vec<(bool, String)> = Vec::new();
    loop {
        let start = usize::try_from(reader.buffer_position()).ok()?;
        let (ns, event) = reader.read_resolved_event().ok()?;
        let in_alto = matches!(
            ns,
            ResolveResult::Bound(ns) if ns.as_ref().starts_with("http://www.loc.gov/standards/alto/ns-v")
        );
        match event {
            Event::Start(e) => open.push((in_alto, e.local_name().as_ref().to_owned())),
            Event::End(e) => {
                let local = e.local_name().as_ref().to_owned();
                let (closed_in_alto, _) = open.pop()?;
                let within = |depth: usize, name: &str| {
                    open.get(depth).is_some_and(|(alto, n)| *alto && n == name)
                };
                if closed_in_alto
                    && local == "sourceImageInformation"
                    && open.len() == 2
                    && within(0, "alto")
                    && within(1, "Description")
                {
                    let qname = e.name();
                    let raw = qname.as_ref();
                    let prefix = raw.get(..raw.len() - local.len())?;
                    return Some((start, prefix.to_owned()));
                }
            }
            Event::Eof => return None,
            _ => {}
        }
    }
}

pub fn validate(record: &Record) -> anyhow::Result<()> {
    match &record.retry {
        None => ensure!(
            record.job.attempt == 0,
            "retry job lacks its reservation journal"
        ),
        Some(retry) => {
            ensure!(
                record.job.attempt > 0
                    && record.job.v == boinc::Job::version_for(true, record.job.lines.is_some())
                    && boinc::is_sha256(&retry.previous_job)
                    && retry.previous_job != record.job.id
                    && record.job.retry_of.as_ref() == Some(&retry.previous_job)
                    && retry.previous_attempt.checked_add(1) == Some(record.job.attempt)
                    && retry.previous_workunit == format!("usnm_{}", retry.previous_job)
                    && retry.terminal.retryable()
                    && (1..=i32::MAX as u32).contains(&retry.app_version_num)
                    && !retry.reviewed_reason.trim().is_empty()
                    && retry.reviewed_reason.len() <= 512
                    && !retry.reviewed_reason.chars().any(char::is_control)
                    && record.ledger.is_some()
                    && record.bundle.is_none()
                    && retry.native.as_ref().is_none_or(|native| {
                        native.target_host > 0
                            && (record.job.engine.image == native.previous_image
                                || retry
                                    .provenance
                                    .as_ref()
                                    .is_some_and(|p| p.parent_platform.is_some()))
                            && record.job.engine.timeout_secs >= native.previous_timeout_secs
                            && record.job.engine.timeout_secs <= crate::claim::MAX_TIMEOUT_SECS
                    })
                    && retry.provenance.as_ref().is_none_or(|p| {
                        // A native retry's note names the original platform, and only it does;
                        // that reason goes with the platform and the other way round.
                        retry.native.is_some() == p.parent_platform.is_some()
                            && (p.reason == Reason::PlatformReroute) == p.parent_platform.is_some()
                            && p.valid(record, &retry.previous_job)
                            // A re-route reads the parent's page, on another build of the one host
                            // the journal names, at the parent's deadline.
                            && retry.native.as_ref().is_none_or(|native| {
                                p.parent_image == native.previous_image
                                    && p.target_hosts == [native.target_host]
                                    && record.job.engine.image != native.previous_image
                                    && record.job.engine.timeout_secs
                                        == native.previous_timeout_secs
                            })
                    }),
                "invalid retry journal"
            );
            let key = record.job.message.key()?;
            let previous = retry
                .previous_ledger
                .to_queued(&key.doc_id(), &record.job.message.batch)?;
            let next = record.queued()?;
            ensure!(
                usnm_ocr_local::boinc::next_attempt(
                    &previous,
                    next.queued_at,
                    &format!("boinc-{}", &record.job.id[..12])
                )? == next
                    // The ledger row's plan is the batch's (fetched-eng-...), not the controller plan that
                    // exported the job (native-feed-4); the child's row is the parent's with a new time.
                    && next.plan == previous.plan
                    && next.batch_version == record.job.batch_version
                    && next.language == record.job.message.language
                    && next.reason == record.job.message.reason.as_str()
                    && Some(
                        chrono::DateTime::parse_from_rfc3339(&record.job.message.queued_at)?
                            .with_timezone(&Utc)
                    ) == next.retry_message_at,
                "retry job and native reservation lineage differ"
            );
        }
    }
    Ok(())
}

pub enum ExpectedTerminal {
    Mask(u32),
    NoOutputFiles,
}

pub struct Options<'a> {
    pub root: &'a Path,
    pub spool: &'a Path,
    pub previous_job: &'a str,
    pub expected: ExpectedTerminal,
    pub app_version_num: u32,
    pub image: &'a str,
    pub reviewed_reason: &'a str,
    /// The child's page deadline, when it isn't the parent's: a page that ran out of time on
    /// every host runs out again with the same one (#1159).
    pub timeout_secs: Option<u32>,
    /// A retry of a `usnm_ocr_native` page (#1919), for this host: the child keeps the parent's build
    /// (`image` must be its `engine.image`). A page that hit its CPU limit gets a longer page
    /// deadline, since it runs out again with the same one; any other failure is retried at the
    /// same one, once ([`native_retry_timeout`]). `app_version_num` is the native version that
    /// packages that build, and the child is submitted as a native unit.
    pub native_host: Option<u64>,
    /// A controller-side retry's reason and hosts (#1938); the parent's id and image are filled
    /// in from its journal.
    pub note: Option<(Reason, Vec<u64>)>,
    /// The platform the parent ran on, for a native page read again by another build
    /// (`Reason::PlatformReroute`, with `native_host` and `note`): the child's `image` is then
    /// any other than the parent's, and the note carries the original platform.
    pub parent_platform: Option<String>,
    /// The time the child is made at, when it is fixed beforehand so an interrupted retry made
    /// again in a fresh scratch root makes the same child (#1938). Default: now.
    pub now: Option<chrono::DateTime<Utc>>,
    pub handoff: &'a dyn ObjectStore,
}

/// The page deadline of a native page's retry. `requested` is `--timeout-secs`: longer than the
/// parent's, up to the largest a job may have, for a page that hit its CPU limit (exit status
/// 117); none for any other failure, which is retried at the same deadline, once (a first
/// attempt's failure only). A page the policy leaves is logged as `boinc_page_retries_exhausted`
/// and stays dead-lettered, never dropped without a trace.
pub fn native_retry_timeout(job: &boinc::Job, requested: Option<u32>) -> anyhow::Result<u32> {
    let parent = job.engine.timeout_secs;
    let exhausted = |why: &str| {
        eprintln!(
            "boinc_page_retries_exhausted job={} workunit={} page={} attempt={} timeout_secs={parent}: {why}",
            job.id,
            job.workunit(),
            job.message.page,
            job.attempt
        );
        anyhow::anyhow!("{why}")
    };
    if parent >= crate::claim::MAX_TIMEOUT_SECS {
        return Err(exhausted("no larger page deadline is left"));
    }
    match requested {
        Some(secs) if secs > parent => {
            ensure!(
                secs <= crate::claim::MAX_TIMEOUT_SECS,
                "the largest page deadline is {} s",
                crate::claim::MAX_TIMEOUT_SECS
            );
            Ok(secs)
        }
        Some(secs) if secs < parent => Err(anyhow::anyhow!(
            "a native retry never shortens the parent's {parent} s"
        )),
        // Equal to the parent's, or none: the same deadline.
        _ if job.attempt > 0 => Err(exhausted(
            "a retry at the same deadline is made once; the page needs a longer one for a CPU-limit failure, else it is listed",
        )),
        _ => Ok(parent),
    }
}

/// A native retry keeps the parent's build, and only a page job has one: a line job is container
/// work, and neither submission route would accept its child.
fn check_native_parent(
    parent_image: &str,
    parent_is_line_job: bool,
    image: &str,
) -> anyhow::Result<()> {
    ensure!(
        !parent_is_line_job,
        "a line job is container work: it has no native retry"
    );
    ensure!(
        image == parent_image,
        "a native retry keeps the parent's build: --image must be its engine.image"
    );
    Ok(())
}

pub async fn prepare(
    opts: &Options<'_>,
    state: &State,
    curated: &dyn ObjectStore,
    reference: &dyn ObjectStore,
) -> anyhow::Result<String> {
    let mut tracked = usnm_ocr_local::ledger::Tracked::default();
    prepare_tracked(opts, state, curated, reference, &mut tracked).await
}

/// [`prepare`] with a ledger the caller keeps between jobs; the reservation refreshes it.
pub async fn prepare_tracked(
    opts: &Options<'_>,
    state: &State,
    curated: &dyn ObjectStore,
    reference: &dyn ObjectStore,
    tracked: &mut usnm_ocr_local::ledger::Tracked,
) -> anyhow::Result<String> {
    let _lock = Lock::take(opts.root)?;
    let previous = load(opts.root, opts.previous_job)?;
    ensure!(
        previous.stage == Stage::Failed && previous.bundle.is_none(),
        "only a terminal failed single-page job may be retried"
    );
    // A GHN page's line job (#1622) has no native ledger row to carry a retry's lineage. A page
    // that fails is exported again in a new plan with another page deadline: the deadline is in
    // the job's identity, so the new job and workunit don't collide with the failed one.
    ensure!(
        !crate::lines::is_ghn(&previous.job),
        "a GHN page's line job is not retried; export the page again in a new plan with another --timeout-secs"
    );
    // Nor has a Penn State page (#1592).
    ensure!(
        !crate::is_psu(&previous.job),
        "a Penn State page is not retried; export the page again in a new plan with another --timeout-secs"
    );
    if previous.retry.is_none() && previous.ledger.is_some() {
        let key = previous.job.message.key()?;
        let bytes = opts
            .handoff
            .get(&crate::claim::path(&key.doc_id()))
            .await?
            .context("missing parent claim; reconcile its queue delivery")?;
        let claim = crate::claim::Claim::load(&bytes)?;
        ensure!(
            claim.message()? == previous.job.message
                && claim.ledger == LedgerRow::from_queued(&previous.queued()?)
                && claim.ended.as_deref() == Some("dead_lettered"),
            "parent delivery is not conclusively deleted; reconcile its claim"
        );
    }
    if opts.parent_platform.is_some() {
        ensure!(
            opts.native_host.is_some()
                && opts
                    .note
                    .as_ref()
                    .is_some_and(|(reason, hosts)| *reason == Reason::PlatformReroute
                        && hosts.as_slice() == opts.native_host.as_slice()),
            "a platform re-route is a native retry (--native-host) with the platform-reroute note for that one host"
        );
        ensure!(
            previous.job.lines.is_none() && opts.image != previous.job.engine.image,
            "a platform re-route is for a page job, on a build other than the parent's"
        );
        ensure!(
            opts.timeout_secs
                .is_none_or(|secs| secs == previous.job.engine.timeout_secs),
            "a platform re-route keeps the parent's deadline"
        );
    } else {
        ensure!(
            opts.note
                .as_ref()
                .is_none_or(|(reason, _)| *reason != Reason::PlatformReroute),
            "the platform-reroute reason needs the parent's platform"
        );
    }
    if opts.native_host.is_some() {
        if opts.parent_platform.is_none() {
            check_native_parent(
                &previous.job.engine.image,
                previous.job.lines.is_some(),
                opts.image,
            )?;
        }
        native_retry_timeout(&previous.job, opts.timeout_secs)?;
    }
    let previous_dir = dir(opts.root, opts.previous_job)?;
    ensure!(
        !previous_dir.join("accepted").try_exists()?,
        "accepted output requires reconciliation, not retry"
    );
    let workunit = previous.job.workunit();
    for name in ["result.json", "text.txt", "layout.xml"] {
        ensure!(
            !opts
                .spool
                .join(format!("{workunit}__file_{name}"))
                .try_exists()?,
            "canonical or partial output requires reconciliation, not retry"
        );
    }
    let marker_path = opts.spool.join(format!("{workunit}_error"));
    let timeout_secs = previous.job.engine.timeout_secs;
    let (marker, reason) = if marker_path.try_exists()? {
        let marker = read(&marker_path, boinc::MAX_JSON)?;
        let reason = crate::terminal_reason(Some(&marker), timeout_secs);
        (Some(marker), reason)
    } else {
        let no_output = opts.spool.join(format!("{workunit}_no_output_files"));
        ensure!(
            no_output.try_exists()?,
            "no actual assimilator terminal marker"
        );
        let note = read(&no_output, boinc::MAX_JSON)?;
        (None, crate::no_output_reason(&note, timeout_secs))
    };
    let terminal = TerminalFailure::from_marker(marker.as_deref());
    ensure!(
        terminal.retryable(),
        "unknown or zero error mask is not retryable"
    );
    match opts.expected {
        ExpectedTerminal::Mask(mask) => ensure!(
            terminal.error_mask == Some(mask) && !terminal.no_output_files,
            "terminal error mask differs from reviewed value"
        ),
        ExpectedTerminal::NoOutputFiles => ensure!(
            terminal.no_output_files,
            "terminal failure differs from reviewed no-output disposition"
        ),
    }
    ensure!(
        previous.terminal.as_ref() == Some(&terminal)
            && previous.error.as_deref() == Some(reason.as_str()),
        "terminal proof is missing or changed; reconcile by collecting the actual terminal disposition"
    );
    let previous_row = previous.queued()?;
    let snapshot = Snapshot::load(state, reference).await?;
    let now = opts.now.unwrap_or_else(Utc::now);
    let mut job = previous.job.clone();
    job.v = boinc::Job::version_for(true, job.lines.is_some());
    job.attempt = job.attempt.checked_add(1).context("attempt overflow")?;
    job.retry_of = Some(previous.job.id.clone());
    job.engine.image = opts.image.into();
    if let Some(timeout_secs) = opts.timeout_secs {
        job.engine.timeout_secs = timeout_secs;
    }
    job.message.queued_at = now.to_rfc3339_opts(SecondsFormat::Micros, true);
    job.id = job.identity()?;
    job.validate()?;
    let id = job.id.clone();
    let retry = Retry {
        previous_job: opts.previous_job.into(),
        previous_attempt: previous.job.attempt,
        previous_workunit: workunit,
        previous_ledger: LedgerRow::from_queued(&previous_row),
        terminal,
        previous_error: reason,
        app_version_num: opts.app_version_num,
        reviewed_reason: opts.reviewed_reason.into(),
        native: opts.native_host.map(|target_host| NativeRetry {
            previous_image: previous.job.engine.image.clone(),
            previous_timeout_secs: previous.job.engine.timeout_secs,
            target_host,
        }),
        provenance: opts.note.as_ref().map(|(reason, hosts)| Provenance {
            retry_of: previous.job.id.clone(),
            parent_image: previous.job.engine.image.clone(),
            reason: *reason,
            target_hosts: hosts.clone(),
            parent_platform: opts.parent_platform.clone(),
        }),
    };
    let child_dir = dir(opts.root, &id)?;
    let mut record = if child_dir.join("record.json").try_exists()? {
        let child = load(opts.root, &id)?;
        job.message.queued_at = child.job.message.queued_at.clone();
        ensure!(
            child.retry.as_ref() == Some(&retry) && child.job == job && child.plan == previous.plan,
            "existing retry differs; reconcile the exact prior reservation"
        );
        child
    } else {
        let next = usnm_ocr_local::boinc::next_attempt(
            &previous_row,
            now,
            &format!("boinc-{}", &job.id[..12]),
        )?;
        let child = Record {
            job,
            plan: previous.plan.clone(),
            stage: Stage::Prepared,
            stamp: now.format("%Y%m%dT%H%M%S%6fZ").to_string(),
            error: None,
            terminal: None,
            retry: Some(retry),
            ledger: Some(LedgerRow::from_queued(&next)),
            bundle: None,
            unbundled: None,
            left_bundle: None,
            held: None,
            origin: None,
            engine_failure: None,
            result_exit_status: None,
            // A column-cut re-read's retry is the same re-read (#2122).
            reread: previous.reread.clone(),
            exporter_build: crate::gate::exporter_build(),
        };
        validate(&child)?;
        child
    };
    if matches!(record.stage, Stage::Prepared | Stage::Reserved) {
        // The parent's page, or once that is freed the kept copy of the same scan (#2508).
        let scan = crate::kept::job_page(&previous_dir, &record.job)?;
        ensure!(
            scan.len() as u64 == record.job.scan.bytes
                && boinc::sha256(&scan) == record.job.scan.sha256,
            "original cached scan changed"
        );
        // A line job's sidecars go with it (#1621): its import merges against them. Copied
        // again on a resumed preparation, checked each time.
        if record.job.lines.is_some() {
            crate::lines::copy_sidecars(&previous_dir, &child_dir)?;
        }
        let expected = record.queued()?;
        usnm_ocr_local::boinc::retry_tracked(
            state,
            curated,
            &snapshot,
            &previous_row,
            &expected,
            &previous.job.message,
            tracked,
            |next| {
                ensure!(
                    record.stage == Stage::Prepared,
                    "reserved retry lost its reservation; reconcile"
                );
                record.job.message.queued_at =
                    next.queued_at.to_rfc3339_opts(SecondsFormat::Micros, true);
                record.stamp = next.queued_at.format("%Y%m%dT%H%M%S%6fZ").to_string();
                record.ledger = Some(LedgerRow::from_queued(next));
                validate(&record)?;
                atomic(&child_dir.join("page"), &scan)?;
                atomic(
                    &child_dir.join("request.json"),
                    &serde_json::to_vec_pretty(&record.job)?,
                )?;
                save(opts.root, &record)
            },
        )
        .await?;
        record.stage = Stage::Reserved;
        save(opts.root, &record)?;
    }
    ensure!(
        record.stage != Stage::Submitting && record.stage != Stage::Failed,
        "existing retry is uncertain or failed; reconcile or explicitly review that child job"
    );
    Ok(id)
}

/// Where the receipt of a retry job's dead letter is. It lies beside the letter's `.sent` mark, so
/// both last as long: until the archive moves the settled job's directory. A job made again with
/// the same id then starts without either.
fn receipt_path(job_id: &str) -> String {
    format!("dispatch/jobs/{job_id}/retry-deadletter-receipt.json")
}

/// Explicit cohorts and retries have no queue claim to release. Publish their own
/// terminal event, never end or delete the parent's (possibly newer) claim.
pub async fn dead_letter(
    record: &Record,
    handoff: &dyn ObjectStore,
    queue: &dyn Queue,
) -> anyhow::Result<crate::claim::DeadLettered> {
    record.job.validate()?;
    validate(record)?;
    ensure!(
        (record.retry.is_some() || record.ledger.is_none())
            && record.bundle.is_none()
            && record.stage == Stage::Failed
            && record.terminal.is_some(),
        "claimless single-page job has no collected terminal failure"
    );
    // The reason and, when the journal has one, the engine failure's class (#1869). `collect`
    // sets both with the first terminal proof and never again, so the letter stays the same.
    let error = crate::failed_result::dead_letter_error(
        record.error.as_deref().context("missing terminal error")?,
        record.engine_failure.as_ref(),
    );
    let from = match record.job.message.reason {
        usnm_ocr_contract::message::Reason::User => PRIORITY,
        usnm_ocr_contract::message::Reason::Bulk => BULK,
    };
    let mut letter = DeadLetter::new(
        from,
        &record.job.id,
        Some(&record.job.message),
        Cause::Permanent,
        None,
        None,
        &error,
        1,
        "usnm-boinc",
    );
    letter.validate()?;
    let path = format!("dispatch/jobs/{}/retry-deadletter.json", record.job.id);
    if !handoff
        .put_new(&path, serde_json::to_vec(&letter)?, "application/json")
        .await?
    {
        let saved: DeadLetter = serde_json::from_slice(
            &handoff
                .get(&path)
                .await?
                .context("retry dead letter vanished")?,
        )?;
        letter.at = saved.at.clone();
        ensure!(saved == letter, "retry dead letter changed");
    }
    letter.validate()?;
    let text = letter.encode();
    let digest = boinc::sha256(text.as_bytes()).into_bytes();
    let sent = format!("{path}.sent");
    if let Some(receipt) = handoff.get(&sent).await? {
        ensure!(receipt == digest, "retry dead-letter receipt changed");
        return Ok(crate::claim::DeadLettered::Already);
    }
    // As for a claim's dead letter, a receipt written before the send stops a second copy
    // (#1698). `.sent` stays the proof that it went, also for older images.
    let receipt = receipt_path(&record.job.id);
    let what = format!("job {}", record.job.id);
    let recorded = crate::claim::send_dead_letter(handoff, queue, &receipt, &letter, &what).await?;
    let marked = handoff.put_new(&sent, digest.clone(), "text/plain").await;
    let new = match (marked, recorded) {
        (Ok(new), _) => new,
        (Err(e), Ok(())) => return Err(e.into()),
        (Err(e), Err(receipt)) => {
            bail!("{e}; the dead letter went, but that was not recorded: {receipt}")
        }
    };
    if !new {
        ensure!(
            handoff.get(&sent).await?.as_ref() == Some(&digest),
            "retry dead-letter receipt differs"
        );
    }
    Ok(crate::claim::DeadLettered::Done)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;
    use usnm_ocr_contract::boinc::Job;
    use usnm_ocr_local::ledger;
    use usnm_state::docs::MemoryDocs;
    use usnm_store::queue::DEADLETTER;

    #[test]
    fn a_native_retry_keeps_the_build_and_is_never_for_a_line_job() {
        let image = format!("sha256:{}", "b".repeat(64));
        assert!(check_native_parent(&image, false, &image).is_ok());
        assert!(check_native_parent(&image, false, "sha256:other").is_err());
        assert!(check_native_parent(&image, true, &image).is_err());
    }

    #[test]
    fn a_native_retry_lengthens_the_deadline_of_a_cpu_limit_failure_and_repeats_any_other_once() {
        let mut job = crate::bundle::work::tests::job(1);
        job.engine.timeout_secs = 1800;
        // A first failure: longer for a CPU-limit failure, the same otherwise.
        assert_eq!(native_retry_timeout(&job, Some(3600)).unwrap(), 3600);
        assert_eq!(native_retry_timeout(&job, None).unwrap(), 1800);
        assert_eq!(native_retry_timeout(&job, Some(1800)).unwrap(), 1800);
        assert!(native_retry_timeout(&job, Some(3601)).is_err());
        assert!(native_retry_timeout(&job, Some(600)).is_err());
        // A retry's own failure is retried again only with a longer deadline.
        job.attempt = 1;
        assert_eq!(native_retry_timeout(&job, Some(3600)).unwrap(), 3600);
        assert!(native_retry_timeout(&job, None).is_err());
        assert!(native_retry_timeout(&job, Some(1800)).is_err());
        // At the largest deadline there is nothing longer, first attempt or not.
        for attempt in [0, 1] {
            job.attempt = attempt;
            job.engine.timeout_secs = 3600;
            assert!(native_retry_timeout(&job, Some(3600)).is_err());
            assert!(native_retry_timeout(&job, None).is_err());
        }
    }

    /// While `broken`, refuses a queue's sends, a store's `.sent` marks and, with `receipts`
    /// too, a new state in an existing receipt.
    #[derive(Debug)]
    struct Unreliable<T> {
        inner: T,
        broken: bool,
        receipts: bool,
    }
    #[async_trait::async_trait]
    impl Queue for Unreliable<usnm_store::queue::LocalQueue> {
        async fn receive(
            &self,
            queue: &str,
            visibility: std::time::Duration,
        ) -> anyhow::Result<Option<usnm_store::queue::Received>> {
            self.inner.receive(queue, visibility).await
        }
        async fn delete(&self, msg: &usnm_store::queue::Received) -> anyhow::Result<()> {
            self.inner.delete(msg).await
        }
        async fn send(&self, queue: &str, text: &str) -> anyhow::Result<()> {
            ensure!(!self.broken, "send: queue is full");
            self.inner.send(queue, text).await
        }
        async fn approximate_count(&self, queue: &str) -> anyhow::Result<u64> {
            self.inner.approximate_count(queue).await
        }
    }
    #[async_trait::async_trait]
    impl ObjectStore for Unreliable<Arc<dyn ObjectStore>> {
        async fn get(&self, path: &str) -> Result<Option<Vec<u8>>, usnm_store::StoreError> {
            self.inner.get(path).await
        }
        async fn put_new(
            &self,
            path: &str,
            body: Vec<u8>,
            content_type: &str,
        ) -> Result<bool, usnm_store::StoreError> {
            if self.broken && path.ends_with(".sent") {
                return Err(usnm_store::StoreError::Io("mark not written".into()));
            }
            self.inner.put_new(path, body, content_type).await
        }
        async fn put(
            &self,
            path: &str,
            body: Vec<u8>,
            content_type: &str,
        ) -> Result<(), usnm_store::StoreError> {
            if self.broken && self.receipts {
                return Err(usnm_store::StoreError::Io("receipt not written".into()));
            }
            self.inner.put(path, body, content_type).await
        }
        async fn list(&self, prefix: &str) -> Result<Vec<String>, usnm_store::StoreError> {
            self.inner.list(prefix).await
        }
    }

    fn failed_job() -> Record {
        let job: Job = serde_json::from_str(include_str!(
            "../../usnm-ocr-contract/src/fixtures/boinc-tesseract.json"
        ))
        .unwrap();
        Record {
            job,
            plan: "reviewed-retry".into(),
            stage: Stage::Failed,
            stamp: "prior".into(),
            error: Some("BOINC workunit failed for good".into()),
            terminal: Some(TerminalFailure::from_marker(Some(b"0x2\n"))),
            retry: None,
            ledger: None,
            bundle: None,
            unbundled: None,
            left_bundle: None,
            held: None,
            origin: None,
            engine_failure: None,
            result_exit_status: None,
            reread: None,
            exporter_build: None,
        }
    }

    #[tokio::test]
    async fn a_retry_dead_letter_that_went_unrecorded_is_not_sent_again() {
        use crate::claim::DeadLettered;
        let record = failed_job();
        for receipts in [false, true] {
            let temp = tempfile::tempdir().unwrap();
            let handoff = usnm_store::open(temp.path().join("handoff").to_str().unwrap()).unwrap();
            let queue = usnm_store::queue::LocalQueue::new(temp.path().join("queue"));
            let store = Unreliable {
                inner: handoff.clone(),
                broken: true,
                receipts,
            };
            let error = dead_letter(&record, &store, &queue).await.unwrap_err();
            let error = error.to_string();
            assert!(error.contains("mark not written"), "{error}");
            assert_eq!(error.contains("receipt not written"), receipts, "{error}");
            let next = dead_letter(&record, handoff.as_ref(), &queue).await;
            if receipts {
                // Nothing says that it went, so an operator looks and says so.
                let error = next.unwrap_err().to_string();
                assert!(error.contains("may have been sent"), "{error}");
                let path = receipt_path(&record.job.id);
                let receipt = String::from_utf8(handoff.get(&path).await.unwrap().unwrap());
                let settled = receipt.unwrap().replace("\"sending\"", "\"sent\"");
                handoff
                    .put(&path, settled.into_bytes(), "application/json")
                    .await
                    .unwrap();
                let done = dead_letter(&record, handoff.as_ref(), &queue).await;
                assert_eq!(done.unwrap(), DeadLettered::Done);
            } else {
                assert_eq!(next.unwrap(), DeadLettered::Done);
            }
            let again = dead_letter(&record, handoff.as_ref(), &queue).await;
            assert_eq!(again.unwrap(), DeadLettered::Already);
            assert_eq!(queue.approximate_count(DEADLETTER).await.unwrap(), 1);
        }
    }

    #[tokio::test]
    async fn a_job_made_again_after_its_archive_sends_its_own_dead_letter() {
        use crate::claim::DeadLettered;
        let mut record = failed_job();
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().join("handoff");
        let handoff = usnm_store::open(root.to_str().unwrap()).unwrap();
        let queue = usnm_store::queue::LocalQueue::new(temp.path().join("queue"));
        let first = dead_letter(&record, handoff.as_ref(), &queue).await;
        assert_eq!(first.unwrap(), DeadLettered::Done);
        // The archive moves the job's directory; everything the step wrote has to be in it.
        let jobs = format!("dispatch/jobs/{}", record.job.id);
        let written = handoff.list("dispatch").await.unwrap();
        assert!(
            written.contains(&receipt_path(&record.job.id)),
            "{written:?}"
        );
        assert!(written.iter().all(|p| p.starts_with(&jobs)), "{written:?}");
        assert!(handoff.list("claims").await.unwrap().is_empty());
        std::fs::rename(root.join(&jobs), temp.path().join("archived")).unwrap();
        // The id leaves out when the page was queued, so the job made again has the same one.
        let id = record.job.id.clone();
        record.job.message.queued_at = "2026-12-31T00:00:00.000000Z".into();
        assert_eq!(record.job.identity().unwrap(), id);
        let second = dead_letter(&record, handoff.as_ref(), &queue).await;
        assert_eq!(second.unwrap(), DeadLettered::Done);
        assert_eq!(queue.approximate_count(DEADLETTER).await.unwrap(), 2);
    }

    #[tokio::test]
    async fn a_retry_dead_letter_the_queue_refused_is_sent_by_the_next_try() {
        let record = failed_job();
        let temp = tempfile::tempdir().unwrap();
        let handoff = usnm_store::open(temp.path().join("handoff").to_str().unwrap()).unwrap();
        let queue = |broken| Unreliable {
            inner: usnm_store::queue::LocalQueue::new(temp.path().join("queue")),
            broken,
            receipts: false,
        };
        for _ in 0..2 {
            let refused = dead_letter(&record, handoff.as_ref(), &queue(true)).await;
            let error = refused.unwrap_err().to_string();
            assert!(error.contains("queue is full"), "{error}");
        }
        let queue = queue(false);
        assert_eq!(
            dead_letter(&record, handoff.as_ref(), &queue)
                .await
                .unwrap(),
            crate::claim::DeadLettered::Done
        );
        assert_eq!(queue.approximate_count(DEADLETTER).await.unwrap(), 1);
    }

    #[tokio::test]
    async fn reviewed_retry_is_idempotent_pins_worker_and_never_resubmits_uncertain_work() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().join("jobs-root");
        let spool = temp.path().join("spool");
        std::fs::create_dir(&spool).unwrap();
        let curated = usnm_store::open(temp.path().join("curated").to_str().unwrap()).unwrap();
        let reference = usnm_store::open(temp.path().join("reference").to_str().unwrap()).unwrap();
        let state = State::new(Arc::new(MemoryDocs::default()));
        state.set_current_version("v1").await.unwrap();
        reference.put_new("v1/batches.json", br#"[{"batch":"test_batch","curated":{"version":1,"parts":[],"counts":"","pages":1,"ok_pages":1,"lccns":["sn00000001"],"source_sha256":"","first":"","last":""}}]"#.to_vec(), "application/json").await.unwrap();
        reference
            .put_new(
                "v1/titles.json",
                br#"[{"lccn":"sn00000001","languages":["eng"]}]"#.to_vec(),
                "application/json",
            )
            .await
            .unwrap();
        let mut job: Job = serde_json::from_str(include_str!(
            "../../usnm-ocr-contract/src/fixtures/boinc-tesseract.json"
        ))
        .unwrap();
        let page = b"cached scan";
        job.scan.bytes = page.len() as u64;
        job.scan.sha256 = boinc::sha256(page);
        job.id = job.identity().unwrap();
        let terminal_error = crate::terminal_reason(Some(b"0x2\n"), job.engine.timeout_secs);
        let parent = Record {
            job,
            plan: "reviewed-retry".into(),
            stage: Stage::Failed,
            stamp: "prior".into(),
            error: Some(terminal_error),
            terminal: Some(TerminalFailure::from_marker(Some(b"0x2\n"))),
            retry: None,
            ledger: None,
            bundle: None,
            unbundled: None,
            left_bundle: None,
            held: None,
            origin: None,
            engine_failure: None,
            result_exit_status: None,
            reread: None,
            exporter_build: None,
        };
        save(&root, &parent).unwrap();
        let parent_path = dir(&root, &parent.job.id).unwrap();
        atomic(&parent_path.join("page"), page).unwrap();
        atomic(
            &spool.join(format!("{}_error", parent.job.workunit())),
            b"0x2\n",
        )
        .unwrap();
        let original = std::fs::read(parent_path.join("record.json")).unwrap();
        let previous = parent.queued().unwrap();
        let parent_events = usnm_store::queue::LocalQueue::new(temp.path().join("parent-events"));
        assert_eq!(
            dead_letter(&parent, curated.as_ref(), &parent_events)
                .await
                .unwrap(),
            crate::claim::DeadLettered::Done
        );
        assert_eq!(
            dead_letter(&parent, curated.as_ref(), &parent_events)
                .await
                .unwrap(),
            crate::claim::DeadLettered::Already
        );
        assert_eq!(
            parent_events.approximate_count(DEADLETTER).await.unwrap(),
            1
        );
        let envelope = parent_events
            .receive(DEADLETTER, std::time::Duration::from_secs(60))
            .await
            .unwrap()
            .unwrap();
        let event = usnm_ocr_contract::message::decode_dead_letter(&envelope.text).unwrap();
        assert_eq!(event.message.as_ref(), Some(&parent.job.message));
        ledger::write_queued(
            curated.as_ref(),
            std::slice::from_ref(&previous),
            previous.queued_at,
            "prior",
        )
        .await
        .unwrap();
        let at = previous.queued_at + chrono::Duration::minutes(1);
        ledger::write_outcomes(
            curated.as_ref(),
            &[ledger::Outcome {
                doc_id: previous.doc_id.clone(),
                outcome: ledger::DEAD_LETTERED.into(),
                cause: Some("permanent".into()),
                kind: None,
                source: "prior-dead-letter".into(),
                at,
                run: "prior".into(),
                message_sha256: Some(boinc::sha256(
                    &serde_json::to_vec(&parent.job.message).unwrap(),
                )),
            }],
            at,
            "prior",
        )
        .await
        .unwrap();
        let image = format!("sha256:{}", "b".repeat(64));
        let mut opts = Options {
            root: &root,
            spool: &spool,
            previous_job: &parent.job.id,
            expected: ExpectedTerminal::Mask(2),
            app_version_num: 27,
            image: &image,
            reviewed_reason: "reviewed terminal marker and settled native row",
            timeout_secs: None,
            note: None,
            now: None,
            native_host: None,
            parent_platform: None,
            handoff: curated.as_ref(),
        };
        for stage in [Stage::Submitted, Stage::Submitting] {
            let mut nonterminal = parent.clone();
            nonterminal.stage = stage;
            save(&root, &nonterminal).unwrap();
            assert!(prepare(&opts, &state, curated.as_ref(), reference.as_ref())
                .await
                .is_err());
        }
        let mut missing_proof = parent.clone();
        missing_proof.terminal = None;
        save(&root, &missing_proof).unwrap();
        assert!(prepare(&opts, &state, curated.as_ref(), reference.as_ref())
            .await
            .is_err());
        // How the engine ended (#1869) is read and kept, and an unknown class is refused.
        let mut with_failure = parent.clone();
        with_failure.engine_failure = Some(usnm_ocr_worker::engine::EngineFailure {
            class: "signal".into(),
            exit_status: None,
            signal: Some(11),
            stderr_tail: Some("Segmentation fault".into()),
        });
        save(&root, &with_failure).unwrap();
        assert_eq!(
            crate::load(&root, &parent.job.id).unwrap().engine_failure,
            with_failure.engine_failure
        );
        with_failure.engine_failure.as_mut().unwrap().class = "crashed".into();
        save(&root, &with_failure).unwrap();
        assert!(crate::load(&root, &parent.job.id).is_err());
        save(&root, &parent).unwrap();
        let partial = spool.join(format!("{}__file_text.txt", parent.job.workunit()));
        atomic(&partial, b"partial output").unwrap();
        assert!(prepare(&opts, &state, curated.as_ref(), reference.as_ref())
            .await
            .is_err());
        std::fs::remove_file(partial).unwrap();
        let marker = spool.join(format!("{}_error", parent.job.workunit()));
        for content in [b"broken".as_slice(), b"0x0\n", b"0x4\n"] {
            atomic(&marker, content).unwrap();
            let before = std::fs::read(parent_path.join("record.json")).unwrap();
            assert!(crate::collect(
                &root,
                &spool,
                &parent.job.id,
                curated.as_ref(),
                reference.as_ref()
            )
            .await
            .is_err());
            assert_eq!(
                std::fs::read(parent_path.join("record.json")).unwrap(),
                before
            );
            assert!(prepare(&opts, &state, curated.as_ref(), reference.as_ref())
                .await
                .is_err());
        }
        atomic(&marker, b"0x2\n").unwrap();
        opts.expected = ExpectedTerminal::Mask(4);
        assert!(prepare(&opts, &state, curated.as_ref(), reference.as_ref())
            .await
            .is_err());
        opts.expected = ExpectedTerminal::Mask(2);
        let mut queue_parent = parent.clone();
        queue_parent.ledger = Some(LedgerRow::from_queued(&previous));
        save(&root, &queue_parent).unwrap();
        let claim_key = crate::claim::path(&previous.doc_id);
        assert!(prepare(&opts, &state, curated.as_ref(), reference.as_ref())
            .await
            .is_err());
        for ended in [None, Some("dead_letter_lease_lost"), Some("lease_lost")] {
            let claim = crate::claim::Claim {
                v: crate::claim::VERSION,
                queue: BULK.into(),
                message_id: "parent".into(),
                pop_receipt: "old-receipt".into(),
                dequeue_count: 1,
                text: parent.job.message.encode(),
                claimed_at: at.to_rfc3339(),
                lease_until: at.to_rfc3339(),
                ledger: LedgerRow::from_queued(&previous),
                ended: ended.map(str::to_owned),
            };
            curated
                .put(
                    &claim_key,
                    serde_json::to_vec(&claim).unwrap(),
                    "application/json",
                )
                .await
                .unwrap();
            assert!(prepare(&opts, &state, curated.as_ref(), reference.as_ref())
                .await
                .is_err());
        }
        save(&root, &parent).unwrap();
        assert_eq!(crate::records(&root).unwrap().len(), 1);
        // #1919: a native retry keeps the parent's build and needs a longer deadline.
        let parent_image = parent.job.engine.image.clone();
        opts.native_host = Some(13);
        opts.timeout_secs = Some(3600);
        assert!(
            prepare(&opts, &state, curated.as_ref(), reference.as_ref())
                .await
                .is_err(),
            "another build"
        );
        opts.image = &parent_image;
        opts.timeout_secs = Some(parent.job.engine.timeout_secs - 1);
        assert!(
            prepare(&opts, &state, curated.as_ref(), reference.as_ref())
                .await
                .is_err(),
            "a shorter deadline"
        );
        assert_eq!(crate::records(&root).unwrap().len(), 1);
        // #1919: a platform re-route is a native retry for one host with its note; the reason
        // never goes without the platform, and the platform never without the reason.
        opts.image = &image;
        opts.timeout_secs = None;
        opts.parent_platform = Some("windows_x86_64".into());
        for note in [
            None,
            Some((Reason::SlowClass, vec![13])),
            Some((Reason::PlatformReroute, vec![9])),
        ] {
            opts.note = note;
            assert!(
                prepare(&opts, &state, curated.as_ref(), reference.as_ref())
                    .await
                    .is_err(),
                "{:?}",
                opts.note
            );
        }
        opts.note = Some((Reason::PlatformReroute, vec![13]));
        opts.timeout_secs = Some(parent.job.engine.timeout_secs + 600);
        assert!(
            prepare(&opts, &state, curated.as_ref(), reference.as_ref())
                .await
                .is_err(),
            "another deadline"
        );
        opts.timeout_secs = None;
        opts.parent_platform = None;
        opts.note = Some((Reason::PlatformReroute, vec![13]));
        assert!(
            prepare(&opts, &state, curated.as_ref(), reference.as_ref())
                .await
                .is_err(),
            "the reason without the platform"
        );
        opts.note = None;
        assert_eq!(crate::records(&root).unwrap().len(), 1);
        opts.native_host = None;
        opts.image = &image;
        opts.timeout_secs = None;
        // #1159: a page that ran out of time is retried with a longer deadline, within a job's.
        opts.timeout_secs = Some(3601);
        assert!(prepare(&opts, &state, curated.as_ref(), reference.as_ref())
            .await
            .is_err());
        assert_eq!(crate::records(&root).unwrap().len(), 1);
        opts.timeout_secs = Some(3600);
        let id = prepare(&opts, &state, curated.as_ref(), reference.as_ref())
            .await
            .unwrap();
        assert_ne!(id, parent.job.id);
        assert_eq!(load(&root, &id).unwrap().job.engine.timeout_secs, 3600);
        assert_eq!(parent.job.engine.timeout_secs, 1200);
        // A resumed retry gives the same deadline; another one is another child, refused.
        for other in [None, Some(1800)] {
            opts.timeout_secs = other;
            assert!(prepare(&opts, &state, curated.as_ref(), reference.as_ref())
                .await
                .is_err());
        }
        assert_eq!(crate::records(&root).unwrap().len(), 2);
        opts.timeout_secs = Some(3600);
        assert_eq!(
            prepare(&opts, &state, curated.as_ref(), reference.as_ref())
                .await
                .unwrap(),
            id
        );
        let child = load(&root, &id).unwrap();
        assert_eq!(child.job.attempt, 1);
        assert_eq!(child.job.retry_of.as_ref(), Some(&parent.job.id));
        assert_eq!(child.job.engine.image, image);
        assert_eq!(child.retry.as_ref().unwrap().terminal.error_mask, Some(2));
        assert_eq!(
            std::fs::read(parent_path.join("record.json")).unwrap(),
            original
        );
        let mut interrupted = child.clone();
        interrupted.stage = Stage::Prepared;
        save(&root, &interrupted).unwrap();
        assert_eq!(
            prepare(&opts, &state, curated.as_ref(), reference.as_ref())
                .await
                .unwrap(),
            id
        );
        let mut changed = child.clone();
        changed.ledger.as_mut().unwrap().request_day = Some("2020-01-01".into());
        assert!(validate(&changed).is_err());
        changed = child.clone();
        changed.retry.as_mut().unwrap().previous_attempt += 1;
        assert!(validate(&changed).is_err());
        // #1919: a queue-fed page's journal names the controller plan, its ledger row the batch's.
        let mut queue_fed = child.clone();
        queue_fed.plan = "native-feed-4".into();
        validate(&queue_fed).unwrap();
        // #1919: a native page read again on another build keeps where it came from.
        let platform_image = format!("sha256:{}", "f".repeat(64));
        let mut cross = child.clone();
        {
            let retry = cross.retry.as_mut().unwrap();
            retry.native = Some(NativeRetry {
                previous_image: platform_image.clone(),
                previous_timeout_secs: 1200,
                target_host: 13,
            });
            retry.provenance = Some(Provenance {
                retry_of: parent.job.id.clone(),
                parent_image: platform_image,
                reason: Reason::PlatformReroute,
                target_hosts: vec![13],
                parent_platform: Some("windows_x86_64".into()),
            });
        }
        cross.job.engine.timeout_secs = 1200;
        validate(&cross).unwrap();
        let noted = cross
            .retry
            .as_ref()
            .unwrap()
            .provenance
            .as_ref()
            .unwrap()
            .alto_note(
                r#"<alto xmlns="http://www.loc.gov/standards/alto/ns-v3#"><Description><sourceImageInformation><fileName>x</fileName></sourceImageInformation></Description></alto>"#,
            )
            .unwrap();
        assert!(noted.contains(
            "<fileIdentifier fileIdentifierLocation=\"usnm_parent_platform\">windows_x86_64</fileIdentifier>"
        ));
        assert!(noted.contains("usnm_retry_reason\">platform-reroute<"));
        for (name, mutate) in [
            (
                "no platform",
                (|r: &mut Retry| r.provenance.as_mut().unwrap().parent_platform = None)
                    as fn(&mut Retry),
            ),
            ("bad platform", |r| {
                r.provenance.as_mut().unwrap().parent_platform = Some("Windows 64".into())
            }),
            ("a platform on a container retry", |r| r.native = None),
            ("another build, no platform", |r| {
                r.provenance = None;
            }),
            ("slow-class with a platform", |r| {
                r.provenance.as_mut().unwrap().reason = Reason::SlowClass
            }),
            ("another build in the note", |r| {
                r.provenance.as_mut().unwrap().parent_image = format!("sha256:{}", "e".repeat(64))
            }),
            ("another host in the note", |r| {
                r.provenance.as_mut().unwrap().target_hosts = vec![9]
            }),
        ] {
            let mut bad = cross.clone();
            mutate(bad.retry.as_mut().unwrap());
            assert!(validate(&bad).is_err(), "{name}");
        }
        // The reason without a platform, a child on the parent's own build, and another deadline.
        let mut bad = child.clone();
        bad.retry.as_mut().unwrap().provenance = Some(Provenance {
            retry_of: parent.job.id.clone(),
            parent_image: parent.job.engine.image.clone(),
            reason: Reason::PlatformReroute,
            target_hosts: vec![],
            parent_platform: None,
        });
        assert!(validate(&bad).is_err(), "the reason on a container retry");
        let mut bad = cross.clone();
        bad.job.engine.image = bad
            .retry
            .as_ref()
            .unwrap()
            .native
            .as_ref()
            .unwrap()
            .previous_image
            .clone();
        assert!(validate(&bad).is_err(), "the parent's own build");
        let mut bad = cross.clone();
        bad.job.engine.timeout_secs = 3600;
        assert!(validate(&bad).is_err(), "another deadline");

        let project = temp.path().join("project");
        std::fs::create_dir_all(project.join("bin")).unwrap();
        for (name, body) in [
            (
                "dir_hier_path",
                "#!/bin/sh\nprintf '%s/download/%s\\n' \"$PWD\" \"$1\"\n",
            ),
            (
                "create_work",
                "#!/bin/sh\nprintf '%s\\n' \"$@\" >> attempted-args\nexit 1\n",
            ),
        ] {
            let path = project.join("bin").join(name);
            usnm_test_support::write_executable(&path, body).unwrap();
        }
        assert!(crate::submit::submit(&root, &project, &id).await.is_err());
        assert_eq!(load(&root, &id).unwrap().stage, Stage::Reserved);
        assert!(!project.join("attempted-args").exists());
        let expected = child.queued().unwrap();
        let locked_state = &state;
        let guarded = usnm_ocr_local::boinc::with_retry_reservation(
            &state,
            curated.as_ref(),
            &expected,
            |lease| async move {
                lease.check()?;
                assert!(locked_state
                    .lock(
                        "ocr-sync",
                        "competing-enqueue",
                        chrono::Duration::seconds(60)
                    )
                    .await
                    .is_err());
                Err::<(), _>(anyhow::anyhow!("test submission failed"))
            },
        )
        .await;
        assert!(format!("{:#}", guarded.unwrap_err()).contains("test submission failed"));
        state
            .lock("ocr-sync", "after-failure", chrono::Duration::seconds(60))
            .await
            .unwrap();
        state.unlock("ocr-sync", "after-failure").await.unwrap();
        let mut replacement = previous.clone();
        replacement.queued_at = expected.queued_at + chrono::Duration::seconds(1);
        replacement.retry_message_at = Some(replacement.queued_at);
        ledger::write_queued(
            curated.as_ref(),
            &[replacement.clone()],
            replacement.queued_at,
            "ordinary-replacement",
        )
        .await
        .unwrap();
        let native = crate::submit::RetryNative::new(&state, curated.as_ref());
        let error = crate::submit::submit_checked(&root, &project, &id, None, Some(&native))
            .await
            .unwrap_err();
        assert!(
            format!("{error:#}").contains("exact outstanding reservation"),
            "{error:#}"
        );
        // A batch refuses the replaced reservation too, and names the job. It doesn't wait for the
        // lock or the lease it holds itself.
        let error = crate::submit::submit_retries(
            &root,
            &project,
            std::slice::from_ref(&id),
            None,
            &native,
        )
        .await
        .unwrap_err();
        assert!(
            format!("{error:#}").contains("exact outstanding reservation")
                && format!("{error:#}").contains(&format!("submit stopped at {id}")),
            "{error:#}"
        );
        // A first attempt in a batch is refused, alone or not, and the job after it isn't tried.
        for ids in [
            vec![parent.job.id.clone()],
            vec![parent.job.id.clone(), id.clone()],
        ] {
            let error = crate::submit::submit_retries(&root, &project, &ids, None, &native)
                .await
                .unwrap_err();
            let error = format!("{error:#}");
            assert!(
                error.contains(&format!("submit stopped at {}", parent.job.id))
                    && error.contains("this is a first attempt"),
                "{error}"
            );
        }
        assert_eq!(load(&root, &id).unwrap().stage, Stage::Reserved);
        assert!(!project.join("attempted-args").exists());
        interrupted.stage = Stage::Submitting;
        save(&root, &interrupted).unwrap();
        assert!(prepare(&opts, &state, curated.as_ref(), reference.as_ref())
            .await
            .is_err());
        assert!(crate::submit::submit(&root, &project, &id).await.is_err());
        assert!(!project.join("attempted-args").exists());
        atomic(
            &spool.join(format!("{}_error", child.job.workunit())),
            b"0x4\n",
        )
        .unwrap();
        // What the server read about the failed result (#1869) is saved with the first proof.
        let failed_result = spool.join(crate::failed_result::spool_name(&child.job.workunit()));
        atomic(
            &failed_result,
            br#"{"exit_status":1,"engine_failure":{"class":"signal","signal":11,"stderr_tail":"Segmentation fault"}}"#,
        )
        .unwrap();
        assert!(
            crate::collect(&root, &spool, &id, curated.as_ref(), reference.as_ref())
                .await
                .is_err()
        );
        let failed = load(&root, &id).unwrap();
        assert_eq!(failed.result_exit_status, Some(1));
        let failure = failed.engine_failure.clone().unwrap();
        assert_eq!(
            (failure.class.as_str(), failure.signal),
            ("signal", Some(11))
        );
        assert_eq!(
            failed.terminal,
            Some(TerminalFailure::from_marker(Some(b"0x4\n")))
        );
        assert_eq!(
            failed.error,
            Some(crate::terminal_reason(
                Some(b"0x4\n"),
                child.job.engine.timeout_secs
            ))
        );
        // A second collection keeps the first: another failed result changes nothing.
        atomic(
            &failed_result,
            br#"{"exit_status":9,"engine_failure":{"class":"memory"}}"#,
        )
        .unwrap();
        assert!(
            crate::collect(&root, &spool, &id, curated.as_ref(), reference.as_ref())
                .await
                .is_err()
        );
        assert_eq!(
            serde_json::to_value(load(&root, &id).unwrap()).unwrap(),
            serde_json::to_value(&failed).unwrap()
        );
        let handoff = usnm_store::open(temp.path().join("handoff").to_str().unwrap()).unwrap();
        let queue = usnm_store::queue::LocalQueue::new(temp.path().join("queue"));
        assert_eq!(
            dead_letter(&failed, handoff.as_ref(), &queue)
                .await
                .unwrap(),
            crate::claim::DeadLettered::Done
        );
        assert_eq!(
            dead_letter(&failed, handoff.as_ref(), &queue)
                .await
                .unwrap(),
            crate::claim::DeadLettered::Already
        );
        assert_eq!(queue.approximate_count(DEADLETTER).await.unwrap(), 1);
        let event = queue
            .receive(DEADLETTER, std::time::Duration::from_secs(60))
            .await
            .unwrap()
            .unwrap();
        let event = usnm_ocr_contract::message::decode_dead_letter(&event.text).unwrap();
        assert!(event.error.contains("error mask 0x4 "));
        // The dead letter names the class and none of the private details.
        assert!(
            event.error.ends_with("; engine failure class signal")
                && !event.error.contains("Segmentation"),
            "{}",
            event.error
        );
        assert_eq!(event.message, Some(child.job.message.clone()));
        assert!(handoff
            .get(&crate::claim::path(&previous.doc_id))
            .await
            .unwrap()
            .is_none());
    }

    #[test]
    fn terminal_masks_preserve_unknown_zero_and_actual_no_output_dispositions() {
        for marker in [Some(&b"broken"[..]), Some(&b"0x0"[..])] {
            assert!(!TerminalFailure::from_marker(marker).retryable());
        }
        assert!(TerminalFailure::from_marker(None).no_output_files);
        assert!(TerminalFailure::from_marker(None).retryable());
        let terminal = TerminalFailure::from_marker(Some(b"0x2\n"));
        assert_eq!(terminal.error_mask, Some(2));
        assert!(!terminal.no_output_files);
        assert_eq!(terminal.marker_sha256, Some(boinc::sha256(b"0x2\n")));
    }

    /// A line job's retry carries its sidecars (#1621), checked, also when preparation resumes.
    #[tokio::test]
    async fn a_line_jobs_retry_carries_its_sidecars() {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path().join("jobs-root");
        let spool = temp.path().join("spool");
        std::fs::create_dir(&spool).unwrap();
        let curated = usnm_store::open(temp.path().join("curated").to_str().unwrap()).unwrap();
        let reference = usnm_store::open(temp.path().join("reference").to_str().unwrap()).unwrap();
        let state = State::new(Arc::new(MemoryDocs::default()));
        state.set_current_version("v1").await.unwrap();
        reference.put_new("v1/batches.json", br#"[{"batch":"test_batch","curated":{"version":1,"parts":[],"counts":"","pages":1,"ok_pages":1,"lccns":["sn00000001"],"source_sha256":"","first":"","last":""}}]"#.to_vec(), "application/json").await.unwrap();
        reference
            .put_new(
                "v1/titles.json",
                br#"[{"lccn":"sn00000001","languages":["eng"]}]"#.to_vec(),
                "application/json",
            )
            .await
            .unwrap();
        let mut job: Job = serde_json::from_str(include_str!(
            "../../usnm-ocr-contract/src/fixtures/boinc-tesseract.json"
        ))
        .unwrap();
        let page = b"cached scan";
        job.scan.bytes = page.len() as u64;
        job.scan.sha256 = boinc::sha256(page);
        job.v = boinc::LINES_VERSION;
        job.engine.profile = "chr_phoenix".into();
        job.engine.psm = boinc::LINE_PSM;
        job.lines = Some(boinc::LineRead {
            language: "chr".into(),
            psm: boinc::LINE_PSM,
            lines: vec![boinc::LineBox {
                id: "b1l0".into(),
                rect: [1, 1, 9, 9],
            }],
        });
        job.id = job.identity().unwrap();
        job.validate().unwrap();
        let parent = terminal_error_record(job);
        save(&root, &parent).unwrap();
        let parent_path = dir(&root, &parent.job.id).unwrap();
        atomic(&parent_path.join("page"), page).unwrap();
        let loc = b"<alto/>";
        let line_read = crate::lines::LineReadRecord {
            loc_alto_sha256: Some(boinc::sha256(loc)),
            boxes_sha256: None,
            scan_height: 10,
            scan_width: 10,
            title_languages: vec!["eng".into()],
        };
        atomic(&parent_path.join(crate::lines::LOC_ALTO_FILE), loc).unwrap();
        atomic(
            &parent_path.join(crate::lines::LINE_READ_FILE),
            &serde_json::to_vec(&line_read).unwrap(),
        )
        .unwrap();
        atomic(
            &spool.join(format!("{}_error", parent.job.workunit())),
            b"0x2\n",
        )
        .unwrap();
        let previous = parent.queued().unwrap();
        let events = usnm_store::queue::LocalQueue::new(temp.path().join("events"));
        dead_letter(&parent, curated.as_ref(), &events)
            .await
            .unwrap();
        ledger::write_queued(
            curated.as_ref(),
            std::slice::from_ref(&previous),
            previous.queued_at,
            "prior",
        )
        .await
        .unwrap();
        let at = previous.queued_at + chrono::Duration::minutes(1);
        ledger::write_outcomes(
            curated.as_ref(),
            &[ledger::Outcome {
                doc_id: previous.doc_id.clone(),
                outcome: ledger::DEAD_LETTERED.into(),
                cause: Some("permanent".into()),
                kind: None,
                source: "prior-dead-letter".into(),
                at,
                run: "prior".into(),
                message_sha256: Some(boinc::sha256(
                    &serde_json::to_vec(&parent.job.message).unwrap(),
                )),
            }],
            at,
            "prior",
        )
        .await
        .unwrap();
        let image = format!("sha256:{}", "b".repeat(64));
        let opts = Options {
            root: &root,
            spool: &spool,
            previous_job: &parent.job.id,
            expected: ExpectedTerminal::Mask(2),
            app_version_num: 27,
            image: &image,
            reviewed_reason: "reviewed terminal marker and settled native row",
            timeout_secs: None,
            note: None,
            now: None,
            native_host: None,
            parent_platform: None,
            handoff: curated.as_ref(),
        };
        // A tampered LoC ALTO is refused before anything is reserved.
        atomic(&parent_path.join(crate::lines::LOC_ALTO_FILE), b"<other/>").unwrap();
        assert!(prepare(&opts, &state, curated.as_ref(), reference.as_ref())
            .await
            .is_err());
        atomic(&parent_path.join(crate::lines::LOC_ALTO_FILE), loc).unwrap();
        let id = prepare(&opts, &state, curated.as_ref(), reference.as_ref())
            .await
            .unwrap();
        let child = load(&root, &id).unwrap();
        assert_eq!(child.job.v, boinc::LINES_RETRY_VERSION);
        let child_path = dir(&root, &id).unwrap();
        let (got, record) = crate::lines::sidecars(&child_path).unwrap();
        assert_eq!(
            (got, record),
            (crate::lines::Basis::Loc(loc.to_vec()), line_read.clone())
        );
        // An interrupted preparation that lost them gets them back when it resumes.
        std::fs::remove_dir_all(child_path.join(crate::lines::LINE_READ_DIR)).unwrap();
        let mut interrupted = child.clone();
        interrupted.stage = Stage::Prepared;
        save(&root, &interrupted).unwrap();
        assert_eq!(
            prepare(&opts, &state, curated.as_ref(), reference.as_ref())
                .await
                .unwrap(),
            id
        );
        crate::lines::sidecars(&child_path).unwrap();
    }

    fn terminal_error_record(job: Job) -> Record {
        let terminal_error = crate::terminal_reason(Some(b"0x2\n"), job.engine.timeout_secs);
        Record {
            job,
            plan: "reviewed-retry".into(),
            stage: Stage::Failed,
            stamp: "prior".into(),
            error: Some(terminal_error),
            terminal: Some(TerminalFailure::from_marker(Some(b"0x2\n"))),
            retry: None,
            ledger: None,
            bundle: None,
            unbundled: None,
            left_bundle: None,
            held: None,
            origin: None,
            engine_failure: None,
            result_exit_status: None,
            reread: None,
            exporter_build: None,
        }
    }
}
