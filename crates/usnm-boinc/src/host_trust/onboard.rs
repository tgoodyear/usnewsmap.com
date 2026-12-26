//! Host onboarding: one gold unit outstanding per untrusted host and campaign.
use super::{
    attempt_root, campaign_roots, capability, query, submitted_attempts, Config, MAX_ATTEMPTS,
};
use crate::{atomic, gold, read, trust::Trust, Lock};
use anyhow::{ensure, Context};
use serde::Serialize;
use std::collections::{BTreeMap, BTreeSet};
use std::path::{Path, PathBuf};
use usnm_ocr_contract::boinc;

/// One BOINC result of a failed gold attempt, kept with the attempt as its diagnostics.
#[derive(Debug, PartialEq, Serialize)]
struct FailedResult {
    result: u64,
    outcome: i64,
    client_state: i64,
    exit_status: i64,
    /// The client's uploaded stderr (BOINC `result.stderr_out`), first 64 KiB.
    stderr: String,
}

#[derive(Debug, PartialEq)]
enum GoldStatus {
    /// The workunit row is gone (purged) or never reached the database; leave it alone.
    Unknown,
    Pending,
    Succeeded,
    Failed(Vec<FailedResult>),
}

const SERVER_STATE_OVER: i64 = 5;
const OUTCOME_SUCCESS: i64 = 1;

fn decode_hex(text: &str) -> anyhow::Result<Vec<u8>> {
    ensure!(
        text.is_ascii() && text.len().is_multiple_of(2),
        "invalid hex"
    );
    (0..text.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&text[i..i + 2], 16).context("invalid hex"))
        .collect()
}

/// Rows of `id, server_state, outcome, client_state, exit_status, HEX(stderr)` from a
/// `workunit LEFT JOIN result` query: no rows means no workunit; a NULL id means no result yet.
fn gold_status(text: &str) -> anyhow::Result<GoldStatus> {
    let mut failed = Vec::new();
    let mut any = false;
    let mut pending = false;
    let mut succeeded = false;
    for line in text.lines() {
        any = true;
        let f: Vec<&str> = line.split('\t').collect();
        ensure!(f.len() == 6, "invalid gold status row");
        if f[0] == "NULL" {
            pending = true;
            continue;
        }
        let n = |s: &str| s.parse::<i64>().context("invalid gold status field");
        let (server_state, outcome) = (n(f[1])?, n(f[2])?);
        if server_state != SERVER_STATE_OVER {
            pending = true;
        } else if outcome == OUTCOME_SUCCESS {
            succeeded = true;
        } else {
            let stderr = if f[5] == "NULL" {
                Vec::new()
            } else {
                decode_hex(f[5])?
            };
            failed.push(FailedResult {
                result: f[0].parse().context("invalid result id")?,
                outcome,
                client_state: n(f[3])?,
                exit_status: n(f[4])?,
                stderr: String::from_utf8_lossy(&stderr).into_owned(),
            });
        }
    }
    Ok(match (any, pending, succeeded) {
        (false, ..) => GoldStatus::Unknown,
        (_, true, _) => GoldStatus::Pending,
        (_, _, true) => GoldStatus::Succeeded,
        _ => GoldStatus::Failed(failed),
    })
}

async fn query_gold_status(c: &Config, workunit: &str) -> anyhow::Result<GoldStatus> {
    checked_workunit(workunit)?;
    let status = gold_status(&query(c, &format!(
        "SELECT r.id, r.server_state, r.outcome, r.client_state, r.exit_status, HEX(LEFT(r.stderr_out, 65536)) \
         FROM workunit w LEFT JOIN result r ON r.workunitid=w.id WHERE w.name='{workunit}' ORDER BY r.id"
    )).await?)?;
    // A cancelled workunit that no client holds is over, whatever its results show: one with
    // no result rows at all (a targeted unit the scheduler never sent) would otherwise stay
    // pending for good and block the host's next attempt.
    if status == GoldStatus::Pending
        && workunit_cancelled(c, workunit).await?
        && count_results(c, workunit, SERVER_STATE_IN_PROGRESS, None).await? == 0
    {
        return Ok(GoldStatus::Failed(Vec::new()));
    }
    Ok(status)
}

async fn workunit_cancelled(c: &Config, workunit: &str) -> anyhow::Result<bool> {
    Ok(count(
        c,
        &format!(
            "SELECT COALESCE(MAX(w.error_mask & {WU_ERROR_CANCELLED}), 0) FROM workunit w \
             WHERE w.name='{workunit}'"
        ),
    )
    .await?
        != 0)
}

