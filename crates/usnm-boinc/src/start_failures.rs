//! Holding back an app version from a computer that cannot start it (#2891,
//! docs/boinc/server/batch-scheduler.md). When a computer's three newest finished results of one
//! app version all say that the program was blocked or missing, its `max_jobs_per_day` for that
//! version is set to 1. BOINC then sends it one task of that version a day, whatever its number
//! of CPUs or GPUs, and sends the other versions as before. Each success doubles the number again
//! (`got_good_result` in BOINC's scheduler) and a new app version starts with the whole quota, so
//! nothing here lifts the limit. BOINC's own quota takes off only 1 per failure.
use crate::{failed_result::unhex, readings::purged, recall::Database};
use anyhow::{ensure, Context};
use std::collections::BTreeMap;

/// Newest finished results that must all be start failures.
const FAILURES: usize = 3;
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
/// needed, detached) are left out. Negative version ids are a volunteer's own programs.
fn newest_sql() -> String {
    format!(
        "SELECT h.host_id, h.app_version_id, n.id, n.outcome, n.exit_status \
         FROM host_app_version h JOIN LATERAL (\
         SELECT r.id, r.outcome, r.exit_status, r.received_time FROM result r \
         WHERE r.hostid=h.host_id AND r.app_version_id=h.app_version_id \
         AND r.server_state=5 AND r.outcome IN (1,{CLIENT_ERROR},6) \
         ORDER BY r.received_time DESC, r.id DESC LIMIT {FAILURES}) n ON TRUE \
         WHERE h.app_version_id>0 AND h.consecutive_valid=0 AND h.max_jobs_per_day>1 \
         ORDER BY h.host_id, h.app_version_id, n.received_time DESC, n.id DESC"
    )
}

fn logs_sql(results: &[u64]) -> String {
    let ids: Vec<String> = results.iter().map(u64::to_string).collect();
    format!(
        "SELECT id, exit_status, HEX(RIGHT(stderr_out,65536)) FROM result WHERE id IN ({})",
        ids.join(",")
    )
}

/// The conditions are checked again, as the computer may have reported a good result since.
fn limit_sql(host: u64, version: u64) -> String {
    format!(
        "UPDATE host_app_version SET max_jobs_per_day=1 WHERE host_id={host} \
         AND app_version_id={version} AND consecutive_valid=0 AND max_jobs_per_day>1; \
         SELECT ROW_COUNT()"
    )
}

/// Whether an attempt with this exit status can be a start failure, before its log is read: BOINC
/// could not start the program (-185), or a worker could not start the one it needs (1).
fn may_be_start_failure(outcome: u8, exit_status: i64) -> bool {
    outcome == CLIENT_ERROR && matches!(exit_status, -185 | 1)
}

