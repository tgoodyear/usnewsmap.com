//! Settling uncertain submits (docs/boinc/server/batch-scheduler.md). A bridge that stops between
//! `submitting` and the end of `create_work` leaves jobs that stop every plan's new work. Their
//! workunit's name was fixed before `create_work` ran. If the BOINC database has that name, the
//! submit went through and the jobs become `submitted`. A missing name is no proof that there
//! never was a workunit, so the jobs are left until a person who has checked names the workunit.
use crate::{bundle::submit::bundle_dir, load, recall, submit, Lock, LockHeld, Record, Stage};
use anyhow::{bail, ensure, Context};
use serde::Deserialize;
use std::{
    collections::{BTreeMap, BTreeSet},
    path::{Path, PathBuf},
    time::{Duration, SystemTime},
};
use usnm_ocr_contract::boinc::{
    self,
    bundle::{Bundle, JOB_FILE, MAX_JSON},
};

/// How long after the last write of a job's journal no submit of it can still be at work. The
/// controllers' submit step is stopped after 35 minutes, and the one that was at work held the
/// root's lock all along, which a settle takes too.
const SETTLE_AFTER: Duration = Duration::from_secs(60 * 60);

/// A submit this old may have made a workunit that is gone: `db_purge` deletes finished ones after
/// 30 days (`boinc/project/config.xml.template`).
const ABSENT_BEFORE: Duration = Duration::from_secs(14 * 24 * 60 * 60);

#[derive(Debug, clap::Args)]
pub struct SettleArgs {
    /// The hand-off root that holds the journal.
    #[arg(long)]
    pub root: PathBuf,
    /// The inventory batch-inventory.py has just written: it names the jobs to look at, so the
    /// journals are not read again.
    #[arg(long)]
    pub inventory: PathBuf,
    #[command(flatten)]
    pub database: recall::Database,
    /// Settle only this workunit, as one that was never made, so its jobs can be submitted again.
    /// Check first what batch-scheduler.md lists: a missing workunit is no proof by itself.
    #[arg(long)]
    pub absent: Option<String>,
    /// Change the journals. Without it the command only prints what it would do.
    #[arg(long)]
    pub apply: bool,
}

#[derive(Deserialize)]
struct Inventory {
    jobs: BTreeMap<String, InventoryJob>,
}

#[derive(Deserialize)]
struct InventoryJob {
    stage: Stage,
    /// Where the assimilator left the job's output.
    spool: Option<String>,
}

/// One workunit whose submit is uncertain.
struct Unit {
    /// Its jobs that are `submitting`.
    uncertain: Vec<Record>,
    /// Another of its jobs is past `submitting`, archived or taken out of the bundle, or one has
    /// output, so the workunit was made.
    seen: bool,
    /// When the last of its uncertain jobs was prepared, if that is known for all of them.
    prepared: Option<SystemTime>,
    /// Since the last write of any of its uncertain jobs' journals.
    age: Duration,
}

/// What the database has under a workunit's name.
#[derive(Clone, Copy)]
struct Found {
    transitioner_flags: u32,
    results: u64,
    assignments: u64,
    max_error_results: u32,
    create_time: u64,
}

pub async fn settle(args: SettleArgs) -> anyhow::Result<()> {
    let query = async |sql: String| args.database.query(&sql).await;
    settle_with(&args, query, SystemTime::now(), |line| println!("{line}")).await
}