/// Where this host's next gold unit goes, or None while its latest attempt is pending,
/// succeeded or unknown. A failed attempt never parks the host: its BOINC diagnostics are
/// written to `failure.json` (on `--execute`) and the following attempt is planned.
async fn next_attempt(
    c: &Config,
    host_root: &Path,
    execute: bool,
) -> anyhow::Result<Option<PathBuf>> {
    let mut attempt = 0;
    while attempt_root(host_root, attempt + 1)
        .join("units/0000")
        .is_dir()
    {
        attempt += 1;
        ensure!(attempt < MAX_ATTEMPTS, "too many gold attempts");
    }
    let root = attempt_root(host_root, attempt);
    let unit = gold::submit::units_dir(&root).join("0000");
    // Not yet submitted, or uncertain: gold submission's own journal decides (and refuses).
    if !unit.join("submitted").is_file() {
        return Ok(Some(root));
    }
    let job: gold::job::Job =
        serde_json::from_slice(&read(&unit.join(gold::job::JOB_FILE), gold::job::MAX_JSON)?)?;
    let workunit = job.workunit();
    match query_gold_status(c, &workunit).await? {
        GoldStatus::Failed(results) => {
            if execute {
                let failure = serde_json::json!({ "workunit": workunit, "results": results });
                atomic(
                    &root.join("failure.json"),
                    &serde_json::to_vec_pretty(&failure)?,
                )?;
                eprintln!(
                    "gold attempt {attempt} ({workunit}) failed; diagnostics in {}; issuing another",
                    root.join("failure.json").display()
                );
            }
            Ok(Some(attempt_root(host_root, attempt + 1)))
        }
        GoldStatus::Unknown => {
            eprintln!("{workunit} is not in the database; not reissuing");
            Ok(None)
        }
        GoldStatus::Pending | GoldStatus::Succeeded => Ok(None),
    }
}

async fn legacy_blocks_attempt(
    c: &Config,
    legacy_host_root: &Path,
    active_host_root: &Path,
    execute: bool,
) -> anyhow::Result<bool> {
    if legacy_host_root == active_host_root || std::fs::symlink_metadata(legacy_host_root).is_err()
    {
        return Ok(false);
    }
    let mut attempt = 0;
    while attempt_root(legacy_host_root, attempt + 1)
        .join("units/0000")
        .is_dir()
    {
        attempt += 1;
        ensure!(attempt < MAX_ATTEMPTS, "too many gold attempts");
    }
    let root = attempt_root(legacy_host_root, attempt);
    let unit = gold::submit::units_dir(&root).join("0000");
    if !unit.join("submitted").is_file() {
        ensure!(
            std::fs::symlink_metadata(unit.join("submitting")).is_err(),
            "uncertain gold submission in {}; reconcile native campaign markers",
            unit.display()
        );
        return Ok(false);
    }
    if std::fs::symlink_metadata(active_host_root).is_ok() {
        return Ok(false);
    }
    let job: gold::job::Job =
        serde_json::from_slice(&read(&unit.join(gold::job::JOB_FILE), gold::job::MAX_JSON)?)?;
    let workunit = job.workunit();
    match query_gold_status(c, &workunit).await? {
        GoldStatus::Failed(results) => {
            if execute {
                let failure = serde_json::json!({ "workunit": workunit, "results": results });
                atomic(
                    &root.join("failure.json"),
                    &serde_json::to_vec_pretty(&failure)?,
                )?;
                eprintln!(
                    "legacy gold attempt {attempt} ({workunit}) failed; diagnostics in {}; issuing another",
                    root.join("failure.json").display()
                );
            }
            Ok(false)
        }
        GoldStatus::Unknown => {
            eprintln!("{workunit} is not in the database; not reissuing");
            Ok(true)
        }
        GoldStatus::Pending | GoldStatus::Succeeded => Ok(true),
    }
}

/// BOINC's `RESULT_SERVER_STATE_UNSENT`: the result is waiting for a client.
const SERVER_STATE_UNSENT: i64 = 2;
/// BOINC's `RESULT_SERVER_STATE_IN_PROGRESS`: the result has gone to a client.
const SERVER_STATE_IN_PROGRESS: i64 = 4;
/// BOINC's `RESULT_OUTCOME_DIDNT_NEED`: how `cancel_jobs` closes an unsent result.
const OUTCOME_DIDNT_NEED: i64 = 5;
/// BOINC's `WU_ERROR_CANCELLED` bit of `workunit.error_mask`, which `cancel_jobs` sets; gold
/// collection reads the same bit (`gold::collect::cancelled_workunits`).
const WU_ERROR_CANCELLED: i64 = gold::collect::BOINC_WU_ERROR_CANCELLED;
/// `assignment.target_type` of an assignment to one host.
const TARGET_HOST: i64 = 1;

async fn count(c: &Config, sql: &str) -> anyhow::Result<i64> {
    query(c, sql)
        .await?
        .trim()
        .parse()
        .context("invalid count from the database")
}

fn checked_workunit(workunit: &str) -> anyhow::Result<()> {
    ensure!(
        workunit
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b == b'_'),
        "invalid workunit"
    );
    Ok(())
}

/// Assignment rows that target `host` with `workunit`.
async fn host_assignments(c: &Config, workunit: &str, host: u64) -> anyhow::Result<i64> {
    checked_workunit(workunit)?;
    count(
        c,
        &format!(
            "SELECT COUNT(*) FROM assignment a JOIN workunit w ON w.id=a.workunitid \
         WHERE w.name='{workunit}' AND a.target_type={TARGET_HOST} AND a.target_id={host}"
        ),
    )
    .await
}

