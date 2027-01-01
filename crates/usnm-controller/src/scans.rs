//! How a page's scan gets to where the export reads it, behind one small interface.

use std::collections::{BTreeMap, BTreeSet};
use std::time::Duration;

use anyhow::{bail, ensure};

use crate::host::{tail, Runner};
use crate::rules::STEP_IDS;
use crate::settings::Settings;

/// As the tick has it.
const PUSH_LIMIT: Duration = Duration::from_secs(2100);

/// What became of each scan asked for.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Scan {
    /// Ready, at this path under the scans root.
    Found(String),
    Missing,
    /// Cut short at the source, with why.
    Truncated(String),
    /// Not the scan that the page's job was made from. Nothing was staged or sent.
    Changed,
}

#[allow(async_fn_in_trait)] // Used on one task only.
pub trait ScanStore {
    /// Makes the scans ready for an export. A scan is named by where the fetcher files it, without
    /// its extension; the answer has every one asked for. Asking again is harmless. `journaled` has
    /// the digest of the scan that a page's job was made from, for the pages that have a job.
    async fn ready(
        &self,
        bases: &[String],
        journaled: &BTreeMap<String, String>,
    ) -> anyhow::Result<BTreeMap<String, Scan>>;
}

/// The tick's `push_command` (`push_args` in `boinc/scripts/batch_scheduler.py`): it copies each
/// scan into the BOINC host's staging tree (`scan_stage`), or sends it there over the step command.
/// It leaves a scan that is in one of the `scan_in_place` directories where it is.
pub struct Pushed<'a, R> {
    pub runner: &'a R,
    pub settings: &'a Settings,
    /// Asked before each push whether the worker may go on.
    pub go: &'a dyn Fn() -> anyhow::Result<()>,
}

impl<R: Runner> Pushed<'_, R> {
    fn argv(
        &self,
        bases: &[String],
        journaled: &BTreeMap<String, String>,
    ) -> anyhow::Result<Vec<String>> {
        let c = &self.settings.controller;
        let mut argv = c.push_command.clone();
        let manifest = format!("{}/{}", c.manifests_root.trim_end_matches('/'), c.manifest);
        for (name, value) in [
            ("--account", c.account.as_str()),
            ("--scans-root", &c.scans_root),
            ("--manifests-root", &c.manifests_root),
            ("--manifest", &manifest),
        ] {
            argv.extend([name.into(), value.into()]);
        }
        argv.extend(["--to-onprem".into(), "--onprem-env".into(), c.env.clone()]);
        match &c.scan_stage {
            Some(stage) => {
                argv.extend(["--onprem-stage".into(), stage.clone()]);
                for root in &c.scan_in_place {
                    argv.extend(["--in-place".into(), root.clone()]);
                }
            }
            None => {
                for word in &c.step_command {
                    argv.extend(["--onprem-step-arg".into(), word.clone()]);
                }
            }
        }
        if self.settings.skip_truncated {
            argv.push("--skip-truncated".into());
        }
        let mut jobs = Vec::new();
        for base in bases {
            let Some(page) = base.strip_prefix("keep/") else {
                bail!("a claimed scan is not under keep/");
            };
            argv.extend(["--keep-page".into(), page.into()]);
            if let Some(digest) = journaled.get(base) {
                jobs.extend(["--journaled-scan".into(), format!("{page}={digest}")]);
            }
        }
        argv.extend(jobs);
        Ok(argv)
    }
}

/// The push's own lines, each scan accounted for once.
fn accounted(output: &str, bases: &[String]) -> anyhow::Result<BTreeMap<String, Scan>> {
    let asked: BTreeSet<&str> = bases.iter().map(String::as_str).collect();
    let mut found = BTreeMap::new();
    for line in output.lines() {
        let (kind, rest) = line.split_once(' ').unwrap_or((line, ""));
        let (base, scan) = match kind {
            "pushed" => {
                // Other files, such as the manifest, are pushed too.
                let Some(base) = rest
                    .rsplit_once('.')
                    .map(|(base, _)| base)
                    .filter(|base| asked.contains(base))
                else {
                    continue;
                };
                (base.to_owned(), Scan::Found(rest.to_owned()))
            }
            "missing" => (format!("keep/{rest}"), Scan::Missing),
            "changed" => (format!("keep/{rest}"), Scan::Changed),
            "truncated" => {
                let (page, why) = rest.split_once(' ').unwrap_or((rest, ""));
                (format!("keep/{page}"), Scan::Truncated(why.to_owned()))
            }
            _ => continue,
        };
        ensure!(
            asked.contains(base.as_str()) && found.insert(base, scan).is_none(),
            "the scan push named a page twice, or one it was not asked for"
        );
    }
    ensure!(
        found.len() == asked.len(),
        "the scan push did not account for every page"
    );
    Ok(found)
}

