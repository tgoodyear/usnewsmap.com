//! The gate on a pairing: one exporter build, worker version and job kind
//! (docs/boinc/server/job-gate.md). With `USNM_PAIRING_GATE=1` a pairing nobody has seen work
//! sends a small first batch, and opens once enough of it succeeded on two computers. A
//! pairing whose jobs the worker refuses is stopped: new submits leave its jobs reserved. This
//! never cancels a workunit; `usnm-boinc recall` does, on an operator's order.
use super::{build_of, kind, workers, Why, UNRECORDED};
use crate::{atomic, bundle::submit::bundle_dir, failed_result, load, Lock, Record};
use anyhow::{ensure, Context};
use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, BTreeSet},
    path::{Path, PathBuf},
};
use usnm_ocr_contract::boinc::{
    self,
    bundle::{Bundle, JOB_FILE},
};
use usnm_ocr_worker::engine::EngineFailure;

/// Workunits of a new pairing that may be out at once.
pub const FIRST_BATCH: usize = 6;
/// Workunits a new pairing may use up in all. If it has not opened by then, an operator decides.
pub const FIRST_BATCH_TOTAL: usize = 24;
/// Workunits of the first batch that must succeed before the pairing opens.
pub const OPEN_AFTER: usize = 3;
/// Different workunits the worker must refuse before the pairing is stopped.
pub const STOP_AFTER: usize = 3;
/// Computers that must agree, for either.
pub const COMPUTERS: usize = 2;
/// How far back [`observe`] looks for refusals.
const WINDOW_SECS: i64 = 2 * 24 * 3600;
/// A first-batch workunit BOINC does not have after this long was never made.
const NEVER_MADE_SECS: i64 = 3600;
/// Refused results one query of [`observe`] reads. It asks again until it has them all.
const MAX_ROWS: usize = 300;
/// Bytes read from the end of a result's stderr: with [`MAX_ROWS`], under `query_db`'s limit.
const STDERR_TAIL: usize = 8192;

/// Every kind [`kind`] gives.
const KINDS: [&str; 13] = [
    "page",
    "page-score",
    "page-psu",
    "retry",
    "bundle",
    "page-column-cut",
    "retry-column-cut",
    "bundle-column-cut",
    "lines",
    "lines-ghn",
    "lines-words",
    "lines-retry",
    "ndlocr-lite",
];

/// What the worker says when it won't take a job, before it reads a page: the checks of
/// `Job::validate` and `Bundle::validate`, the request's own parse, and what the worker's image
/// has (engine version, routes, models and profile). A scan that arrived damaged, a missing or
/// oversized model file ("file over size limit") and an engine's failure are left out: those are
/// the computer's or the page's.
/// They go into SQL as they are: no quotes, `%` or `_`.
const REFUSALS: [&str; 45] = [
    "job identity mismatch",
    "bundle identity mismatch",
    "unsupported BOINC job version or attempt",
    "unsupported OCR bundle version",
    "a GHN page is read by line jobs only",
    "engine does not match language route",
    "invalid batch version",
    "a GHN page is not in a Penn State batch",
    "invalid scan checksum",
    "invalid scan size",
    "invalid scan URL",
    "invalid scan md5",
    "invalid page deadline",
    "invalid profile digest",
    "worker image must be a full digest",
    "unpinned engine",
    "the column cut is for Tesseract page jobs only",
    "pilot uses PSM 3 and DPI 300",
    "line jobs use PSM",
    "line jobs are Tesseract jobs",
    "a bundle holds 2 to",
    "retry jobs use pinned single-page workunits",
    "line jobs use pinned single-page workunits",
    "a page is in the bundle twice",
    "bundles are Tesseract pages only",
    "bundle scan offsets are not contiguous",
    "bundle scans over size limit",
    "pages share one image, engine version, deadline",
    "bundle size overflow",
    "no line route for language",
    "a line job reads 1 to",
    "invalid line id",
    "duplicate line id",
    "invalid box for line",
    "profile digest mismatch",
    "model not in lock",
    "engine version/route differs from job",
    "this worker only supports Tesseract jobs",
    "the column cut is for Tesseract jobs only",
    "the native worker does not take the column cut",
    // serde's words, for a request this worker can't parse.
    "unknown field",
    "unknown variant",
    "missing field",
    "invalid type",
    "invalid value",
];

/// Why the worker refused its job, from a failed result's stderr as BOINC stored it. `None`
/// for any other failure: a crash, a timeout, an engine failure or a damaged download.
pub fn refusal(stderr: &[u8]) -> Option<&'static str> {
    let text = failed_result::client_unescaped(stderr);
    let text = String::from_utf8_lossy(&text);
    if EngineFailure::last_in(&text).is_some() {
        return None;
    }
    // `main`'s error is the last thing the worker writes; its causes follow on later lines.
    let error = &text[text.rfind("Error: ")?..];
    REFUSALS.into_iter().find(|r| error.contains(r))
}

#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize, clap::Args)]
pub struct Pairing {
    /// The exporter build: a full commit, or "unrecorded" for records that carry none.
    #[arg(long = "build")]
    pub exporter_build: String,
    /// The worker version (`usnm_ocr` version_num).
    #[arg(long)]
    pub app_version_num: u32,
    /// The job kind.
    #[arg(long)]
    pub kind: String,
}

impl std::fmt::Display for Pairing {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "build {} + worker {} + kind {}",
            self.exporter_build, self.app_version_num, self.kind
        )
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, clap::ValueEnum)]
#[serde(rename_all = "snake_case")]
pub enum State {
    /// Closed, but for its first batch.
    Trial,
    Open,
    /// Closed until an operator sets it again.
    Stopped,
}

/// A workunit of a first batch.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Sent {
    /// Unix seconds.
    pub at: i64,
    /// BOINC failed or cancelled it for good, or pages of the bundle failed.
    #[serde(default)]
    pub failed: bool,
    /// Computers whose result of it was accepted.
    #[serde(default)]
    pub succeeded_on: BTreeSet<u64>,
    /// BOINC still waits for a result of it, or for the check of one. An entry from before this
    /// was written down counts as unfinished until the next look at BOINC.
    #[serde(default = "yes")]
    pub unfinished: bool,
}