async fn delete_host_assignments(c: &Config, workunit: &str, host: u64) -> anyhow::Result<()> {
    checked_workunit(workunit)?;
    query(
        c,
        &format!(
            "DELETE a FROM assignment a JOIN workunit w ON w.id=a.workunitid \
         WHERE w.name='{workunit}' AND a.target_type={TARGET_HOST} AND a.target_id={host}"
        ),
    )
    .await?;
    Ok(())
}

/// Results of `workunit` with this server state, and (with `outcome`) this outcome.
async fn count_results(
    c: &Config,
    workunit: &str,
    server_state: i64,
    outcome: Option<i64>,
) -> anyhow::Result<i64> {
    checked_workunit(workunit)?;
    let outcome = outcome.map_or(String::new(), |o| format!(" AND r.outcome={o}"));
    count(
        c,
        &format!(
            "SELECT COUNT(*) FROM result r JOIN workunit w ON w.id=r.workunitid \
             WHERE w.name='{workunit}' AND r.server_state={server_state}{outcome}"
        ),
    )
    .await
}

/// What `cancel_jobs --name` does, as one transaction that never revokes work a client has or
/// cancels a unit that has succeeded. It locks the workunit's results, so the scheduler can't
/// flip one while it runs (it would wait, then find it no longer unsent), marks the workunit
/// cancelled only if no result is in progress or successful, and then turns its unsent results
/// into over and not needed. Returns false, with nothing changed, when a result is in progress
/// or successful: that unit is the client's, or finished. `cancel_jobs` takes no such
/// condition, so it isn't run here.
///
/// The scheduler's targeted path can still create and send a result of its own, between its
/// check and the insert, as this commits. That needs the host to have regained a runtime
/// within the same moment, after its row said it had none. The caller looks again afterwards.
async fn cancel_workunit(c: &Config, workunit: &str) -> anyhow::Result<bool> {
    cancelled(&query(c, &cancel_sql(workunit, false, None)?).await?)
}

/// The transaction of `cancel_workunit`. With `held` it also takes a unit a client holds; one
/// that has succeeded it never takes. With `version`, as a recall has, it takes only a unit that
/// is still open, and pinned to that app version or unpinned and held by no client with another.
pub(crate) fn cancel_sql(
    workunit: &str,
    held: bool,
    version: Option<u32>,
) -> anyhow::Result<String> {
    checked_workunit(workunit)?;
    let of_version = version.map_or(String::new(), |v| {
        format!(
            " AND w.error_mask=0 AND w.canonical_resultid=0 AND w.assimilate_state=0 \
             AND (w.app_version_num={v} OR (w.app_version_num=0 AND NOT EXISTS \
             (SELECT 1 FROM result h LEFT JOIN app_version v ON v.id=h.app_version_id \
              WHERE h.workunitid=w.id AND h.server_state={SERVER_STATE_IN_PROGRESS} \
              AND (v.version_num IS NULL OR v.version_num<>{v}))))"
        )
    });
    let in_progress = if held {
        String::new()
    } else {
        format!("q.server_state={SERVER_STATE_IN_PROGRESS} OR ")
    };
    Ok(format!(
        "START TRANSACTION; \
         SELECT r.id FROM result r JOIN workunit w ON w.id=r.workunitid \
           WHERE w.name='{workunit}' FOR UPDATE; \
         UPDATE workunit w SET w.error_mask=w.error_mask|{WU_ERROR_CANCELLED}, \
           w.transition_time=UNIX_TIMESTAMP() WHERE w.name='{workunit}' AND NOT EXISTS \
           (SELECT 1 FROM result q WHERE q.workunitid=w.id AND ({in_progress}\
            (q.server_state={SERVER_STATE_OVER} AND q.outcome={OUTCOME_SUCCESS}))){of_version}; \
         SELECT ROW_COUNT(); \
         UPDATE result r JOIN workunit w ON w.id=r.workunitid \
           SET r.server_state={SERVER_STATE_OVER}, r.outcome={OUTCOME_DIDNT_NEED} \
           WHERE w.name='{workunit}' AND r.server_state={SERVER_STATE_UNSENT} \
           AND w.error_mask&{WU_ERROR_CANCELLED}<>0; \
         COMMIT"
    ))
}

/// Whether a [`cancel_sql`] transaction that printed `out` cancelled its workunit.
pub(crate) fn cancelled(out: &str) -> anyhow::Result<bool> {
    // The last line printed is the workunit update's row count.
    let changed: i64 = out
        .lines()
        .last()
        .context("the cancel printed no row count")?
        .trim()
        .parse()
        .context("invalid row count from the database")?;
    Ok(changed > 0)
}

