//! Held-out transcription experiments on public gold crops. References never enter a workunit.
use super::{doc_id::DocId, outputs, units, JOB_FILE, PAGE_FILE};
use crate::{atomic, read};
use anyhow::{ensure, Context};
use image::GenericImageView as _;
use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::{
    collections::{BTreeMap, HashMap},
    path::{Path, PathBuf},
};
use usnm_core::page_id::{PageId, Source};
use usnm_ocr_contract::{
    boinc::sha256,
    quality::{Input, MAX_SCAN},
    qwen::{
        BundlePage, Crop, Engine, Job, Outcome, Precut, Snippet, MAX_BUNDLE_CROPS,
        MAX_BUNDLE_PAGES, MAX_CROPS, MAX_DEADLINE_SECS, MAX_JOB_JSON, MAX_READINGS,
        STAGE_MAX_BUNDLE_CROPS, STAGE_MAX_JOB_JSON, STAGE_MAX_READINGS, VERSION,
    },
};
use usnm_ocr_quality::align::{align, Op};
use usnm_ocr_survey::score;

const MANIFEST: &str = "benchmark.json";
pub const NOTICE_FILE: &str = "NOTICE.txt";
/// The longest `NOTICE.txt` of any unit. A pre-cut unit of [`MAX_BUNDLE_CROPS`] crops, each with
/// a source of its own at about 500 bytes, needs about 1 MiB.
pub const MAX_NOTICE: usize = 2 * 1024 * 1024;
/// The longest notice of one crop, and of a unit that is not pre-cut, which packs as it always
/// has.
const MAX_PLAIN_NOTICE: usize = 64 * 1024;
/// What a pre-cut benchmark unit's `page.jpg` holds: the dataset's own crop files, not
/// re-encoded, so a model reads the pixels it would read in a one-crop unit.
const PRECUT_SOURCE: &str = "precut:original";

fn notice(provenance: &Value) -> anyhow::Result<Vec<u8>> {
    let field = |name: &str| {
        provenance[name]
            .as_str()
            .filter(|s| !s.trim().is_empty())
            .with_context(|| format!("missing source {name}"))
    };
    let license = field("source_license")?;
    let upper = license.to_uppercase().replace(' ', "-");
    let url = if upper.contains("CC-BY-NC-SA-4.0") {
        "https://creativecommons.org/licenses/by-nc-sa/4.0/"
    } else if upper.contains("CC-BY-NC-4.0") {
        "https://creativecommons.org/licenses/by-nc/4.0/"
    } else if upper.contains("CC-BY-SA-4.0") {
        "https://creativecommons.org/licenses/by-sa/4.0/"
    } else if upper.contains("CC-BY-4.0") {
        "https://creativecommons.org/licenses/by/4.0/"
    } else if upper.contains("CC0-1.0") {
        "https://creativecommons.org/publicdomain/zero/1.0/"
    } else if upper.contains("APACHE-2.0") {
        // American Stories' transcriptions (#968's en-as); its page images are public domain.
        "https://www.apache.org/licenses/LICENSE-2.0"
    } else if upper
        .split(|c: char| !c.is_ascii_alphanumeric())
        .any(|p| p == "NKC")
    {
        // rightsstatements.org "No Known Copyright" (#2309's Chronicling America crops). A
        // rights statement, not a licence or a public-domain mark.
        "http://rightsstatements.org/vocab/NKC/1.0/"
    } else {
        anyhow::bail!("unsupported source licence");
    };
    let bytes = format!(
        "Source: {}\nAttribution: {}\nLicence: {license}\nLicence terms: {url}\n\
         Modifications: cropped/re-encoded by the public dataset converter where applicable; \
         this campaign redistributes those crop bytes unchanged. No reference text is included.\n",
        field("source_url")?,
        field("source_attribution")?,
    )
    .into_bytes();
    ensure!(
        bytes.len() <= MAX_PLAIN_NOTICE,
        "source notices exceed size limit"
    );
    Ok(bytes)
}

#[derive(Debug, Clone)]
pub struct Options {
    pub crops: PathBuf,
    pub root: PathBuf,
    pub engine: Engine,
    pub max_crops: usize,
    pub timeout_secs: u32,
    /// `None` stages a new root with [`DocIds::Sample`] and an existing one with its own spelling.
    pub doc_ids: Option<DocIds>,
    /// The request version every staged job carries (1 stages as before #1776).
    pub prompt_version: u32,
    /// Pin every staged job to this model of `engine`, by name; `None` leaves the choice to the
    /// host's plan class, as before #1776.
    pub model: Option<String>,
    /// Crops a unit carries: 1 stages one unit per crop, as before; more packs up to that many
    /// consecutive crops into one bundle unit (`Job.pages`, at most [`MAX_BUNDLE_PAGES`]), each
    /// crop a bundle page with its own doc id and its JPEG bytes unchanged in the bundle's
    /// `page.jpg`.
    pub bundle_size: usize,
    /// Crops a bundle page carries: 1, as before; more, up to [`MAX_CROPS`], puts consecutive
    /// crops of one language, group and dataset on a page, so a unit can hold more than
    /// [`MAX_BUNDLE_PAGES`], up to [`MAX_BUNDLE_CROPS`]. Such a unit is pre-cut (#2089) and
    /// needs a worker that reads job version 2; one past the `STAGE_MAX_*` limits (about 250
    /// crops) needs an app version after 1.23.
    pub crops_per_page: usize,
    /// Stage crops that carry no reference text (#2309's canary): rows must have no
    /// transcription, and collect writes readings and coverage but no CER/WER.
    pub unscored: bool,
}

/// How a campaign spells each crop's `doc_id`. Both pass every released worker's check.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, clap::ValueEnum)]
pub enum DocIds {
    /// `benchmark-<sha256 of the crop id>`, as every campaign staged before #983.
    Legacy,
    /// `sample-<source_dataset>_<crop id>`, the crop's sample id (ADR-0026) in wire form.
    #[default]
    Sample,
}

/// The spelling to stage with. A campaign is frozen, so an existing root's own spelling is the
/// only one that can stage it again; `opts.doc_ids` asking for the other is refused later.
fn spelling(opts: &Options) -> anyhow::Result<DocIds> {
    let path = opts.root.join(MANIFEST);
    if opts.doc_ids.is_some() || !path.exists() {
        return Ok(opts.doc_ids.unwrap_or_default());
    }
    let old: Manifest = serde_json::from_slice(&std::fs::read(&path)?)?;
    let first = old.entries.first().context("invalid benchmark manifest")?;
    Ok(match DocId::parse(&first.job.doc_id)? {
        DocId::LegacyBenchmark { .. } => DocIds::Legacy,
        DocId::Page(_) => DocIds::Sample,
    })
}

#[derive(Debug, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
struct Entry {
    job: Job,
    reference: Value,
    provenance: Value,
}

#[derive(Debug, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
struct Manifest {
    v: u32,
    source_sha256: String,
    source_manifest_sha256: String,
    /// One per crop, in `crops.jsonl` order. Without `bundles` each entry's job is a unit.
    entries: Vec<Entry>,
    /// With `--bundle-size` over 1, the units: each a bundle of consecutive entries' jobs.
    /// The entries' own jobs are then never sent.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    bundles: Vec<Bundle>,
    /// Staged with `--unscored`: no entry has a reference text, and collect scores nothing.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    unscored: bool,
}

#[derive(Debug, Serialize, Deserialize, PartialEq)]
#[serde(deny_unknown_fields)]
struct Bundle {
    job: Job,
    /// The crop ids of its pages, in page order and, on a page, in crop order.
    crops: Vec<String>,
}

/// A unit as submit sends it, with its `page.jpg` and `NOTICE.txt`.
struct Unit<'a> {
    job: &'a Job,
    image: Vec<u8>,
    notice: Vec<u8>,
}

/// Each distinct crop notice once, in crop order.
fn merge_notices<'a>(notices: impl IntoIterator<Item = &'a Vec<u8>>) -> Vec<u8> {
    let mut out: Vec<u8> = Vec::new();
    let mut seen = std::collections::BTreeSet::new();
    for n in notices {
        if seen.insert(n) {
            if !out.is_empty() {
                out.push(b'\n');
            }
            out.extend_from_slice(n);
        }
    }
    out
}

/// The limits units are packed to.
#[derive(Clone, Copy)]
struct Limits {
    crops: usize,
    notice: usize,
    job_json: usize,
    readings: usize,
}

impl Limits {
    /// What the packing used before units could pass [`STAGE_MAX_BUNDLE_CROPS`] crops. A campaign
    /// staged then is staged again to these, or its units would change.
    const FIRST: Self = Self {
        crops: STAGE_MAX_BUNDLE_CROPS,
        notice: MAX_PLAIN_NOTICE,
        job_json: STAGE_MAX_JOB_JSON,
        readings: STAGE_MAX_READINGS,
    };

    fn current(precut: bool) -> Self {
        Self {
            crops: MAX_BUNDLE_CROPS,
            notice: if precut { MAX_NOTICE } else { MAX_PLAIN_NOTICE },
            job_json: MAX_JOB_JSON,
            readings: MAX_READINGS,
        }
    }
}

/// What ended a unit or a page that no limit ended.
const END_OF_CROPS: &str = "no more crops";

/// A bundle with its `page.jpg` and `NOTICE.txt` bytes.
struct Packed {
    bundle: Bundle,
    /// Why it holds no more pages, for the staging report.
    ended_by: &'static str,
    image: Vec<u8>,
    notice: Vec<u8>,
}

/// One bundle page: a crop, or with `--crops-per-page` several whose images are sent pre-cut.
struct Group {
    job: Job,
    /// Why it holds no more crops, for the staging report.
    ended_by: &'static str,
    image: Vec<u8>,
    /// Each crop's own notice, so that a unit repeats none its pages share.
    notices: Vec<Vec<u8>>,
    /// Each crop's image file, in the page's crop order.
    files: Vec<Input>,
}

/// Puts up to `per_page` consecutive entries of one language, group and source dataset on a
/// page named after its first crop. At 1 each page is its entry's own job, as before.
fn group(
    entries: &[Entry],
    images: &[Vec<u8>],
    notices: &[Vec<u8>],
    per_page: usize,
    notice_limit: usize,
) -> anyhow::Result<Vec<Group>> {
    let same = |a: &Entry, b: &Entry| {
        a.job.language == b.job.language
            && a.job.group == b.job.group
            && a.provenance["source_dataset"] == b.provenance["source_dataset"]
    };
    let mut out = Vec::new();
    let mut start = 0;
    while start < entries.len() {
        let mut end = start + 1;
        let mut bytes = images[start].len();
        let ended_by = loop {
            if end == entries.len() {
                break END_OF_CROPS;
            } else if end - start == per_page {
                break "--crops-per-page";
            } else if !same(&entries[start], &entries[end]) {
                break "another language, group or dataset";
            } else if bytes + images[end].len() > MAX_SCAN {
                break "image bytes";
            } else if merge_notices(&notices[start..=end]).len() > notice_limit {
                break "NOTICE.txt bytes";
            }
            bytes += images[end].len();
            end += 1;
        };
        let image = images[start..end].concat();
        let mut job = entries[start].job.clone();
        if end - start > 1 {
            job.crops = entries[start..end]
                .iter()
                .flat_map(|e| e.job.crops.iter().cloned())
                .collect();
            let notice = merge_notices(&notices[start..end]);
            job.input = Input::of(&image, &format!("benchmark:{}", sha256(&notice)));
            job.id = job.identity()?;
            job.validate()?;
        }
        out.push(Group {
            job,
            ended_by,
            image,
            notices: notices[start..end].to_vec(),
            files: entries[start..end]
                .iter()
                .map(|e| e.job.input.clone())
                .collect(),
        });
        start = end;
    }
    Ok(out)
}

