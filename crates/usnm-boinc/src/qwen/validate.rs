//! What stock `script_validator` runs for `usnm_qwen`.
//!
//! It passes a result's three files in output template order
//! (`readings.json`, `result.json`, `diag.txt`) and reads the exit status.
//! `check` looks at one result; with `--keep` it also copies the result
//! into that directory, named after its uploaded `result.json`. `compare`
//! looks at two results of one unit (per-crop word-bag Dice of at least
//! the threshold, both read or neither) and, with `--log`, appends what it
//! found to a JSON Lines file, so the threshold can be measured from every
//! compared pair. The log line's `wordless` lists the crops that pass only
//! because neither reading has a letter or digit ([`wordless`], #1463); no
//! verdict reads it. A bundle unit's pair is also judged page by page
//! (`qwen::agree_pages`); with `--pages`, each page's verdict and both
//! hosts' readings of it are written once under
//! `<pages>/<job_id>/<doc_id>/<pair>.json`, so a page both hosts agree on is
//! kept even while another page leaves the unit inconclusive. Under the
//! default bundle verdict (`unit`) the unit's verdict, and so BOINC's
//! validate and canonical state, still needs every page. Under `page-v1`
//! (#1435) a bundle pair that judged every page, wrote every page record and
//! agreed on at least half of the pages settles the unit: the pair passes,
//! so BOINC makes it canonical and credits both results, the pages' own
//! records say which pages are accepted, and `qwen stage --page-records`
//! packs the disagreeing pages into a new bundle.
use super::{DIAG_FILE, READINGS_FILE, RESULT_FILE};
use crate::read;
use anyhow::{ensure, Context};
use std::{
    collections::BTreeMap,
    io::Write as _,
    path::{Path, PathBuf},
};
use usnm_ocr_contract::qwen::{
    self, crops_left_out_allowed, Readings, ResultManifest, CROPS_PER_LEFT_OUT, MAX_DIAG,
    MAX_READINGS, MAX_RESULT_JSON,
};

pub struct Loaded {
    pub result: ResultManifest,
    pub readings: Readings,
    pub readings_bytes: Vec<u8>,
    pub diag: Vec<u8>,
}

pub fn load(files: &[PathBuf]) -> anyhow::Result<Loaded> {
    ensure!(
        files.len() == 3,
        "expected 3 output files ({READINGS_FILE}, {RESULT_FILE}, {DIAG_FILE}), got {}",
        files.len()
    );
    let readings_bytes = read(&files[0], MAX_READINGS)?;
    let result: ResultManifest =
        serde_json::from_slice(&read(&files[1], MAX_RESULT_JSON)?).context("result.json")?;
    let diag = read(&files[2], MAX_DIAG)?;
    let readings = result.check(&readings_bytes, &diag)?;
    Ok(Loaded {
        result,
        readings,
        readings_bytes,
        diag,
    })
}

/// Whether a result is a benchmark bundle's (`qwen benchmark-stage --bundle-size`, #968): it
/// read at least one crop and every crop it read is `<doc_id>:<crop id>` with a doc id naming a
/// dataset sample or a benchmark crop, never a LoC page. The validator judges such a pair as it
/// judges any other but keeps nothing of it (no `seen` copy, crop states, page records, unit
/// verdict or pair log line), so no production collector or publish can pick a benchmark up.
pub fn is_benchmark(l: &Loaded) -> bool {
    use super::doc_id::DocId;
    use usnm_core::page_id::Source;
    let not_loc = |doc: &str| match DocId::parse(doc) {
        Ok(DocId::LegacyBenchmark { .. }) => true,
        Ok(DocId::Page(p)) => p.source() == Source::Sample,
        Err(_) => false,
    };
    !l.readings.readings.is_empty()
        && l.readings
            .readings
            .iter()
            .all(|r| r.id.split_once(':').is_some_and(|(doc, _)| not_loc(doc)))
}

pub fn check(files: &[PathBuf], keep: Option<&Path>) -> anyhow::Result<()> {
    check_with(files, keep, Guard::default())
}

/// The most crop readings a finished result may leave empty, as a percentage
/// of the crops counted: more than this is invalid (the empty-return guard).
pub const MAX_EMPTY_PERCENT: usize = 10;

/// What the empty-return guard counted in one result.
///
/// A reading is *empty* when its text has nothing left after trimming (the
/// analysis's "0 tokens after trimming"). A *looped* crop (the result's
/// loop-guard bit, or a repeated run ending the reading) is a different
/// failure and is counted apart, never as empty. Crops whose LoC text is
/// blank too are left out of both sides of the share: a blank reading of a
/// blank crop is right.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct EmptyCounts {
    pub crops: usize,
    pub empty: usize,
    pub looped: usize,
    pub loc_blank: usize,
    /// Whether LoC's text per crop was known. When it was not, `loc_blank`
    /// is 0 and every empty reading counts.
    pub loc_known: bool,
}

impl EmptyCounts {
    /// Crops that count toward the share.
    pub fn counted(&self) -> usize {
        self.crops - self.loc_blank
    }

    /// Whether more than [`MAX_EMPTY_PERCENT`] of the counted crops are empty.
    pub fn too_empty(&self) -> bool {
        self.empty * 100 > self.counted() * MAX_EMPTY_PERCENT
    }
}

/// Counts a result's empty readings. `loc_blank` maps a crop id to whether
/// LoC's text for it is blank, when the unit's job was found.
pub fn count_empty(l: &Loaded, loc_blank: Option<&BTreeMap<String, bool>>) -> EmptyCounts {
    let sides = super::consensus::sides(l);
    let mut c = EmptyCounts {
        crops: l.readings.readings.len(),
        empty: 0,
        looped: 0,
        loc_blank: 0,
        loc_known: loc_blank.is_some(),
    };
    for r in &l.readings.readings {
        if loc_blank.is_some_and(|m| m.get(&r.id).copied().unwrap_or(false)) {
            c.loc_blank += 1;
        } else if sides.get(r.id.as_str()).is_some_and(|s| s.looped) {
            c.looped += 1;
        } else if r.text.trim().is_empty() {
            c.empty += 1;
        }
    }
    c
}

/// The unit's staged job was asked for and could not be used: missing, unreadable, or another
/// unit's. That says nothing about the results, so it is transient: script_validator tries the
/// unit again on exit 3, from its init script and its compare script alike.
#[derive(Debug)]
pub struct StagedJobError(pub anyhow::Error);

impl std::fmt::Display for StagedJobError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "the unit's staged job can't be used, must retry: {:#}",
            self.0
        )
    }
}

impl std::error::Error for StagedJobError {}

/// Reads `job_id`'s staged job from its `qwen.json`.
fn staged_job(path: &Path, job_id: &str) -> Result<qwen::Job, StagedJobError> {
    let parse = || -> anyhow::Result<qwen::Job> {
        let job: qwen::Job = serde_json::from_slice(&read(path, qwen::MAX_JOB_JSON)?)?;
        anyhow::ensure!(job.id == job_id, "it is another unit's job");
        Ok(job)
    };
    parse().map_err(|e| StagedJobError(e.context(path.display().to_string())))
}

/// Where `job_id`'s `qwen.json` is: `job`, or in `project`'s download tree. None only when neither
/// was given; a project that doesn't have it is an error, never a unit without a job.
fn staged_job_path(
    job: Option<&Path>,
    project: Option<&Path>,
    job_id: &str,
) -> Result<Option<PathBuf>, StagedJobError> {
    match (job, project) {
        (Some(job), _) => Ok(Some(job.to_path_buf())),
        (None, Some(project)) => project_job_file(project, job_id).map(Some).ok_or_else(|| {
            StagedJobError(anyhow::anyhow!("{job_id}: no qwen.json in the project"))
        }),
        (None, None) => Ok(None),
    }
}

/// Which crops of the unit LoC's text is blank for. A bundle's crop ids carry the `<doc_id>:`
/// prefix in the job's flattened list, as in the readings.
fn loc_blank_crops(job: &qwen::Job) -> BTreeMap<String, bool> {
    job.crops
        .iter()
        .map(|c| (c.id.clone(), c.loc_text.trim().is_empty()))
        .collect()
}

/// Whether the staged `job` is a benchmark's, by where its image came from. The crop ids a result
/// reports can't hide it, as they can from [`is_benchmark`].
fn staged_benchmark(job: Option<&qwen::Job>) -> bool {
    job.is_some_and(|j| j.input.source.starts_with("benchmark:"))
}

/// Finds the unit's `qwen.json` in a BOINC project's download tree with the
/// project's own `bin/dir_hier_path`.
pub fn project_job_file(project: &Path, job_id: &str) -> Option<PathBuf> {
    // The tool runs from the project, so a relative project path must not be
    // resolved again from inside it.
    let project = &project.canonicalize().ok()?;
    let out = std::process::Command::new(project.join("bin/dir_hier_path"))
        .arg(format!("{job_id}_qwen_json"))
        .current_dir(project)
        .output()
        .ok()?;
    if !out.status.success() {
        return None;
    }
    let path = PathBuf::from(String::from_utf8(out.stdout).ok()?.trim());
    // `dir_hier_path` may print a path relative to the project, and the
    // validator runs in `<project>/tmp_<host>`.
    let path = if path.is_absolute() {
        path
    } else {
        project.join(path)
    };
    path.is_file().then_some(path)
}

/// The job id in a result file's BOINC name, `usnm_qwen_<job id>_<n>_r<random>_<i>`, which the
/// server chose. None for a file named any other way, such as one checked by hand.
fn assigned_job_id(file: &Path) -> Option<&str> {
    let name = file.file_name()?.to_str()?.strip_prefix("usnm_qwen_")?;
    let (id, _) = name.split_once('_')?;
    usnm_ocr_contract::boinc::is_sha256(id).then_some(id)
}

/// Fails unless the result names the job its files were assigned to. The host writes `job_id`, so
/// nothing is looked up by it or kept under it before this. A wrong id makes the result invalid;
/// it is never a [`StagedJobError`], which BOINC would try again without end.
fn check_assigned(files: &[PathBuf], l: &Loaded) -> anyhow::Result<()> {
    for id in files.iter().filter_map(|f| assigned_job_id(f)) {
        anyhow::ensure!(
            id == l.result.job_id,
            "the result names job {:?}, but was assigned job {id}",
            l.result.job_id
        );
    }
    Ok(())
}

/// Where the guard looks for LoC's text per crop.
#[derive(Debug, Clone, Copy, Default)]
pub struct Guard<'a> {
    /// The unit's `qwen.json`.
    pub job: Option<&'a Path>,
    /// A BOINC project whose download tree holds it.
    pub project: Option<&'a Path>,
}

/// `check`, then the empty-return guard on a finished, non-benchmark
/// result: more than 10% empty readings (see [`EmptyCounts`]) is invalid.
/// The result is kept first, so an invalid one stays on record. One log line
/// says what was counted. A benchmark result and one that did not finish
/// (its outcome already says so) are not guarded. A job that was asked for and can't be used is a
/// [`StagedJobError`], before anything is kept: the result may be a benchmark's. A result that
/// names another job than it was assigned is invalid before that.
pub fn check_with(files: &[PathBuf], keep: Option<&Path>, guard: Guard<'_>) -> anyhow::Result<()> {
    let l = load(files)?;
    check_assigned(files, &l)?;
    let id = &l.result.job_id;
    let job = staged_job_path(guard.job, guard.project, id)?
        .map(|path| staged_job(&path, id))
        .transpose()?;
    let benchmark = is_benchmark(&l) || staged_benchmark(job.as_ref());
    if let Some(dir) = keep.filter(|_| !benchmark) {
        super::retain::capture(files, &l, dir).map_err(super::retain::CaptureError)?;
    }
    if benchmark || l.result.outcome != qwen::Outcome::Ok {
        return Ok(());
    }
    let loc = job.as_ref().map(loc_blank_crops);
    let c = count_empty(&l, loc.as_ref());
    let invalid = c.too_empty();
    eprintln!(
        "usnm_qwen_check: empty-guard job={} model={} device={} crops={} empty={} looped={} loc_blank_excluded={} counted={} loc_text={} verdict={}",
        l.result.job_id.get(..12).unwrap_or(&l.result.job_id),
        l.result.model.as_deref().unwrap_or("none"),
        l.result.device,
        c.crops,
        c.empty,
        c.looped,
        c.loc_blank,
        c.counted(),
        if c.loc_known { "known" } else { "unknown" },
        if invalid { "invalid" } else { "ok" },
    );
    anyhow::ensure!(
        !invalid,
        "empty-return guard: {} of {} counted crops read empty, over {MAX_EMPTY_PERCENT}%",
        c.empty,
        c.counted()
    );
    Ok(())
}

/// How `compare` judges a pair. Every rule writes the same pair log; the
/// bundle-page verdicts stay on the strict rule's per-crop Dice.
#[derive(Debug, Clone, Copy, PartialEq, Eq, clap::ValueEnum)]
pub enum Rule {
    /// Every crop at the Dice floor: the rule in force.
    StrictV1,
    /// The strict rule where a crop with no word on either side (#1463)
    /// is neutral, not agreement: a pair or bundle page agrees only when at
    /// least one crop with a word on some side passed the Dice floor. Off
    /// until the validator wrapper passes it.
    StrictV2,
    /// Crop by crop; see [`super::consensus`]. Not in force until the
    /// validator wrapper passes it.
    CropConsensusV2,
    /// `crop-consensus-v2`'s states per region of a page-mode unit (#1998), without "any
    /// disagreeing region fails the pair", and the empty-return guard first; see
    /// [`super::consensus::judge_page_blocks`]. Keeps the same crop-state records.
    PageBlocksV1,
}

/// What settles a bundle unit's pair.
#[derive(Debug, Clone, Copy, PartialEq, Eq, clap::ValueEnum)]
pub enum BundleVerdict {
    /// The unit's rule over every page at once: one disagreeing page leaves
    /// the unit inconclusive.
    Unit,
    /// Each page on its own (#1435): the pair passes once every page's
    /// record is written and at least half of the pages agree. A benchmark pair passes once at
    /// least half of its crops agree, or of its pages in a unit of up to [`CROPS_PER_LEFT_OUT`]
    /// crops, and leaves no record.
    PageV1,
}

/// Under [`BundleVerdict::PageV1`], the file the passing pair writes in
/// `<pages>/<job_id>/`, so staging knows the unit is settled and its
/// disagreeing pages can be packed again.
pub const UNIT_VERDICT_FILE: &str = "unit-verdict.json";

