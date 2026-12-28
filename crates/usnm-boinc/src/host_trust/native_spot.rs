//! Native OCR spot checks (#1863, docs/boinc/apps/native-ocr.md): a native page a trusted host
//! returned is read again by a second host trusted for the same build, or for a build
//! `native-build-trust.json` lists as identical, and the two results are compared byte for byte,
//! except that ALTO confidence attributes (`WC`, `CC`, `PC`) are left out (#1835).
//!
//! The controller (`boinc/scripts/batch_scheduler.py`) picks which pages, after their results
//! came back and were published, so a host can't tell at dispatch which of its units will be
//! checked. This module creates the replay units and compares their results with the
//! originals. A mismatch holds both hosts' trust for their builds in `trust.json`
//! ([`crate::trust::Trust::hold_host`]): the comparison can't say which of the two is wrong.
//! Each replay is journaled under `<root>/native-spots/<job>/<target host>/`, and a compared
//! one is never compared again, so a mismatch stays on record and is never retried away.
use super::container_spot::{outside, Limits};
use super::spot::{agree, differing_words, fetch, job_inputs, judge, stage, Returned, WordDiff};
use crate::trust::{BuildTrust, Hold, Trust};
use crate::{atomic, load, read, Lock};
use anyhow::{bail, ensure, Context};
use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};
use tokio::process::Command;
use usnm_ocr_contract::boinc;
use usnm_ocr_local::pages::Scores;
use usnm_ocr_local::rule::Completeness;

/// The longest list of replays or checks one call takes.
pub const MAX_ITEMS: usize = 100;

/// A replay to create: `job`, which `source_host` returned, read again by `target_host` on
/// `target_image` (the job's own build, or one listed as identical to it).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Replay {
    pub job: String,
    pub source_host: u64,
    pub target_host: u64,
    pub target_image: String,
    /// For a check: the assimilator results directory that holds the original result.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub original_spool: Option<PathBuf>,
    /// For the check of a third reading: the host of the page's first replay, whose reading the
    /// third is also compared with (the resolution rule, 16 Nov 2026).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub first_host: Option<u64>,
}

impl Replay {
    /// Parses `<job>=<source>:<target>:<target image hex>[:<original spool>[:<first host>]]`,
    /// comma-separated. The first host, only in a check, makes it the third reading of a page.
    pub fn parse_list(text: &str, spool: bool) -> anyhow::Result<Vec<Self>> {
        if text.trim().is_empty() {
            return Ok(Vec::new());
        }
        let items: Vec<_> = text
            .split(',')
            .map(|item| Self::parse(item, spool))
            .collect::<anyhow::Result<_>>()?;
        ensure!(
            items.len() <= MAX_ITEMS,
            "at most {MAX_ITEMS} native spot items a call"
        );
        Ok(items)
    }

    fn parse(item: &str, spool: bool) -> anyhow::Result<Self> {
        let (job, rest) = item
            .split_once('=')
            .context("a native spot item is <job>=<source>:<target>:<image>")?;
        let parts: Vec<_> = rest.splitn(5, ':').collect();
        ensure!(
            if spool {
                parts.len() == 4 || parts.len() == 5
            } else {
                parts.len() == 3
            },
            "invalid native spot item {item}"
        );
        let replay = Self {
            job: job.to_owned(),
            source_host: parts[0].parse().context("invalid source host")?,
            target_host: parts[1].parse().context("invalid target host")?,
            target_image: format!("sha256:{}", parts[2]),
            original_spool: spool.then(|| PathBuf::from(parts[3])),
            first_host: parts
                .get(4)
                .map(|host| host.parse().context("invalid first host"))
                .transpose()?,
        };
        replay.validate()?;
        Ok(replay)
    }

    fn validate(&self) -> anyhow::Result<()> {
        ensure!(boinc::is_sha256(&self.job), "invalid job id");
        ensure!(
            self.source_host > 0 && self.target_host > 0 && self.source_host != self.target_host,
            "a native spot check needs two different hosts"
        );
        ensure!(
            self.target_image
                .strip_prefix("sha256:")
                .is_some_and(boinc::is_sha256),
            "invalid target image"
        );
        ensure!(
            self.first_host.is_none_or(|first| first > 0
                && first != self.source_host
                && first != self.target_host),
            "a third reading's first host is a third host"
        );
        if let Some(spool) = &self.original_spool {
            let text = spool.to_string_lossy();
            ensure!(
                spool.is_absolute() && text.contains("/results/") && !text.contains(".."),
                "invalid original spool"
            );
        }
        Ok(())
    }

    /// The replay's BOINC workunit, named for the job and both hosts, as container spot units are.
    pub fn workunit(&self) -> String {
        format!(
            "usnm_spot_{}_{}_{}",
            self.job, self.source_host, self.target_host
        )
    }
}

/// What happened to one replay or check.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Status {
    /// The replay unit exists (made now, or before).
    Submitted,
    /// Nothing was made: no peer can take it (trust, build, inputs). `detail` says why.
    Refused,
    /// The replay hasn't come back yet.
    Pending,
    /// The replay unit failed in BOINC: no comparison, and no fault of the original.
    Failed,
    /// The results couldn't be compared (an original or a host's trust gone). Not a verdict.
    Unverified,
    Match,
    /// Different bytes within one build or a listed pair: both hosts are held.
    Mismatch,
    /// Two different builds of a listed cross-build pair, with pages outside the pair's limits.
    /// Not a verdict on a host: honest builds differ by a lot on a hard page, so neither host is
    /// held here and the replay is no match either. It does not let the page through: the
    /// controller keeps both readings out of import until a third reading settles the page, and
    /// counts the pair toward the host-level trip (Science Coordinator, 16 Nov 2026).
    Outside,
    /// Left for the next call: the call's time budget was spent before this item (a container
    /// spot check, #1934). Not a verdict, and nothing was made or written for it.
    Deferred,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Outcome {
    pub job: String,
    pub source_host: u64,
    pub target_host: u64,
    pub status: Status,
    pub detail: String,
    /// What the two readings measured, for a pair that was compared (a match, an `outside`, a
    /// mismatch): the pair log's numbers (Science Coordinator, 16 Nov 2026).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub pair: Option<Pair>,
    /// For a third reading: how it compares with the page's first replay (the resolution rule,
    /// 16 Nov 2026), beside `pair`, which is against the original.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub first: Option<FirstPair>,
    /// The two texts of a pair whose word F1 is under [`LOW_F1`], as the controller scores them
    /// against LoC's text (16 Nov 2026 ruling): the original's and the replay's.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub texts: Option<Texts>,
}

/// The word F1 under which a pair's two readings are scored against LoC's text.
pub const LOW_F1: f64 = 0.50;

/// The longest text, in characters, a pair's `texts` carries. A page past it leaves the texts out,
/// and the controller then has none to score.
pub const MAX_TEXT_CHARS: usize = 100_000;

/// The most bytes of `texts` one call's report carries in all (the controller reads the report
/// as one JSON file of at most 16 MiB). Pairs past it have none.
pub const MAX_REPORT_TEXT_BYTES: usize = 8 << 20;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Texts {
    pub original: String,
    pub replay: String,
}

/// A third reading against the first replay's: the same measures and limits as its pair with the
/// original.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct FirstPair {
    pub host: u64,
    pub image: String,
    pub cer: f64,
    pub word_f1: f64,
    /// Within the cross-build limits (CER and word F1) of the third reading.
    pub agrees: bool,
}

/// One compared pair, as the pair log keeps it. The peer is the replay's host. Measures are
/// those of `usnm_ocr_quality::align::pair` on the original's text and the replay's, as the
/// limits use them: CER is symmetric (edits over the mean of the lengths), word F1 is the
/// word-bag Dice.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Pair {
    pub source_image: String,
    pub target_image: String,
    pub cer: f64,
    pub word_f1: f64,
    /// The replay's characters over the original's.
    pub length_ratio: f64,
    pub peer_chars: usize,
    /// The peer text's damage rate (`usnm_ocr_local::pages::Scores`), none for an empty text.
    pub peer_damage_rate: Option<f64>,
    /// The mean word confidence of the peer's ALTO lines, 0 to 100, by their word counts.
    pub peer_confidence: Option<f64>,
    /// The completeness gate (#1915, `usnm_ocr_local::rule::Completeness`) on the peer's text:
    /// `pass`, `short` or `cover` when LoC's text for the page was weighed, `unweighed` when
    /// there is none to weigh on the BOINC host (the gate then passes, as it does with no LoC
    /// text to lose).
    pub peer_gate: String,
    pub peer_gate_pass: bool,
}

/// The pair log's numbers for `original` against `replay`.
fn measure(
    original: &Returned,
    replay: &Returned,
    job: &boinc::Job,
    loc_text: Option<&str>,
) -> Pair {
    let m = usnm_ocr_quality::align::pair(&original.text, &replay.text);
    let (mut weighted, mut words) = (0.0, 0usize);
    for line in &replay.lines {
        if let Some(c) = line.confidence {
            weighted += c * line.words.len() as f64;
            words += line.words.len();
        }
    }
    let (peer_gate, peer_gate_pass) = match Completeness::default().check(&replay.text, loc_text) {
        (Some(_), Err(keep)) => (keep.as_str().to_owned(), false),
        (Some(_), Ok(())) => ("pass".to_owned(), true),
        (None, _) => ("unweighed".to_owned(), true),
    };
    let scores = Scores::of(&replay.text, &[job.message.language.as_str()]);
    Pair {
        source_image: original.image.clone(),
        target_image: replay.image.clone(),
        cer: m.cer_sym,
        word_f1: m.dice,
        // Finite, so the record is plain JSON: an empty original gives a ratio of 1e9.
        length_ratio: if m.chars_a == 0 {
            if m.chars_b == 0 {
                1.0
            } else {
                1e9
            }
        } else {
            m.chars_b as f64 / m.chars_a as f64
        },
        peer_chars: m.chars_b,
        peer_damage_rate: scores.damage_rate,
        peer_confidence: (words > 0).then_some(weighted / words as f64),
        peer_gate,
        peer_gate_pass,
    }
}

#[derive(Debug, Clone, PartialEq, Default, Serialize, Deserialize)]
pub struct Report {
    pub submitted: Vec<Outcome>,
    pub checked: Vec<Outcome>,
}

/// Where the replays run and are read from.
pub struct Paths {
    /// This step's journal root (`$SHARE_DIR/host-trust`).
    pub root: PathBuf,
    pub project: PathBuf,
    /// The bridge's job journals (`$HANDOFF_DIR`): each original's request and scan.
    pub jobs_root: PathBuf,
    pub trust: PathBuf,
    /// The replays' assimilator results directory (batch 0).
    pub spool: PathBuf,
    /// Where each workunit's canonical result's host is read from.
    pub canonical: Canonical,
    /// Where each host's CPU is read from, to pair results by SIMD level.
    pub cpus: Cpus,
}

/// What a same-build pair on different SIMD levels may differ by (page CER and word F1), set by
/// the Science Coordinator on 14 Nov 2026 after one junk-glyph segmentation change in a noise
/// line between an AVX2 and an AVX-512 host on build 4d6e2a3b (#1919). There is no length-ratio
/// bound of its own, because one would not be symmetric between the two hosts: the symmetric
/// CER already bounds the lengths. Same build and
/// same SIMD level stays byte-exact; two builds stay as they were. These are a first estimate:
/// revisit them after about 200 cross-SIMD pairs have been compared.
pub const CROSS_SIMD_SAME_BUILD: Limits = Limits {
    max_cer: 0.002,
    min_f1: 0.995,
    min_ratio: 0.0,
    max_ratio: f64::INFINITY,
};

