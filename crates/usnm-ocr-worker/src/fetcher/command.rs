//! What the `fetch` subcommand does with a queue in PostgreSQL (#1413):
//! add jobs from a file, work through the queue for one pass, and say how
//! the queue stands and what needs an operator.
//!
//! Adding needs the `fetch_producer` role, a pass `fetch_service`; status and
//! alerts only read, so any of the schema's roles will do.

use std::collections::{BTreeMap, HashSet};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use anyhow::Context;
use serde::{Deserialize, Serialize};
use tokio::sync::watch;

use super::engine::{Engine, EngineOptions};
use super::job::{Job, Status};
use super::pg::{unsigned, Db, PgBudgets};
use super::pgjobs::{check, NewJob, PgJobs, QueueOptions};
use super::policy::Policies;
use super::run::{self, RunOptions};
use crate::loc::global::{epoch_ms_in, State};

/// Names listed in an alert before "and N more".
const NAMED: i64 = 5;

/// What a line of a jobs file doesn't say for itself.
#[derive(Debug, Clone)]
pub struct Defaults {
    /// Where a job with no `dest` goes, under its name.
    pub dest_dir: Option<PathBuf>,
    /// The most a file with no listed size may be.
    pub max_bytes: Option<u64>,
    pub priority: i32,
    pub requested_by: String,
    pub batch: Option<String>,
    pub max_attempts: u32,
}

/// A line's full form. A line that is only a URL is `{"sources": [url]}`.
#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Line {
    sources: Vec<String>,
    name: Option<String>,
    size: Option<u64>,
    sha256: Option<String>,
    dest: Option<PathBuf>,
    priority: Option<i32>,
}

/// The last part of a URL's path, as a file's name.
fn name_of(url: &str) -> anyhow::Result<String> {
    let url = reqwest::Url::parse(url).context("not a URL")?;
    let name = url
        .path_segments()
        .and_then(|mut s| s.next_back())
        .unwrap_or("");
    anyhow::ensure!(
        !name.is_empty(),
        "the URL's path ends in no file name; give the job a name"
    );
    Ok(name.to_owned())
}

fn job_of(line: &str, d: &Defaults) -> anyhow::Result<NewJob> {
    let l = if line.starts_with('{') {
        serde_json::from_str::<Line>(line).context("not a job")?
    } else {
        Line {
            sources: vec![line.to_owned()],
            name: None,
            size: None,
            sha256: None,
            dest: None,
            priority: None,
        }
    };
    let first = l.sources.first().context("no source")?;
    let name = match l.name {
        Some(n) => n,
        None => name_of(first)?,
    };
    let size = match (l.size, &l.sha256) {
        (Some(s), _) => s,
        // A checked file has a listed size; a cap isn't one.
        (None, Some(_)) => anyhow::bail!("{name}: a SHA-256 with no size"),
        (None, None) => d
            .max_bytes
            .with_context(|| format!("{name}: no size, and no --max-bytes to cap it"))?,
    };
    let dest = match (l.dest, &d.dest_dir) {
        (Some(p), _) => p,
        (None, Some(dir)) => dir.join(&name),
        (None, None) => anyhow::bail!("{name}: no destination, and no --dest-dir"),
    };
    let job = Job {
        name,
        size,
        sha256: l.sha256,
        dest,
        sources: l.sources,
    };
    check(&job)?;
    Ok(NewJob {
        job,
        priority: l.priority.unwrap_or(d.priority),
        requested_by: d.requested_by.clone(),
        batch: d.batch.clone(),
        max_attempts: d.max_attempts,
    })
}