/// Whether `agreed` of `pages` judged pages settle a bundle under `page-v1`:
/// at least one, and at least half.
pub fn pages_settle(agreed: usize, pages: usize) -> bool {
    agreed > 0 && 2 * agreed >= pages
}

pub struct Compare<'a> {
    pub min_dice: f64,
    pub rule: Rule,
    pub bundle_verdict: BundleVerdict,
    pub log: Option<&'a Path>,
    pub pages: Option<&'a Path>,
    /// Under `crop-consensus-v2`, where each pair's crop states are kept.
    pub crop_states: Option<&'a Path>,
    /// The unit's `qwen.json`, for `page-blocks-v1`'s empty-return guard to leave out the
    /// regions LoC's text also has blank. Without it every empty region counts. A benchmark pair
    /// is held to its crops, and never settles without it.
    pub guard_job: Option<&'a Path>,
}

/// `--page-rule page-blocks-v1` (the wrapper passes it while `<project>/qwen/page-mode-rule`
/// holds it): the rule for a page-mode unit, found by `--job` or by `--project` and the
/// result's job id, so a unit staged any other way keeps `rule`. Returns the rule to judge with
/// and the unit's `qwen.json`, found with or without a page rule, for the guard and for a
/// benchmark pair. A job that was asked for and can't be used is a [`StagedJobError`].
pub fn resolve_page_rule(
    files: &[PathBuf],
    rule: Rule,
    page_rule: bool,
    job: Option<&Path>,
    project: Option<&Path>,
) -> anyhow::Result<(Rule, Option<PathBuf>)> {
    if job.is_none() && project.is_none() {
        return Ok((rule, None));
    }
    let l = load(files)?;
    check_assigned(files, &l)?;
    let job_id = l.result.job_id;
    let found = staged_job_path(job, project, &job_id)?;
    let is_page_mode = match &found {
        Some(path) => staged_job(path, &job_id)?.page_mode.is_some() && page_rule,
        None => false,
    };
    Ok((
        if is_page_mode {
            Rule::PageBlocksV1
        } else {
            rule
        },
        found,
    ))
}

/// The strict rule, as the validator wrapper runs it.
pub fn compare(
    a: &[PathBuf],
    b: &[PathBuf],
    min_dice: f64,
    log: Option<&Path>,
    pages: Option<&Path>,
) -> anyhow::Result<()> {
    compare_with(
        a,
        b,
        Compare {
            min_dice,
            rule: Rule::StrictV1,
            bundle_verdict: BundleVerdict::Unit,
            log,
            pages,
            crop_states: None,
            guard_job: None,
        },
    )
}

pub fn compare_with(a: &[PathBuf], b: &[PathBuf], opts: Compare<'_>) -> anyhow::Result<()> {
    let Compare {
        min_dice,
        rule,
        bundle_verdict,
        log,
        pages,
        crop_states,
        guard_job,
    } = opts;
    anyhow::ensure!(
        bundle_verdict == BundleVerdict::Unit || pages.is_some(),
        "--bundle-verdict page-v1 needs --pages"
    );
    // The collector reads the kept states to learn which crops a pair vouched for.
    anyhow::ensure!(
        !matches!(rule, Rule::CropConsensusV2 | Rule::PageBlocksV1) || crop_states.is_some(),
        "--rule crop-consensus-v2 and page-blocks-v1 need --crop-states"
    );
    // A page-mode unit's regions are not the bundle's pages: the legacy word-bag page verdict
    // never settles a pair the region rule failed, or `page-collect` would find its record
    // saying `agree: false` for a settled unit.
    let bundle_verdict = if rule == Rule::PageBlocksV1 {
        BundleVerdict::Unit
    } else {
        bundle_verdict
    };
    let (la, lb) = (load(a)?, load(b)?);
    check_assigned(a, &la)?;
    check_assigned(b, &lb)?;
    let staged = guard_job
        .map(|path| staged_job(path, &la.result.job_id))
        .transpose()?;
    // A benchmark pair is judged in memory only (see [`is_benchmark`]).
    let benchmark = is_benchmark(&la) || is_benchmark(&lb) || staged_benchmark(staged.as_ref());
    let (log, pages, crop_states) = if benchmark {
        (None, None, None)
    } else {
        (log, pages, crop_states)
    };
    let (crops, mut strict) =
        qwen::agree(&la.result, &la.readings, &lb.result, &lb.readings, min_dice);
    let worded = (rule == Rule::StrictV2).then(|| worded_crops(&crops, &la, &lb));
    if let Some(worded) = &worded {
        let finished = [&la, &lb].iter().all(|l| {
            l.result.outcome == usnm_ocr_contract::qwen::Outcome::Ok
                && l.result.unit_error.is_none()
        });
        if strict.is_ok() && finished && worded.is_empty() {
            strict = Err("no crop with a word on either side".into());
        }
    }
    let consensus = match rule {
        Rule::CropConsensusV2 => Some(super::consensus::judge(
            &la,
            &lb,
            super::consensus::Params::IN_RULE,
            strict.clone(),
        )),
        Rule::PageBlocksV1 => {
            let loc = staged.as_ref().map(loc_blank_crops);
            Some(super::consensus::judge_page_blocks(
                &la,
                &lb,
                super::consensus::Params::IN_RULE,
                strict.clone(),
                loc.as_ref(),
            ))
        }
        _ => None,
    };
    let mut verdict = consensus
        .as_ref()
        .map_or_else(|| strict.clone(), |j| j.verdict.clone());
    // The rule that decided the pair, as the pair log reports it.
    let mut basis = consensus.as_ref().map(|j| j.basis);
    if let (Some(judged), Some(dir)) = (&consensus, crop_states) {
        // Without its record the collector would take the result as the strict
        // rule accepted it, crop for crop, so the strict verdict decides instead.
        if let Err(e) = super::consensus::record(dir, a, b, &la, &lb, judged, verdict.is_ok()) {
            eprintln!("crop states not written, the strict rule decides: {e:#}");
            verdict = strict.clone();
            basis = Some(super::consensus::Basis::StrictV1);
        }
    }
    let mut page_verdicts = qwen::agree_pages(&la.result, &lb.result, &crops, min_dice);
    if let Some(worded) = &worded {
        // Any page that does not agree, a demoted one or a wholly unread one,
        // leaves the unit inconclusive, so under `page-v1` the pages' own count
        // decides it and the settlement marker is written.
        demote_wordless_pages(&mut page_verdicts, worded);
        if verdict.is_ok() {
            if let Some(p) = page_verdicts.iter().find(|p| !p.agree) {
                verdict = Err(p
                    .reason
                    .clone()
                    .unwrap_or_else(|| format!("{}: page does not agree", p.doc_id)));
            }
        }
    }
    // The unit's crops are those of its staged job, never the count the two hosts give: two
    // results that both leave most of a job out would agree on a smaller unit.
    let unit = if benchmark {
        match &staged {
            None => Err("a benchmark pair needs the unit's staged job".into()),
            Some(job) => accounts_for(&la, job)
                .and_then(|()| accounts_for(&lb, job))
                .map(|()| job.crops.len()),
        }
    } else {
        Ok(la.result.crops.max(lb.result.crops) as usize)
    };
    if let Err(reason) = &unit {
        verdict = Err(reason.clone());
    }
    let names = pages.filter(|_| !page_verdicts.is_empty()).and_then(|dir| {
        match (
            crate::quality::validate::result_name(&a[1]),
            crate::quality::validate::result_name(&b[1]),
        ) {
            (Ok(x), Ok(y)) => Some((dir, [x, y])),
            (x, y) => {
                // Like a record that cannot be written: no page is kept,
                // and the unit's verdict is unchanged.
                eprintln!(
                    "page records not written: {:#}",
                    x.err().or(y.err()).expect("one name failed")
                );
                None
            }
        }
    });
    let mut all_recorded = names.is_some();
    if let Some((dir, names)) = &names {
        for page in &page_verdicts {
            // A page record that cannot be written leaves that page unkept;
            // under the unit verdict it must not change the unit's verdict,
            // and under `page-v1` the pair cannot settle the unit.
            if let Err(e) = record_page(dir, page, min_dice, [(&names[0], &la), (&names[1], &lb)]) {
                eprintln!("{}: page record not written: {e:#}", page.doc_id);
                all_recorded = false;
            }
        }
    }
    let agreed_pages = page_verdicts.iter().filter(|p| p.agree).count();
    // What a benchmark pair is settled by. The crops both hosts refused are not in `crops`, and
    // count as crops that do not agree.
    let counted = *unit.as_ref().unwrap_or(&0);
    let long = counted > CROPS_PER_LEFT_OUT;
    let (agreeing, voting, voting_pages) = match &consensus {
        Some(j) if j.basis == super::consensus::Basis::CropConsensusV2 => {
            let (agreeing, voting) = consensus_vote(j, [&la.readings, &lb.readings], counted);
            (agreeing, voting, consensus_pages(j, &page_verdicts))
        }
        _ => (
            agreeing_crops(&crops, worded.as_ref(), min_dice),
            counted,
            agreed_pages,
        ),
    };
    // A unit the released versions take settles by its pages as well, as it always has.
    let by_pages = !long && same_crops(&la, &lb) && pages_settle(voting_pages, page_verdicts.len());
    let same_set = same_crops(&la, &lb) || same_crops_but_few_left_out(&la, &lb);
    // Whether this pair settled the bundle by its pages (`page-v1`).
    let mut settled_by_pages = false;
    if benchmark
        && unit.is_ok()
        && bundle_verdict == BundleVerdict::PageV1
        && verdict.is_err()
        && !page_verdicts.is_empty()
        && same_set
        && (pages_settle(agreeing, voting) || by_pages)
    {
        // A benchmark bundle settles as any bundle does, in memory: nothing repacks its
        // disagreeing pages, so it needs no marker. Its pages only group unrelated crops, so the
        // crops are counted: with one crop a page that is the same count, and a page of 60 is
        // not lost to the one crop two cards read differently.
        verdict = Ok(());
        settled_by_pages = true;
    } else if bundle_verdict == BundleVerdict::PageV1
        && verdict.is_err()
        && all_recorded
        && same_crops(&la, &lb)
        && pages_settle(agreed_pages, page_verdicts.len())
    {
        let (dir, names) = names.as_ref().expect("all_recorded needs names");
        match record_unit_verdict(dir, &la.result.job_id, names, &page_verdicts) {
            Ok(()) => {
                verdict = Ok(());
                settled_by_pages = true;
            }
            // Without the marker staging would never retry its disagreeing
            // pages, so the unit's rule decides as before.
            Err(e) => eprintln!("unit verdict not written, the unit's rule decides: {e:#}"),
        }
    }
    // The rule passes a pair whose few readings agree, however many crops both hosts refused, and
    // one where a host has no reading of a crop the other read as blank.
    if benchmark && long && bundle_verdict == BundleVerdict::PageV1 && verdict.is_ok() {
        if !same_set {
            verdict = Err("the results do not account for the same crops".into());
        } else if !pages_settle(agreeing, voting) {
            verdict = Err(format!("only {agreeing} of {voting} crops agree"));
        }
    }
    if let Some(log) = log {
        let mut line = serde_json::json!({
            "a": {"result": crate::quality::validate::result_name(&a[1])?, "device": la.result.device, "model": la.result.model, "gpu": la.result.host.gpu, "plan_class": la.result.host.plan_class},
            "b": {"result": crate::quality::validate::result_name(&b[1])?, "device": lb.result.device, "model": lb.result.model, "gpu": lb.result.host.gpu, "plan_class": lb.result.host.plan_class},
            "agree": verdict.is_ok(),
            "at": chrono::Utc::now().to_rfc3339(),
            "crops": crops,
            "job_id": la.result.job_id,
            "min_dice": min_dice,
            "outcomes": [la.result.outcome, lb.result.outcome],
            "pages": page_verdicts.iter().map(|p| serde_json::json!({"doc_id": p.doc_id, "agree": p.agree, "reason": p.reason})).collect::<Vec<_>>(),
            "bundle_verdict": match bundle_verdict { BundleVerdict::Unit => "unit", BundleVerdict::PageV1 => "page-v1" },
            "settled_by_pages": settled_by_pages,
            "reason": verdict.as_ref().err(),
            "wordless": wordless(&crops, &la, &lb),
        });
        if rule == Rule::StrictV2 {
            line["rule"] = "strict-v2".into();
        }
        if let Some(judged) = &consensus {
            line["rule"] = if judged.page_blocks {
                "page-blocks-v1"
            } else {
                "crop-consensus-v2"
            }
            .into();
            line["basis"] = serde_json::to_value(basis.unwrap_or(judged.basis))?;
            line["strict_reason"] = serde_json::json!(strict.as_ref().err());
            line["crop_states"] = serde_json::to_value(&judged.crops)?;
        }
        if let Some(parent) = log.parent() {
            std::fs::create_dir_all(parent)?;
        }
        let mut f = std::fs::OpenOptions::new()
            .create(true)
            .append(true)
            .open(log)?;
        // One write, so two validators appending at once cannot interleave a line.
        f.write_all(format!("{line}\n").as_bytes())?;
    }
    verdict.map_err(|e| anyhow::anyhow!(e))
}

/// The ids of the crops both results read where at least one reading has a
/// letter or digit: what `strict-v2` counts as agreement. The rest are
/// neutral (#1463).
fn worded_crops<'a>(
    crops: &'a [qwen::CropAgreement],
    a: &Loaded,
    b: &Loaded,
) -> std::collections::HashSet<&'a str> {
    let no_word = |l: &Loaded, id: &str| {
        l.readings
            .readings
            .iter()
            .find(|r| r.id == id)
            .is_none_or(|r| !r.text.chars().any(char::is_alphanumeric))
    };
    crops
        .iter()
        .filter(|c| c.read == (true, true) && !(no_word(a, &c.id) && no_word(b, &c.id)))
        .map(|c| c.id.as_str())
        .collect()
}

/// How many crops agree by the rule [`qwen::agree_pages`] applies to a page of one crop, and under
/// `strict-v2` hold a word on either side.
fn agreeing_crops(
    crops: &[qwen::CropAgreement],
    worded: Option<&std::collections::HashSet<&str>>,
    min_dice: f64,
) -> usize {
    crops
        .iter()
        .filter(|c| {
            c.refused.0 == c.refused.1
                && c.read == (true, true)
                && c.dice.is_none_or(|d| d >= min_dice)
                && worded.is_none_or(|w| w.contains(c.id.as_str()))
        })
        .count()
}