/// The least the word-bag F1 of the two ALTO files' words may be, in the same tier: the text
/// may agree while the layout does not, so the words of the layout are held to the text's bound.
const CROSS_SIMD_MIN_ALTO_F1: f64 = CROSS_SIMD_SAME_BUILD.min_f1;

/// How much of the CPU's SIMD the Tesseract build can use on a host, as far as it changes the
/// output of the same build.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Simd {
    Avx512,
    Avx2,
    /// A CPU with neither.
    Baseline,
}

impl Simd {
    fn label(self) -> &'static str {
        match self {
            Self::Avx512 => "avx512",
            Self::Avx2 => "avx2",
            Self::Baseline => "baseline",
        }
    }
}

/// A host's SIMD level from its `p_features` (what the client reported: authoritative when
/// there; the prod `host` table doesn't keep it, so prod passes "") or, with none, from its
/// `p_model` by a small table of the families this project's
/// hosts run. None when neither says.
pub fn simd_level(p_model: &str, p_features: &str) -> Option<Simd> {
    let features: Vec<&str> = p_features.split_whitespace().collect();
    if !features.is_empty() {
        let has = |f: &str| features.iter().any(|x| x.eq_ignore_ascii_case(f));
        return Some(if has("avx512f") {
            Simd::Avx512
        } else if has("avx2") {
            Simd::Avx2
        } else {
            Simd::Baseline
        });
    }
    let model = p_model.to_ascii_lowercase();
    if model.contains("xeon") {
        let scalable = ["bronze", "silver", "gold", "platinum"];
        return scalable
            .iter()
            .any(|tier| model.contains(tier))
            .then_some(Simd::Avx512);
    }
    if let Some(at) = ["i3-", "i5-", "i7-", "i9-"]
        .iter()
        .find_map(|prefix| model.find(prefix).map(|i| i + prefix.len()))
    {
        let digits: String = model[at..]
            .chars()
            .take_while(char::is_ascii_digit)
            .collect();
        // Ice Lake and Tiger Lake mobile (10xx, 11xx) and Rocket Lake desktop (11xxx) have
        // AVX-512; Haswell (4th generation) and later otherwise have AVX2 only.
        // The X and XE parts of Skylake-X (78xx, 79xx, 98xx, 99xx) and Cascade Lake-X (10xxx)
        // have AVX-512. Older X parts (Haswell-E, Broadwell-E) and Kaby Lake-X do not, and go on
        // to the generation rules below.
        let rest = model[at + digits.len()..].trim_start();
        let skylake_x = digits.len() == 4 && ["78", "79", "98", "99"].contains(&&digits[..2]);
        let cascade_x = digits.len() == 5 && digits.starts_with("10");
        if rest.starts_with('x') && (skylake_x || cascade_x) {
            return Some(Simd::Avx512);
        }
        return match (digits.len(), digits.get(..2)) {
            (4, Some("10" | "11")) | (5, Some("11")) => Some(Simd::Avx512),
            // Sandy and Ivy Bridge (2xxx, 3xxx) have no AVX2 at all.
            (4, Some(g)) if g.starts_with(['2', '3']) => Some(Simd::Baseline),
            (4 | 5, _) => Some(Simd::Avx2),
            _ => None,
        };
    }
    if model.contains("ryzen") {
        // Zen 1 to Zen 3 (1000 to 5000 series) have AVX2 and no AVX-512; later series are mixed
        // between desktop and mobile parts, so they are not guessed.
        let digits: String = model
            .split(' ')
            .find(|word| word.starts_with(|c: char| c.is_ascii_digit()) && word.len() >= 4)
            .unwrap_or("")
            .chars()
            .take_while(char::is_ascii_digit)
            .collect();
        return (digits.len() == 4 && digits.starts_with(['1', '2', '3', '4', '5']))
            .then_some(Simd::Avx2);
    }
    None
}

/// The query that reads a host's CPU model. Only columns the BOINC `host` table has: the table
/// keeps `p_model` but no `p_features` (the scheduler request's feature string is not stored
/// anywhere), and a query naming a missing column fails, which left every level unknown until
/// 15 Nov 2026 (#1919).
fn cpu_query(id: u64) -> String {
    format!("SELECT LEFT(p_model, 120) FROM host WHERE id={id}")
}

/// The SIMD level out of `cpu_query`'s output: the first line's first field is the model. An
/// empty output (no such host) or a model the table doesn't know is None.
fn simd_from_rows(rows: &str) -> Option<Simd> {
    let model = rows.lines().next()?.split('\t').next()?;
    simd_level(model, "")
}

/// Where each host's `p_model` and `p_features` are read from.
pub enum Cpus {
    Db {
        mysql_defaults: PathBuf,
        mysql_ca: PathBuf,
        database: String,
    },
    #[cfg(test)]
    Fixed(std::collections::BTreeMap<u64, (String, String)>),
}

impl Cpus {
    /// The SIMD level of host `id`; None when the row doesn't say or can't be read. A host
    /// whose level is not known is compared byte for byte, as before. A failed read is logged,
    /// since it otherwise looks like a host that is merely unknown.
    async fn simd(&self, id: u64) -> Option<Simd> {
        match self {
            Self::Db {
                mysql_defaults,
                mysql_ca,
                database,
            } => match super::query_db(mysql_defaults, mysql_ca, database, &cpu_query(id)).await {
                Ok(rows) => simd_from_rows(&rows),
                Err(error) => {
                    eprintln!("native spot check: cannot read host {id}'s CPU model: {error}");
                    None
                }
            },
            #[cfg(test)]
            Self::Fixed(hosts) => {
                let (model, features) = hosts.get(&id)?;
                simd_level(model, features)
            }
        }
    }
}

/// How the two hosts of a check line up by SIMD level.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Pairing {
    Same(Simd),
    Cross(Simd, Simd),
    Unknown,
}

impl Pairing {
    fn of(source: Option<Simd>, target: Option<Simd>) -> Self {
        match (source, target) {
            (Some(a), Some(b)) if a == b => Self::Same(a),
            (Some(a), Some(b)) => Self::Cross(a, b),
            _ => Self::Unknown,
        }
    }

    /// For the verdict's detail and the log.
    fn label(self) -> String {
        match self {
            Self::Same(level) => format!("same SIMD level ({})", level.label()),
            Self::Cross(a, b) => format!(
                "different SIMD levels (original {}, replay {})",
                a.label(),
                b.label()
            ),
            Self::Unknown => "SIMD level of a host unknown".into(),
        }
    }
}

/// The host BOINC recorded for a workunit's canonical result. The two hosts of a check are
/// taken from the controller's list, so each is checked against BOINC before a result is
/// attributed to it.
pub enum Canonical {
    Db {
        mysql_defaults: PathBuf,
        mysql_ca: PathBuf,
        database: String,
    },
    #[cfg(test)]
    Fixed(std::sync::Mutex<std::collections::BTreeMap<String, u64>>),
}