async fn settle_with<Q>(
    args: &SettleArgs,
    query: Q,
    now: SystemTime,
    mut print: impl FnMut(serde_json::Value),
) -> anyhow::Result<()>
where
    Q: AsyncFn(String) -> anyhow::Result<String>,
{
    let inventory: Inventory = serde_json::from_slice(
        &std::fs::read(&args.inventory)
            .with_context(|| format!("reading {}", args.inventory.display()))?,
    )
    .context("reading the inventory")?;
    let named: BTreeSet<&str> = inventory
        .jobs
        .iter()
        .filter(|(_, job)| job.stage == Stage::Submitting)
        .map(|(id, _)| id.as_str())
        .collect();
    if named.is_empty() && args.absent.is_none() {
        return Ok(());
    }
    // A submit holds this from before it writes `submitting` until `create_work` has ended.
    let _lock = match Lock::take(&args.root) {
        Err(error) if error.is::<LockHeld>() && args.absent.is_none() => {
            print(serde_json::json!({
                "event": "boinc_uncertain_submits_skipped", "jobs": named.len(),
                "reason": "another step, maybe the submit, is at work in the hand-off root",
            }));
            return Ok(());
        }
        taken => taken?,
    };
    if let Some(name) = &args.absent {
        return settle_absent(args, name, &named, &inventory.jobs, query, now, print).await;
    }
    let mut left = |workunit: Option<&str>, jobs: &[&str], reason: String| {
        print(serde_json::json!({
            "event": "boinc_uncertain_submit", "action": "left", "workunit": workunit,
            "jobs": jobs, "reason": reason,
        }));
    };
    let mut units = BTreeMap::new();
    let mut gathered = BTreeSet::new();
    for id in named {
        // Under the lock, since the inventory may be older than the submit's last write.
        let record = match submitting(&args.root, id) {
            Ok(Some(record)) => record,
            Ok(None) => continue,
            Err(error) => {
                left(None, &[id], format!("{error:#}"));
                continue;
            }
        };
        let name = record.workunit();
        // A bundle is gathered with its first page, whatever came of it.
        if !gathered.insert(name.clone()) {
            continue;
        }
        match unit(&args.root, record, &inventory.jobs, now) {
            Ok(unit) => {
                units.insert(name, unit);
            }
            Err(error) => left(Some(&name), &[id], format!("{error:#}")),
        }
    }
    let due: Vec<&String> = units
        .iter()
        .filter(|(_, unit)| unit.age >= SETTLE_AFTER)
        .map(|(name, _)| name)
        .collect();
    let mut found = BTreeMap::new();
    for names in due.chunks(recall::NAMES_PER_QUERY) {
        found.extend(rows(&query(units_sql(names)?).await?, names)?);
    }
    let mut failed = None;
    for (name, unit) in &mut units {
        let (action, reason) = match why_left(unit, found.get(name)) {
            Some(reason) => ("left", reason.to_owned()),
            None if !args.apply => ("would be submitted", EXISTS.to_owned()),
            None => match submit::record_outcome(&args.root, &mut unit.uncertain, true) {
                Ok(()) => ("submitted", EXISTS.to_owned()),
                // The other units don't depend on this one's journals.
                Err(error) => {
                    let reason = format!("the journal could not be written: {error:#}");
                    failed.get_or_insert(error.context(format!("settling {name}")));
                    ("left", reason)
                }
            },
        };
        print(line(name, unit, action, &reason));
    }
    failed.map_or(Ok(()), Err)
}

const EXISTS: &str = "the workunit exists";

fn line(name: &str, unit: &Unit, action: &str, reason: &str) -> serde_json::Value {
    serde_json::json!({
        "event": "boinc_uncertain_submit", "action": action, "workunit": name,
        "jobs": unit.uncertain.iter().map(|r| &r.job.id).collect::<Vec<_>>(),
        "age_secs": unit.age.as_secs(), "reason": reason,
    })
}

/// Puts the jobs of workunit `name` back to `reserved`, on the word of a person who has checked
/// that it was never made. Whatever speaks against that is an error, and nothing changes.
async fn settle_absent<Q>(
    args: &SettleArgs,
    name: &str,
    named: &BTreeSet<&str>,
    inventory: &BTreeMap<String, InventoryJob>,
    query: Q,
    now: SystemTime,
    mut print: impl FnMut(serde_json::Value),
) -> anyhow::Result<()>
where
    Q: AsyncFn(String) -> anyhow::Result<String>,
{
    let mut record = None;
    for id in named {
        // Another job's unreadable journal is not this one's.
        record = submitting(&args.root, id).ok().flatten();
        if record.as_ref().is_some_and(|r| r.workunit() == name) {
            break;
        }
        record = None;
    }
    let record = record.with_context(|| {
        format!("no readable journal that the inventory lists as submitting names {name}")
    })?;
    let mut unit = unit(&args.root, record, inventory, now)?;
    ensure!(
        unit.age >= SETTLE_AFTER,
        "{name} is left: its submit may still be running"
    );
    for record in &unit.uncertain {
        let age = since_prepared(record, now)
            .with_context(|| format!("{name} is left: the age of its submit is not known"))?;
        ensure!(
            age < ABSENT_BEFORE,
            "{name} is left: job {} was prepared {} days ago, and a finished workunit may have \
             been purged since",
            record.job.id,
            age.as_secs() / (24 * 60 * 60)
        );
    }
    ensure!(
        !unit.seen,
        "{name} is left: one of its jobs is past submitting, archived, was taken out of this \
         bundle, or has output"
    );
    let asked = name.to_owned();
    let names = [&asked];
    ensure!(
        rows(&query(units_sql(&names)?).await?, &names)?.is_empty(),
        "{name} is left: the workunit exists"
    );
    let action = if args.apply {
        submit::record_outcome(&args.root, &mut unit.uncertain, false)
            .with_context(|| format!("settling {name}"))?;
        "reserved"
    } else {
        "would be reserved"
    };
    print(line(
        name,
        &unit,
        action,
        "no workunit has this name, and a person says that it was never made",
    ));
    Ok(())
}

/// Job `id`'s journal, or nothing if it is no longer `submitting`.
fn submitting(root: &Path, id: &str) -> anyhow::Result<Option<Record>> {
    ensure!(boinc::is_sha256(id), "invalid job id");
    Ok(Some(load(root, id)?).filter(|record| record.stage == Stage::Submitting))
}

