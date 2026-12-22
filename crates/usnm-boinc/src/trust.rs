//! Host trust from the gold check (#468): a `usnm_ocr` result is published only when the host
//! that returned it has a valid gold report for the same engine image with overall CER at or
//! below a threshold on one pinned challenge, without skips or complete crop loss, and the
//! page's source language, model profile and scoring configuration match that calibration.
//!
//! - `usnm-boinc gold trust` requires validated canonical `reports.jsonl` and bounded native
//!   `native-outcomes.jsonl` evidence; it writes scoped `trust.json` host eligibility.
//! - `usnm-boinc collect --trust trust.json --host-id N` checks the result's host before it
//!   publishes. An untrusted or unknown host's result is held back: its spool files and a reason
//!   go to `<root>/quarantine/<job>/`, nothing is published, and the job stays as it was, so a
//!   later collect (after the host passes a gold unit) can publish it.
//!
//! - A scoped policy can be **held** (#835): `hold` says why, and that scope's results are
//!   collected and kept in quarantine but never published, whatever host returned them. Its
//!   record is marked `held`, `collect` succeeds, and the feed carries on. A held scope lists
//!   no hosts, and its `max_cer` is the threshold a calibration must meet to replace it:
//!   `gold trust` refuses to merge a policy for that scope with a higher one.
//!
//! - A **line-job scope** (#1621) is a policy for the line jobs of a line route (language `chr`,
//!   profile `chr_phoenix`, PSM 13), which no Gold unit calibrates: Gold units are page crops
//!   read at PSM 3. Its hosts are its own: the hosts whose gold reports on the line jobs' worker
//!   image pass `max_cer` in the page configuration its [`LineBasis`] names (the English
//!   challenge at PSM 3), with the evidence the line route was judged on. It is built and
//!   replaced on its own ([`Trust::promote_line_scope`]), so calibrating hosts for line jobs
//!   never touches a page scope, and re-promoting a page scope keeps it as it is. Host admission
//!   (`gold-promote`) never adds to it.
//!
//! In native mode, BOINC's result-table host ID is authoritative and is checked against the
//! host claimed by the uploaded report. It remains a BOINC quality signal, not an identity check.
//! Native outcome snapshots are accepted only when every result of an assimilated workunit is
//! present.
//!
//! Trust is per build digest (#1418): a host is trusted for the exact `engine.image` its gold ran
//! on. A native build is trusted only once its own run of the scope's calibrated challenge is
//! recorded in `boinc/project/native-build-trust.json` ([`BuildTrust`]), and results compare
//! byte for byte only within one digest or across a pair listed there.
use anyhow::Context;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;

mod build;
pub(crate) mod builds;
mod gate;
mod promote;
#[cfg(test)]
mod tests;

pub use builds::BuildTrust;
pub(crate) use gate::collect_with;
use gate::immutable_image;
pub use gate::{collect, quarantine_dir, Collected};
pub use promote::{Admission, Release};

pub const TRUST_VERSION: u32 = 5;
const MAX_REPORTS: u64 = 64 << 20;
/// The longest `hold` reason, in bytes.
const MAX_HOLD: usize = 512;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Scope {
    pub language: String,
    pub profile: String,
    pub psm: u8,
    pub dpi: u16,
}

impl Scope {
    /// A page scope: Gold's PSM 3 at 300 DPI.
    pub fn validate(&self) -> anyhow::Result<()> {
        self.validate_names()?;
        anyhow::ensure!(
            self.psm == 3 && self.dpi == 300,
            "only the Gold PSM 3 / 300 DPI configuration is calibrated"
        );
        Ok(())
    }

    /// A line-job scope (#1621): a line language and route, at the line jobs' PSM 13 and 300
    /// DPI. Only a policy with a [`LineBasis`] has one.
    pub fn validate_line(&self) -> anyhow::Result<()> {
        self.validate_names()?;
        anyhow::ensure!(
            usnm_ocr_contract::boinc::LINE_LANGUAGES.contains(&self.language.as_str()),
            "a line-job scope's language is a line language"
        );
        anyhow::ensure!(
            self.psm == usnm_ocr_contract::boinc::LINE_PSM && self.dpi == 300,
            "a line-job scope is PSM {} at 300 DPI",
            usnm_ocr_contract::boinc::LINE_PSM
        );
        Ok(())
    }

    fn validate_names(&self) -> anyhow::Result<()> {
        anyhow::ensure!(
            self.language.len() == 3 && self.language.bytes().all(|b| b.is_ascii_lowercase()),
            "calibrated source language must be a three-letter lower-case code"
        );
        anyhow::ensure!(
            !self.profile.is_empty()
                && self.profile.len() <= 64
                && self
                    .profile
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'+' | b'-')),
            "invalid calibrated model profile"
        );
        Ok(())
    }
}