impl Canonical {
    pub(super) async fn host(&self, workunit: &str) -> anyhow::Result<Option<u64>> {
        ensure!(
            workunit
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'_'),
            "invalid workunit"
        );
        match self {
            Self::Db {
                mysql_defaults,
                mysql_ca,
                database,
            } => {
                let rows = super::query_db(
                    mysql_defaults,
                    mysql_ca,
                    database,
                    &format!("SELECT r.hostid FROM workunit w JOIN result r ON r.id=w.canonical_resultid WHERE w.name='{workunit}'"),
                )
                .await?;
                let hosts = super::hosts(&rows)?;
                ensure!(
                    hosts.len() <= 1 && rows.lines().count() <= 1,
                    "ambiguous canonical result for {workunit}"
                );
                Ok(hosts.first().copied())
            }
            #[cfg(test)]
            Self::Fixed(hosts) => Ok(hosts.lock().unwrap().get(workunit).copied()),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct Journal {
    replay: Replay,
    workunit: String,
    stage: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    verdict: Option<Outcome>,
    /// The original's build, recorded with a mismatch so its holds can be completed again.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    source_image: Option<String>,
}

fn journal_path(root: &Path, r: &Replay) -> PathBuf {
    root.join("native-spots")
        .join(&r.job)
        .join(r.target_host.to_string())
        .join("journal.json")
}

/// The job as the target reads it: the original, or for a build listed as identical, the same
/// page and settings under that build's digest (a job of its own id).
fn target_job(job: &boinc::Job, image: &str) -> anyhow::Result<boinc::Job> {
    if job.engine.image == image {
        return Ok(job.clone());
    }
    let mut derived = job.clone();
    derived.engine.image = image.to_owned();
    derived.id = derived.identity()?;
    Ok(derived)
}

fn outcome(r: &Replay, status: Status, detail: impl Into<String>) -> Outcome {
    Outcome {
        job: r.job.clone(),
        source_host: r.source_host,
        target_host: r.target_host,
        status,
        detail: detail.into(),
        pair: None,
        first: None,
        texts: None,
    }
}

fn with_pair(mut o: Outcome, pair: &Pair) -> Outcome {
    o.pair = Some(pair.clone());
    o
}

/// The pair's texts for the controller's LoC scoring, when its word F1 is under [`LOW_F1`] and
/// both fit.
fn with_texts(mut o: Outcome, original: &Returned, replay: &Returned) -> Outcome {
    let low = o.pair.as_ref().is_some_and(|pair| pair.word_f1 < LOW_F1);
    if low
        && original.text.chars().count() <= MAX_TEXT_CHARS
        && replay.text.chars().count() <= MAX_TEXT_CHARS
    {
        o.texts = Some(Texts {
            original: original.text.clone(),
            replay: replay.text.clone(),
        });
    }
    o
}

/// Why `r` may not be replayed or compared now, if it may not: both hosts must be trusted for
/// their builds (not held), on a build with a passing challenge, and the two builds comparable.
fn refuse(
    trust: &Trust,
    builds: &BuildTrust,
    job: &boinc::Job,
    target: &boinc::Job,
    r: &Replay,
) -> Option<String> {
    if !builds.comparable(&job.engine.image, &target.engine.image) {
        // A listed cross-build pair is compared by limits, and only for the engine version it
        // was listed for: a job naming another one is refused, not compared.
        match builds.cross_build(&job.engine.image, &target.engine.image) {
            Some(pair) if pair.engine_version == job.engine.version => {}
            Some(pair) => {
                return Some(format!(
                    "builds {} and {} are listed as a cross-build pair for engine {}, not {}",
                    job.engine.image, target.engine.image, pair.engine_version, job.engine.version
                ))
            }
            None => {
                return Some(format!(
                    "builds {} and {} are not listed as identical in native-build-trust.json, nor as a cross-build pair",
                    job.engine.image, target.engine.image
                ))
            }
        }
    }
    if let Some(reason) = trust.refuse_native_job(job, Some(r.source_host), builds) {
        return Some(format!("source: {reason}"));
    }
    trust
        .refuse_native_job(target, Some(r.target_host), builds)
        .map(|reason| format!("peer: {reason}"))
}

fn create_args(workunit: &str, target_host: u64, version: u32) -> Vec<String> {
    [
        "--appname",
        crate::submit::NATIVE_APP,
        "--wu_name",
        workunit,
        "--wu_template",
        "templates/usnm_ocr_in",
        "--result_template",
        "templates/usnm_ocr_out",
        "--min_quorum",
        "1",
        "--target_nresults",
        "1",
        "--max_error_results",
        "1",
        "--max_total_results",
        "1",
        "--max_success_results",
        "1",
        "--target_host",
        &target_host.to_string(),
        "--app_version_num",
        &version.to_string(),
        "--rsc_fpops_est",
        "1e12",
        "--rsc_fpops_bound",
        "1e14",
        "--rsc_memory_bound",
        "1610612736",
        "--rsc_disk_bound",
        "1073741824",
        "--delay_bound",
        "259200",
        &format!("{workunit}_page"),
        &format!("{workunit}_request_json"),
    ]
    .into_iter()
    .map(str::to_owned)
    .collect()
}

/// Creates the replay unit for `r`, or reports why not. Without `execute` nothing is written.
async fn submit_one(
    p: &Paths,
    trust: &Trust,
    builds: &BuildTrust,
    versions: &[u32],
    r: &Replay,
    execute: bool,
) -> anyhow::Result<Outcome> {
    let path = journal_path(&p.root, r);
    if path.exists() {
        let old: Journal = serde_json::from_slice(&read(&path, 64 << 10)?)?;
        ensure!(
            old.replay.job == r.job
                && old.replay.source_host == r.source_host
                && old.replay.target_image == r.target_image,
            "native spot journal changed"
        );
        ensure!(
            old.stage != "submitting",
            "native spot submission uncertain; reconcile {} by hand",
            old.workunit
        );
        return Ok(outcome(r, Status::Submitted, "already submitted"));
    }
    // The original's journal goes when its history is archived: that replay can't be made.
    let job = match load(&p.jobs_root, &r.job) {
        Ok(record) => record.job,
        Err(error) => {
            return Ok(outcome(
                r,
                Status::Refused,
                format!("original journal: {error:#}"),
            ))
        }
    };
    if job.lines.is_some() {
        return Ok(outcome(r, Status::Refused, "a line job is not native work"));
    }
    match p.canonical.host(&job.workunit()).await {
        Ok(Some(host)) if host == r.source_host => {}
        Ok(host) => {
            return Ok(outcome(
                r,
                Status::Refused,
                format!(
                    "the original's canonical result is host {host:?}'s, not host {}'s",
                    r.source_host
                ),
            ))
        }
        Err(error) => {
            return Ok(outcome(
                r,
                Status::Refused,
                format!("canonical host: {error:#}"),
            ))
        }
    }
    let target = target_job(&job, &r.target_image)?;
    if let Some(reason) = refuse(trust, builds, &job, &target, r) {
        return Ok(outcome(r, Status::Refused, reason));
    }
    let version = match crate::submit::native_version(&p.project, &target.engine.image, versions) {
        Ok(version) => version,
        Err(error) => return Ok(outcome(r, Status::Refused, format!("{error:#}"))),
    };
    let (scan, original_request) = match job_inputs(&p.jobs_root, &job) {
        Ok(inputs) => inputs,
        Err(error) => return Ok(outcome(r, Status::Refused, format!("inputs: {error:#}"))),
    };
    if !execute {
        return Ok(outcome(r, Status::Submitted, "would submit"));
    }
    ensure!(
        crate::gold::submit::assignment_enabled(&std::fs::read_to_string(
            p.project.join("config.xml")
        )?)?,
        "native spot checks need <enable_assignment>1</enable_assignment>"
    );
    let request = if target == job {
        original_request
    } else {
        serde_json::to_vec(&target)?
    };
    let workunit = r.workunit();
    let mut journal = Journal {
        replay: r.clone(),
        workunit: workunit.clone(),
        stage: "submitting".into(),
        verdict: None,
        source_image: None,
    };
    stage(&p.project, &workunit, scan, request).await?;
    atomic(&path, &serde_json::to_vec_pretty(&journal)?)?;
    let status = Command::new(p.project.join("bin/create_work"))
        .current_dir(&p.project)
        .args(create_args(&workunit, r.target_host, version))
        .status()
        .await?;
    ensure!(
        status.success(),
        "native spot submission of {workunit} uncertain; reconcile by hand"
    );
    journal.stage = "submitted".into();
    atomic(&path, &serde_json::to_vec_pretty(&journal)?)?;
    Ok(outcome(
        r,
        Status::Submitted,
        format!("{workunit} pinned to version {version}"),
    ))
}

/// Compares `r`'s replay with its original, once both are there, and holds both hosts on a
/// mismatch. A recorded verdict is returned as it was, and a recorded mismatch's holds are
/// completed again, so a run stopped between the verdict and the holds loses neither.
async fn check_one(
    p: &Paths,
    trust: &Trust,
    builds: &BuildTrust,
    r: &Replay,
    execute: bool,
) -> anyhow::Result<Outcome> {
    let path = journal_path(&p.root, r);
    ensure!(
        path.exists(),
        "no native spot journal for {} on host {}",
        r.job,
        r.target_host
    );
    let mut journal: Journal = serde_json::from_slice(&read(&path, 64 << 10)?)?;
    ensure!(
        journal.replay.job == r.job
            && journal.replay.source_host == r.source_host
            && journal.replay.target_image == r.target_image,
        "native spot journal changed"
    );
    if let Some(verdict) = journal.verdict.clone() {
        // Stage `holding`: a run stopped between the verdict and its holds. Once the holds are
        // in (`compared`), they are never written again, so a released hold stays released.
        if journal.stage == "holding" && execute {
            let source = journal
                .source_image
                .clone()
                .context("a recorded mismatch names the original's build")?;
            hold_both(p, r, &source)?;
            return finish(p, &path, &mut journal, verdict, execute);
        }
        // Stage `keeping`: the verdict is in, its files not all moved yet.
        if journal.stage == "keeping" && execute {
            return finish(p, &path, &mut journal, verdict, execute);
        }
        return Ok(verdict);
    }
    ensure!(
        journal.stage == "submitted",
        "native spot {} is not submitted",
        journal.workunit
    );
    let workunit = journal.workunit.clone();
    if p.spool.join(format!("{workunit}_error")).exists()
        || p.spool.join(format!("{workunit}_no_output_files")).exists()
    {
        return finish(
            p,
            &path,
            &mut journal,
            outcome(r, Status::Failed, "the replay unit failed in BOINC"),
            execute,
        );
    }
    if !p
        .spool
        .join(format!("{workunit}__file_result.json"))
        .exists()
    {
        return Ok(outcome(r, Status::Pending, "not back yet"));
    }
    let job = match load(&p.jobs_root, &r.job) {
        Ok(record) => record.job,
        Err(error) => {
            return finish(
                p,
                &path,
                &mut journal,
                outcome(
                    r,
                    Status::Unverified,
                    format!("original journal: {error:#}"),
                ),
                execute,
            )
        }
    };
    let target = target_job(&job, &r.target_image)?;
    if let Some(reason) = refuse(trust, builds, &job, &target, r) {
        return finish(
            p,
            &path,
            &mut journal,
            outcome(r, Status::Unverified, reason),
            execute,
        );
    }
    // Each result is attributed to the host BOINC recorded for it, not the one the list names.
    for (unit, host) in [
        (job.workunit(), r.source_host),
        (workunit.clone(), r.target_host),
    ] {
        match p.canonical.host(&unit).await {
            Ok(Some(found)) if found == host => {}
            Ok(found) => {
                let detail =
                    format!("{unit}'s canonical result is host {found:?}'s, not host {host}'s");
                return finish(
                    p,
                    &path,
                    &mut journal,
                    outcome(r, Status::Unverified, detail),
                    execute,
                );
            }
            Err(error) => {
                return Ok(outcome(
                    r,
                    Status::Pending,
                    format!("canonical host: {error:#}"),
                ))
            }
        }
    }
    let spool = r
        .original_spool
        .as_deref()
        .context("a check needs the original's spool")?;
    // A file that can't be read is the filesystem's fault, not a host's: the original gone is
    // no verdict, anything else is tried again on the next call.
    let original = match fetch(spool, &job.workunit()) {
        Ok(files) => files,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            return finish(
                p,
                &path,
                &mut journal,
                outcome(r, Status::Unverified, format!("original: {error}")),
                execute,
            )
        }
        Err(error) => return Ok(outcome(r, Status::Pending, format!("original: {error}"))),
    };
    let original = match judge(&job, original) {
        Ok(original) => original,
        Err(error) => {
            return finish(
                p,
                &path,
                &mut journal,
                outcome(r, Status::Unverified, format!("original: {error:#}")),
                execute,
            )
        }
    };
    let replay = match fetch(&p.spool, &workunit) {
        Ok(files) => files,
        Err(error) => return Ok(outcome(r, Status::Pending, format!("replay: {error}"))),
    };
    let replay = match judge(&target, replay) {
        Ok(replay) => replay,
        // The replay came back, readable, but isn't a valid result for its job: as much a fault
        // as different bytes, since the peer was trusted.
        Err(error) => {
            return mismatch(
                p,
                &path,
                &mut journal,
                r,
                &job,
                (format!("the replay is not a valid result: {error:#}"), None),
                execute,
            )
        }
    };
    let pairing = Pairing::of(
        p.cpus.simd(r.source_host).await,
        p.cpus.simd(r.target_host).await,
    );
    // No LoC text is on the BOINC host, so the completeness gate is unweighed here.
    let measures = measure(&original, &replay, &job, None);
    // Two different builds of a listed cross-build pair never compare byte for byte: their
    // pages are judged by the pair's limits, and a page outside them is no verdict (`refuse`
    // above has checked the pair, its engine version and both hosts' trust).
    if let Some(pair) = builds.cross_build(&job.engine.image, &target.engine.image) {
        let limits = Limits {
            max_cer: pair.max_cer,
            min_f1: pair.min_f1,
            min_ratio: 0.0,
            max_ratio: f64::INFINITY,
        };
        let (status, detail) = match outside(&limits, &original.text, &replay.text) {
            None => (
                Status::Match,
                format!(
                    "within the cross-build tier (CER at most {}, F1 at least {}) of builds {} and {}; pairing: {}",
                    pair.max_cer,
                    pair.min_f1,
                    job.engine.image,
                    target.engine.image,
                    pairing.label()
                ),
            ),
            Some(reason) => (
                Status::Outside,
                format!(
                    "{reason}, outside the cross-build tier of builds {} and {}: nobody held here, and the page is not let through (the controller withholds it for a third reading); pairing: {}",
                    job.engine.image,
                    target.engine.image,
                    pairing.label()
                ),
            ),
        };
        let mut verdict = with_pair(outcome(r, status, detail), &measures);
        if let Some(first) = r.first_host {
            // A third reading is also measured against the page's first replay, by the same
            // limits, so the controller can tell which of the two it agrees with.
            match first_reading(p, r, first, &job) {
                Ok((image, reading)) => {
                    let m = usnm_ocr_quality::align::pair(&reading.text, &replay.text);
                    verdict.first = Some(FirstPair {
                        host: first,
                        image,
                        cer: m.cer_sym,
                        word_f1: m.dice,
                        agrees: outside(&limits, &reading.text, &replay.text).is_none(),
                    });
                }
                Err(error) => {
                    verdict.status = Status::Unverified;
                    verdict.detail = format!("the first replay on host {first}: {error:#}");
                }
            }
        }
        // The texts go to the caller only: the journal stays small, and a verdict read back from
        // it later has none.
        let verdict = finish(p, &path, &mut journal, verdict, execute)?;
        return Ok(with_texts(verdict, &original, &replay));
    }
    if agree(builds, &original, &replay, true)? {
        return finish(
            p,
            &path,
            &mut journal,
            with_pair(
                outcome(
                    r,
                    Status::Match,
                    format!(
                        "text bytes and ALTO (without confidences) identical; pairing: {}",
                        pairing.label()
                    ),
                ),
                &measures,
            ),
            execute,
        );
    }
    let mut detail = format!(
        "text {} against {}, ALTO without confidences {} against {}",
        original.text_sha256,
        replay.text_sha256,
        original.alto_exact_sha256,
        replay.alto_exact_sha256
    );
    // The same build on two SIMD levels may read a noise line differently (#1919): a small
    // difference is allowed there and nowhere else. Two builds, or one SIMD level, stay exact.
    if matches!(pairing, Pairing::Cross(..)) && original.image == replay.image {
        let words = differing_words(&original.lines, &replay.lines);
        let counts = words_detail(words);
        let total = original
            .lines
            .iter()
            .chain(&replay.lines)
            .map(|l| l.words.len())
            .sum::<usize>();
        let differing = words.low + words.high + words.unscored;
        let alto_f1 = if total == 0 {
            1.0
        } else {
            1.0 - differing as f64 / total as f64
        };
        let verdict = outside(&CROSS_SIMD_SAME_BUILD, &original.text, &replay.text).or_else(|| {
            (alto_f1 < CROSS_SIMD_MIN_ALTO_F1)
                .then(|| format!("ALTO word F1 {alto_f1:.4} under {CROSS_SIMD_MIN_ALTO_F1}"))
        });
        match verdict {
            None => {
                return finish(
                    p,
                    &path,
                    &mut journal,
                    with_pair(
                        outcome(
                            r,
                            Status::Match,
                            format!(
                                "within the cross-SIMD tier (CER at most {}, F1 at least {}) of one build; {counts}; pairing: {}; {detail}",
                                CROSS_SIMD_SAME_BUILD.max_cer,
                                CROSS_SIMD_SAME_BUILD.min_f1,
                                pairing.label()
                            ),
                        ),
                        &measures,
                    ),
                    execute,
                );
            }
            Some(reason) => detail = format!("{reason}; {counts}; {detail}"),
        }
    }
    detail = format!("{detail}; pairing: {}", pairing.label());
    mismatch(
        p,
        &path,
        &mut journal,
        r,
        &job,
        (detail, Some(measures)),
        execute,
    )
}

/// The first replay's reading of a page, from its kept files, with the build that made it.
fn first_reading(
    p: &Paths,
    r: &Replay,
    first: u64,
    job: &boinc::Job,
) -> anyhow::Result<(String, Returned)> {
    let first_replay = Replay {
        target_host: first,
        first_host: None,
        ..r.clone()
    };
    let path = journal_path(&p.root, &first_replay);
    let journal: Journal = serde_json::from_slice(&read(&path, 64 << 10)?)
        .with_context(|| format!("journal {}", path.display()))?;
    ensure!(
        journal.replay.job == r.job && journal.replay.source_host == r.source_host,
        "journal is for another page"
    );
    ensure!(
        journal.stage == "compared",
        "the first replay is not compared yet"
    );
    let image = journal.replay.target_image.clone();
    let target = target_job(job, &image)?;
    let dir = path
        .parent()
        .context("a journal has a directory")?
        .join("replay");
    let files = fetch(&dir, &journal.workunit)
        .with_context(|| format!("replay files in {}", dir.display()))?;
    Ok((image, judge(&target, files)?))
}

/// The differing words by the confidence of their line, for a verdict's detail.
fn words_detail(w: WordDiff) -> String {
    format!(
        "differing words in lines under 50 word confidence: {}, at 50 or over: {}, unscored: {}",
        w.low, w.high, w.unscored
    )
}

/// Records the mismatch, then holds both hosts: the verdict is journaled first, so a run that
/// stops before the holds completes them the next time it reads the verdict.
fn mismatch(
    p: &Paths,
    path: &Path,
    journal: &mut Journal,
    r: &Replay,
    job: &boinc::Job,
    (detail, pair): (String, Option<Pair>),
    execute: bool,
) -> anyhow::Result<Outcome> {
    let mut verdict = outcome(r, Status::Mismatch, detail);
    verdict.pair = pair;
    if !execute {
        return Ok(verdict);
    }
    journal.source_image = Some(job.engine.image.clone());
    journal.stage = "holding".into();
    journal.verdict = Some(verdict.clone());
    atomic(path, &serde_json::to_vec_pretty(journal)?)?;
    hold_both(p, r, &job.engine.image)?;
    finish(p, path, journal, verdict, execute)
}

/// Holds the source host for its build and the peer for its own; a hold already there stays.
fn hold_both(p: &Paths, r: &Replay, source_image: &str) -> anyhow::Result<()> {
    let at = chrono::Utc::now().to_rfc3339();
    for (image, host, peer) in [
        (source_image, r.source_host, r.target_host),
        (r.target_image.as_str(), r.target_host, r.source_host),
    ] {
        Trust::hold_host(
            &p.trust,
            image,
            host,
            Hold {
                at: at.clone(),
                job: r.job.clone(),
                peer,
                reason: "native spot check: results differ within one build".into(),
            },
        )?;
    }
    Ok(())
}

fn finish(
    p: &Paths,
    path: &Path,
    journal: &mut Journal,
    verdict: Outcome,
    execute: bool,
) -> anyhow::Result<Outcome> {
    if execute {
        // The verdict is journaled before the files move, so a run stopped in between keeps it
        // and finishes the move the next time it reads it.
        journal.stage = "keeping".into();
        journal.verdict = Some(verdict.clone());
        atomic(path, &serde_json::to_vec_pretty(journal)?)?;
        let into = path.parent().context("a journal has a directory")?;
        keep_replay_files(&p.spool, &journal.workunit, into)?;
        journal.stage = "compared".into();
        atomic(path, &serde_json::to_vec_pretty(journal)?)?;
    }
    Ok(verdict)
}

/// Moves a judged replay's files out of the results directory into its journal's: they stay as
/// evidence, and don't pile up where the batch inventory counts entries.
pub(super) fn keep_replay_files(spool: &Path, workunit: &str, into: &Path) -> anyhow::Result<()> {
    let kept = into.join("replay");
    for suffix in [
        "__file_result.json",
        "__file_text.txt",
        "__file_layout.xml",
        "_error",
        "_no_output_files",
    ] {
        let from = spool.join(format!("{workunit}{suffix}"));
        match std::fs::symlink_metadata(&from) {
            Ok(meta) if meta.is_file() => {
                std::fs::create_dir_all(&kept)?;
                let to = kept.join(format!("{workunit}{suffix}"));
                if std::fs::rename(&from, &to).is_err() {
                    atomic(&to, &std::fs::read(&from)?)?;
                    std::fs::remove_file(&from)?;
                }
            }
            Ok(_) => {}
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {}
            Err(error) => return Err(error.into()),
        }
    }
    Ok(())
}

/// Creates the `submit` replays and compares the `check` ones, under the journal root's lock.
/// One item's problem is that item's outcome; only a fault that leaves a unit uncertain fails
/// the call. Without `execute` nothing is created or written.
pub async fn native_spot(
    p: &Paths,
    builds: &BuildTrust,
    versions: &[u32],
    submit: &[Replay],
    check: &[Replay],
    execute: bool,
) -> anyhow::Result<Report> {
    ensure!(
        submit.len() <= MAX_ITEMS && check.len() <= MAX_ITEMS,
        "at most {MAX_ITEMS} native spot items a call"
    );
    for path in [&p.root, &p.project, &p.jobs_root, &p.trust, &p.spool] {
        ensure!(path.is_absolute(), "native spot paths must be absolute");
    }
    let _lock = Lock::take(&p.root)?;
    let mut report = Report::default();
    for r in check {
        ensure!(
            r.original_spool.is_some(),
            "a check needs the original's spool"
        );
        // Read again for each: a mismatch just above may have held a host.
        let trust = Trust::load(&p.trust)?;
        report
            .checked
            .push(check_one(p, &trust, builds, r, execute).await?);
    }
    let trust = Trust::load(&p.trust)?;
    for r in submit {
        if r.original_spool.is_some() {
            bail!("a replay to submit takes no spool");
        }
        report
            .submitted
            .push(submit_one(p, &trust, builds, versions, r, execute).await?);
    }
    let mut room = MAX_REPORT_TEXT_BYTES;
    for checked in &mut report.checked {
        if let Some(texts) = &checked.texts {
            let size = texts.original.len() + texts.replay.len();
            if size > room {
                checked.texts = None;
            } else {
                room -= size;
            }
        }
    }
    Ok(report)
}

#[cfg(test)]
mod tests {
    use super::super::spot::tests::{job, returned, returned_alto_file};
    use super::*;
    use crate::trust::builds::with_build;

