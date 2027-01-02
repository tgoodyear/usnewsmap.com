//! Explicitly invoked, bounded host onboarding and independent OCR spot checks.
//! These workflows never change project settings or publication state. Only `promote` changes
//! trust, and only by adding hosts whose complete native gold evidence passes a scope's
//! existing calibration (#901).
use crate::{gold, load, read};
use anyhow::{ensure, Context};
use serde::{Deserialize, Serialize};
use std::{
    collections::BTreeSet,
    path::{Path, PathBuf},
};
use tokio::process::Command;
use usnm_ocr_contract::boinc;

pub(crate) mod capability;
pub mod cli;
pub(crate) mod container_spot;
mod native_spot;
mod onboard;
mod promote;
mod spot;

pub use container_spot::{container_spot, family, parse_check, parse_submit, Family, Platforms};
pub use native_spot::{native_spot, Canonical, Cpus, Outcome, Paths, Replay, Report, Status};
pub use onboard::onboard;
pub(crate) use onboard::{cancel_sql, cancelled};
pub use promote::{promote, HostFailure, Promotion};
pub use spot::{spot_compare, spot_submit};

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    pub root: PathBuf,
    pub project: PathBuf,
    pub jobs_root: PathBuf,
    pub mysql_defaults: PathBuf,
    pub mysql_ca: PathBuf,
    pub database: String,
    pub trust: PathBuf,
    pub prepared: PathBuf,
    #[serde(default)]
    pub scope: Option<crate::trust::Scope>,
    pub engine: gold::job::Engine,
    /// A native gold campaign (#1418): only these hosts get a unit, through the native app.
    /// Empty for a container campaign. It's a list because BOINC can't tell which hosts a
    /// native build suits, and nothing else limits who a campaign reaches.
    #[serde(default)]
    pub native_hosts: BTreeSet<u64>,
    /// A native gold campaign for every host (#1780): each host BOINC has seen ask for work in
    /// the last day that a live `usnm_gold_native` version packaging this build could be sent
    /// to, and that isn't trusted for it, gets one unit. Trust stays the only gate: the unit is
    /// the calibrated challenge, judged by `gold-promote` as for a named host. Excludes
    /// `native_hosts`. Such a pass also retires the host's outstanding native gold unit of a
    /// build no live version packages any more, so a new build's unit replaces it.
    #[serde(default)]
    pub native_auto: bool,
    /// The scheduler gold hook's reviewed bindings (`gold-engine-platforms.json`): onboarding
    /// skips hosts whose platforms aren't bound to this engine's base (#1418).
    #[serde(default)]
    pub engine_platforms: Option<PathBuf>,
    pub max_hosts: usize,
    pub max_spots: usize,
    /// One job in every N, selected deterministically from its digest.
    pub sample_every: u64,
}

impl Config {
    /// Whether this is a native gold campaign (#1418), for named hosts or every able one.
    pub fn native(&self) -> bool {
        self.native_auto || !self.native_hosts.is_empty()
    }

    pub fn parse(path: &Path) -> anyhow::Result<Self> {
        let c: Self = serde_json::from_slice(&read(path, 16 << 10)?)?;
        ensure!(c.root.is_absolute(), "controller root must be absolute");
        Ok(c)
    }

    pub fn load(path: &Path) -> anyhow::Result<Self> {
        let c = Self::parse(path)?;
        c.validate()?;
        Ok(c)
    }