/// The jobs a file lists, one a line: a URL, or a JSON object with `sources`
/// and any of `name`, `size`, `sha256`, `dest` and `priority`. Blank lines and
/// lines starting with `#` are skipped. A name or destination listed twice is
/// an error, since the queue would keep only the first.
pub fn parse_jobs(text: &str, d: &Defaults) -> anyhow::Result<Vec<NewJob>> {
    let (mut names, mut dests) = (HashSet::new(), HashSet::new());
    let mut jobs = Vec::new();
    for (i, line) in text.lines().enumerate() {
        let line = line.trim();
        if line.is_empty() || line.starts_with('#') {
            continue;
        }
        let at = || format!("line {}", i + 1);
        let j = job_of(line, d).with_context(at)?;
        anyhow::ensure!(
            names.insert(j.job.name.clone()),
            "{}: {} is listed twice",
            at(),
            j.job.name
        );
        anyhow::ensure!(
            dests.insert(j.job.dest.clone()),
            "{}: {} is a destination twice",
            at(),
            j.job.dest.display()
        );
        jobs.push(j);
    }
    Ok(jobs)
}

/// What `fetch add` did.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Added {
    pub queue: String,
    pub listed: usize,
    pub added: usize,
    /// Listed jobs whose name or destination the queue already had.
    pub already_there: usize,
}

/// Add `jobs` to `queue`. Asks no outside host anything.
pub async fn add(db: &Db, queue: &str, jobs: &[NewJob]) -> anyhow::Result<Added> {
    let added = PgJobs::add(db, queue, jobs).await?;
    Ok(Added {
        queue: queue.to_owned(),
        listed: jobs.len(),
        added,
        already_there: jobs.len().saturating_sub(added),
    })
}

/// One pass over a queue.
#[derive(Debug, Clone)]
pub struct Pass {
    pub queue: String,
    /// The address requests leave from: budgets are kept per egress and policy.
    pub egress: String,
    /// This fetcher, for claims and the pacer's stamps. No two running
    /// fetchers may share one.
    pub owner: String,
    pub claims: QueueOptions,
    pub run: RunOptions,
}

/// Where `queue`'s partial downloads go under `part_dir`. A partial is named for its job, and
/// a name is one job only within a queue, so each queue has a directory of its own: two
/// queues that share `part_dir` never write one partial. Different queues get different
/// directories, whatever characters their names have.
pub fn partials_dir(part_dir: &Path, queue: &str) -> PathBuf {
    let mut name = String::from("queue-");
    for b in queue.bytes() {
        if b.is_ascii_alphanumeric() || b == b'-' || b == b'_' {
            name.push(char::from(b));
        } else {
            name.push_str(&format!("%{b:02x}"));
        }
    }
    part_dir.join(name)
}

/// Whether the pass's directories are ones a job's destination can be compared with. A job's
/// destination is an absolute path, so under a relative root every job would be refused and
/// left exhausted: that is an error before any job is claimed.
fn check_dirs(dest_roots: &[PathBuf], part_dir: &Path) -> anyhow::Result<()> {
    for root in dest_roots {
        anyhow::ensure!(
            root.is_absolute(),
            "{}: a destination root must be an absolute path",
            root.display()
        );
    }
    anyhow::ensure!(
        part_dir.is_absolute(),
        "{}: the partial directory must be an absolute path",
        part_dir.display()
    );
    Ok(())
}

/// Work through `pass.queue` until it is empty or the pass's limits end it.
/// Budgets, byte counts, jobs and status are all in the database.
pub async fn pass(
    db: Arc<Db>,
    policies: Policies,
    mut pass: Pass,
    stop: watch::Receiver<bool>,
) -> anyhow::Result<Status> {
    let engine = Arc::new(Engine::new(
        policies,
        Box::new(PgBudgets::new(Arc::clone(&db), &pass.egress).stamped_as(&pass.owner)),
        EngineOptions {
            who: format!("fetch {}", pass.queue),
            rate_file: None,
        },
    )?);
    check_dirs(&pass.claims.dest_roots, &pass.run.part_dir)?;
    // No job's destination is in the partial directory, this queue's or another's: a job
    // that could write there could replace a partial another job has already checked.
    pass.claims.reserved.push(pass.run.part_dir.clone());
    pass.run.part_dir = partials_dir(&pass.run.part_dir, &pass.queue);
    // `run` measures free space on both, so a first pass on a fresh host needs them to exist.
    for dir in [&pass.run.part_dir, &pass.run.out] {
        tokio::fs::create_dir_all(dir)
            .await
            .with_context(|| format!("{}: can't create the directory", dir.display()))?;
    }
    let store = Arc::new(PgJobs::new(db, &pass.queue, &pass.owner, pass.claims));
    // Both totals come from one query, so they describe the same jobs.
    let (jobs, bytes) = store.claimable().await?;
    let status = Status {
        archives: usize::try_from(jobs).unwrap_or(usize::MAX),
        bytes_total: bytes,
        ..Status::default()
    };
    // A download can outlast the lease, so the pass's claims are renewed while it runs. The
    // runner's stop signal is the renewals': a claim another fetcher took, or claims that
    // could not be renewed in time, stop every transfer before two fetchers write one file.
    let kept = store.keep_claims(stop);
    let result = run::run(
        engine,
        Arc::clone(&store) as _,
        pass.run,
        status,
        kept.stop.clone(),
    )
    .await;
    match kept.gave_up() {
        Some(why) => Err(anyhow::anyhow!("the pass stopped: {why}")),
        None => result,
    }
}