/// A targeted unit for a host no version of the app can reach never leaves the server: the
/// scheduler logs "App version for assigned WU not found" for its assignment on every request,
/// and the unit holds a place under the safety cap until its deadline (#1418). So when a host
/// is newly skipped for that, this campaign's outstanding unit for it is cancelled and its
/// assignment row deleted. Both belong to this campaign's own attempts, found under its
/// onboarding roots, never to another campaign's units for the host.
///
/// A unit is only retired while none of its results is in progress: one a client holds is left
/// to finish. The workunit is cancelled before the assignment goes, since an unassigned unit
/// would be open to any host. A cancelled unit whose assignment row is still there (the delete
/// failed last time) only has the row deleted. Returns the workunits retired.
async fn retire_unreachable(
    c: &Config,
    roots: &[&Path],
    hosts: &[u64],
    execute: bool,
) -> anyhow::Result<Vec<String>> {
    let mut retired = Vec::new();
    for &host in hosts {
        for root in roots {
            for attempt in submitted_attempts(&root.join(host.to_string()))? {
                let unit = gold::submit::units_dir(&attempt).join("0000");
                let job: gold::job::Job = serde_json::from_slice(&read(
                    &unit.join(gold::job::JOB_FILE),
                    gold::job::MAX_JSON,
                )?)?;
                let workunit = job.workunit();
                if job.assignment.as_ref().map(|a| a.host_id) != Some(host) {
                    eprintln!("{workunit} is not assigned to host {host}; leaving it");
                    continue;
                }
                if retire_unit(c, &workunit, host, execute).await? {
                    retired.push(workunit);
                }
            }
        }
    }
    Ok(retired)
}

async fn retire_unit(c: &Config, workunit: &str, host: u64, execute: bool) -> anyhow::Result<bool> {
    match query_gold_status(c, workunit).await? {
        GoldStatus::Pending => {
            // A unit that has a result in progress, or a success beside a replacement still
            // unsent, is a client's work: left alone.
            if count_results(c, workunit, SERVER_STATE_IN_PROGRESS, None).await? > 0 {
                eprintln!("{workunit} is in progress on host {host}; leaving it");
                return Ok(false);
            }
            if count_results(c, workunit, SERVER_STATE_OVER, Some(OUTCOME_SUCCESS)).await? > 0 {
                eprintln!("{workunit} has a successful result from host {host}; leaving it");
                return Ok(false);
            }
            if !execute {
                eprintln!("would cancel {workunit} and delete its assignment to host {host}");
                return Ok(true);
            }
            // The unit first: with the assignment gone and the unit live, any host could get it.
            if !cancel_workunit(c, workunit).await? {
                eprintln!("{workunit} was sent to host {host} as it was cancelled; leaving it");
                return Ok(false);
            }
            delete_host_assignments(c, workunit, host).await?;
            eprintln!("cancelled {workunit} and deleted its assignment to host {host}");
            // A result the scheduler's targeted path created as the cancel committed is in
            // progress now. Its client drops the cancelled unit, and the host's next onboarding
            // pass issues another, as for any failed attempt: said, not hidden.
            if count_results(c, workunit, SERVER_STATE_IN_PROGRESS, None).await? > 0 {
                eprintln!(
                    "warning: {workunit} was sent to host {host} as it was cancelled; \
                     the host will drop it and be issued another unit"
                );
            }
            Ok(true)
        }
        // Cancelled earlier, its assignment row left behind.
        GoldStatus::Failed(_) => {
            if !workunit_cancelled(c, workunit).await?
                || host_assignments(c, workunit, host).await? == 0
            {
                return Ok(false);
            }
            if execute {
                delete_host_assignments(c, workunit, host).await?;
                eprintln!("deleted the assignment of cancelled {workunit} to host {host}");
            } else {
                eprintln!("would delete the assignment of cancelled {workunit} to host {host}");
            }
            Ok(true)
        }
        GoldStatus::Unknown | GoldStatus::Succeeded => Ok(false),
    }
}

/// Whether this campaign may reach `host`: every host, unless it's a native campaign, which
/// reaches its named hosts, or with `native_auto` the hosts BOINC saw lately (`active`; none
/// when it isn't known).
fn in_campaign(c: &Config, active: Option<&BTreeSet<u64>>, host: &u64) -> bool {
    if c.native_auto {
        return active.is_some_and(|hosts| hosts.contains(host));
    }
    c.native_hosts.is_empty() || c.native_hosts.contains(host)
}

/// Hosts that asked BOINC for work in the last day, as the controller's inventory counts them.
async fn active_hosts(c: &Config) -> anyhow::Result<BTreeSet<u64>> {
    super::hosts(
        &query(
            c,
            "SELECT id FROM host WHERE id>0 AND rpc_time > UNIX_TIMESTAMP() - 86400 \
             ORDER BY id LIMIT 100001",
        )
        .await?,
    )
}

/// The most outstanding native gold units one drift scan reads (#1780), one row past it.
const MAX_OUTSTANDING_NATIVE_GOLD: usize = 10_000;

/// Each host's outstanding `usnm_gold_native` workunits: assigned to it, and not yet
/// assimilated, or cancelled with the assignment row still there. One bounded read, so a drift
/// scan costs what is outstanding, not the campaigns' history.
async fn outstanding_native_gold(c: &Config) -> anyhow::Result<BTreeMap<u64, BTreeSet<String>>> {
    parse_outstanding(
        &query(
            c,
            &format!(
                "SELECT a.target_id, w.name FROM workunit w JOIN app ap ON ap.id=w.appid \
                 JOIN assignment a ON a.workunitid=w.id AND a.target_type={TARGET_HOST} \
                 WHERE ap.name='{}' AND (w.assimilate_state<>2 OR w.error_mask&{WU_ERROR_CANCELLED}<>0) \
                 ORDER BY a.target_id, w.name LIMIT {}",
                gold::submit::NATIVE_APP,
                MAX_OUTSTANDING_NATIVE_GOLD + 1
            ),
        )
        .await?,
    )
}