/// Under a rule that judges crop by crop, how many of a unit's `counted` crops agree and how many
/// have a vote. The rule's own states decide: two looped readings are no agreement however alike
/// they are. A crop both hosts read and found no text in has no vote, as in the rule itself; one
/// that a host refused or has no reading of still counts against the pair.
fn consensus_vote(
    judged: &super::consensus::Judged,
    hosts: [&Readings; 2],
    counted: usize,
) -> (usize, usize) {
    use super::consensus::CropState;
    // A blank answer is a reading here: the rule takes a crop a host has no answer for as blank too.
    let [a, b] = hosts.map(|h| -> std::collections::HashSet<&str> {
        h.readings.iter().map(|r| r.id.as_str()).collect()
    });
    let of = |state| judged.crops.iter().filter(move |c| c.state == state);
    let textless = (of(CropState::NoText))
        .filter(|c| a.contains(c.id.as_str()) && b.contains(c.id.as_str()))
        .count();
    (
        of(CropState::Agree).count(),
        counted.saturating_sub(textless),
    )
}

/// Under a rule that judges crop by crop, how many pages agree: those with a crop in the rule's own
/// `agree` state and none that it found looped or read differently. The page verdict itself is not
/// asked: it compares words, and this rule may have compared characters.
fn consensus_pages(judged: &super::consensus::Judged, pages: &[qwen::PageAgreement]) -> usize {
    use super::consensus::CropState;
    let states: std::collections::HashMap<&str, CropState> = (judged.crops.iter())
        .map(|c| (c.id.as_str(), c.state))
        .collect();
    pages
        .iter()
        .filter(|p| {
            let has = |state| {
                (p.crops.iter()).any(|c| states.get(c.id.as_str()).is_some_and(|s| *s == state))
            };
            has(CropState::Agree) && !has(CropState::Looped) && !has(CropState::Disagree)
        })
        .count()
}

/// Under `strict-v2`, a page that agreed only on crops with no word on
/// either side no longer agrees.
fn demote_wordless_pages(
    pages: &mut [qwen::PageAgreement],
    worded: &std::collections::HashSet<&str>,
) {
    for p in pages.iter_mut().filter(|p| p.agree) {
        if !p.crops.iter().any(|c| worded.contains(c.id.as_str())) {
            p.agree = false;
            p.reason = Some(format!("{}: no crop with a word on either side", p.doc_id));
        }
    }
}

/// The crops both results read where neither reading has a letter or digit
/// (#1463): both word bags are empty, so the strict rule's Dice is 1.0
/// whatever the two readings say. Each names the crop, whether the readings
/// are the same once whitespace is collapsed, and whether each side looped
/// as `crop-consensus-v2` marks it (the result's loop-guard bit, or a
/// repeated run ending the reading). For the pair log only.
fn wordless(crops: &[qwen::CropAgreement], a: &Loaded, b: &Loaded) -> Vec<serde_json::Value> {
    let no_word = |l: &Loaded, id: &str| {
        l.readings
            .readings
            .iter()
            .find(|r| r.id == id)
            .is_some_and(|r| !r.text.chars().any(char::is_alphanumeric))
    };
    let ids: Vec<&str> = crops
        .iter()
        .filter(|c| c.read == (true, true) && no_word(a, &c.id) && no_word(b, &c.id))
        .map(|c| c.id.as_str())
        .collect();
    if ids.is_empty() {
        return Vec::new();
    }
    let (sa, sb) = (super::consensus::sides(a), super::consensus::sides(b));
    ids.into_iter()
        .filter_map(|id| {
            let (x, y) = (sa.get(id)?, sb.get(id)?);
            Some(serde_json::json!({
                "id": id,
                "identical": x.text.split_whitespace().eq(y.text.split_whitespace()),
                "looped": [x.looped, y.looped],
            }))
        })
        .collect()
}

/// Whether a benchmark result fits its staged job: it was made with the job's engine, request
/// version and model, as benchmark collection asks, gives the job's number of crops, and names
/// only crops of the job. `load` takes no result that names a crop twice, nor a finished one that
/// names fewer crops than it says it has, so a finished result that fits has every crop of the
/// job, as read or as refused.
fn accounts_for(l: &Loaded, job: &qwen::Job) -> Result<(), String> {
    if l.result.engine != job.engine {
        return Err("a result has another engine than its job".into());
    }
    if l.readings.prompt_version != job.prompt_version {
        let (has, wants) = (l.readings.prompt_version, job.prompt_version);
        return Err(format!(
            "a result has prompt version {has}, its job has {wants}"
        ));
    }
    let expected = |name: &str| match &job.model {
        Some(pin) => pin == name,
        None => job.engine.models.iter().any(|m| m.name == name),
    };
    // A result that did not finish may have loaded no model.
    let fits = match &l.result.model {
        Some(name) => expected(name),
        None => l.result.outcome != qwen::Outcome::Ok,
    };
    if !fits {
        let has = l.result.model.as_deref().unwrap_or("none");
        return Err(format!("a result has model {has}, not its job's model"));
    }
    if l.result.crops as usize != job.crops.len() {
        let (says, has) = (l.result.crops, job.crops.len());
        return Err(format!("a result says {says} crops, its job has {has}"));
    }
    let crops: std::collections::HashSet<&str> = job.crops.iter().map(|c| c.id.as_str()).collect();
    let read = l.readings.readings.iter().map(|r| r.id.as_str());
    for id in read.chain(l.readings.refused.iter().map(String::as_str)) {
        if !crops.contains(id) {
            return Err(format!("{id}: not a crop of the job"));
        }
    }
    Ok(())
}

/// Whether both results read the same crops, each one once, as many as
/// each says the unit has. Crop counts are the hosts' own, so a host that
/// left a crop out could otherwise settle a unit whose page the ledger then
/// never counts.
fn same_crops(a: &Loaded, b: &Loaded) -> bool {
    fn ids(l: &Loaded) -> Vec<&str> {
        let mut ids: Vec<&str> = l.readings.readings.iter().map(|r| r.id.as_str()).collect();
        ids.sort_unstable();
        ids
    }
    fn refused(l: &Loaded) -> Vec<&str> {
        let mut ids: Vec<&str> = l.readings.refused.iter().map(String::as_str).collect();
        ids.sort_unstable();
        ids
    }
    let (x, y) = (ids(a), ids(b));
    let unique = x.windows(2).all(|w| w[0] != w[1]);
    // A crop both hosts refused (#2168) is no crop of either side's readings: both read the same
    // others and refused the same ones, and together they make the unit's crops. A crop only one
    // refused differs in `x == y`, so it never settles here.
    unique
        && x == y
        && refused(a) == refused(b)
        && a.result.crops == b.result.crops
        && x.len() + a.readings.refused.len() == a.result.crops as usize
}

/// Whether both results account for the same crops, each once as read or as refused, where a host
/// may have left out a few because each kept failing on its card: as many as
/// [`crops_left_out_allowed`] grants for the crops the other host read, so that what is left still
/// carries the pair. For benchmark units only: another pair would meet the same crop on the
/// same card again, and the crop scores as empty. A crop one side left out still counts as one
/// that does not agree (see [`agreeing_crops`]). Units the worker leaves no crop out of are held
/// to [`same_crops`].
fn same_crops_but_few_left_out(a: &Loaded, b: &Loaded) -> bool {
    use std::collections::BTreeSet;
    /// The refused crops and all crops, if each is named once and they are as many as the
    /// result says.
    fn named(l: &Loaded) -> Option<(BTreeSet<&str>, BTreeSet<&str>)> {
        let refused: BTreeSet<&str> = l.readings.refused.iter().map(String::as_str).collect();
        let all: BTreeSet<&str> = (l.readings.readings.iter().map(|r| r.id.as_str()))
            .chain(refused.iter().copied())
            .collect();
        let count = l.readings.readings.len() + l.readings.refused.len();
        (all.len() == count && count == l.result.crops as usize).then_some((refused, all))
    }
    let (Some((ra, xa)), Some((rb, xb))) = (named(a), named(b)) else {
        return false;
    };
    // Whether the crops only `x` refused are few beside those the other side read.
    let few = |x: &BTreeSet<&str>, y: &BTreeSet<&str>, other: &Loaded| {
        x.difference(y).count() <= crops_left_out_allowed(other.readings.readings.len())
    };
    xa == xb && few(&ra, &rb, b) && few(&rb, &ra, a)
}

/// Writes `<pages>/<job_id>/unit-verdict.json` for a bundle pair that
/// settled its unit under `page-v1`: the pair, by result name, and each
/// page's verdict. The first pair to settle the unit keeps the file; a later
/// pair finding it there (BOINC compares later results with the canonical
/// one) leaves it.
fn record_unit_verdict(
    dir: &Path,
    job_id: &str,
    names: &[String; 2],
    pages: &[qwen::PageAgreement],
) -> anyhow::Result<()> {
    anyhow::ensure!(
        usnm_ocr_contract::boinc::is_sha256(job_id),
        "invalid qwen job id {job_id:?}"
    );
    let mut pair = [names[0].as_str(), names[1].as_str()];
    pair.sort_unstable();
    let record = serde_json::json!({
        "v": 1,
        "job_id": job_id,
        "bundle_verdict": "page-v1",
        "results": pair,
        "pages": pages.iter().map(|p| serde_json::json!({"doc_id": p.doc_id, "agree": p.agree})).collect::<Vec<_>>(),
        "accuracy_established": false,
    });
    let parent = dir.join(job_id);
    std::fs::create_dir_all(&parent)?;
    let mut f = tempfile::NamedTempFile::new_in(&parent)?;
    f.write_all(&serde_json::to_vec_pretty(&record)?)?;
    f.as_file().sync_all()?;
    match f.persist_noclobber(parent.join(UNIT_VERDICT_FILE)) {
        Ok(_) => {}
        Err(e) if e.error.kind() == std::io::ErrorKind::AlreadyExists => {}
        Err(e) => return Err(e.error.into()),
    }
    // The pass must not outlive the marker: the file's entry in the job's
    // directory and that directory's entry in `dir` both reach the disk
    // before the pair is reported as agreeing, a marker found there included.
    std::fs::File::open(&parent)?.sync_all()?;
    std::fs::File::open(dir)?.sync_all()?;
    Ok(())
}

/// What a page record says: `page_agreed` when both hosts read the page
/// alike, else `page_disagreed`. Neither establishes accuracy.
pub const PAGE_AGREED: &str = "page_agreed";
pub const PAGE_DISAGREED: &str = "page_disagreed";

