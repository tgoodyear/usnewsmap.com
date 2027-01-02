//! Holding back an app version from a computer that cannot start it (#2891,
//! docs/boinc/server/batch-scheduler.md). When a computer's three newest finished results of one
//! app version all say that the program was blocked or missing, its `max_jobs_per_day` for that
//! version is set to 1. The same is done when they say that there was no usable GPU, but only once
//! the version has failed for `NO_GPU_SECS` without a break, since that often passes. BOINC then
//! sends it one task of that version a day, whatever its number of CPUs or GPUs, and sends the other
//! versions as before. Each success doubles the number again (`got_good_result` in BOINC's
//! scheduler) and a new app version starts with the whole quota, so
//! nothing here lifts the limit. BOINC's own quota takes off only 1 per failure.
use crate::{failed_result::unhex, readings::purged, recall::Database};
use anyhow::{ensure, Context};
use std::{
    collections::BTreeMap,
    time::{Duration, Instant},
};

/// Newest finished results that must all be start failures.
const FAILURES: usize = 3;
/// How old the oldest of them may be. `archive_history.py` can remove a published success from the
/// database 24 hours after its last write (`DEFAULT_MIN_AGE_HOURS`) and keeps a failure for longer,
/// so older failures can look as if they came in a row.
const WITHIN_SECS: u64 = 24 * 3600;
/// How long a version must have failed without a break before a missing GPU counts. In the two days
/// before 2 Jan 2027 many computers lost their GPU for minutes, or for an hour or two, and then
/// worked again. A limit holds one of those back until the next day.
const NO_GPU_SECS: u64 = 4 * 3600;
/// No statement starts later than this. The bridge ends the command after 120 seconds.
const DEADLINE: Duration = Duration::from_secs(90);
/// Results in one query for their logs, each at most 128 KiB of hex.
const LOGS_PER_QUERY: usize = 24;
/// BOINC's `RESULT_OUTCOME_CLIENT_ERROR`.
const CLIENT_ERROR: u8 = 3;

#[derive(Debug, clap::Args)]
pub struct StartFailuresArgs {
    #[command(flatten)]
    pub database: Database,
    /// Set the limits. Without it the command only lists them.
    #[arg(long)]
    pub apply: bool,
}

/// The newest finished results of every pair of computer and app version whose last report was a
/// failure and that isn't limited yet. Results that say nothing about the program (no reply, not
/// needed, detached) are left out. Only reports of the last `WITHIN_SECS` count. BOINC stores the
/// time of a report in whole seconds, so every result that shares the last one's second comes
/// along: their order is not known. Negative version ids are a volunteer's own programs.
///
/// A validated older success raises `consecutive_valid` again, which puts the limit off until the
/// next failure sets it back to 0.
fn newest_sql() -> String {
    format!(
        "SELECT h.host_id, h.app_version_id, n.id, n.outcome, n.exit_status, n.received_time \
         FROM host_app_version h JOIN LATERAL (\
         SELECT r.id, r.outcome, r.exit_status, r.received_time, \
         RANK() OVER (ORDER BY r.received_time DESC) AS place FROM result r \
         WHERE r.hostid=h.host_id AND r.app_version_id=h.app_version_id \
         AND r.server_state=5 AND r.outcome IN (1,{CLIENT_ERROR},6) \
         AND r.received_time>UNIX_TIMESTAMP()-{WITHIN_SECS}) n ON n.place<={FAILURES} \
         WHERE h.app_version_id>0 AND h.consecutive_valid=0 AND h.max_jobs_per_day>1 \
         ORDER BY h.host_id, h.app_version_id, n.received_time DESC, n.id DESC"
    )
}

fn logs_sql(results: &[u64]) -> String {
    let ids: Vec<String> = results.iter().map(u64::to_string).collect();
    format!(
        "SELECT id, exit_status, COALESCE(HEX(RIGHT(stderr_out,65536)),'') \
         FROM result WHERE id IN ({})",
        ids.join(",")
    )
}