/// Rows of `host, workunit name` as host -> its workunits. Refuses more than
/// MAX_OUTSTANDING_NATIVE_GOLD rows or anything malformed.
fn parse_outstanding(text: &str) -> anyhow::Result<BTreeMap<u64, BTreeSet<String>>> {
    let mut out: BTreeMap<u64, BTreeSet<String>> = BTreeMap::new();
    for (n, line) in text.lines().filter(|l| !l.trim().is_empty()).enumerate() {
        ensure!(
            n < MAX_OUTSTANDING_NATIVE_GOLD,
            "more than {MAX_OUTSTANDING_NATIVE_GOLD} outstanding native gold units"
        );
        let (host, name) = line
            .trim_end()
            .split_once('\t')
            .context("invalid outstanding gold row")?;
        let host: u64 = host.parse().context("invalid outstanding gold host")?;
        ensure!(host > 0, "invalid outstanding gold host");
        checked_workunit(name)?;
        out.entry(host).or_default().insert(name.to_owned());
    }
    Ok(out)
}

/// The onboarding campaign roots other than `current`, in name order: every directory under
/// `<root>/onboard/` named by a campaign hash.
fn other_campaign_roots(c: &Config, current: &[&Path]) -> anyhow::Result<Vec<PathBuf>> {
    let onboard = c.root.join("onboard");
    let mut roots = Vec::new();
    if std::fs::symlink_metadata(&onboard).is_err() {
        return Ok(roots);
    }
    for entry in std::fs::read_dir(&onboard)? {
        let entry = entry?;
        let path = entry.path();
        if !entry.file_type()?.is_dir()
            || current.contains(&path.as_path())
            || !entry.file_name().to_str().is_some_and(boinc::is_sha256)
        {
            continue;
        }
        roots.push(path);
        ensure!(
            roots.len() <= 10_000,
            "onboarding campaigns exceed safety bound"
        );
    }
    roots.sort();
    Ok(roots)
}

/// The hosts an every-host campaign's drift scan looks at, in id order: the untrusted ones this
/// pass may challenge, and the ones already trusted for the build, which get no new challenge but
/// can still hold a superseded build's unit (#2080).
fn drift_hosts(able: &[capability::Host], trusted: &[capability::Host]) -> Vec<capability::Host> {
    let mut hosts: Vec<_> = able.iter().chain(trusted).cloned().collect();
    hosts.sort_by_key(|h| h.id);
    hosts.dedup_by_key(|h| h.id);
    hosts
}

/// Version drift (#1780): a host's outstanding `usnm_gold_native` unit from another campaign,
/// for a build no live version of the app packages for that host any more, is one the gold hook
/// refuses on every request ("Gold job image differs from registered native build") and that
/// holds a place under the safety cap until its deadline. It is retired as an unreachable unit
/// is ([`retire_unit`]: cancelled unless a client holds it or it succeeded, then unassigned),
/// and this pass issues the host a unit for the current build in its place. A unit of a build
/// some live version still packages for the host is another campaign's, and is left alone, as
/// are container gold units. Returns the workunits retired.
async fn retire_superseded(
    c: &Config,
    current: &[&Path],
    hosts: &[capability::Host],
    execute: bool,
) -> anyhow::Result<Vec<String>> {
    let mut retired = Vec::new();
    if hosts.is_empty() {
        return Ok(retired);
    }
    let outstanding = outstanding_native_gold(c).await?;
    let hosts: Vec<_> = hosts
        .iter()
        .filter(|h| outstanding.contains_key(&h.id))
        .collect();
    if hosts.is_empty() {
        return Ok(retired);
    }
    let roots = other_campaign_roots(c, current)?;
    let mut packaged: BTreeMap<(String, String), capability::Requirements> = BTreeMap::new();
    for host in hosts {
        let units = &outstanding[&host.id];
        for root in &roots {
            for attempt in submitted_attempts(&root.join(host.id.to_string()))? {
                let unit = gold::submit::units_dir(&attempt).join("0000");
                let job: gold::job::Job = serde_json::from_slice(&read(
                    &unit.join(gold::job::JOB_FILE),
                    gold::job::MAX_JSON,
                )?)?;
                if job.engine.image == c.engine.image
                    || job.assignment.as_ref().map(|a| a.host_id) != Some(host.id)
                {
                    continue;
                }
                // Only units the database has outstanding for this host, as usnm_gold_native:
                // a finished, purged or container unit is no drift.
                let workunit = job.workunit();
                if !units.contains(&workunit) {
                    continue;
                }
                let key = (job.engine.image.clone(), job.engine.base.clone());
                if !packaged.contains_key(&key) {
                    let requirements =
                        capability::requirements_for(c, gold::submit::NATIVE_APP, &job.engine)
                            .await?;
                    packaged.insert(key.clone(), requirements);
                }
                if packaged[&key].can_run(host) {
                    continue;
                }
                if retire_unit(c, &workunit, host.id, execute).await? {
                    eprintln!(
                        "{workunit} is for superseded build {} on host {}; a unit for {} replaces it",
                        job.engine.image, host.id, c.engine.image
                    );
                    retired.push(workunit);
                }
            }
        }
    }
    Ok(retired)
}