    fn validate(&self) -> anyhow::Result<()> {
        let c = self;
        ensure!(
            !c.database.is_empty()
                && c.database.len() <= 64
                && c.database
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b == b'_'),
            "invalid database"
        );
        // 0 is a cleanup-only pass of a native campaign for every able host (#1780): it retires
        // unreachable and superseded-build units and issues nothing.
        ensure!(
            (1..=100).contains(&c.max_hosts) || (c.max_hosts == 0 && c.native_auto),
            "max_hosts must be 1 to 100 (0 only for a native_auto cleanup pass)"
        );
        ensure!(
            (1..=100).contains(&c.max_spots),
            "max_spots must be 1 to 100"
        );
        ensure!(c.sample_every > 0, "sample_every must be positive");
        ensure!(
            !c.native_hosts.contains(&0),
            "native_hosts must be positive ids"
        );
        ensure!(
            !(c.native_auto && !c.native_hosts.is_empty()),
            "a native campaign names its hosts or takes every able host, not both"
        );
        ensure!(
            c.engine
                .image
                .strip_prefix("sha256:")
                .is_some_and(boinc::is_sha256),
            "immutable worker image required"
        );
        if let Some(scope) = &c.scope {
            scope.validate()?;
            ensure!(
                scope.psm == c.engine.psm && scope.dpi == c.engine.dpi,
                "campaign scope scoring configuration must match engine"
            );
        }
        let defaults = std::fs::symlink_metadata(&c.mysql_defaults)?;
        ensure!(defaults.is_file(), "mysql defaults must be a regular file");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            ensure!(
                defaults.permissions().mode() & 0o077 == 0,
                "mysql defaults must be private"
            );
        }
        ensure!(c.mysql_ca.is_file(), "mysql CA file missing");
        ensure!(
            c.engine_platforms.as_ref().is_none_or(|p| p.is_absolute()),
            "configuration paths must be absolute"
        );
        ensure!(
            c.engine_platforms.as_ref().is_none_or(|p| p.is_file()),
            "engine_platforms must be an existing file"
        );
        ensure!(
            [
                &c.root,
                &c.project,
                &c.jobs_root,
                &c.mysql_defaults,
                &c.mysql_ca,
                &c.trust,
                &c.prepared
            ]
            .iter()
            .all(|p| p.is_absolute()),
            "configuration paths must be absolute"
        );
        Ok(())
    }
}

async fn query(c: &Config, sql: &str) -> anyhow::Result<String> {
    query_db(&c.mysql_defaults, &c.mysql_ca, &c.database, sql).await
}

/// One read-only query against the BOINC database, its rows as text.
pub(crate) async fn query_db(
    mysql_defaults: &Path,
    mysql_ca: &Path,
    database: &str,
    sql: &str,
) -> anyhow::Result<String> {
    let mut command = Command::new("mysql");
    let command = command
        .arg(format!(
            "--defaults-extra-file={}",
            mysql_defaults.display()
        ))
        .args(["--ssl", "--ssl-verify-server-cert"])
        .arg(format!("--ssl-ca={}", mysql_ca.display()))
        .args(["--batch", "--skip-column-names", database, "-e", sql])
        .kill_on_drop(true);
    let out = tokio::time::timeout(std::time::Duration::from_secs(60), command.output())
        .await
        .context("host inventory query timed out")??;
    // Connector diagnostics can contain credentials. Do not copy them into reports/logs.
    ensure!(
        out.status.success(),
        "read-only host inventory query failed"
    );
    ensure!(
        out.stdout.len() <= 8 << 20,
        "host inventory over size limit"
    );
    String::from_utf8(out.stdout).context("host inventory is not UTF-8")
}

fn hosts(text: &str) -> anyhow::Result<BTreeSet<u64>> {
    text.lines()
        .map(|line| {
            let id: u64 = line.trim().parse().context("invalid host inventory")?;
            ensure!(id > 0, "host must be positive");
            Ok(id)
        })
        .collect()
}

async fn canonical_host(c: &Config, workunit: &str) -> anyhow::Result<u64> {
    ensure!(
        workunit
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_'),
        "invalid workunit"
    );
    let output = query(c, &format!(
        "SELECT r.hostid FROM workunit w JOIN result r ON r.id=w.canonical_resultid WHERE w.name='{workunit}'"
    )).await?;
    ensure!(
        output.lines().count() == 1,
        "missing or ambiguous canonical result"
    );
    let ids = hosts(&output)?;
    ensure!(ids.len() == 1, "missing or ambiguous canonical host");
    Ok(*ids.first().unwrap())
}

const MAX_ATTEMPTS: u32 = 10_000;

/// Refuses a native campaign (#1418, docs/boinc/apps/native-ocr.md) for a build `builds` has no
/// passing run of the scope's calibrated challenge for, or whose recorded Tesseract isn't the
/// campaign's `engine.base`: no gold unit is issued and no host is admitted for it. A container
/// campaign (neither `native_hosts` nor `native_auto`) is unchanged.
fn refuse_native_campaign(
    c: &Config,
    trust: &crate::trust::Trust,
    scope: &crate::trust::Scope,
    builds: &crate::trust::BuildTrust,
) -> anyhow::Result<()> {
    if !c.native() {
        return Ok(());
    }
    let policy = trust
        .policy_view(&scope.language, &scope.profile)
        .context("a native campaign needs its scope calibrated in the trust list")?;
    if let Some(reason) = builds.refuse(
        &c.engine.image,
        policy.manifest_sha256,
        policy.max_cer,
        true,
    ) {
        anyhow::bail!("native campaign refused: {reason}");
    }
    let build = builds
        .builds
        .get(&c.engine.image)
        .context("a native campaign's build is recorded")?;
    ensure!(
        build.engine_base == c.engine.base,
        "native campaign refused: {} records engine.base {}, not {}",
        c.engine.image,
        build.engine_base,
        c.engine.base
    );
    Ok(())
}

