//! Read the monitor's aggregate-only output; retrieval never renews evidence age.
use std::io::Read;
use std::io::Write;
use std::path::Path;

use chrono::{DateTime, Utc};
use serde::{Deserialize, Serialize};

const CHECKS: [&str; 7] = [
    "qwen_refill_window",
    "usnm_ocr_no_work",
    "usnm_qwen_no_work",
    "cpu_shortage",
    "gpu_shortage",
    "controller_tick",
    "collection",
];
/// Opt-in checks (#1462, #1698, #1715, #1898, #2118, #2508, #2052, #2796, and the BOINC database's backups and replica): each appears
/// at most once, and no other code is accepted. Deploy a dashboard that knows a code before an
/// evaluator config turns it on.
const OPTIONAL_CHECKS: [&str; 18] = [
    "feeder_allocation",
    "general_admission",
    "controller_cap",
    "ownership_conflict",
    "controller_progress",
    "tick_trend",
    "db_replica",
    "db_dump",
    "db_binlog",
    "db_drill",
    "handoff_r2_copy",
    "main_timer_stopped",
    "server_root_disk",
    "archive_timer_stopped",
    "wrapper_stops",
    "dead_letter_growth",
    "gpu_unusable",
    "unsendable_work",
];
const MAX_BYTES: u64 = 65536;
/// feed_collect's own-client limit: a shortage check can't exclude more hosts than that.
const MAX_EXCLUDED_HOSTS: usize = 32;
const MAX_AGE: i64 = 180;
pub const MAX_SOURCE_BYTES: usize = 8 * 1024 * 1024;

pub fn source_kind(name: &str) -> Option<&'static str> {
    match name {
        "server" => Some("server"),
        "controller" => Some("controller"),
        "backlog" => Some("backlog"),
        "dbbackup" => Some("dbbackup"),
        _ if name.starts_with("client-")
            && name.len() <= 60
            && name.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-') =>
        {
            Some("client")
        }
        _ => None,
    }
}

/// Private source envelopes are never exposed by the public view or a GET route.
pub fn save_source(root: &Path, name: &str, body: &[u8], now: DateTime<Utc>) -> anyhow::Result<()> {
    let kind = source_kind(name).ok_or_else(|| anyhow::anyhow!("unknown source"))?;
    anyhow::ensure!(body.len() <= MAX_SOURCE_BYTES, "source size limit");
    let value: serde_json::Value = serde_json::from_slice(body)?;
    let at = value["observed_at"]
        .as_i64()
        .ok_or_else(|| anyhow::anyhow!("missing time"))?;
    anyhow::ensure!(
        value["schema_version"] == 1
            && value["source"] == kind
            && (0..=MAX_AGE).contains(&(now.timestamp() - at)),
        "invalid source envelope"
    );
    std::fs::create_dir_all(root)?;
    let target = root.join(format!("{name}.json"));
    // The caller serializes writes. Reject an older delivery from the same source.
    if let Ok(old) = std::fs::read(&target) {
        if let Ok(old) = serde_json::from_slice::<serde_json::Value>(&old) {
            anyhow::ensure!(
                old["observed_at"]
                    .as_i64()
                    .is_none_or(|old| old <= at || old > now.timestamp()),
                "old delivery"
            );
        }
    }
    let pending = root.join(format!("{name}.new"));
    let result = (|| -> anyhow::Result<()> {
        let mut file = std::fs::File::create(&pending)?;
        file.write_all(body)?;
        file.sync_all()?;
        std::fs::rename(&pending, &target)?;
        std::fs::File::open(root)?.sync_all()?;
        Ok(())
    })();
    if result.is_err() {
        let _ = std::fs::remove_file(pending);
    }
    result
}