/// Discover hosts centrally, skip hosts already trusted for this prepared campaign's exact
/// `(language, profile, psm, dpi)`, `manifest_sha256`, and immutable worker image, and keep one
/// gold unit outstanding per untrusted host and campaign: a host whose attempt failed gets a new
/// one. Native gold submission journals handle uncertain dispatch.
pub async fn onboard(c: &Config, execute: bool) -> anyhow::Result<Vec<u64>> {
    c.validate()?;
    let scope = c
        .scope
        .as_ref()
        .context("prepared campaign scope is required for onboarding")?;
    let trust = Trust::load_or_none_trusted(&c.trust)?;
    let prepared = gold::prepare::read(&c.prepared)?;
    gold::submit::job(&prepared, &c.engine, 0)?;
    super::refuse_native_campaign(c, &trust, scope, crate::trust::BuildTrust::embedded()?)?;
    let app = if c.native() {
        gold::submit::NATIVE_APP
    } else {
        gold::submit::APP
    };
    let inventory = capability::inventory(c).await?;
    let active = if c.native_auto {
        Some(active_hosts(c).await?)
    } else {
        None
    };
    let trusted_hosts =
        trust.campaign_trusted_hosts(&c.engine.image, &prepared.manifest_sha256, scope);
    let (campaign_root, legacy_root) = campaign_roots(c, &prepared, scope)?;
    // Hosts trusted for this build get no new challenge, but an every-host campaign still
    // retires their superseded-build units, which would otherwise hold cap space (#2080).
    let (trusted_in_campaign, mut pending): (Vec<_>, Vec<_>) = inventory
        .into_iter()
        .filter(|h| in_campaign(c, active.as_ref(), &h.id))
        .partition(|h| trusted_hosts.is_some_and(|hosts| hosts.contains(&h.id)));
    let mut roots = vec![campaign_root.as_path()];
    if legacy_root != campaign_root {
        roots.push(&legacy_root);
    }
    if !pending.is_empty() {
        // A unit for a host that no version can reach waits out its deadline and holds a place
        // under the safety cap (#1418).
        let requirements = capability::requirements(c, app).await?;
        let (able, unable): (Vec<_>, Vec<_>) =
            pending.into_iter().partition(|h| requirements.can_run(h));
        if !unable.is_empty() {
            let mut ids: Vec<_> = unable.iter().take(20).map(|h| h.id.to_string()).collect();
            if unable.len() > ids.len() {
                ids.push("...".into());
            }
            eprintln!(
                "skipping {} host(s) no {app} version can run on: {}",
                unable.len(),
                ids.join(", ")
            );
        }
        pending = able;
        let skipped: Vec<u64> = unable.iter().map(|h| h.id).collect();
        retire_unreachable(c, &roots, &skipped, execute).await?;
    }
    if c.native_auto {
        retire_superseded(
            c,
            &roots,
            &drift_hosts(&pending, &trusted_in_campaign),
            execute,
        )
        .await?;
    }
    if c.max_hosts == 0 {
        // A cleanup-only pass (#1780): the controller's gold cap is full, so nothing is issued.
        return Ok(Vec::new());
    }
    let pending: Vec<u64> = pending.into_iter().map(|h| h.id).collect();
    // Hosts are visited in id order and the pass stops at max_hosts, so hosts with an
    // outstanding unit never starve newly discovered ones.
    let mut plans = Vec::new();
    for host in pending {
        let host_str = host.to_string();
        let active_host_root = campaign_root.join(&host_str);
        if legacy_blocks_attempt(c, &legacy_root.join(&host_str), &active_host_root, execute)
            .await?
        {
            continue;
        }
        if let Some(root) = next_attempt(c, &active_host_root, execute).await? {
            plans.push((host, root));
            if plans.len() == c.max_hosts {
                break;
            }
        }
    }
    if !execute {
        return Ok(plans.into_iter().map(|(host, _)| host).collect());
    }
    let _lock = Lock::take(&c.root)?;
    let shared = campaign_root.join("shared");
    if !plans.is_empty() {
        for name in [gold::prepare::PREPARED, gold::prepare::BUNDLE_COPY] {
            let limit = if name == gold::prepare::PREPARED {
                16 << 20
            } else {
                gold::job::MAX_BUNDLE as usize
            };
            let bytes = read(&c.prepared.join(name), limit)?;
            let dest = shared.join(name);
            if dest.exists() {
                ensure!(
                    read(&dest, limit)? == bytes,
                    "shared campaign input changed"
                );
            } else {
                atomic(&dest, &bytes)?;
            }
        }
        for original in &prepared.remotes {
            ensure!(
                gold::job::remote_name_ok(&original.name),
                "invalid prepared original name"
            );
            let source = c.prepared.join("cache").join(&original.name);
            let bytes = read(&source, gold::job::MAX_REMOTE as usize)?;
            use md5::Digest as _;
            let md5: String = md5::Md5::digest(&bytes)
                .iter()
                .map(|b| format!("{b:02x}"))
                .collect();
            ensure!(
                bytes.len() as u64 == original.bytes
                    && boinc::sha256(&bytes) == original.sha256
                    && md5 == original.md5,
                "prepared original differs from its checksums"
            );
            let dest = shared.join("cache").join(&original.name);
            if dest.exists() {
                ensure!(
                    read(&dest, gold::job::MAX_REMOTE as usize)? == bytes,
                    "shared campaign original changed"
                );
            } else {
                atomic(&dest, &bytes)?;
            }
        }
    }
    let mut issued = Vec::new();
    for (host, root) in plans {
        for name in [gold::prepare::PREPARED, gold::prepare::BUNDLE_COPY] {
            let source = shared.join(name);
            let limit = if name == gold::prepare::PREPARED {
                16 << 20
            } else {
                gold::job::MAX_BUNDLE as usize
            };
            let dest = root.join(name);
            link_input(&source, &dest, limit)?;
        }
        for original in &prepared.remotes {
            let name = Path::new("cache").join(&original.name);
            link_input(
                &shared.join(&name),
                &root.join(&name),
                gold::job::MAX_REMOTE as usize,
            )?;
        }
        let s = gold::submit::run(&gold::submit::Options {
            app,
            root,
            project: c.project.clone(),
            units: 1,
            target_host: Some(host),
            docker_lines_version: None,
            engine: c.engine.clone(),
        })
        .await?;
        ensure!(
            s.uncertain == 0,
            "uncertain gold submission; reconcile native campaign markers"
        );
        issued.push(host);
    }
    Ok(issued)
}