/// Why a line-job scope (#1621) is trusted though no Gold unit calibrates it: the page
/// configuration its hosts' gold reports were judged in, and the evidence the line route was
/// judged on.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LineBasis {
    /// The calibrated page configuration (language, profile, PSM 3, 300 DPI) of the gold
    /// reports that admitted the line scope's hosts. It need not be in the list: the line
    /// scope stands on its own.
    pub page_scope: Scope,
    /// What the line route was judged on, on one line: an issue, a report, its numbers.
    pub evidence: String,
}

/// One calibrated `(language, profile, psm, dpi)` policy entry within [`Trust`].
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ScopedPolicy {
    /// Engine image digest to the host ids with a passing gold report for this scope.
    pub hosts: BTreeMap<String, BTreeSet<u64>>,
    pub manifest_sha256: String,
    pub scope: Scope,
    /// For a held scope, the threshold its calibration must meet; otherwise the one its hosts
    /// were judged against.
    pub max_cer: f64,
    /// Why this scope is held from publication (#835): its results are kept, never published,
    /// until a calibrated policy replaces this one. A held scope lists no hosts.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub hold: Option<String>,
    /// For a line-job scope (#1621), the basis it is trusted on; none for a page scope.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub line_basis: Option<LineBasis>,
}

impl ScopedPolicy {
    fn validate(&self) -> anyhow::Result<()> {
        Trust::validate_policy_fields(
            &self.hosts,
            &self.manifest_sha256,
            &self.scope,
            self.max_cer,
            self.line_basis.is_some(),
        )?;
        if let Some(basis) = &self.line_basis {
            basis.page_scope.validate()?;
            anyhow::ensure!(
                !basis.evidence.trim().is_empty()
                    && basis.evidence.len() <= MAX_HOLD
                    && !basis.evidence.chars().any(char::is_control),
                "a line-job scope needs its evidence in 1 to {MAX_HOLD} bytes on one line"
            );
        }
        if let Some(hold) = &self.hold {
            anyhow::ensure!(
                !hold.trim().is_empty()
                    && hold.len() <= MAX_HOLD
                    && !hold.chars().any(char::is_control),
                "a hold needs a reason of 1 to {MAX_HOLD} bytes on one line"
            );
            anyhow::ensure!(
                self.hosts.is_empty(),
                "held scope {}/{} must list no hosts",
                self.scope.language,
                self.scope.profile
            );
        }
        Ok(())
    }
}

/// Borrowed view of a calibrated `(language, profile)` policy within [`Trust`].
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct PolicyView<'a> {
    pub hosts: &'a BTreeMap<String, BTreeSet<u64>>,
    pub manifest_sha256: &'a str,
    pub scope: &'a Scope,
    pub max_cer: f64,
    pub hold: Option<&'a str>,
    pub line_basis: Option<&'a LineBasis>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct LegacyTrust {
    #[allow(dead_code)]
    hosts: BTreeMap<String, BTreeSet<u64>>,
    #[allow(dead_code)]
    #[serde(default)]
    manifest_sha256: Option<String>,
    #[allow(dead_code)]
    #[serde(default)]
    scope: Option<serde_json::Value>,
    #[allow(dead_code)]
    max_cer: f64,
    #[allow(dead_code)]
    v: u32,
}

/// Why a host's trust for one build is held (#1863): a native spot check found its result and a
/// peer's for the same job different, byte for byte, within one build (or a listed pair). While
/// held, the host is refused for that build in every scope, whatever `hosts` lists, until an
/// operator releases the hold after looking ([`Trust::release_hold`]).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Hold {
    pub at: String,
    /// The job whose two results differed.
    pub job: String,
    /// The other host of the comparison.
    pub peer: u64,
    pub reason: String,
}

impl Hold {
    fn validate(&self) -> anyhow::Result<()> {
        anyhow::ensure!(
            chrono::DateTime::parse_from_rfc3339(&self.at).is_ok()
                && usnm_ocr_contract::boinc::is_sha256(&self.job)
                && self.peer > 0
                && !self.reason.trim().is_empty()
                && self.reason.len() <= MAX_HOLD
                && !self.reason.chars().any(char::is_control),
            "invalid host hold"
        );
        Ok(())
    }
}

/// `trust.json`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Trust {
    /// Engine image digest to the host ids with a passing gold report for it.
    pub hosts: BTreeMap<String, BTreeSet<u64>>,
    pub manifest_sha256: Option<String>,
    pub scope: Option<Scope>,
    pub max_cer: f64,
    /// Coexisting per-(language, profile) calibrated policies when multiple scopes are active.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub policies: Vec<ScopedPolicy>,
    /// Build digest to the hosts whose trust for it is held (#1863), in every scope. Absent
    /// when there is none, so a list without holds reads as before.
    #[serde(default, skip_serializing_if = "BTreeMap::is_empty")]
    pub holds: BTreeMap<String, BTreeMap<u64, Hold>>,
    pub v: u32,
}