fn yes() -> bool {
    true
}

impl Sent {
    fn out(&self) -> bool {
        !self.failed && self.succeeded_on.is_empty()
    }

    /// Whether a result to come can count towards opening the pairing. That can be the second
    /// result of a workunit that has an accepted one: it may be from another computer.
    fn can_prove(&self) -> bool {
        !self.failed && (self.succeeded_on.is_empty() || self.unfinished)
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Entry {
    pub pairing: Pairing,
    pub state: State,
    /// When an operator set the pairing, or when it was first seen (Unix time). A refusal from
    /// this second or before does not count, nor does one of a workunit made before it: a job
    /// from before a fix can come back days after it.
    pub since: i64,
    pub why: String,
    /// The first batch, by workunit.
    #[serde(default)]
    pub first_batch: BTreeMap<String, Sent>,
    /// Workunits the worker refused since then, and the computers they were refused on.
    #[serde(default)]
    pub refused: BTreeMap<String, BTreeSet<u64>>,
}

impl Entry {
    fn new(pairing: Pairing, state: State, since: i64, why: &str) -> Self {
        Self {
            pairing,
            state,
            since,
            why: why.to_owned(),
            first_batch: BTreeMap::new(),
            refused: BTreeMap::new(),
        }
    }

    /// Stops or opens it when its evidence is enough. True when the state changed.
    fn settle(&mut self) -> bool {
        let hosts: BTreeSet<&u64> = self.refused.values().flatten().collect();
        if self.state != State::Stopped
            && self.refused.len() >= STOP_AFTER
            && hosts.len() >= COMPUTERS
        {
            self.why = format!(
                "the worker refused {} jobs on {} computers",
                self.refused.len(),
                hosts.len()
            );
            self.state = State::Stopped;
            return true;
        }
        let good: Vec<&Sent> = self
            .first_batch
            .values()
            .filter(|s| !s.failed && !s.succeeded_on.is_empty())
            .collect();
        let hosts: BTreeSet<&u64> = good.iter().flat_map(|s| &s.succeeded_on).collect();
        if self.state == State::Trial && good.len() >= OPEN_AFTER && hosts.len() >= COMPUTERS {
            self.why = format!(
                "{} jobs of its first batch succeeded on {} computers",
                good.len(),
                hosts.len()
            );
            self.state = State::Open;
            return true;
        }
        false
    }
}

fn path(root: &Path) -> PathBuf {
    root.join("gate/pairings.json")
}

/// Every pairing with a state.
pub fn list(root: &Path) -> anyhow::Result<Vec<Entry>> {
    let path = path(root);
    match std::fs::read(&path) {
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(vec![]),
        read => read
            .map_err(anyhow::Error::from)
            .and_then(|bytes| Ok(serde_json::from_slice(&bytes)?))
            .with_context(|| format!("reading {}", path.display())),
    }
}

fn store(root: &Path, entries: &[Entry]) -> anyhow::Result<()> {
    atomic(&path(root), &serde_json::to_vec_pretty(entries)?)
}

/// The place of `pairing` in `entries`, where it is added as new when missing.
fn place(entries: &mut Vec<Entry>, pairing: Pairing, since: i64) -> usize {
    match entries.iter().position(|e| e.pairing == pairing) {
        Some(at) => at,
        None => {
            entries.push(Entry::new(pairing, State::Trial, since, "new"));
            entries.len() - 1
        }
    }
}

fn now() -> i64 {
    chrono::Utc::now().timestamp()
}

/// The pairings one workunit of `records` belongs to: one, unless its pages come from several
/// builds or it has no pinned version. Without a pin any page worker listed could be sent it.
fn of_unit(
    records: &[&Record],
    version: Option<u32>,
    bundled: bool,
) -> anyhow::Result<BTreeSet<Pairing>> {
    let versions = match version {
        Some(version) => vec![version],
        None => workers()?
            .iter()
            .filter(|w| w.takes_pages())
            .map(|w| w.app_version_num)
            .collect(),
    };
    ensure!(!versions.is_empty(), "no released page worker is listed");
    let mut out = BTreeSet::new();
    for record in records {
        let kind = kind(&record.job, bundled)?;
        for version in &versions {
            out.insert(Pairing {
                exporter_build: build_of(record).to_owned(),
                app_version_num: *version,
                kind: kind.to_owned(),
            });
        }
    }
    Ok(out)
}

/// Why `workunit` may not be made now, or `None` when it may; it is then counted in the first
/// batch of each of its pairings that is not open. In a preview nothing is counted, and any
/// pairing that is not open is a reason. The caller holds the root's lock.
pub(super) fn closed(
    root: &Path,
    records: &[&Record],
    workunit: &str,
    version: Option<u32>,
    bundled: bool,
    preview: bool,
) -> anyhow::Result<Option<Why>> {
    let mut entries = list(root)?;
    let mut counted = false;
    for pairing in of_unit(records, version, bundled)? {
        let at = place(&mut entries, pairing, now());
        let entry = &mut entries[at];
        let batch = &entry.first_batch;
        let mut lasting = true;
        // A workunit already counted may go again: its submit failed, or its bundle did.
        let why = match entry.state {
            State::Open => continue,
            State::Stopped => format!("is stopped: {}", entry.why),
            State::Trial if preview => "is not open and could send a first batch only".to_owned(),
            State::Trial if batch.contains_key(workunit) => continue,
            State::Trial if batch.len() >= FIRST_BATCH_TOTAL => {
                // A result still to come can open it.
                lasting = !batch.values().any(Sent::can_prove);
                format!("did not open after a first batch of {FIRST_BATCH_TOTAL}")
            }
            State::Trial if batch.values().filter(|s| s.out()).count() >= FIRST_BATCH => {
                lasting = false;
                "is new and waits for its first batch".to_owned()
            }
            State::Trial => {
                let sent = Sent {
                    at: now(),
                    failed: false,
                    succeeded_on: BTreeSet::new(),
                    unfinished: true,
                };
                entry.first_batch.insert(workunit.to_owned(), sent);
                counted = true;
                continue;
            }
        };
        return Ok(Some(Why {
            reason: format!("{} {why}", entry.pairing),
            lasting,
        }));
    }
    if counted {
        store(root, &entries)?;
    }
    Ok(None)
}

/// Sets a pairing's state by an operator's order, and forgets what was seen of it before.
pub fn set(root: &Path, pairing: Pairing, state: State) -> anyhow::Result<Entry> {
    let build = &pairing.exporter_build;
    ensure!(
        build == UNRECORDED
            || (build.len() == 40
                && build
                    .bytes()
                    .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))),
        "the build is a full commit, or {UNRECORDED}"
    );
    ensure!(
        KINDS.contains(&pairing.kind.as_str()),
        "the kind is one of {}",
        KINDS.join(", ")
    );
    ensure!(pairing.app_version_num > 0, "the version is a version_num");
    let _lock = Lock::take(root)?;
    let mut entries = list(root)?;
    entries.retain(|e| e.pairing != pairing);
    let entry = Entry::new(pairing, state, now(), "set by an operator");
    entries.push(entry.clone());
    store(root, &entries)?;
    Ok(entry)
}

