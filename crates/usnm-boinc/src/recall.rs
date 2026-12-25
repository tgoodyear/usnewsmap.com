//! Finding, and on an explicit order cancelling, the open workunits one exporter build made
//! (docs/boinc/server/job-gate.md). When a build turns out to make jobs a worker refuses, every
//! unit of it still on the server costs a computer an attempt. The build, worker version and
//! kind are read from the journal under `<root>/jobs`; whether a unit is still open, and who
//! holds it, from the BOINC database. Nothing here runs by itself.
use crate::{gate, host_trust, load, Record, Stage};
use anyhow::{ensure, Context};
use serde::Serialize;
use std::{
    collections::{BTreeMap, BTreeSet},
    path::{Path, PathBuf},
};
use usnm_ocr_contract::boinc;

/// Workunit names in one inventory query.
pub(crate) const NAMES_PER_QUERY: usize = 500;

/// The BOINC database, as the other steps reach it.
#[derive(Debug, clap::Args)]
pub struct Database {
    #[arg(long)]
    pub mysql_defaults_file: PathBuf,
    #[arg(long)]
    pub mysql_ca_file: PathBuf,
    #[arg(long)]
    pub database: String,
}

impl Database {
    pub(crate) async fn query(&self, sql: &str) -> anyhow::Result<String> {
        host_trust::query_db(
            &self.mysql_defaults_file,
            &self.mysql_ca_file,
            &self.database,
            sql,
        )
        .await
    }
}

/// Which jobs to look at; a filter left out matches every value.
#[derive(Debug, Default, Clone, clap::Args)]
pub struct Filter {
    /// The exporter build: a full commit, or "unrecorded" for records that carry none.
    #[arg(long)]
    pub build: Option<String>,
    /// The job kind, as in boinc/project/served-ocr-workers.json.
    #[arg(long)]
    pub kind: Option<String>,
    /// The worker version. A unit with no pinned version matches by the version it is out with,
    /// or, while no computer holds it, every listed worker that takes pages.
    #[arg(long, value_parser = clap::value_parser!(u32).range(1..))]
    pub app_version_num: Option<u32>,
}

/// One open workunit made by a matching job.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Unit {
    pub workunit: String,
    /// Its jobs: one, or a bundle's pages.
    pub jobs: usize,
    pub builds: BTreeSet<String>,
    pub kinds: BTreeSet<String>,
    /// The version it is pinned to, or 0.
    pub pinned: u32,
    /// The versions computers hold it with.
    pub held_with: BTreeSet<u32>,
    /// Results a computer holds now.
    pub in_progress: u64,
    /// Results that came back good: BOINC has yet to accept one, so it is left alone.
    pub succeeded: u64,
}

impl Unit {
    /// `takes_unpinned`: whether worker `version` can be sent a unit with no pinned version.
    fn could_run_on(&self, version: u32, takes_unpinned: bool) -> bool {
        if self.pinned > 0 {
            return self.pinned == version;
        }
        if self.in_progress > 0 {
            return self.held_with == BTreeSet::from([version]);
        }
        takes_unpinned
    }
}

#[derive(Debug, Default)]
struct Made {
    jobs: usize,
    builds: BTreeSet<String>,
    kinds: BTreeSet<String>,
}

/// What the journal says about the sent workunits that match `filter`, by name. A record that
/// can't be read is named on stderr and skipped: a recall must not wait for its repair.
fn made(root: &Path, filter: &Filter) -> anyhow::Result<BTreeMap<String, Made>> {
    let mut out: BTreeMap<String, Made> = BTreeMap::new();
    let mut matching = BTreeSet::new();
    let dir = root.join("jobs");
    for entry in std::fs::read_dir(&dir).with_context(|| format!("reading {}", dir.display()))? {
        let Ok(id) = entry?.file_name().into_string() else {
            continue;
        };
        if !boinc::is_sha256(&id) {
            continue;
        }
        let (record, kind) = match read(root, &id) {
            Ok(Some(read)) => read,
            Ok(None) => continue,
            Err(error) => {
                eprintln!("skipping job {id}: {error:#}");
                continue;
            }
        };
        let build = gate::build_of(&record);
        let workunit = record.workunit();
        if filter.build.as_deref().is_none_or(|b| b == build)
            && filter.kind.as_deref().is_none_or(|k| k == kind)
        {
            matching.insert(workunit.clone());
        }
        let made = out.entry(workunit).or_default();
        made.jobs += 1;
        made.builds.insert(build.to_owned());
        made.kinds.insert(kind.to_owned());
    }
    out.retain(|workunit, _| matching.contains(workunit));
    Ok(out)
}