/// The workunit `record` was being submitted in.
fn unit(
    root: &Path,
    record: Record,
    inventory: &BTreeMap<String, InventoryJob>,
    now: SystemTime,
) -> anyhow::Result<Unit> {
    ensure!(
        record.retry.is_none(),
        "a retry's submit also holds a native reservation; reconcile it by hand"
    );
    let (members, was_member) = match &record.bundle {
        None => (vec![record], false),
        Some(bundle) => members(root, bundle, &record.job.id)?,
    };
    let has_output = |r: &Record| {
        inventory
            .get(&r.job.id)
            .is_some_and(|job| job.spool.is_some())
    };
    let seen = was_member
        || members
            .iter()
            .any(|r| r.stage != Stage::Submitting || has_output(r));
    let uncertain: Vec<Record> = members
        .into_iter()
        .filter(|r| r.stage == Stage::Submitting)
        .collect();
    let prepared = uncertain
        .iter()
        .map(|r| prepared(r).ok())
        .collect::<Option<Vec<_>>>()
        .and_then(|times| times.into_iter().max());
    let mut age = Duration::MAX;
    for record in &uncertain {
        age = age.min(since_written(root, &record.job.id, now)?);
    }
    Ok(Unit {
        uncertain,
        seen,
        prepared,
        age,
    })
}

/// The jobs whose journal names `bundle`, and whether another was taken out of it again or has
/// been archived, which only happens once its workunit has come back. The bundle's own file, which is written before the
/// first of them, lists all its pages, so the other journals need no look.
fn members(root: &Path, bundle: &str, id: &str) -> anyhow::Result<(Vec<Record>, bool)> {
    let held: Bundle = serde_json::from_slice(
        &crate::read(&bundle_dir(root, bundle)?.join(JOB_FILE), MAX_JSON)
            .context("reading the bundle's page list")?,
    )
    .context("reading the bundle's page list")?;
    held.validate()?;
    ensure!(
        held.id == bundle && held.pages.iter().any(|p| p.job.id == id),
        "the bundle's page list is another bundle's"
    );
    let mut members = vec![];
    let mut was_member = false;
    for page in &held.pages {
        let record = match load(root, &page.job.id) {
            Err(error) if is_missing(&error) => {
                was_member = true;
                continue;
            }
            loaded => loaded?,
        };
        // A stop while the pages were being marked leaves the rest reserved, in no bundle.
        if record.bundle.as_deref() == Some(bundle) {
            members.push(record);
        } else {
            was_member |= [&record.left_bundle, &record.unbundled]
                .into_iter()
                .any(|left| left.as_deref() == Some(bundle));
        }
    }
    Ok((members, was_member))
}

fn is_missing(error: &anyhow::Error) -> bool {
    error
        .chain()
        .filter_map(|cause| cause.downcast_ref::<std::io::Error>())
        .any(|cause| cause.kind() == std::io::ErrorKind::NotFound)
}

/// When the job was prepared. Its stamp is set then and never changes, also when a restore writes
/// the journal again. The submit came later.
fn prepared(record: &Record) -> anyhow::Result<SystemTime> {
    Ok(
        chrono::NaiveDateTime::parse_from_str(&record.stamp, "%Y%m%dT%H%M%S%6fZ")
            .with_context(|| format!("job {} has no usable stamp", record.job.id))?
            .and_utc()
            .into(),
    )
}

fn since_prepared(record: &Record, now: SystemTime) -> anyhow::Result<Duration> {
    now.duration_since(prepared(record)?)
        .ok()
        .with_context(|| format!("job {}'s stamp is in the future", record.job.id))
}

/// The time since the journal's file was last written or put in place. The change time counts
/// too: a copy can carry an old modification time, never an old change time.
fn since_written(root: &Path, id: &str, now: SystemTime) -> anyhow::Result<Duration> {
    let file = std::fs::metadata(crate::dir(root, id)?.join("record.json"))?;
    #[cfg(unix)]
    let changed = {
        use std::os::unix::fs::MetadataExt;
        SystemTime::UNIX_EPOCH + Duration::from_secs(file.ctime().try_into()?)
    };
    #[cfg(not(unix))]
    let changed = file.modified()?;
    // A time in the future is no evidence of age.
    Ok(now
        .duration_since(file.modified()?.max(changed))
        .unwrap_or_default())
}

/// The last row of every answer, so a cut one is not read as missing workunits.
const END: &str = "end";