/// Attempt 0 keeps the original per-host root; later attempts are fresh campaign roots
/// because a targeted gold campaign root is bound to one assignment.
fn attempt_root(host_root: &Path, attempt: u32) -> PathBuf {
    if attempt == 0 {
        host_root.to_path_buf()
    } else {
        host_root.join("retry").join(attempt.to_string())
    }
}

/// This prepared campaign's onboarding root, and the root it had before the scope became part
/// of its identity (whose attempts still count for their hosts).
fn campaign_roots(
    c: &Config,
    prepared: &gold::prepare::Prepared,
    scope: &crate::trust::Scope,
) -> anyhow::Result<(PathBuf, PathBuf)> {
    let campaign = boinc::sha256(&serde_json::to_vec(&(prepared, &c.engine, scope))?);
    let legacy = boinc::sha256(&serde_json::to_vec(&(prepared, &c.engine))?);
    let onboard = c.root.join("onboard");
    Ok((onboard.join(campaign), onboard.join(legacy)))
}

/// The submitted gold attempts of one host under one onboarding root, oldest first.
fn submitted_attempts(host_root: &Path) -> anyhow::Result<Vec<PathBuf>> {
    let mut roots = Vec::new();
    let mut attempt = 0;
    loop {
        let root = attempt_root(host_root, attempt);
        let unit = gold::submit::units_dir(&root).join("0000");
        if attempt > 0 && !unit.is_dir() {
            break;
        }
        if unit.join("submitted").is_file() {
            roots.push(root);
        }
        attempt += 1;
        ensure!(attempt < MAX_ATTEMPTS, "too many gold attempts");
    }
    Ok(roots)
}

