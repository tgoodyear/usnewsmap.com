//! The plans the scheduler watches: one JSON file.

use std::collections::BTreeSet;
use std::path::Path;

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
}