/// The one build and kind that made `workunit`, from the journal. `None` when it is gone from
/// the journal, or its pages come from several.
fn made_by(root: &Path, workunit: &str) -> anyhow::Result<Option<(String, String)>> {
    let (ids, bundled) = if let Some(bundle) = workunit.strip_prefix("usnm_ocrb_") {
        let file = bundle_dir(root, bundle)?.join(JOB_FILE);
        if !file.exists() {
            return Ok(None);
        }
        let bundle: Bundle = serde_json::from_slice(&std::fs::read(file)?)?;
        (bundle.pages.into_iter().map(|p| p.job.id).collect(), true)
    } else {
        let id = workunit.strip_prefix("usnm_").unwrap_or_default();
        (vec![id.to_owned()], false)
    };
    let mut made = BTreeSet::new();
    for id in ids {
        ensure!(boinc::is_sha256(&id), "not a page or bundle workunit");
        if !root.join("jobs").join(&id).join("record.json").exists() {
            continue;
        }
        let record = load(root, &id)?;
        made.insert((
            build_of(&record).to_owned(),
            kind(&record.job, bundled)?.to_owned(),
        ));
    }
    let first = made.pop_first();
    Ok(first.filter(|_| made.is_empty()))
}

/// The next [`MAX_ROWS`] results after `after` (their time and id), oldest first, that failed with
/// one of [`REFUSALS`] in their stderr and whose workunit was made at `made_from` or later.
fn refused_sql(after: (i64, u64), made_from: i64) -> String {
    let (at, id) = after;
    let says: Vec<String> = REFUSALS
        .iter()
        .map(|r| format!("r.stderr_out LIKE '%{r}%'"))
        .collect();
    format!(
        "SELECT r.id, w.name, r.hostid, v.version_num, w.create_time, r.received_time, \
         HEX(RIGHT(r.stderr_out,{STDERR_TAIL})) \
         FROM result r JOIN app a ON a.id=r.appid JOIN workunit w ON w.id=r.workunitid \
         JOIN app_version v ON v.id=r.app_version_id \
         WHERE a.name='usnm_ocr' AND r.server_state=5 AND r.outcome=3 \
         AND r.received_time>={at} AND (r.received_time>{at} OR r.id>{id}) \
         AND w.create_time>={made_from} AND ({}) \
         ORDER BY r.received_time, r.id LIMIT {MAX_ROWS}",
        says.join(" OR ")
    )
}