/// Jobs of one batch, by state.
#[derive(Debug, Clone, Default, PartialEq, Serialize)]
pub struct Counts {
    pub queued: u64,
    pub claimed: u64,
    pub done: u64,
    pub exhausted: u64,
    /// Listed sizes of jobs not done (a cap, for a file no catalogue lists).
    pub bytes_left: u64,
    /// Bytes over the network for the jobs done.
    pub bytes_fetched: u64,
}

/// A queue's latest pass, as its fetcher last wrote it.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct LastRun {
    pub owner: String,
    pub age_secs: f64,
    pub status: serde_json::Value,
}

/// How a queue stands.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct QueueStatus {
    pub queue: String,
    #[serde(flatten)]
    pub total: Counts,
    /// Jobs a pass could claim now: queued and due, or claimed with the claim
    /// expired.
    pub waiting: u64,
    /// Verification failures no operator has cleared.
    pub checksum_failures: u64,
    pub held_back: u64,
    /// By batch; jobs with none are under the empty name.
    pub batches: BTreeMap<String, Counts>,
    pub last_run: Option<LastRun>,
}

/// How `queue` stands.
pub async fn status(db: &Db, queue: &str) -> anyhow::Result<QueueStatus> {
    let client = db.client().await?;
    let rows = client
        .query(
            "SELECT coalesce(batch, ''), state, count(*),
                    coalesce(sum(size), 0)::bigint, coalesce(sum(bytes), 0)::bigint
             FROM usnm_fetch.jobs WHERE queue=$1 GROUP BY 1, 2",
            &[&queue],
        )
        .await?;
    let mut total = Counts::default();
    let mut batches: BTreeMap<String, Counts> = BTreeMap::new();
    for r in &rows {
        let (batch, state): (String, String) = (r.get(0), r.get(1));
        let (n, size, bytes) = (unsigned(r.get(2)), unsigned(r.get(3)), unsigned(r.get(4)));
        for c in [&mut total, batches.entry(batch).or_default()] {
            match state.as_str() {
                "queued" => c.queued += n,
                "claimed" => c.claimed += n,
                "done" => c.done += n,
                _ => c.exhausted += n,
            }
            if state == "done" {
                c.bytes_fetched += bytes;
            } else {
                c.bytes_left += size;
            }
        }
    }
    let row = client
        .query_one(
            "SELECT
               (SELECT count(*) FROM usnm_fetch.jobs
                WHERE queue=$1 AND ((state='queued' AND not_before <= now())
                  OR (state='claimed' AND claim_expires < now()))),
               (SELECT count(*) FROM usnm_fetch.checksum_failures
                WHERE queue=$1 AND cleared_at IS NULL),
               (SELECT count(*) FROM usnm_fetch.held_back WHERE queue=$1)",
            &[&queue],
        )
        .await?;
    let last_run = client
        .query_opt(
            "SELECT owner, extract(epoch FROM now() - updated_at)::float8, status
             FROM usnm_fetch.runs WHERE queue=$1",
            &[&queue],
        )
        .await?
        .map(|r| LastRun {
            owner: r.get(0),
            age_secs: r.get(1),
            status: r.get(2),
        });
    Ok(QueueStatus {
        queue: queue.to_owned(),
        total,
        waiting: unsigned(row.get(0)),
        checksum_failures: unsigned(row.get(1)),
        held_back: unsigned(row.get(2)),
        batches,
        last_run,
    })
}