    const LINUX: &str = "sha256:4d6e2a3be41b3b9c9cf50e6404c6f056177cef547e9d9675298ee1fec94cc5d1";

    struct Fixture {
        _tmp: tempfile::TempDir,
        paths: Paths,
        job: boinc::Job,
        builds: BuildTrust,
        other: String,
    }

    /// A project with a native version of the job's build (and of `other`, listed as identical
    /// to it), the job's journal and inputs, and a trust list naming hosts 13 and 240.
    fn fixture() -> Fixture {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path();
        let mut job = job("eng", "eng");
        job.engine.image = LINUX.into();
        job.id = job.identity().unwrap();
        let other = format!("sha256:{}", "7".repeat(64));
        let mut builds = with_build(
            BuildTrust::embedded().unwrap().clone(),
            &other,
            "x86_64-pc-linux-gnu",
            &"b".repeat(64),
            0.1,
            Some(100),
        );
        builds.builds.get_mut(LINUX).unwrap().challenges[0].manifest_sha256 = "b".repeat(64);
        builds.builds.get_mut(LINUX).unwrap().challenges[0].max_cer = 0.1;
        let (lo, hi) = if LINUX < other.as_str() {
            (LINUX.to_owned(), other.clone())
        } else {
            (other.clone(), LINUX.to_owned())
        };
        builds.equivalent.push(crate::trust::builds::Equivalence {
            digests: [lo, hi],
            evidence: "a test pair".into(),
        });
        let trust = serde_json::json!({
            "hosts": {LINUX: [13, 240], other.clone(): [300]},
            "manifest_sha256": "b".repeat(64),
            "scope": {"language": "eng", "profile": "eng", "psm": 3, "dpi": 300},
            "max_cer": 0.1, "v": 5
        });
        std::fs::write(root.join("trust.json"), serde_json::to_vec(&trust).unwrap()).unwrap();
        let project = root.join("project");
        for (version, image) in [("1.0", LINUX), ("1.1", other.as_str())] {
            let dir = project
                .join("apps")
                .join(crate::submit::NATIVE_APP)
                .join(version)
                .join("x86_64-pc-linux-gnu");
            std::fs::create_dir_all(&dir).unwrap();
            std::fs::write(
                dir.join(format!("usnm_native_build_{}.json", &image[7..])),
                "{}",
            )
            .unwrap();
        }
        let jobs = root.join("jobs");
        let scan = vec![7u8; 100];
        job.scan.sha256 = boinc::sha256(&scan);
        job.id = job.identity().unwrap();
        let input = crate::dir(&jobs, &job.id).unwrap();
        std::fs::create_dir_all(&input).unwrap();
        std::fs::write(input.join("page"), &scan).unwrap();
        std::fs::write(
            input.join("request.json"),
            serde_json::to_vec(&job).unwrap(),
        )
        .unwrap();
        let record = crate::Record {
            job: job.clone(),
            plan: "native".into(),
            stage: crate::Stage::Published,
            stamp: "20261112T000000Z".into(),
            error: None,
            terminal: None,
            retry: None,
            ledger: None,
            bundle: None,
            unbundled: None,
            left_bundle: None,
            held: None,
            origin: None,
            engine_failure: None,
            result_exit_status: None,
            reread: None,
            exporter_build: None,
        };
        crate::save(&jobs, &record).unwrap();
        for d in ["results/0", "results/7", "host-trust"] {
            std::fs::create_dir_all(root.join(d)).unwrap();
        }
        let paths = Paths {
            root: root.join("host-trust"),
            project,
            jobs_root: jobs,
            trust: root.join("trust.json"),
            spool: root.join("results/0"),
            canonical: Canonical::Fixed(Default::default()),
            cpus: Cpus::Fixed(Default::default()),
        };
        if let Canonical::Fixed(hosts) = &paths.canonical {
            hosts.lock().unwrap().insert(job.workunit(), 13);
        }
        Fixture {
            _tmp: tmp,
            paths,
            job,
            builds,
            other,
        }
    }

