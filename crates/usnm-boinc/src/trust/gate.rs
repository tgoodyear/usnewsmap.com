use super::{PolicyView, Scope, Trust};
use crate::{atomic, load, save, Lock, Stage};
use anyhow::{bail, Context};
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};
use usnm_store::ObjectStore;

impl Trust {
    /// Borrows the set of hosts already trusted for a prepared Gold campaign's exact
    /// `(language, profile, psm, dpi)`, calibrated `manifest_sha256`, and immutable worker
    /// `engine_image` without cloning host sets.
    pub fn campaign_trusted_hosts<'a>(
        &'a self,
        engine_image: &str,
        manifest_sha256: &str,
        scope: &Scope,
    ) -> Option<&'a BTreeSet<u64>> {
        if !immutable_image(engine_image)
            || !usnm_ocr_contract::boinc::is_sha256(manifest_sha256)
            || scope.validate().is_err()
        {
            return None;
        }
        let policy = self.policy_view(&scope.language, &scope.profile)?;
        if policy.scope != scope || policy.manifest_sha256 != manifest_sha256 {
            return None;
        }
        policy.hosts.get(engine_image)
    }

    /// Campaign-scoped eligibility for Gold onboarding: a host is skipped only when it is already
    /// trusted for this prepared campaign's exact `(language, profile, psm, dpi)`, calibrated
    /// `manifest_sha256`, and immutable worker `engine_image`.
    pub fn refuse_campaign(
        &self,
        engine_image: &str,
        manifest_sha256: &str,
        scope: &Scope,
        host_id: Option<u64>,
    ) -> Option<String> {
        if !immutable_image(engine_image)
            || !usnm_ocr_contract::boinc::is_sha256(manifest_sha256)
            || scope.validate().is_err()
            || host_id == Some(0)
        {
            return Some("invalid immutable engine image, manifest, scope or host id".into());
        }
        let Some(host) = host_id else {
            return Some("no host id for this result".into());
        };
        if self.scope.is_none() && self.policies.is_empty() {
            return Some("no calibrated job scope".into());
        }
        if let Err(err) = self.validate() {
            return Some(format!("invalid calibrated trust policy: {err}"));
        }
        let Some(policy) = self.policy_view(&scope.language, &scope.profile) else {
            return Some(
                "campaign language, model profile or scoring configuration is outside calibrated trust"
                    .into(),
            );
        };
        if policy.scope != scope || policy.manifest_sha256 != manifest_sha256 {
            return Some(
                "campaign manifest, model profile or scoring configuration is outside calibrated trust"
                    .into(),
            );
        }
        if let Some(reason) = held(&policy) {
            return Some(reason);
        }
        if let Some(reason) = self.held_host(engine_image, host) {
            return Some(reason);
        }
        if policy
            .hosts
            .get(engine_image)
            .is_some_and(|h| h.contains(&host))
        {
            None
        } else {
            Some(format!(
                "host {host} has no gold report for {engine_image} with CER <= {}",
                policy.max_cer
            ))
        }
    }

    /// Single-scope eligibility helper for Gold onboarding; multi-scope policies must use
    /// [`Trust::refuse_campaign`].
    pub fn refuse(&self, engine_image: &str, host_id: Option<u64>) -> Option<String> {
        if !self.policies.is_empty() {
            return Some("multi-scope trust policy requires explicit campaign scope".into());
        }
        let (Some(manifest), Some(scope)) = (self.manifest_sha256.as_deref(), self.scope.as_ref())
        else {
            return Some("no calibrated job scope".into());
        };
        self.refuse_campaign(engine_image, manifest, scope, host_id)
    }

    /// The policy for `job`'s exact `(language, profile, psm, dpi)`: a page job's by its page
    /// language, a line job's (#1621) by its line language, in a line-job scope only. A line
    /// scope trusts its own hosts, and is held only by its own hold: no page scope changes it.
    fn job_policy(&self, job: &usnm_ocr_contract::boinc::Job) -> Option<PolicyView<'_>> {
        let view = self.policy_view(job.route_language(), &job.engine.profile)?;
        (view.line_basis.is_some() == job.lines.is_some()
            && view.scope.psm == job.engine.psm
            && view.scope.dpi == job.engine.dpi)
            .then_some(view)
    }

    /// Returns the hosts trusted for `job`'s exact `(language, profile, psm, dpi)` and image.
    pub fn trusted_hosts_for_job(&self, job: &usnm_ocr_contract::boinc::Job) -> BTreeSet<u64> {
        if !immutable_image(&job.engine.image)
            || !job.engine.kind.is_tesseract()
            || self.validate().is_err()
        {
            return BTreeSet::new();
        }
        let Some(policy) = self.job_policy(job) else {
            return BTreeSet::new();
        };
        if policy.hold.is_some() {
            return BTreeSet::new();
        }
        let mut hosts = policy
            .hosts
            .get(&job.engine.image)
            .cloned()
            .unwrap_or_default();
        hosts.retain(|host| self.held_host(&job.engine.image, *host).is_none());
        hosts
    }

    /// Whether a refusal of `job` is about its host alone: the job's image, engine and exact
    /// scope are all calibrated and valid, so only the host (not yet on the gold list, or held)
    /// keeps its result from publication. Any other refusal is a fault in what was run.
    pub fn refused_for_host(&self, job: &usnm_ocr_contract::boinc::Job) -> bool {
        immutable_image(&job.engine.image)
            && job.engine.kind.is_tesseract()
            && self.validate().is_ok()
            && self.job_policy(job).is_some()
    }

    pub fn refuse_job(
        &self,
        job: &usnm_ocr_contract::boinc::Job,
        host_id: Option<u64>,
    ) -> Option<String> {
        if !immutable_image(&job.engine.image) || host_id == Some(0) {
            return Some("invalid immutable engine image or host id".into());
        }
        let Some(host) = host_id else {
            return Some("no host id for this result".into());
        };
        if self.scope.is_none() && self.policies.is_empty() {
            return Some("no calibrated job scope".into());
        }
        if let Err(err) = self.validate() {
            return Some(format!("invalid calibrated trust policy: {err}"));
        }
        if !job.engine.kind.is_tesseract() {
            return Some(
                "source language, model profile or scoring configuration is outside calibrated trust"
                    .into(),
            );
        }
        let Some(policy) = self.job_policy(job) else {
            return Some(
                "source language, model profile or scoring configuration is outside calibrated trust"
                    .into(),
            );
        };
        if let Some(reason) = held(&policy) {
            return Some(reason);
        }
        if let Some(reason) = self.held_host(&job.engine.image, host) {
            return Some(reason);
        }
        if policy
            .hosts
            .get(&job.engine.image)
            .is_some_and(|h| h.contains(&host))
        {
            None
        } else {
            // The collect worker reads this text (`waits` in crates/usnm-controller/src/trusted.rs).
            Some(format!(
                "host {host} has no gold report for {} with CER <= {} in scope {}/{}",
                job.engine.image, policy.max_cer, policy.scope.language, policy.scope.profile
            ))
        }
    }

    /// [`Trust::refuse_job`] for a native unit (#1418): the host must also be on a build whose
    /// own run of the scope's calibrated challenge is recorded in `builds`. A native digest
    /// with no passing run is refused even if the list names hosts for it.
    pub fn refuse_native_job(
        &self,
        job: &usnm_ocr_contract::boinc::Job,
        host_id: Option<u64>,
        builds: &super::BuildTrust,
    ) -> Option<String> {
        if let Some(reason) = self.refuse_job(job, host_id) {
            return Some(reason);
        }
        let Some(policy) = self.job_policy(job) else {
            return Some("no calibrated policy for this job".into());
        };
        builds.refuse(
            &job.engine.image,
            policy.manifest_sha256,
            policy.max_cer,
            true,
        )
    }

    /// Every host [`Trust::refuse_native_job`] admits, by native build digest and page
    /// language: the hosts a native page job of that language, on that build, may be submitted
    /// to. `profile_for` is the profile a page job of a language is routed to (the export's
    /// route), or None for a language no Tesseract profile reads. A language is listed only when
    /// its routed profile is a calibrated page scope at the job's PSM 3 and 300 DPI, not held,
    /// and a build only when `builds` records its passing run of that scope's challenge, so a
    /// controller choosing hosts from this never picks one submission would refuse (#1780).
    /// An invalid list admits nobody.
    pub fn native_admitted(
        &self,
        builds: &super::BuildTrust,
        profile_for: impl Fn(&str) -> Option<String>,
    ) -> BTreeMap<String, BTreeMap<String, BTreeSet<u64>>> {
        let mut admitted: BTreeMap<String, BTreeMap<String, BTreeSet<u64>>> = BTreeMap::new();
        let Ok(policies) = self.effective_policies() else {
            return admitted;
        };
        for policy in policies {
            let scope = &policy.scope;
            if policy.line_basis.is_some()
                || policy.hold.is_some()
                || scope.psm != 3
                || scope.dpi != 300
                || profile_for(&scope.language).as_deref() != Some(scope.profile.as_str())
            {
                continue;
            }
            for (image, hosts) in &policy.hosts {
                if !immutable_image(image)
                    || builds
                        .refuse(image, &policy.manifest_sha256, policy.max_cer, true)
                        .is_some()
                {
                    continue;
                }
                let hosts: BTreeSet<u64> = hosts
                    .iter()
                    .copied()
                    .filter(|host| *host > 0 && self.held_host(image, *host).is_none())
                    .collect();
                if !hosts.is_empty() {
                    admitted
                        .entry(image.clone())
                        .or_default()
                        .insert(scope.language.clone(), hosts);
                }
            }
        }
        admitted
    }

    /// Why `job`'s exact `(language, profile, psm, dpi)` scope is held from publication (#835),
    /// if it is: its result is kept and never published, whatever host returned it.
    ///
    /// [`Trust::load`] already refuses an invalid list, so `collect --trust` fails before it gets
    /// here. The check below only guards a list built in code: an invalid one holds nothing, and
    /// [`Trust::refuse_job`] then refuses every job with the validation error, so none is
    /// published.
    pub fn scope_hold(&self, job: &usnm_ocr_contract::boinc::Job) -> Option<String> {
        if !immutable_image(&job.engine.image)
            || !job.engine.kind.is_tesseract()
            || self.validate().is_err()
        {
            return None;
        }
        let policy = self.job_policy(job)?;
        held(&policy)
    }
}