/// Lists the limits as JSON lines, with a summary last; sets them only with `--apply`.
pub async fn run(args: StartFailuresArgs) -> anyhow::Result<()> {
    let query = async |sql: String| args.database.query(&sql).await;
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
    let mut newest: BTreeMap<(u64, u64), Vec<(u64, bool)>> = BTreeMap::new();
    for line in query(newest_sql()).await?.lines() {
        let columns: Vec<&str> = line.split('\t').collect();
        let [host, version, id, outcome, exit_status] = columns[..] else {
            anyhow::bail!("unexpected result row");
        };
        newest
            .entry((host.parse()?, version.parse()?))
            .or_default()
            .push((
                id.parse()?,
                may_be_start_failure(outcome.parse()?, exit_status.parse()?),
            ));
    }
    let looked_at = newest.len();
    newest
        .retain(|_, results| results.len() == FAILURES && results.iter().all(|(_, maybe)| *maybe));

    let ids: Vec<u64> = newest.values().flatten().map(|(id, _)| *id).collect();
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
            .filter_map(|(id, _)| reasons.get(id).copied().flatten())
            .filter(|reason| matches!(*reason, "program_blocked" | "program_missing"))
            .collect();
        if said.len() < FAILURES {
            continue;
        }
        let action = if apply {
            let out = query(limit_sql(host, version)).await?;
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
    use std::cell::RefCell;

    /// An outcome, an exit status and a log.
    type Attempt = (u8, i64, &'static str);
    /// A computer and app version, and its finished results, oldest first.
    type Pair<'a> = ((u64, u64), &'a [Attempt]);

    const BLOCKED: Attempt = (
        3,
        -185,
        "couldn't start app: CreateProcess() failed - En policy har blokkert filen.\r\n (0x11c7)",
    );
    const NOT_FOUND: Attempt = (
        3,
        -185,
        "couldn't start app: CreateProcess() failed - Datei nicht gefunden.\r\n (0x2)",
    );
    const FILE_MISSING: Attempt = (
        3,
        -185,
        "couldn't start app: Task file usnm_qwen_1.22_windows_x86_64_nvidia_vulkan_8b.exe: \
         file missing",
    );
    const ENGINE_BLOCKED: Attempt = (
        3,
        1,
        r#"USNM_QWEN_FAILURE {"outcome":"no_gpu","program":"blocked"}"#,
    );
    const NO_GPU: Attempt = (3, 1, r#"USNM_QWEN_FAILURE {"outcome":"no_gpu"}"#);
    const GOOD: Attempt = (1, 0, "");
    const CRASH: Attempt = (3, -1073741819, "");
    const OTHER_START: Attempt = (
        3,
        -185,
        "couldn't start app: CreateProcess() failed - Access is denied. (0x5)",
    );
    const INVALID: Attempt = (6, 0, "");
    const ABORTED: Attempt = (3, 203, "");

    /// Runs the rule on the pairs and returns the pairs it limits.
    async fn limits(pairs: &[Pair<'_>], apply: bool) -> Vec<(u64, u64)> {
        let updated = RefCell::new(vec![]);
        let mut rows = String::new();
        let mut logs = BTreeMap::new();
        for ((host, version), results) in pairs {
            for (at, (outcome, exit_status, log)) in results.iter().enumerate().rev().take(FAILURES)
            {
                let id = host * 1_000_000 + version * 1_000 + at as u64;
                rows += &format!("{host}\t{version}\t{id}\t{outcome}\t{exit_status}\n");
                let hex: String = log.bytes().map(|b| format!("{b:02X}")).collect();
                logs.insert(id, format!("{id}\t{exit_status}\t{hex}\n"));
            }
        }
        let query = async |sql: String| {
            Ok(if sql == newest_sql() {
                rows.clone()
            } else if sql.starts_with("UPDATE") {
                updated.borrow_mut().push(sql);
                "1\n".to_owned()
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
        let expected: Vec<String> = found
            .iter()
            .filter(|_| apply)
            .map(|(host, version)| limit_sql(*host, *version))
            .collect();
        assert_eq!(*updated.borrow(), expected);
        found
    }

    async fn is_limited(results: &[Attempt]) -> bool {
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
        for other in [CRASH, NO_GPU, OTHER_START, ABORTED] {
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
        let sql = limit_sql(7, 2);
        assert!(sql.contains("WHERE host_id=7 AND app_version_id=2 AND"));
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

    #[tokio::test]
    async fn a_good_result_during_the_run_keeps_the_whole_quota() {
        let hex: String = BLOCKED.2.bytes().map(|b| format!("{b:02X}")).collect();
        let query = async |sql: String| {
            Ok(if sql == newest_sql() {
                "7\t2\t3\t3\t-185\n7\t2\t2\t3\t-185\n7\t2\t1\t3\t-185\n".to_owned()
            } else if sql.starts_with("UPDATE") {
                "0\n".to_owned()
            } else {
                (1..=3).map(|id| format!("{id}\t-185\t{hex}\n")).collect()
            })
        };
        let mut lines = vec![];
        run_with(true, query, |line| lines.push(line))
            .await
            .unwrap();
        assert_eq!(lines[0]["action"], "left");
        assert_eq!(lines[1]["limited"], 0);
    }
}