/// The hosts with an onboarding directory under `root`, in id order.
fn onboarded_hosts(root: &Path) -> anyhow::Result<BTreeSet<u64>> {
    let mut hosts = BTreeSet::new();
    if std::fs::symlink_metadata(root).is_err() {
        return Ok(hosts);
    }
    for entry in std::fs::read_dir(root)? {
        let entry = entry?;
        let Some(host) = entry
            .file_name()
            .to_str()
            .and_then(|name| name.parse::<u64>().ok())
            .filter(|host| *host > 0)
        else {
            continue;
        };
        ensure!(
            entry.file_type()?.is_dir(),
            "onboarding host entry must be a regular directory"
        );
        hosts.insert(host);
        ensure!(
            hosts.len() <= 100_000,
            "onboarding hosts exceed safety bound"
        );
    }
    Ok(hosts)
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Quarantine {
    pub at: String,
    pub engine_image: String,
    pub host_id: Option<u64>,
    pub job: String,
    pub reason: String,
    pub workunit: String,
}

/// Read-only, bounded view of the existing collector's held results and reasons.
pub fn quarantine(root: &Path) -> anyhow::Result<Vec<Quarantine>> {
    let path = root.join("quarantine");
    if !path.exists() {
        return Ok(Vec::new());
    }
    ensure!(
        std::fs::symlink_metadata(&path)?.file_type().is_dir(),
        "quarantine must be a regular directory"
    );
    let mut rows = Vec::new();
    for (n, entry) in std::fs::read_dir(path)?.enumerate() {
        ensure!(n < 10000, "quarantine view exceeds safety bound");
        let entry = entry?;
        let name = entry.file_name();
        let Some(id) = name.to_str().filter(|id| boinc::is_sha256(id)) else {
            continue;
        };
        ensure!(
            entry.file_type()?.is_dir(),
            "quarantine entry must be a regular directory"
        );
        if matches!(
            load(root, id)?.stage,
            crate::Stage::Published | crate::Stage::Failed
        ) {
            continue;
        }
        let row: Quarantine =
            serde_json::from_slice(&read(&entry.path().join("reason.json"), 16 << 10)?)?;
        ensure!(
            row.job == id && row.workunit == format!("usnm_{id}"),
            "quarantine identity mismatch"
        );
        rows.push(row);
    }
    rows.sort_by(|a, b| a.job.cmp(&b.job));
    Ok(rows)
}

#[cfg(test)]
mod tests {
    use super::spot::sample;
    use super::*;

    #[test]
    fn host_inventory_and_sampling_fail_closed() {
        assert_eq!(hosts("2\n1\n2\n").unwrap(), [1, 2].into());
        for bad in ["0", "-1", "1\t2", "not-host", "18446744073709551616"] {
            assert!(hosts(bad).is_err(), "{bad}");
        }
        assert!(sample(&"0".repeat(64), 100).unwrap());
        assert!(!sample(&format!("{}{}", "0".repeat(15), "1".repeat(49)), 100).unwrap());
        assert!(sample("../job", 1).is_err());
        assert!(sample(&"a".repeat(64), 0).is_err());
    }

    #[test]
    fn a_native_campaign_needs_its_builds_passing_challenge() {
        let linux = "sha256:4d6e2a3be41b3b9c9cf50e6404c6f056177cef547e9d9675298ee1fec94cc5d1";
        let linux_base = "sha256:21877bc34785b43a6e405c8f41ee62261fb59ee377a1cc104d3577c792ba9904";
        let macos = "sha256:78065a0a43d8f8bf67c00c014ae2b0540d51d0038e4050dbbd509e14b63fa836";
        let macos_base = "sha256:4af660d0a8181c9734c1ac577f4d91089b5ceb17930b8a0a5a217beb99c82032";
        let windows = format!("sha256:{}", "7".repeat(64));
        let windows_base = format!("sha256:{}", "6".repeat(64));
        let challenge = "d8cd7279090a6427c0cc6f0e82573e3771c27f90df6500bf5a44b268f6e0f05f";
        let max_cer = 0.08734328574534386;
        let config = |image: &str, base: &str, native: &[u64]| -> Config {
            serde_json::from_value(serde_json::json!({
                "root": "/r", "project": "/p", "jobs_root": "/j", "mysql_defaults": "/m",
                "mysql_ca": "/c", "database": "d", "trust": "/t", "prepared": "/q",
                "engine": {"base": base, "dpi": 300, "image": image, "psm": 3,
                           "timeout_secs": 300, "version": "5.5.0"},
                "native_hosts": native, "max_hosts": 1, "max_spots": 1, "sample_every": 1,
            }))
            .unwrap()
        };
        let scope = crate::trust::Scope {
            language: "eng".into(),
            profile: "eng".into(),
            psm: 3,
            dpi: 300,
        };
        let trust = |manifest: &str, max_cer: f64| crate::trust::Trust {
            hosts: [(linux.to_owned(), [13].into())].into(),
            manifest_sha256: Some(manifest.into()),
            scope: Some(scope.clone()),
            max_cer,
            policies: Vec::new(),
            holds: Default::default(),
            v: crate::trust::TRUST_VERSION,
        };
        let builds = crate::trust::BuildTrust::embedded().unwrap();
        let calibrated = trust(challenge, max_cer);
        // Linux as today, and macOS on its own recorded run.
        refuse_native_campaign(
            &config(linux, linux_base, &[13]),
            &calibrated,
            &scope,
            builds,
        )
        .unwrap();
        refuse_native_campaign(
            &config(macos, macos_base, &[21]),
            &calibrated,
            &scope,
            builds,
        )
        .unwrap();
        // Another challenge or threshold than the run was judged on, or another base: refused.
        for (t, c) in [
            (
                trust(&"e".repeat(64), max_cer),
                config(macos, macos_base, &[21]),
            ),
            (trust(challenge, 0.07), config(macos, macos_base, &[21])),
            (calibrated.clone(), config(macos, linux_base, &[21])),
        ] {
            assert!(refuse_native_campaign(&c, &t, &scope, builds).is_err());
        }
        // A Windows build with no recorded run is refused; once recorded it takes Linux's path.
        let windows_config = config(&windows, &windows_base, &[30]);
        let error = refuse_native_campaign(&windows_config, &calibrated, &scope, builds)
            .unwrap_err()
            .to_string();
        assert!(error.contains("not a native build"), "{error}");
        let recorded = crate::trust::builds::with_build(
            builds.clone(),
            &windows,
            "windows_x86_64",
            challenge,
            max_cer,
            Some(6000),
        );
        refuse_native_campaign(&windows_config, &calibrated, &scope, &recorded).unwrap();
        // A container campaign is unchanged, whatever the image.
        refuse_native_campaign(
            &config(&windows, &windows_base, &[]),
            &calibrated,
            &scope,
            builds,
        )
        .unwrap();
    }
}