impl<R: Runner> ScanStore for Pushed<'_, R> {
    async fn ready(
        &self,
        bases: &[String],
        journaled: &BTreeMap<String, String>,
    ) -> anyhow::Result<BTreeMap<String, Scan>> {
        let mut all = BTreeMap::new();
        for group in bases.chunks(STEP_IDS) {
            (self.go)()?;
            let done = self
                .runner
                .run(&self.argv(group, journaled)?, PUSH_LIMIT)
                .await?;
            // 3: some scans are missing, or are not the ones that the jobs were made from.
            if !matches!(done.code, Some(0 | 3)) {
                tracing::warn!(
                    code = done.code,
                    stderr = tail(&done.stderr),
                    "scan push failed"
                );
                bail!("scan push failed");
            }
            all.extend(accounted(&done.stdout, group)?);
        }
        Ok(all)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::host::Commands;
    use crate::settings::tests::{config, settings};

    #[test]
    fn every_scan_is_accounted_for_once() {
        let bases = ["keep/a/1", "keep/a/10", "keep/a/2"].map(String::from);
        let all = "pushed manifests/m.jsonl\npushed keep/a/1.jp2\nnoise\npushed keep/a/10.pdf\n";
        let found = accounted(&format!("{all}truncated a/2 no end marker\n"), &bases).unwrap();
        assert_eq!(found["keep/a/1"], Scan::Found("keep/a/1.jp2".into()));
        assert_eq!(found["keep/a/2"], Scan::Truncated("no end marker".into()));
        assert_eq!(
            accounted(&format!("{all}missing a/2"), &bases).unwrap()["keep/a/2"],
            Scan::Missing
        );
        assert_eq!(
            accounted(&format!("{all}changed a/2"), &bases).unwrap()["keep/a/2"],
            Scan::Changed
        );
        for more in ["", "missing a/2\nmissing a/3", "missing a/2\nmissing a/1"] {
            assert!(
                accounted(&format!("{all}{more}"), &bases).is_err(),
                "{more}"
            );
        }
    }

    #[test]
    fn the_push_has_the_ticks_arguments() {
        let runner = Commands::new("/".into());
        for (stage, in_place) in [
            (Some("/stage"), false),
            (Some("/stage"), true),
            (None, false),
        ] {
            let mut config = config();
            config["scan_stage"] = serde_json::json!(stage);
            if in_place {
                config["scan_in_place"] = serde_json::json!(["/scans-a", "/scans-b"]);
            }
            let s = settings(&config, "--skip-truncated-scans").unwrap();
            let program = "import json,sys; import batch_scheduler as b; t=object.__new__(b.Transport); \
                t.config=json.loads(sys.argv[1]); t.onprem_steps={'export'}; print(json.dumps([t.push_args(True), t.push_destination]))";
            let out = std::process::Command::new("python3")
                .args(["-c", program, &config.to_string()])
                .env(
                    "PYTHONPATH",
                    std::path::Path::new(env!("CARGO_MANIFEST_DIR")).join("../../boinc/scripts"),
                )
                .env("PYTHONDONTWRITEBYTECODE", "1")
                .output()
                .unwrap();
            let (mut tick, destination): (Vec<String>, String) =
                serde_json::from_slice(&out.stdout).unwrap();
            // A page the worker pushed is not pushed again by the tick.
            let pushed_to = s.controller.pushed_to();
            assert_eq!(pushed_to.unwrap_or("onprem".into()), destination);
            tick.extend(["--keep-page".into(), "a/1".into()]);
            let push = Pushed {
                runner: &runner,
                settings: &s,
                go: &|| Ok(()),
            };
            let mut journaled = BTreeMap::new();
            let one = ["keep/a/1".into()];
            assert_eq!(push.argv(&one, &journaled).unwrap(), tick);
            assert_eq!(tick.contains(&"--in-place".into()), in_place);
            assert!(push.argv(&["other/a/1".into()], &journaled).is_err());
            // All the pages, then the jobs' scans, as the tick has them.
            journaled.insert("keep/a/1".into(), "d".into());
            tick.extend(["--keep-page", "a/2", "--journaled-scan", "a/1=d"].map(String::from));
            let two = ["keep/a/1".into(), "keep/a/2".into()];
            assert_eq!(push.argv(&two, &journaled).unwrap(), tick);
        }
    }
}
