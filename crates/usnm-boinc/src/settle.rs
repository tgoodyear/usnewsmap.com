//! Settling uncertain submits (docs/boinc/server/batch-scheduler.md). A bridge that stops between
//! `submitting` and the end of `create_work` leaves jobs that stop every plan's new work. Their
//! workunit's name was fixed before `create_work` ran, so once no submit can still be running the
//! BOINC database says whether the workunit exists. A job is changed only on clear evidence; any
//! other is left as it is and named in the output.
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

/// Past this a missing workunit proves nothing: `db_purge` deletes finished ones after 30 days
/// (`boinc/project/config.xml.template`), so it may have existed.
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
    /// Another of its jobs is past `submitting`, or has output.
    seen: bool,
    /// Since the last write of any of its uncertain jobs' journals.
    age: Duration,
}

/// What the database has under a workunit's name.
#[derive(Clone, Copy)]
struct Found {
    transitioner_flags: u32,
    results: u64,
    assignments: u64,
}

enum Verdict {
    Present,
    Absent,
    Unclear(&'static str),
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
    if named.is_empty() {
        return Ok(());
    }
    // A submit holds this from before it writes `submitting` until `create_work` has ended.
    let _lock = match Lock::take(&args.root) {
        Err(error) if error.is::<LockHeld>() => {
            print(serde_json::json!({
                "event": "boinc_uncertain_submits_skipped", "jobs": named.len(),
                "reason": "another step, maybe the submit, is at work in the hand-off root",
            }));
            return Ok(());
        }
        taken => taken?,
    };
    let mut units = BTreeMap::new();
    for id in named {
        // Under the lock, since the inventory may be older than the submit's last write.
        match unit(&args.root, id, &inventory.jobs, now) {
            Ok(None) => {}
            Ok(Some((name, unit))) => {
                units.insert(name, unit);
            }
            Err(error) => print(serde_json::json!({
                "event": "boinc_uncertain_submit", "action": "left", "job": id,
                "reason": format!("{error:#}"),
            })),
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
    for (name, unit) in &mut units {
        let (action, reason) = match verdict(unit, found.get(name)) {
            Verdict::Unclear(reason) => ("left", reason),
            known => {
                let present = matches!(known, Verdict::Present);
                if args.apply {
                    submit::record_outcome(&args.root, &mut unit.uncertain, present)
                        .with_context(|| format!("settling {name}"))?;
                }
                let action = match (args.apply, present) {
                    (true, true) => "submitted",
                    (true, false) => "reserved",
                    (false, true) => "would be submitted",
                    (false, false) => "would be reserved",
                };
                let reason = if present {
                    "the workunit exists"
                } else {
                    "the workunit was never created"
                };
                (action, reason)
            }
        };
        print(serde_json::json!({
            "event": "boinc_uncertain_submit", "action": action, "workunit": name,
            "jobs": unit.uncertain.iter().map(|r| &r.job.id).collect::<Vec<_>>(),
            "age_secs": unit.age.as_secs(), "reason": reason,
        }));
    }
    Ok(())
}

/// The workunit job `id` was being submitted in, or nothing if the job is no longer `submitting`.
fn unit(
    root: &Path,
    id: &str,
    inventory: &BTreeMap<String, InventoryJob>,
    now: SystemTime,
) -> anyhow::Result<Option<(String, Unit)>> {
    ensure!(boinc::is_sha256(id), "invalid job id");
    let record = load(root, id)?;
    if record.stage != Stage::Submitting {
        return Ok(None);
    }
    ensure!(
        record.retry.is_none(),
        "a retry's submit also holds a native reservation; reconcile it by hand"
    );
    let name = record.workunit();
    let members = match &record.bundle {
        None => vec![record],
        Some(bundle) => members(root, bundle, id)?,
    };
    let has_output = |r: &Record| {
        inventory
            .get(&r.job.id)
            .is_some_and(|job| job.spool.is_some())
    };
    let seen = members
        .iter()
        .any(|r| r.stage != Stage::Submitting || has_output(r));
    let uncertain: Vec<Record> = members
        .into_iter()
        .filter(|r| r.stage == Stage::Submitting)
        .collect();
    let mut age = Duration::MAX;
    for record in &uncertain {
        age = age.min(since_written(root, &record.job.id, now)?);
    }
    Ok(Some((
        name,
        Unit {
            uncertain,
            seen,
            age,
        },
    )))
}

/// The jobs whose journal names `bundle`. The bundle's own file, which is written before the
/// first of them, lists all its pages, so the other journals need no look.
fn members(root: &Path, bundle: &str, id: &str) -> anyhow::Result<Vec<Record>> {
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
    for page in &held.pages {
        let record = load(root, &page.job.id)?;
        // A stop while the pages were being marked leaves the rest reserved, in no bundle.
        if record.bundle.as_deref() == Some(bundle) {
            members.push(record);
        }
    }
    Ok(members)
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
    Ok(format!(
        "SELECT w.name, w.transitioner_flags, \
         (SELECT COUNT(*) FROM result r WHERE r.workunitid=w.id), \
         (SELECT COUNT(*) FROM assignment a WHERE a.workunitid=w.id) \
         FROM workunit w WHERE w.name IN ({names}); SELECT '{END}'"
    ))
}

fn rows(out: &str, names: &[&String]) -> anyhow::Result<BTreeMap<String, Found>> {
    let mut lines: Vec<&str> = out.lines().collect();
    ensure!(lines.pop() == Some(END), "the workunit list was cut short");
    let mut found = BTreeMap::new();
    for line in lines {
        let columns: Vec<&str> = line.split('\t').collect();
        let [name, transitioner_flags, results, assignments] = columns[..] else {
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
        };
        ensure!(
            found.insert(name.to_owned(), row).is_none(),
            "a workunit came back twice"
        );
    }
    Ok(found)
}

fn verdict(unit: &Unit, found: Option<&Found>) -> Verdict {
    if unit.age < SETTLE_AFTER {
        return Verdict::Unclear("its submit may still be running");
    }
    match found {
        // `create_work --target_host` inserts the workunit, which gets no results by itself, and
        // then its assignment. Without either no computer is ever given it.
        Some(found)
            if found.transitioner_flags != 0 && found.results == 0 && found.assignments == 0 =>
        {
            Verdict::Unclear("the workunit exists for one host, but was never assigned to it")
        }
        Some(_) => Verdict::Present,
        None if unit.seen => {
            Verdict::Unclear("no workunit, but one of its jobs is past submitting or has output")
        }
        None if unit.age >= ABSENT_BEFORE => {
            Verdict::Unclear("no workunit, but a finished one may have been purged since")
        }
        None => Verdict::Absent,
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

    /// Settles with the inventory of the journals as they are, `age` after they were written.
    /// `spooled` has output, and the database has `rows`.
    async fn run(
        s: &Server,
        spooled: &[&str],
        rows: &[(&str, &str)],
        age: Duration,
        apply: bool,
    ) -> anyhow::Result<Vec<Value>> {
        let mut jobs = serde_json::Map::new();
        for record in crate::records(&s.root).unwrap() {
            let id = record.job.id;
            let spool = spooled.contains(&id.as_str()).then_some("/results/0");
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
            apply,
        };
        let query = async |sql: String| {
            // The lock a submit needs is held while the database is asked.
            assert!(Lock::take(&s.root).is_err());
            let mut out = String::new();
            for (name, columns) in rows {
                if sql.contains(&format!("'{name}'")) {
                    out += &format!("{name}\t{columns}\n");
                }
            }
            Ok(out + END + "\n")
        };
        let mut lines = vec![];
        // The journals were written a moment ago, so the clock is moved and not the files.
        let now = SystemTime::now() + age;
        settle_with(&args, query, now, |line| lines.push(line)).await?;
        Ok(lines)
    }

    #[tokio::test]
    async fn the_workunits_name_settles_both_ways() {
        let (s, ids) = single();
        let name = format!("usnm_{}", ids[0]);
        let lines = run(&s, &[], &[(&name, "0\t0\t0")], HOUR * 2, true)
            .await
            .unwrap();
        assert_eq!(lines.len(), 2);
        assert_eq!(stage(&s, &ids[0]), Stage::Submitted);
        assert_eq!(stage(&s, &ids[1]), Stage::Reserved);
        for id in &ids {
            assert_eq!(load(&s.root, id).unwrap().error, None);
        }
        // Nothing is left to look at, so the next run asks nothing.
        assert!(run(&s, &[], &[], HOUR * 2, true).await.unwrap().is_empty());
    }

    #[tokio::test]
    async fn a_preview_changes_nothing() {
        let (s, ids) = single();
        let lines = run(&s, &[], &[], HOUR * 2, false).await.unwrap();
        assert_eq!(lines[0]["action"], "would be reserved");
        assert_eq!(stage(&s, &ids[0]), Stage::Submitting);
    }

    #[tokio::test]
    async fn a_recent_submit_is_left() {
        let (s, ids) = single();
        let lines = run(&s, &[], &[], HOUR / 2, true).await.unwrap();
        assert_eq!(lines[0]["action"], "left");
        assert_eq!(stage(&s, &ids[0]), Stage::Submitting);
    }

    #[tokio::test]
    async fn a_running_submit_is_left() {
        let (s, ids) = single();
        let submit = Lock::take(&s.root).unwrap();
        let lines = run(&s, &[], &[], HOUR * 2, true).await.unwrap();
        assert_eq!(lines[0]["event"], "boinc_uncertain_submits_skipped");
        assert_eq!(stage(&s, &ids[0]), Stage::Submitting);
        drop(submit);
        run(&s, &[], &[], HOUR * 2, true).await.unwrap();
        assert_eq!(stage(&s, &ids[0]), Stage::Reserved);
    }

    #[tokio::test]
    async fn an_old_copy_of_a_journal_is_not_old_evidence() {
        let (s, ids) = single();
        let path = s.root.join("jobs").join(&ids[0]).join("record.json");
        let file = std::fs::File::options().write(true).open(path).unwrap();
        file.set_modified(SystemTime::now() - HOUR * 5).unwrap();
        run(&s, &[], &[], HOUR / 2, true).await.unwrap();
        assert_eq!(stage(&s, &ids[0]), Stage::Submitting);
    }

    #[tokio::test]
    async fn a_missing_workunit_is_not_always_proof() {
        let (s, ids) = single();
        // Output without a workunit, and a submit old enough for db_purge.
        for (spooled, age) in [(vec![ids[0].as_str()], HOUR * 2), (vec![], HOUR * 24 * 15)] {
            run(&s, &spooled, &[], age, true).await.unwrap();
            assert_eq!(stage(&s, &ids[0]), Stage::Submitting);
        }
        // A workunit that is there is proof at any age.
        let name = format!("usnm_{}", ids[0]);
        run(&s, &[], &[(&name, "0\t1\t0")], HOUR * 24 * 15, true)
            .await
            .unwrap();
        assert_eq!(stage(&s, &ids[0]), Stage::Submitted);
    }

    #[tokio::test]
    async fn a_half_made_targeted_workunit_is_left() {
        let (s, ids) = single();
        let names: Vec<String> = ids.iter().map(|id| format!("usnm_{id}")).collect();
        let rows = [
            (names[0].as_str(), "2\t0\t0"),
            (names[1].as_str(), "2\t0\t1"),
        ];
        run(&s, &[], &rows, HOUR * 2, true).await.unwrap();
        assert_eq!(stage(&s, &ids[0]), Stage::Submitting);
        assert_eq!(stage(&s, &ids[1]), Stage::Submitted);
    }

    #[tokio::test]
    async fn a_retry_is_left_to_a_person() {
        let (s, ids) = single();
        let retry = retried(load(&s.root, &ids[0]).unwrap());
        crate::save(&s.root, &retry).unwrap();
        let lines = run(&s, &[], &[], HOUR * 2, true).await.unwrap();
        let line = lines.iter().find(|l| l["job"] == json!(retry.job.id));
        assert_eq!(line.unwrap()["action"], "left");
        assert_eq!(stage(&s, &retry.job.id), Stage::Submitting);
        // An ordinary page in the same run is settled.
        assert_eq!(stage(&s, &ids[1]), Stage::Reserved);
    }

    #[tokio::test]
    async fn a_bundle_settles_as_one() {
        for present in [true, false] {
            let (s, ids, name) = bundled().await;
            let rows = [(name.as_str(), "0\t0\t0")];
            let rows = if present { &rows[..] } else { &[] };
            let lines = run(&s, &[], rows, HOUR * 2, true).await.unwrap();
            assert_eq!(lines.len(), 1, "one line for the bundle");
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
        run(&s, &[], &[], HOUR * 2, true).await.unwrap();
        assert_eq!(stage(&s, &ids[0]), Stage::Reserved);

        // After it: a page already marked submitted says that the workunit was made.
        let (s, ids, _) = bundled().await;
        let mut second = load(&s.root, &ids[1]).unwrap();
        second.stage = Stage::Submitted;
        crate::save(&s.root, &second).unwrap();
        run(&s, &[], &[], HOUR * 2, true).await.unwrap();
        assert_eq!(stage(&s, &ids[0]), Stage::Submitting);
        run(&s, &[], &[(&name, "0\t1\t0")], HOUR * 2, true)
            .await
            .unwrap();
        assert_eq!(stage(&s, &ids[0]), Stage::Submitted);
    }

    #[tokio::test]
    async fn a_bundle_without_its_page_list_is_left() {
        let (s, ids, _) = bundled().await;
        let bundle = load(&s.root, &ids[0]).unwrap().bundle.unwrap();
        std::fs::remove_file(bundle_dir(&s.root, &bundle).unwrap().join(JOB_FILE)).unwrap();
        let lines = run(&s, &[], &[], HOUR * 2, true).await.unwrap();
        assert!(lines.iter().all(|l| l["action"] == "left"));
        assert_eq!(stage(&s, &ids[0]), Stage::Submitting);
    }

    #[test]
    fn a_cut_or_strange_answer_is_refused() {
        let name = "usnm_a".to_owned();
        let names = [&name];
        assert!(rows("", &names).is_err());
        assert!(rows("usnm_a\t0\t0\t0\n", &names).is_err());
        assert!(rows("usnm_b\t0\t0\t0\nend\n", &names).is_err());
        assert!(rows("usnm_a\t0\t0\nend\n", &names).is_err());
        assert_eq!(rows("usnm_a\t0\t0\t0\nend\n", &names).unwrap().len(), 1);
        assert!(rows("end\n", &names).unwrap().is_empty());
    }
}