fn link_input(source: &Path, dest: &Path, limit: usize) -> anyhow::Result<()> {
    link_input_with(source, dest, limit, |s, d| std::fs::hard_link(s, d))
}

/// Hard-links where the filesystem can; Azure Files SMB can't (EOPNOTSUPP), so the
/// already verified bytes are written atomically instead.
fn link_input_with(
    source: &Path,
    dest: &Path,
    limit: usize,
    link: impl Fn(&Path, &Path) -> std::io::Result<()>,
) -> anyhow::Result<()> {
    let bytes = read(source, limit)?;
    if dest.exists() {
        ensure!(
            read(dest, limit)? == bytes,
            "onboarding campaign input changed"
        );
    } else {
        std::fs::create_dir_all(dest.parent().context("input has no parent")?)?;
        match link(source, dest) {
            Err(e) if e.kind() == std::io::ErrorKind::Unsupported => atomic(dest, &bytes)?,
            r => r?,
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_native_campaign_reaches_only_its_named_hosts() {
        let config = |native_hosts: &[u64]| -> Config {
            serde_json::from_value(serde_json::json!({
                "root": "/r", "project": "/p", "jobs_root": "/j", "mysql_defaults": "/m",
                "mysql_ca": "/c", "database": "d", "trust": "/t", "prepared": "/q",
                "engine": {"base": "sha256:b", "dpi": 300, "image": "sha256:i", "psm": 3,
                           "timeout_secs": 300, "version": "5.5.0"},
                "native_hosts": native_hosts, "max_hosts": 1, "max_spots": 1, "sample_every": 1,
            }))
            .unwrap()
        };
        assert!(in_campaign(&config(&[]), None, &5));
        assert!(in_campaign(&config(&[13]), None, &13));
        assert!(!in_campaign(&config(&[13]), None, &5));
    }

    #[test]
    fn the_drift_scan_takes_trusted_hosts_too() {
        // #2080: a host trusted for the current build gets no new challenge, but its unit of a
        // superseded build is still looked at, so it can't hold cap space to its deadline.
        let host = |id| capability::Host {
            id,
            os_name: "Linux Ubuntu".into(),
            p_vendor: "AuthenticAMD".into(),
            client: None,
            docker: None,
            dont_use_docker: false,
            dont_use_wsl: false,
        };
        let ids: Vec<u64> = drift_hosts(&[host(21), host(5)], &[host(13), host(5)])
            .iter()
            .map(|h| h.id)
            .collect();
        assert_eq!(ids, vec![5, 13, 21]);
        assert!(drift_hosts(&[], &[]).is_empty());
    }

    #[test]
    fn outstanding_native_gold_is_one_bounded_read_by_host() {
        let a = format!("usnm_gold_{}", "a".repeat(64));
        let b = format!("usnm_gold_{}", "b".repeat(64));
        let parsed = parse_outstanding(&format!("13\t{a}\n13\t{b}\n21\t{a}\n")).unwrap();
        assert_eq!(parsed[&13], BTreeSet::from([a.clone(), b.clone()]));
        assert_eq!(parsed[&21], BTreeSet::from([a.clone()]));
        assert!(parse_outstanding("").unwrap().is_empty());
        for bad in [
            "0\tusnm_gold_x",
            "x\tusnm_gold_x",
            "13",
            "13\tusnm_gold_x;DROP",
        ] {
            assert!(parse_outstanding(bad).is_err(), "{bad}");
        }
        let many: String = (0..=MAX_OUTSTANDING_NATIVE_GOLD)
            .map(|n| format!("13\tusnm_gold_{n}\n"))
            .collect();
        assert!(parse_outstanding(&many).is_err());
    }

    #[test]
    fn a_cleanup_only_pass_is_for_an_every_host_native_campaign() {
        let config = |auto: bool| {
            serde_json::json!({
                "root": "/r", "project": "/p", "jobs_root": "/j", "mysql_defaults": "/m",
                "mysql_ca": "/c", "database": "d", "trust": "/t", "prepared": "/q",
                "engine": {"base": "sha256:b", "dpi": 300, "image": "sha256:i", "psm": 3,
                           "timeout_secs": 300, "version": "5.5.0"},
                "native_auto": auto, "max_hosts": 0, "max_spots": 1, "sample_every": 1,
            })
        };
        // validate() reads the files too, so only the max_hosts rule is checked here.
        for (auto, ok) in [(true, true), (false, false)] {
            let c: Config = serde_json::from_value(config(auto)).unwrap();
            let err = c.validate().unwrap_err().to_string();
            assert_eq!(!err.contains("max_hosts"), ok, "{err}");
        }
    }

    #[test]
    fn an_every_host_native_campaign_reaches_only_lately_active_hosts() {
        let config: Config = serde_json::from_value(serde_json::json!({
            "root": "/r", "project": "/p", "jobs_root": "/j", "mysql_defaults": "/m",
            "mysql_ca": "/c", "database": "d", "trust": "/t", "prepared": "/q",
            "engine": {"base": "sha256:b", "dpi": 300, "image": "sha256:i", "psm": 3,
                       "timeout_secs": 300, "version": "5.5.0"},
            "native_auto": true, "max_hosts": 1, "max_spots": 1, "sample_every": 1,
        }))
        .unwrap();
        assert!(config.native());
        let active = BTreeSet::from([13]);
        assert!(in_campaign(&config, Some(&active), &13));
        assert!(!in_campaign(&config, Some(&active), &5));
        // Without the active list, nobody.
        assert!(!in_campaign(&config, None, &13));
    }

    #[test]
    fn gold_status_retries_only_terminal_failures_and_keeps_diagnostics() {
        assert_eq!(gold_status("").unwrap(), GoldStatus::Unknown);
        assert_eq!(
            gold_status("NULL\tNULL\tNULL\tNULL\tNULL\tNULL\n").unwrap(),
            GoldStatus::Pending
        );
        assert_eq!(
            gold_status("7\t4\t0\t1\t0\tNULL\n").unwrap(),
            GoldStatus::Pending
        );
        assert_eq!(
            gold_status("7\t5\t1\t5\t0\t\n").unwrap(),
            GoldStatus::Succeeded
        );
        // "Error -1" hex-encoded, as HEX(stderr_out) returns it.
        let GoldStatus::Failed(r) = gold_status("7\t5\t3\t5\t255\t4572726F72202D31\n").unwrap()
        else {
            panic!("expected a failure")
        };
        assert_eq!(
            r,
            vec![FailedResult {
                result: 7,
                outcome: 3,
                client_state: 5,
                exit_status: 255,
                stderr: "Error -1".into()
            }]
        );
        assert!(gold_status("7\t5\t3\n").is_err());
        assert!(gold_status("7\t5\t3\t5\t255\t4G\n").is_err());
    }

    #[test]
    fn onboarding_inputs_are_copied_where_hard_links_are_unsupported() {
        let dir = tempfile::tempdir().unwrap();
        let source = dir.path().join("shared/bundle");
        atomic(&source, b"bundle").unwrap();
        let unsupported =
            |_: &Path, _: &Path| Err(std::io::Error::from(std::io::ErrorKind::Unsupported));
        let dest = dir.path().join("host/7/bundle");
        link_input_with(&source, &dest, 64, unsupported).unwrap();
        assert_eq!(std::fs::read(&dest).unwrap(), b"bundle");
        // A retry accepts the identical copy and refuses a changed one.
        link_input_with(&source, &dest, 64, unsupported).unwrap();
        atomic(&dest, b"other").unwrap();
        assert!(link_input_with(&source, &dest, 64, unsupported).is_err());
        // Other link errors still fail.
        let denied =
            |_: &Path, _: &Path| Err(std::io::Error::from(std::io::ErrorKind::PermissionDenied));
        assert!(link_input_with(&source, &dir.path().join("host/8/bundle"), 64, denied).is_err());
        let linked = dir.path().join("host/9/bundle");
        link_input(&source, &linked, 64).unwrap();
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            assert_eq!(
                std::fs::metadata(&linked).unwrap().ino(),
                std::fs::metadata(&source).unwrap().ino()
            );
        }
    }
}