/// Something an operator should look at.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Alert {
    /// `slowed`, `exhausted`, `checksum_failures` or `stalled`.
    pub kind: &'static str,
    /// The queue, or the budget as `<egress>/<policy>`.
    pub subject: String,
    pub detail: String,
}

/// `fetch alerts` found some: the command's exit status says so.
#[derive(Debug)]
pub struct Raised(pub usize);

impl std::fmt::Display for Raised {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{} fetch alert(s)", self.0)
    }
}

impl std::error::Error for Raised {}

/// What `alerts` looks at.
#[derive(Debug, Clone)]
pub struct AlertOptions {
    pub queue: String,
    /// Only this egress's budgets; None for every egress.
    pub egress: Option<String>,
    /// Work waiting this long with no word from a fetcher is a stalled queue.
    pub stalled_after: Duration,
}

/// Whether a queue is stalled: a job has been there for the taking for longer
/// than `after`, and no fetcher has written its status in that time.
fn stalled(waiting_secs: Option<f64>, run_secs: Option<f64>, after: Duration) -> Option<String> {
    let after = after.as_secs_f64();
    let waited = waiting_secs.filter(|w| *w > after)?;
    let mins = |s: f64| (s / 60.0).round();
    match run_secs {
        Some(r) if r <= after => None,
        Some(r) => Some(format!(
            "a job has waited {} min and the last pass wrote its status {} min ago",
            mins(waited),
            mins(r)
        )),
        None => Some(format!(
            "a job has waited {} min and no pass has ever run",
            mins(waited)
        )),
    }
}

/// A budget's slow-down, if it still applies at `now_ms`.
fn slowed(state: &State, now_ms: u64) -> Option<String> {
    let s = state.slowed.as_ref()?;
    match s.until_ms {
        Some(until) if until <= now_ms => None,
        Some(until) => Some(format!(
            "slowed since {} for {} more min: {}",
            s.at,
            (until - now_ms).div_ceil(60_000),
            s.why
        )),
        None => Some(format!(
            "slowed since {} until it is reset: {}",
            s.at, s.why
        )),
    }
}