/// The time of the first failure of the unbroken run that a pair's newest results belong to. A
/// failure with another exit status than 1 breaks the run too. Results that share the second of
/// the last break are left out, which makes the run shorter and never longer.
fn failing_since_sql(host: u64, version: u64) -> String {
    let finished = format!(
        "FROM result r WHERE r.hostid={host} AND r.app_version_id={version} \
         AND r.server_state=5 AND r.outcome IN (1,{CLIENT_ERROR},6) \
         AND r.received_time>UNIX_TIMESTAMP()-{WITHIN_SECS}"
    );
    format!(
        "SELECT COALESCE(MIN(r.received_time),UNIX_TIMESTAMP()) {finished} \
         AND r.received_time>(SELECT COALESCE(MAX(r.received_time),0) {finished} \
         AND NOT (r.outcome={CLIENT_ERROR} AND r.exit_status=1))"
    )
}

/// Sets the limit unless the computer has another report from the oldest second of `seen` on. BOINC
/// stamps a report before it saves it, so one that wasn't there when `seen` was read can carry a
/// time between theirs. The isolation level keeps the check from locking the results that the
/// scheduler writes.
///
/// A scheduler request that read the quota before this statement and ends after it writes its own
/// copy back. Nothing here remembers a limit, so the next run finds the pair again with the quota
/// above 1 and sets it again.
fn limit_sql(host: u64, version: u64, seen: &[Attempt]) -> String {
    let oldest = seen.iter().map(|a| a.received).min().unwrap_or(0);
    let ids: Vec<String> = seen.iter().map(|a| a.id.to_string()).collect();
    format!(
        "SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED; \
         UPDATE host_app_version SET max_jobs_per_day=1 WHERE host_id={host} \
         AND app_version_id={version} AND consecutive_valid=0 AND max_jobs_per_day>1 \
         AND NOT EXISTS (SELECT 1 FROM result r WHERE r.hostid={host} \
         AND r.app_version_id={version} AND r.server_state=5 \
         AND r.outcome IN (1,{CLIENT_ERROR},6) AND r.received_time>={oldest} \
         AND r.id NOT IN ({})); \
         SELECT ROW_COUNT()",
        ids.join(",")
    )
}

/// The statement with its time limits on the server, or an error once `elapsed` is past the
/// deadline. Ending the client doesn't end its statement on the server, so without them a limit
/// that waited for a lock could be set after the step had already reported that it failed.
fn bounded(sql: &str, elapsed: Duration) -> anyhow::Result<String> {
    ensure!(
        elapsed < DEADLINE,
        "out of time; the next run does the rest"
    );
    Ok(format!(
        "SET SESSION max_execution_time=20000, innodb_lock_wait_timeout=5, lock_wait_timeout=5; \
         {sql}"
    ))
}

/// A finished result of one computer and app version.
struct Attempt {
    id: u64,
    received: u64,
    maybe: bool,
}

/// Whether an attempt with this exit status can be a start failure, before its log is read: BOINC
/// could not start the program (-185), Windows did not find a library of it (0xC0000135), or a
/// worker could not start the one it needs or got no GPU (1).
fn may_be_start_failure(outcome: u8, exit_status: i64) -> bool {
    outcome == CLIENT_ERROR && matches!(exit_status, -185 | -1_073_741_515 | 1)
}

/// Lists the limits as JSON lines, with a summary last; sets them only with `--apply`.
pub async fn run(args: StartFailuresArgs) -> anyhow::Result<()> {
    let start = Instant::now();
    let query = async |sql: String| {
        let sql = bounded(&sql, start.elapsed())?;
        args.database.query(&sql).await
    };
    run_with(args.apply, query, |line| println!("{line}")).await
}

