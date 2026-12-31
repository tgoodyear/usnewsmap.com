//! The plans the scheduler watches: one JSON file.

use std::collections::BTreeSet;
use std::path::{Path, PathBuf};

use anyhow::{ensure, Context};
use serde::Deserialize;

#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    /// BOINC's `server_status.php?xml=1`.
    pub server_status_url: String,
    pub plans: Vec<Plan>,
}

#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Plan {
    pub plan: String,
    /// The BOINC app whose unsent jobs the plan keeps up.
    pub app: String,
    /// A refill is wanted at this many unsent jobs or fewer.
    pub low_unsent: u32,
    /// What the refill worker needs to really refill the plan. Without it the plan is only watched.
    #[serde(default)]
    pub refill: Option<Refill>,
    /// What the collect worker needs to publish the plan's finished pages. Without it the tick
    /// does that.
    #[serde(default)]
    pub collect: Option<Collect>,
}

/// The hand-over of a plan's refill from the Python tick. The plan's limits are not here: the
/// worker reads the same configuration, flags and state files as the tick.
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Refill {
    /// Off, the worker only records what it would do.
    #[serde(default)]
    pub live: bool,
    /// The BOINC host refuses a job that keeps failing. Nothing is refilled without it.
    #[serde(default)]
    pub bad_job_gate_live: bool,
    /// The tick's configuration of the plan (JSON).
    pub controller_config: PathBuf,
    /// The tick's flags, one or more on a line.
    pub flags: PathBuf,
    /// The tick's state directory. The worker only reads it.
    pub state_dir: PathBuf,
    /// The file the tick reads the worker's claims from: its `--refill-worker`.
    pub handover: PathBuf,
    /// The checkout the steps run in.
    #[serde(default = "repo")]
    pub repo: PathBuf,
    /// Pages in one export.
    #[serde(default = "slice_pages")]
    pub slice_pages: usize,
    /// Slices before the locks are given back.
    #[serde(default = "hold_slices")]
    pub hold_slices: usize,
    /// Pages before the locks are given back, in place of the tick's `--refill-cap`, which can't
    /// pass 10,000: a hold may be longer than one tick's refill.
    #[serde(default)]
    pub hold_pages: Option<usize>,
    /// Pages to claim beyond those of the next slice, for the times when the fetcher holds its
    /// lock and nothing can be claimed. None unless set.
    #[serde(default)]
    pub claim_ahead: usize,
    /// So many refusals of a job by the BOINC host's checks, each for a reason that trying again
    /// can't change, and the worker has the host settle it as failed.
    #[serde(default = "refused_tries")]
    pub refused_tries: i32,
    /// So many different jobs refused so in a row, and the worker leaves the plan alone until it
    /// is started again.
    #[serde(default = "refusals_pause")]
    pub refusals_pause: usize,
    /// Other plans' ticks let this plan take the admission lock first.
    #[serde(default)]
    pub priority: bool,
    #[serde(default = "admission_lock")]
    pub admission_lock: PathBuf,
    #[serde(default = "tick_lock")]
    pub tick_lock: PathBuf,
    /// Ticks run side by side while this file exists. Without it no worker refills.
    #[serde(default = "side_by_side")]
    pub side_by_side: PathBuf,
    /// The timers are paused while this file exists, and so is the worker.
    #[serde(default = "paused")]
    pub paused: PathBuf,
}

/// The hand-over of a plan's collection from the Python tick
/// (`docs/boinc/server/controller-collect-worker.md`).
#[derive(Clone, Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Collect {
    /// Off, the worker leaves the plan alone.
    #[serde(default)]
    pub live: bool,
    /// The tick's configuration of the plan (JSON).
    pub controller_config: PathBuf,
    /// The tick's flags, one or more on a line.
    pub flags: PathBuf,
    /// The tick's state directory. The worker only reads it.
    pub state_dir: PathBuf,
    /// The checkout the steps run in.
    #[serde(default = "repo")]
    pub repo: PathBuf,
    /// Groups of up to 100 pages before the locks are given back.
    #[serde(default = "hold_groups")]
    pub hold_groups: usize,
    /// Groups brought and published at once, each with a lock scope of its own on the BOINC host.
    #[serde(default = "lanes")]
    pub lanes: usize,
    #[serde(default = "tick_lock")]
    pub tick_lock: PathBuf,
    /// Ticks run side by side while this file exists. Without it no worker collects.
    #[serde(default = "side_by_side")]
    pub side_by_side: PathBuf,
    /// The timers are paused while this file exists, and so is the worker.
    #[serde(default = "paused")]
    pub paused: PathBuf,
    /// The dispatch archive holds this lock while it waits for the tick lock and works alone.
    #[serde(default = "archive_lock")]
    pub archive_lock: PathBuf,
}