    fn replay(f: &Fixture, target: u64, image: &str, spool: bool) -> Replay {
        Replay {
            job: f.job.id.clone(),
            source_host: 13,
            target_host: target,
            target_image: image.into(),
            original_spool: spool.then(|| f.paths.spool.parent().unwrap().join("7")),
            first_host: None,
        }
    }

    /// Writes a submitted journal for `r`, as `submit_one` leaves it.
    fn submitted(f: &Fixture, r: &Replay) {
        let mut plain = r.clone();
        plain.original_spool = None;
        let journal = Journal {
            replay: plain,
            workunit: r.workunit(),
            stage: "submitted".into(),
            verdict: None,
            source_image: None,
        };
        canonical(f, &r.workunit(), r.target_host);
        atomic(
            &journal_path(&f.paths.root, r),
            &serde_json::to_vec(&journal).unwrap(),
        )
        .unwrap();
    }

    fn block<T>(future: impl std::future::Future<Output = T>) -> T {
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(future)
    }

    /// Records host `host` as the canonical host of `workunit` in BOINC.
    fn canonical(f: &Fixture, workunit: &str, host: u64) {
        let Canonical::Fixed(hosts) = &f.paths.canonical else {
            unreachable!()
        };
        hosts.lock().unwrap().insert(workunit.to_owned(), host);
    }

    fn trust(f: &Fixture) -> Trust {
        Trust::load(&f.paths.trust).unwrap()
    }

    #[test]
    fn items_parse_from_the_bridge_variables() {
        let id = "a".repeat(64);
        let list = Replay::parse_list(&format!("{id}=13:240:{}", "b".repeat(64)), false).unwrap();
        assert_eq!(list[0].target_image, format!("sha256:{}", "b".repeat(64)));
        let checks = Replay::parse_list(
            &format!("{id}=13:240:{}:/p/results/7", "b".repeat(64)),
            true,
        )
        .unwrap();
        assert_eq!(
            checks[0].original_spool.as_deref(),
            Some(Path::new("/p/results/7"))
        );
        let third = Replay::parse_list(
            &format!("{id}=13:240:{}:/p/results/7:9", "b".repeat(64)),
            true,
        )
        .unwrap();
        assert_eq!(third[0].first_host, Some(9));
        assert_eq!(checks[0].first_host, None);
        for bad in [
            format!("{id}=13:240:{}:/p/results/7:240", "b".repeat(64)),
            format!("{id}=13:240:{}:/p/results/7:x", "b".repeat(64)),
            format!("{id}=13:13:{}", "b".repeat(64)),
            format!("{id}=13:240:xyz"),
            format!("{id}=13:240:{}:/p/../results/7", "b".repeat(64)),
            "x=1:2:3".into(),
        ] {
            assert!(
                Replay::parse_list(&bad, bad.matches(':').count() >= 3).is_err(),
                "{bad}"
            );
        }
    }

    #[tokio::test]
    async fn a_peer_on_the_same_or_a_listed_build_is_offered_and_an_unlisted_one_refused() {
        let f = fixture();
        let t = trust(&f);
        // Without --execute: the peer on the same build, and the one on the listed build.
        for (target, image) in [(240, LINUX.to_owned()), (300, f.other.clone())] {
            let o = submit_one(
                &f.paths,
                &t,
                &f.builds,
                &[100, 101],
                &replay(&f, target, &image, false),
                false,
            )
            .await
            .unwrap();
            assert_eq!(o.status, Status::Submitted, "{o:?}");
        }
        // A build not listed as identical: refused, and nothing staged.
        let unlisted = format!("sha256:{}", "9".repeat(64));
        let o = submit_one(
            &f.paths,
            &t,
            &f.builds,
            &[100, 101],
            &replay(&f, 300, &unlisted, false),
            false,
        )
        .await
        .unwrap();
        assert_eq!(o.status, Status::Refused);
        assert!(o.detail.contains("not listed as identical"), "{o:?}");
        // The listed build, once the pair is gone from the file: refused.
        let mut unpaired = f.builds.clone();
        unpaired.equivalent.clear();
        let o = submit_one(
            &f.paths,
            &t,
            &unpaired,
            &[100, 101],
            &replay(&f, 300, &f.other, false),
            false,
        )
        .await
        .unwrap();
        assert_eq!(o.status, Status::Refused);
        // A peer the list doesn't trust for its build: refused.
        let o = submit_one(
            &f.paths,
            &t,
            &f.builds,
            &[100, 101],
            &replay(&f, 241, LINUX, false),
            false,
        )
        .await
        .unwrap();
        assert_eq!(o.status, Status::Refused);
        assert!(o.detail.starts_with("peer:"), "{o:?}");
        // No registered version packages the peer's build: refused.
        let o = submit_one(
            &f.paths,
            &t,
            &f.builds,
            &[100],
            &replay(&f, 300, &f.other, false),
            false,
        )
        .await
        .unwrap();
        assert_eq!(o.status, Status::Refused);
    }

    #[test]
    fn a_match_is_recorded_and_settles_nothing_else() {
        let f = fixture();
        let r = replay(&f, 240, LINUX, true);
        submitted(&f, &r);
        assert_eq!(
            block(check_one(&f.paths, &trust(&f), &f.builds, &r, true))
                .unwrap()
                .status,
            Status::Pending
        );
        returned(
            &f.job,
            r.original_spool.as_deref().unwrap(),
            &f.job.workunit(),
            "HELLO\n",
        );
        returned(&f.job, &f.paths.spool, &r.workunit(), "HELLO\n");
        let o = block(check_one(&f.paths, &trust(&f), &f.builds, &r, true)).unwrap();
        assert_eq!(o.status, Status::Match, "{o:?}");
        assert!(trust(&f).holds.is_empty());
        // The verdict is kept: comparing again returns it, whatever the files say now.
        returned(&f.job, &f.paths.spool, &r.workunit(), "OTHER\n");
        assert_eq!(
            block(check_one(&f.paths, &trust(&f), &f.builds, &r, true))
                .unwrap()
                .status,
            Status::Match
        );
    }

    #[test]
    fn a_mismatch_holds_both_hosts_and_is_never_compared_again() {
        let f = fixture();
        let r = replay(&f, 240, LINUX, true);
        submitted(&f, &r);
        returned(
            &f.job,
            r.original_spool.as_deref().unwrap(),
            &f.job.workunit(),
            "HELLO\n",
        );
        returned(&f.job, &f.paths.spool, &r.workunit(), "HELL0\n");
        let o = block(check_one(&f.paths, &trust(&f), &f.builds, &r, true)).unwrap();
        assert_eq!(o.status, Status::Mismatch, "{o:?}");
        let t = trust(&f);
        assert_eq!(
            t.holds[LINUX].keys().copied().collect::<Vec<_>>(),
            vec![13, 240]
        );
        assert_eq!(t.holds[LINUX][&13].peer, 240);
        // Both hosts are refused for the build, in submission and in collection.
        for host in [13, 240] {
            assert!(t.refuse_job(&f.job, Some(host)).unwrap().contains("held"));
        }
        assert!(t.trusted_hosts_for_job(&f.job).is_empty());
        // Restoring identical files doesn't undo it: the verdict stands.
        returned(&f.job, &f.paths.spool, &r.workunit(), "HELLO\n");
        assert_eq!(
            block(check_one(&f.paths, &t, &f.builds, &r, true))
                .unwrap()
                .status,
            Status::Mismatch
        );
        // A later replay for either host is refused while the hold stands.
        let next = replay(&f, 240, LINUX, false);
        let mut fresh = next.clone();
        fresh.target_host = 241;
        let rt = tokio::runtime::Runtime::new().unwrap();
        let o = rt
            .block_on(submit_one(&f.paths, &t, &f.builds, &[100], &fresh, false))
            .unwrap();
        assert_eq!(o.status, Status::Refused);
        assert!(o.detail.starts_with("source:"), "{o:?}");
    }

    const RYZEN_3900X: &str = "AMD Ryzen 9 3900X 12-Core Processor";
    const I7_7700K: &str = "Intel(R) Core(TM) i7-7700K CPU @ 4.20GHz";
    const I7_1185G7: &str = "11th Gen Intel(R) Core(TM) i7-1185G7 @ 3.00GHz";

    /// A page of 400 distinct words, so one word is 0.25% of them and one glyph 0.04% of the
    /// characters.
    fn page() -> String {
        let mut text: String = (0..400).map(|i| format!("w{i:03}x ")).collect();
        text.push('\n');
        text
    }

    /// Checks a replay of `original` on host 240 against host 13's, with the hosts' CPU models.
    fn compared(original: &str, replay_text: &str, cpus: [&str; 2]) -> (Outcome, Trust) {
        let mut f = fixture();
        f.paths.cpus = Cpus::Fixed(
            [(13, cpus[0]), (240, cpus[1])]
                .into_iter()
                .map(|(host, model)| (host, (model.to_owned(), String::new())))
                .collect(),
        );
        let r = replay(&f, 240, LINUX, true);
        submitted(&f, &r);
        returned(
            &f.job,
            r.original_spool.as_deref().unwrap(),
            &f.job.workunit(),
            original,
        );
        returned(&f.job, &f.paths.spool, &r.workunit(), replay_text);
        let o = block(check_one(&f.paths, &trust(&f), &f.builds, &r, true)).unwrap();
        let t = trust(&f);
        (o, t)
    }