fn units_sql(names: &[&String]) -> anyhow::Result<String> {
    ensure!(
        names
            .iter()
            .all(|n| n.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')),
        "invalid workunit name in the journal"
    );
    let names = names
        .iter()
        .map(|n| format!("'{n}'"))
        .collect::<Vec<_>>()
        .join(",");
    // assignment has no index on workunitid, so its rows are counted in one pass and joined, as in
    // feed_collect.py. A subquery would read the whole table again for every workunit.
    Ok(format!(
        "SELECT w.name, w.transitioner_flags, \
         (SELECT COUNT(*) FROM result r WHERE r.workunitid=w.id), \
         IFNULL(x.n,0), w.max_error_results, w.create_time FROM workunit w \
         LEFT JOIN (SELECT workunitid, COUNT(*) AS n FROM assignment GROUP BY workunitid) x \
         ON x.workunitid=w.id WHERE w.name IN ({names}); SELECT '{END}'"
    ))
}

fn rows(out: &str, names: &[&String]) -> anyhow::Result<BTreeMap<String, Found>> {
    let mut lines: Vec<&str> = out.lines().collect();
    ensure!(lines.pop() == Some(END), "the workunit list was cut short");
    let mut found = BTreeMap::new();
    for line in lines {
        let columns: Vec<&str> = line.split('\t').collect();
        let [name, transitioner_flags, results, assignments, max_error_results, create_time] =
            columns[..]
        else {
            bail!("unexpected workunit row");
        };
        ensure!(
            names.iter().any(|n| *n == name),
            "an unasked workunit came back"
        );
        let row = Found {
            transitioner_flags: transitioner_flags.parse()?,
            results: results.parse()?,
            assignments: assignments.parse()?,
            max_error_results: max_error_results.parse()?,
            create_time: create_time.parse()?,
        };
        ensure!(
            found.insert(name.to_owned(), row).is_none(),
            "a workunit came back twice"
        );
    }
    Ok(found)
}

/// Why a unit is left as it is, or nothing if its workunit exists and can be collected.
fn why_left(unit: &Unit, found: Option<&Found>) -> Option<&'static str> {
    if unit.age < SETTLE_AFTER {
        return Some("its submit may still be running");
    }
    if let Some(found) = found {
        // A page that is reserved again after its journal was archived has the same job id, so a
        // workunit of its earlier run can still hold the name. This submit then made none.
        let Some(prepared) = unit.prepared else {
            return Some("the workunit exists, but it is not known when its jobs were prepared");
        };
        // create_time has whole seconds.
        let made =
            SystemTime::UNIX_EPOCH + Duration::from_secs(found.create_time.saturating_add(1));
        if made <= prepared {
            return Some(
                "the workunit is older than these jobs, so it is from an earlier run of the same \
                 pages; reconcile them by hand",
            );
        }
    }
    match found {
        // `create_work --target_host` inserts the workunit, which gets no results by itself, and
        // then its assignment. Without either no computer is ever given it.
        Some(found)
            if found.transitioner_flags != 0 && found.results == 0 && found.assignments == 0 =>
        {
            Some("the workunit exists for one host, but was never assigned to it")
        }
        // Only a unit for one host is made with 1, and the bridge sets it to 0 after
        // `create_work`. With 1 its first error would leave it open for good (#1919).
        Some(found) if found.max_error_results == 1 => Some(
            "the workunit exists, but the submit stopped before it set max_error_results to 0; \
             set it, and the next run settles the workunit",
        ),
        Some(_) => None,
        None if unit.seen => Some(
            "no workunit, but it was made: one of its jobs is past submitting, archived, was \
             taken out of this bundle, or has output",
        ),
        None => Some(
            "no workunit: a person checks that no create_work is still running, that the database \
             was not restored or failed over since the submit, that there is no partial output \
             and that the submit is under 14 days old, and then settles it with --absent",
        ),
    }
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use crate::bundle::submit::{submit, tests::Server};
    use serde_json::{json, Value};

    const HOUR: Duration = Duration::from_secs(60 * 60);

    /// A server with pages 1 and 2 left `submitting`, each in a workunit of its own.
    fn single() -> (Server, Vec<String>) {
        let (s, ids) = Server::new(&[1, 2]);
        for id in &ids {
            let mut record = load(&s.root, id).unwrap();
            record.stage = Stage::Submitting;
            record.error = Some("submission uncertain".into());
            crate::save(&s.root, &record).unwrap();
            prepared(&s, id, HOUR);
        }
        (s, ids)
    }

    /// Pages 1 and 2 left `submitting` by a bundle whose `create_work` failed, and its name.
    async fn bundled() -> (Server, Vec<String>, String) {
        let (s, ids) = Server::new(&[1, 2]);
        s.tool(true);
        submit(&s.root, &s.project, &ids, Some(124))
            .await
            .unwrap_err();
        let name = load(&s.root, &ids[0]).unwrap().workunit();
        assert!(name.starts_with("usnm_ocrb_"));
        for id in &ids {
            prepared(&s, id, HOUR);
        }
        (s, ids, name)
    }

    /// A retry of `parent`, left `submitting`, as `retry::prepare` makes it.
    fn retried(parent: Record) -> Record {
        let now = chrono::DateTime::parse_from_rfc3339("2026-10-25T12:00:00Z")
            .unwrap()
            .to_utc();
        let previous = parent.queued().unwrap();
        let mut job = parent.job.clone();
        job.v = boinc::Job::version_for(true, false);
        job.attempt = 1;
        job.retry_of = Some(parent.job.id.clone());
        job.message.queued_at = now.to_rfc3339_opts(chrono::SecondsFormat::Micros, true);
        job.id = job.identity().unwrap();
        let receipt = format!("boinc-{}", &job.id[..12]);
        let next = usnm_ocr_local::boinc::next_attempt(&previous, now, &receipt).unwrap();
        Record {
            retry: Some(crate::retry::Retry {
                previous_job: parent.job.id.clone(),
                previous_attempt: 0,
                previous_workunit: parent.workunit(),
                previous_ledger: crate::LedgerRow::from_queued(&previous),
                terminal: crate::TerminalFailure::from_marker(Some(b"0x2\n")),
                previous_error: "too many error results".into(),
                app_version_num: 27,
                reviewed_reason: "test".into(),
                native: None,
                provenance: None,
            }),
            ledger: Some(crate::LedgerRow::from_queued(&next)),
            job,
            ..parent
        }
    }

    fn stage(s: &Server, id: &str) -> Stage {
        load(&s.root, id).unwrap().stage
    }

    /// One run over the journals as they are.
    struct Run<'a> {
        /// The jobs that have output.
        spooled: &'a [&'a str],
        /// The database's workunits: the name, and the other columns.
        rows: &'a [(&'a str, &'a str)],
        /// How long ago the database's workunits were made.
        made: Duration,
        /// How long after the journals were written it is.
        age: Duration,
        absent: Option<&'a str>,
        apply: bool,
        /// A job whose journal can't be written.
        stuck: Option<&'a str>,
    }

    const RUN: Run = Run {
        spooled: &[],
        rows: &[],
        made: Duration::ZERO,
        age: Duration::from_secs(2 * 60 * 60),
        absent: None,
        apply: true,
        stuck: None,
    };

    impl Run<'_> {
        /// What the run printed, and how it ended.
        async fn on(self, s: &Server) -> (Vec<Value>, anyhow::Result<()>) {
            let mut jobs = serde_json::Map::new();
            for record in crate::records(&s.root).unwrap() {
                let id = record.job.id;
                let spool = self.spooled.contains(&id.as_str()).then_some("/results/0");
                jobs.insert(id, json!({"stage": record.stage, "spool": spool}));
            }
            let inventory = s.root.join("inventory.json");
            std::fs::write(&inventory, json!({"v": 1, "jobs": jobs}).to_string()).unwrap();
            let args = SettleArgs {
                root: s.root.clone(),
                inventory,
                database: recall::Database {
                    mysql_defaults_file: "unused".into(),
                    mysql_ca_file: "unused".into(),
                    database: "unused".into(),
                },
                absent: self.absent.map(str::to_owned),
                apply: self.apply,
            };
            let query = async |sql: String| {
                // The lock a submit needs is held while the database is asked.
                assert!(Lock::take(&s.root).is_err());
                if let Some(id) = self.stuck {
                    // A file can't be renamed onto a directory.
                    let journal = s.root.join("jobs").join(id).join("record.json");
                    std::fs::remove_file(&journal).unwrap();
                    std::fs::create_dir(&journal).unwrap();
                }
                let made = (SystemTime::now() - self.made)
                    .duration_since(SystemTime::UNIX_EPOCH)
                    .unwrap()
                    .as_secs();
                let mut out = String::new();
                for (name, columns) in self.rows {
                    if sql.contains(&format!("'{name}'")) {
                        out += &format!("{name}\t{columns}\t{made}\n");
                    }
                }
                Ok(out + END + "\n")
            };
            let mut lines = vec![];
            // The journals were written a moment ago, so the clock is moved and not the files.
            let now = SystemTime::now() + self.age;
            let ended = settle_with(&args, query, now, |line| lines.push(line)).await;
            (lines, ended)
        }

        /// The lines of a run that ends well.
        async fn lines(self, s: &Server) -> Vec<Value> {
            let (lines, ended) = self.on(s).await;
            ended.unwrap();
            lines
        }

        /// The error of a run that settles and prints nothing.
        async fn refused(self, s: &Server) -> String {
            let (lines, ended) = self.on(s).await;
            assert!(lines.is_empty(), "{lines:?}");
            format!("{:#}", ended.unwrap_err())
        }
    }

    /// The name of the workunit of job `id` alone.
    fn wu(id: &str) -> String {
        format!("usnm_{id}")
    }

    /// Writes job `id`'s journal as if it had been prepared `ago`.
    fn prepared(s: &Server, id: &str, ago: Duration) {
        let mut record = load(&s.root, id).unwrap();
        let at: chrono::DateTime<chrono::Utc> = (SystemTime::now() - ago).into();
        record.stamp = at.format("%Y%m%dT%H%M%S%6fZ").to_string();
        crate::save(&s.root, &record).unwrap();
    }

    #[tokio::test]
    async fn only_a_workunit_that_exists_is_settled_by_itself() {
        let (s, ids) = single();
        let name = wu(&ids[0]);
        let run = Run {
            rows: &[(&name, "0\t0\t0\t3")],
            ..RUN
        };
        let lines = run.lines(&s).await;
        assert_eq!(lines.len(), 2);
        let record = load(&s.root, &ids[0]).unwrap();
        assert_eq!((record.stage, record.error), (Stage::Submitted, None));
        // The missing one is left, and the line says what to check.
        let missing = lines.iter().find(|l| l["jobs"] == json!([ids[1]])).unwrap();
        assert_eq!(missing["action"], "left");
        assert!(missing["reason"].as_str().unwrap().contains("--absent"));
        let record = load(&s.root, &ids[1]).unwrap();
        assert_eq!(record.stage, Stage::Submitting);
        assert!(record.error.is_some());
    }

    #[tokio::test]
    async fn a_preview_changes_nothing() {
        let (s, ids) = single();
        let name = wu(&ids[0]);
        let rows = [(name.as_str(), "0\t0\t0\t3")];
        for (rows, absent, action) in [
            (&rows[..], None, "would be submitted"),
            (&[], Some(name.as_str()), "would be reserved"),
        ] {
            let run = Run {
                rows,
                absent,
                apply: false,
                ..RUN
            };
            let lines = run.lines(&s).await;
            assert!(lines.iter().any(|l| l["action"] == action), "{lines:?}");
            assert_eq!(stage(&s, &ids[0]), Stage::Submitting);
        }
    }

    #[tokio::test]
    async fn a_recent_submit_is_left() {
        let (s, ids) = single();
        let name = wu(&ids[0]);
        let run = Run {
            rows: &[(&name, "0\t0\t0\t3")],
            age: HOUR / 2,
            ..RUN
        };
        assert_eq!(run.lines(&s).await[0]["action"], "left");
        // Also when a copy has put an old journal back: the clock starts again.
        let path = s.root.join("jobs").join(&ids[0]).join("record.json");
        let file = std::fs::File::options().write(true).open(path).unwrap();
        file.set_modified(SystemTime::now() - HOUR * 5).unwrap();
        let run = Run {
            absent: Some(&name),
            age: HOUR / 2,
            ..RUN
        };
        assert!(run.refused(&s).await.contains("may still be running"));
        assert_eq!(stage(&s, &ids[0]), Stage::Submitting);
    }

    #[tokio::test]
    async fn a_running_submit_is_left() {
        let (s, ids) = single();
        let name = wu(&ids[0]);
        let _submit = Lock::take(&s.root).unwrap();
        let rows = [(name.as_str(), "0\t0\t0\t3")];
        let lines = Run { rows: &rows, ..RUN }.lines(&s).await;
        assert_eq!(lines[0]["event"], "boinc_uncertain_submits_skipped");
        // A person is told with an error.
        let run = Run {
            absent: Some(&name),
            ..RUN
        };
        run.refused(&s).await;
        assert_eq!(stage(&s, &ids[0]), Stage::Submitting);
    }

    #[tokio::test]
    async fn a_person_settles_one_missing_workunit() {
        let (s, ids) = single();
        let name = wu(&ids[0]);
        let run = Run {
            absent: Some(&name),
            ..RUN
        };
        let lines = run.lines(&s).await;
        assert_eq!(lines.len(), 1);
        assert_eq!(lines[0]["action"], "reserved");
        let record = load(&s.root, &ids[0]).unwrap();
        assert_eq!((record.stage, record.error), (Stage::Reserved, None));
        assert_eq!(stage(&s, &ids[1]), Stage::Submitting);
        // It is no longer uncertain, and so is a name nobody was submitting.
        for absent in [name, wu(&"a".repeat(64))] {
            let run = Run {
                absent: Some(&absent),
                ..RUN
            };
            assert!(run.refused(&s).await.contains("no readable journal"));
        }
    }

    #[tokio::test]
    async fn a_person_is_refused_when_the_workunit_may_have_been_made() {
        let (s, ids) = single();
        let name = wu(&ids[0]);
        let absent = Some(name.as_str());
        let run = Run {
            absent,
            rows: &[(&name, "0\t0\t0\t3")],
            ..RUN
        };
        assert!(run.refused(&s).await.contains("the workunit exists"));
        let run = Run {
            absent,
            spooled: &[&ids[0]],
            ..RUN
        };
        assert!(run.refused(&s).await.contains("has output"));
        // The journal was written a moment ago, as a restore would, but the job is 15 days old.
        prepared(&s, &ids[0], HOUR * 24 * 15);
        assert!(Run { absent, ..RUN }.refused(&s).await.contains("purged"));
        // No usable stamp, or one in the future, says nothing of the age.
        prepared(&s, &ids[0], Duration::ZERO);
        let mut record = load(&s.root, &ids[0]).unwrap();
        for stamp in ["s", "29990101T000000000000Z"] {
            record.stamp = stamp.into();
            crate::save(&s.root, &record).unwrap();
            assert!(Run { absent, ..RUN }
                .refused(&s)
                .await
                .contains("not known"));
        }
        assert_eq!(stage(&s, &ids[0]), Stage::Submitting);
        prepared(&s, &ids[0], HOUR * 24 * 13);
        Run { absent, ..RUN }.lines(&s).await;
        assert_eq!(stage(&s, &ids[0]), Stage::Reserved);
    }

    #[tokio::test]
    async fn a_half_made_targeted_workunit_is_left() {
        let (s, ids) = single();
        let names = [wu(&ids[0]), wu(&ids[1])];
        let rows = [
            (names[0].as_str(), "2\t0\t0\t0"),
            (names[1].as_str(), "2\t0\t1\t0"),
        ];
        Run { rows: &rows, ..RUN }.lines(&s).await;
        assert_eq!(stage(&s, &ids[0]), Stage::Submitting);
        assert_eq!(stage(&s, &ids[1]), Stage::Submitted);
    }

    #[tokio::test]
    async fn a_native_workunit_that_cannot_fail_for_good_is_left() {
        // The submit stops in create_work, so the bridge never gets to its UPDATE.
        let (s, id, created_with) = crate::submit::native_tests::stopped().await;
        assert_eq!(created_with, "1");
        assert_eq!(stage(&s, &id), Stage::Submitting);
        prepared(&s, &id, HOUR);
        let name = wu(&id);
        let row = format!("2\t0\t1\t{created_with}");
        let rows = [(name.as_str(), row.as_str())];
        let lines = Run { rows: &rows, ..RUN }.lines(&s).await;
        assert_eq!(lines[0]["action"], "left");
        assert!(lines[0]["reason"]
            .as_str()
            .unwrap()
            .contains("max_error_results to 0"));
        assert_eq!(stage(&s, &id), Stage::Submitting);
        // Once it is set, the next run settles it.
        let rows = [(name.as_str(), "2\t0\t1\t0")];
        Run { rows: &rows, ..RUN }.lines(&s).await;
        assert_eq!(stage(&s, &id), Stage::Submitted);
    }

    #[tokio::test]
    async fn a_journal_that_cannot_be_written_does_not_stop_the_others() {
        let (s, mut ids) = single();
        ids.sort();
        let names = [wu(&ids[0]), wu(&ids[1])];
        let rows = [
            (names[0].as_str(), "0\t0\t0\t3"),
            (names[1].as_str(), "0\t0\t0\t3"),
        ];
        let run = Run {
            rows: &rows,
            stuck: Some(&ids[0]),
            ..RUN
        };
        let (lines, ended) = run.on(&s).await;
        let actions: Vec<_> = lines.iter().map(|l| l["action"].clone()).collect();
        assert_eq!(actions, ["left", "submitted"]);
        assert!(lines[0]["reason"]
            .as_str()
            .unwrap()
            .contains("could not be written"));
        assert_eq!(stage(&s, &ids[1]), Stage::Submitted);
        let error = format!("{:#}", ended.unwrap_err());
        assert!(error.contains(&names[0]), "{error}");
    }

    #[tokio::test]
    async fn a_retry_is_left_to_a_person() {
        let (s, ids) = single();
        let retry = retried(load(&s.root, &ids[0]).unwrap());
        crate::save(&s.root, &retry).unwrap();
        let names = [retry.workunit(), wu(&ids[1])];
        let rows = [
            (names[0].as_str(), "0\t0\t0\t3"),
            (names[1].as_str(), "0\t0\t0\t3"),
        ];
        let lines = Run { rows: &rows, ..RUN }.lines(&s).await;
        let line = lines.iter().find(|l| l["workunit"] == json!(names[0]));
        assert_eq!(line.unwrap()["action"], "left");
        let run = Run {
            absent: Some(&names[0]),
            ..RUN
        };
        assert!(run.refused(&s).await.contains("native reservation"));
        assert_eq!(stage(&s, &retry.job.id), Stage::Submitting);
        // An ordinary page in the same run is settled.
        assert_eq!(stage(&s, &ids[1]), Stage::Submitted);
    }

    #[tokio::test]
    async fn a_bundle_settles_as_one() {
        for present in [true, false] {
            let (s, ids, name) = bundled().await;
            let rows = [(name.as_str(), "0\t0\t0\t3")];
            let run = Run {
                rows: if present { &rows } else { &[] },
                absent: (!present).then_some(&name),
                ..RUN
            };
            assert_eq!(run.lines(&s).await.len(), 1, "one line for the bundle");
            for id in &ids {
                let record = load(&s.root, id).unwrap();
                assert_eq!(record.bundle.is_some(), present);
                let settled = if present {
                    Stage::Submitted
                } else {
                    Stage::Reserved
                };
                assert_eq!(record.stage, settled);
            }
        }
    }

    #[tokio::test]
    async fn a_bundle_stopped_part_way_through_its_marks() {
        // Before create_work: the second page was not marked yet.
        let (s, ids, name) = bundled().await;
        let mut second = load(&s.root, &ids[1]).unwrap();
        second.stage = Stage::Reserved;
        second.bundle = None;
        crate::save(&s.root, &second).unwrap();
        let absent = Some(name.as_str());
        Run { absent, ..RUN }.lines(&s).await;
        assert_eq!(stage(&s, &ids[0]), Stage::Reserved);

        // After it: a page already marked submitted says that the workunit was made, and so does
        // one that has left the bundle since.
        for left in ["marked", "left_bundle", "unbundled"] {
            let (s, ids, name) = bundled().await;
            let mut second = load(&s.root, &ids[1]).unwrap();
            second.stage = Stage::Submitted;
            if left != "marked" {
                second.stage = Stage::Reserved;
                let bundle = second.bundle.take();
                if left == "unbundled" {
                    second.unbundled = bundle;
                } else {
                    second.left_bundle = bundle;
                }
            }
            crate::save(&s.root, &second).unwrap();
            let lines = RUN.lines(&s).await;
            assert!(lines[0]["reason"].as_str().unwrap().contains("was made"));
            let absent = Some(name.as_str());
            assert!(Run { absent, ..RUN }
                .refused(&s)
                .await
                .contains("was taken out"));
            assert_eq!(stage(&s, &ids[0]), Stage::Submitting, "{left}");
            let rows = [(name.as_str(), "0\t1\t0\t3")];
            Run { rows: &rows, ..RUN }.lines(&s).await;
            assert_eq!(stage(&s, &ids[0]), Stage::Submitted);
            assert_eq!(stage(&s, &ids[1]), second.stage);
        }
    }

    #[tokio::test]
    async fn a_bundle_with_an_archived_page_is_settled_when_its_workunit_exists() {
        let (s, ids, name) = bundled().await;
        std::fs::remove_dir_all(s.root.join("jobs").join(&ids[1])).unwrap();
        let absent = Some(name.as_str());
        let refused = Run { absent, ..RUN }.refused(&s).await;
        assert!(refused.contains("archived"), "{refused}");
        assert_eq!(stage(&s, &ids[0]), Stage::Submitting);
        let rows = [(name.as_str(), "0\t1\t0\t3")];
        Run { rows: &rows, ..RUN }.lines(&s).await;
        assert_eq!(stage(&s, &ids[0]), Stage::Submitted);
    }

    #[tokio::test]
    async fn a_workunit_of_an_earlier_run_settles_nothing() {
        // Both were prepared an hour ago.
        let (one, ids) = single();
        let (two, pages, bundle) = bundled().await;
        for (s, id, name) in [(&one, &ids[0], wu(&ids[0])), (&two, &pages[0], bundle)] {
            let rows = [(name.as_str(), "0\t1\t0\t3")];
            let run = Run {
                rows: &rows,
                made: HOUR * 2,
                ..RUN
            };
            let lines = run.lines(s).await;
            let line = lines.iter().find(|l| l["workunit"] == json!(name)).unwrap();
            assert_eq!(line["action"], "left");
            assert!(line["reason"].as_str().unwrap().contains("earlier run"));
            assert_eq!(stage(s, id), Stage::Submitting);
        }
        // Without a usable stamp nobody can tell.
        let mut record = load(&one.root, &ids[0]).unwrap();
        record.stamp = "s".into();
        crate::save(&one.root, &record).unwrap();
        let name = wu(&ids[0]);
        let rows = [(name.as_str(), "0\t1\t0\t3")];
        Run { rows: &rows, ..RUN }.lines(&one).await;
        assert_eq!(stage(&one, &ids[0]), Stage::Submitting);
    }

    #[tokio::test]
    async fn a_bundle_without_its_page_list_is_left() {
        let (s, ids, name) = bundled().await;
        let bundle = load(&s.root, &ids[0]).unwrap().bundle.unwrap();
        std::fs::remove_file(bundle_dir(&s.root, &bundle).unwrap().join(JOB_FILE)).unwrap();
        let lines = RUN.lines(&s).await;
        // Its pages' list is looked for once, not once for each page.
        assert_eq!(lines.len(), 1);
        assert_eq!(lines[0]["action"], "left");
        assert_eq!(lines[0]["workunit"], json!(name));
        assert_eq!(stage(&s, &ids[0]), Stage::Submitting);
    }

    #[test]
    fn assignments_are_counted_in_one_pass() {
        let sql = units_sql(&[&wu("a"), &wu("b")]).unwrap();
        assert!(sql.contains(
            "LEFT JOIN (SELECT workunitid, COUNT(*) AS n FROM assignment GROUP BY workunitid) x"
        ));
        assert_eq!(sql.matches("FROM assignment").count(), 1);
        assert!(!sql.contains("FROM assignment a WHERE"));
        assert!(sql.contains("IN ('usnm_a','usnm_b')"));
    }

    #[test]
    fn a_cut_or_strange_answer_is_refused() {
        let name = "usnm_a".to_owned();
        let names = [&name];
        assert!(rows("", &names).is_err());
        assert!(rows("usnm_a\t0\t0\t0\t3\t9\n", &names).is_err());
        assert!(rows("usnm_b\t0\t0\t0\t3\t9\nend\n", &names).is_err());
        assert!(rows("usnm_a\t0\t0\t0\t3\nend\n", &names).is_err());
        let found = rows("usnm_a\t0\t0\t0\t3\t9\nend\n", &names).unwrap();
        assert_eq!((found.len(), found[&name].create_time), (1, 9));
        assert!(rows("end\n", &names).unwrap().is_empty());
    }
}