fn held(policy: &PolicyView<'_>) -> Option<String> {
    policy.hold.map(|hold| {
        format!(
            "scope {}/{} is held from publication: {hold}",
            policy.scope.language, policy.scope.profile
        )
    })
}

pub(super) fn immutable_image(image: &str) -> bool {
    image
        .strip_prefix("sha256:")
        .is_some_and(usnm_ocr_contract::boinc::is_sha256)
}

pub fn quarantine_dir(root: &Path, id: &str) -> PathBuf {
    root.join("quarantine").join(id)
}

/// What [`collect`] did with a job's result.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Collected {
    /// [`crate::collect`] ran: the result is published (or, with no result, the job failed).
    Published,
    /// The job's scope is held from publication (#835), for this reason: the result is kept in
    /// `<root>/quarantine/<job>/`, the record is marked `held`, and nothing is published.
    Held(String),
}

/// `usnm-boinc collect` with the trust check in front of [`crate::collect`].
///
/// A result whose host the policy doesn't trust is kept the same way as a held scope's: the
/// record is marked `held` and this succeeds, as the hold is policy, not a fault for the feed
/// to stop on. Only a result that is incomplete, or has no host id, is held back with a failure,
/// leaving the record as it was.
pub async fn collect(
    root: &Path,
    spool: &Path,
    id: &str,
    trust: &Trust,
    host_id: Option<u64>,
    curated: &dyn ObjectStore,
    out: &dyn ObjectStore,
) -> anyhow::Result<Collected> {
    collect_with(
        root,
        spool,
        id,
        (trust, host_id),
        curated,
        out,
        &crate::CollectLedger::default(),
        &mut crate::CollectTiming::default(),
    )
    .await
}