    #[test]
    fn a_single_glyph_between_simd_levels_of_one_build_is_a_match() {
        // The b6c69c21 case (#1919): one glyph of a noise line, an AVX2 host against an AVX-512
        // one, on both sides of the pair.
        let original = page();
        let replay = original.replacen("w100x", "w1O0x", 1);
        for cpus in [[RYZEN_3900X, I7_1185G7], [I7_1185G7, RYZEN_3900X]] {
            let (o, t) = compared(&original, &replay, cpus);
            assert_eq!(o.status, Status::Match, "{o:?}");
            assert!(o.detail.contains("cross-SIMD tier"), "{}", o.detail);
            assert!(o.detail.contains("different SIMD levels"), "{}", o.detail);
            assert!(
                o.detail.contains("lines under 50 word confidence"),
                "{}",
                o.detail
            );
            assert!(t.holds.is_empty());
        }
    }

    #[test]
    fn a_difference_at_one_simd_level_still_holds_both_hosts() {
        let original = page();
        let replay = original.replacen("w100x", "w1O0x", 1);
        // Two AVX2 hosts, and two whose level is unknown.
        for cpus in [[RYZEN_3900X, I7_7700K], ["", ""]] {
            let (o, t) = compared(&original, &replay, cpus);
            assert_eq!(o.status, Status::Mismatch, "{o:?}");
            assert_eq!(t.holds[LINUX].len(), 2);
        }
        let (o, _) = compared(&original, &replay, [RYZEN_3900X, I7_7700K]);
        assert!(o.detail.contains("same SIMD level (avx2)"), "{}", o.detail);
    }

    #[test]
    fn a_one_percent_difference_between_simd_levels_holds() {
        let original = page();
        let replay: String = original
            .chars()
            .enumerate()
            .map(|(i, c)| if i % 100 == 50 && c != ' ' { 'Z' } else { c })
            .collect();
        let (o, t) = compared(&original, &replay, [RYZEN_3900X, I7_1185G7]);
        assert_eq!(o.status, Status::Mismatch, "{o:?}");
        assert!(o.detail.contains("CER"), "{}", o.detail);
        assert!(o.detail.contains("avx512"), "{}", o.detail);
        assert_eq!(t.holds[LINUX].len(), 2);
        // Gross: a different page.
        let (o, _) = compared(
            &original,
            "completely different words here\n",
            [RYZEN_3900X, I7_1185G7],
        );
        assert_eq!(o.status, Status::Mismatch, "{o:?}");
    }