/// What needs an operator: a slowed budget, jobs that used up their tries,
/// verification failures on record, and a queue nothing is working through.
pub async fn alerts(db: &Db, o: &AlertOptions) -> anyhow::Result<Vec<Alert>> {
    let client = db.client().await?;
    let mut found = Vec::new();

    let rows = client
        .query(
            "SELECT egress, policy, state FROM usnm_fetch.budgets
             WHERE ($1::text IS NULL OR egress=$1) ORDER BY egress, policy",
            &[&o.egress],
        )
        .await?;
    let now_ms = epoch_ms_in(Duration::ZERO);
    for r in &rows {
        let (egress, policy): (String, String) = (r.get(0), r.get(1));
        let detail = match serde_json::from_value::<State>(r.get(2)) {
            Ok(state) => slowed(&state, now_ms),
            // The pacer treats a state it can't read as slowed; so does this.
            Err(e) => Some(format!("the budget's state can't be read: {e}")),
        };
        if let Some(detail) = detail {
            found.push(Alert {
                kind: "slowed",
                subject: format!("{egress}/{policy}"),
                detail,
            });
        }
    }

    let rows = client
        .query(
            "SELECT name, coalesce(last_error, ''), count(*) OVER ()
             FROM usnm_fetch.jobs WHERE queue=$1 AND state='exhausted'
             ORDER BY updated_at DESC, id DESC LIMIT $2",
            &[&o.queue, &NAMED],
        )
        .await?;
    if let Some(first) = rows.first() {
        let n = unsigned(first.get(2));
        let mut detail = format!("{n} job(s) used up their tries: ");
        let named: Vec<String> = rows
            .iter()
            .map(|r| {
                let (name, why): (String, String) = (r.get(0), r.get(1));
                if why.is_empty() {
                    name
                } else {
                    format!("{name} ({why})")
                }
            })
            .collect();
        detail.push_str(&named.join("; "));
        let more = n.saturating_sub(named.len() as u64);
        if more > 0 {
            detail.push_str(&format!("; and {more} more"));
        }
        found.push(Alert {
            kind: "exhausted",
            subject: o.queue.clone(),
            detail,
        });
    }

    let row = client
        .query_one(
            "SELECT
               (SELECT count(*) FROM usnm_fetch.checksum_failures
                WHERE queue=$1 AND cleared_at IS NULL),
               (SELECT extract(epoch FROM max(now() - CASE WHEN state='queued'
                    THEN greatest(not_before, created_at)
                    ELSE claim_expires END))::float8
                FROM usnm_fetch.jobs
                WHERE queue=$1 AND ((state='queued' AND not_before <= now())
                  OR (state='claimed' AND claim_expires < now()))),
               (SELECT extract(epoch FROM now() - updated_at)::float8
                FROM usnm_fetch.runs WHERE queue=$1)",
            &[&o.queue],
        )
        .await?;
    let failures = unsigned(row.get(0));
    if failures > 0 {
        found.push(Alert {
            kind: "checksum_failures",
            subject: o.queue.clone(),
            detail: format!(
                "{failures} download(s) had the wrong size or SHA-256 and haven't been cleared"
            ),
        });
    }
    if let Some(detail) = stalled(row.get(1), row.get(2), o.stalled_after) {
        found.push(Alert {
            kind: "stalled",
            subject: o.queue.clone(),
            detail,
        });
    }
    Ok(found)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::loc::global::Slowed;

    #[test]
    fn each_queue_has_its_own_partials_directory() {
        let dir = Path::new("/part");
        assert_eq!(partials_dir(dir, "loc-2026"), dir.join("queue-loc-2026"));
        // Nothing in a queue's name leaves the directory or names another queue's.
        assert_eq!(
            partials_dir(dir, "../a b"),
            dir.join("queue-%2e%2e%2fa%20b")
        );
        assert_eq!(partials_dir(dir, ""), dir.join("queue-"));
        assert_ne!(partials_dir(dir, "a/b"), partials_dir(dir, "a%2fb"));
        assert_ne!(partials_dir(dir, "a.b"), partials_dir(dir, "a_b"));
    }

    #[test]
    fn a_pass_takes_only_absolute_directories() {
        let roots = [PathBuf::from("/data/in"), PathBuf::from("/data/else")];
        check_dirs(&roots, Path::new("/data/in/.part")).unwrap();
        let relative = [PathBuf::from("/data/in"), PathBuf::from("out")];
        let e = check_dirs(&relative, Path::new("/data/in/.part")).unwrap_err();
        assert!(e.to_string().starts_with("out: a destination root"), "{e}");
        let e = check_dirs(&roots, Path::new(".part")).unwrap_err();
        assert!(e.to_string().starts_with(".part: the partial"), "{e}");
    }

    fn defaults() -> Defaults {
        Defaults {
            dest_dir: Some("/data/in".into()),
            max_bytes: Some(1000),
            priority: 0,
            requested_by: "test".into(),
            batch: Some("b".into()),
            max_attempts: 5,
        }
    }

    #[test]
    fn a_url_line_is_a_capped_job_named_for_its_last_segment() {
        let text = "# what to fetch\n\nhttps://example.org/a/one.tar.bz2?x=1\n";
        let jobs = parse_jobs(text, &defaults()).unwrap();
        assert_eq!(jobs.len(), 1);
        let j = &jobs[0];
        assert_eq!(j.job.name, "one.tar.bz2");
        assert_eq!(j.job.size, 1000);
        assert_eq!(j.job.sha256, None);
        assert_eq!(j.job.dest, PathBuf::from("/data/in/one.tar.bz2"));
        assert_eq!(j.job.sources, ["https://example.org/a/one.tar.bz2?x=1"]);
        assert_eq!((j.priority, j.max_attempts), (0, 5));
        assert_eq!(j.batch.as_deref(), Some("b"));
    }

    #[test]
    fn a_json_line_says_everything_for_itself() {
        let sha = "a".repeat(64);
        let text = format!(
            r#"{{"sources": ["https://mirror.example.org/x", "https://example.org/x"], "name": "x.bin", "size": 7, "sha256": "{sha}", "dest": "/else/x.bin", "priority": 9}}"#
        );
        let none = Defaults {
            dest_dir: None,
            max_bytes: None,
            ..defaults()
        };
        let jobs = parse_jobs(&text, &none).unwrap();
        let j = &jobs[0];
        assert_eq!((j.job.name.as_str(), j.job.size), ("x.bin", 7));
        assert_eq!(j.job.sha256.as_deref(), Some(sha.as_str()));
        assert_eq!(j.job.dest, PathBuf::from("/else/x.bin"));
        assert_eq!(j.job.sources.len(), 2);
        assert_eq!(j.priority, 9);
    }

    #[test]
    fn what_a_line_leaves_out_must_have_a_default() {
        let bare = Defaults {
            dest_dir: None,
            max_bytes: None,
            ..defaults()
        };
        let err = |text: &str, d: &Defaults| format!("{:#}", parse_jobs(text, d).unwrap_err());
        assert!(err("https://example.org/a.bin", &bare).contains("--max-bytes"));
        let capped = Defaults {
            max_bytes: Some(5),
            ..bare.clone()
        };
        assert!(err("https://example.org/a.bin", &capped).contains("--dest-dir"));
        // A cap is no listed size for a checked file.
        let sha = "b".repeat(64);
        let line = format!(r#"{{"sources": ["https://example.org/a.bin"], "sha256": "{sha}"}}"#);
        assert!(err(&line, &defaults()).contains("no size"));
    }

    #[test]
    fn bad_lines_are_refused_with_their_line_number() {
        let err = |text: &str| format!("{:#}", parse_jobs(text, &defaults()).unwrap_err());
        assert!(err("\nnot a url").starts_with("line 2"));
        assert!(err("https://example.org/dir/").contains("no file name"));
        assert!(err(r#"{"sources": []}"#).contains("no source"));
        assert!(err(r#"{"sources": ["https://example.org/a"], "extra": 1}"#).contains("line 1"));
        assert!(
            err(r#"{"sources": ["https://example.org/a"], "dest": "rel/a"}"#).contains("absolute")
        );
        let twice = "https://example.org/a.bin\nhttps://other.example.org/a.bin";
        assert!(err(twice).contains("line 2: a.bin is listed twice"));
        let dest = r#"https://example.org/a.bin
{"sources": ["https://example.org/b.bin"], "dest": "/data/in/a.bin"}"#;
        assert!(err(dest).contains("a destination twice"));
    }

    #[test]
    fn a_queue_is_stalled_only_with_old_work_and_no_recent_pass() {
        let after = Duration::from_secs(3600);
        assert_eq!(stalled(None, None, after), None);
        assert_eq!(stalled(Some(60.0), None, after), None);
        assert_eq!(stalled(Some(7200.0), Some(120.0), after), None);
        assert!(stalled(Some(7200.0), Some(5400.0), after)
            .unwrap()
            .contains("120 min"));
        assert!(stalled(Some(7200.0), None, after)
            .unwrap()
            .contains("no pass has ever run"));
    }

    #[test]
    fn a_slow_down_counts_until_it_ends() {
        let state = |until_ms| State {
            slowed: Some(Slowed {
                at: "2026-01-01T00:00:00Z".into(),
                why: "429".into(),
                until_ms,
            }),
            ..State::default()
        };
        assert_eq!(slowed(&State::default(), 1000), None);
        assert_eq!(slowed(&state(Some(1000)), 1000), None);
        assert!(slowed(&state(Some(61_000)), 1000)
            .unwrap()
            .contains("1 more min"));
        assert!(slowed(&state(None), 1000)
            .unwrap()
            .contains("until it is reset"));
    }
}