/// Whether each first-batch workunit is of no use as a proof, `host:version` of its good results,
/// and whether a result is still to come or to be checked. A bundle returns a valid result even when its pages failed, and its stderr has a
/// `page <id> failed: <why>` line for each (`bundle::work`): one with such a line is no proof.
fn first_batch_sql(names: &[&String]) -> anyhow::Result<String> {
    ensure!(
        names
            .iter()
            .all(|n| n.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')),
        "invalid workunit name in the pairings"
    );
    let names: Vec<String> = names.iter().map(|n| format!("'{n}'")).collect();
    let good = "r.server_state=5 AND r.outcome=1 AND r.validate_state=1";
    let pages_failed = "LEFT(w.name,10)='usnm_ocrb_' \
         AND COALESCE(r.stderr_out LIKE '%page % failed: %',0)";
    Ok(format!(
        "SELECT w.name, w.error_mask<>0 OR MAX(CASE WHEN {good} AND {pages_failed} \
         THEN 1 ELSE 0 END)=1, COALESCE(GROUP_CONCAT(DISTINCT CASE \
         WHEN {good} AND NOT ({pages_failed}) \
         THEN CONCAT(r.hostid,':',v.version_num) END),''), \
         COALESCE(MAX(r.server_state<>5 OR (r.outcome=1 AND r.validate_state IN (0,4))),0) \
         FROM workunit w LEFT JOIN result r ON r.workunitid=w.id \
         LEFT JOIN app_version v ON v.id=r.app_version_id \
         WHERE w.name IN ({}) GROUP BY w.id, w.name, w.error_mask",
        names.join(",")
    ))
}

/// What BOINC has of one first-batch workunit.
struct Back {
    failed: bool,
    /// The computer and worker version of each accepted result.
    good: Vec<(u64, u32)>,
    unfinished: bool,
}

fn back(line: &str) -> anyhow::Result<(String, Back)> {
    let columns: Vec<&str> = line.split('\t').collect();
    let [name, failed, good, unfinished] = columns[..] else {
        anyhow::bail!("unexpected first-batch row");
    };
    let good = good
        .split(',')
        .filter(|g| !g.is_empty())
        .map(|g| {
            let (host, version) = g.split_once(':').context("unexpected first-batch row")?;
            Ok((host.parse()?, version.parse()?))
        })
        .collect::<anyhow::Result<_>>()?;
    let back = Back {
        failed: failed == "1",
        good,
        unfinished: unfinished == "1",
    };
    Ok((name.to_owned(), back))
}

/// One result the worker refused.
struct Refusal {
    pairing: Pairing,
    workunit: String,
    host: u64,
    /// When its workunit was made.
    made: i64,
    at: i64,
}

/// Where a row of [`refused_sql`] stands in its order, and the refusal in it, when it is one and
/// the journal knows its pairing.
fn refused(root: &Path, line: &str) -> anyhow::Result<((i64, u64), Option<Refusal>)> {
    let columns: Vec<&str> = line.split('\t').collect();
    let [id, workunit, host, version, made_at, at, stderr] = columns[..] else {
        anyhow::bail!("unexpected refused-result row");
    };
    let place = (at.parse()?, id.parse()?);
    if failed_result::unhex(stderr).is_none_or(|s| refusal(&s).is_none()) {
        return Ok((place, None));
    }
    // One unreadable journal record must not keep the others from being counted.
    let made = made_by(root, workunit).unwrap_or_else(|error| {
        eprintln!("skipping the refused {workunit}: {error:#}");
        None
    });
    let Some((exporter_build, kind)) = made else {
        return Ok((place, None));
    };
    let refusal = Refusal {
        pairing: Pairing {
            exporter_build,
            app_version_num: version.parse()?,
            kind,
        },
        workunit: workunit.to_owned(),
        host: host.parse()?,
        made: made_at.parse()?,
        at: place.0,
    };
    Ok((place, Some(refusal)))
}

/// The lock one look holds from before its first query to its end, or `None` while another has it.
fn looking(root: &Path) -> anyhow::Result<Option<Lock>> {
    let dir = root.join("gate");
    std::fs::create_dir_all(&dir)?;
    let file = std::fs::OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .open(dir.join(".observe.lock"))?;
    match file.try_lock() {
        Ok(()) => Ok(Some(Lock { _file: file })),
        Err(std::fs::TryLockError::WouldBlock) => Ok(None),
        Err(std::fs::TryLockError::Error(e)) => Err(e).context("locking the look at BOINC"),
    }
}

/// Reads what came back, opens each pairing whose first batch worked and stops each whose jobs
/// the worker refuses. Returns the pairings that changed state.
pub async fn observe<Q>(root: &Path, query: Q) -> anyhow::Result<Vec<Entry>>
where
    Q: AsyncFn(String) -> anyhow::Result<String>,
{
    let now = now();
    // One look at a time: an older answer must not replace what a newer one wrote down. The look
    // under way does this one's work.
    let Some(_looking) = looking(root)? else {
        return Ok(vec![]);
    };
    // The database is read before the root's lock is taken, so a slow query holds up no submit.
    let before = list(root)?;
    let names: BTreeSet<&String> = before
        .iter()
        .filter(|e| e.state == State::Trial)
        .flat_map(|e| e.first_batch.keys())
        .collect();
    let mut known: BTreeMap<String, Back> = BTreeMap::new();
    let asked: Vec<&String> = names.iter().copied().collect();
    for names in asked.chunks(crate::recall::NAMES_PER_QUERY) {
        for line in query(first_batch_sql(names)?).await?.lines() {
            known.extend([back(line)?]);
        }
    }
    // Refusals of workunits made before every pairing here was set count for none, and there can be
    // thousands. Nor can one count for a pairing not here yet: that one starts when it is first used.
    let made_from = before
        .iter()
        .filter(|e| e.state != State::Stopped)
        .map(|e| e.since)
        .min()
        .unwrap_or(now - WINDOW_SECS);
    let mut refusals = vec![];
    let mut after = (now - WINDOW_SECS, 0);
    loop {
        let rows = query(refused_sql(after, made_from)).await?;
        let mut read = 0;
        for line in rows.lines() {
            let (place, refusal) = refused(root, line)?;
            ensure!(place > after, "the refused results are out of order");
            after = place;
            refusals.extend(refusal);
            read += 1;
        }
        if read < MAX_ROWS {
            break;
        }
    }

    let _lock = Lock::take(root)?;
    let mut entries = list(root)?;
    let old = entries.clone();
    for refusal in refusals {
        let at = place(&mut entries, refusal.pairing, now - WINDOW_SECS);
        let entry = &mut entries[at];
        // A new pairing's first workunits may be made in the very second it is first seen.
        let counts = refusal.at > entry.since && refusal.made >= entry.since;
        if entry.state != State::Stopped && counts {
            let hosts = entry.refused.entry(refusal.workunit).or_default();
            hosts.insert(refusal.host);
        }
    }
    let mut changed = vec![];
    for entry in &mut entries {
        let version = entry.pairing.app_version_num;
        if entry.state == State::Trial {
            entry.first_batch.retain(|name, sent| {
                if !names.contains(name) {
                    return true; // sent since the look began, which says nothing about it
                }
                let Some(back) = known.get(name) else {
                    // An accepted one was made, and BOINC has deleted it since: no more will come.
                    sent.unfinished &= sent.succeeded_on.is_empty();
                    // Counted, then never made: give its place back.
                    return !sent.out() || now - sent.at < NEVER_MADE_SECS;
                };
                sent.failed |= back.failed;
                sent.unfinished = back.unfinished;
                let good = back.good.iter().filter(|(_, v)| *v == version);
                sent.succeeded_on.extend(good.map(|(host, _)| *host));
                true
            });
        }
        if entry.settle() {
            changed.push(entry.clone());
        }
    }
    if entries != old {
        store(root, &entries)?;
    }
    Ok(changed)
}

#[cfg(all(test, unix))]
mod tests {
    use super::super::{refused as refused_jobs, Mode, Settings};
    use super::*;
    use crate::{
        bundle::submit::{submit, submit_units_with, tests::Server},
        Stage,
    };

    const IDENTITY: &str = "Error: job identity mismatch\n";

    fn on() -> Settings {
        Settings {
            pairings: Mode::On,
            ..Settings::OFF
        }
    }

    fn build(c: char) -> String {
        c.to_string().repeat(40)
    }

    fn made_with(s: &Server, id: &str, build: &str) {
        let mut record = load(&s.root, id).unwrap();
        record.exporter_build = Some(build.to_owned());
        crate::save(&s.root, &record).unwrap();
    }

    fn pairing(build: &str, kind: &str) -> Pairing {
        Pairing {
            exporter_build: build.to_owned(),
            app_version_num: 106,
            kind: kind.to_owned(),
        }
    }

    fn state(s: &Server, pairing: &Pairing) -> Option<State> {
        let entries = list(&s.root).unwrap();
        let entry = entries.iter().find(|e| &e.pairing == pairing);
        entry.map(|e| e.state)
    }

    /// A row of [`refused_sql`]: a workunit made at `made` whose result was received at `at`.
    fn made_and_failed_at(made: i64, at: i64, workunit: &str, host: u64, stderr: &str) -> String {
        static IDS: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(1);
        let id = IDS.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
        let hex: String = stderr.bytes().map(|b| format!("{b:02X}")).collect();
        format!("{id}\t{workunit}\t{host}\t106\t{made}\t{at}\t{hex}\n")
    }

    /// One made in the second it was received.
    fn failed_at(at: i64, workunit: &str, host: u64, stderr: &str) -> String {
        made_and_failed_at(at, at, workunit, host, stderr)
    }

    /// [`failed_at`] after everything the test did before.
    fn failed(workunit: &str, host: u64, stderr: &str) -> String {
        failed_at(now() + 1, workunit, host, stderr)
    }

    #[test]
    fn a_workunit_written_down_without_its_end_is_unfinished() {
        let sent: Sent = serde_json::from_str(r#"{"at":1}"#).unwrap();
        assert!(sent.unfinished && !sent.failed);
        let sent: Sent = serde_json::from_str(r#"{"at":1,"unfinished":false}"#).unwrap();
        assert!(!sent.unfinished);
    }

    async fn see(s: &Server, first_batch: &str, refused: &str) -> Vec<Entry> {
        observe(&s.root, async |sql: String| {
            Ok(match sql.contains("w.error_mask") {
                true => first_batch.to_owned(),
                false => refused.to_owned(),
            })
        })
        .await
        .unwrap()
    }

    /// A trial has no journal record, so it can't say anything of an exporter build.
    #[test]
    fn a_refused_trial_unit_is_passed_over() {
        let root = tempfile::tempdir().unwrap();
        let trial = format!("usnm_trial_{}", "a".repeat(64));
        let row = failed_at(7, &trial, 1, "Error: unknown field `kind`");
        let ((at, _), refusal) = refused(root.path(), row.trim_end()).unwrap();
        assert!(at == 7 && refusal.is_none());
    }

    #[test]
    fn a_refusal_is_told_from_every_other_failure() {
        for (stderr, expected) in [
            (IDENTITY, Some("job identity mismatch")),
            (
                "<core_client_version>8</core_client_version>\nworker: Error: bundle identity mismatch\n</stderr_txt>",
                Some("bundle identity mismatch"),
            ),
            (
                "Error: reading the job\n\nCaused by:\n    unknown field `column_cut`, expected one of `kind`",
                Some("unknown field"),
            ),
            ("Error: input scan checksum mismatch", None),
            ("Error: installed model checksum mismatch", None),
            // A model file on that computer that is over the worker's read limit.
            ("Error: file over size limit", None),
            ("process got signal 9", None),
            ("", None),
            // Said earlier in the log, but not what the worker ended on.
            ("Error: job identity mismatch\nError: out of memory", None),
        ] {
            assert_eq!(refusal(stderr.as_bytes()), expected, "{stderr}");
        }
        let engine = EngineFailure::no_output().line();
        assert_eq!(refusal(format!("{IDENTITY}{engine}\n").as_bytes()), None);
    }

    /// How many of [`REFUSALS`], at its end, are serde's.
    const SERDE_WORDS: usize = 5;

    /// [`refused_sql`] puts them between quotes in a `LIKE`: a quote would break the query, and
    /// with it every opening and stop.
    #[test]
    fn the_refusals_are_plain_text_in_sql() {
        for said in REFUSALS {
            assert!(!said.contains(['\'', '"', '\\', '%', '_']), "{said}");
        }
        assert_eq!(
            refused_sql((0, 0), 0).matches('\'').count(),
            2 * (REFUSALS.len() + 1)
        );
    }

    /// The contract still says what this file looks for: a changed message would go unseen.
    #[test]
    fn the_contract_still_says_these_words() {
        let source = include_str!("../../../usnm-ocr-contract/src/boinc.rs");
        let worker = include_str!("../worker.rs");
        for said in &REFUSALS[..REFUSALS.len() - SERDE_WORDS] {
            assert!(source.contains(said) || worker.contains(said), "{said}");
        }
        // And this file knows every check of the job and the bundle, a new one too.
        let checks = |from: &str, to: &str| {
            let start = source.find(from).expect(from);
            let end = start + source[start..].find(to).expect(to);
            &source[start..end]
        };
        for part in [
            checks("impl LineRead {", "\n}\n"),
            checks("\"unsupported BOINC job version", "\"invalid page deadline"),
            checks(
                "\"unsupported OCR bundle version",
                "\"bundle scans over size limit",
            ),
        ] {
            for said in part.split('"').skip(1).step_by(2) {
                // Not a message: the prefix a digest must have.
                let known = said == "sha256:" || REFUSALS.iter().any(|r| said.contains(r));
                assert!(known, "{said:?} is not in REFUSALS");
            }
        }
    }

    #[tokio::test]
    async fn a_new_pairing_sends_a_first_batch_and_opens_on_two_computers() {
        let all: Vec<u8> = (1..=9).collect();
        let (s, ids) = Server::new(&all);
        let new = build('a');
        ids.iter().for_each(|id| made_with(&s, id, &new));
        let _on = Settings::for_test(on());
        for id in &ids {
            crate::submit::submit_pinned(&s.root, &s.project, id, None, None, Some(106))
                .await
                .unwrap();
        }
        assert_eq!(s.calls().len(), FIRST_BATCH);
        // The rest are reserved, with the reason.
        let waiting = refused_jobs(&s.root).unwrap();
        assert_eq!(waiting.len(), 3);
        assert!(waiting[0].reason.contains("waits for its first batch"));
        // It is not lasting, so no one gives such a job up.
        assert!(waiting.iter().all(|r| !r.lasting));
        crate::gate::give_up(&s.root, &s.project, &waiting[0].job).unwrap();
        assert_eq!(refused_jobs(&s.root).unwrap(), waiting);
        for id in &ids[FIRST_BATCH..] {
            assert_eq!(load(&s.root, id).unwrap().stage, Stage::Reserved);
        }
        // Three good jobs from one computer do not open it, nor do ones from another version.
        let page = pairing(&new, "page");
        let one = |host: &str| -> String {
            let rows = ids[..3]
                .iter()
                .map(|id| format!("usnm_{id}\t0\t{host}\t0\n"));
            rows.collect()
        };
        assert!(see(&s, &one("7:106"), "").await.is_empty());
        assert!(see(&s, &one("8:110"), "").await.is_empty());
        // Nor one with a good result that BOINC failed or cancelled for good.
        let failed = format!("usnm_{}\t1\t8:106\t0\n", ids[4]);
        assert!(see(&s, &failed, "").await.is_empty());
        assert_eq!(state(&s, &page), Some(State::Trial));
        let rows = one("7:106") + &format!("usnm_{}\t0\t8:106\t0\n", ids[3]);
        let changed = see(&s, &rows, "").await;
        assert_eq!(changed.len(), 1);
        assert_eq!(state(&s, &page), Some(State::Open));
        for id in &ids[FIRST_BATCH..] {
            crate::submit::submit_pinned(&s.root, &s.project, id, None, None, Some(106))
                .await
                .unwrap();
        }
        assert_eq!(s.calls().len(), ids.len());
        assert!(refused_jobs(&s.root).unwrap().is_empty());
    }

    #[tokio::test]
    async fn a_first_batch_ends_at_its_total_and_a_place_never_used_comes_back() {
        let (s, ids) = Server::new(&[1]);
        let record = load(&s.root, &ids[0]).unwrap();
        let one = |name: &str| closed(&s.root, &[&record], name, Some(106), false, false).unwrap();
        for n in 0..FIRST_BATCH {
            assert_eq!(one(&format!("usnm_{n}")), None);
        }
        assert!(one("usnm_x").is_some());
        assert_eq!(one("usnm_0"), None, "one already counted may go again");
        // BOINC never had them, and an hour has passed.
        let mut entries = list(&s.root).unwrap();
        for sent in entries[0].first_batch.values_mut() {
            sent.at -= NEVER_MADE_SECS;
        }
        store(&s.root, &entries).unwrap();
        see(&s, "", "").await;
        assert!(list(&s.root).unwrap()[0].first_batch.is_empty());
        // Failed ones make place for others, up to the total.
        for n in 0..FIRST_BATCH_TOTAL {
            let name = format!("usnm_{n}");
            assert_eq!(one(&name), None, "{n}");
            if n + 1 == FIRST_BATCH_TOTAL {
                let why = one("usnm_x").unwrap();
                assert!(why.reason.contains("did not open") && !why.lasting);
            }
            see(&s, &format!("{name}\t1\t\t0\n"), "").await;
        }
        let why = one("usnm_x").unwrap();
        assert!(why.reason.contains("did not open") && why.lasting);
    }

    /// A workunit can have a second result out when its first is accepted.
    #[tokio::test]
    async fn a_first_batch_with_a_result_still_to_come_is_not_over() {
        let (s, ids) = Server::new(&[1]);
        let record = load(&s.root, &ids[0]).unwrap();
        let one = |name: &str| closed(&s.root, &[&record], name, Some(106), false, false).unwrap();
        let mut rows = String::new();
        for n in 0..FIRST_BATCH_TOTAL {
            assert_eq!(one(&format!("usnm_{n}")), None, "{n}");
            let good = if n < OPEN_AFTER { "7:106" } else { "" };
            let failed = u8::from(good.is_empty());
            let unfinished = u8::from(n == 0);
            rows += &format!("usnm_{n}\t{failed}\t{good}\t{unfinished}\n");
            assert!(see(&s, &rows, "").await.is_empty());
        }
        assert!(!one("usnm_x").unwrap().lasting);
        let over = rows.replace("\t1\n", "\t0\n");
        assert!(see(&s, &over, "").await.is_empty());
        assert!(one("usnm_x").unwrap().lasting);
        // The late one is from a second computer, and opens it.
        let late = over.replacen("7:106", "7:106,8:106", 1);
        assert_eq!(see(&s, &late, "").await.len(), 1);
        assert_eq!(one("usnm_x"), None);
    }

    /// BOINC deletes a finished workunit's row in time, maybe before `unfinished` was cleared.
    #[tokio::test]
    async fn a_first_batch_whose_accepted_workunits_are_deleted_is_over() {
        let (s, ids) = Server::new(&[1]);
        let record = load(&s.root, &ids[0]).unwrap();
        let one = |name: &str| closed(&s.root, &[&record], name, Some(106), false, false).unwrap();
        let mut rows = String::new();
        for n in 0..FIRST_BATCH_TOTAL {
            assert_eq!(one(&format!("usnm_{n}")), None, "{n}");
            let good = if n < OPEN_AFTER { "7:106" } else { "" };
            let failed = u8::from(good.is_empty());
            rows += &format!("usnm_{n}\t{failed}\t{good}\t{}\n", 1 - failed);
            see(&s, &rows, "").await;
        }
        assert!(!one("usnm_x").unwrap().lasting);
        see(&s, "", "").await;
        assert!(one("usnm_x").unwrap().lasting);
        let kept = list(&s.root).unwrap().remove(0).first_batch;
        assert_eq!(kept.len(), FIRST_BATCH_TOTAL);
        assert_eq!(
            kept.values().filter(|b| !b.succeeded_on.is_empty()).count(),
            OPEN_AFTER
        );
    }

    /// A submit that runs while a look waits for the database, and a second look meanwhile.
    #[tokio::test]
    async fn a_look_says_nothing_about_a_workunit_sent_after_it_began() {
        let (s, ids) = Server::new(&[1]);
        let record = load(&s.root, &ids[0]).unwrap();
        let one = |name: &str| closed(&s.root, &[&record], name, Some(106), false, false).unwrap();
        assert_eq!(one("usnm_0"), None);
        let begun = std::cell::Cell::new(false);
        observe(&s.root, async |_sql: String| {
            if !begun.replace(true) {
                assert_eq!(one("usnm_1"), None);
                // As a later look that knew of it could have left it.
                let mut entries = list(&s.root).unwrap();
                let sent = entries[0].first_batch.get_mut("usnm_1").unwrap();
                sent.at = 1;
                sent.succeeded_on.insert(7);
                store(&s.root, &entries).unwrap();
                let second = observe(&s.root, async |_sql: String| -> anyhow::Result<String> {
                    panic!("a second look asked BOINC")
                });
                assert_eq!(Box::pin(second).await.unwrap(), vec![]);
            }
            Ok(String::new())
        })
        .await
        .unwrap();
        assert!(list(&s.root).unwrap()[0].first_batch["usnm_1"].unfinished);
        see(&s, "", "").await;
        assert!(!list(&s.root).unwrap()[0].first_batch["usnm_1"].unfinished);
    }

    #[tokio::test]
    async fn a_seeded_pairing_sends_at_once_and_a_preview_only_says() {
        let all: Vec<u8> = (1..=8).collect();
        let (s, ids) = Server::new(&all);
        let _on = Settings::for_test(on());
        set(&s.root, pairing(UNRECORDED, "page"), State::Open).unwrap();
        for id in &ids[..7] {
            crate::submit::submit_pinned(&s.root, &s.project, id, None, None, Some(106))
                .await
                .unwrap();
        }
        assert_eq!(s.calls().len(), 7);
        let record = load(&s.root, &ids[7]).unwrap();
        set(&s.root, pairing(UNRECORDED, "page"), State::Stopped).unwrap();
        let said = closed(&s.root, &[&record], "usnm_x", Some(106), false, true).unwrap();
        assert!(said.unwrap().reason.contains("set by an operator"));
        drop(_on);
        let _preview = Settings::for_test(Settings {
            pairings: Mode::Preview,
            ..Settings::OFF
        });
        crate::submit::submit_pinned(&s.root, &s.project, &ids[7], None, None, Some(106))
            .await
            .unwrap();
        assert_eq!(s.calls().len(), 8);

        for bad in [
            pairing("abc", "page"),
            pairing(UNRECORDED, "pages"),
            Pairing {
                app_version_num: 0,
                ..pairing(UNRECORDED, "page")
            },
        ] {
            assert!(set(&s.root, bad, State::Open).is_err());
        }
    }

    #[tokio::test]
    async fn a_bundle_holds_one_build_and_a_stopped_build_stays_reserved() {
        let (s, ids) = Server::new(&[1, 2, 3, 4]);
        let (good, bad) = (build('a'), build('b'));
        for (id, build) in ids.iter().zip([&good, &bad, &good, &bad]) {
            made_with(&s, id, build);
        }
        set(&s.root, pairing(&good, "bundle"), State::Open).unwrap();
        set(&s.root, pairing(&bad, "bundle"), State::Stopped).unwrap();
        let _on = Settings::for_test(on());
        let out = submit(&s.root, &s.project, &ids, Some(106)).await.unwrap();
        assert_eq!((out.bundles.len(), out.alone.len()), (1, 0));
        assert_eq!(s.calls().len(), 1);
        for (at, id) in ids.iter().enumerate() {
            let stage = load(&s.root, id).unwrap().stage;
            let expected = &[Stage::Submitted, Stage::Reserved][at % 2];
            assert_eq!(&stage, expected);
        }
        assert_eq!(refused_jobs(&s.root).unwrap().len(), 2);
    }

    #[tokio::test]
    async fn a_pairing_stopped_after_the_plan_makes_no_bundle() {
        let (s, ids) = Server::new(&[1, 2]);
        set(&s.root, pairing(UNRECORDED, "bundle"), State::Open).unwrap();
        let _on = Settings::for_test(on());
        let stopped_first = async |root: &Path| {
            set(root, pairing(UNRECORDED, "bundle"), State::Stopped)?;
            Lock::take(root)
        };
        let out = submit_units_with(
            &s.root,
            &s.project,
            std::slice::from_ref(&ids),
            Some(106),
            1,
            false,
            stopped_first,
        )
        .await
        .unwrap();
        assert!(out.error.is_none() && out.units[0].bundles.is_empty());
        assert!(s.calls().is_empty());
        assert_eq!(refused_jobs(&s.root).unwrap().len(), 2);
    }

    #[test]
    fn a_bundle_with_failed_pages_is_no_proof() {
        let name = "usnm_ocrb_x".to_owned();
        let sql = first_batch_sql(&[&name]).unwrap();
        assert!(sql.contains("LIKE '%page % failed: %'"));
        // What the worker writes for a page that failed, which the query looks for.
        let work = include_str!("../bundle/work.rs");
        assert!(work.contains("\"page {} failed: {}\""));
        let (_, back) = back("usnm_ocrb_x\t1\t\t0").unwrap();
        assert!(back.failed && back.good.is_empty());
    }

    #[tokio::test]
    async fn one_bad_computer_or_one_bad_job_stops_nothing() {
        let (s, ids) = Server::new(&[1, 2, 3]);
        let page = pairing(UNRECORDED, "page");
        let mut opened = set(&s.root, page.clone(), State::Open).unwrap();
        opened.since -= 60;
        store(&s.root, &[opened]).unwrap();
        let wu = |n: usize| format!("usnm_{}", ids[n]);
        let failed = |wu: &str, host, stderr: &str| failed_at(now(), wu, host, stderr);
        let one_computer: String = (0..3).map(|n| failed(&wu(n), 7, IDENTITY)).collect();
        assert!(see(&s, "", &one_computer).await.is_empty());
        // An engine that fails for the same jobs elsewhere is not a refusal.
        let crashes: String = (0..3)
            .map(|n| failed(&wu(n), 8, "Error: engine failed\n"))
            .collect();
        assert!(see(&s, "", &crashes).await.is_empty());
        assert_eq!(state(&s, &page), Some(State::Open));
        // The same refusal on a second computer is what stops it, and an operator's order to
        // open it again forgets the refusals before it.
        let second = failed(&wu(0), 8, IDENTITY);
        let changed = see(&s, "", &second).await;
        assert_eq!(changed[0].state, State::Stopped);
        // At once, so a refusal may be from the very second of the order.
        set(&s.root, page.clone(), State::Open).unwrap();
        let all = one_computer + &second;
        assert!(see(&s, "", &all).await.is_empty());
        assert_eq!(state(&s, &page), Some(State::Open));
    }

    /// After the #2600 fix, volunteers still held bad jobs that share a pairing with good ones.
    #[tokio::test]
    async fn a_job_made_before_the_order_does_not_stop_a_pairing_when_it_comes_back() {
        let (s, ids) = Server::new(&[1, 2, 3]);
        let page = pairing(UNRECORDED, "page");
        let since = set(&s.root, page.clone(), State::Open).unwrap().since;
        let rows = |made: i64| -> String {
            (0..3)
                .map(|n| {
                    let name = format!("usnm_{}", ids[n]);
                    made_and_failed_at(made, since + 60, &name, 7 + n as u64, IDENTITY)
                })
                .collect()
        };
        assert!(see(&s, "", &rows(since - 1)).await.is_empty());
        assert!(list(&s.root).unwrap()[0].refused.is_empty());
        // Those made since then do, from its first second.
        see(&s, "", &rows(since)).await;
        assert_eq!(state(&s, &page), Some(State::Stopped));
    }

    /// Refusals that count for nothing fill the first answer: those that count come in the next.
    #[tokio::test]
    async fn every_refusal_is_read_and_none_made_before_all_pairings_were_set() {
        let (s, ids) = Server::new(&[1, 2, 3]);
        let page = pairing(UNRECORDED, "page");
        let stopped = pairing(&build('e'), "page");
        set(&s.root, stopped, State::Stopped).unwrap();
        let since = set(&s.root, page.clone(), State::Open).unwrap().since;
        let unknown = format!("usnm_{}", build('0'));
        let first: Vec<String> = (0..MAX_ROWS)
            .map(|_| failed_at(since + 1, &unknown, 7, IDENTITY))
            .collect();
        let last: Vec<&str> = first[MAX_ROWS - 1].split('\t').collect();
        let next = format!("r.received_time>{} OR r.id>{}", since + 1, last[0]);
        let second: String = (0..3)
            .map(|n| {
                failed_at(
                    since + 2,
                    &format!("usnm_{}", ids[n]),
                    7 + n as u64,
                    IDENTITY,
                )
            })
            .collect();
        let asked = std::cell::Cell::new(0);
        observe(&s.root, async |sql: String| {
            assert!(sql.contains(&format!("w.create_time>={since} ")), "{sql}");
            asked.set(asked.get() + 1);
            Ok(match asked.get() {
                1 => first.concat(),
                _ => {
                    assert!(sql.contains(&next), "{sql}");
                    second.clone()
                }
            })
        })
        .await
        .unwrap();
        assert_eq!(asked.get(), 2);
        assert_eq!(state(&s, &page), Some(State::Stopped));
    }

    /// The 21 Dec 2026 fault (#2600): a new exporter build gave jobs an id that the released
    /// worker works out another way, so every one was refused as `job identity mismatch`.
    #[tokio::test]
    async fn the_21_december_fault_is_refused_and_without_that_check_is_stopped() {
        let (s, _) = Server::new(&[]);
        let faulty = build('d');
        let ids: Vec<String> = (1..=9).map(|n| s.exact(n)).collect();
        ids.iter().for_each(|id| made_with(&s, id, &faulty));

        // The server check: the job gets no workunit.
        std::fs::create_dir_all(s.project.join("results")).unwrap();
        crate::submit::submit(&s.root, &s.project, &ids[8])
            .await
            .unwrap();
        assert!(s.calls().is_empty());

        // The same jobs with that check off: only the pairing's first batch gets out.
        let _on = Settings::for_test(on());
        let page = pairing(&faulty, "page-score");
        let mut sent = vec![];
        for id in &ids[..8] {
            let mut record = load(&s.root, id).unwrap();
            if !super::super::refuse(&s.root, &record, Some(106), false, on()).unwrap() {
                record.stage = Stage::Submitted;
                crate::save(&s.root, &record).unwrap();
                sent.push(record.workunit());
            }
        }
        assert_eq!(sent.len(), FIRST_BATCH);

        // Two refused jobs are not a pattern yet; the third is, on a second computer.
        let two = failed(&sent[0], 7, IDENTITY) + &failed(&sent[1], 8, IDENTITY);
        assert!(see(&s, "", &two).await.is_empty());
        let changed = see(&s, "", &failed(&sent[2], 7, IDENTITY)).await;
        assert_eq!(changed.len(), 1);
        assert_eq!(state(&s, &page), Some(State::Stopped));

        // Nothing more goes out, and what was not sent is still reserved.
        let rest = load(&s.root, &ids[7]).unwrap();
        assert!(super::super::refuse(&s.root, &rest, Some(106), false, on()).unwrap());
        assert_eq!(load(&s.root, &ids[7]).unwrap().stage, Stage::Reserved);
        assert!(refused_jobs(&s.root)
            .unwrap()
            .iter()
            .any(|r| r.job == ids[7] && r.lasting && r.reason.contains("is stopped")));
        // An open pairing is stopped by the same pattern: a fault that shows up late.
        set(&s.root, page.clone(), State::Open).unwrap();
        let three: String = (0..3)
            .map(|n| failed(&sent[n], 7 + n as u64, IDENTITY))
            .collect();
        see(&s, "", &three).await;
        assert_eq!(state(&s, &page), Some(State::Stopped));
    }

    #[tokio::test]
    async fn a_refused_bundle_is_one_job_and_is_found_after_its_pages_left_it() {
        let (s, ids) = Server::new(&[1, 2, 3, 4, 5, 6]);
        let page = pairing(UNRECORDED, "bundle");
        set(&s.root, page.clone(), State::Open).unwrap();
        let mut rows = vec![];
        for (n, pages) in ids.chunks(2).enumerate() {
            let out = submit(&s.root, &s.project, pages, Some(106)).await.unwrap();
            let name = format!("usnm_ocrb_{}", out.bundles[0]);
            rows.push(failed(&name, 7 + n as u64, IDENTITY));
            for id in pages {
                let mut record = load(&s.root, id).unwrap();
                record.stage = Stage::Reserved;
                record.left_bundle = record.bundle.take();
                crate::save(&s.root, &record).unwrap();
            }
        }
        assert!(see(&s, "", &rows[..2].concat()).await.is_empty());
        see(&s, "", &rows[2]).await;
        assert_eq!(state(&s, &page), Some(State::Stopped));
    }
}