    #[test]
    fn equal_text_with_a_different_layout_is_not_a_cross_simd_match() {
        let text = page();
        let alto = |shift: usize| {
            let strings: String = text
                .split_whitespace()
                .enumerate()
                .map(|(i, w)| {
                    format!(
                        r#"<String CONTENT="{w}{}"/>"#,
                        if i % 5 == 0 { shift } else { 0 }
                    )
                })
                .collect();
            format!(
                r#"<alto xmlns="http://www.loc.gov/standards/alto/ns-v3#"><Layout><Page WIDTH="1000" HEIGHT="1000"><PrintSpace><TextBlock><TextLine>{strings}</TextLine></TextBlock></PrintSpace></Page></Layout></alto>"#
            )
        };
        let run = |replay_alto: String| {
            let mut f = fixture();
            f.paths.cpus = Cpus::Fixed(
                [(13, RYZEN_3900X), (240, I7_1185G7)]
                    .into_iter()
                    .map(|(h, m)| (h, (m.to_owned(), String::new())))
                    .collect(),
            );
            let r = replay(&f, 240, LINUX, true);
            submitted(&f, &r);
            let spool = r.original_spool.clone().unwrap();
            returned_alto_file(&f.job, &spool, &f.job.workunit(), &text, &alto(0));
            returned_alto_file(&f.job, &f.paths.spool, &r.workunit(), &text, &replay_alto);
            block(check_one(&f.paths, &trust(&f), &f.builds, &r, true)).unwrap()
        };
        // A fifth of the layout's words changed with the same text: held.
        let o = run(alto(1));
        assert_eq!(o.status, Status::Mismatch, "{o:?}");
        assert!(o.detail.contains("ALTO word F1"), "{}", o.detail);
        // One word of 400: a match.
        let one = alto(0).replacen(r#"CONTENT="w100x0""#, r#"CONTENT="w100y0""#, 1);
        let o = run(one);
        assert_eq!(o.status, Status::Match, "{o:?}");
    }

    #[test]
    fn a_ratio_bound_does_not_make_the_tier_asymmetric() {
        // 150 words and " x" appended: within the tier either way round, though the length ratio
        // is 1.0013 one way and 0.9987 the other.
        let original = format!("{}\n", ["wordabcde"; 150].join(" "));
        let longer = original.trim_end().to_owned() + " x\n";
        for (a, b) in [(&original, &longer), (&longer, &original)] {
            let (o, _) = compared(a, b, [RYZEN_3900X, I7_1185G7]);
            assert_eq!(o.status, Status::Match, "{o:?}");
        }
        assert_eq!(CROSS_SIMD_SAME_BUILD.min_ratio, 0.0);
        assert!(CROSS_SIMD_SAME_BUILD.max_ratio.is_infinite());
    }

    #[test]
    fn the_cpu_query_names_only_columns_the_host_table_has() {
        // The prod BOINC host table has p_model and no p_features: "Unknown column" made every
        // level None (#1919).
        let query = cpu_query(13);
        assert!(!query.contains("p_features"), "{query}");
        assert!(
            query.contains("p_model") && query.ends_with("WHERE id=13"),
            "{query}"
        );
    }

    #[test]
    fn prod_p_model_strings_give_the_levels_of_hosts_13_and_9() {
        // The strings the BOINC host table holds, with the client's family suffix.
        let ryzen = "AMD Ryzen 9 3900X 12-Core Processor [Family 23 Model 113 Stepping 0]\n";
        let tiger =
            "11th Gen Intel(R) Core(TM) i7-1185G7 @ 3.00GHz [Family 6 Model 140 Stepping 1]\n";
        assert_eq!(simd_from_rows(ryzen), Some(Simd::Avx2));
        assert_eq!(simd_from_rows(tiger), Some(Simd::Avx512));
        assert_eq!(
            Pairing::of(simd_from_rows(ryzen), simd_from_rows(tiger)),
            Pairing::Cross(Simd::Avx2, Simd::Avx512)
        );
    }

    #[test]
    fn a_missing_row_or_column_leaves_the_level_unknown() {
        // No such host: the query returns nothing. A failed query (such as an unknown column)
        // never reaches here, and `Cpus::simd` turns it into None. Either way the pairing is
        // Unknown, which is compared byte for byte.
        assert_eq!(simd_from_rows(""), None);
        assert_eq!(simd_from_rows("\n"), None);
        assert_eq!(simd_from_rows("NULL\n"), None);
        assert_eq!(
            Pairing::of(simd_from_rows(""), Some(Simd::Avx512)),
            Pairing::Unknown
        );
    }

    #[test]
    fn simd_levels_come_from_the_features_or_the_model_table() {
        let level = simd_level;
        // Features win, whatever the model says.
        assert_eq!(level(I7_7700K, "fpu avx avx2 avx512f"), Some(Simd::Avx512));
        assert_eq!(level("", "fpu sse2 avx avx2 fma"), Some(Simd::Avx2));
        assert_eq!(level(I7_1185G7, "fpu sse2 avx"), Some(Simd::Baseline));
        // The model table, for the hosts of this project.
        assert_eq!(level(RYZEN_3900X, ""), Some(Simd::Avx2));
        assert_eq!(level(I7_7700K, ""), Some(Simd::Avx2));
        assert_eq!(level(I7_1185G7, ""), Some(Simd::Avx512));
        assert_eq!(
            level("Intel(R) Core(TM) i9-10900K CPU", ""),
            Some(Simd::Avx2)
        );
        assert_eq!(
            level("11th Gen Intel(R) Core(TM) i7-11700K", ""),
            Some(Simd::Avx512)
        );
        assert_eq!(
            level("12th Gen Intel(R) Core(TM) i7-12700K", ""),
            Some(Simd::Avx2)
        );
        assert_eq!(
            level("Intel(R) Xeon(R) Gold 6130 CPU", ""),
            Some(Simd::Avx512)
        );
        assert_eq!(level("Intel(R) Xeon(R) CPU E5-2680 v4", ""), None);
        assert_eq!(
            level("Intel(R) Core(TM) i9-10980XE CPU @ 3.00GHz", ""),
            Some(Simd::Avx512)
        );
        assert_eq!(
            level("Intel(R) Core(TM) i7-7800X CPU @ 3.50GHz", ""),
            Some(Simd::Avx512)
        );
        assert_eq!(
            level("Intel(R) Core(TM) i7-7740X CPU @ 4.30GHz", ""),
            Some(Simd::Avx2)
        );
        // Not guessed: a Ryzen 7000 series part, an unknown model, nothing.
        assert_eq!(level("AMD Ryzen 9 7950X 16-Core Processor", ""), None);
        assert_eq!(level("", ""), None);
        // Before Haswell there is no AVX2: not the same level as an AVX2 host.
        assert_eq!(
            level("Intel(R) Core(TM) i7-2600 CPU @ 3.40GHz", ""),
            Some(Simd::Baseline)
        );
        assert_eq!(
            level("Intel(R) Core(TM) i7-3770 CPU @ 3.40GHz", ""),
            Some(Simd::Baseline)
        );
        assert_eq!(
            level("Intel(R) Core(TM) i7-4770 CPU @ 3.40GHz", ""),
            Some(Simd::Avx2)
        );
    }

    fn xbuild() -> String {
        format!("sha256:{}", "8".repeat(64))
    }

    /// The fixture with a second, different build `xbuild()` (Windows) listed as a cross-build
    /// pair of LINUX for engine `version`, host 301 trusted for it and a version packaging it.
    fn with_cross_build(f: &mut Fixture, version: &str) {
        let xb = xbuild();
        f.builds = with_build(
            f.builds.clone(),
            &xb,
            "windows_x86_64",
            &"b".repeat(64),
            0.1,
            Some(100),
        );
        let (lo, hi) = if LINUX < xb.as_str() {
            (LINUX.to_owned(), xb.clone())
        } else {
            (xb.clone(), LINUX.to_owned())
        };
        f.builds.cross_build.push(crate::trust::builds::CrossBuild {
            digests: [lo, hi],
            engine_version: version.into(),
            evidence: "a test pair".into(),
            max_cer: 0.1,
            min_f1: 0.9,
        });
        let mut list: serde_json::Value =
            serde_json::from_slice(&std::fs::read(&f.paths.trust).unwrap()).unwrap();
        list["hosts"][&xb] = serde_json::json!([301]);
        std::fs::write(&f.paths.trust, serde_json::to_vec(&list).unwrap()).unwrap();
        let dir = f
            .paths
            .project
            .join("apps")
            .join(crate::submit::NATIVE_APP)
            .join("1.2")
            .join("windows_x86_64");
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(
            dir.join(format!("usnm_native_build_{}.json", &xb[7..])),
            "{}",
        )
        .unwrap();
    }

    /// Checks a replay on the Windows host 301 of `original` (host 13, Linux) against
    /// `replay_text`, the fixture's cross-build pair listed for `version`.
    fn cross_build_compared(
        original: &str,
        replay_text: &str,
        version: &str,
    ) -> (Outcome, Trust, Fixture) {
        let mut f = fixture();
        with_cross_build(&mut f, version);
        let r = replay(&f, 301, &xbuild(), true);
        submitted(&f, &r);
        returned(
            &f.job,
            r.original_spool.as_deref().unwrap(),
            &f.job.workunit(),
            original,
        );
        let target = target_job(&f.job, &xbuild()).unwrap();
        returned(&target, &f.paths.spool, &r.workunit(), replay_text);
        if let Canonical::Fixed(hosts) = &f.paths.canonical {
            hosts.lock().unwrap().insert(r.workunit(), 301);
        }
        let o = block(check_one(&f.paths, &trust(&f), &f.builds, &r, true)).unwrap();
        let t = trust(&f);
        (o, t, f)
    }

    #[test]
    fn a_cross_build_pair_is_offered_only_when_listed_for_the_jobs_engine() {
        let mut f = fixture();
        with_cross_build(&mut f, "5.5.0");
        let t = trust(&f);
        let offer = |builds: &BuildTrust| {
            block(submit_one(
                &f.paths,
                &t,
                builds,
                &[100, 101, 102],
                &replay(&f, 301, &xbuild(), false),
                false,
            ))
            .unwrap()
        };
        assert_eq!(offer(&f.builds).status, Status::Submitted);
        // Not listed: refused, as any build not listed as identical is.
        let mut unlisted = f.builds.clone();
        unlisted.cross_build.clear();
        let o = offer(&unlisted);
        assert_eq!(o.status, Status::Refused);
        assert!(o.detail.contains("not listed as identical"), "{o:?}");
        // Listed for another engine version than the job's: refused.
        let mut other = f.builds.clone();
        other.cross_build.last_mut().unwrap().engine_version = "5.5.4".into();
        let o = offer(&other);
        assert_eq!(o.status, Status::Refused);
        assert!(
            o.detail.contains("cross-build pair for engine 5.5.4"),
            "{o:?}"
        );
    }

    #[test]
    fn a_page_within_the_cross_build_limits_is_a_match_though_the_bytes_differ() {
        let original = page();
        // Four of 400 words read differently: CER about 0.5%, F1 0.99; far from byte-exact.
        let mut replay = original.clone();
        for w in ["w010x", "w120x", "w230x", "w340x"] {
            replay = replay.replacen(w, &w.replace('x', "y"), 1);
        }
        let (o, t, _) = cross_build_compared(&original, &replay, "5.5.0");
        assert_eq!(o.status, Status::Match, "{o:?}");
        assert!(o.detail.contains("cross-build tier"), "{}", o.detail);
        assert!(t.holds.is_empty());
        // Which the same page is not between two hosts of one build, or of a byte-exact pair.
        let (o, _) = compared(&original, &replay, ["", ""]);
        assert_eq!(o.status, Status::Mismatch, "{o:?}");
    }

    #[test]
    fn a_page_outside_the_cross_build_limits_is_no_verdict_and_holds_nobody() {
        let original = page();
        // A tenth of the characters changed: a hard page, not a faulty host.
        let replay: String = original
            .chars()
            .enumerate()
            .map(|(i, c)| if i % 6 == 3 && c != ' ' { 'Z' } else { c })
            .collect();
        let (o, t, f) = cross_build_compared(&original, &replay, "5.5.0");
        assert_eq!(o.status, Status::Outside, "{o:?}");
        assert!(o.detail.contains("nobody held here"), "{}", o.detail);
        assert!(o.detail.contains("not let through"), "{}", o.detail);
        assert!(t.holds.is_empty());
        // The verdict is kept, so it is not compared again.
        let r = replay_of(&f);
        let again = block(check_one(&f.paths, &trust(&f), &f.builds, &r, true)).unwrap();
        assert_eq!(again.status, Status::Outside);
        // A different page entirely is outside too, and still holds nobody.
        let (o, t, _) = cross_build_compared(&original, "something else entirely\n", "5.5.0");
        assert_eq!(o.status, Status::Outside, "{o:?}");
        assert!(t.holds.is_empty());
    }

    fn replay_of(f: &Fixture) -> Replay {
        replay(f, 301, &xbuild(), true)
    }

    /// `page()` with the words `from..to` read differently (`w012x` as `w012<suffix>`).
    fn varied(from: usize, to: usize, suffix: char) -> String {
        let mut text = page();
        for i in from..to {
            text = text.replacen(&format!("w{i:03}x "), &format!("w{i:03}{suffix} "), 1);
        }
        text
    }

    /// The first replay of `original` on host 301 and a third reading on host 302 (both of the
    /// cross-build, hosts of `xbuild()`), the third checked against both. The outcomes of the
    /// first and of the third.
    fn third_reading(first_text: &str, third_text: &str) -> (Outcome, Outcome) {
        let original = page();
        let mut f = fixture();
        with_cross_build(&mut f, "5.5.0");
        let mut list: serde_json::Value =
            serde_json::from_slice(&std::fs::read(&f.paths.trust).unwrap()).unwrap();
        list["hosts"][&xbuild()] = serde_json::json!([301, 302]);
        std::fs::write(&f.paths.trust, serde_json::to_vec(&list).unwrap()).unwrap();
        let target = target_job(&f.job, &xbuild()).unwrap();
        let first = replay(&f, 301, &xbuild(), true);
        submitted(&f, &first);
        returned(
            &f.job,
            first.original_spool.as_deref().unwrap(),
            &f.job.workunit(),
            &original,
        );
        returned(&target, &f.paths.spool, &first.workunit(), first_text);
        let first_outcome =
            block(check_one(&f.paths, &trust(&f), &f.builds, &first, true)).unwrap();
        let mut third = replay(&f, 302, &xbuild(), true);
        submitted(&f, &third);
        returned(&target, &f.paths.spool, &third.workunit(), third_text);
        third.first_host = Some(301);
        let third_outcome =
            block(check_one(&f.paths, &trust(&f), &f.builds, &third, true)).unwrap();
        (first_outcome, third_outcome)
    }

    #[test]
    fn a_third_reading_is_measured_against_the_original_and_the_first_replay() {
        // The first replay differs from the original in 60 of 400 words: outside (F1 0.85).
        let first_text = varied(0, 60, 'y');
        // Identical to the original: agrees with it and not with the first replay.
        let (first, third) = third_reading(&first_text, &page());
        assert_eq!(first.status, Status::Outside, "{first:?}");
        assert_eq!(third.status, Status::Match, "{third:?}");
        assert_eq!(
            third.first.as_ref().map(|p| (p.host, p.agrees)),
            Some((301, false))
        );
        // Identical to the first replay: outside the original, within the first.
        let (_, third) = third_reading(&first_text, &first_text);
        assert_eq!(third.status, Status::Outside, "{third:?}");
        let pair = third.first.expect("a third reading carries its first pair");
        assert!(
            pair.agrees && pair.cer == 0.0 && pair.word_f1 == 1.0,
            "{pair:?}"
        );
        assert_eq!(pair.image, xbuild());
        // Halfway between the two: within the limits of both.
        let (_, third) = third_reading(&first_text, &varied(0, 30, 'y'));
        assert_eq!(third.status, Status::Match, "{third:?}");
        assert!(third.first.unwrap().agrees);
        // Different from both: outside the original and the first replay.
        let (_, third) = third_reading(&first_text, &varied(200, 260, 'z'));
        assert_eq!(third.status, Status::Outside, "{third:?}");
        assert!(!third.first.unwrap().agrees);
    }

    #[test]
    fn a_third_reading_whose_first_replay_is_gone_is_unverified() {
        let original = page();
        let mut f = fixture();
        with_cross_build(&mut f, "5.5.0");
        let mut third = replay(&f, 301, &xbuild(), true);
        submitted(&f, &third);
        returned(
            &f.job,
            third.original_spool.as_deref().unwrap(),
            &f.job.workunit(),
            &original,
        );
        let target = target_job(&f.job, &xbuild()).unwrap();
        returned(&target, &f.paths.spool, &third.workunit(), &original);
        third.first_host = Some(302);
        let o = block(check_one(&f.paths, &trust(&f), &f.builds, &third, true)).unwrap();
        assert_eq!(o.status, Status::Unverified, "{o:?}");
        assert!(
            o.detail.contains("first replay on host 302"),
            "{}",
            o.detail
        );
    }

    #[test]
    fn a_pair_under_f1_half_carries_both_texts_for_the_loc_scoring() {
        let original = page();
        let (o, _, _) = cross_build_compared(&original, "something else entirely\n", "5.5.0");
        let texts = o.texts.expect("a pair under F1 0.50 carries its texts");
        // The texts are the ALTO's, so line ends are the result's, not the fixture's.
        assert_eq!(texts.original.trim(), original.trim());
        assert_eq!(texts.replay.trim(), "something else entirely");
        // A pair at 0.85 does not, nor does a match.
        let (o, _, _) = cross_build_compared(&original, &varied(0, 60, 'y'), "5.5.0");
        assert_eq!(o.status, Status::Outside);
        assert!(o.texts.is_none());
    }

    #[test]
    fn every_compared_pair_carries_its_log_numbers() {
        // A pass, the pair log's first case: the measures, both builds and the peer's gate.
        let original = page();
        let mut close = original.clone();
        close = close.replacen("w010x", "w010y", 1);
        let (o, _, _) = cross_build_compared(&original, &close, "5.5.0");
        assert_eq!(o.status, Status::Match, "{o:?}");
        let pair = o.pair.expect("a match carries its pair");
        assert_eq!(pair.source_image, LINUX);
        assert_eq!(pair.target_image, xbuild());
        assert!(pair.cer > 0.0 && pair.cer < 0.01, "{pair:?}");
        assert!(pair.word_f1 > 0.99 && pair.word_f1 < 1.0, "{pair:?}");
        assert!((pair.length_ratio - 1.0).abs() < 0.01);
        assert_eq!(pair.peer_gate, "unweighed");
        assert!(pair.peer_gate_pass);
        // An outside pair carries them too, and survives the journal's JSON.
        let (o, _, f) = cross_build_compared(&original, "something else entirely\n", "5.5.0");
        assert_eq!(o.status, Status::Outside);
        let pair = o.pair.clone().unwrap();
        assert!(pair.word_f1 < 0.5 && pair.cer > 0.5, "{pair:?}");
        let again = block(check_one(
            &f.paths,
            &trust(&f),
            &f.builds,
            &replay_of(&f),
            true,
        ))
        .unwrap();
        assert_eq!(again.pair, Some(pair));
        let json = serde_json::to_string(&again).unwrap();
        assert!(json.contains("\"word_f1\""), "{json}");
    }

    #[test]
    fn the_peers_completeness_gate_is_weighed_when_loc_text_is_there() {
        let f = fixture();
        let loc = page();
        let short = "w001 w002 w003\n";
        let ours = Returned {
            image: LINUX.into(),
            text: loc.clone(),
            ..Default::default()
        };
        let peer = Returned {
            image: xbuild(),
            text: short.into(),
            ..Default::default()
        };
        let pair = measure(&ours, &peer, &f.job, Some(&loc));
        assert_eq!(pair.peer_gate, "short");
        assert!(!pair.peer_gate_pass);
        let whole = Returned {
            image: xbuild(),
            text: loc.clone(),
            ..Default::default()
        };
        let pair = measure(&ours, &whole, &f.job, Some(&loc));
        assert_eq!(
            (pair.peer_gate.as_str(), pair.peer_gate_pass),
            ("pass", true)
        );
        assert_eq!(pair.cer, 0.0);
    }

    #[test]
    fn a_cross_build_replay_for_another_engine_version_is_unverified() {
        let original = page();
        let (o, t, _) = cross_build_compared(&original, &original, "5.5.4");
        assert_eq!(o.status, Status::Unverified, "{o:?}");
        assert!(t.holds.is_empty());
    }

    #[test]
    fn identical_cross_build_pages_match_and_the_exact_tiers_are_unchanged() {
        let original = page();
        let (o, _, _) = cross_build_compared(&original, &original, "5.5.0");
        assert_eq!(o.status, Status::Match, "{o:?}");
        // A pair listed as equivalent never takes the cross-build tier, even if also listed.
        let f = fixture();
        let mut both = f.builds.clone();
        let pair = both.equivalent[0].digests.clone();
        both.cross_build.push(crate::trust::builds::CrossBuild {
            digests: pair.clone(),
            engine_version: "5.5.0".into(),
            evidence: "x".into(),
            max_cer: 0.1,
            min_f1: 0.9,
        });
        assert!(both.cross_build(&pair[0], &pair[1]).is_none());
    }

    #[test]
    fn limits_of_the_cross_simd_tier_are_the_coordinators() {
        assert_eq!(CROSS_SIMD_SAME_BUILD.max_cer, 0.002);
        assert_eq!(CROSS_SIMD_SAME_BUILD.min_f1, 0.995);
    }

    #[test]
    fn a_release_after_review_lifts_one_hold_and_is_kept_on_record() {
        let f = fixture();
        let r = replay(&f, 240, LINUX, true);
        submitted(&f, &r);
        returned(
            &f.job,
            r.original_spool.as_deref().unwrap(),
            &f.job.workunit(),
            "HELLO\n",
        );
        returned(&f.job, &f.paths.spool, &r.workunit(), "HELL0\n");
        block(check_one(&f.paths, &trust(&f), &f.builds, &r, true)).unwrap();
        assert!(Trust::release_hold(&f.paths.trust, LINUX, 240, "").is_err());
        assert!(Trust::release_hold(&f.paths.trust, LINUX, 999, "looked").is_err());
        let release = Trust::release_hold(
            &f.paths.trust,
            LINUX,
            240,
            "replica disk fault, scan re-read matches host 13",
        )
        .unwrap();
        assert_eq!(release.hold.peer, 13);
        let t = trust(&f);
        assert!(t.held_host(LINUX, 240).is_none());
        assert!(t.held_host(LINUX, 13).is_some());
        let ledger =
            std::fs::read_to_string(f.paths.trust.with_file_name("holds-released.jsonl")).unwrap();
        assert!(ledger.contains("replica disk fault"));
        Trust::release_hold(&f.paths.trust, LINUX, 13, "reviewed").unwrap();
        assert!(trust(&f).holds.is_empty());
        assert!(trust(&f).refuse_job(&f.job, Some(13)).is_none());
    }

    #[test]
    fn a_failed_or_unverifiable_replay_is_no_verdict_and_holds_nobody() {
        let f = fixture();
        let r = replay(&f, 240, LINUX, true);
        submitted(&f, &r);
        std::fs::write(f.paths.spool.join(format!("{}_error", r.workunit())), "").unwrap();
        assert_eq!(
            block(check_one(&f.paths, &trust(&f), &f.builds, &r, true))
                .unwrap()
                .status,
            Status::Failed
        );
        let r2 = replay(&f, 241, LINUX, true);
        submitted(&f, &r2);
        returned(&f.job, &f.paths.spool, &r2.workunit(), "HELLO\n");
        // Host 241 isn't trusted, and the original is gone: unverified either way.
        assert_eq!(
            block(check_one(&f.paths, &trust(&f), &f.builds, &r2, true))
                .unwrap()
                .status,
            Status::Unverified
        );
        assert!(trust(&f).holds.is_empty());
    }

    #[test]
    fn holds_survive_a_merge() {
        let f = fixture();
        let r = replay(&f, 240, LINUX, true);
        submitted(&f, &r);
        returned(
            &f.job,
            r.original_spool.as_deref().unwrap(),
            &f.job.workunit(),
            "HELLO\n",
        );
        returned(&f.job, &f.paths.spool, &r.workunit(), "HELL0\n");
        block(check_one(&f.paths, &trust(&f), &f.builds, &r, true)).unwrap();
        let held = trust(&f);
        let mut fresh = held.clone();
        fresh.holds.clear();
        assert_eq!(fresh.merge(&held).unwrap().holds, held.holds);
        assert_eq!(held.merge(&fresh).unwrap().holds, held.holds);
    }

    #[test]
    fn each_result_is_attributed_to_the_host_boinc_recorded() {
        let f = fixture();
        // The list says host 13 returned the original, BOINC says host 14: no replay.
        canonical(&f, &f.job.workunit(), 14);
        let o = block(submit_one(
            &f.paths,
            &trust(&f),
            &f.builds,
            &[100],
            &replay(&f, 240, LINUX, false),
            false,
        ))
        .unwrap();
        assert_eq!(o.status, Status::Refused);
        assert!(o.detail.contains("canonical"), "{o:?}");
        // Different bytes from a replay BOINC credits to another host: no verdict, nobody held.
        canonical(&f, &f.job.workunit(), 13);
        let r = replay(&f, 240, LINUX, true);
        submitted(&f, &r);
        canonical(&f, &r.workunit(), 999);
        returned(
            &f.job,
            r.original_spool.as_deref().unwrap(),
            &f.job.workunit(),
            "HELLO\n",
        );
        returned(&f.job, &f.paths.spool, &r.workunit(), "HELL0\n");
        let o = block(check_one(&f.paths, &trust(&f), &f.builds, &r, true)).unwrap();
        assert_eq!(o.status, Status::Unverified, "{o:?}");
        assert!(trust(&f).holds.is_empty());
    }

    #[test]
    fn an_unreadable_replay_file_is_tried_again_not_judged() {
        let f = fixture();
        let r = replay(&f, 240, LINUX, true);
        submitted(&f, &r);
        returned(
            &f.job,
            r.original_spool.as_deref().unwrap(),
            &f.job.workunit(),
            "HELLO\n",
        );
        returned(&f.job, &f.paths.spool, &r.workunit(), "HELLO\n");
        let text = f
            .paths
            .spool
            .join(format!("{}__file_text.txt", r.workunit()));
        std::fs::remove_file(&text).unwrap();
        let o = block(check_one(&f.paths, &trust(&f), &f.builds, &r, true)).unwrap();
        assert_eq!(o.status, Status::Pending, "{o:?}");
        assert!(trust(&f).holds.is_empty());
        std::fs::write(&text, "HELLO\n").unwrap();
        assert_eq!(
            block(check_one(&f.paths, &trust(&f), &f.builds, &r, true))
                .unwrap()
                .status,
            Status::Match
        );
    }

    #[test]
    fn a_mismatch_recorded_before_its_holds_completes_them() {
        let f = fixture();
        let r = replay(&f, 240, LINUX, true);
        submitted(&f, &r);
        // As a run that stopped after journaling the verdict and before writing the holds.
        let path = journal_path(&f.paths.root, &r);
        let mut journal: Journal = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        journal.source_image = Some(LINUX.into());
        journal.stage = "holding".into();
        journal.verdict = Some(outcome(&r, Status::Mismatch, "recorded"));
        atomic(&path, &serde_json::to_vec(&journal).unwrap()).unwrap();
        assert!(trust(&f).holds.is_empty());
        let o = block(check_one(&f.paths, &trust(&f), &f.builds, &r, true)).unwrap();
        assert_eq!(o.status, Status::Mismatch);
        assert_eq!(
            trust(&f).holds[LINUX].keys().copied().collect::<Vec<_>>(),
            vec![13, 240]
        );
        // Once complete, a released hold isn't written again by reading the verdict.
        Trust::release_hold(&f.paths.trust, LINUX, 240, "reviewed").unwrap();
        let o = block(check_one(&f.paths, &trust(&f), &f.builds, &r, true)).unwrap();
        assert_eq!(o.status, Status::Mismatch);
        assert!(trust(&f).held_host(LINUX, 240).is_none());
    }

    #[test]
    fn a_judged_replays_files_leave_the_results_directory() {
        let f = fixture();
        let r = replay(&f, 240, LINUX, true);
        submitted(&f, &r);
        returned(
            &f.job,
            r.original_spool.as_deref().unwrap(),
            &f.job.workunit(),
            "HELLO\n",
        );
        returned(&f.job, &f.paths.spool, &r.workunit(), "HELLO\n");
        block(check_one(&f.paths, &trust(&f), &f.builds, &r, true)).unwrap();
        assert_eq!(std::fs::read_dir(&f.paths.spool).unwrap().count(), 0);
        let kept = journal_path(&f.paths.root, &r)
            .parent()
            .unwrap()
            .join("replay");
        assert!(kept
            .join(format!("{}__file_text.txt", r.workunit()))
            .is_file());
        // The original's files are the plan's, and stay.
        let original = r.original_spool.as_deref().unwrap();
        assert!(original
            .join(format!("{}__file_text.txt", f.job.workunit()))
            .is_file());
    }

    #[test]
    fn an_oversized_replay_is_judged_without_being_read_whole() {
        let f = fixture();
        let r = replay(&f, 240, LINUX, true);
        returned(&f.job, &f.paths.spool, &r.workunit(), "HELLO\n");
        let text = f
            .paths
            .spool
            .join(format!("{}__file_text.txt", r.workunit()));
        std::fs::write(&text, vec![b'a'; boinc::MAX_TEXT + 10]).unwrap();
        let files = super::super::spot::fetch(&f.paths.spool, &r.workunit()).unwrap();
        assert!(super::super::spot::judge(&f.job, files).is_err());
    }

    #[test]
    fn an_archived_original_is_no_replay_and_no_verdict() {
        let f = fixture();
        let r = replay(&f, 240, LINUX, true);
        submitted(&f, &r);
        returned(&f.job, &f.paths.spool, &r.workunit(), "HELLO\n");
        std::fs::remove_dir_all(crate::dir(&f.paths.jobs_root, &f.job.id).unwrap()).unwrap();
        let o = block(check_one(&f.paths, &trust(&f), &f.builds, &r, true)).unwrap();
        assert_eq!(o.status, Status::Unverified, "{o:?}");
        let o = block(submit_one(
            &f.paths,
            &trust(&f),
            &f.builds,
            &[100],
            &replay(&f, 241, LINUX, false),
            false,
        ))
        .unwrap();
        assert_eq!(o.status, Status::Refused);
        assert!(o.detail.starts_with("original journal"), "{o:?}");
    }

    #[test]
    fn a_verdict_whose_files_were_not_all_moved_finishes_the_move() {
        let f = fixture();
        let r = replay(&f, 240, LINUX, true);
        submitted(&f, &r);
        returned(&f.job, &f.paths.spool, &r.workunit(), "HELLO\n");
        // As a run that stopped after journaling a match and before moving its files.
        let path = journal_path(&f.paths.root, &r);
        let mut journal: Journal = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        journal.stage = "keeping".into();
        journal.verdict = Some(outcome(&r, Status::Match, "recorded"));
        atomic(&path, &serde_json::to_vec(&journal).unwrap()).unwrap();
        let o = block(check_one(&f.paths, &trust(&f), &f.builds, &r, true)).unwrap();
        assert_eq!(o.status, Status::Match);
        assert_eq!(std::fs::read_dir(&f.paths.spool).unwrap().count(), 0);
        let journal: Journal = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        assert_eq!(journal.stage, "compared");
    }
}