fn repo() -> PathBuf {
    "/opt/usnm".into()
}
fn refused_tries() -> i32 {
    3
}
fn refusals_pause() -> usize {
    20
}
fn slice_pages() -> usize {
    500
}
fn hold_slices() -> usize {
    4
}
fn hold_groups() -> usize {
    10
}
fn lanes() -> usize {
    1
}
fn admission_lock() -> PathBuf {
    "/run/usnm-boinc-controller-admission.lock".into()
}
fn tick_lock() -> PathBuf {
    "/run/usnm-boinc-controller-tick.lock".into()
}
fn side_by_side() -> PathBuf {
    "/etc/usnm/boinc-priority-controller.side-by-side".into()
}
fn paused() -> PathBuf {
    "/root/controller-timers.txt".into()
}
fn archive_lock() -> PathBuf {
    "/run/usnm-boinc-held-archive.lock".into()
}

/// What the workers add to a plan's name; WORKER_SCOPES in boinc/scripts/batch_scheduler.py.
const SUFFIXES: [&str; 6] = [
    "-refill",
    "-claim",
    "-collect",
    "-collect-2",
    "-collect-3",
    "-collect-4",
];

/// The BOINC host's lock names are up to 63 of these characters, and the worker's own scopes
/// are the plan's name and `suffix`: `-refill` and `-claim`, or `-collect` and its further lanes'
/// `-collect-2` to `-collect-4`. A plan whose own name ends so could share a lock with another plan's worker.
fn scope(plan: &str, suffix: &str) -> bool {
    plan.len() + suffix.len() <= 63
        && !SUFFIXES.iter().any(|s| plan.ends_with(s))
        && !plan.starts_with('-')
        && plan
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
}

/// The most lanes that a plan's name leaves room for.
pub fn most_lanes(plan: &str) -> usize {
    match scope(plan, "-collect-4") {
        true => 4,
        false => 1,
    }
}

impl Refill {
    fn check(&self, plan: &str) -> anyhow::Result<()> {
        ensure!(
            scope(plan, "-refill"),
            "the plan's name can't name a lock on the BOINC host"
        );
        ensure!(
            (1..=500).contains(&self.slice_pages),
            "slice_pages is 1 to 500"
        );
        ensure!(
            (1..=60).contains(&self.hold_slices),
            "hold_slices is 1 to 60"
        );
        ensure!(
            self.hold_pages.is_none_or(|n| (2..=30_000).contains(&n)),
            "hold_pages is 2 to 30000"
        );
        ensure!(self.claim_ahead <= 10_000, "claim_ahead is at most 10000");
        ensure!(
            self.slice_pages * self.hold_slices > 1,
            "a hold needs room for two pages, one of them for a refused job"
        );
        ensure!(
            (2..=10).contains(&self.refused_tries),
            "refused_tries is 2 to 10"
        );
        ensure!(self.refusals_pause > 0, "refusals_pause is 1 or more");
        for path in [
            &self.controller_config,
            &self.flags,
            &self.state_dir,
            &self.handover,
            &self.repo,
            &self.admission_lock,
            &self.tick_lock,
            &self.side_by_side,
            &self.paused,
        ] {
            ensure!(path.is_absolute(), "{} is not absolute", path.display());
        }
        Ok(())
    }
}

impl Collect {
    fn check(&self, plan: &str) -> anyhow::Result<()> {
        ensure!((1..=4).contains(&self.lanes), "lanes is 1 to 4");
        ensure!(
            scope(plan, "-collect") && self.lanes <= most_lanes(plan),
            "the plan's name can't name a lock on the BOINC host"
        );
        ensure!(
            (1..=200).contains(&self.hold_groups),
            "hold_groups is 1 to 200"
        );
        for path in [
            &self.controller_config,
            &self.flags,
            &self.state_dir,
            &self.repo,
            &self.tick_lock,
            &self.side_by_side,
            &self.paused,
            &self.archive_lock,
        ] {
            ensure!(path.is_absolute(), "{} is not absolute", path.display());
        }
        Ok(())
    }
}

fn valid(name: &str) -> bool {
    (1..=80).contains(&name.len())
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_' || b == b'-')
}

impl Config {
    pub fn read(path: &Path) -> anyhow::Result<Self> {
        let text =
            std::fs::read_to_string(path).with_context(|| format!("reading {}", path.display()))?;
        Self::parse(&text).with_context(|| format!("in {}", path.display()))
    }

    pub fn parse(text: &str) -> anyhow::Result<Self> {
        let config: Self = serde_json::from_str(text)?;
        ensure!(
            config.server_status_url.starts_with("https://"),
            "server_status_url is an https:// address"
        );
        ensure!(!config.plans.is_empty(), "no plans");
        let mut seen = BTreeSet::new();
        for plan in &config.plans {
            ensure!(
                valid(&plan.plan) && valid(&plan.app),
                "invalid plan or app name"
            );
            ensure!(
                seen.insert(&plan.plan),
                "plan {} is listed twice",
                plan.plan
            );
            if let Some(refill) = &plan.refill {
                refill
                    .check(&plan.plan)
                    .with_context(|| format!("refill of {}", plan.plan))?;
            }
            if let Some(collect) = &plan.collect {
                collect
                    .check(&plan.plan)
                    .with_context(|| format!("collect of {}", plan.plan))?;
            }
        }
        Ok(config)
    }