/// Writes one bundle page's verdict and both hosts' readings of it, once:
/// the record holds no time, so the same pair compared again writes the
/// same bytes, and a record already there is never replaced.
fn record_page(
    dir: &Path,
    page: &qwen::PageAgreement,
    min_dice: f64,
    results: [(&String, &Loaded); 2],
) -> anyhow::Result<()> {
    let mut results = results;
    let mut page = page.clone();
    if results[1].0 < results[0].0 {
        // One order for the whole record, crops' read flags included, so a
        // pair compared either way round writes the same bytes.
        results.swap(0, 1);
        for c in &mut page.crops {
            c.read = (c.read.1, c.read.0);
        }
    }
    let page = &page;
    let job_id = &results[0].1.result.job_id;
    usnm_ocr_contract::quality::check_doc_id(&page.doc_id)?;
    let prefix = format!("{}:", page.doc_id);
    let sides: Vec<serde_json::Value> = results
        .iter()
        .map(|(name, l)| {
            serde_json::json!({
                "result": name,
                "readings_sha256": l.result.readings_sha256,
                "device": l.result.device,
                "model": l.result.model,
                "plan_class": l.result.host.plan_class,
                "outcome": l.result.outcome,
                "readings": l.readings.readings.iter().filter(|r| r.id.starts_with(&prefix)).collect::<Vec<_>>(),
                // The page's crops this side failed alone (#2168): with its readings, the page's
                // crops. A record from before has none.
                "refused": l.readings.refused.iter().filter(|id| id.starts_with(&prefix)).collect::<Vec<_>>(),
            })
        })
        .collect();
    let record = serde_json::json!({
        "v": 1,
        "job_id": job_id,
        "doc_id": page.doc_id,
        "status": if page.agree { PAGE_AGREED } else { PAGE_DISAGREED },
        "reason": page.reason,
        "min_dice": min_dice,
        "crops": page.crops,
        "results": sides,
        "accuracy_established": false,
    });
    let bytes = serde_json::to_vec_pretty(&record)?;
    let pair =
        usnm_ocr_contract::boinc::sha256(format!("{}\n{}", results[0].0, results[1].0).as_bytes());
    let path = dir
        .join(job_id)
        .join(&page.doc_id)
        .join(format!("{}.json", &pair[..16]));
    let parent = path.parent().context("page record directory")?;
    std::fs::create_dir_all(parent)?;
    let mut f = tempfile::NamedTempFile::new_in(parent)?;
    f.write_all(&bytes)?;
    f.as_file().sync_all()?;
    // Never replaces a record, even one a concurrent comparison published
    // after this one started.
    match f.persist_noclobber(&path) {
        Ok(_) => {
            std::fs::File::open(parent)?.sync_all()?;
            Ok(())
        }
        Err(e) if e.error.kind() == std::io::ErrorKind::AlreadyExists => {
            anyhow::ensure!(
                std::fs::read(&path)? == bytes,
                "{} already holds another record",
                path.display()
            );
            Ok(())
        }
        Err(e) => Err(e.error.into()),
    }
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use std::collections::BTreeMap;
    use usnm_ocr_contract::{
        boinc::sha256,
        qwen::{Outcome, Reading, PROMPT_VERSION, VERSION},
    };

    pub(crate) fn write(dir: &Path, tag: &str, texts: &[(&str, &str)]) -> Vec<PathBuf> {
        write_crops(dir, tag, texts, None)
    }

    /// `write`, with the manifest saying the unit has `crops` crops when given
    /// (a unit of more crops than the local job cuts).
    pub(crate) fn write_crops(
        dir: &Path,
        tag: &str,
        texts: &[(&str, &str)],
        crops: Option<u32>,
    ) -> Vec<PathBuf> {
        let tmp = dir.join(format!("unit_{tag}"));
        let unit = dir.join(format!("q_{tag}"));
        crate::quality::work::tests::unit(&unit);
        let j = crate::qwen::stage::local_unit(
            &unit.join("page.jpg"),
            &unit.join("loc.xml"),
            &tmp,
            crate::qwen::stage::tests::engine(),
            1,
            4,
            600,
            4,
        )
        .unwrap();
        let readings = Readings {
            refused: Vec::new(),
            v: VERSION,
            job_id: j.id.clone(),
            device: "cuda".into(),
            diag: BTreeMap::new(),
            model: Some("qwen3-vl-8b-q4km".into()),
            outcome: Outcome::Ok,
            prompt_version: PROMPT_VERSION,
            readings: texts
                .iter()
                .map(|(id, t)| Reading {
                    id: id.to_string(),
                    ms: 1,
                    text: t.to_string(),
                    tokens: 3,
                })
                .collect(),
        };
        let rb = serde_json::to_vec(&readings).unwrap();
        let r = ResultManifest {
            v: VERSION,
            job_id: j.id,
            completed_at: "2026-10-14T00:00:00Z".into(),
            crops: crops.unwrap_or(j.crops.len() as u32),
            device: "cuda".into(),
            diag_bytes: 4,
            diag_sha256: sha256(b"diag"),
            engine: j.engine,
            engine_ms: 5,
            gpu_mem_peak_mib: None,
            host: Default::default(),
            load_ms: 1,
            model: Some("qwen3-vl-8b-q4km".into()),
            outcome: Outcome::Ok,
            peak_rss_kib: None,
            read: texts.len() as u32,
            readings_bytes: rb.len() as u64,
            readings_sha256: sha256(&rb),
            unit_error: None,
        };
        let files: Vec<PathBuf> = ["rd", "r", "d"]
            .iter()
            .map(|n| dir.join(format!("usnm_qwen_x_{tag}_{n}")))
            .collect();
        std::fs::write(&files[0], rb).unwrap();
        std::fs::write(&files[1], serde_json::to_vec(&r).unwrap()).unwrap();
        std::fs::write(&files[2], "diag").unwrap();
        files
    }

    /// The staged job of `files`, with the crops `ids`.
    pub(crate) fn job_of(dir: &Path, tag: &str, files: &[PathBuf], ids: &[String]) -> PathBuf {
        let bytes = std::fs::read(dir.join(format!("unit_{tag}/qwen.json"))).unwrap();
        let mut job: qwen::Job = serde_json::from_slice(&bytes).unwrap();
        assert_eq!(job.id, load(files).unwrap().result.job_id);
        let like = job.crops[0].clone();
        job.crops = (ids.iter())
            .map(|id| qwen::Crop {
                id: id.clone(),
                ..like.clone()
            })
            .collect();
        let path = dir.join(format!("job_{tag}.json"));
        std::fs::write(&path, serde_json::to_vec(&job).unwrap()).unwrap();
        path
    }

    /// [`write`], with `refused` crops (#2168): a finished result that read `texts` and
    /// lists `refused` as failed alone, so the unit has both counts' crops. With
    /// `list_refused` false the crops are missing but not listed, which no result may be.
    fn write_partial(
        dir: &Path,
        tag: &str,
        texts: &[(&str, &str)],
        refused: &[&str],
        list_refused: bool,
    ) -> Vec<PathBuf> {
        let files = write(dir, tag, texts);
        let mut readings: Readings =
            serde_json::from_slice(&std::fs::read(&files[0]).unwrap()).unwrap();
        if list_refused {
            readings.refused = refused.iter().map(|s| s.to_string()).collect();
        }
        let rb = serde_json::to_vec(&readings).unwrap();
        let mut r: ResultManifest =
            serde_json::from_slice(&std::fs::read(&files[1]).unwrap()).unwrap();
        r.crops = (texts.len() + refused.len()) as u32;
        r.readings_bytes = rb.len() as u64;
        r.readings_sha256 = sha256(&rb);
        std::fs::write(&files[0], rb).unwrap();
        std::fs::write(&files[1], serde_json::to_vec(&r).unwrap()).unwrap();
        files
    }

    #[test]
    fn a_crop_refused_on_both_sides_is_left_out_and_the_rest_agree() {
        let tmp = tempfile::tempdir().unwrap();
        let read = [("c1", "erste Zeile"), ("c3", "dritte Zeile")];
        let a = load(&write_partial(tmp.path(), "a", &read, &["c2"], true)).unwrap();
        let b = load(&write_partial(tmp.path(), "b", &read, &["c2"], true)).unwrap();
        let (crops, verdict) = qwen::agree(&a.result, &a.readings, &b.result, &b.readings, 0.9);
        assert!(verdict.is_ok(), "{verdict:?}");
        // The refused crop is in no agreement: it was never read.
        assert!(crops.iter().all(|c| c.id != "c2"));
        assert_eq!(crops.len(), 2);
    }

    #[test]
    fn a_crop_refused_by_one_host_and_read_by_the_other_fails_the_pair() {
        let tmp = tempfile::tempdir().unwrap();
        let a = load(&write_partial(
            tmp.path(),
            "a",
            &[("c1", "erste Zeile"), ("c3", "dritte Zeile")],
            &["c2"],
            true,
        ))
        .unwrap();
        let b = load(&write_crops(
            tmp.path(),
            "b",
            &[
                ("c1", "erste Zeile"),
                ("c2", "zweite Zeile"),
                ("c3", "dritte Zeile"),
            ],
            Some(3),
        ))
        .unwrap();
        let (_, verdict) = qwen::agree(&a.result, &a.readings, &b.result, &b.readings, 0.9);
        // The refusal is caught first: a refused crop is no blank reading (#2168).
        assert_eq!(verdict.unwrap_err(), "c2: refused by one host only");
    }

    #[test]
    fn crop_consensus_never_takes_a_blank_for_a_refusal() {
        // Host a refused c2; host b answered it blank. crop-consensus-v2 reads an absent crop
        // as blank, so without the refusal check the pair would agree on c1 and c3 (#2168).
        let tmp = tempfile::tempdir().unwrap();
        let a = load(&write_partial(
            tmp.path(),
            "a",
            &[("c1", "erste Zeile hier"), ("c3", "dritte Zeile hier")],
            &["c2"],
            true,
        ))
        .unwrap();
        let b = load(&write_crops(
            tmp.path(),
            "b",
            &[
                ("c1", "erste Zeile hier"),
                ("c2", ""),
                ("c3", "dritte Zeile hier"),
            ],
            Some(3),
        ))
        .unwrap();
        let judged = super::super::consensus::judge(
            &a,
            &b,
            super::super::consensus::Params::IN_RULE,
            Ok(()),
        );
        assert_eq!(judged.verdict.unwrap_err(), "c2: refused by one host only");
    }

    #[test]
    fn a_missing_crop_that_is_not_listed_as_refused_is_refused() {
        let tmp = tempfile::tempdir().unwrap();
        let read = [("c1", "erste Zeile"), ("c3", "dritte Zeile")];
        assert!(load(&write_partial(tmp.path(), "listed", &read, &["c2"], true)).is_ok());
        let err = load(&write_partial(
            tmp.path(),
            "unlisted",
            &read,
            &["c2"],
            false,
        ))
        .err()
        .unwrap();
        assert!(format!("{err:#}").contains("outcome does not match the readings"));
    }

    #[test]
    fn loop_bits_follow_the_readings_past_a_refused_crop() {
        let tmp = tempfile::tempdir().unwrap();
        let mut l = load(&write_partial(
            tmp.path(),
            "l",
            &[("c1", "erste Zeile"), ("c3", "dritte Zeile")],
            &["c2"],
            true,
        ))
        .unwrap();
        // The app sets bit 1 for the second reading (c3), not for job crop 1 (c2).
        l.readings
            .diag
            .insert("repetition_loop_crop_bits".into(), "02".into());
        let sides = super::super::consensus::sides(&l);
        assert!(sides["c3"].looped && !sides["c1"].looped);
    }

    // The empty-return guard (#1919).

    fn loaded(texts: &[(String, String)], loop_bits: Option<&str>) -> Loaded {
        let tmp = tempfile::tempdir().unwrap();
        let mut l = load(&write_crops(
            tmp.path(),
            "g",
            &borrow(texts),
            Some(texts.len() as u32),
        ))
        .unwrap();
        if let Some(bits) = loop_bits {
            l.readings
                .diag
                .insert("repetition_loop_crop_bits".into(), bits.into());
        }
        l
    }

    fn borrow(v: &[(String, String)]) -> Vec<(&str, &str)> {
        v.iter().map(|(a, b)| (a.as_str(), b.as_str())).collect()
    }

    /// `n` crops of which the first `empty` read blank.
    fn crops(n: usize, empty: usize) -> Vec<(String, String)> {
        (0..n)
            .map(|i| {
                let text = if i < empty {
                    " \n\t ".to_string()
                } else {
                    format!("word{i} more")
                };
                (format!("c{i:03}"), text)
            })
            .collect()
    }

    /// LoC blank flags for crops `blank` of `texts`.
    fn loc(texts: &[(String, String)], blank: impl Fn(usize) -> bool) -> BTreeMap<String, bool> {
        texts
            .iter()
            .enumerate()
            .map(|(i, (id, _))| (id.clone(), blank(i)))
            .collect()
    }

    #[test]
    fn nine_percent_empty_passes_and_eleven_is_invalid() {
        for (empty, invalid) in [(9, false), (10, false), (11, true)] {
            let c = count_empty(&loaded(&crops(100, empty), None), None);
            assert_eq!((c.crops, c.empty, c.looped), (100, empty, 0));
            assert_eq!(c.too_empty(), invalid, "{empty} of 100");
        }
    }

    #[test]
    fn crops_loc_has_blank_are_left_out_of_both_sides() {
        // 100 crops, 12 read blank: 12%, invalid on its own.
        let texts = crops(100, 12);
        let l = loaded(&texts, None);
        assert!(count_empty(&l, None).too_empty());
        // LoC is blank for five of the empty ones: 7 of 95 is 7.4%.
        let c = count_empty(&l, Some(&loc(&texts, |i| i < 5)));
        assert_eq!((c.empty, c.loc_blank, c.counted()), (7, 5, 95));
        assert!(c.loc_known && !c.too_empty());
        // LoC blank on crops that were read leaves the share of the rest: 12 of 90.
        let c = count_empty(&l, Some(&loc(&texts, |i| i >= 90)));
        assert_eq!((c.empty, c.loc_blank, c.counted()), (12, 10, 90));
        assert!(c.too_empty());
        // LoC blank everywhere leaves nothing to count.
        let c = count_empty(&l, Some(&loc(&texts, |_| true)));
        assert_eq!((c.empty, c.counted()), (0, 0));
        assert!(!c.too_empty());
    }

    #[test]
    fn looped_crops_are_not_empty() {
        let mut texts = crops(10, 0);
        texts[1].1 = "[?] ".repeat(40);
        let c = count_empty(&loaded(&texts, Some("01")), None);
        assert_eq!((c.empty, c.looped), (0, 2));
        assert!(!c.too_empty());
        texts[3].1 = String::new();
        texts[5].1 = String::new();
        let c = count_empty(&loaded(&texts, None), None);
        assert_eq!((c.empty, c.looped), (2, 1));
        assert!(c.too_empty());
    }

    #[test]
    fn check_judges_an_empty_heavy_return_on_its_own() {
        let tmp = tempfile::tempdir().unwrap();
        let keep = tmp.path().join("seen");
        let bad = write_crops(tmp.path(), "bad", &borrow(&crops(20, 3)), Some(20));
        let err = check_with(&bad, Some(&keep), Guard::default()).unwrap_err();
        assert!(format!("{err}").contains("3 of 20 counted crops"), "{err}");
        // The invalid result is still kept, and is not a transient failure.
        assert!(keep.join("usnm_qwen_x_bad_r/readings.json").exists());
        assert!(err
            .downcast_ref::<super::super::retain::CaptureError>()
            .is_none());
        assert!(check(&bad, None).is_err());
        let good = write_crops(tmp.path(), "good", &borrow(&crops(20, 2)), Some(20));
        check_with(&good, Some(&keep), Guard::default()).unwrap();
    }

    #[test]
    fn a_39_percent_empty_return_is_invalid_before_any_pairing() {
        // WU 54155's pattern: init rejects the return, so page-v1 settling
        // never sees it as a result to settle.
        let tmp = tempfile::tempdir().unwrap();
        let texts = crops(100, 39);
        let files = write_crops(tmp.path(), "wu", &borrow(&texts), Some(100));
        let err = check_with(&files, None, Guard::default()).unwrap_err();
        assert!(
            format!("{err}").contains("39 of 100 counted crops"),
            "{err}"
        );
    }

    #[cfg(unix)]
    #[test]
    fn a_project_relative_job_path_is_found_from_another_directory() {
        use std::os::unix::fs::PermissionsExt as _;
        let tmp = tempfile::tempdir().unwrap();
        let project = tmp.path().join("project");
        std::fs::create_dir_all(project.join("bin")).unwrap();
        std::fs::create_dir_all(project.join("download/ab")).unwrap();
        std::fs::write(project.join("download/ab/job_qwen_json"), b"{}").unwrap();
        let tool = project.join("bin/dir_hier_path");
        std::fs::write(&tool, "#!/bin/sh\necho download/ab/job_qwen_json\n").unwrap();
        std::fs::set_permissions(&tool, std::fs::Permissions::from_mode(0o755)).unwrap();
        // The test's own working directory is not the project, as under the validator.
        let relative = Path::new("target").join("ignored");
        assert!(project_job_file(&relative, &"0".repeat(64)).is_none());
        assert_eq!(
            project_job_file(&project, &"0".repeat(64)),
            Some(
                project
                    .canonicalize()
                    .unwrap()
                    .join("download/ab/job_qwen_json")
            )
        );
    }

    #[test]
    fn check_reads_loc_blank_crops_from_the_units_job() {
        let tmp = tempfile::tempdir().unwrap();
        let texts = crops(20, 3);
        let files = write_crops(tmp.path(), "loc", &borrow(&texts), Some(20));
        let job_id = load(&files).unwrap().result.job_id;
        let job_file = tmp.path().join("unit_loc").join("qwen.json");
        let mut job: qwen::Job =
            serde_json::from_slice(&std::fs::read(&job_file).unwrap()).unwrap();
        // A job of this result's identity whose LoC text is blank on the three blank crops.
        job.id = job_id.clone();
        job.crops = texts
            .iter()
            .enumerate()
            .map(|(i, (id, _))| qwen::Crop {
                rect: [0, 0, 10, 10],
                id: id.clone(),
                loc_text: if i < 3 { "  ".into() } else { "words".into() },
                stratum: "s".into(),
            })
            .collect();
        let path = tmp.path().join("job.json");
        std::fs::write(&path, serde_json::to_vec(&job).unwrap()).unwrap();
        let map = loc_blank_crops(&staged_job(&path, &job_id).unwrap());
        assert_eq!(map.values().filter(|b| **b).count(), 3);
        let guard = Guard {
            job: Some(&path),
            project: None,
        };
        check_with(&files, None, guard).unwrap();
        assert!(check_with(&files, None, Guard::default()).is_err());
        assert!(staged_job(&path, &"0".repeat(64)).is_err());
    }

    #[cfg(unix)]
    #[test]
    fn project_job_file_resolves_relative_paths_from_outside_the_project() {
        use std::os::unix::fs::PermissionsExt;

        let tmp = tempfile::tempdir().unwrap();
        let project = tmp.path().join("project");
        let bin = project.join("bin");
        let download = project.join("download");
        std::fs::create_dir_all(&bin).unwrap();
        std::fs::create_dir_all(&download).unwrap();
        let job_id = "a".repeat(64);
        let job_file = download.join(format!("{job_id}_qwen_json"));
        std::fs::write(&job_file, "{}").unwrap();

        let dir_hier_path = bin.join("dir_hier_path");
        std::fs::write(
            &dir_hier_path,
            format!("#!/bin/sh\nprintf '%s\\n' 'download/{job_id}_qwen_json'\n"),
        )
        .unwrap();
        std::fs::set_permissions(&dir_hier_path, std::fs::Permissions::from_mode(0o755)).unwrap();

        assert_eq!(project_job_file(&project, &job_id), Some(job_file));
    }

    #[test]
    fn keeps_results_and_logs_pairs() {
        let tmp = tempfile::tempdir().unwrap();
        let a = write(
            tmp.path(),
            "a",
            &[
                ("c01", "one two three four"),
                ("c02", "five six seven eight"),
            ],
        );
        let b = write(
            tmp.path(),
            "b",
            &[
                ("c01", "one two three five"),
                ("c02", "five six seven eight"),
            ],
        );
        let keep = tmp.path().join("seen");
        check(&a, Some(&keep)).unwrap();
        assert!(keep.join("usnm_qwen_x_a_r/readings.json").exists());
        let log = tmp.path().join("pairs.jsonl");
        compare(&a, &b, 0.7, Some(&log), None).unwrap();
        assert!(compare(&a, &b, 0.9, Some(&log), None).is_err());
        let lines: Vec<serde_json::Value> = std::fs::read_to_string(&log)
            .unwrap()
            .lines()
            .map(|l| serde_json::from_str(l).unwrap())
            .collect();
        assert_eq!(lines.len(), 2);
        assert_eq!(lines[0]["crops"][0]["dice"], 0.75);
        assert_eq!(lines[1]["agree"], false);
        // The strict rule's log line keeps the shape every reader of it knows.
        assert!(lines[0].get("rule").is_none() && lines[0].get("crop_states").is_none());
        std::fs::write(&a[0], "tampered").unwrap();
        assert!(check(&a, None).is_err());
    }

    const LONG_A: &str = "the evening paper printed the news of the harbour and the market today";
    const LONG_B: &str =
        "five ships came into port on tuesday with grain and timber from the north";

    #[test]
    fn a_benchmark_bundle_pair_is_judged_but_leaves_nothing_behind() {
        let tmp = tempfile::tempdir().unwrap();
        let texts = |doc_a: &str, doc_b: &str| {
            [
                (format!("{doc_a}:c01"), LONG_A.to_string()),
                (format!("{doc_b}:c02"), LONG_B.to_string()),
            ]
        };
        let write_owned = |tag: &str, t: &[(String, String)]| {
            let refs: Vec<(&str, &str)> = t.iter().map(|(a, b)| (a.as_str(), b.as_str())).collect();
            let files = write(tmp.path(), tag, &refs);
            // A bundle result lists exactly the crops it read.
            let mut r: ResultManifest =
                serde_json::from_slice(&std::fs::read(&files[1]).unwrap()).unwrap();
            r.crops = r.read;
            std::fs::write(&files[1], serde_json::to_vec(&r).unwrap()).unwrap();
            files
        };
        let sample = texts(
            "sample-synthetic-public_public-001",
            "sample-synthetic-public_public-002",
        );
        let legacy = texts(
            &format!("benchmark-{}", "a".repeat(64)),
            &format!("benchmark-{}", "b".repeat(64)),
        );
        let loc = texts(
            "sn85055101_1917-04-03_ed-1_seq-3",
            "sn85055101_1917-04-03_ed-1_seq-4",
        );
        for (tag, t, benchmark) in [
            ("s", &sample, true),
            ("l", &legacy, true),
            ("p", &loc, false),
        ] {
            let a = write_owned(&format!("{tag}a"), t);
            let b = write_owned(&format!("{tag}b"), t);
            assert_eq!(is_benchmark(&load(&a).unwrap()), benchmark, "{tag}");
            let dir = tmp.path().join(format!("qwen-{tag}"));
            let (seen, log, pages, states) = (
                dir.join("seen"),
                dir.join("pairs.jsonl"),
                dir.join("pages"),
                dir.join("crop-states"),
            );
            check(&a, Some(&seen)).unwrap();
            check(&b, Some(&seen)).unwrap();
            let ids = t.each_ref().map(|(id, _)| id.clone());
            let job = job_of(tmp.path(), &format!("{tag}a"), &a, &ids);
            for rule in [Rule::StrictV1, Rule::CropConsensusV2] {
                compare_with(
                    &a,
                    &b,
                    Compare {
                        min_dice: 0.7,
                        rule,
                        bundle_verdict: BundleVerdict::PageV1,
                        log: Some(&log),
                        pages: Some(&pages),
                        crop_states: Some(&states),
                        guard_job: Some(&job),
                    },
                )
                .unwrap();
            }
            for kept in [&seen, &log, &pages, &states] {
                assert_eq!(kept.exists(), !benchmark, "{tag}: {}", kept.display());
            }
        }
        // Under page-v1 a benchmark bundle that agrees on most pages settles, in memory only.
        let mixed: Vec<(String, String)> = (0..4)
            .map(|i| {
                (
                    format!("sample-synthetic-public_public-00{i}:c01"),
                    if i % 2 == 0 { LONG_A } else { LONG_B }.to_string(),
                )
            })
            .collect();
        let mut off = mixed.clone();
        off[3].1 = "nothing alike here at all".into();
        let (a, b) = (write_owned("ma", &mixed), write_owned("mb", &off));
        let ids: Vec<String> = mixed.iter().map(|(id, _)| id.clone()).collect();
        let job = job_of(tmp.path(), "ma", &a, &ids);
        let dir = tmp.path().join("qwen-mixed");
        for (verdict, settles) in [(BundleVerdict::Unit, false), (BundleVerdict::PageV1, true)] {
            for rule in [Rule::StrictV1, Rule::CropConsensusV2] {
                let got = compare_with(
                    &a,
                    &b,
                    Compare {
                        min_dice: 0.7,
                        rule,
                        bundle_verdict: verdict,
                        log: Some(&dir.join("pairs.jsonl")),
                        pages: Some(&dir.join("pages")),
                        crop_states: Some(&dir.join("crop-states")),
                        guard_job: Some(&job),
                    },
                );
                assert_eq!(got.is_ok(), settles, "{verdict:?} {rule:?}");
            }
        }
        assert!(!dir.exists());
        // A pair still has to agree: a benchmark bundle is judged like any other.
        let other = [
            (sample[0].0.clone(), "nothing alike here".to_string()),
            (sample[1].0.clone(), LONG_B.to_string()),
        ];
        let a = write_owned("da", &sample);
        let b = write_owned("db", &other);
        assert!(compare(&a, &b, 0.7, None, None).is_err());
    }

    /// Pages of 64 and 4 crops: one page that agrees is half of the pages, however few crops it
    /// holds, and in a small unit that is enough. So are half of the crops with no page agreeing.
    #[test]
    fn a_small_benchmark_unit_settles_by_its_pages_or_by_its_crops() {
        let tmp = tempfile::tempdir().unwrap();
        // `other(page, crop)` says whether the host reads that crop unlike the first host.
        let host = |tag: &str, pages: [usize; 2], other: &dyn Fn(usize, usize) -> bool| {
            let texts: Vec<(String, &str)> = (pages.iter().enumerate())
                .flat_map(|(p, n)| (0..*n).map(move |c| (p, c)))
                .map(|(p, c)| {
                    let id = format!("sample-synthetic-public_public-00{p}:c{c:03}");
                    (id, if other(p, c) { LONG_B } else { LONG_A })
                })
                .collect();
            let refs: Vec<(&str, &str)> = texts.iter().map(|(i, t)| (i.as_str(), *t)).collect();
            write_crops(tmp.path(), tag, &refs, Some(refs.len() as u32))
        };
        let settles = |a: &[PathBuf], b: &[PathBuf]| {
            let ids: Vec<String> = (load(a).unwrap().readings.readings.iter())
                .map(|r| r.id.clone())
                .collect();
            let job = job_of(tmp.path(), "small", a, &ids);
            [Rule::StrictV1, Rule::StrictV2, Rule::CropConsensusV2].map(|rule| {
                let opts = Compare {
                    min_dice: 0.7,
                    rule,
                    bundle_verdict: BundleVerdict::PageV1,
                    log: None,
                    pages: Some(tmp.path()),
                    crop_states: Some(tmp.path()),
                    guard_job: Some(&job),
                };
                compare_with(a, b, opts).is_ok()
            })
        };
        let small = host("small", [64, 4], &|_, _| false);
        let page = host("page", [64, 4], &|p, c| p == 0 && c < 40);
        assert_eq!(settles(&small, &page), [true; 3]);
        let crops = host("crops", [64, 4], &|_, c| c == 0);
        assert_eq!(settles(&small, &crops), [true; 3]);
        let neither = host("neither", [64, 4], &|_, c| c < 40);
        assert_eq!(settles(&small, &neither), [false; 3]);
        // Above 256 crops only the crops count.
        let long = host("long", [256, 4], &|_, _| false);
        let page = host("long-page", [256, 4], &|p, c| p == 0 && c < 200);
        assert_eq!(settles(&long, &page), [false; 3]);
    }

    /// Under `crop-consensus-v2` a benchmark unit is counted by that rule's own states.
    #[test]
    fn a_benchmark_unit_under_consensus_counts_only_the_crops_that_rule_passes() {
        let tmp = tempfile::tempdir().unwrap();
        let looped = "the same words again ".repeat(60);
        // `n` crops on pages of `page` crops each.
        let unit = |tag: &str,
                    (n, page): (usize, usize),
                    a: &dyn Fn(usize) -> String,
                    b: &dyn Fn(usize) -> String| {
            let ids: Vec<String> = (0..n)
                .map(|i| format!("sample-synthetic-public_public-{:03}:c{i:03}", i / page))
                .collect();
            let host = |side: &str, text: &dyn Fn(usize) -> String| {
                let texts: Vec<String> = (0..n).map(text).collect();
                let refs: Vec<(&str, &str)> = (ids.iter().zip(&texts))
                    .map(|(i, t)| (i.as_str(), t.as_str()))
                    .collect();
                write_crops(tmp.path(), &format!("{tag}-{side}"), &refs, Some(n as u32))
            };
            let (a, b) = (host("a", a), host("b", b));
            let job = job_of(tmp.path(), &format!("{tag}-a"), &a, &ids);
            let opts = Compare {
                min_dice: 0.7,
                rule: Rule::CropConsensusV2,
                bundle_verdict: BundleVerdict::PageV1,
                log: None,
                pages: Some(tmp.path()),
                crop_states: Some(tmp.path()),
                guard_job: Some(&job),
            };
            compare_with(&a, &b, opts).map_err(|e| e.to_string())
        };
        let settles = |tag: &str, a: &dyn Fn(usize) -> String, b: &dyn Fn(usize) -> String| {
            unit(tag, (300, 300), a, b)
        };
        let first = |n: usize, then: &str| {
            let then = then.to_owned();
            move |i: usize| {
                if i < n {
                    then.clone()
                } else {
                    LONG_A.to_owned()
                }
            }
        };
        // Identical on both sides, and looped.
        settles("looped", &first(300, &looped), &first(300, &looped)).unwrap_err();
        settles("mostly", &first(200, &looped), &first(200, &looped)).unwrap_err();
        settles("some", &first(100, &looped), &first(100, &looped)).unwrap();
        // Blank on both sides: no vote either way.
        settles("blank", &first(200, ""), &first(200, "")).unwrap();
        settles("all-blank", &first(300, ""), &first(300, "")).unwrap_err();
        // Read differently.
        settles("differ", &first(200, LONG_A), &first(200, LONG_B)).unwrap_err();
        settles("few", &first(100, LONG_A), &first(100, LONG_B)).unwrap();
        // A unit that also settles by its pages: 3 pages of 2 crops. A page with a looped crop does
        // not count, nor one with no text, however alike the two readings are.
        let pages =
            |tag: &str, n: usize, text: &str| unit(tag, (6, 2), &first(n, text), &first(n, text));
        pages("pages-looped", 6, &looped).unwrap_err();
        pages("pages-mostly-looped", 4, &looped).unwrap_err();
        pages("pages-some-looped", 2, &looped).unwrap();
        // One page looped and one without a word: neither counts.
        let no_words = |i: usize| {
            if i < 2 {
                looped.clone()
            } else {
                "* * *".to_owned()
            }
        };
        unit("pages-no-words", (4, 2), &no_words, &no_words).unwrap_err();
        // A page of 2 crops alike in their characters but not in their words, beside a page of 4
        // read differently: the first counts, and is half of the pages.
        let uneven = |tag: &str, other: &str| {
            let host = |side: &str, small: &str, large: &str| {
                let texts: Vec<(String, &str)> = (0..6)
                    .map(|i| {
                        let (page, text) = if i < 2 { (0, small) } else { (1, large) };
                        let id = format!("sample-synthetic-public_public-{page:03}:c{i:03}");
                        (id, text)
                    })
                    .collect();
                let refs: Vec<(&str, &str)> = texts.iter().map(|(i, t)| (&**i, *t)).collect();
                let files = write_crops(tmp.path(), &format!("{tag}-{side}"), &refs, Some(6));
                (files, texts.into_iter().map(|t| t.0).collect::<Vec<_>>())
            };
            let (a, ids) = host("a", "abcdefghij klmnopqrst", LONG_A);
            let (b, _) = host("b", other, LONG_B);
            let job = job_of(tmp.path(), &format!("{tag}-a"), &a, &ids);
            let opts = Compare {
                min_dice: 0.7,
                rule: Rule::CropConsensusV2,
                bundle_verdict: BundleVerdict::PageV1,
                log: None,
                pages: Some(tmp.path()),
                crop_states: Some(tmp.path()),
                guard_job: Some(&job),
            };
            compare_with(&a, &b, opts).map_err(|e| e.to_string())
        };
        uneven("pages-characters", "abcdefghix klmnopqrsx").unwrap();
        uneven("pages-unlike", "zyxwvutsrq ponmlkjihg").unwrap_err();
    }

    /// `files` as a result that ran out of time.
    fn timed_out(files: Vec<PathBuf>) -> Vec<PathBuf> {
        let mut readings: Readings =
            serde_json::from_slice(&std::fs::read(&files[0]).unwrap()).unwrap();
        readings.outcome = Outcome::Timeout;
        let rb = serde_json::to_vec(&readings).unwrap();
        let mut r: ResultManifest =
            serde_json::from_slice(&std::fs::read(&files[1]).unwrap()).unwrap();
        r.outcome = Outcome::Timeout;
        r.readings_bytes = rb.len() as u64;
        r.readings_sha256 = sha256(&rb);
        std::fs::write(&files[0], rb).unwrap();
        std::fs::write(&files[1], serde_json::to_vec(&r).unwrap()).unwrap();
        files
    }

    /// A benchmark pair is held to the crops of its staged job, whatever the two hosts say.
    #[test]
    fn a_benchmark_pair_settles_only_with_the_crops_of_its_staged_job() {
        let tmp = tempfile::tempdir().unwrap();
        let ids: Vec<String> = (0..300)
            .map(|i| format!("sample-synthetic-public_public-{:03}:c{i:03}", i / 60))
            .collect();
        let host = |tag: &str, texts: &[(&str, &str)], outcome: Outcome, crops: usize| {
            let files = write_crops(tmp.path(), tag, texts, Some(crops as u32));
            if outcome == Outcome::Ok {
                files
            } else {
                timed_out(files)
            }
        };
        let texts =
            |n: usize| -> Vec<(&str, &str)> { ids[..n].iter().map(|id| (&**id, LONG_A)).collect() };
        let whole = host("whole", &texts(300), Outcome::Ok, 300);
        let job = job_of(tmp.path(), "whole", &whole, &ids);
        let judge = |a: &[PathBuf], b: &[PathBuf], job: Option<&Path>, bundle_verdict| {
            let opts = Compare {
                min_dice: 0.7,
                rule: Rule::StrictV1,
                bundle_verdict,
                log: None,
                pages: Some(tmp.path()),
                crop_states: None,
                guard_job: job,
            };
            compare_with(a, b, opts).map_err(|e| {
                let retry = e.downcast_ref::<StagedJobError>().is_some();
                format!("{}{e}", if retry { "retry: " } else { "" })
            })
        };
        let both = [BundleVerdict::Unit, BundleVerdict::PageV1];
        for v in both {
            judge(&whole, &whole, Some(&job), v).unwrap();
            // Without its job, or with another unit's, a pair stays open: one that was asked for
            // is looked for again.
            let missing = tmp.path().join("no-such-job.json");
            let mut other: qwen::Job =
                serde_json::from_slice(&std::fs::read(&job).unwrap()).unwrap();
            other.id = "0".repeat(64);
            let other_path = tmp.path().join("other.json");
            std::fs::write(&other_path, serde_json::to_vec(&other).unwrap()).unwrap();
            for job in [None, Some(missing.as_path()), Some(other_path.as_path())] {
                let err = judge(&whole, &whole, job, v).unwrap_err();
                assert!(err.contains("staged job"), "{err}");
                assert_eq!(err.starts_with("retry: "), job.is_some(), "{err}");
            }
            // Two matching results made with something else than the job asks for.
            let staged: qwen::Job = serde_json::from_slice(&std::fs::read(&job).unwrap()).unwrap();
            let changed = |change: &dyn Fn(&mut qwen::Job)| {
                let mut other = staged.clone();
                change(&mut other);
                let path = tmp.path().join("changed.json");
                std::fs::write(&path, serde_json::to_vec(&other).unwrap()).unwrap();
                judge(&whole, &whole, Some(&path), v).unwrap_err()
            };
            let err = changed(&|j| j.engine.image = format!("sha256:{}", "1".repeat(64)));
            assert!(err.contains("another engine"), "{err}");
            let err = changed(&|j| j.prompt_version += 1);
            assert!(err.contains("prompt version"), "{err}");
            let err = changed(&|j| j.model = Some("another-model".into()));
            assert!(err.contains("not its job's model"), "{err}");
            // Two results that both say the unit has 200 crops.
            let few = host("few", &texts(200), Outcome::Ok, 200);
            let err = judge(&few, &few, Some(&job), v).unwrap_err();
            assert!(err.contains("200 crops, its job has 300"), "{err}");
            // Two that agree on a crop the job does not have.
            let mut swapped = texts(300);
            swapped[7].0 = "sample-synthetic-public_public-000:c999";
            let swapped = host("swapped", &swapped, Outcome::Ok, 300);
            let err = judge(&swapped, &swapped, Some(&job), v).unwrap_err();
            assert!(err.contains("not a crop of the job"), "{err}");
        }
        // Two hosts that both ran out of time agree as they did, in a unit of up to 256 crops.
        let partial = host("partial", &texts(10), Outcome::Timeout, 20);
        let small = job_of(tmp.path(), "partial", &partial, &ids[..20]);
        for v in both {
            judge(&partial, &partial, Some(&small), v).unwrap();
        }
    }

    /// Two results that name their crops as no benchmark does are still held to the benchmark job
    /// they were sent, and neither they nor their pair leave a record.
    #[test]
    fn a_benchmark_job_is_known_by_its_source_whatever_ids_the_results_give() {
        let tmp = tempfile::tempdir().unwrap();
        let ids: Vec<String> = (0..32).map(|i| format!("c{i:03}")).collect();
        let texts: Vec<(&str, &str)> = ids.iter().map(|id| (&**id, LONG_A)).collect();
        let files = write_crops(tmp.path(), "bare", &texts, Some(32));
        assert!(!is_benchmark(&load(&files).unwrap()));
        let own: Vec<String> = (0..32)
            .map(|i| format!("sample-synthetic-public_public-000:c{i:03}"))
            .collect();
        let path = job_of(tmp.path(), "bare", &files, &own);
        let mut job: qwen::Job = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        job.input.source = format!("benchmark:{}", "0".repeat(64));
        std::fs::write(&path, serde_json::to_vec(&job).unwrap()).unwrap();
        let (kept, log) = (tmp.path().join("kept"), tmp.path().join("pairs.jsonl"));
        for bundle_verdict in [BundleVerdict::Unit, BundleVerdict::PageV1] {
            let opts = Compare {
                min_dice: 0.7,
                rule: Rule::StrictV1,
                bundle_verdict,
                log: Some(&log),
                pages: Some(&kept),
                crop_states: None,
                guard_job: Some(&path),
            };
            let err = compare_with(&files, &files, opts).unwrap_err().to_string();
            assert!(err.contains("not a crop of the job"), "{err}");
        }
        let guard = Guard {
            job: Some(&path),
            project: None,
        };
        check_with(&files, Some(&kept), guard).unwrap();
        assert!(!kept.exists() && !log.exists());
        // A lookup that fails is tried again, before anything is kept: the ids alone would pass
        // these results as production.
        let (gone, project) = (tmp.path().join("gone.json"), tmp.path().join("no-project"));
        for (job, project) in [
            (Some(gone.as_path()), None),
            (None, Some(project.as_path())),
        ] {
            let guard = Guard { job, project };
            let err = check_with(&files, Some(&kept), guard).unwrap_err();
            assert!(err.downcast_ref::<StagedJobError>().is_some(), "{err}");
            let err = resolve_page_rule(&files, Rule::StrictV1, false, job, project).unwrap_err();
            assert!(err.downcast_ref::<StagedJobError>().is_some(), "{err}");
        }
        assert!(!kept.exists() && !log.exists());
    }

    /// A crop read as blank is as good as no reading to the strict rule, so a long pair whose
    /// strict verdict passes still needs both results to account for the same crops.
    #[test]
    fn a_long_pair_the_strict_rule_passes_still_needs_the_same_crops() {
        let tmp = tempfile::tempdir().unwrap();
        let ids: Vec<String> = (0..300)
            .map(|i| format!("sample-synthetic-public_public-000:c{i:03}"))
            .collect();
        let blank = |i: usize| (100..103).contains(&i);
        let text = |i: usize| if blank(i) { "" } else { LONG_A };
        let texts: Vec<(&str, &str)> = (0..300).map(|i| (ids[i].as_str(), text(i))).collect();
        let a = write_crops(tmp.path(), "a", &texts, Some(300));
        let job = job_of(tmp.path(), "a", &a, &ids);
        let settles = |a: &[PathBuf], b: &[PathBuf]| {
            let opts = Compare {
                min_dice: 0.7,
                rule: Rule::StrictV1,
                bundle_verdict: BundleVerdict::PageV1,
                log: None,
                pages: Some(tmp.path()),
                crop_states: None,
                guard_job: Some(&job),
            };
            compare_with(a, b, opts).map_err(|e| e.to_string())
        };
        settles(&a, &a).unwrap();
        let without = |tag: &str, refused: &[usize]| {
            let kept: Vec<(&str, &str)> = (texts.iter().enumerate())
                .filter(|(i, _)| !refused.contains(i))
                .map(|(_, t)| *t)
                .collect();
            let refused: Vec<&str> = refused.iter().map(|i| ids[*i].as_str()).collect();
            write_partial(tmp.path(), tag, &kept, &refused, true)
        };
        // Two of 300 crops may be refused by one side alone, and a third may not.
        settles(&a, &without("two", &[100, 101])).unwrap();
        settles(&a, &without("three", &[100, 101, 102])).unwrap_err();
        // With 44 refused by both, the peer read 256 crops: too few to leave one more out.
        let both: Vec<usize> = (200..244).collect();
        let peer = without("both", &both);
        settles(&peer, &peer).unwrap();
        for more in [&[100][..], &[100, 101]] {
            let b = without("more", &[more, &both].concat());
            settles(&peer, &b).unwrap_err();
            settles(&b, &peer).unwrap_err();
        }
        // With 43, it read 257.
        let peer = without("both43", &both[..43]);
        let b = without("more43", &[&[100, 101], &both[..43]].concat());
        settles(&peer, &b).unwrap();
        // The blank crop under another crop's name.
        let mut swapped = texts.clone();
        swapped[100].0 = "sample-synthetic-public_public-000:c999";
        settles(&a, &write_crops(tmp.path(), "swapped", &swapped, Some(300))).unwrap_err();
        // Two results that ran out of time, of which one has no reading of the blank crop.
        let c = timed_out(write_crops(tmp.path(), "c", &texts[..299], Some(300)));
        let fewer = [&texts[..100], &texts[101..299]].concat();
        let d = timed_out(write_crops(tmp.path(), "d", &fewer, Some(300)));
        let err = settles(&c, &d).unwrap_err();
        assert!(err.contains("same crops"), "{err}");
    }

    /// The crops both hosts refused count towards a small unit's crops as well: seven agreeing
    /// crops of a page of 64 settle nothing because fifty others were not read.
    #[test]
    fn a_small_benchmark_unit_counts_the_crops_both_hosts_refused() {
        let tmp = tempfile::tempdir().unwrap();
        let id = |p: usize, c: usize| format!("sample-synthetic-public_public-00{p}:c{c:03}");
        let ids: Vec<String> = (0..4)
            .flat_map(|p| (0..64).map(move |c| id(p, c)))
            .collect();
        // Of each page, crops 0 to 49 are refused, and `same` of the other fourteen agree.
        let host = |tag: &str, refused: usize, same: usize, other: &'static str| {
            let of = |i: usize| i % 64;
            let texts: Vec<(&str, &str)> = (ids.iter().enumerate())
                .filter(|(i, _)| of(*i) >= refused)
                .map(|(i, id)| {
                    let text = if of(i) < refused + same {
                        LONG_A
                    } else {
                        other
                    };
                    (id.as_str(), text)
                })
                .collect();
            let left: Vec<&str> = (ids.iter().enumerate())
                .filter(|(i, _)| of(*i) < refused)
                .map(|(_, id)| id.as_str())
                .collect();
            write_partial(tmp.path(), tag, &texts, &left, true)
        };
        let settles = |a: &[PathBuf], b: &[PathBuf], tag: &str| {
            let job = job_of(tmp.path(), tag, a, &ids);
            [Rule::StrictV1, Rule::StrictV2].map(|rule| {
                let opts = Compare {
                    min_dice: 0.7,
                    rule,
                    bundle_verdict: BundleVerdict::PageV1,
                    log: None,
                    pages: Some(tmp.path()),
                    crop_states: None,
                    guard_job: Some(&job),
                };
                compare_with(a, b, opts).is_ok()
            })
        };
        let (a, b) = (host("a", 50, 7, LONG_A), host("b", 50, 7, LONG_B));
        assert_eq!(settles(&a, &b, "a"), [false; 2]);
        let (c, d) = (host("c", 10, 32, LONG_A), host("d", 10, 32, LONG_B));
        assert_eq!(settles(&c, &d, "c"), [true; 2]);
    }

    /// The pair's job is looked up in the project with no page rule as well.
    #[cfg(unix)]
    #[test]
    fn the_staged_job_is_found_without_a_page_rule() {
        let tmp = tempfile::tempdir().unwrap();
        let files = write_crops(tmp.path(), "a", &[("c01", "one two")], Some(1));
        let project = tmp.path().join("project");
        std::fs::create_dir_all(project.join("bin")).unwrap();
        let job = project.join("job.json");
        std::fs::copy(tmp.path().join("unit_a/qwen.json"), &job).unwrap();
        usnm_test_support::write_executable(
            project.join("bin/dir_hier_path"),
            "#!/bin/sh\necho job.json\n",
        )
        .unwrap();
        let (rule, found) =
            resolve_page_rule(&files, Rule::StrictV2, false, None, Some(&project)).unwrap();
        assert_eq!(rule, Rule::StrictV2);
        assert_eq!(
            found,
            Some(project.canonicalize().unwrap().join("job.json"))
        );
    }

    /// The host writes the job id, so it is held to the one in BOINC's file name before the
    /// staged job is looked up, and a wrong one is invalid, not a lookup to try again.
    #[test]
    fn a_result_that_names_another_job_than_it_was_assigned_is_invalid() {
        let tmp = tempfile::tempdir().unwrap();
        let files = write_crops(tmp.path(), "a", &[("c01", LONG_A)], Some(1));
        let own = load(&files).unwrap().result.job_id;
        let named = |id: &str, dir: &str| -> Vec<PathBuf> {
            let dir = tmp.path().join(dir);
            std::fs::create_dir_all(&dir).unwrap();
            (files.iter().enumerate())
                .map(|(i, f)| {
                    let to = dir.join(format!("usnm_qwen_{id}_0_r1234567_{i}"));
                    std::fs::copy(f, &to).unwrap();
                    to
                })
                .collect()
        };
        let (right, wrong) = (named(&own, "right"), named(&"b".repeat(64), "wrong"));
        // A project that can't be asked, which would be tried again.
        let project = tmp.path().join("no-project");
        let guard = Guard {
            job: None,
            project: Some(&project),
        };
        let resolve =
            |f: &[PathBuf]| resolve_page_rule(f, Rule::StrictV1, true, None, Some(&project));
        let kept = tmp.path().join("kept");
        for err in [
            check_with(&wrong, Some(&kept), guard).unwrap_err(),
            check_with(&wrong, Some(&kept), Guard::default()).unwrap_err(),
            resolve(&wrong).unwrap_err(),
            compare(&wrong, &right, 0.7, None, None).unwrap_err(),
            compare(&right, &wrong, 0.7, None, None).unwrap_err(),
        ] {
            assert!(err.downcast_ref::<StagedJobError>().is_none(), "{err}");
            assert!(err.to_string().contains("was assigned job"), "{err}");
        }
        assert!(!kept.exists());
        // The right one goes on to the lookup, and settles without one.
        for err in [
            check_with(&right, Some(&kept), guard).unwrap_err(),
            resolve(&right).unwrap_err(),
        ] {
            assert!(err.downcast_ref::<StagedJobError>().is_some(), "{err}");
        }
        compare(&right, &right, 0.7, None, None).unwrap();
    }

    /// Rewrites `files` as a result of `plan_class` run on `device`.
    fn as_backend(files: &[PathBuf], device: &str, plan_class: &str) {
        let mut readings: Readings =
            serde_json::from_slice(&std::fs::read(&files[0]).unwrap()).unwrap();
        readings.device = device.into();
        let rb = serde_json::to_vec(&readings).unwrap();
        let mut r: ResultManifest =
            serde_json::from_slice(&std::fs::read(&files[1]).unwrap()).unwrap();
        r.device = device.into();
        r.host.plan_class = Some(plan_class.into());
        r.readings_bytes = rb.len() as u64;
        r.readings_sha256 = sha256(&rb);
        std::fs::write(&files[0], rb).unwrap();
        std::fs::write(&files[1], serde_json::to_vec(&r).unwrap()).unwrap();
    }

    // The two crops of 25 that the Windows CUDA and Vulkan builds read differently on one RTX
    // 2060 SUPER (docs/notes/2026-12-31-qwen-cuda-vulkan-validation.md): one dot more in a
    // leader, and a word the Vulkan build broke at the line's end.
    const PROGRAM_CUDA: &str = "The commencement exercises will\nbe held at 8 o'clock this evening in\nPauahi Hall. President Hosmer\nhas arranged the following attrac-\ntive program:\nOverture—Festival ....... Hermann\nHawaiian Orchestra.\nInvocation ...................";
    const PROGRAM_VULKAN: &str = "The commencement exercises will\nbe held at 8 o'clock this evening in\nPauahi Hall. President Hosmer\nhas arranged the following attrac-\ntive program:\nOverture—Festival ....... Hermann\nHawaiian Orchestra.\nInvocation ..................";
    const MINES_CUDA: &str = "present pay roll of this company shows\nover 1,0.0 men at work and more being\nadded every week.—Douglas International.\nFrom reliable resources it is learned\nthat the ore bodies in the Calumet &\nPittsburg is enlarging as work pro-\ngresses, and that if stoping was started";
    const MINES_VULKAN: &str = "present pay roll of this company shows\nover 1,0.0 men at work and more being\nadded every week.—Douglas Interna-\ntional.\nFrom reliable resources it is learned\nthat the ore bodies in the Calumet &\nPittsburg is enlarging as work pro-\ngresses, and that if stoping was started";

    /// Homogeneous redundancy is off for `usnm_qwen`, so one unit can go to a CUDA host and a
    /// Vulkan host. No rule may refuse such a pair for its backends (#2314).
    #[test]
    fn a_cuda_and_a_vulkan_result_of_one_unit_validate_in_both_orders() {
        let tmp = tempfile::tempdir().unwrap();
        let result = |tag: &str, texts: &[(&str, &str)], device: &str, plan_class: &str| {
            let files = write_crops(tmp.path(), tag, texts, Some(texts.len() as u32));
            as_backend(&files, device, plan_class);
            check(&files, None).unwrap();
            files
        };
        let cuda = result(
            "cuda",
            &[("c01", PROGRAM_CUDA), ("c02", MINES_CUDA)],
            "cuda",
            "nvidia_cuda_8b",
        );
        let vulkan = result(
            "vulkan",
            &[("c01", PROGRAM_VULKAN), ("c02", MINES_VULKAN)],
            "vulkan",
            "nvidia_vulkan_8b",
        );
        // c02 holds c01's text: a wrong reading in an otherwise good result.
        let wrong = result(
            "wrong",
            &[("c01", PROGRAM_VULKAN), ("c02", PROGRAM_VULKAN)],
            "vulkan",
            "nvidia_vulkan_8b",
        );
        for rule in [Rule::StrictV1, Rule::StrictV2, Rule::CropConsensusV2] {
            let log = tmp.path().join(format!("{rule:?}.jsonl"));
            let states = tmp.path().join(format!("{rule:?}-states"));
            let judge = |a: &[PathBuf], b: &[PathBuf]| {
                compare_with(
                    a,
                    b,
                    Compare {
                        min_dice: usnm_ocr_contract::qwen::PROBE_MIN_DICE,
                        rule,
                        bundle_verdict: BundleVerdict::Unit,
                        log: Some(&log),
                        pages: None,
                        crop_states: Some(&states),
                        guard_job: None,
                    },
                )
            };
            for (a, b) in [(&cuda, &vulkan), (&vulkan, &cuda)] {
                judge(a, b).unwrap_or_else(|e| panic!("{rule:?}: {e:#}"));
                // The pair log names both backends and each crop's word-bag Dice. In c02, 94 of
                // the two readings' 97 words match. Dots aren't words, so c01 scores 1.0.
                let line = last_line(&log);
                let (da, db) = (&line["a"]["device"], &line["b"]["device"]);
                assert!(da != db, "{rule:?}: {da} and {db}");
                assert_eq!(line["crops"][0]["dice"], 1.0);
                let dice = line["crops"][1]["dice"].as_f64().unwrap();
                assert!((dice - 94.0 / 97.0).abs() < 1e-9, "{rule:?}: {dice}");
            }
            for (a, b) in [(&cuda, &wrong), (&wrong, &cuda)] {
                let err = judge(a, b).unwrap_err().to_string();
                assert!(
                    err.starts_with("c02: reading agreement 0."),
                    "{rule:?}: {err}"
                );
            }
        }
    }

    /// Rewrites `files` as a Xiaomi-OCR-0 reading at request version 5 (#1776).
    fn as_xiaomi(files: &[PathBuf]) {
        let mut readings: Readings =
            serde_json::from_slice(&std::fs::read(&files[0]).unwrap()).unwrap();
        readings.model = Some("xiaomi-ocr-0-q8".into());
        readings.prompt_version = usnm_ocr_contract::qwen::PROMPT_VERSION_XIAOMI;
        let rb = serde_json::to_vec(&readings).unwrap();
        let mut r: ResultManifest =
            serde_json::from_slice(&std::fs::read(&files[1]).unwrap()).unwrap();
        r.model = readings.model.clone();
        r.crops = r.read;
        r.readings_bytes = rb.len() as u64;
        r.readings_sha256 = sha256(&rb);
        std::fs::write(&files[0], rb).unwrap();
        std::fs::write(&files[1], serde_json::to_vec(&r).unwrap()).unwrap();
    }

    #[test]
    fn crop_consensus_v2_judges_two_xiaomi_v5_readings_crop_by_crop() {
        let tmp = tempfile::tempdir().unwrap();
        let doc = "sn85055101_1917-04-03_ed-1_seq-3";
        let ids = [
            format!("{doc}:c01"),
            format!("{doc}:c02"),
            format!("{doc}:c03"),
        ];
        let a = write(
            tmp.path(),
            "a",
            &[
                (&ids[0], "le journal de paris publie ce matin les dernieres nouvelles du front et de la ville"),
                (&ids[1], "nouvelles du jour et de la nuit dans toute la france et dans les colonies lointaines"),
                (&ids[2], "rien"),
            ],
        );
        let b = write(
            tmp.path(),
            "b",
            &[
                (&ids[0], "le journal de paris publie ce matin les dernieres nouvelles du front et de la ville"),
                (&ids[1], "nouvelles du jour et de la nuit dans toute la france et dans les colonies lointaines"),
                // v5 has no loop guard; a looping reading is still caught by its tail.
                (&ids[2], &"la la la la la la la la ".repeat(40)),
            ],
        );
        as_xiaomi(&a);
        as_xiaomi(&b);
        let states = tmp.path().join("crop-states");
        compare_with(
            &a,
            &b,
            Compare {
                min_dice: 0.7,
                rule: Rule::CropConsensusV2,
                bundle_verdict: BundleVerdict::Unit,
                log: None,
                pages: None,
                crop_states: Some(&states),
                guard_job: None,
            },
        )
        .unwrap();
        let job = load(&a).unwrap().result.job_id;
        let paths = crate::qwen::consensus::record_paths(&states, &job).unwrap();
        assert_eq!(paths.len(), 1);
        let record: crate::qwen::consensus::Record =
            serde_json::from_slice(&std::fs::read(&paths[0]).unwrap()).unwrap();
        assert_eq!(record.basis, crate::qwen::consensus::Basis::CropConsensusV2);
        assert!(record.agree);
        let state = |id: &str| record.crops.iter().find(|c| c.id == id).unwrap().state;
        assert_eq!(state(&ids[0]), crate::qwen::consensus::CropState::Agree);
        assert_eq!(state(&ids[1]), crate::qwen::consensus::CropState::Agree);
        assert_eq!(state(&ids[2]), crate::qwen::consensus::CropState::Looped);
        // Only the agreeing crops are vouched for in the canonical result.
        let vouch = crate::qwen::consensus::vouched(
            &states,
            &job,
            &load(&a).unwrap().result.readings_sha256,
        )
        .unwrap();
        assert!(vouch.vouches(&ids[0]) && !vouch.vouches(&ids[2]));
    }

    #[test]
    fn a_xiaomi_result_never_validates_a_qwen_one() {
        let tmp = tempfile::tempdir().unwrap();
        let texts = [
            ("c01", "one two three four"),
            ("c02", "five six seven eight"),
        ];
        let a = write(tmp.path(), "a", &texts);
        let b = write(tmp.path(), "b", &texts);
        // b as Xiaomi-OCR-0 read it: the same text, another reader.
        let mut readings: Readings =
            serde_json::from_slice(&std::fs::read(&b[0]).unwrap()).unwrap();
        readings.model = Some("xiaomi-ocr-0-q8".into());
        readings.prompt_version = usnm_ocr_contract::qwen::PROMPT_VERSION_XIAOMI;
        let rb = serde_json::to_vec(&readings).unwrap();
        let mut r: ResultManifest = serde_json::from_slice(&std::fs::read(&b[1]).unwrap()).unwrap();
        r.model = readings.model.clone();
        r.readings_bytes = rb.len() as u64;
        r.readings_sha256 = sha256(&rb);
        std::fs::write(&b[0], rb).unwrap();
        std::fs::write(&b[1], serde_json::to_vec(&r).unwrap()).unwrap();
        check(&b, None).unwrap();
        compare(&a, &a, 0.5, None, None).unwrap();
        let log = tmp.path().join("pairs.jsonl");
        let err = compare(&a, &b, 0.5, Some(&log), None).unwrap_err();
        assert!(
            format!("{err}").contains("read by different models"),
            "{err}"
        );
        let states = tmp.path().join("states");
        let err = compare_with(
            &a,
            &b,
            Compare {
                min_dice: 0.5,
                rule: Rule::CropConsensusV2,
                bundle_verdict: BundleVerdict::Unit,
                log: Some(&log),
                pages: None,
                crop_states: Some(&states),
                guard_job: None,
            },
        )
        .unwrap_err();
        assert!(
            format!("{err}").contains("read by different models"),
            "{err}"
        );
        let last: serde_json::Value = serde_json::from_str(
            std::fs::read_to_string(&log)
                .unwrap()
                .lines()
                .last()
                .unwrap(),
        )
        .unwrap();
        assert_eq!(last["agree"], false);
        assert_eq!(last["basis"], "strict-v1");
        assert_eq!(last["b"]["model"], "xiaomi-ocr-0-q8");
    }

    #[test]
    fn retains_both_replicas_exact_bytes_metrics_and_replays() {
        let tmp = tempfile::tempdir_in(std::env::current_dir().unwrap()).unwrap();
        let keep = tmp.path().join("seen");
        let a = write(
            tmp.path(),
            "canonical",
            &[("c01", "one two"), ("c02", "three four")],
        );
        let b = write(tmp.path(), "alternative", &[("c01", "[?]"), ("c02", "[?]")]);
        let original: ResultManifest =
            serde_json::from_slice(&std::fs::read(&a[1]).unwrap()).unwrap();
        let raw = serde_json::to_vec_pretty(&original).unwrap();
        std::fs::write(&a[1], &raw).unwrap();
        for files in [&a, &b] {
            check(files, Some(&keep)).unwrap();
            let dir = keep.join(crate::quality::validate::result_name(&files[1]).unwrap());
            for (file, source) in [READINGS_FILE, "result.raw.json", DIAG_FILE]
                .iter()
                .zip(files)
            {
                assert_eq!(
                    std::fs::read(dir.join(file)).unwrap(),
                    std::fs::read(source).unwrap()
                );
            }
            let receipt = std::fs::read(dir.join("capture-v1.json")).unwrap();
            check(files, Some(&keep)).unwrap();
            assert_eq!(std::fs::read(dir.join("capture-v1.json")).unwrap(), receipt);
            for file in files {
                std::fs::remove_file(file).unwrap();
            }
            load(&[READINGS_FILE, RESULT_FILE, DIAG_FILE].map(|f| dir.join(f))).unwrap();
        }
        let alternative = keep.join(crate::quality::validate::result_name(&b[1]).unwrap());
        let metrics: serde_json::Value = serde_json::from_slice(
            &std::fs::read(alternative.join("readings-metrics-v1.json")).unwrap(),
        )
        .unwrap();
        assert_eq!(metrics["readings"][0]["uncertainty_only"], true);
        assert_eq!(metrics["damage_rate"], serde_json::Value::Null);
        assert_eq!(metrics["readings"][0]["accuracy_established"], false);
    }

    #[test]
    fn completes_interrupted_legacy_capture_without_overwriting_evidence() {
        let tmp = tempfile::tempdir_in(std::env::current_dir().unwrap()).unwrap();
        let files = write(
            tmp.path(),
            "legacy",
            &[("c01", "one two"), ("c02", "three four")],
        );
        let keep = tmp.path().join("seen");
        let dir = keep.join(crate::quality::validate::result_name(&files[1]).unwrap());
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::copy(&files[0], dir.join(READINGS_FILE)).unwrap();
        let manifest = serde_json::to_vec_pretty(&load(&files).unwrap().result).unwrap();
        std::fs::write(dir.join(RESULT_FILE), &manifest).unwrap();
        check(&files, Some(&keep)).unwrap();
        assert_eq!(std::fs::read(dir.join(RESULT_FILE)).unwrap(), manifest);
        assert!(dir.join("capture-v1.json").is_file());
        let retained = std::fs::read(dir.join(READINGS_FILE)).unwrap();
        std::fs::write(dir.join(DIAG_FILE), b"corrupt").unwrap();
        let error = check(&files, Some(&keep)).unwrap_err();
        assert!(error
            .downcast_ref::<super::super::retain::CaptureError>()
            .is_some());
        assert_eq!(std::fs::read(dir.join(READINGS_FILE)).unwrap(), retained);
        assert_eq!(std::fs::read(dir.join(DIAG_FILE)).unwrap(), b"corrupt");
    }

    #[test]
    fn capture_failure_is_transient_but_invalid_science_is_not() {
        let tmp = tempfile::tempdir_in(std::env::current_dir().unwrap()).unwrap();
        let files = write(
            tmp.path(),
            "failure",
            &[("c01", "one two"), ("c02", "three four")],
        );
        let blocked = tmp.path().join("not-a-directory");
        std::fs::write(&blocked, b"blocked").unwrap();
        let error = check(&files, Some(&blocked)).unwrap_err();
        assert!(error
            .downcast_ref::<super::super::retain::CaptureError>()
            .is_some());
        assert!(files.iter().all(|f| f.is_file()));
        std::fs::write(&files[0], b"invalid").unwrap();
        let error = check(&files, Some(&blocked)).unwrap_err();
        assert!(error
            .downcast_ref::<super::super::retain::CaptureError>()
            .is_none());
    }

    // #1463 characterisation tests: they pin what the strict rule does today
    // with crops that hold no word. They are not a rule anyone has chosen.
    const WORDS: &str = "the ship sailed for england";

    /// A pair whose `c01` both read alike and whose `c02` is `c02`.
    fn wordless_pair(dir: &Path, c02: (&str, &str)) -> (Vec<PathBuf>, Vec<PathBuf>) {
        (
            write(dir, "a", &[("c01", WORDS), ("c02", c02.0)]),
            write(dir, "b", &[("c01", WORDS), ("c02", c02.1)]),
        )
    }

    /// Re-seals a written result as a loop-guarded run with these
    /// `repetition_loop_crop_bits`.
    fn loop_bits(files: &[PathBuf], bits: &str) {
        let mut r: Readings = serde_json::from_slice(&std::fs::read(&files[0]).unwrap()).unwrap();
        r.prompt_version = usnm_ocr_contract::qwen::PROMPT_VERSION_LOOP_GUARD;
        r.diag
            .insert("repetition_loop_crop_bits".into(), bits.into());
        let rb = serde_json::to_vec(&r).unwrap();
        let mut m: ResultManifest =
            serde_json::from_slice(&std::fs::read(&files[1]).unwrap()).unwrap();
        m.readings_bytes = rb.len() as u64;
        m.readings_sha256 = sha256(&rb);
        std::fs::write(&files[0], rb).unwrap();
        std::fs::write(&files[1], serde_json::to_vec(&m).unwrap()).unwrap();
    }

    fn last_line(log: &Path) -> serde_json::Value {
        let text = std::fs::read_to_string(log).unwrap();
        serde_json::from_str(text.lines().last().unwrap()).unwrap()
    }

    #[test]
    fn characterise_1463_differing_punctuation_only_readings_pass_strict() {
        let tmp = tempfile::tempdir().unwrap();
        let (a, b) = wordless_pair(tmp.path(), (". , ;", "* * * —"));
        let log = tmp.path().join("pairs.jsonl");
        compare(&a, &b, 0.5, Some(&log), None).unwrap();
        // Two empty word bags score 1.0, so no floor fails them.
        compare(&a, &b, 1.0, None, None).unwrap();
        let line = last_line(&log);
        assert_eq!(line["crops"][1]["read"], serde_json::json!([true, true]));
        assert_eq!(line["crops"][1]["dice"], 1.0);
        // A pair with no word on any crop passes as well.
        let (a, b) = (
            write(tmp.path(), "c", &[("c01", "[?]"), ("c02", ". ,")]),
            write(tmp.path(), "d", &[("c01", "* *"), ("c02", "--")]),
        );
        compare(&a, &b, 0.5, None, None).unwrap();
    }

    #[test]
    fn characterise_1463_whitespace_only_pair_passes_strict() {
        let tmp = tempfile::tempdir().unwrap();
        let (a, b) = wordless_pair(tmp.path(), (" \n ", "\t"));
        let log = tmp.path().join("pairs.jsonl");
        compare(&a, &b, 0.5, Some(&log), None).unwrap();
        let line = last_line(&log);
        // Neither host read the crop, so it is not compared.
        assert_eq!(line["crops"][1]["read"], serde_json::json!([false, false]));
        assert!(line["crops"][1]["dice"].is_null());
    }

    #[test]
    fn characterise_1463_whitespace_only_against_nonempty_fails_strict() {
        let tmp = tempfile::tempdir().unwrap();
        let (a, b) = wordless_pair(tmp.path(), ("  ", "* * *"));
        let err = compare(&a, &b, 0.5, None, None).unwrap_err().to_string();
        assert_eq!(err, "c02: read by one host only");
    }

    #[test]
    fn characterise_1463_loop_flagged_wordless_crop_passes_strict() {
        let tmp = tempfile::tempdir().unwrap();
        let (a, b) = wordless_pair(tmp.path(), ("[?] [?]", "[?]"));
        loop_bits(&a, "02");
        loop_bits(&b, "00");
        let looped =
            |f: &[PathBuf]| super::super::consensus::sides(&load(f).unwrap())["c02"].looped;
        assert!(looped(&a) && !looped(&b));
        // The strict rule does not read the loop guard's flags.
        compare(&a, &b, 0.5, None, None).unwrap();
    }

    #[test]
    fn pair_log_marks_wordless_crops_and_leaves_every_verdict_as_it_was() {
        let crop = |identical, looped: [bool; 2]| {
            vec![serde_json::json!({"id": "c02", "identical": identical, "looped": looped})]
        };
        let cases = [
            ((". , ;", "* * * —"), None, crop(false, [false, false])),
            (
                ("[?] [?]", "[?]\n [?]"),
                Some("02"),
                crop(true, [true, false]),
            ),
            (("[?] [?]", "[?]"), Some("02"), crop(false, [true, false])),
            ((" \n ", "\t"), None, vec![]),
            (("  ", "* * *"), None, vec![]),
            (("one two", "* * *"), None, vec![]),
        ];
        for (c02, bits, wordless) in cases {
            let tmp = tempfile::tempdir().unwrap();
            let (a, b) = wordless_pair(tmp.path(), c02);
            if let Some(bits) = bits {
                loop_bits(&a, bits);
                loop_bits(&b, "00");
            }
            let (la, lb) = (load(&a).unwrap(), load(&b).unwrap());
            let strict = qwen::agree(&la.result, &la.readings, &lb.result, &lb.readings, 0.5).1;
            let log = tmp.path().join("pairs.jsonl");
            let logged = compare(&a, &b, 0.5, Some(&log), None).map_err(|e| e.to_string());
            let unlogged = compare(&a, &b, 0.5, None, None).map_err(|e| e.to_string());
            assert_eq!(logged, strict, "{c02:?}");
            assert_eq!(unlogged, strict, "{c02:?}");
            let line = last_line(&log);
            assert_eq!(line["agree"], strict.is_ok(), "{c02:?}");
            assert_eq!(line["wordless"], serde_json::json!(wordless), "{c02:?}");
        }
    }

    #[test]
    fn strict_v2_does_not_count_wordless_crops_as_agreement_1463() {
        let opts = |rule| Compare {
            min_dice: 0.5,
            rule,
            bundle_verdict: BundleVerdict::Unit,
            log: None,
            pages: None,
            crop_states: None,
            guard_job: None,
        };
        let run = |tmp: &Path, a: &[(&str, &str)], b: &[(&str, &str)], rule| {
            let (fa, fb) = (write(tmp, "a", a), write(tmp, "b", b));
            compare_with(&fa, &fb, opts(rule)).map_err(|e| e.to_string())
        };
        let tmp = tempfile::tempdir().unwrap();
        // A worded crop plus a wordless one that differs: the wordless crop is neutral.
        let (a, b) = (
            [("c01", WORDS), ("c02", ". , ;")],
            [("c01", WORDS), ("c02", "* * * —")],
        );
        assert!(run(tmp.path(), &a, &b, Rule::StrictV1).is_ok());
        assert!(run(tmp.path(), &a, &b, Rule::StrictV2).is_ok());
        // No word on any crop: strict-v1 accepts, strict-v2 does not.
        let (a, b) = (
            [("c01", "[?]"), ("c02", ". ,")],
            [("c01", "* *"), ("c02", "--")],
        );
        assert!(run(tmp.path(), &a, &b, Rule::StrictV1).is_ok());
        assert_eq!(
            run(tmp.path(), &a, &b, Rule::StrictV2).unwrap_err(),
            "no crop with a word on either side"
        );
        // Identical [?] on every crop is no better.
        let (a, b) = (
            [("c01", "[?]"), ("c02", "[?]")],
            [("c01", "[?]"), ("c02", "[?]")],
        );
        assert!(run(tmp.path(), &a, &b, Rule::StrictV2).is_err());
        // Whitespace-only on both sides (nothing read) is not agreement either.
        let (a, b) = ([("c01", " "), ("c02", "\n")], [("c01", "\t"), ("c02", " ")]);
        assert!(run(tmp.path(), &a, &b, Rule::StrictV1).is_ok());
        assert!(run(tmp.path(), &a, &b, Rule::StrictV2).is_err());
        // A worded crop that disagrees still fails, as before.
        let (a, b) = (
            [("c01", WORDS), ("c02", "[?]")],
            [("c01", "other words entirely"), ("c02", "[?]")],
        );
        assert!(run(tmp.path(), &a, &b, Rule::StrictV2).is_err());
        // One side worded, the other wordless: fails under both rules.
        let (a, b) = (
            [("c01", WORDS), ("c02", "one two")],
            [("c01", WORDS), ("c02", "* * *")],
        );
        assert!(run(tmp.path(), &a, &b, Rule::StrictV1).is_err());
        assert!(run(tmp.path(), &a, &b, Rule::StrictV2).is_err());
    }

    #[test]
    fn strict_v2_keeps_a_wordless_loop_flagged_crop_neutral_and_logs_its_rule_1463() {
        let tmp = tempfile::tempdir().unwrap();
        let (a, b) = wordless_pair(tmp.path(), ("[?] [?]", "[?]"));
        loop_bits(&a, "02");
        loop_bits(&b, "00");
        let log = tmp.path().join("pairs.jsonl");
        let opts = Compare {
            min_dice: 0.5,
            rule: Rule::StrictV2,
            bundle_verdict: BundleVerdict::Unit,
            log: Some(&log),
            pages: None,
            crop_states: None,
            guard_job: None,
        };
        // c01 has words, so the pair agrees; loop flags are #1463's other question.
        compare_with(&a, &b, opts).unwrap();
        let line = last_line(&log);
        assert_eq!(line["rule"], "strict-v2");
        assert_eq!(line["agree"], true);
        assert_eq!(line["wordless"][0]["id"], "c02");
    }

    #[test]
    fn strict_v2_demotes_a_bundle_page_that_agreed_only_on_wordless_crops_1463() {
        let page = |doc: &str, ids: &[&str]| qwen::PageAgreement {
            doc_id: doc.into(),
            agree: true,
            crops: ids
                .iter()
                .map(|id| qwen::CropAgreement {
                    refused: (false, false),
                    dice: Some(1.0),
                    id: format!("{doc}:{id}"),
                    read: (true, true),
                })
                .collect(),
            reason: None,
        };
        let mut pages = vec![page("p1", &["c01", "c02"]), page("p2", &["c01", "c02"])];
        let worded: std::collections::HashSet<&str> = ["p1:c01"].into();
        demote_wordless_pages(&mut pages, &worded);
        assert!(pages[0].agree && pages[0].reason.is_none());
        assert!(!pages[1].agree);
        assert_eq!(
            pages[1].reason.as_deref(),
            Some("p2: no crop with a word on either side")
        );
        // With one agreeing page of two, page-v1 would still settle the unit
        // on p1; with none it cannot.
        assert!(pages_settle(1, 2) && !pages_settle(0, 2));
    }
}