#[derive(Debug, Clone, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "snake_case")]
pub enum State {
    Healthy,
    Pending,
    Firing,
    Unknown,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct Check {
    pub code: String,
    pub state: State,
    pub duration_s: u64,
    pub threshold_s: u64,
    pub remaining_s: Option<i64>,
    pub backlog: Option<u64>,
    pub last_workunit_at: Option<u64>,
    pub idle_slots: Option<u64>,
    pub eligible_results: Option<u64>,
    pub reason: Option<String>,
    pub seconds: Option<f64>,
    pub app_ids: Option<Vec<u64>>,
    /// general_admission (#1715): the classes closed with no cohort journal of it.
    pub plan_classes: Option<Vec<String>>,
    /// controller_tick (#1698): runs in a row that failed with the same error; sticky at 3.
    pub same_error_in_a_row: Option<u64>,
    pub sticky: Option<bool>,
    /// controller_cap: the cap nearest its limit, as a percentage.
    pub cap: Option<String>,
    pub percent: Option<f64>,
    /// controller_cap (#2054): the cap's net change an hour over the evaluator's window, negative
    /// while an archive removes more than comes in. An older evaluator doesn't send it.
    pub per_hour: Option<f64>,
    /// controller_cap: hours until the cap at that rate, only while it grows.
    pub hours_to_cap: Option<f64>,
    /// tick_trend (#2054): the median of the last hour's tick durations, which the check judges
    /// (`seconds` is still the p90), and the median it fires over.
    pub p50_s: Option<f64>,
    pub threshold_p50_s: Option<f64>,
    pub ownership_conflicts: Option<u64>,
    /// server_root_disk (#2508): GB free on the server's root filesystem, and the floor it
    /// fires under.
    pub free_gb: Option<f64>,
    pub threshold_gb: Option<f64>,
    /// wrapper_stops (#2796): tasks whose container couldn't be stopped, on how many computers,
    /// and the app versions, such as "usnm_ocr 114". dead_letter_growth (#1698): `results` is
    /// the pages dead-lettered in the last 24 hours.
    pub results: Option<u64>,
    pub hosts: Option<u64>,
    pub versions: Option<Vec<String>>,
    /// gpu_unusable (#1698): GPUs that own clients should report and don't, such as
    /// "host 9: NVIDIA". `hosts` is on how many computers.
    pub missing_gpus: Option<Vec<String>>,
    /// unsendable_work: old unsent workunits that no live app version can take, and the largest
    /// groups of them, such as "usnm_qwen batch 108: 114".
    pub workunits: Option<u64>,
    pub batches: Option<Vec<String>>,
    /// The source an unknown check waits on, such as "source:server".
    pub cause: Option<String>,
    /// cpu_shortage and gpu_shortage (#1698): own hosts left out because their running tasks
    /// can't be counted. An older evaluator doesn't send it, and an older dashboard ignores it.
    pub excluded_hosts: Option<Vec<ExcludedHost>>,
}

#[derive(Debug, Clone, Deserialize, Serialize, PartialEq)]
pub struct ExcludedHost {
    /// The evaluator's name for the client source, such as "client_2".
    pub source: String,
    pub host_id: u64,
    /// Why its capacity is unproven, such as "active_task_resource_usage_unavailable".
    pub reason: String,
}

#[derive(Debug, Deserialize)]
struct Document {
    schema_version: u32,
    event: String,
    observed_at: i64,
    checks: Vec<Check>,
}

#[derive(Debug, Serialize)]
pub struct FeedView {
    pub observed_at: Option<i64>,
    pub stale: bool,
    pub error: Option<&'static str>,
    pub checks: Vec<Check>,
}

impl Default for FeedView {
    fn default() -> Self {
        Self {
            observed_at: None,
            stale: true,
            error: Some("BOINC feed monitor is not configured"),
            checks: Vec::new(),
        }
    }
}

fn parse(bytes: &[u8], now: DateTime<Utc>) -> anyhow::Result<FeedView> {
    anyhow::ensure!(bytes.len() <= MAX_BYTES as usize, "size limit");
    let doc: Document = serde_json::from_slice(bytes)?;
    anyhow::ensure!(
        doc.schema_version == 1
            && doc.event == "boinc_feed_health"
            && doc.checks.iter().all(|c| CHECKS
                .iter()
                .chain(&OPTIONAL_CHECKS)
                .any(|code| c.code == *code))
            && CHECKS.iter().chain(&OPTIONAL_CHECKS).all(|code| {
                let count = doc.checks.iter().filter(|c| c.code == *code).count();
                count == 1 || count == 0 && OPTIONAL_CHECKS.contains(code)
            })
            && doc.checks.iter().all(|c| c
                .excluded_hosts
                .as_ref()
                .is_none_or(|hosts| hosts.len() <= MAX_EXCLUDED_HOSTS)),
        "invalid feed contract"
    );
    let stale = !(0..=MAX_AGE).contains(&(now.timestamp() - doc.observed_at));
    let mut checks = doc.checks;
    if stale {
        for check in &mut checks {
            check.state = State::Unknown;
        }
    }
    Ok(FeedView {
        observed_at: Some(doc.observed_at),
        stale: stale || checks.iter().any(|c| c.state == State::Unknown),
        error: stale.then_some("BOINC feed evidence is stale or future-dated"),
        checks,
    })
}

pub fn read(path: Option<&Path>, now: DateTime<Utc>) -> FeedView {
    let Some(path) = path else {
        return FeedView::default();
    };
    let result = (|| {
        let mut bytes = Vec::new();
        std::fs::File::open(path)?
            .take(MAX_BYTES + 1)
            .read_to_end(&mut bytes)?;
        parse(&bytes, now)
    })();
    result.unwrap_or_else(|_: anyhow::Error| FeedView {
        error: Some("BOINC feed evidence is unavailable or invalid"),
        ..FeedView::default()
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn document(at: i64) -> serde_json::Value {
        json!({
            "schema_version": 1, "event": "boinc_feed_health", "observed_at": at,
            "checks": CHECKS.iter().map(|code| json!({
                "code": code, "state": "healthy", "duration_s": 0, "threshold_s": 0
            })).collect::<Vec<_>>()
        })
    }

    #[test]
    fn unknown_and_stale_never_become_healthy() {
        let now = Utc::now();
        for age in [181, -1] {
            let value = document(now.timestamp() - age);
            let view = parse(&serde_json::to_vec(&value).unwrap(), now).unwrap();
            assert!(view.stale);
            assert!(view.checks.iter().all(|c| c.state == State::Unknown));
        }
        let mut value = document(now.timestamp());
        value["checks"][0]["state"] = json!("unknown");
        assert!(
            parse(&serde_json::to_vec(&value).unwrap(), now)
                .unwrap()
                .stale
        );
        value["checks"][0]["state"] = json!("firing");
        let view = parse(&serde_json::to_vec(&value).unwrap(), now).unwrap();
        assert!(!view.stale);
        assert_eq!(view.checks[0].state, State::Firing);
    }

    #[test]
    fn partial_duplicate_and_malformed_contracts_fail_closed() {
        let now = Utc::now();
        let optional = json!({
            "code": "feeder_allocation", "state": "pending", "duration_s": 60,
            "threshold_s": 600, "reason": "registry_changed", "app_ids": [3, 7]
        });
        let signal = json!({
            "code": "controller_cap", "state": "firing", "duration_s": 0,
            "threshold_s": 0, "cap": "dispatch_journals", "percent": 96.1
        });
        for edit in [
            "missing",
            "duplicate",
            "state",
            "unknown_code",
            "duplicate_optional",
            "duplicate_signal",
            "optional_replaces_required",
        ] {
            let mut value = document(now.timestamp());
            let checks = value["checks"].as_array_mut().unwrap();
            match edit {
                "missing" => {
                    checks.pop();
                }
                "duplicate" => checks[0]["code"] = json!(CHECKS[1]),
                "unknown_code" => checks.push(json!({
                    "code": "other", "state": "healthy", "duration_s": 0, "threshold_s": 0
                })),
                "duplicate_optional" => checks.extend([optional.clone(), optional.clone()]),
                "duplicate_signal" => checks.extend([signal.clone(), signal.clone()]),
                "optional_replaces_required" => checks[0] = optional.clone(),
                _ => checks[0]["state"] = json!("fine"),
            }
            assert!(parse(&serde_json::to_vec(&value).unwrap(), now).is_err());
        }
        let mut value = document(now.timestamp());
        value["checks"].as_array_mut().unwrap().push(optional);
        let view = parse(&serde_json::to_vec(&value).unwrap(), now).unwrap();
        assert_eq!(view.checks.len(), CHECKS.len() + 1);
        assert_eq!(view.checks[CHECKS.len()].app_ids, Some(vec![3, 7]));
        // #1715: a class closed with no cohort journal of it.
        let mut value = document(now.timestamp());
        value["checks"].as_array_mut().unwrap().push(json!({
            "code": "general_admission", "state": "firing", "duration_s": 660, "threshold_s": 600,
            "reason": "closed_without_journal", "plan_classes": ["intel_vulkan_8b"]
        }));
        let view = parse(&serde_json::to_vec(&value).unwrap(), now).unwrap();
        assert_eq!(
            view.checks[CHECKS.len()].plan_classes,
            Some(vec!["intel_vulkan_8b".to_string()])
        );
        // #1698: the controller's signal checks, and a cause on an unknown check.
        let mut value = document(now.timestamp());
        let checks = value["checks"].as_array_mut().unwrap();
        checks[0]["state"] = json!("unknown");
        checks[0]["cause"] = json!("source:server");
        checks.push(signal);
        for code in ["ownership_conflict", "controller_progress", "tick_trend"] {
            checks
                .push(json!({"code": code, "state": "healthy", "duration_s": 0, "threshold_s": 0}));
        }
        let view = parse(&serde_json::to_vec(&value).unwrap(), now).unwrap();
        assert_eq!(view.checks.len(), CHECKS.len() + 4);
        assert_eq!(view.checks[0].cause.as_deref(), Some("source:server"));
        assert_eq!(view.checks[CHECKS.len()].percent, Some(96.1));
        // #2054's fields, as the evaluator writes them: the cap's rate (no hours while it
        // falls) and the tick median with the median it fires over.
        let checks = value["checks"].as_array_mut().unwrap();
        checks[CHECKS.len()]["per_hour"] = json!(-12.5);
        checks[CHECKS.len()]["hours_to_cap"] = json!(null);
        let trend = checks.last_mut().unwrap();
        trend["seconds"] = json!(1501.4);
        trend["p50_s"] = json!(998.0);
        trend["threshold_p50_s"] = json!(1320);
        let view = parse(&serde_json::to_vec(&value).unwrap(), now).unwrap();
        let cap = &view.checks[CHECKS.len()];
        assert_eq!((cap.per_hour, cap.hours_to_cap), (Some(-12.5), None));
        let trend = view.checks.last().unwrap();
        assert_eq!(trend.code, "tick_trend");
        assert_eq!(
            (trend.seconds, trend.p50_s, trend.threshold_p50_s),
            (Some(1501.4), Some(998.0), Some(1320.0))
        );
        assert!(read(Some(Path::new("/no-such-feed-file")), now).stale);
    }

    #[test]
    fn excluded_hosts_are_read_and_bounded() {
        let now = Utc::now();
        let host = json!({
            "source": "client_2", "host_id": 10,
            "reason": "active_task_resource_usage_unavailable"
        });
        let mut value = document(now.timestamp());
        let gpu = CHECKS
            .iter()
            .position(|code| *code == "gpu_shortage")
            .unwrap();
        value["checks"][gpu]["idle_slots"] = json!(1);
        value["checks"][gpu]["eligible_results"] = json!(1);
        value["checks"][gpu]["excluded_hosts"] = json!([host.clone()]);
        let view = parse(&serde_json::to_vec(&value).unwrap(), now).unwrap();
        assert!(!view.stale);
        assert_eq!(
            view.checks[gpu].excluded_hosts,
            Some(vec![ExcludedHost {
                source: "client_2".into(),
                host_id: 10,
                reason: "active_task_resource_usage_unavailable".into(),
            }])
        );
        // An evaluator from before #1698 sends no excluded_hosts.
        assert!(parse(
            &serde_json::to_vec(&document(now.timestamp())).unwrap(),
            now
        )
        .unwrap()
        .checks
        .iter()
        .all(|c| c.excluded_hosts.is_none()));
        for bad in [
            json!(vec![host.clone(); MAX_EXCLUDED_HOSTS + 1]),
            json!([{"source": "client_2", "reason": "x"}]),
            json!([{"source": "client_2", "host_id": -1, "reason": "x"}]),
            json!("client_2"),
        ] {
            value["checks"][gpu]["excluded_hosts"] = bad;
            assert!(parse(&serde_json::to_vec(&value).unwrap(), now).is_err());
        }
    }

    #[test]
    fn source_delivery_preserves_time_and_rejects_replay_or_wrong_identity() {
        let root = std::env::temp_dir().join(format!("usnm-feed-sources-{}", std::process::id()));
        let now = Utc::now();
        let mut value = json!({"schema_version":1,"source":"server","observed_at":now.timestamp()});
        save_source(&root, "server", &serde_json::to_vec(&value).unwrap(), now).unwrap();
        value["observed_at"] = json!(now.timestamp() - 1);
        assert!(save_source(&root, "server", &serde_json::to_vec(&value).unwrap(), now).is_err());
        let rolled_back = now - chrono::Duration::seconds(1);
        save_source(
            &root,
            "server",
            &serde_json::to_vec(&value).unwrap(),
            rolled_back,
        )
        .unwrap();
        assert!(save_source(
            &root,
            "client-own",
            &serde_json::to_vec(&value).unwrap(),
            now
        )
        .is_err());
        assert!(save_source(&root, "../escape", b"{}", now).is_err());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn the_handoff_r2_copy_check_is_accepted_once() {
        let now = Utc::now();
        let mut value = document(now.timestamp());
        let check = json!({
            "code": "handoff_r2_copy", "state": "firing", "duration_s": 0, "threshold_s": 0,
            "reason": "copy_stale", "seconds": 9000
        });
        value["checks"].as_array_mut().unwrap().push(check.clone());
        let view = parse(&serde_json::to_vec(&value).unwrap(), now).unwrap();
        assert_eq!(view.checks.len(), CHECKS.len() + 1);
        let copy = view.checks.last().unwrap();
        assert_eq!(copy.reason.as_deref(), Some("copy_stale"));
        assert_eq!(copy.seconds, Some(9000.0));
        value["checks"].as_array_mut().unwrap().push(check);
        assert!(parse(&serde_json::to_vec(&value).unwrap(), now).is_err());
    }

    #[test]
    fn the_server_root_disk_check_is_accepted_once() {
        let now = Utc::now();
        let mut value = document(now.timestamp());
        let check = json!({
            "code": "server_root_disk", "state": "firing", "duration_s": 0, "threshold_s": 0,
            "reason": "root_disk_low", "free_gb": 12.3, "threshold_gb": 50.0
        });
        value["checks"].as_array_mut().unwrap().push(check.clone());
        let view = parse(&serde_json::to_vec(&value).unwrap(), now).unwrap();
        assert_eq!(view.checks.len(), CHECKS.len() + 1);
        let disk = view.checks.last().unwrap();
        assert_eq!(disk.reason.as_deref(), Some("root_disk_low"));
        assert_eq!((disk.free_gb, disk.threshold_gb), (Some(12.3), Some(50.0)));
        value["checks"].as_array_mut().unwrap().push(check);
        assert!(parse(&serde_json::to_vec(&value).unwrap(), now).is_err());
    }

    #[test]
    fn the_archive_timer_stopped_check_is_accepted_once() {
        let now = Utc::now();
        let mut value = document(now.timestamp());
        let check = json!({
            "code": "archive_timer_stopped", "state": "firing", "duration_s": 600, "threshold_s": 600,
            "reason": "archive_timer_stopped", "seconds": 22200, "enabled": 5, "stopped": 2
        });
        value["checks"].as_array_mut().unwrap().push(check.clone());
        let view = parse(&serde_json::to_vec(&value).unwrap(), now).unwrap();
        assert_eq!(view.checks.len(), CHECKS.len() + 1);
        let stopped = view.checks.last().unwrap();
        assert_eq!(stopped.reason.as_deref(), Some("archive_timer_stopped"));
        assert_eq!(stopped.seconds, Some(22200.0));
        value["checks"].as_array_mut().unwrap().push(check);
        assert!(parse(&serde_json::to_vec(&value).unwrap(), now).is_err());
    }

    #[test]
    fn the_wrapper_stops_check_is_accepted_once() {
        let now = Utc::now();
        let mut value = document(now.timestamp());
        let check = json!({
            "code": "wrapper_stops", "state": "firing", "duration_s": 0, "threshold_s": 0,
            "reason": "container_not_stopped", "seconds": 600, "results": 3, "hosts": 2,
            "versions": ["usnm_ocr 114"]
        });
        value["checks"].as_array_mut().unwrap().push(check.clone());
        let view = parse(&serde_json::to_vec(&value).unwrap(), now).unwrap();
        let stops = view.checks.last().unwrap();
        assert_eq!((stops.results, stops.hosts), (Some(3), Some(2)));
        assert_eq!(
            stops.versions.as_deref(),
            Some(&["usnm_ocr 114".to_string()][..])
        );
        value["checks"].as_array_mut().unwrap().push(check);
        assert!(parse(&serde_json::to_vec(&value).unwrap(), now).is_err());
    }

    #[test]
    fn the_dead_letter_growth_check_is_accepted_once() {
        let now = Utc::now();
        let mut value = document(now.timestamp());
        let check = json!({
            "code": "dead_letter_growth", "state": "firing", "duration_s": 0, "threshold_s": 0,
            "results": 120, "reason": null
        });
        value["checks"].as_array_mut().unwrap().push(check.clone());
        let view = parse(&serde_json::to_vec(&value).unwrap(), now).unwrap();
        assert_eq!(view.checks.last().unwrap().results, Some(120));
        value["checks"].as_array_mut().unwrap().push(check);
        assert!(parse(&serde_json::to_vec(&value).unwrap(), now).is_err());
    }

    #[test]
    fn the_gpu_unusable_check_is_accepted_once() {
        let now = Utc::now();
        let mut value = document(now.timestamp());
        let check = json!({
            "code": "gpu_unusable", "state": "firing", "duration_s": 600, "threshold_s": 600,
            "reason": "gpu_missing", "hosts": 1, "missing_gpus": ["host 9: NVIDIA"]
        });
        value["checks"].as_array_mut().unwrap().push(check.clone());
        let view = parse(&serde_json::to_vec(&value).unwrap(), now).unwrap();
        let gpus = view.checks.last().unwrap();
        assert_eq!(gpus.hosts, Some(1));
        assert_eq!(
            gpus.missing_gpus.as_deref(),
            Some(&["host 9: NVIDIA".to_string()][..])
        );
        value["checks"].as_array_mut().unwrap().push(check);
        assert!(parse(&serde_json::to_vec(&value).unwrap(), now).is_err());
    }

    #[test]
    fn the_unsendable_work_check_is_accepted_once() {
        let now = Utc::now();
        let mut value = document(now.timestamp());
        let check = json!({
            "code": "unsendable_work", "state": "firing", "duration_s": 600, "threshold_s": 600,
            "reason": "no_version_takes_it", "workunits": 121, "results": 130, "seconds": 3024000,
            "batches": ["usnm_qwen batch 108: 121"], "sendable": 9000,
            "sendable_by_app": {"usnm_ocr": 9000, "usnm_qwen": 0}
        });
        value["checks"].as_array_mut().unwrap().push(check.clone());
        let view = parse(&serde_json::to_vec(&value).unwrap(), now).unwrap();
        let work = view.checks.last().unwrap();
        assert_eq!((work.workunits, work.results), (Some(121), Some(130)));
        assert_eq!(
            work.batches.as_deref(),
            Some(&["usnm_qwen batch 108: 121".to_string()][..])
        );
        value["checks"].as_array_mut().unwrap().push(check);
        assert!(parse(&serde_json::to_vec(&value).unwrap(), now).is_err());
    }

    #[test]
    fn the_main_timer_stopped_check_is_accepted_once() {
        let now = Utc::now();
        let mut value = document(now.timestamp());
        let check = json!({
            "code": "main_timer_stopped", "state": "firing", "duration_s": 5400, "threshold_s": 5400,
            "reason": "timer_stopped", "unsent": 0
        });
        value["checks"].as_array_mut().unwrap().push(check.clone());
        let view = parse(&serde_json::to_vec(&value).unwrap(), now).unwrap();
        assert_eq!(view.checks.len(), CHECKS.len() + 1);
        let stopped = view.checks.last().unwrap();
        assert_eq!(stopped.reason.as_deref(), Some("timer_stopped"));
        assert_eq!(stopped.threshold_s, 5400);
        value["checks"].as_array_mut().unwrap().push(check);
        assert!(parse(&serde_json::to_vec(&value).unwrap(), now).is_err());
    }

    #[test]
    fn database_backup_checks_and_source_are_accepted_once() {
        let now = Utc::now();
        let mut value = document(now.timestamp());
        for code in ["db_replica", "db_dump", "db_binlog", "db_drill"] {
            value["checks"].as_array_mut().unwrap().push(json!({
                "code": code, "state": "firing", "duration_s": 0, "threshold_s": 0,
                "reason": "dump_stale", "seconds": 100000.0
            }));
        }
        let view = parse(&serde_json::to_vec(&value).unwrap(), now).unwrap();
        assert_eq!(view.checks.len(), CHECKS.len() + 4);
        value["checks"].as_array_mut().unwrap().push(json!({
            "code": "db_dump", "state": "healthy", "duration_s": 0, "threshold_s": 0
        }));
        assert!(parse(&serde_json::to_vec(&value).unwrap(), now).is_err());
        assert_eq!(source_kind("dbbackup"), Some("dbbackup"));
        let root = std::env::temp_dir().join(format!("usnm-feed-dbbackup-{}", std::process::id()));
        let source =
            json!({"schema_version": 1, "source": "dbbackup", "observed_at": now.timestamp()});
        save_source(
            &root,
            "dbbackup",
            &serde_json::to_vec(&source).unwrap(),
            now,
        )
        .unwrap();
        std::fs::remove_dir_all(root).unwrap();
    }
}