    pub fn plan(&self, name: &str) -> Option<&Plan> {
        self.plans.iter().find(|p| p.plan == name)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_file_names_each_plan_once_and_nothing_unknown() {
        let text = r#"{"server_status_url":"https://example.org/server_status.php?xml=1",
            "plans":[{"plan":"queue-1","app":"usnm_ocr","low_unsent":3000}]}"#;
        assert_eq!(
            Config::parse(text)
                .unwrap()
                .plan("queue-1")
                .unwrap()
                .low_unsent,
            3000
        );
        for (from, to) in [
            ("https:", "http:"),
            ("low_unsent", "low_mark"),
            ("queue-1", "queue 1"),
            (
                "3000}",
                "3000},{\"plan\":\"queue-1\",\"app\":\"a\",\"low_unsent\":1}",
            ),
            (
                "{\"plan\":\"queue-1\",\"app\":\"usnm_ocr\",\"low_unsent\":3000}",
                "",
            ),
        ] {
            assert!(Config::parse(&text.replace(from, to)).is_err(), "{to}");
        }
    }

    #[test]
    fn refilling_is_off_unless_the_plan_says_so() {
        let text = r#"{"server_status_url":"https://example.org/s","plans":[{"plan":"queue-1",
            "app":"usnm_ocr","low_unsent":3000,"refill":{"controller_config":"/c.json",
            "flags":"/c.flags","state_dir":"/state","handover":"/h/handover.json"}}]}"#;
        let config = Config::parse(text).unwrap();
        let refill = config.plans[0].refill.as_ref().unwrap();
        assert!(!refill.live && !refill.bad_job_gate_live);
        assert_eq!((refill.refused_tries, refill.refusals_pause), (3, 20));
        for (from, to) in [
            ("\"/c.json\"", "\"c.json\""),
            ("queue-1", "Queue-1"),
            ("\"flags\"", "\"slice_pages\":501,\"flags\""),
            ("\"flags\"", "\"slice_pages\":1,\"hold_slices\":1,\"flags\""),
            ("\"flags\"", "\"hold_slices\":0,\"flags\""),
            ("\"flags\"", "\"hold_slices\":61,\"flags\""),
            ("\"flags\"", "\"hold_pages\":1,\"flags\""),
            ("\"flags\"", "\"hold_pages\":30001,\"flags\""),
            ("\"flags\"", "\"claim_ahead\":10001,\"flags\""),
            ("\"flags\"", "\"refused_tries\":1,\"flags\""),
            ("\"flags\"", "\"refusals_pause\":0,\"flags\""),
            ("\"flags\"", "\"alive\":true,\"flags\""),
        ] {
            assert!(Config::parse(&text.replace(from, to)).is_err(), "{to}");
        }
    }

    #[test]
    fn collecting_is_off_unless_the_plan_says_so() {
        let text = r#"{"server_status_url":"https://example.org/s","plans":[{"plan":"queue-1",
            "app":"usnm_ocr","low_unsent":3000,"collect":{"controller_config":"/c.json",
            "flags":"/c.flags","state_dir":"/state"}}]}"#;
        let config = Config::parse(text).unwrap();
        let collect = config.plans[0].collect.as_ref().unwrap();
        assert!(!collect.live && config.plans[0].refill.is_none());
        for (from, to) in [
            ("\"/c.json\"", "\"c.json\""),
            ("queue-1", "Queue-1"),
            ("\"flags\"", "\"hold_groups\":0,\"flags\""),
            ("\"flags\"", "\"hold_groups\":201,\"flags\""),
            ("\"flags\"", "\"lanes\":0,\"flags\""),
            ("\"flags\"", "\"lanes\":5,\"flags\""),
            ("\"flags\"", "\"handover\":\"/h.json\",\"flags\""),
            ("\"flags\"", "\"archive_lock\":\"a.lock\",\"flags\""),
        ] {
            assert!(Config::parse(&text.replace(from, to)).is_err(), "{to}");
        }
    }

    #[test]
    fn a_plans_name_leaves_room_for_the_workers_scopes() {
        let more = r#""controller_config":"/c.json","flags":"/c.flags","state_dir":"/state""#;
        let refill = format!(r#""refill":{{{more},"handover":"/h/handover.json"}}"#);
        let collect = format!(r#""collect":{{{more}}}"#);
        let lanes = collect.replace("\"flags\"", "\"lanes\":2,\"flags\"");
        for (worker, longest) in [(refill, 56), (collect, 55), (lanes, 53)] {
            let text = |plan: &str| {
                format!(
                    r#"{{"server_status_url":"https://example.org/s","plans":[{{"plan":"{}",
                    "app":"usnm_ocr","low_unsent":3000,{worker}}}]}}"#,
                    plan
                )
            };
            assert!(Config::parse(&text(&"a".repeat(longest))).is_ok());
            assert!(Config::parse(&text(&"a".repeat(longest + 1))).is_err());
            for suffix in SUFFIXES {
                assert!(Config::parse(&text(&format!("a{suffix}"))).is_err());
            }
        }
    }
}
