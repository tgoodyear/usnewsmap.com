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

fn repo() -> PathBuf {
    "/opt/usnm".into()
}
fn slice_pages() -> usize {
    500
}
fn hold_slices() -> usize {
    4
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

/// The BOINC host's lock names are up to 63 of these characters, and the worker's own scopes
/// are the plan's name and `-refill` or `-claim`.
fn scope(plan: &str) -> bool {
    plan.len() <= 56
        && !plan.starts_with('-')
        && plan
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
}

impl Refill {
    fn check(&self, plan: &str) -> anyhow::Result<()> {
        ensure!(
            scope(plan),
            "the plan's name can't name a lock on the BOINC host"
        );
        ensure!(
            (1..=500).contains(&self.slice_pages),
            "slice_pages is 1 to 500"
        );
        ensure!(
            (1..=20).contains(&self.hold_slices),
            "hold_slices is 1 to 20"
        );
        ensure!(
            self.slice_pages * self.hold_slices > 1,
            "a hold needs room for two pages, one of them for a refused job"
        );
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
        for (from, to) in [
            ("\"/c.json\"", "\"c.json\""),
            ("queue-1", "Queue-1"),
            ("\"flags\"", "\"slice_pages\":501,\"flags\""),
            ("\"flags\"", "\"slice_pages\":1,\"hold_slices\":1,\"flags\""),
            ("\"flags\"", "\"hold_slices\":0,\"flags\""),
            ("\"flags\"", "\"alive\":true,\"flags\""),
        ] {
            assert!(Config::parse(&text.replace(from, to)).is_err(), "{to}");
        }
    }
}