impl Trust {
    fn validate_policy_fields(
        hosts: &BTreeMap<String, BTreeSet<u64>>,
        manifest_sha256: &str,
        scope: &Scope,
        max_cer: f64,
        lines: bool,
    ) -> anyhow::Result<()> {
        if lines {
            scope.validate_line()?;
        } else {
            scope.validate()?;
        }
        anyhow::ensure!(
            usnm_ocr_contract::boinc::is_sha256(manifest_sha256),
            "invalid calibrated challenge manifest"
        );
        anyhow::ensure!(
            max_cer.is_finite() && (0.0..=1.0).contains(&max_cer),
            "invalid trust threshold"
        );
        anyhow::ensure!(
            hosts
                .iter()
                .all(|(image, hosts)| immutable_image(image) && !hosts.contains(&0)),
            "invalid trust image or host"
        );
        Ok(())
    }

    fn primary_policy(&self) -> anyhow::Result<ScopedPolicy> {
        let scope = self.scope.clone().context("missing calibrated job scope")?;
        let manifest_sha256 = self
            .manifest_sha256
            .clone()
            .context("invalid calibrated challenge manifest")?;
        Ok(ScopedPolicy {
            hosts: self.hosts.clone(),
            manifest_sha256,
            scope,
            max_cer: self.max_cer,
            hold: None,
            line_basis: None,
        })
    }

    fn validate(&self) -> anyhow::Result<()> {
        anyhow::ensure!(
            self.v == 4 || self.v == TRUST_VERSION,
            "unsupported trust list version"
        );
        anyhow::ensure!(
            self.v == TRUST_VERSION || self.policies.is_empty(),
            "v4 trust list cannot contain multiple scoped policies"
        );
        let scope = self
            .scope
            .as_ref()
            .context("missing calibrated job scope")?;
        let manifest_sha256 = self
            .manifest_sha256
            .as_deref()
            .context("invalid calibrated challenge manifest")?;
        Self::validate_policy_fields(&self.hosts, manifest_sha256, scope, self.max_cer, false)?;
        for (image, held) in &self.holds {
            anyhow::ensure!(
                immutable_image(image) && !held.is_empty() && !held.contains_key(&0),
                "invalid host hold"
            );
            for hold in held.values() {
                hold.validate()?;
            }
        }
        if !self.policies.is_empty() {
            anyhow::ensure!(
                self.policies.len() <= 64,
                "too many scoped policies in trust list"
            );
            let mut seen = BTreeSet::new();
            let mut primary_matched = false;
            for policy in &self.policies {
                policy.validate()?;
                let key = (
                    policy.scope.language.as_str(),
                    policy.scope.profile.as_str(),
                );
                anyhow::ensure!(seen.insert(key), "duplicate calibrated scope in trust list");
                if policy.scope.language == scope.language && policy.scope.profile == scope.profile
                {
                    anyhow::ensure!(
                        policy.hosts == self.hosts
                            && policy.manifest_sha256 == manifest_sha256
                            && &policy.scope == scope
                            && policy.max_cer == self.max_cer,
                        "top-level trust scope disagrees with its scoped policy entry"
                    );
                    // The top-level fields have nowhere to say so.
                    anyhow::ensure!(
                        policy.hold.is_none(),
                        "the primary trust scope cannot be held"
                    );
                    primary_matched = true;
                }
            }
            anyhow::ensure!(
                primary_matched,
                "scoped policies must include the primary trust scope"
            );
        }
        Ok(())
    }

    /// The line-job scope (#1621) `line_scope` whose hosts are this list's primary scope's: a
    /// list `gold trust` just built from gold reports in a page configuration, turned into the
    /// line scope those reports calibrate, with `evidence` for the line route. Its `max_cer` and
    /// challenge are the page calibration's.
    pub fn line_policy(&self, line_scope: Scope, evidence: &str) -> anyhow::Result<ScopedPolicy> {
        self.validate()?;
        anyhow::ensure!(
            self.policies.is_empty(),
            "a line-job scope is built from one page calibration"
        );
        let page = self.primary_policy()?;
        let policy = ScopedPolicy {
            hosts: page.hosts,
            manifest_sha256: page.manifest_sha256,
            scope: line_scope,
            max_cer: page.max_cer,
            hold: None,
            line_basis: Some(LineBasis {
                page_scope: page.scope,
                evidence: evidence.to_owned(),
            }),
        };
        policy.validate()?;
        Ok(policy)
    }

    /// Why `host`'s trust for `image` is held (#1863), if it is.
    pub fn held_host(&self, image: &str, host: u64) -> Option<String> {
        self.holds.get(image)?.get(&host).map(|hold| {
            format!(
                "host {host}'s trust for {image} is held: {} (job {}, peer host {}, {}); an operator releases it with host-trust release-hold",
                hold.reason, hold.job, hold.peer, hold.at
            )
        })
    }