/// A pre-cut unit's deadline: one crop's, once per crop. A unit within the limits of every
/// released app version keeps the staged units' ceiling; a larger one may run up to
/// [`MAX_DEADLINE_SECS`].
fn unit_deadline(per_crop_secs: u32, crops: usize) -> u32 {
    if crops <= STAGE_MAX_BUNDLE_CROPS {
        return super::stage::bundle_deadline(per_crop_secs, crops);
    }
    let crops = u32::try_from(crops).unwrap_or(u32::MAX);
    per_crop_secs.saturating_mul(crops).min(MAX_DEADLINE_SECS)
}

/// The unit that holds `pages`. Pre-cut, its `page.jpg` is the crop files end to end, which is
/// what the pages' images are too, and a snippet names each.
fn unit_job(pages: &[Group], blob: Input, precut: bool) -> anyhow::Result<Job> {
    let jobs: Vec<Job> = pages.iter().map(|p| p.job.clone()).collect();
    let shipped = Input {
        source: PRECUT_SOURCE.into(),
        ..blob.clone()
    };
    let mut job = super::stage::bundle_job(&jobs, blob)?;
    if !precut {
        return Ok(job);
    }
    // The staged time limit is for one crop, as in a unit of one crop a page.
    let limit = |secs| unit_deadline(secs, job.crops.len());
    (job.cpu_timeout_secs, job.gpu_timeout_secs) = (
        limit(jobs[0].cpu_timeout_secs),
        limit(jobs[0].gpu_timeout_secs),
    );
    let mut offset = 0;
    let snippets = pages
        .iter()
        .flat_map(|p| &p.files)
        .map(|f| {
            let snippet = Snippet {
                bytes: f.bytes,
                offset,
                sha256: f.sha256.clone(),
            };
            offset += f.bytes;
            snippet
        })
        .collect();
    job.with_precut(Precut {
        input: shipped,
        snippets,
    })
}

/// The limit `pages` pass as one unit, or `None` when the workers accept it: its crops, its
/// images, its notices, its `qwen.json` and its longest `readings.json` each have one.
fn limit_passed(
    pages: &[Group],
    precut: bool,
    limits: Limits,
) -> anyhow::Result<Option<&'static str>> {
    let jobs: Vec<Job> = pages.iter().map(|p| p.job.clone()).collect();
    let crops: usize = jobs.iter().map(|j| j.crops.len()).sum();
    let bytes: usize = pages.iter().map(|p| p.image.len()).sum();
    if crops > limits.crops {
        return Ok(Some("crops"));
    }
    if bytes > usnm_ocr_contract::quality::MAX_BUNDLE_SCAN {
        return Ok(Some("image bytes"));
    }
    if merge_notices(pages.iter().flat_map(|p| &p.notices)).len() > limits.notice {
        return Ok(Some("NOTICE.txt bytes"));
    }
    let json = if precut {
        // Placeholder checksums, as long as the real ones.
        let blob = Input {
            bytes: bytes as u64,
            sha256: "0".repeat(64),
            source: format!("benchmark:{}", "0".repeat(64)),
        };
        serde_json::to_vec_pretty(&unit_job(pages, blob, true)?)?.len()
    } else {
        super::stage::bundle_json_len(&jobs)?
    };
    if json > limits.job_json {
        return Ok(Some("qwen.json bytes"));
    }
    if super::stage::longest_readings_len(&jobs)? > limits.readings {
        return Ok(Some("readings.json bytes"));
    }
    Ok(None)
}

/// Packs `pages` into bundles of up to `size` consecutive pages, splitting early where a
/// bundle would pass the workers' limits.
fn pack(pages: &[Group], size: usize, precut: bool, limits: Limits) -> anyhow::Result<Vec<Packed>> {
    let mut out = Vec::new();
    let mut start = 0;
    while start < pages.len() {
        if precut {
            if let Some(limit) = limit_passed(&pages[start..=start], precut, limits)? {
                anyhow::bail!(
                    "{}: one page's crops pass a unit's limit on {limit}; use a smaller \
                     --crops-per-page",
                    pages[start].job.doc_id
                );
            }
        }
        let mut end = start + 1;
        let ended_by = loop {
            if end == pages.len() {
                break END_OF_CROPS;
            } else if end - start == size {
                break "--bundle-size";
            } else if let Some(limit) = limit_passed(&pages[start..=end], precut, limits)? {
                break limit;
            }
            end += 1;
        };
        let unit = &pages[start..end];
        let mut image = Vec::with_capacity(unit.iter().map(|p| p.image.len()).sum());
        for p in unit {
            image.extend_from_slice(&p.image);
        }
        let notice = merge_notices(unit.iter().flat_map(|p| &p.notices));
        let blob = Input::of(&image, &format!("benchmark:{}", sha256(&notice)));
        let job = unit_job(unit, blob, precut)?;
        job.validate()?;
        let crops = unit
            .iter()
            .flat_map(|p| p.job.crops.iter().map(|c| c.id.clone()))
            .collect();
        out.push(Packed {
            bundle: Bundle { job, crops },
            ended_by,
            image,
            notice,
        });
        start = end;
    }
    Ok(out)
}

/// Whether `packed` is the `staged` bundles, unit for unit.
fn holds(staged: &[Bundle], packed: &[Packed]) -> bool {
    staged.iter().eq(packed.iter().map(|p| &p.bundle))
}

/// How many crops the units hold, and what ended each unit and, pre-cut, each page: a unit far
/// smaller than asked for is a job far shorter than planned.
fn packing_report(units: &[Packed], pages: &[Group], precut: bool) -> String {
    let counts = |ends: &mut dyn Iterator<Item = &'static str>| {
        let mut n: BTreeMap<&str, usize> = BTreeMap::new();
        for end in ends {
            *n.entry(end).or_default() += 1;
        }
        let list: Vec<String> = n.iter().map(|(end, n)| format!("{end} ({n})")).collect();
        list.join(", ")
    };
    let sizes = || units.iter().map(|u| u.bundle.crops.len());
    let mut out = format!(
        "{} units of {} to {} crops; units ended by: {}",
        units.len(),
        sizes().min().unwrap_or(0),
        sizes().max().unwrap_or(0),
        counts(&mut units.iter().map(|u| u.ended_by))
    );
    if precut {
        out += &format!(
            "; pages ended by: {}",
            counts(&mut pages.iter().map(|p| p.ended_by))
        );
    }
    out
}

/// One model per campaign prevents a hardware-dependent fallback from confounding a comparison.
pub fn stage(opts: &Options) -> anyhow::Result<usize> {
    let (count, report) = stage_reporting(opts)?;
    if let Some(report) = report {
        eprintln!("benchmark staging: {report}");
    }
    Ok(count)
}

/// [`stage`], with its [`packing_report`] when it packs bundles.
fn stage_reporting(opts: &Options) -> anyhow::Result<(usize, Option<String>)> {
    super::check_no_hold(&opts.root)?;
    ensure!(opts.max_crops > 0, "--max-crops must be positive");
    ensure!(
        (1..=MAX_BUNDLE_PAGES).contains(&opts.bundle_size),
        "--bundle-size must be 1 to {MAX_BUNDLE_PAGES}"
    );
    ensure!(
        (1..=MAX_CROPS).contains(&opts.crops_per_page),
        "--crops-per-page must be 1 to {MAX_CROPS}"
    );
    ensure!(
        opts.crops_per_page == 1 || opts.bundle_size > 1,
        "--crops-per-page needs a --bundle-size over 1"
    );
    ensure!(
        opts.engine.models.len() == 1,
        "benchmark requires exactly one model"
    );
    if let Some(pin) = &opts.model {
        ensure!(
            *pin == opts.engine.models[0].name,
            "--model {pin} is not the engine's one model"
        );
    }
    let doc_ids = spelling(opts)?;
    let source = std::fs::read(&opts.crops)?;
    let rows = score::read_jsonl(&opts.crops)?;
    ensure!(!rows.is_empty(), "no benchmark crops");
    if opts.unscored {
        ensure!(
            rows.iter().all(|r| r
                .get("transcription")
                .is_none_or(|t| t.as_str().is_some_and(|t| t.is_empty()))),
            "an unscored benchmark carries no reference text"
        );
        // invalid_crops' duplicate check still applies: a repeated crop id would stage two
        // entries for one reading and fail at collect.
        let mut seen = std::collections::BTreeSet::new();
        ensure!(
            rows.iter()
                .all(|r| seen.insert(r.get("crop_id").map(|c| c.to_string()))),
            "duplicate crop_id in an unscored benchmark"
        );
    } else {
        ensure!(
            score::invalid_crops(&rows, true).is_empty(),
            "benchmark requires valid, reviewed human transcriptions"
        );
    }
    let base = opts
        .crops
        .parent()
        .context("crops has no parent")?
        .canonicalize()?;
    ensure!(
        base.join("LICENSES").is_dir(),
        "dataset has no LICENSES provenance directory"
    );
    let source_manifest = std::fs::read(base.join("manifest.jsonl"))?;
    let mut metadata = BTreeMap::new();
    for row in score::read_jsonl(&base.join("manifest.jsonl"))? {
        let cid = row["crop_id"]
            .as_str()
            .context("manifest has no crop_id")?
            .to_string();
        ensure!(
            metadata.insert(cid, row).is_none(),
            "duplicate manifest crop"
        );
    }
    let mut entries = Vec::new();
    let mut images = Vec::new();
    let mut notices = Vec::new();
    for row in rows.into_iter().take(opts.max_crops) {
        ensure!(
            row["for_scoring"] == true,
            "comparison-only crop is not ground truth"
        );
        let cid = row["crop_id"].as_str().context("missing crop_id")?;
        let provenance = metadata
            .get(cid)
            .context("crop missing from source manifest")?;
        let license = provenance["source_license"]
            .as_str()
            .context("missing source licence")?;
        ensure!(
            !license
                .split(|c: char| !c.is_ascii_alphanumeric())
                .any(|part| part.eq_ignore_ascii_case("ND")
                    || part.eq_ignore_ascii_case("NoDerivatives")),
            "NoDerivatives source requires original-file transport, not crop workunits"
        );
        let relative = row["image"].as_str().context("missing crop image")?;
        ensure!(
            !Path::new(relative).is_absolute(),
            "image must be relative to crops.jsonl"
        );
        let image = base.join(relative).canonicalize()?;
        ensure!(image.starts_with(&base), "image escapes dataset directory");
        let bytes = read(&image, MAX_SCAN)?;
        let notice = notice(provenance)?;
        ensure!(
            provenance["crop_sha256"].as_str() == Some(&sha256(&bytes)),
            "crop checksum differs from source manifest"
        );
        let (w, h) = image::load_from_memory(&bytes)
            .with_context(|| format!("{cid}: decoding crop"))?
            .dimensions();
        ensure!(
            w > 0 && h > 0 && w <= 16384 && h <= 16384,
            "invalid crop dimensions"
        );
        let doc_id = match doc_ids {
            DocIds::Legacy => DocId::legacy_benchmark(cid),
            DocIds::Sample => {
                let dataset = provenance["source_dataset"]
                    .as_str()
                    .with_context(|| format!("{cid}: sample doc ids need a source_dataset"))?;
                DocId::Page(PageId::new(Source::Sample, &format!("{dataset}/{cid}"))?)
            }
        };
        let mut job = Job {
            v: VERSION,
            id: String::new(),
            cpu_timeout_secs: opts.timeout_secs,
            gpu_timeout_secs: opts.timeout_secs,
            crops: vec![Crop {
                id: cid.into(),
                rect: [0, 0, w, h],
                loc_text: String::new(),
                stratum: "benchmark".into(),
            }],
            doc_id: doc_id.wire()?,
            engine: opts.engine.clone(),
            group: row["group"].as_str().context("missing group")?.into(),
            input: Input::of(&bytes, &format!("benchmark:{}", sha256(&notice))),
            language: row["lang"].as_str().context("missing lang")?.into(),
            max_tokens_per_1000px2: 4,
            pages: vec![],
            prompt_version: opts.prompt_version,
            model: opts.model.clone(),
            page_mode: None,
            precut: None,
        };
        job.id = job.identity()?;
        job.validate()?;
        entries.push(Entry {
            job,
            reference: row,
            provenance: provenance.clone(),
        });
        images.push(bytes);
        notices.push(notice);
    }
    let path = opts.root.join(MANIFEST);
    let old: Option<Manifest> = if path.exists() {
        Some(serde_json::from_slice(&std::fs::read(&path)?)?)
    } else {
        None
    };
    let (packed, report) = if opts.bundle_size > 1 {
        let precut = opts.crops_per_page > 1;
        let packed_to = |limits: Limits| -> anyhow::Result<_> {
            let pages = group(
                &entries,
                &images,
                &notices,
                opts.crops_per_page,
                limits.notice,
            )?;
            let packed = pack(&pages, opts.bundle_size, precut, limits)?;
            let report = packing_report(&packed, &pages, precut);
            Ok((packed, Some(report)))
        };
        let current = packed_to(Limits::current(precut))?;
        match &old {
            Some(old) if !holds(&old.bundles, &current.0) => packed_to(Limits::FIRST)
                .ok()
                .filter(|first| holds(&old.bundles, &first.0))
                .unwrap_or(current),
            _ => current,
        }
    } else {
        (Vec::new(), None)
    };
    let mut bundles = Vec::with_capacity(packed.len());
    let mut bundle_files = Vec::with_capacity(packed.len());
    for p in packed {
        bundles.push(p.bundle);
        bundle_files.push((p.image, p.notice));
    }
    let manifest = Manifest {
        v: 1,
        source_sha256: sha256(&source),
        source_manifest_sha256: sha256(&source_manifest),
        entries,
        bundles,
        unscored: opts.unscored,
    };
    std::fs::create_dir_all(&opts.root)?;
    if let Some(old) = old {
        ensure!(old == manifest, "campaign is immutable; use a new --root");
    } else {
        ensure!(
            !units(&opts.root).exists(),
            "root already contains non-benchmark units"
        );
        atomic(&path, &serde_json::to_vec_pretty(&manifest)?)?;
    }
    let staged: Vec<Unit<'_>> = if manifest.bundles.is_empty() {
        manifest
            .entries
            .iter()
            .zip(images)
            .zip(notices)
            .map(|((e, image), notice)| Unit {
                job: &e.job,
                image,
                notice,
            })
            .collect()
    } else {
        manifest
            .bundles
            .iter()
            .zip(bundle_files)
            .map(|(b, (image, notice))| Unit {
                job: &b.job,
                image,
                notice,
            })
            .collect()
    };
    let count = staged.len();
    for Unit {
        job,
        image: bytes,
        notice,
    } in staged
    {
        let dir = units(&opts.root).join(&job.id);
        std::fs::create_dir_all(&dir)?;
        if dir.join(JOB_FILE).exists() {
            let old: Job = serde_json::from_slice(&read(&dir.join(JOB_FILE), MAX_JOB_JSON)?)?;
            ensure!(old == *job, "staged job changed");
            let max_scan = if job.pages.is_empty() {
                MAX_SCAN
            } else {
                usnm_ocr_contract::quality::MAX_BUNDLE_SCAN
            };
            ensure!(
                job.shipped()
                    .matches(&read(&dir.join(PAGE_FILE), max_scan)?),
                "staged image changed"
            );
            ensure!(
                read(&dir.join(NOTICE_FILE), MAX_NOTICE)? == notice,
                "staged notices changed"
            );
        } else {
            atomic(&dir.join(PAGE_FILE), &bytes)?;
            atomic(&dir.join(NOTICE_FILE), &notice)?;
            atomic(&dir.join(JOB_FILE), &serde_json::to_vec_pretty(job)?)?;
        }
    }
    Ok((count, report))
}