/// The record and kind of a job sent and not yet collected.
fn read(root: &Path, id: &str) -> anyhow::Result<Option<(Record, &'static str)>> {
    let record = load(root, id)?;
    if !matches!(record.stage, Stage::Submitting | Stage::Submitted) {
        return Ok(None);
    }
    let kind = gate::kind(&record.job, record.bundle.is_some())?;
    Ok(Some((record, kind)))
}

/// The inventory of `names` that are still open: not cancelled or failed for good, with no
/// accepted result.
fn inventory_sql(names: &[&String]) -> String {
    let names = names
        .iter()
        .map(|n| format!("'{n}'"))
        .collect::<Vec<_>>()
        .join(",");
    format!(
        "SELECT w.name, w.app_version_num, COALESCE(SUM(r.server_state=4),0), \
         COALESCE(SUM(r.server_state=5 AND r.outcome=1),0), \
         COALESCE(GROUP_CONCAT(DISTINCT CASE WHEN r.server_state=4 THEN v.version_num END),'') \
         FROM workunit w JOIN app a ON a.id=w.appid \
         LEFT JOIN result r ON r.workunitid=w.id \
         LEFT JOIN app_version v ON v.id=r.app_version_id \
         WHERE a.name='usnm_ocr' AND w.name IN ({names}) AND w.error_mask=0 \
         AND w.canonical_resultid=0 AND w.assimilate_state=0 \
         GROUP BY w.id, w.name, w.app_version_num ORDER BY w.name"
    )
}

fn unit(line: &str, made: &BTreeMap<String, Made>) -> anyhow::Result<Unit> {
    let columns: Vec<&str> = line.split('\t').collect();
    let [workunit, pinned, in_progress, succeeded, held_with] = columns[..] else {
        anyhow::bail!("unexpected inventory row");
    };
    let made = made
        .get(workunit)
        .context("an unasked workunit came back")?;
    Ok(Unit {
        workunit: workunit.to_owned(),
        jobs: made.jobs,
        builds: made.builds.clone(),
        kinds: made.kinds.clone(),
        pinned: pinned.parse()?,
        held_with: held_with
            .split(',')
            .filter(|v| !v.is_empty())
            .map(str::parse)
            .collect::<Result<_, _>>()?,
        in_progress: in_progress.parse()?,
        succeeded: succeeded.parse()?,
    })
}