/// [`collect`] with the ledger its process shares and the job's timing.
#[allow(clippy::too_many_arguments)]
pub(crate) async fn collect_with(
    root: &Path,
    spool: &Path,
    id: &str,
    (trust, host_id): (&Trust, Option<u64>),
    curated: &dyn ObjectStore,
    out: &dyn ObjectStore,
    ledgers: &crate::CollectLedger,
    timing: &mut crate::CollectTiming,
) -> anyhow::Result<Collected> {
    let record = load(root, id)?;
    let wu = record.job.workunit();
    // A terminal failure has no canonical result (so no host id): let collect mark it failed.
    let terminal = spool.join(format!("{wu}_error")).exists()
        || spool.join(format!("{wu}_no_output_files")).exists();
    if record.stage != Stage::Published && !terminal {
        if let Some(reason) = trust.scope_hold(&record.job) {
            let _lock = Lock::take(root)?;
            let mut record = load(root, id)?;
            // Marked held, the job is settled and not collected again: so the result must be
            // the complete one publication would check, and is kept before the mark is saved.
            let file = |logical: &str| spool.join(format!("{wu}__file_{logical}"));
            let checked = crate::checked_result(
                root,
                &record,
                &file("result.json"),
                &file("text.txt"),
                &file("layout.xml"),
            )
            .context("a held scope's result is kept only when it is complete and the job's own")?;
            let q = quarantine_dir(root, id);
            std::fs::create_dir_all(&q)?;
            for (logical, bytes) in [
                ("result.json", &checked.result_bytes),
                ("text.txt", &checked.text),
                ("layout.xml", &checked.alto),
            ] {
                atomic(&q.join(logical), bytes)?;
            }
            write_reason(&q, id, &record.job, host_id, &reason)?;
            if record.held.as_deref() != Some(reason.as_str()) {
                record.held = Some(reason.clone());
                save(root, &record)?;
            }
            return Ok(Collected::Held(reason));
        }
        if let Some(reason) = trust.refuse_job(&record.job, host_id) {
            // A host the policy doesn't trust (yet) is policy, not a fault: when the result is
            // complete and the job's own, it is kept and the record marked held, like a held
            // scope's, so later ticks don't collect it again and the feed goes on. It is
            // collected again once the host passes gold (a collect doesn't look at `held`): by
            // the collect worker of `usnm-controller`, or else by hand.
            // Without a (nonzero) host id, or with an incomplete result, nothing is settled: it fails.
            if host_id.is_some_and(|host| host != 0) && trust.refused_for_host(&record.job) {
                let _lock = Lock::take(root)?;
                let mut record = load(root, id)?;
                let file = |logical: &str| spool.join(format!("{wu}__file_{logical}"));
                if let Ok(checked) = crate::checked_result(
                    root,
                    &record,
                    &file("result.json"),
                    &file("text.txt"),
                    &file("layout.xml"),
                ) {
                    let q = quarantine_dir(root, id);
                    std::fs::create_dir_all(&q)?;
                    for (logical, bytes) in [
                        ("result.json", &checked.result_bytes),
                        ("text.txt", &checked.text),
                        ("layout.xml", &checked.alto),
                    ] {
                        atomic(&q.join(logical), bytes)?;
                    }
                    write_reason(&q, id, &record.job, host_id, &reason)?;
                    if record.held.as_deref() != Some(reason.as_str()) {
                        record.held = Some(reason.clone());
                        save(root, &record)?;
                    }
                    return Ok(Collected::Held(reason));
                }
            }
            let q = quarantine_dir(root, id);
            std::fs::create_dir_all(&q)?;
            for logical in ["result.json", "text.txt", "layout.xml"] {
                let f = spool.join(format!("{wu}__file_{logical}"));
                if f.is_file() {
                    std::fs::copy(&f, q.join(logical))?;
                }
            }
            write_reason(&q, id, &record.job, host_id, &reason)?;
            bail!("held back, not published: {reason}");
        }
    }
    crate::set_origin(root, id, host_id, None)?;
    crate::collect_with(root, spool, id, curated, out, ledgers, timing).await?;
    Ok(Collected::Published)
}

/// Writes why a result was held back, beside its files in `<root>/quarantine/<job>/`.
fn write_reason(
    q: &Path,
    id: &str,
    job: &usnm_ocr_contract::boinc::Job,
    host_id: Option<u64>,
    reason: &str,
) -> anyhow::Result<()> {
    atomic(
        &q.join("reason.json"),
        &serde_json::to_vec_pretty(&serde_json::json!({
            "at": chrono::Utc::now().to_rfc3339(),
            "engine_image": job.engine.image,
            "host_id": host_id,
            "job": id,
            "reason": reason,
            "workunit": job.workunit(),
        }))?,
    )
}