    /// Returns all active calibrated `(language, profile)` policies in this trust artifact.
    pub fn effective_policies(&self) -> anyhow::Result<Vec<ScopedPolicy>> {
        self.validate()?;
        if self.policies.is_empty() {
            Ok(vec![self.primary_policy()?])
        } else {
            Ok(self.policies.clone())
        }
    }

    /// Borrows the calibrated policy for `(language, profile)` without cloning host maps.
    pub fn policy_view(&self, language: &str, profile: &str) -> Option<PolicyView<'_>> {
        if !self.policies.is_empty() {
            self.policies
                .iter()
                .find(|p| p.scope.language == language && p.scope.profile == profile)
                .map(|p| PolicyView {
                    hosts: &p.hosts,
                    manifest_sha256: &p.manifest_sha256,
                    scope: &p.scope,
                    max_cer: p.max_cer,
                    hold: p.hold.as_deref(),
                    line_basis: p.line_basis.as_ref(),
                })
        } else {
            let scope = self.scope.as_ref()?;
            let manifest_sha256 = self.manifest_sha256.as_deref()?;
            (scope.language == language && scope.profile == profile).then_some(PolicyView {
                hosts: &self.hosts,
                manifest_sha256,
                scope,
                max_cer: self.max_cer,
                hold: None,
                line_basis: None,
            })
        }
    }

    /// Looks up the calibrated policy for `(language, profile)`, if any.
    pub fn policy_for(&self, language: &str, profile: &str) -> Option<ScopedPolicy> {
        let view = self.policy_view(language, profile)?;
        Some(ScopedPolicy {
            hosts: view.hosts.clone(),
            manifest_sha256: view.manifest_sha256.to_owned(),
            scope: view.scope.clone(),
            max_cer: view.max_cer,
            hold: view.hold.map(str::to_owned),
            line_basis: view.line_basis.cloned(),
        })
    }

    fn from_bytes(bytes: &[u8], path: &Path) -> anyhow::Result<Self> {
        let t: Self =
            serde_json::from_slice(bytes).with_context(|| format!("reading {}", path.display()))?;
        t.validate()?;
        Ok(t)
    }

    fn is_legacy_uncalibrated(bytes: &[u8], path: &Path) -> anyhow::Result<bool> {
        let raw: serde_json::Value =
            serde_json::from_slice(bytes).with_context(|| format!("reading {}", path.display()))?;
        let version = raw.get("v").and_then(serde_json::Value::as_u64);
        if matches!(version, Some(1..=3))
            || (version == Some(4) && raw.get("scope").is_none_or(serde_json::Value::is_null))
        {
            let _: LegacyTrust = serde_json::from_value(raw)
                .with_context(|| format!("reading legacy trust policy {}", path.display()))?;
            return Ok(true);
        }
        Ok(false)
    }

    fn load_for_promotion(path: &Path) -> anyhow::Result<Option<Self>> {
        let bytes = crate::read(path, MAX_REPORTS as usize)
            .with_context(|| format!("reading {}", path.display()))?;
        if Self::is_legacy_uncalibrated(&bytes, path)? {
            eprintln!(
                "{} uses an uncalibrated legacy trust policy; discarding legacy eligibility during promotion",
                path.display()
            );
            return Ok(None);
        }
        Self::from_bytes(&bytes, path).map(Some)
    }

    pub fn load(path: &Path) -> anyhow::Result<Self> {
        let bytes = crate::read(path, MAX_REPORTS as usize)
            .with_context(|| format!("reading {}", path.display()))?;
        Self::from_bytes(&bytes, path)
    }

    /// For issuing gold only: a missing list or legacy uncalibrated list trusts no host, so every
    /// host is offered gold (which is how a threshold gets calibrated in the first place).
    /// Anything else must load as [`Trust::load`] would.
    pub fn load_or_none_trusted(path: &Path) -> anyhow::Result<Self> {
        let none = || Self {
            hosts: BTreeMap::new(),
            manifest_sha256: None,
            scope: None,
            max_cer: 0.0,
            policies: Vec::new(),
            holds: Default::default(),
            v: TRUST_VERSION,
        };
        if !path.exists() {
            eprintln!("no trust list at {}; no host is trusted", path.display());
            return Ok(none());
        }
        let bytes = crate::read(path, MAX_REPORTS as usize)
            .with_context(|| format!("reading {}", path.display()))?;
        if Self::is_legacy_uncalibrated(&bytes, path)? {
            eprintln!(
                "{} uses an uncalibrated legacy trust policy; no host is trusted",
                path.display()
            );
            return Ok(none());
        }
        Self::from_bytes(&bytes, path)
    }
}