/// The open workunits that match `filter`, by name.
pub async fn open_units<Q>(root: &Path, filter: &Filter, query: Q) -> anyhow::Result<Vec<Unit>>
where
    Q: AsyncFn(String) -> anyhow::Result<String>,
{
    let made = made(root, filter)?;
    let names: Vec<&String> = made.keys().collect();
    ensure!(
        names
            .iter()
            .all(|n| n.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')),
        "invalid workunit name in the journal"
    );
    let mut units = vec![];
    for names in names.chunks(NAMES_PER_QUERY) {
        for line in query(inventory_sql(names)).await?.lines() {
            units.push(unit(line, &made).context("reading the workunit inventory")?);
        }
    }
    if let Some(version) = filter.app_version_num {
        let takes_unpinned = gate::takes_unpinned(version)?;
        units.retain(|u| u.could_run_on(version, takes_unpinned));
    }
    Ok(units)
}

#[derive(Debug, clap::Args)]
pub struct RecallArgs {
    /// The hand-off root that holds the journal.
    #[arg(long)]
    pub root: PathBuf,
    #[command(flatten)]
    pub database: Database,
    #[command(flatten)]
    pub filter: Filter,
    /// Also take units a computer holds now. It may finish the task, whose result nothing uses:
    /// BOINC tells it to stop only if the project's config has `send_result_abort`.
    #[arg(long)]
    pub in_progress: bool,
    /// Cancel them. Without it the command only lists. Needs --build, --kind and
    /// --app-version-num, so a recall always names one pairing.
    #[arg(long, requires_all = ["build", "kind", "app_version_num"])]
    pub apply: bool,
}

/// How long after its last cancel a recall looks at the cancelled units again, as
/// `targeted-stranded.py` does.
const LATE_WAIT: std::time::Duration = std::time::Duration::from_secs(5);

/// Every result of `names`, finished ones too.
fn results_sql(names: &[&String]) -> String {
    let names = names
        .iter()
        .map(|n| format!("'{n}'"))
        .collect::<Vec<_>>()
        .join(",");
    format!(
        "SELECT w.name, r.id FROM workunit w JOIN result r ON r.workunitid=w.id \
         WHERE w.name IN ({names}) ORDER BY w.name, r.id"
    )
}

/// The result ids a cancel printed, which are those it had locked; its row count comes last.
fn locked(out: &str) -> anyhow::Result<BTreeSet<u64>> {
    let mut lines: Vec<&str> = out.lines().collect();
    lines.pop();
    lines
        .into_iter()
        .map(|id| id.trim().parse().context("invalid result id"))
        .collect()
}

/// The cancelled units with a result their cancel had not locked, by the ids it printed. The
/// scheduler reads a targeted unit before it makes its result, outside any transaction, so it
/// can send one as the cancel commits. That result may even be back by now.
async fn late<Q>(
    cancelled: &BTreeMap<String, BTreeSet<u64>>,
    query: Q,
) -> anyhow::Result<BTreeSet<String>>
where
    Q: AsyncFn(String) -> anyhow::Result<String>,
{
    let mut late = BTreeSet::new();
    let names: Vec<&String> = cancelled.keys().collect();
    for names in names.chunks(NAMES_PER_QUERY) {
        for line in query(results_sql(names)).await?.lines() {
            let (name, id) = line.split_once('\t').context("unexpected result row")?;
            let locked = cancelled
                .get(name)
                .context("an unasked workunit came back")?;
            if !locked.contains(&id.parse()?) {
                late.insert(name.to_owned());
            }
        }
    }
    Ok(late)
}

/// Lists the open workunits of a pairing as JSON lines, with a summary last; cancels them only
/// with `--apply`.
pub async fn recall(args: RecallArgs) -> anyhow::Result<()> {
    let database = &args.database;
    let query = async |sql: String| database.query(&sql).await;
    recall_with(&args, query, LATE_WAIT, |line| println!("{line}")).await
}

async fn recall_with<Q>(
    args: &RecallArgs,
    query: Q,
    late_wait: std::time::Duration,
    mut print: impl FnMut(serde_json::Value),
) -> anyhow::Result<()>
where
    Q: AsyncFn(String) -> anyhow::Result<String>,
{
    let units = open_units(&args.root, &args.filter, &query).await?;
    let (mut jobs, mut held, mut left) = (0, 0, 0);
    let mut cancelled = BTreeMap::new();
    for unit in &units {
        jobs += unit.jobs;
        held += u64::from(unit.in_progress > 0);
        let wanted = unit.succeeded == 0 && (args.in_progress || unit.in_progress == 0);
        let action = if !wanted {
            left += 1;
            "left"
        } else if !args.apply {
            "would cancel"
        } else {
            let version = args.filter.app_version_num;
            let sql = host_trust::cancel_sql(&unit.workunit, args.in_progress, version)?;
            let out = query(sql).await.with_context(|| {
                format!(
                    "cancelling {}, after {} cancelled; run it again for the rest",
                    unit.workunit,
                    cancelled.len()
                )
            })?;
            // Since the inventory it may have been sent out, come back good or failed for good.
            if host_trust::cancelled(&out)? {
                cancelled.insert(unit.workunit.clone(), locked(&out)?);
                "cancelled"
            } else {
                left += 1;
                "left"
            }
        };
        let mut line = serde_json::to_value(unit)?;
        line["action"] = action.into();
        print(line);
    }
    if !cancelled.is_empty() {
        tokio::time::sleep(late_wait).await;
    }
    let late = late(&cancelled, &query)
        .await
        .context("looking at the cancelled units again")?;
    print(serde_json::json!({
        "summary": true, "apply": args.apply, "workunits": units.len(), "jobs": jobs,
        "held_by_a_computer": held, "cancelled": cancelled.len(), "left": left,
        "sent_as_cancelled": late,
    }));
    ensure!(
        late.is_empty(),
        "{} cancelled unit(s) were sent to a computer at the same moment; nothing uses their results",
        late.len()
    );
    Ok(())
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use crate::bundle::submit::tests::Server;
    use std::cell::RefCell;

    fn sent(s: &Server, id: &str, build: Option<&str>) -> String {
        let mut record = load(&s.root, id).unwrap();
        record.stage = Stage::Submitted;
        record.exporter_build = build.map(str::to_owned);
        crate::save(&s.root, &record).unwrap();
        record.workunit()
    }

    fn args(root: &Path, filter: Filter) -> RecallArgs {
        RecallArgs {
            root: root.to_owned(),
            database: Database {
                mysql_defaults_file: "/unused".into(),
                mysql_ca_file: "/unused".into(),
                database: "unused".into(),
            },
            filter,
            in_progress: false,
            apply: false,
        }
    }

    /// Runs a recall against `rows`, and gives back what it printed and the cancels it sent.
    async fn run(
        args: &RecallArgs,
        rows: &str,
        changed: &str,
    ) -> (Vec<serde_json::Value>, Vec<String>) {
        let cancels = RefCell::new(vec![]);
        let mut lines = vec![];
        let query = async |sql: String| {
            if sql.starts_with("SELECT w.name, r.id") {
                return Ok(String::new());
            }
            if sql.starts_with("SELECT") {
                return Ok(rows
                    .lines()
                    .filter(|row| sql.contains(row.split('\t').next().unwrap()))
                    .map(|row| format!("{row}\n"))
                    .collect());
            }
            cancels.borrow_mut().push(sql);
            Ok(format!("71\n{changed}\n"))
        };
        recall_with(args, query, Default::default(), |line| lines.push(line))
            .await
            .unwrap();
        (lines, cancels.into_inner())
    }

    fn actions(lines: &[serde_json::Value]) -> Vec<&str> {
        lines.iter().filter_map(|l| l["action"].as_str()).collect()
    }

    #[tokio::test]
    async fn a_recall_lists_one_pairing_and_cancels_only_when_told() {
        let bad = "b".repeat(40);
        let (s, ids) = Server::new(&[1, 2, 3, 4, 5]);
        let mut units: Vec<String> = ids[..3].iter().map(|id| sent(&s, id, Some(&bad))).collect();
        units.sort();
        let other = sent(&s, &ids[3], None);
        // ids[4] was never sent. A broken record doesn't stop a recall.
        let broken = s.root.join("jobs").join("c".repeat(64));
        std::fs::create_dir_all(&broken).unwrap();
        std::fs::write(broken.join("record.json"), "{").unwrap();
        let rows = format!(
            "{}\t106\t0\t0\t\n{}\t0\t1\t0\t106\n{}\t106\t0\t1\t\n{other}\t106\t0\t0\t\n",
            units[0], units[1], units[2]
        );
        let filter = Filter {
            build: Some(bad.clone()),
            kind: Some("page".into()),
            app_version_num: Some(106),
        };
        let mut a = args(&s.root, filter.clone());
        let (lines, cancels) = run(&a, &rows, "1").await;
        assert!(cancels.is_empty());
        assert_eq!(actions(&lines), ["would cancel", "left", "left"]);
        assert_eq!(lines[3]["workunits"], 3);
        assert_eq!(lines[3]["held_by_a_computer"], 1);

        a.apply = true;
        let (lines, cancels) = run(&a, &rows, "1").await;
        assert_eq!(actions(&lines), ["cancelled", "left", "left"]);
        assert_eq!(cancels.len(), 1);
        assert!(cancels[0].contains(&units[0]) && cancels[0].contains("q.server_state=4"));
        assert!(cancels[0].contains("w.app_version_num=106"));
        // It may have failed or been accepted since the inventory.
        assert!(cancels[0]
            .contains("w.error_mask=0 AND w.canonical_resultid=0 AND w.assimilate_state=0"));

        // The unit went out between the inventory and the cancel.
        let (lines, _) = run(&a, &rows, "0").await;
        assert_eq!(actions(&lines), ["left", "left", "left"]);
        assert_eq!(lines[3]["cancelled"], 0);

        a.in_progress = true;
        let (lines, cancels) = run(&a, &rows, "1").await;
        assert_eq!(actions(&lines), ["cancelled", "cancelled", "left"]);
        assert!(!cancels[1].contains("q.server_state=4"));

        // An unpinned unit out with 106 is not one of 110's.
        let on_110 = Filter {
            app_version_num: Some(110),
            ..filter
        };
        let (lines, _) = run(&args(&s.root, on_110), &rows, "1").await;
        assert!(actions(&lines).is_empty());
        let unrecorded = Filter {
            build: Some(gate::UNRECORDED.into()),
            ..Filter::default()
        };
        let (lines, _) = run(&args(&s.root, unrecorded), &rows, "1").await;
        assert_eq!(lines[0]["workunit"], other.as_str());
        assert_eq!(lines.len(), 2);
    }

    #[test]
    fn an_unpinned_unit_matches_the_version_it_is_out_with_or_a_page_worker() {
        let unit = |pinned, in_progress, held: &[u32]| Unit {
            workunit: "usnm_a".into(),
            jobs: 1,
            builds: BTreeSet::new(),
            kinds: BTreeSet::new(),
            pinned,
            held_with: held.iter().copied().collect(),
            in_progress,
            succeeded: 0,
        };
        assert!(unit(108, 0, &[]).could_run_on(108, false));
        assert!(!unit(106, 0, &[]).could_run_on(108, true));
        assert!(unit(0, 0, &[]).could_run_on(106, true));
        assert!(!unit(0, 0, &[]).could_run_on(108, false));
        assert!(unit(0, 1, &[106]).could_run_on(106, true));
        // Out with another version, or with one BOINC has no row for.
        assert!(!unit(0, 1, &[107]).could_run_on(106, true));
        assert!(!unit(0, 1, &[]).could_run_on(106, true));
    }

    #[tokio::test]
    async fn a_unit_sent_as_it_was_cancelled_fails_the_recall() {
        let (s, ids) = Server::new(&[1, 2]);
        let mut units: Vec<String> = ids.iter().map(|id| sent(&s, id, None)).collect();
        units.sort();
        let mut a = args(
            &s.root,
            Filter {
                app_version_num: Some(106),
                ..Filter::default()
            },
        );
        (a.apply, a.in_progress) = (true, true);
        // Each cancel locked result 71. A result 72 was made as the cancel committed, and is
        // reported whether it is still out or already back.
        for (late, fails) in [(1, true), (0, false)] {
            let mut summary = serde_json::Value::Null;
            let query = async |sql: String| {
                Ok(if sql.starts_with("SELECT w.name, r.id") {
                    assert!(!sql.contains("server_state"));
                    format!("{}\t{}\n{}\t71\n", units[0], 71 + late, units[1])
                } else if sql.starts_with("SELECT") {
                    format!("{}\t106\t0\t0\t\n{}\t106\t1\t0\t106\n", units[0], units[1])
                } else {
                    "71\n1\n".into()
                })
            };
            let done = recall_with(&a, query, Default::default(), |line| summary = line).await;
            assert_eq!(done.is_err(), fails);
            let late: Vec<&str> = units[..late].iter().map(String::as_str).collect();
            assert_eq!(summary["sent_as_cancelled"], serde_json::json!(late));
            assert_eq!(summary["cancelled"], 2);
        }
    }

    #[test]
    fn applying_needs_a_whole_pairing() {
        #[derive(Debug, clap::Parser)]
        struct Cli {
            #[command(flatten)]
            args: RecallArgs,
        }
        let parse = |more: &[&str]| {
            let base = [
                "recall",
                "--root",
                "/r",
                "--mysql-defaults-file",
                "/d",
                "--mysql-ca-file",
                "/c",
                "--database",
                "b",
            ];
            <Cli as clap::Parser>::try_parse_from(base.iter().chain(more))
        };
        assert!(!parse(&[]).unwrap().args.apply);
        assert!(parse(&["--apply", "--build", "x", "--kind", "page"]).is_err());
        assert!(parse(&["--app-version-num", "0"]).is_err());
        let whole = ["--apply", "--build", "x", "--kind", "page"];
        assert!(
            parse(&[&whole[..], &["--app-version-num", "106"]].concat())
                .unwrap()
                .args
                .apply
        );
    }
}