async fn run_with<Q>(
    apply: bool,
    query: Q,
    mut print: impl FnMut(serde_json::Value),
) -> anyhow::Result<()>
where
    Q: AsyncFn(String) -> anyhow::Result<String>,
{
    let mut newest: BTreeMap<(u64, u64), Vec<Attempt>> = BTreeMap::new();
    for line in query(newest_sql()).await?.lines() {
        let columns: Vec<&str> = line.split('\t').collect();
        let [host, version, id, outcome, exit_status, received] = columns[..] else {
            anyhow::bail!("unexpected result row");
        };
        newest
            .entry((host.parse()?, version.parse()?))
            .or_default()
            .push(Attempt {
                id: id.parse()?,
                received: received.parse()?,
                maybe: may_be_start_failure(outcome.parse()?, exit_status.parse()?),
            });
    }
    let looked_at = newest.len();
    newest.retain(|_, results| results.len() >= FAILURES && results.iter().all(|a| a.maybe));

    let ids: Vec<u64> = newest.values().flatten().map(|a| a.id).collect();
    let mut reasons = BTreeMap::new();
    for ids in ids.chunks(LOGS_PER_QUERY) {
        for line in query(logs_sql(ids)).await?.lines() {
            let columns: Vec<&str> = line.split('\t').collect();
            let [id, exit_status, log] = columns[..] else {
                anyhow::bail!("unexpected log row");
            };
            let log = unhex(log).context("a log is not hex")?;
            let reason = purged::reason(
                "client_error",
                Some(exit_status.parse()?),
                &String::from_utf8_lossy(&log),
            );
            reasons.insert(id.parse::<u64>()?, reason);
        }
    }

    let mut limited = 0;
    for ((host, version), results) in newest {
        let said: Vec<&str> = results
            .iter()
            .filter_map(|a| reasons.get(&a.id).copied().flatten())
            .filter(|reason| {
                matches!(
                    *reason,
                    "program_blocked" | "program_missing" | "no_usable_gpu"
                )
            })
            .collect();
        if said.len() < results.len() {
            continue;
        }
        if said.contains(&"no_usable_gpu") {
            let out = query(failing_since_sql(host, version)).await?;
            let since: u64 = out.trim().parse().context("unexpected time")?;
            let newest = results.iter().map(|a| a.received).max().unwrap_or(0);
            if newest.saturating_sub(since) < NO_GPU_SECS {
                continue;
            }
        }
        let action = if apply {
            let out = query(limit_sql(host, version, &results)).await?;
            let rows: u8 = out.trim().parse().context("unexpected row count")?;
            ensure!(rows <= 1, "more than one row for a host and version");
            if rows == 1 {
                "limited"
            } else {
                "left"
            }
        } else {
            "would limit"
        };
        limited += u32::from(action != "left");
        print(serde_json::json!({
            "host": host, "app_version_id": version, "reason": said[0], "action": action,
        }));
    }
    print(serde_json::json!({
        "summary": "start failures", "applied": apply, "looked_at": looked_at, "limited": limited,
    }));
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::{Cell, RefCell};

    /// An outcome, an exit status and a log.
    type Report = (u8, i64, &'static str);
    /// A computer and app version, and its finished results, oldest first.
    type Pair<'a> = ((u64, u64), &'a [Report]);

    const BLOCKED: Report = (
        3,
        -185,
        "couldn't start app: CreateProcess() failed - En policy har blokkert filen.\r\n (0x11c7)",
    );
    const NOT_FOUND: Report = (
        3,
        -185,
        "couldn't start app: CreateProcess() failed - Datei nicht gefunden.\r\n (0x2)",
    );
    const FILE_MISSING: Report = (
        3,
        -185,
        "couldn't start app: Task file usnm_qwen_1.22_windows_x86_64_nvidia_vulkan_8b.exe: \
         file missing",
    );
    const ENGINE_BLOCKED: Report = (
        3,
        1,
        r#"USNM_QWEN_FAILURE {"outcome":"no_gpu","program":"blocked"}"#,
    );
    const NO_GPU: Report = (3, 1, r#"USNM_QWEN_FAILURE {"outcome":"no_gpu"}"#);
    /// As 1.22 of `usnm_qwen` reports it.
    const NO_DEVICE: Report = (
        3,
        1,
        "Vulkan plan class assigned, but llama-server lists no hardware Vulkan device",
    );
    const NO_LIBRARY: Report = (3, -1073741515, "");
    const GOOD: Report = (1, 0, "");
    const CRASH: Report = (3, -1073741819, "");
    const OTHER_START: Report = (
        3,
        -185,
        "couldn't start app: CreateProcess() failed - Access is denied. (0x5)",
    );
    const INVALID: Report = (6, 0, "");
    const ABORTED: Report = (3, 203, "");

    /// Runs the rule on the pairs and returns the pairs it limits. Each result came in its own
    /// second, and the computers have only just begun to fail.
    async fn limits(pairs: &[Pair<'_>], apply: bool) -> Vec<(u64, u64)> {
        limits_after(pairs, apply, 0).await
    }

    /// The same for computers that had failed for `failing` seconds when the newest result of a
    /// pair with three came in.
    async fn limits_after(pairs: &[Pair<'_>], apply: bool, failing: u64) -> Vec<(u64, u64)> {
        const START: u64 = 1_000_000;
        let updated = RefCell::new(vec![]);
        let mut rows = String::new();
        let mut logs = BTreeMap::new();
        for ((host, version), results) in pairs {
            for (at, (outcome, exit_status, log)) in results.iter().enumerate().rev().take(FAILURES)
            {
                let id = host * 1_000_000 + version * 1_000 + at as u64;
                rows += &format!(
                    "{host}\t{version}\t{id}\t{outcome}\t{exit_status}\t{}\n",
                    START + at as u64
                );
                let hex: String = log.bytes().map(|b| format!("{b:02X}")).collect();
                logs.insert(id, format!("{id}\t{exit_status}\t{hex}\n"));
            }
        }
        let query = async |sql: String| {
            Ok(if sql == newest_sql() {
                rows.clone()
            } else if sql.contains("UPDATE") {
                updated.borrow_mut().push(sql);
                "1\n".to_owned()
            } else if sql.contains("MIN(r.received_time)") {
                format!("{}\n", START + 2 - failing)
            } else {
                let (_, ids) = sql.split_once("IN (").unwrap();
                ids.trim_end_matches(')')
                    .split(',')
                    .map(|id| logs[&id.parse::<u64>().unwrap()].as_str())
                    .collect()
            })
        };
        let mut lines = vec![];
        run_with(apply, query, |line| lines.push(line))
            .await
            .unwrap();
        let summary = lines.pop().unwrap();
        assert_eq!(summary["looked_at"], pairs.len());
        assert_eq!(summary["limited"], lines.len());
        let found: Vec<(u64, u64)> = lines
            .iter()
            .map(|l| {
                (
                    l["host"].as_u64().unwrap(),
                    l["app_version_id"].as_u64().unwrap(),
                )
            })
            .collect();
        let updated = updated.into_inner();
        assert_eq!(updated.len(), if apply { found.len() } else { 0 });
        for (sql, (host, version)) in updated.iter().zip(&found) {
            let row = format!("WHERE host_id={host} AND app_version_id={version} AND");
            assert!(sql.contains(&row), "{sql}");
        }
        found
    }

    async fn is_limited(results: &[Report]) -> bool {
        !limits(&[((7, 2), results)], true).await.is_empty()
    }

    #[tokio::test]
    async fn three_blocked_or_missing_programs_in_a_row_are_limited() {
        assert!(is_limited(&[BLOCKED, BLOCKED, BLOCKED]).await);
        // The client reports a file that is gone in two ways.
        assert!(is_limited(&[NOT_FOUND, FILE_MISSING, FILE_MISSING]).await);
        // The main program runs, but Windows blocks the one it starts.
        assert!(is_limited(&[BLOCKED, ENGINE_BLOCKED, ENGINE_BLOCKED]).await);
        assert!(is_limited(&[GOOD, GOOD, BLOCKED, BLOCKED, BLOCKED]).await);
        assert!(is_limited(&[NO_LIBRARY, NO_LIBRARY, NO_LIBRARY]).await);
    }

    #[tokio::test]
    async fn a_missing_gpu_counts_only_after_hours_without_a_break() {
        for results in [
            [NO_DEVICE, NO_DEVICE, NO_DEVICE],
            [NO_GPU, NO_GPU, NO_GPU],
            [ENGINE_BLOCKED, NO_GPU, NO_DEVICE],
        ] {
            let pairs: &[Pair<'_>] = &[((7, 2), &results)];
            assert!(limits_after(pairs, true, NO_GPU_SECS - 1).await.is_empty());
            assert_eq!(limits_after(pairs, true, NO_GPU_SECS).await, [(7, 2)]);
        }
        // The trial found the GPU again.
        let back: &[Pair<'_>] = &[((7, 2), &[NO_DEVICE, NO_DEVICE, NO_DEVICE, GOOD])];
        assert!(limits_after(back, true, NO_GPU_SECS).await.is_empty());
    }

    #[tokio::test]
    async fn one_or_two_failures_are_not_enough() {
        assert!(!is_limited(&[BLOCKED]).await);
        assert!(!is_limited(&[NOT_FOUND, FILE_MISSING]).await);
        assert!(!is_limited(&[GOOD, BLOCKED, BLOCKED]).await);
    }

    #[tokio::test]
    async fn a_success_in_between_or_since_leaves_the_computer_alone() {
        assert!(!is_limited(&[BLOCKED, BLOCKED, GOOD, BLOCKED, BLOCKED]).await);
        // The daily trial worked: the older failures no longer count.
        assert!(!is_limited(&[BLOCKED, BLOCKED, BLOCKED, GOOD]).await);
        assert!(!is_limited(&[BLOCKED, BLOCKED, BLOCKED, INVALID]).await);
    }

    #[tokio::test]
    async fn other_errors_do_not_count() {
        for other in [CRASH, OTHER_START, ABORTED] {
            assert!(!is_limited(&[other, other, other]).await, "{other:?}");
            assert!(!is_limited(&[BLOCKED, BLOCKED, other]).await, "{other:?}");
        }
    }

    #[tokio::test]
    async fn another_version_or_computer_keeps_its_work() {
        let pairs: &[Pair<'_>] = &[
            ((7, 2), &[BLOCKED, BLOCKED, BLOCKED]),
            ((7, 3), &[GOOD, GOOD, CRASH]),
            ((7, 4), &[BLOCKED]),
            ((8, 2), &[GOOD, GOOD, BLOCKED]),
        ];
        assert_eq!(limits(pairs, true).await, [(7, 2)]);
    }

    #[tokio::test]
    async fn without_apply_nothing_is_written() {
        let pairs: &[Pair<'_>] = &[((7, 2), &[BLOCKED, BLOCKED, BLOCKED])];
        assert_eq!(limits(pairs, false).await, [(7, 2)]);
    }

    #[tokio::test]
    async fn many_computers_are_read_in_several_queries() {
        let results = [BLOCKED, BLOCKED, BLOCKED];
        let pairs: Vec<Pair<'_>> = (1..=20).map(|host| ((host, 2), &results[..])).collect();
        assert_eq!(limits(&pairs, true).await.len(), 20);
    }

    /// Runs the rule on the rows of `newest_sql`, all blocked, and returns the lines it prints
    /// and the last statement. The update reports `changed` rows.
    async fn run_rows(rows: &str, changed: u8) -> (Vec<serde_json::Value>, String) {
        let hex: String = BLOCKED.2.bytes().map(|b| format!("{b:02X}")).collect();
        let last = RefCell::new(String::new());
        let query = async |sql: String| {
            last.replace(sql.clone());
            Ok(if sql == newest_sql() {
                rows.to_owned()
            } else if sql.contains("UPDATE") {
                format!("{changed}\n")
            } else {
                // A missing log is empty, and the other rows still count.
                (1..=4)
                    .map(|id| format!("{id}\t-185\t{hex}\n"))
                    .chain(["9\t-185\t\n".to_owned()])
                    .collect()
            })
        };
        let mut lines = vec![];
        run_with(true, query, |line| lines.push(line))
            .await
            .unwrap();
        (lines, last.into_inner())
    }

    #[tokio::test]
    async fn a_report_during_the_run_keeps_the_whole_quota() {
        let rows = "7\t2\t3\t3\t-185\t52\n7\t2\t2\t3\t-185\t51\n7\t2\t1\t3\t-185\t50\n";
        let (lines, update) = run_rows(rows, 0).await;
        // A success stamped at 51 can be saved after these three were read, so 50 is the start.
        assert!(update.contains("r.received_time>=50 AND r.id NOT IN (3,2,1)"));
        assert_eq!(lines[0]["action"], "left");
        assert_eq!(lines[1]["limited"], 0);
    }

    /// The scheduler can write back a quota it read before the limit was set.
    #[tokio::test]
    async fn a_limit_that_the_scheduler_overwrote_is_set_again_without_a_new_report() {
        let quota = Cell::new(49_997);
        let hex: String = BLOCKED.2.bytes().map(|b| format!("{b:02X}")).collect();
        let query = async |sql: String| {
            Ok(if sql == newest_sql() {
                assert!(sql.contains("AND h.max_jobs_per_day>1 "));
                let rows = (1..=3).map(|id| format!("7\t2\t{id}\t3\t-185\t5{id}\n"));
                rows.filter(|_| quota.get() > 1).collect()
            } else if sql.contains("UPDATE host_app_version SET max_jobs_per_day=1 ") {
                quota.set(1);
                "1\n".to_owned()
            } else {
                (1..=3).map(|id| format!("{id}\t-185\t{hex}\n")).collect()
            })
        };
        let limited = async || {
            let mut lines = vec![];
            run_with(true, &query, |line| lines.push(line))
                .await
                .unwrap();
            lines.pop().unwrap()["limited"].as_u64().unwrap()
        };
        assert_eq!((limited().await, quota.get()), (1, 1));
        assert_eq!(limited().await, 0, "the limit holds");
        quota.set(49_997);
        assert_eq!((limited().await, quota.get()), (1, 1));
    }

    /// The archive removes a published success after a day and keeps the failures around it.
    #[test]
    fn failures_older_than_a_day_do_not_count() {
        assert!(newest_sql().contains("AND r.received_time>UNIX_TIMESTAMP()-86400) n ON"));
    }

    #[test]
    fn a_statement_ends_on_the_server_before_the_step_does() {
        let sql = bounded("SELECT 1", Duration::from_secs(89)).unwrap();
        let (limits, rest) = sql.split_once("; ").unwrap();
        assert_eq!(rest, "SELECT 1");
        assert!(limits.starts_with("SET SESSION max_execution_time=20000,"));
        assert!(limits.contains(" innodb_lock_wait_timeout=5,"));
        assert!(bounded("SELECT 1", DEADLINE).is_err());
    }

    #[tokio::test]
    async fn results_of_the_same_second_all_count() {
        // Six tasks often come back together; BOINC stores no order within a second.
        let blocked = "7\t2\t4\t3\t-185\t50\n7\t2\t3\t3\t-185\t50\n7\t2\t2\t3\t-185\t50\n";
        let (lines, _) = run_rows(&format!("{blocked}7\t2\t1\t3\t-185\t50\n"), 1).await;
        assert_eq!(lines[0]["action"], "limited");
        let (lines, _) = run_rows(&format!("{blocked}7\t2\t1\t1\t0\t50\n"), 1).await;
        assert_eq!(lines[0]["limited"], 0);
    }

    #[tokio::test]
    async fn a_result_without_a_log_stops_only_its_own_limit() {
        assert!(logs_sql(&[1]).contains("COALESCE("));
        let rows = "7\t2\t9\t3\t-185\t52\n7\t2\t2\t3\t-185\t51\n7\t2\t1\t3\t-185\t50\n\
                    8\t2\t4\t3\t-185\t52\n8\t2\t3\t3\t-185\t51\n8\t2\t2\t3\t-185\t50\n";
        let (lines, _) = run_rows(rows, 1).await;
        assert_eq!(lines.len(), 2);
        assert_eq!(lines[0]["host"], 8);
    }
}