#[derive(Debug, Default, Serialize)]
pub struct Summary {
    pub expected: usize,
    pub returned: usize,
    pub pending: usize,
    pub failed: usize,
    pub incomplete: usize,
    /// Crops a finished result refused (#2168): scored as empty, like a missing reading.
    pub refused: usize,
}

/// Where a bundle holds one crop.
struct Placed<'a> {
    unit: &'a Job,
    page: &'a BundlePage,
    crop: &'a Crop,
    /// The crop's own image file in the unit's `page.jpg`.
    image_sha256: &'a String,
    image_bytes: u64,
}

/// Only the assimilator's canonical outputs count; validator copies are not canonical results.
/// Empty hypotheses penalize missing output instead of silently shrinking the denominator.
pub fn collect(root: &Path, spool: &Path, out: &Path) -> anyhow::Result<Summary> {
    let manifest: Manifest = serde_json::from_slice(&std::fs::read(root.join(MANIFEST))?)?;
    ensure!(
        manifest.v == 1 && !manifest.entries.is_empty(),
        "invalid benchmark manifest"
    );
    let mut summary = Summary {
        expected: manifest.entries.len(),
        ..Default::default()
    };
    // Each crop's unit and the id its reading carries there: the crop id in a one-crop unit,
    // `<doc_id>:<crop id>` in a bundle.
    let mut unit_of: HashMap<String, Placed<'_>> = HashMap::new();
    if !manifest.bundles.is_empty() {
        for b in &manifest.bundles {
            b.job.validate()?;
            ensure!(
                b.job.crops.len() == b.crops.len(),
                "{}: bundle pages and crops differ",
                b.job.id
            );
            ensure!(
                b.job.precut.is_some() || b.job.pages.iter().all(|p| p.crops.len() == 1),
                "{}: a bundle page of several crops must be pre-cut",
                b.job.id
            );
            let flat = b
                .job
                .pages
                .iter()
                .flat_map(|page| page.crops.iter().map(move |crop| (page, crop)));
            for (i, ((page, crop), cid)) in flat.zip(&b.crops).enumerate() {
                ensure!(
                    crop.id == *cid,
                    "{}: bundle page {} does not hold crop {cid}",
                    b.job.id,
                    page.doc_id
                );
                let (image_sha256, image_bytes) = match &b.job.precut {
                    Some(p) => (&p.snippets[i].sha256, p.snippets[i].bytes),
                    None => (&page.input.sha256, page.input.bytes),
                };
                let placed = Placed {
                    unit: &b.job,
                    page,
                    crop,
                    image_sha256,
                    image_bytes,
                };
                ensure!(
                    unit_of.insert(cid.clone(), placed).is_none(),
                    "{cid} is in two bundles"
                );
            }
        }
        ensure!(
            unit_of.len() == manifest.entries.len(),
            "bundles do not hold every crop once"
        );
    }
    let mut loaded_units: HashMap<String, super::validate::Loaded> = HashMap::new();
    let mut hypotheses = HashMap::new();
    let mut references = Vec::new();
    let mut statuses = Vec::new();
    let mut model = None;
    for entry in &manifest.entries {
        let job = &entry.job;
        job.validate()?;
        ensure!(
            job.engine.models.len() == 1,
            "benchmark requires exactly one model"
        );
        let expected_model = &job.engine.models[0].name;
        if let Some(name) = &model {
            ensure!(name == expected_model, "mixed models in benchmark");
        } else {
            model = Some(expected_model.clone());
        }
        let cid = entry.reference["crop_id"]
            .as_str()
            .context("reference has no crop_id")?;
        ensure!(
            job.crops.len() == 1 && job.crops[0].id == cid && job.crops[0].loc_text.is_empty(),
            "invalid benchmark crop"
        );
        ensure!(
            DocId::parse(&job.doc_id)?.names_crop(entry.provenance["source_dataset"].as_str(), cid),
            "{}: doc id {:?} does not name crop {cid}",
            job.id,
            job.doc_id
        );
        ensure!(!hypotheses.contains_key(cid), "duplicate reference");
        let (unit, reading_id) = match unit_of.get(cid) {
            Some(placed) => {
                let Placed { unit, page, .. } = *placed;
                // A page is named after its first crop.
                let named = if page.crops[0].id == cid {
                    page.doc_id == job.doc_id
                } else {
                    DocId::parse(&page.doc_id)?.names_crop(
                        entry.provenance["source_dataset"].as_str(),
                        &page.crops[0].id,
                    )
                };
                ensure!(
                    named
                        && *placed.crop == job.crops[0]
                        && *placed.image_sha256 == job.input.sha256
                        && placed.image_bytes == job.input.bytes
                        && page.language == job.language
                        && page.group == job.group
                        && unit.engine == job.engine
                        && unit.model == job.model
                        && unit.prompt_version == job.prompt_version,
                    "{cid}: its bundle page differs from its staged job"
                );
                (unit, format!("{}:{cid}", page.doc_id))
            }
            None => (job, cid.to_string()),
        };
        let bundled = !unit.pages.is_empty();
        let files: Vec<PathBuf> = outputs()
            .iter()
            .map(|n| spool.join(format!("{}__file_{n}", unit.workunit())))
            .collect();
        let count = files.iter().filter(|f| f.exists()).count();
        let mut text = String::new();
        let mut detail = serde_json::json!({"crop_id": cid, "job_id": job.id});
        if bundled {
            detail["unit_job_id"] = unit.id.clone().into();
        }
        if count == 0 {
            let failed = ["error", "no_output_files"]
                .iter()
                .any(|suffix| spool.join(format!("{}_{suffix}", unit.workunit())).exists());
            if failed {
                summary.failed += 1;
            } else {
                summary.pending += 1;
            }
            detail["status"] = if failed { "failed" } else { "pending" }.into();
        } else {
            ensure!(
                count == files.len(),
                "{}: partial spool; retry after assimilation finishes",
                unit.workunit()
            );
            if !loaded_units.contains_key(&unit.id) {
                let loaded = super::validate::load(&files)?;
                let result = &loaded.result;
                ensure!(
                    result.job_id == unit.id && result.engine == unit.engine,
                    "result belongs to another job or engine"
                );
                ensure!(
                    loaded.readings.prompt_version == unit.prompt_version,
                    "reading was made at another request version"
                );
                ensure!(
                    usize::try_from(result.crops).ok() == Some(unit.crops.len()),
                    "unexpected crop count"
                );
                ensure!(
                    result.model.as_ref().is_none_or(|m| m == expected_model),
                    "unexpected model"
                );
                let mut ids: Vec<&str> = loaded
                    .readings
                    .readings
                    .iter()
                    .map(|r| r.id.as_str())
                    .collect();
                ids.sort_unstable();
                ids.dedup();
                let known: std::collections::BTreeSet<&str> =
                    unit.crops.iter().map(|c| c.id.as_str()).collect();
                ensure!(
                    ids.len() == loaded.readings.readings.len()
                        && ids.iter().all(|id| known.contains(id)),
                    "unexpected readings"
                );
                if result.outcome == Outcome::Ok {
                    ensure!(
                        result.model.as_ref() == Some(expected_model),
                        "successful result has no expected model"
                    );
                }
                loaded_units.insert(unit.id.clone(), loaded);
            }
            let loaded = &loaded_units[&unit.id];
            let result = &loaded.result;
            let reading = loaded.readings.readings.iter().find(|r| r.id == reading_id);
            // A crop the result refused (#2168) has no reading: it failed alone, and the
            // bundle's other readings still count. Any other missing reading of a finished
            // result is still an error.
            let refused = loaded.readings.refused.contains(&reading_id);
            if result.outcome == Outcome::Ok && refused {
                summary.refused += 1;
                detail["refused"] = true.into();
            } else if result.outcome == Outcome::Ok {
                ensure!(reading.is_some(), "successful result has no reading");
                summary.returned += 1;
            } else {
                summary.incomplete += 1;
            }
            if let Some(reading) = reading {
                text.clone_from(&reading.text);
            }
            detail["status"] = serde_json::to_value(result.outcome)?;
            detail["device"] = result.device.clone().into();
            detail["model"] = serde_json::to_value(&result.model)?;
            detail["load_ms"] = result.load_ms.into();
            detail["engine_ms"] = result.engine_ms.into();
            detail["reading_ms"] = serde_json::to_value(reading.map(|r| r.ms))?;
            detail["peak_rss_kib"] = serde_json::to_value(result.peak_rss_kib)?;
            detail["gpu_mem_peak_mib"] = serde_json::to_value(result.gpu_mem_peak_mib)?;
            detail["unit_error"] = serde_json::to_value(&result.unit_error)?;
        }
        if manifest.unscored {
            hypotheses.insert(cid.to_string(), text);
            statuses.push(detail);
            continue;
        }
        let truth = entry.reference["transcription"]
            .as_str()
            .context("missing reference text")?;
        let ops = align(
            &usnm_ocr_survey::text::normalize(truth, true)
                .chars()
                .collect::<Vec<_>>(),
            &usnm_ocr_survey::text::normalize(&text, false)
                .chars()
                .collect::<Vec<_>>(),
        );
        detail["char_insertions"] = ops.iter().filter(|op| **op == Op::Ins).count().into();
        detail["char_deletions"] = ops.iter().filter(|op| **op == Op::Del).count().into();
        detail["char_substitutions"] = ops.iter().filter(|op| **op == Op::Sub).count().into();
        detail["counts"] = serde_json::to_value(score::cer_wer(truth, &text))?;
        hypotheses.insert(cid.to_string(), text);
        statuses.push(detail);
        references.push(entry.reference.clone());
    }
    let hyps: BTreeMap<_, _> = [(model.context("benchmark has no model")?, hypotheses)].into();
    std::fs::create_dir_all(out)?;
    if !manifest.unscored {
        ensure!(
            score::invalid_crops(&references, true).is_empty(),
            "invalid benchmark references"
        );
        let scored = score::score(&references, &hyps, true)?;
        score::write_csvs(out, &scored)?;
    }
    atomic(
        &out.join("coverage.json"),
        &serde_json::to_vec_pretty(&summary)?,
    )?;
    let mut lines = Vec::new();
    for status in statuses {
        serde_json::to_writer(&mut lines, &status)?;
        lines.push(b'\n');
    }
    atomic(&out.join("by-crop.jsonl"), &lines)?;
    let mut lines = Vec::new();
    let mut predictions: Vec<_> = hyps.values().flat_map(|h| h.iter()).collect();
    predictions.sort_by_key(|(id, _)| *id);
    for (cid, text) in predictions {
        serde_json::to_writer(
            &mut lines,
            &serde_json::json!({"crop_id": cid, "text": text}),
        )?;
        lines.push(b'\n');
    }
    atomic(&out.join("hypotheses.jsonl"), &lines)?;
    Ok(summary)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture(dir: &Path) -> Options {
        let (image, _) = crate::qwen::stage::synthetic_page();
        std::fs::write(dir.join("image.jpg"), image).unwrap();
        let row = serde_json::json!({
            "crop_id": "public-001", "image": "image.jpg", "group": "public",
            "lang": "eng", "for_scoring": true, "transcription": "HELLO NEWSPAPER",
            "transcriber": "public dataset", "reviewer": "published review"
        });
        std::fs::write(dir.join("crops.jsonl"), row.to_string()).unwrap();
        std::fs::create_dir(dir.join("LICENSES")).unwrap();
        let provenance = serde_json::json!({
            "crop_id": "public-001", "source_license": "CC-BY-4.0",
            "source_url": "https://example.org/public",
            "source_attribution": "Synthetic dataset authors",
            "source_dataset": "synthetic-public",
            "crop_sha256": sha256(&std::fs::read(dir.join("image.jpg")).unwrap()),
        });
        std::fs::write(dir.join("manifest.jsonl"), provenance.to_string()).unwrap();
        let mut engine = crate::qwen::stage::tests::engine();
        engine.models = vec![super::super::default_models().pop().unwrap()];
        Options {
            crops: dir.join("crops.jsonl"),
            root: dir.join("campaign"),
            engine,
            max_crops: 20,
            timeout_secs: 600,
            doc_ids: None,
            prompt_version: usnm_ocr_contract::qwen::PROMPT_VERSION,
            model: None,
            bundle_size: 1,
            crops_per_page: 1,
            unscored: false,
        }
    }

    /// `fixture` with `n` crops, each its own small JPEG, as sample doc ids.
    fn fixture_n(dir: &Path, n: usize) -> Options {
        let mut opts = fixture(dir);
        let (mut rows, mut provenance) = (String::new(), String::new());
        for i in 0..n {
            let img = image::RgbImage::from_fn(40 + i as u32, 24, |x, y| {
                image::Rgb([(x * 5) as u8, (y * 9) as u8, (i * 31) as u8])
            });
            let mut bytes = Vec::new();
            image::codecs::jpeg::JpegEncoder::new_with_quality(&mut bytes, 90)
                .encode_image(&img)
                .unwrap();
            let name = format!("crop-{i:03}.jpg");
            std::fs::write(dir.join(&name), &bytes).unwrap();
            let cid = format!("public-{i:03}");
            rows += &serde_json::json!({
                "crop_id": cid, "image": name, "group": "public",
                "lang": "eng", "for_scoring": true, "transcription": format!("TEXT {i}"),
                "transcriber": "public dataset", "reviewer": "published review"
            })
            .to_string();
            rows.push('\n');
            provenance += &serde_json::json!({
                "crop_id": cid, "source_license": "CC-BY-4.0",
                "source_url": "https://example.org/public",
                "source_attribution": "Synthetic dataset authors",
                "source_dataset": "synthetic-public",
                "crop_sha256": sha256(&bytes),
            })
            .to_string();
            provenance.push('\n');
        }
        std::fs::write(dir.join("crops.jsonl"), rows).unwrap();
        std::fs::write(dir.join("manifest.jsonl"), provenance).unwrap();
        opts.max_crops = n;
        opts.doc_ids = Some(DocIds::Sample);
        opts
    }

    /// Writes a unit's three outputs to `spool` with `readings` as the host read them.
    fn spool_result(spool: &Path, job: &Job, outcome: Outcome, texts: &[(String, String)]) {
        spool_refusing(spool, job, outcome, texts, &[]);
    }

    /// [`spool_result`], with the crops the host lists as refused.
    fn spool_refusing(
        spool: &Path,
        job: &Job,
        outcome: Outcome,
        texts: &[(String, String)],
        refused: &[String],
    ) {
        use usnm_ocr_contract::qwen::{Reading, Readings, ResultManifest};
        let readings = Readings {
            refused: refused.to_vec(),
            v: VERSION,
            job_id: job.id.clone(),
            device: "vulkan".into(),
            diag: BTreeMap::new(),
            model: Some(job.engine.models[0].name.clone()),
            outcome,
            prompt_version: job.prompt_version,
            readings: texts
                .iter()
                .map(|(id, text)| Reading {
                    id: id.clone(),
                    ms: 3,
                    text: text.clone(),
                    tokens: 4,
                })
                .collect(),
        };
        let rb = serde_json::to_vec(&readings).unwrap();
        let result = ResultManifest {
            v: VERSION,
            job_id: job.id.clone(),
            completed_at: "2026-11-12T00:00:00Z".into(),
            crops: job.crops.len() as u32,
            device: "vulkan".into(),
            diag_bytes: 4,
            diag_sha256: sha256(b"diag"),
            engine: job.engine.clone(),
            engine_ms: 3,
            gpu_mem_peak_mib: None,
            host: Default::default(),
            load_ms: 1,
            model: readings.model.clone(),
            outcome,
            peak_rss_kib: None,
            read: texts.len() as u32,
            readings_bytes: rb.len() as u64,
            readings_sha256: sha256(&rb),
            unit_error: None,
        };
        for (name, bytes) in
            outputs()
                .iter()
                .zip([rb, serde_json::to_vec(&result).unwrap(), b"diag".to_vec()])
        {
            std::fs::write(
                spool.join(format!("{}__file_{name}", job.workunit())),
                bytes,
            )
            .unwrap();
        }
    }

    #[test]
    fn bundles_carry_each_crops_bytes_unchanged_and_collect_maps_readings_back() {
        let tmp = tempfile::tempdir().unwrap();
        let mut opts = fixture_n(tmp.path(), 5);
        opts.bundle_size = 2;
        assert_eq!(stage(&opts).unwrap(), 3);
        // Staging again is a no-op; another packing needs a new root.
        assert_eq!(stage(&opts).unwrap(), 3);
        let manifest = staged(&opts);
        assert_eq!(manifest.entries.len(), 5);
        let sizes: Vec<usize> = manifest.bundles.iter().map(|b| b.crops.len()).collect();
        assert_eq!(sizes, [2, 2, 1]);
        // Only the bundles are units.
        assert_eq!(std::fs::read_dir(units(&opts.root)).unwrap().count(), 3);
        for b in &manifest.bundles {
            let dir = units(&opts.root).join(&b.job.id);
            let blob = std::fs::read(dir.join(PAGE_FILE)).unwrap();
            assert!(b.job.input.matches(&blob));
            let notice = std::fs::read(dir.join(NOTICE_FILE)).unwrap();
            assert_eq!(b.job.input.source, format!("benchmark:{}", sha256(&notice)));
            assert_eq!(
                String::from_utf8_lossy(&notice)
                    .matches("Synthetic dataset authors")
                    .count(),
                1
            );
            for (page, cid) in b.job.pages.iter().zip(&b.crops) {
                // The page's slice is the crop file, byte for byte, so it decodes to the same
                // pixels as the crop a local run reads.
                let i: usize = cid.trim_start_matches("public-").parse().unwrap();
                let original = std::fs::read(tmp.path().join(format!("crop-{i:03}.jpg"))).unwrap();
                let (o, n) = (page.input.offset as usize, page.input.bytes as usize);
                assert_eq!(&blob[o..o + n], original.as_slice());
                assert_eq!(
                    image::load_from_memory(&blob[o..o + n])
                        .unwrap()
                        .to_rgb8()
                        .into_raw(),
                    image::load_from_memory(&original)
                        .unwrap()
                        .to_rgb8()
                        .into_raw()
                );
                assert_eq!(page.doc_id, format!("sample-synthetic-public_{cid}"));
            }
            assert!(
                !String::from_utf8(std::fs::read(dir.join(JOB_FILE)).unwrap())
                    .unwrap()
                    .contains("TEXT")
            );
        }
        let mut other = opts.clone();
        other.bundle_size = 3;
        assert!(stage(&other).unwrap_err().to_string().contains("immutable"));
        other.bundle_size = MAX_BUNDLE_PAGES + 1;
        other.root = tmp.path().join("too-big");
        assert!(stage(&other).is_err());

        // First bundle read in full, the second timed out after one crop, the third failed.
        let spool = tmp.path().join("spool");
        std::fs::create_dir(&spool).unwrap();
        let ids = |b: &Bundle| -> Vec<String> {
            b.job
                .pages
                .iter()
                .map(|p| format!("{}:{}", p.doc_id, p.crops[0].id))
                .collect()
        };
        let first = ids(&manifest.bundles[0]);
        spool_result(
            &spool,
            &manifest.bundles[0].job,
            Outcome::Ok,
            &[
                (first[0].clone(), "TEXT 0".into()),
                (first[1].clone(), "TEXT 1".into()),
            ],
        );
        let second = ids(&manifest.bundles[1]);
        spool_result(
            &spool,
            &manifest.bundles[1].job,
            Outcome::Timeout,
            &[(second[1].clone(), "TEXT 3".into())],
        );
        std::fs::write(
            spool.join(format!("{}_error", manifest.bundles[2].job.workunit())),
            "",
        )
        .unwrap();
        let out = tmp.path().join("out");
        let s = collect(&opts.root, &spool, &out).unwrap();
        assert_eq!(
            (s.expected, s.returned, s.incomplete, s.failed, s.pending),
            (5, 2, 2, 1, 0)
        );
        let hyps = score::read_jsonl(&out.join("hypotheses.jsonl")).unwrap();
        let text = |cid: &str| {
            hyps.iter().find(|h| h["crop_id"] == cid).unwrap()["text"]
                .as_str()
                .unwrap()
                .to_string()
        };
        assert_eq!(text("public-000"), "TEXT 0");
        assert_eq!(text("public-001"), "TEXT 1");
        assert_eq!(text("public-002"), "");
        assert_eq!(text("public-003"), "TEXT 3");
        assert_eq!(text("public-004"), "");
        let details = score::read_jsonl(&out.join("by-crop.jsonl")).unwrap();
        assert_eq!(details[2]["status"], "timeout");
        assert_eq!(details[3]["status"], "timeout");
        assert_eq!(details[0]["unit_job_id"], manifest.bundles[0].job.id);

        // A reading of a crop the bundle doesn't hold is refused.
        spool_result(
            &spool,
            &manifest.bundles[1].job,
            Outcome::Timeout,
            &[(first[0].clone(), "TEXT 0".into())],
        );
        assert!(collect(&opts.root, &spool, &out)
            .unwrap_err()
            .to_string()
            .contains("unexpected readings"));
    }

    #[test]
    fn several_crops_a_page_make_larger_pre_cut_units_that_collect_maps_back() {
        let tmp = tempfile::tempdir().unwrap();
        let mut opts = fixture_n(tmp.path(), 9);
        // The sixth and seventh crops are another language: no page mixes two.
        let path = tmp.path().join("crops.jsonl");
        let rows: String = score::read_jsonl(&path)
            .unwrap()
            .into_iter()
            .enumerate()
            .map(|(i, mut r)| {
                if i == 5 || i == 6 {
                    r["lang"] = "deu".into();
                }
                format!("{r}\n")
            })
            .collect();
        std::fs::write(&path, rows).unwrap();
        opts.bundle_size = 3;
        opts.crops_per_page = 3;
        assert_eq!(stage(&opts).unwrap(), 2);
        // Staging again is a no-op.
        assert_eq!(stage(&opts).unwrap(), 2);
        let manifest = staged(&opts);
        let pages: Vec<(usize, &str)> = manifest
            .bundles
            .iter()
            .flat_map(|b| &b.job.pages)
            .map(|p| (p.crops.len(), p.language.as_str()))
            .collect();
        assert_eq!(pages, [(3, "eng"), (2, "eng"), (2, "deu"), (2, "eng")]);
        for b in &manifest.bundles {
            let dir = units(&opts.root).join(&b.job.id);
            let blob = std::fs::read(dir.join(PAGE_FILE)).unwrap();
            assert_eq!(b.job.v, usnm_ocr_contract::qwen::VERSION_PRECUT);
            assert!(b.job.shipped().matches(&blob));
            let cut = b.job.precut.as_ref().unwrap();
            for ((s, cid), c) in cut.snippets.iter().zip(&b.crops).zip(&b.job.crops) {
                let i: usize = cid.trim_start_matches("public-").parse().unwrap();
                let file = std::fs::read(tmp.path().join(format!("crop-{i:03}.jpg"))).unwrap();
                assert_eq!(s.extract(&blob).unwrap(), file.as_slice());
                let (w, h) = image::load_from_memory(&file).unwrap().dimensions();
                assert_eq!(c.rect, [0, 0, w, h]);
            }
            // The time limit follows the crops, as the work estimate does.
            let limit = crate::qwen::stage::bundle_deadline(600, b.crops.len());
            assert_eq!(b.job.gpu_timeout_secs, limit);
            assert_eq!(b.job.cpu_timeout_secs, limit);
            // The worker's own reader accepts the unit.
            usnm_ocr_quality::qwen_pages::QwenPages::open(&b.job, &blob).unwrap();
            assert_eq!(
                crate::qwen::submit::fpops(&b.job).0,
                format!("{}e13", b.crops.len())
            );
        }

        let spool = tmp.path().join("spool");
        std::fs::create_dir(&spool).unwrap();
        let first = &manifest.bundles[0];
        let texts: Vec<(String, String)> = first
            .job
            .crops
            .iter()
            .zip(&first.crops)
            .map(|(c, cid)| (c.id.clone(), format!("READ {cid}")))
            .collect();
        spool_result(&spool, &first.job, Outcome::Ok, &texts);
        let out = tmp.path().join("out");
        let s = collect(&opts.root, &spool, &out).unwrap();
        assert_eq!((s.expected, s.returned, s.pending), (9, 7, 2));
        for h in score::read_jsonl(&out.join("hypotheses.jsonl")).unwrap() {
            let cid = h["crop_id"].as_str().unwrap();
            let want = if first.crops.iter().any(|c| c == cid) {
                format!("READ {cid}")
            } else {
                String::new()
            };
            assert_eq!(h["text"], want, "{cid}");
        }

        // A unit that holds another image for a crop is refused.
        let mut forged = staged(&opts);
        let cut = forged.bundles[0].job.precut.as_mut().unwrap();
        cut.snippets[1].sha256 = "0".repeat(64);
        forged.bundles[0].job.id = forged.bundles[0].job.identity().unwrap();
        let path = opts.root.join(MANIFEST);
        std::fs::write(&path, serde_json::to_vec(&forged).unwrap()).unwrap();
        let err = collect(&opts.root, &spool, &out).unwrap_err().to_string();
        assert!(err.contains("differs from its staged job"), "{err}");

        for (bundle_size, crops_per_page) in [(3, 0), (3, MAX_CROPS + 1), (1, 3)] {
            let mut bad = opts.clone();
            bad.root = tmp.path().join("bad");
            (bad.bundle_size, bad.crops_per_page) = (bundle_size, crops_per_page);
            let err = stage(&bad).unwrap_err().to_string();
            assert!(err.contains("--crops-per-page"), "{err}");
        }
    }

    #[test]
    fn a_pre_cut_unit_ends_at_the_crop_limit() {
        let tmp = tempfile::tempdir().unwrap();
        let mut opts = fixture_n(tmp.path(), MAX_BUNDLE_CROPS + 4);
        opts.bundle_size = MAX_BUNDLE_PAGES;
        opts.crops_per_page = MAX_CROPS;
        let manifest = staged(&opts);
        let sizes: Vec<usize> = manifest.bundles.iter().map(|b| b.crops.len()).collect();
        assert_eq!(sizes, [MAX_BUNDLE_CROPS, 4]);
        // A full unit's longest possible `readings.json` still passes the upload limit.
        let longest = super::super::stage::longest_readings_len(std::slice::from_ref(
            &manifest.bundles[0].job,
        ))
        .unwrap();
        assert!(longest <= MAX_READINGS, "{longest}");
    }

    #[test]
    fn a_unit_within_the_released_apps_limits_keeps_its_deadline() {
        for crops in [1, 32, 192, STAGE_MAX_BUNDLE_CROPS] {
            assert_eq!(
                unit_deadline(600, crops),
                crate::qwen::stage::bundle_deadline(600, crops)
            );
        }
        assert_eq!(unit_deadline(60, STAGE_MAX_BUNDLE_CROPS), 14_400);
        assert_eq!(unit_deadline(60, 400), 24_000);
        assert_eq!(unit_deadline(60, 1920), MAX_DEADLINE_SECS);
    }

    /// 32 pages of 60 crops, from staging to scores: what a 20 to 40 minute job holds.
    #[test]
    fn a_unit_of_1920_crops_is_staged_opened_validated_and_collected() {
        use crate::qwen::validate::{compare_with, BundleVerdict, Compare, Rule};
        const CROPS: usize = 1920;
        let tmp = tempfile::tempdir().unwrap();
        let mut opts = fixture_n(tmp.path(), CROPS);
        opts.bundle_size = MAX_BUNDLE_PAGES;
        opts.crops_per_page = 60;
        assert_eq!(stage(&opts).unwrap(), 1);
        let manifest = staged(&opts);
        let unit = &manifest.bundles[0];
        assert_eq!((unit.job.pages.len(), unit.crops.len()), (32, CROPS));
        assert_eq!(unit.job.gpu_timeout_secs, MAX_DEADLINE_SECS);

        // The worker's reads, with its own limits.
        let dir = units(&opts.root).join(&unit.job.id);
        let json = crate::read(&dir.join(crate::qwen::JOB_FILE), MAX_JOB_JSON).unwrap();
        let job: Job = serde_json::from_slice(&json).unwrap();
        job.validate().unwrap();
        let blob = std::fs::read(dir.join(PAGE_FILE)).unwrap();
        usnm_ocr_quality::qwen_pages::QwenPages::open(&job, &blob).unwrap();

        // `off(i)` says whether the host reads crop `i` unlike the others.
        let host = |name: &str, off: &dyn Fn(usize) -> bool| {
            let spool = tmp.path().join(name);
            std::fs::create_dir(&spool).unwrap();
            let texts: Vec<(String, String)> = (job.crops.iter().enumerate())
                .map(|(i, c)| {
                    let text = if off(i) { "other words" } else { "READ text" };
                    (c.id.clone(), format!("{text} {i}"))
                })
                .collect();
            spool_result(&spool, &job, Outcome::Ok, &texts);
            outputs().map(|n| spool.join(format!("{}__file_{n}", job.workunit())))
        };
        let judge = |a: &[PathBuf], b: &[PathBuf], rule, bundle_verdict| {
            compare_with(
                a,
                b,
                Compare {
                    min_dice: 0.7,
                    rule,
                    bundle_verdict,
                    log: Some(&tmp.path().join("pairs.jsonl")),
                    pages: Some(&tmp.path().join("pages")),
                    crop_states: Some(&tmp.path().join("states")),
                    guard_job: Some(&dir.join(crate::qwen::JOB_FILE)),
                },
            )
        };
        let first = host("first", &|_| false);
        crate::qwen::validate::check(&first, None).unwrap();
        // The twin reads one crop of every page differently, so no whole page agrees.
        let twin = host("twin", &|i| i % 60 == 7);
        let stranger = host("stranger", &|i| i % 60 > 20);
        for rule in [Rule::StrictV1, Rule::StrictV2] {
            assert!(judge(&first, &twin, rule, BundleVerdict::Unit).is_err());
            judge(&first, &twin, rule, BundleVerdict::PageV1).unwrap();
            judge(&twin, &first, rule, BundleVerdict::PageV1).unwrap();
            assert!(judge(&first, &stranger, rule, BundleVerdict::PageV1).is_err());
        }
        judge(&first, &first, Rule::StrictV1, BundleVerdict::Unit).unwrap();
        for kept in ["pairs.jsonl", "pages", "states"] {
            assert!(!tmp.path().join(kept).exists(), "{kept}");
        }

        let out = tmp.path().join("out");
        let s = collect(&opts.root, &tmp.path().join("first"), &out).unwrap();
        assert_eq!((s.expected, s.returned, s.pending), (CROPS, CROPS, 0));
        let hypotheses = score::read_jsonl(&out.join("hypotheses.jsonl")).unwrap();
        assert_eq!(hypotheses.len(), CROPS);
        let of: HashMap<&str, usize> = (unit.crops.iter().enumerate())
            .map(|(i, c)| (c.as_str(), i))
            .collect();
        for h in &hypotheses {
            let i = of[h["crop_id"].as_str().unwrap()];
            assert_eq!(h["text"], format!("READ text {i}"));
        }
    }

    /// A campaign staged before units could be larger keeps its units when it is staged again.
    #[test]
    fn a_campaign_packed_to_the_first_limits_is_staged_again_unchanged() {
        const CROPS: usize = 256;
        let tmp = tempfile::tempdir().unwrap();
        let mut opts = fixture_n(tmp.path(), CROPS);
        opts.bundle_size = MAX_BUNDLE_PAGES;
        opts.crops_per_page = 64;
        let sizes =
            |m: &Manifest| -> Vec<usize> { m.bundles.iter().map(|b| b.job.crops.len()).collect() };
        let new = staged(&opts);
        assert_eq!(sizes(&new), [CROPS]);

        let images: Vec<Vec<u8>> = (0..CROPS)
            .map(|i| std::fs::read(tmp.path().join(format!("crop-{i:03}.jpg"))).unwrap())
            .collect();
        let notices: Vec<Vec<u8>> = (new.entries.iter())
            .map(|e| notice(&e.provenance).unwrap())
            .collect();
        let first = Limits::FIRST;
        let pages = group(&new.entries, &images, &notices, 64, first.notice).unwrap();
        let old = Manifest {
            bundles: (pack(&pages, MAX_BUNDLE_PAGES, true, first).unwrap())
                .into_iter()
                .map(|p| p.bundle)
                .collect(),
            ..staged(&opts)
        };
        assert_eq!(sizes(&old), [192, 64]);
        opts.root = tmp.path().join("old");
        std::fs::create_dir(&opts.root).unwrap();
        let path = opts.root.join(MANIFEST);
        std::fs::write(&path, serde_json::to_vec_pretty(&old).unwrap()).unwrap();
        for _ in 0..2 {
            assert_eq!(stage(&opts).unwrap(), 2);
        }
        assert!(staged(&opts) == old);

        // Another packing than either is still refused.
        opts.bundle_size = 2;
        let err = stage(&opts).unwrap_err().to_string();
        assert!(err.contains("campaign is immutable"), "{err}");
    }

    /// A crop that kept failing on one host's card does not fail a long unit's pair, and nothing
    /// else about the crops may differ.
    #[test]
    fn a_long_unit_settles_when_one_host_left_out_a_crop_the_other_read() {
        use crate::qwen::validate::{compare_with, BundleVerdict, Compare, Rule};
        const CROPS: usize = 300;
        let tmp = tempfile::tempdir().unwrap();
        let mut opts = fixture_n(tmp.path(), CROPS);
        opts.bundle_size = MAX_BUNDLE_PAGES;
        opts.crops_per_page = 60;
        let long = staged(&opts).bundles.remove(0).job;
        opts.root = tmp.path().join("short");
        opts.max_crops = STAGE_MAX_BUNDLE_CROPS;
        let short = staged(&opts).bundles.remove(0).job;
        assert_eq!(
            (long.crops.len(), short.crops.len()),
            (CROPS, STAGE_MAX_BUNDLE_CROPS)
        );

        // `left_out` are refused, `unlisted` are missing without a word.
        let host = |job: &Job, name: &str, left_out: &[usize], unlisted: &[usize]| {
            let spool = tmp.path().join(format!("{name}-{}", job.crops.len()));
            std::fs::create_dir(&spool).unwrap();
            let texts: Vec<(String, String)> = (job.crops.iter().enumerate())
                .filter(|(i, _)| !left_out.contains(i) && !unlisted.contains(i))
                .map(|(i, c)| (c.id.clone(), format!("READ text {i}")))
                .collect();
            let refused: Vec<String> = left_out.iter().map(|i| job.crops[*i].id.clone()).collect();
            spool_refusing(&spool, job, Outcome::Ok, &texts, &refused);
            outputs().map(|n| spool.join(format!("{}__file_{n}", job.workunit())))
        };
        let judge = |job: &Job, a: &[PathBuf], b: &[PathBuf], bundle_verdict| {
            let path = tmp.path().join("job.json");
            std::fs::write(&path, serde_json::to_vec(job).unwrap()).unwrap();
            [(a, b), (b, a)].map(|(a, b)| {
                compare_with(
                    a,
                    b,
                    Compare {
                        min_dice: 0.7,
                        rule: Rule::StrictV1,
                        bundle_verdict,
                        log: None,
                        pages: Some(&tmp.path().join("pages")),
                        crop_states: None,
                        guard_job: Some(&path),
                    },
                )
                .is_ok()
            })
        };
        let whole = host(&long, "whole", &[], &[]);
        let one = host(&long, "one", &[7], &[]);
        assert_eq!(judge(&long, &whole, &one, BundleVerdict::Unit), [false; 2]);
        assert_eq!(judge(&long, &whole, &one, BundleVerdict::PageV1), [true; 2]);
        // Two of 300 may be left out on each side, not necessarily the same ones.
        let two = host(&long, "two", &[8, 9], &[]);
        assert_eq!(judge(&long, &two, &one, BundleVerdict::PageV1), [true; 2]);
        let three = host(&long, "three", &[7, 8, 9], &[]);
        assert_eq!(
            judge(&long, &whole, &three, BundleVerdict::PageV1),
            [false; 2]
        );
        assert_eq!(judge(&long, &one, &three, BundleVerdict::PageV1), [true; 2]);
        // A crop that is missing and not listed still fails the pair.
        let silent = host(&long, "silent", &[], &[7]);
        assert_eq!(
            judge(&long, &whole, &silent, BundleVerdict::PageV1),
            [false; 2]
        );

        // Crops both hosts refused count towards the unit, so what is left has to be half of it,
        // also where every reading agrees.
        let most: Vec<usize> = (0..200).collect();
        let (a, b) = (
            host(&long, "most-a", &most, &[]),
            host(&long, "most-b", &most, &[]),
        );
        assert_eq!(judge(&long, &a, &b, BundleVerdict::PageV1), [false; 2]);
        assert_eq!(judge(&long, &a, &b, BundleVerdict::Unit), [true; 2]);
        let (a, b) = (
            host(&long, "half-a", &most[..150], &[]),
            host(&long, "half-b", &most[..150], &[]),
        );
        assert_eq!(judge(&long, &a, &b, BundleVerdict::PageV1), [true; 2]);

        // A unit within the released versions' limits is judged as before.
        let (a, b) = (
            host(&short, "most-a", &most, &[]),
            host(&short, "most-b", &most, &[]),
        );
        assert_eq!(judge(&short, &a, &b, BundleVerdict::PageV1), [true; 2]);
        let whole = host(&short, "whole", &[], &[]);
        let one = host(&short, "one", &[7], &[]);
        assert_eq!(
            judge(&short, &whole, &whole, BundleVerdict::PageV1),
            [true; 2]
        );
        assert_eq!(
            judge(&short, &whole, &one, BundleVerdict::PageV1),
            [false; 2]
        );
    }

    /// Stages one crop per letter of `sources`, each letter a source with its own attribution of
    /// `len` bytes, and returns each unit's sources in crop order with its `NOTICE.txt`.
    fn units_by_source(sources: &str, per_page: usize, len: usize) -> Vec<(String, String)> {
        let tmp = tempfile::tempdir().unwrap();
        let mut opts = fixture_n(tmp.path(), sources.len());
        opts.bundle_size = MAX_BUNDLE_PAGES;
        opts.crops_per_page = per_page;
        let path = opts.crops.parent().unwrap().join("manifest.jsonl");
        let mut source_of = HashMap::new();
        let rows: Vec<String> = score::read_jsonl(&path)
            .unwrap()
            .into_iter()
            .zip(sources.chars())
            .map(|(mut row, source)| {
                source_of.insert(row["crop_id"].as_str().unwrap().to_string(), source);
                row["source_attribution"] = source.to_string().repeat(len).into();
                row.to_string()
            })
            .collect();
        std::fs::write(&path, rows.join("\n")).unwrap();
        staged(&opts)
            .bundles
            .iter()
            .map(|b| {
                let dir = units(&opts.root).join(&b.job.id);
                let notice = std::fs::read_to_string(dir.join(NOTICE_FILE)).unwrap();
                assert!(notice.len() <= Limits::current(per_page > 1).notice);
                assert_eq!(
                    b.job.input.source,
                    format!("benchmark:{}", sha256(notice.as_bytes()))
                );
                (b.crops.iter().map(|c| source_of[c]).collect(), notice)
            })
            .collect()
    }

    #[test]
    fn a_unit_names_each_source_once_and_ends_before_its_notices_pass_their_limit() {
        // The pages [A, B] and [B, C] share B, which counts once.
        let shared = units_by_source("ABBC", 2, 20_000);
        assert_eq!(shared.len(), 1);
        for source in ["A", "B", "C"] {
            assert_eq!(shared[0].1.matches(&source.repeat(20_000)).count(), 1);
        }
        let sizes = |crops: &str, per_page, len| -> Vec<usize> {
            let units = units_by_source(crops, per_page, len);
            let all: String = units.iter().map(|(s, _)| s.as_str()).collect();
            assert_eq!(all, crops);
            units.iter().map(|(s, _)| s.len()).collect()
        };
        // With one crop a page a fourth source of this length starts another unit, as it always
        // has.
        assert_eq!(sizes("ABCDE", 1, 20_000), [3, 2]);
        assert_eq!(sizes("ABCDE", 2, 20_000), [5]);
        // Pre-cut, 34 notices of about 60,300 bytes fit, with several crops a page or a page
        // that would itself hold too many.
        let many: String = ('!'..='~')
            .filter(|c| *c != '"' && *c != '\\')
            .take(40)
            .collect();
        assert_eq!(sizes(&many, 2, 60_000), [34, 6]);
        assert_eq!(sizes(&many, 40, 60_000), [34, 6]);
    }

    /// Crops from as many pages as there are crops: each notice names its own scan.
    #[test]
    fn a_full_unit_may_name_a_source_for_every_crop() {
        let tmp = tempfile::tempdir().unwrap();
        let mut opts = fixture_n(tmp.path(), MAX_BUNDLE_CROPS + 1);
        opts.bundle_size = MAX_BUNDLE_PAGES;
        opts.crops_per_page = MAX_CROPS;
        let path = tmp.path().join("manifest.jsonl");
        let url = |i: usize| {
            format!("https://example.invalid/lccn/sn85055101/1917-04-03/ed-1/seq-{i:04}/image.jp2")
        };
        let rows: Vec<String> = (score::read_jsonl(&path).unwrap().into_iter().enumerate())
            .map(|(i, mut row)| {
                row["source_url"] = url(i).into();
                row.to_string()
            })
            .collect();
        std::fs::write(&path, rows.join("\n")).unwrap();
        let (count, report) = stage_reporting(&opts).unwrap();
        assert_eq!(count, 2);
        assert_eq!(
            report.unwrap(),
            "2 units of 1 to 2048 crops; units ended by: --bundle-size (1), no more crops (1); \
             pages ended by: --crops-per-page (32), no more crops (1)"
        );
        let manifest = staged(&opts);
        let dir = units(&opts.root).join(&manifest.bundles[0].job.id);
        let notice = std::fs::read_to_string(dir.join(NOTICE_FILE)).unwrap();
        assert!(notice.len() > 8 * MAX_PLAIN_NOTICE, "{}", notice.len());
        assert!((0..MAX_BUNDLE_CROPS).all(|i| notice.contains(&url(i))));

        // The report names the limit that ended a unit early.
        let rows: Vec<String> = (score::read_jsonl(&path).unwrap().into_iter())
            .map(|mut row| {
                let id = row["crop_id"].as_str().unwrap().to_string();
                row["source_attribution"] = format!("{id}{}", "x".repeat(2000)).into();
                row.to_string()
            })
            .collect();
        std::fs::write(&path, rows.join("\n")).unwrap();
        opts.root = tmp.path().join("long-notices");
        let (count, report) = stage_reporting(&opts).unwrap();
        assert_eq!(count, 3);
        let report = report.unwrap();
        assert!(
            report.contains("units ended by: NOTICE.txt bytes (2), no more crops (1);"),
            "{report}"
        );
    }

    #[test]
    fn a_crop_a_finished_bundle_refused_scores_empty_and_keeps_the_rest() {
        let tmp = tempfile::tempdir().unwrap();
        let mut opts = fixture_n(tmp.path(), 2);
        opts.bundle_size = 2;
        let manifest = staged(&opts);
        let b = &manifest.bundles[0];
        let ids: Vec<String> = b
            .job
            .pages
            .iter()
            .map(|p| format!("{}:{}", p.doc_id, p.crops[0].id))
            .collect();
        let spool = tmp.path().join("spool");
        std::fs::create_dir(&spool).unwrap();
        // Both hosts refused the second crop (#2168) and agreed on the first: the canonical
        // result is ok, reads one crop and lists the other as refused.
        spool_result(
            &spool,
            &b.job,
            Outcome::Ok,
            &[(ids[0].clone(), "TEXT 0".into())],
        );
        let readings_path = std::fs::read_dir(&spool)
            .unwrap()
            .map(|e| e.unwrap().path())
            .find(|p| {
                p.to_string_lossy()
                    .ends_with(&format!("__file_{}", outputs()[0]))
            })
            .unwrap();
        let result_path = readings_path.to_string_lossy().replace(
            &format!("__file_{}", outputs()[0]),
            &format!("__file_{}", outputs()[1]),
        );
        let mut readings: usnm_ocr_contract::qwen::Readings =
            serde_json::from_slice(&std::fs::read(&readings_path).unwrap()).unwrap();
        readings.refused = vec![ids[1].clone()];
        let rb = serde_json::to_vec(&readings).unwrap();
        let mut result: usnm_ocr_contract::qwen::ResultManifest =
            serde_json::from_slice(&std::fs::read(&result_path).unwrap()).unwrap();
        result.crops = 2;
        result.readings_bytes = rb.len() as u64;
        result.readings_sha256 = sha256(&rb);
        std::fs::write(&readings_path, rb).unwrap();
        std::fs::write(&result_path, serde_json::to_vec(&result).unwrap()).unwrap();
        let out = tmp.path().join("out");
        let s = collect(&opts.root, &spool, &out).unwrap();
        assert_eq!(
            (s.expected, s.returned, s.refused, s.incomplete, s.failed),
            (2, 1, 1, 0, 0)
        );
        let hyps = score::read_jsonl(&out.join("hypotheses.jsonl")).unwrap();
        let text = |cid: &str| hyps.iter().find(|h| h["crop_id"] == cid).unwrap()["text"].clone();
        assert_eq!(text("public-000"), "TEXT 0");
        assert_eq!(text("public-001"), "");
        let details = score::read_jsonl(&out.join("by-crop.jsonl")).unwrap();
        assert_eq!(details[1]["refused"], true);
        assert!(details[0].get("refused").is_none());
    }

    fn staged(opts: &Options) -> Manifest {
        stage(opts).unwrap();
        serde_json::from_slice(&std::fs::read(opts.root.join(MANIFEST)).unwrap()).unwrap()
    }

    #[test]
    fn request_version_and_model_pin_are_staged_and_frozen() {
        let tmp = tempfile::tempdir().unwrap();
        let mut opts = fixture(tmp.path());
        let name = opts.engine.models[0].name.clone();
        let plain = staged(&opts).entries.remove(0).job;
        assert_eq!((plain.prompt_version, plain.model.clone()), (1, None));
        opts.root = tmp.path().join("guarded");
        opts.prompt_version = usnm_ocr_contract::qwen::PROMPT_VERSION_LOOP_GUARD;
        opts.model = Some(name.clone());
        let job = staged(&opts).entries.remove(0).job;
        assert_eq!(job.prompt_version, 3);
        assert_eq!(job.model.as_deref(), Some(name.as_str()));
        assert_ne!(job.id, plain.id);
        opts.prompt_version = 1;
        assert!(stage(&opts).unwrap_err().to_string().contains("immutable"));
        opts.root = tmp.path().join("foreign-pin");
        opts.model = Some("qwen3-vl-8b-q4km-other".into());
        assert!(stage(&opts)
            .unwrap_err()
            .to_string()
            .contains("not the engine's one model"));
    }

    #[test]
    fn legacy_doc_ids_are_unchanged_and_sample_ids_need_a_new_root() {
        let tmp = tempfile::tempdir().unwrap();
        let mut opts = fixture(tmp.path());
        opts.doc_ids = Some(DocIds::Legacy);
        let legacy = staged(&opts);
        assert_eq!(
            legacy.entries[0].job.doc_id,
            "benchmark-6f892088f1a6f86391beba14f4f5b382bc3621592e906db75762a7a1db726c61"
        );
        opts.doc_ids = Some(DocIds::Sample);
        let err = stage(&opts).unwrap_err().to_string();
        assert!(err.contains("immutable"), "{err}");
        opts.root = tmp.path().join("sample-campaign");
        let job = staged(&opts).entries.remove(0).job;
        assert_eq!(job.doc_id, "sample-synthetic-public_public-001");
        assert_ne!(job.id, legacy.entries[0].job.id);
        assert_eq!(
            DocId::parse(&job.doc_id).unwrap(),
            DocId::Page("sample:synthetic-public/public-001".parse().unwrap())
        );
        let path = tmp.path().join("manifest.jsonl");
        let row: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        opts.root = tmp.path().join("bad-dataset");
        for dataset in [Value::Null, "Synthetic_Public".into(), "../x".into()] {
            let mut bad = row.clone();
            bad["source_dataset"] = dataset;
            std::fs::write(&path, bad.to_string()).unwrap();
            assert!(stage(&opts).is_err(), "{bad}");
            assert!(!opts.root.exists());
        }
    }

    #[test]
    fn a_new_root_defaults_to_sample_ids_and_an_existing_one_keeps_its_own() {
        let tmp = tempfile::tempdir().unwrap();
        for (root, first, doc_id) in [
            ("new", None, "sample-synthetic-public_public-001"),
            (
                "staged-legacy",
                Some(DocIds::Legacy),
                "benchmark-6f892088f1a6f86391beba14f4f5b382bc3621592e906db75762a7a1db726c61",
            ),
            (
                "staged-sample",
                Some(DocIds::Sample),
                "sample-synthetic-public_public-001",
            ),
        ] {
            let dir = tmp.path().join(root);
            std::fs::create_dir(&dir).unwrap();
            let mut opts = fixture(&dir);
            opts.doc_ids = first;
            let before = staged(&opts);
            assert_eq!(before.entries[0].job.doc_id, doc_id, "{root}");
            // Staging the same root again with no spelling given changes nothing.
            opts.doc_ids = None;
            assert_eq!(staged(&opts), before, "{root}");
            assert_eq!(std::fs::read_dir(units(&opts.root)).unwrap().count(), 1);
        }
    }

    #[test]
    fn legacy_and_sample_campaigns_collect_and_a_foreign_doc_id_is_refused() {
        let tmp = tempfile::tempdir().unwrap();
        let spool = tmp.path().join("spool");
        std::fs::create_dir(&spool).unwrap();
        let out = tmp.path().join("out");
        let mut opts = fixture(tmp.path());
        let forged = [
            DocId::legacy_benchmark("public-002").wire().unwrap(),
            "sample-nzz_public-001".into(),
            "sample-synthetic-public_public-002".into(),
            "sn85055101_1917-04-03_ed-1_seq-3".into(),
        ];
        for doc_ids in [DocIds::Legacy, DocIds::Sample] {
            opts.doc_ids = Some(doc_ids);
            opts.root = tmp.path().join(format!("{doc_ids:?}"));
            stage(&opts).unwrap();
            let path = opts.root.join(MANIFEST);
            let original = std::fs::read(&path).unwrap();
            for doc_id in &forged {
                let mut manifest: Manifest = serde_json::from_slice(&original).unwrap();
                let job = &mut manifest.entries[0].job;
                job.doc_id.clone_from(doc_id);
                job.id = job.identity().unwrap();
                std::fs::write(&path, serde_json::to_vec(&manifest).unwrap()).unwrap();
                let err = collect(&opts.root, &spool, &out).unwrap_err().to_string();
                assert!(err.contains("does not name crop"), "{doc_id}: {err}");
            }
            std::fs::write(&path, &original).unwrap();
            let s = collect(&opts.root, &spool, &out).unwrap();
            assert_eq!((s.expected, s.pending), (1, 1), "{doc_ids:?}");
        }
    }

    #[test]
    fn immutable_units_contain_no_truth_and_missing_results_count() {
        let tmp = tempfile::tempdir().unwrap();
        let mut opts = fixture(tmp.path());
        assert_eq!(stage(&opts).unwrap(), 1);
        assert_eq!(stage(&opts).unwrap(), 1);
        let manifest: Manifest =
            serde_json::from_slice(&std::fs::read(opts.root.join(MANIFEST)).unwrap()).unwrap();
        let job = &manifest.entries[0].job;
        let bytes = std::fs::read(units(&opts.root).join(&job.id).join(JOB_FILE)).unwrap();
        assert!(!String::from_utf8(bytes)
            .unwrap()
            .contains("HELLO NEWSPAPER"));
        assert_eq!(job.crops[0].loc_text, "");
        let notice = std::fs::read(units(&opts.root).join(&job.id).join(NOTICE_FILE)).unwrap();
        assert!(String::from_utf8_lossy(&notice).contains("Synthetic dataset authors"));
        assert!(!String::from_utf8_lossy(&notice).contains("HELLO NEWSPAPER"));
        assert_eq!(job.input.source, format!("benchmark:{}", sha256(&notice)));
        let out = tmp.path().join("out");
        let spool = tmp.path().join("spool");
        std::fs::create_dir(&spool).unwrap();
        let s = collect(&opts.root, &spool, &out).unwrap();
        assert_eq!((s.expected, s.pending, s.returned), (1, 1, 0));
        let csv = std::fs::read_to_string(out.join("cer-summary.csv")).unwrap();
        assert!(csv.contains("1.0"), "{csv}");
        let details = score::read_jsonl(&out.join("by-crop.jsonl")).unwrap();
        assert_eq!(details[0]["char_deletions"], "HELLO NEWSPAPER".len());
        assert_eq!(details[0]["char_insertions"], 0);
        std::fs::write(spool.join(format!("{}_error", job.workunit())), "").unwrap();
        assert_eq!(collect(&opts.root, &spool, &out).unwrap().failed, 1);
        std::fs::write(
            spool.join(format!("{}__file_readings.json", job.workunit())),
            "{}",
        )
        .unwrap();
        assert!(collect(&opts.root, &spool, &out).is_err());
        opts.engine.image = format!("sha256:{}", "f".repeat(64));
        assert!(stage(&opts).is_err());
    }

    #[test]
    fn an_apache_licensed_source_gets_its_licence_terms_in_the_notice() {
        let tmp = tempfile::tempdir().unwrap();
        let opts = fixture(tmp.path());
        let path = tmp.path().join("manifest.jsonl");
        let mut row: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        row["source_license"] =
            "Apache-2.0 (repository metadata). The page images are public domain".into();
        std::fs::write(&path, row.to_string()).unwrap();
        stage(&opts).unwrap();
        let manifest = staged(&opts);
        let dir = units(&opts.root).join(&manifest.entries[0].job.id);
        let notice = std::fs::read_to_string(dir.join(NOTICE_FILE)).unwrap();
        assert!(
            notice.contains("https://www.apache.org/licenses/LICENSE-2.0"),
            "{notice}"
        );
        row["source_license"] = "All rights reserved".into();
        std::fs::write(&path, row.to_string()).unwrap();
        let mut other = opts.clone();
        other.root = tmp.path().join("reserved");
        assert!(stage(&other)
            .unwrap_err()
            .to_string()
            .contains("unsupported source licence"));
    }

    #[test]
    fn a_no_known_copyright_source_gets_the_rights_statement_and_nd_is_still_refused() {
        let base = serde_json::json!({
            "source_url": "https://chroniclingamerica.loc.gov/lccn/sn00000000/",
            "source_attribution": "Library of Congress, Chronicling America",
        });
        for license in ["NKC", "NKC-1.0", "nkc 1.0"] {
            let mut row = base.clone();
            row["source_license"] = license.into();
            let notice = String::from_utf8(notice(&row).unwrap()).unwrap();
            assert!(
                notice.contains("Licence terms: http://rightsstatements.org/vocab/NKC/1.0/"),
                "{notice}"
            );
            assert!(!notice.contains("publicdomain"), "{notice}");
        }
        for license in ["NKCX", "PDM-1.0", "NoC-US"] {
            let mut row = base.clone();
            row["source_license"] = license.into();
            assert!(notice(&row).is_err(), "{license}");
        }
        let tmp = tempfile::tempdir().unwrap();
        let opts = fixture(tmp.path());
        let path = tmp.path().join("manifest.jsonl");
        let mut row: Value = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        row["source_license"] = "NKC-1.0".into();
        std::fs::write(&path, row.to_string()).unwrap();
        stage(&opts).unwrap();
        row["source_license"] = "NKC-1.0 ND".into();
        std::fs::write(&path, row.to_string()).unwrap();
        let mut other = opts.clone();
        other.root = tmp.path().join("nd");
        assert!(stage(&other)
            .unwrap_err()
            .to_string()
            .contains("NoDerivatives"));
    }

    #[test]
    fn an_unscored_root_stages_without_truth_and_collects_readings_only() {
        let tmp = tempfile::tempdir().unwrap();
        let mut opts = fixture(tmp.path());
        let row = serde_json::json!({
            "crop_id": "public-001", "image": "image.jpg", "group": "canary",
            "lang": "eng", "for_scoring": true
        });
        std::fs::write(tmp.path().join("crops.jsonl"), row.to_string()).unwrap();
        // Without --unscored a row with no reviewed transcription is refused, as before.
        assert!(stage(&opts)
            .unwrap_err()
            .to_string()
            .contains("reviewed human transcriptions"));
        opts.unscored = true;
        // A repeated crop id is refused before anything is written.
        std::fs::write(tmp.path().join("crops.jsonl"), format!("{row}\n{row}\n")).unwrap();
        assert!(stage(&opts)
            .unwrap_err()
            .to_string()
            .contains("duplicate crop_id"));
        assert!(!opts.root.join(MANIFEST).exists());
        std::fs::write(tmp.path().join("crops.jsonl"), row.to_string()).unwrap();
        let manifest = staged(&opts);
        assert!(manifest.unscored);
        let job = manifest.entries[0].job.clone();
        let raw = std::fs::read_to_string(opts.root.join(MANIFEST)).unwrap();
        assert!(raw.contains("\"unscored\": true"), "{raw}");
        assert!(!raw.contains("transcription"), "{raw}");
        // Re-staging the same unscored root is idempotent.
        assert_eq!(stage(&opts).unwrap(), 1);
        let spool = tmp.path().join("spool");
        std::fs::create_dir(&spool).unwrap();
        spool_result(
            &spool,
            &job,
            Outcome::Ok,
            &[("public-001".into(), "A READING".into())],
        );
        let out = tmp.path().join("out");
        let s = collect(&opts.root, &spool, &out).unwrap();
        assert_eq!((s.expected, s.returned, s.pending), (1, 1, 0));
        assert!(!out.join("cer-summary.csv").exists());
        let hyps = score::read_jsonl(&out.join("hypotheses.jsonl")).unwrap();
        assert_eq!(hyps[0]["text"], "A READING");
        let details = score::read_jsonl(&out.join("by-crop.jsonl")).unwrap();
        assert!(details[0].get("counts").is_none());
        // Truth text never enters an unscored root.
        let row = serde_json::json!({
            "crop_id": "public-001", "image": "image.jpg", "group": "canary",
            "lang": "eng", "for_scoring": true, "transcription": "HELLO"
        });
        std::fs::write(tmp.path().join("crops.jsonl"), row.to_string()).unwrap();
        opts.root = tmp.path().join("leaky");
        assert!(stage(&opts)
            .unwrap_err()
            .to_string()
            .contains("carries no reference text"));
    }

    #[test]
    fn refuses_weak_truth_unreviewed_rows_and_escaping_paths() {
        let tmp = tempfile::tempdir().unwrap();
        let opts = fixture(tmp.path());
        let original: Value = serde_json::from_slice(&std::fs::read(&opts.crops).unwrap()).unwrap();
        for (key, value) in [
            ("for_scoring", Value::Bool(false)),
            ("reviewer", Value::Null),
            ("image", Value::String("../outside.jpg".into())),
        ] {
            let mut row = original.clone();
            row[key] = value;
            std::fs::write(&opts.crops, row.to_string()).unwrap();
            assert!(stage(&opts).is_err(), "{key}");
        }
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn submission_pins_notices_and_downloads_only_three_public_inputs() {
        let tmp = tempfile::tempdir().unwrap();
        let opts = fixture(tmp.path());
        stage(&opts).unwrap();
        let manifest: Manifest =
            serde_json::from_slice(&std::fs::read(opts.root.join(MANIFEST)).unwrap()).unwrap();
        let job = &manifest.entries[0].job;
        let unit = units(&opts.root).join(&job.id);
        let path = unit.join(NOTICE_FILE);
        let original = std::fs::read(&path).unwrap();
        let project = tmp.path().join("project");
        for subdir in ["bin", "templates", "download"] {
            std::fs::create_dir_all(project.join(subdir)).unwrap();
        }
        for (name, script) in [
            (
                "dir_hier_path",
                "#!/bin/sh\nprintf 'download/%s\\n' \"$1\"\n",
            ),
            ("create_work", "#!/bin/sh\nprintf '%s\\n' \"$@\" > args\n"),
        ] {
            let path = project.join("bin").join(name);
            usnm_test_support::write_executable(&path, script).unwrap();
        }
        let submit = super::super::submit::Options {
            root: opts.root.clone(),
            project: project.clone(),
            max_units: 1,
            target: super::super::submit::Target::Container,
            model_dir: None,
            models: super::super::submit::Models::Verify,
            before_opening: false,
            large_units: false,
        };
        std::fs::write(&path, "changed notices").unwrap();
        assert!(super::super::submit::run(&submit).await.is_err());
        assert!(!unit.join("submitting").exists());
        assert!(!project.join("args").exists());
        std::fs::write(&path, &original).unwrap();
        assert_eq!(
            super::super::submit::run(&submit).await.unwrap().submitted,
            1
        );
        assert!(unit.join("submitted").exists());
        assert_eq!(
            super::super::submit::run(&submit).await.unwrap().submitted,
            0
        );
        assert!(std::fs::read_to_string(project.join("args"))
            .unwrap()
            .contains("templates/usnm_qwen_benchmark_in"));
        let files: Vec<_> = std::fs::read_dir(project.join("download"))
            .unwrap()
            .map(|entry| entry.unwrap().path())
            .collect();
        assert_eq!(files.len(), 3);
        for file in files {
            assert!(
                !String::from_utf8_lossy(&std::fs::read(file).unwrap()).contains("HELLO NEWSPAPER")
            );
        }
        assert_eq!(
            std::fs::read(
                project
                    .join("download")
                    .join(format!("{}_notice_txt", job.id))
            )
            .unwrap(),
            original,
        );
    }

    #[test]
    fn canonical_readings_score_and_foreign_engines_are_rejected() {
        use usnm_ocr_contract::qwen::{Reading, Readings, ResultManifest};
        let tmp = tempfile::tempdir().unwrap();
        let opts = fixture(tmp.path());
        stage(&opts).unwrap();
        let manifest: Manifest =
            serde_json::from_slice(&std::fs::read(opts.root.join(MANIFEST)).unwrap()).unwrap();
        let job = &manifest.entries[0].job;
        let readings = Readings {
            refused: Vec::new(),
            v: VERSION,
            job_id: job.id.clone(),
            device: "cpu".into(),
            diag: BTreeMap::new(),
            model: Some(job.engine.models[0].name.clone()),
            outcome: Outcome::Ok,
            prompt_version: usnm_ocr_contract::qwen::PROMPT_VERSION,
            readings: vec![Reading {
                id: "public-001".into(),
                ms: 3,
                text: "HELLO NEWSPAPER".into(),
                tokens: 4,
            }],
        };
        let rb = serde_json::to_vec(&readings).unwrap();
        let mut result = ResultManifest {
            v: VERSION,
            job_id: job.id.clone(),
            completed_at: "2026-10-15T00:00:00Z".into(),
            crops: 1,
            device: "cpu".into(),
            diag_bytes: 4,
            diag_sha256: sha256(b"diag"),
            engine: job.engine.clone(),
            engine_ms: 3,
            gpu_mem_peak_mib: None,
            host: Default::default(),
            load_ms: 1,
            model: readings.model.clone(),
            outcome: Outcome::Ok,
            peak_rss_kib: None,
            read: 1,
            readings_bytes: rb.len() as u64,
            readings_sha256: sha256(&rb),
            unit_error: None,
        };
        let spool = tmp.path().join("spool");
        std::fs::create_dir(&spool).unwrap();
        for (name, bytes) in
            outputs()
                .iter()
                .zip([rb, serde_json::to_vec(&result).unwrap(), b"diag".to_vec()])
        {
            std::fs::write(
                spool.join(format!("{}__file_{name}", job.workunit())),
                bytes,
            )
            .unwrap();
        }
        let out = tmp.path().join("out");
        let s = collect(&opts.root, &spool, &out).unwrap();
        assert_eq!(
            (s.returned, s.pending, s.failed, s.incomplete),
            (1, 0, 0, 0)
        );
        let details = score::read_jsonl(&out.join("by-crop.jsonl")).unwrap();
        assert_eq!(details[0]["counts"]["char_edits"], 0);
        result.engine.weights = format!("sha256:{}", "e".repeat(64));
        std::fs::write(
            spool.join(format!("{}__file_result.json", job.workunit())),
            serde_json::to_vec(&result).unwrap(),
        )
        .unwrap();
        assert!(collect(&opts.root, &spool, &out).is_err());
    }

    #[test]
    fn a_reading_at_another_request_version_is_refused() {
        use usnm_ocr_contract::qwen::{Reading, Readings, ResultManifest};
        let tmp = tempfile::tempdir().unwrap();
        let mut opts = fixture(tmp.path());
        opts.prompt_version = usnm_ocr_contract::qwen::PROMPT_VERSION_LOOP_GUARD;
        opts.model = Some(opts.engine.models[0].name.clone());
        stage(&opts).unwrap();
        let manifest: Manifest =
            serde_json::from_slice(&std::fs::read(opts.root.join(MANIFEST)).unwrap()).unwrap();
        let job = &manifest.entries[0].job;
        let spool = tmp.path().join("spool");
        std::fs::create_dir(&spool).unwrap();
        let out = tmp.path().join("out");
        for (version, accepted) in [(1, false), (job.prompt_version, true)] {
            let readings = Readings {
                refused: Vec::new(),
                v: VERSION,
                job_id: job.id.clone(),
                device: "cpu".into(),
                diag: BTreeMap::new(),
                model: Some(job.engine.models[0].name.clone()),
                outcome: Outcome::Ok,
                prompt_version: version,
                readings: vec![Reading {
                    id: "public-001".into(),
                    ms: 3,
                    text: "HELLO NEWSPAPER".into(),
                    tokens: 4,
                }],
            };
            let rb = serde_json::to_vec(&readings).unwrap();
            let result = ResultManifest {
                v: VERSION,
                job_id: job.id.clone(),
                completed_at: "2026-10-15T00:00:00Z".into(),
                crops: 1,
                device: "cpu".into(),
                diag_bytes: 4,
                diag_sha256: sha256(b"diag"),
                engine: job.engine.clone(),
                engine_ms: 3,
                gpu_mem_peak_mib: None,
                host: Default::default(),
                load_ms: 1,
                model: readings.model.clone(),
                outcome: Outcome::Ok,
                peak_rss_kib: None,
                read: 1,
                readings_bytes: rb.len() as u64,
                readings_sha256: sha256(&rb),
                unit_error: None,
            };
            for (name, bytes) in
                outputs()
                    .iter()
                    .zip([rb, serde_json::to_vec(&result).unwrap(), b"diag".to_vec()])
            {
                std::fs::write(
                    spool.join(format!("{}__file_{name}", job.workunit())),
                    bytes,
                )
                .unwrap();
            }
            let got = collect(&opts.root, &spool, &out);
            if accepted {
                assert_eq!(got.unwrap().returned, 1);
            } else {
                let err = got.unwrap_err().to_string();
                assert!(err.contains("another request version"), "{err}");
            }
        }
    }
}
