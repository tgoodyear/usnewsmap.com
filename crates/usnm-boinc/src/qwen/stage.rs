//! Write one `usnm_qwen` unit per page: the page JPEG and the job with the
//! crops, cut from LoC's ALTO with the campaign's seed.
//!
//! The pages come from the `usnm_quality` staging root (`--quality-root`),
//! which already holds `page.jpg` and `loc.xml` for each, so LoC is not
//! asked again; the crop seed and count are read from each page's
//! `quality.json`, so both apps cut the same crops.
use super::{check_no_hold, units, JOB_FILE, PAGE_FILE};
use crate::{atomic, read};
use anyhow::{ensure, Context};
use image::GenericImageView as _;
use serde::{Deserialize, Serialize};
use std::{
    collections::{BTreeMap, BTreeSet},
    path::{Path, PathBuf},
};
use usnm_ocr_contract::{
    boinc::{is_sha256, sha256},
    quality::{
        BundleSlice, Input, Job as QualityJob, MAX_ALTO, MAX_BUNDLE_SCAN,
        MAX_JOB_JSON as MAX_QUALITY_JOB, MAX_SCAN,
    },
    qwen::{
        BundlePage, Crop, Engine, Job, Outcome, PageMode, Reading, Readings, Region,
        MAX_BUNDLE_PAGES, MAX_CROP_TEXT, PROMPT_VERSION, STAGE_MAX_BUNDLE_CROPS,
        STAGE_MAX_DEADLINE_SECS, STAGE_MAX_JOB_JSON, STAGE_MAX_READINGS, VERSION,
    },
    qwen::{Precut, Snippet},
};
use usnm_ocr_quality::crops;

#[derive(Debug, Clone)]
pub struct Options {
    /// The `usnm_quality` staging root whose units to cut crops from.
    pub quality_root: PathBuf,
    pub root: PathBuf,
    pub engine: Engine,
    pub gpu_timeout_secs: u32,
    pub cpu_timeout_secs: u32,
    pub max_tokens_per_1000px2: u32,
    /// The request version every staged job reads with. A host whose app
    /// version can't read it ends the job with a unit error, so stage a
    /// version only once every dispatchable app version reads it.
    pub prompt_version: u32,
    /// The model every staged job is pinned to, by name in `engine.models`
    /// (#1776); `None` leaves the choice to the host's plan class. A root
    /// holds one request version and one pin: a page staged with others is
    /// refused rather than skipped, so stage each reader into its own root.
    pub model: Option<String>,
    pub max_pages: usize,
    /// Pack staged pages into multi-page bundle workunits of up to this many pages
    /// (1 to [`MAX_BUNDLE_PAGES`]).
    pub bundle_size: usize,
    /// With bundles, the directory `qwen compare --pages` writes (#1435): a
    /// page whose bundles were all settled under `--bundle-verdict page-v1`
    /// with the page disagreed is packed into a new bundle, up to
    /// [`MAX_PAGE_ATTEMPTS`] bundles a page.
    pub page_records: Option<PathBuf>,
    /// With bundles, how long (seconds) a run's under-filled last bundle,
    /// under half of `bundle_size` pages and of [`STAGE_MAX_BUNDLE_CROPS`] crops,
    /// is held back for the next run's pages to fill (#1435). Each held page
    /// carries a [`HELD_FILE`] marker with the time it was first held; once
    /// the oldest has waited this long the bundle is published as it is.
    /// 0 publishes every bundle at once.
    pub max_hold_secs: u64,
    /// Which lines are wide enough to crop. The default is the gold set's
    /// 600 px rule; a root records any other in [`CROP_RULE_FILE`] and never
    /// mixes two (Science, 26 Nov 2026: `block-share-60` for 7 to 8 column
    /// papers).
    pub crop_rule: crops::WidthRule,
    /// The resolution the root's page images were staged at (`half` unless the
    /// feed staged them with `--full-res`). A root records it in
    /// [`CROP_RES_FILE`] and never mixes two, so a collector tags every reading.
    pub crop_res: CropRes,
    /// With bundles, cut each bundle's crops when it is packed and ship those images instead
    /// of the pages (#2089), in this format. A unit staged so is a version 2 job,
    /// which an app version from before it can't read, so set it only once every
    /// dispatchable app version reads pre-cut units. `None`, the default, ships the pages.
    pub precut: Option<SnippetFormat>,
}

/// In a root, the producer audit the refill controller (`boinc/scripts/qwen-auto-cohort.py`)
/// reads. A root that has one is controller-managed, and takes no pre-cut units.
pub const CONTROLLER_AUDIT_FILE: &str = "audit.json";

/// How a pre-cut unit's crops are stored (#2089).
#[derive(Clone, Copy, Debug, PartialEq, Eq, clap::ValueEnum)]
pub enum SnippetFormat {
    /// The supported format. Lossless: the model reads the pixels it would have read from
    /// the page.
    Png,
    /// Experimental, not for production units. JPEG at quality [`SNIPPET_JPEG_QUALITY`]:
    /// smaller, and a second lossy encoding of pixels that came from a JPEG, so the model
    /// does not read quite the same image. It stays experimental until the equivalence test
    /// recorded on #2089 passes (paired crop CER against `png`).
    Jpeg,
}

/// The quality a `jpeg` snippet is written at.
pub const SNIPPET_JPEG_QUALITY: u8 = 90;

impl SnippetFormat {
    pub fn name(self) -> &'static str {
        match self {
            SnippetFormat::Png => "png",
            SnippetFormat::Jpeg => "jpeg",
        }
    }

    /// `crop` of `page` in this format, in the page's own colour type.
    fn encode(self, page: &image::DynamicImage, crop: &Crop) -> anyhow::Result<Vec<u8>> {
        let [x0, y0, x1, y1] = crop.rect;
        let (w, h) = page.dimensions();
        ensure!(
            x0 < x1 && y0 < y1 && x1 <= w && y1 <= h,
            "crop {} is outside its page",
            crop.id
        );
        let cut = page.crop_imm(x0, y0, x1 - x0, y1 - y0);
        let mut out = std::io::Cursor::new(Vec::new());
        match self {
            SnippetFormat::Png => cut.write_to(&mut out, image::ImageFormat::Png),
            SnippetFormat::Jpeg => cut.write_with_encoder(
                image::codecs::jpeg::JpegEncoder::new_with_quality(&mut out, SNIPPET_JPEG_QUALITY),
            ),
        }
        .with_context(|| format!("encoding the snippet of crop {}", crop.id))?;
        Ok(out.into_inner())
    }
}

/// A bundle with its crops cut ahead (#2089): the job that reads the snippets and the
/// `page.jpg` that holds them end to end, in the order of the job's crops. `None` when that
/// would not be smaller than the pages in `blob`, or when its `qwen.json` would pass
/// `STAGE_MAX_JOB_JSON`: the bundle then ships its pages as before.
fn cut_ahead(
    job: &Job,
    blob: &[u8],
    format: SnippetFormat,
) -> anyhow::Result<Option<(Job, Vec<u8>)>> {
    let mut pages = usnm_ocr_quality::qwen_pages::QwenPages::open(job, blob)?;
    let mut out = Vec::new();
    let mut snippets = Vec::with_capacity(job.crops.len());
    for crop in &job.crops {
        let bytes = format.encode(pages.page_for(job, blob, crop)?, crop)?;
        if out.len() + bytes.len() >= blob.len() {
            return Ok(None);
        }
        snippets.push(Snippet {
            bytes: bytes.len() as u64,
            offset: out.len() as u64,
            sha256: sha256(&bytes),
        });
        out.extend_from_slice(&bytes);
    }
    let cut = job.with_precut(Precut {
        input: Input::of(&out, &format!("precut:{}", format.name())),
        snippets,
    })?;
    if serde_json::to_vec_pretty(&cut)?.len() > STAGE_MAX_JOB_JSON {
        return Ok(None);
    }
    Ok(Some((cut, out)))
}

/// A root's crop rule: claimed by the first `qwen stage` into a fresh root
/// (the default rule included) and checked by every later one. A root staged
/// before rules were recorded has no file and is a default-rule root.
pub const CROP_RULE_FILE: &str = "crop-rule";

/// Records or checks `root`'s crop rule: a root holds one rule. A root
/// without the file that already holds pages is a default-rule root.
fn check_crop_rule(root: &Path, rule: crops::WidthRule) -> anyhow::Result<()> {
    let recorded = claim_root_marker(
        root,
        CROP_RULE_FILE,
        rule.name(),
        crops::WidthRule::default().name(),
    )?;
    recorded
        .parse::<crops::WidthRule>()
        .map_err(anyhow::Error::msg)
        .context("reading the root's crop rule")?;
    ensure!(
        recorded == rule.name(),
        "{} crops with {}, not {}: stage another rule into its own root",
        root.display(),
        recorded,
        rule.name()
    );
    Ok(())
}

/// The resolution a root's page images were staged at, from which its crops
/// are cut: `half` (a JP2 over 4,000 px decoded at half size, every root staged
/// before 26 Nov 2026) or `full` (Science, 26 Nov 2026: Xiaomi-OCR-0 reads
/// full-resolution crops 2.6 points of CER better).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, clap::ValueEnum)]
pub enum CropRes {
    #[default]
    Half,
    Full,
}

impl CropRes {
    pub fn name(self) -> &'static str {
        match self {
            CropRes::Half => "half",
            CropRes::Full => "full",
        }
    }
}

/// A root's crop resolution: claimed by the first `qwen stage` into a fresh
/// root and checked by every later one, like [`CROP_RULE_FILE`]. A root
/// without the file is a `half` root.
pub const CROP_RES_FILE: &str = "crop-res";

/// The crop resolution `root` records, `half` without the file (#968 A/B).
pub fn root_crop_res(root: &Path) -> anyhow::Result<CropRes> {
    match std::fs::read_to_string(root.join(CROP_RES_FILE)) {
        Ok(s) => match s.trim() {
            "half" => Ok(CropRes::Half),
            "full" => Ok(CropRes::Full),
            other => anyhow::bail!("{}: unknown crop resolution {other:?}", root.display()),
        },
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(CropRes::Half),
        Err(e) => Err(e).context("reading the root's crop resolution"),
    }
}

fn check_crop_res(root: &Path, res: CropRes) -> anyhow::Result<()> {
    let recorded = claim_root_marker(root, CROP_RES_FILE, res.name(), CropRes::default().name())?;
    ensure!(
        recorded == res.name(),
        "{} was staged at {} resolution, not {}: stage {} crops into their own root",
        root.display(),
        recorded,
        res.name(),
        res.name()
    );
    Ok(())
}

/// Claims or reads one of a root's one-value markers (its crop rule, its crop
/// resolution) and returns the value it holds. A root without the file that
/// already holds pages holds `default`, and keeps no file. A fresh root is
/// claimed for `value` by the first run, the default included, with an
/// exclusive create, so two runs that start on the same fresh root at once
/// can't each pass the check; the run that loses reads the winner's value.
fn claim_root_marker(
    root: &Path,
    file: &str,
    value: &str,
    default: &str,
) -> anyhow::Result<String> {
    // Pages first, the marker second: a run that claims a fresh root writes
    // the marker before it stages any page, so a root seen with pages here
    // already shows its claimed value below, and a populated root without the
    // file is a legacy root, not one another run is claiming.
    let staged = std::fs::read_dir(units(root))
        .map(|mut d| d.next().is_some())
        .unwrap_or(false)
        || std::fs::read_dir(root.join("pages"))
            .map(|mut d| d.next().is_some())
            .unwrap_or(false);
    let path = root.join(file);
    match std::fs::read_to_string(&path) {
        Ok(s) => return Ok(s.trim().to_owned()),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {}
        Err(e) => return Err(e).with_context(|| format!("reading the root's {file}")),
    }
    if staged {
        return Ok(default.to_owned());
    }
    std::fs::create_dir_all(root)?;
    static CLAIMS: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let n = CLAIMS.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
    let tmp = root.join(format!(".{file}.{}.{n}", std::process::id()));
    std::fs::write(&tmp, format!("{value}\n"))?;
    let claimed = std::fs::hard_link(&tmp, &path);
    let _ = std::fs::remove_file(&tmp);
    match claimed {
        Ok(()) => Ok(value.to_owned()),
        Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
            claim_root_marker(root, file, value, default)
        }
        Err(e) => Err(e).with_context(|| format!("recording the root's {file}")),
    }
}

/// The marker of a staged page held back from an under-filled bundle: the
/// Unix time it was first held.
pub const HELD_FILE: &str = "held";

/// The most bundles one page is packed into under `page_records`: its
/// first, and one retry with a fresh pair of hosts' readings.
pub const MAX_PAGE_ATTEMPTS: usize = 2;

#[derive(Debug, Default, PartialEq, Eq)]
pub struct Summary {
    pub staged: usize,
    pub no_crops: usize,
    pub already: usize,
    pub bundles: usize,
    /// Pages exceeding the crop-text or manifest limit: marked `too_large`
    /// with retained evidence and never published.
    pub too_large: usize,
}

/// The source name of a bundle's `page.jpg`.
pub(super) const BUNDLE_SOURCE: &str = "bundle:page.jpg";
/// The marker on a staged page too large to publish, alone or in a bundle.
pub(super) const TOO_LARGE: &str = "too_large";
const SOURCE_FILE: &str = "source-provenance.json";
const MAX_SOURCE_PROVENANCE: usize = 16 * 1024;
/// Room in a bundle's `readings.json` for its `diag` facts (the context
/// size, the GPU layers, the model file, the threads, a 256-character
/// server version line).
const READINGS_DIAG_RESERVE: usize = 16 * 1024;

#[derive(Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct SourceFingerprint {
    doc_id: String,
    batch: String,
    batch_version: u16,
    bytes: u64,
    sha256: String,
}

#[derive(Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct ImageFingerprint {
    bytes: u64,
    sha256: String,
}

#[derive(Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct ImageProvenance {
    schema: u8,
    source: SourceFingerprint,
    jpeg: ImageFingerprint,
}

impl ImageProvenance {
    fn validate(&self, quality: &QualityJob) -> anyhow::Result<()> {
        let valid_batch = self
            .source
            .batch
            .split_once('_')
            .is_some_and(|(prefix, name)| {
                !prefix.is_empty()
                    && prefix.bytes().all(|c| c.is_ascii_lowercase())
                    && !name.is_empty()
                    && name.bytes().all(|c| c.is_ascii_alphanumeric())
            });
        ensure!(
            self.schema == 1
                && self.source.doc_id == quality.doc_id
                && valid_batch
                && (1..=99).contains(&self.source.batch_version)
                && self.source.bytes > 0
                && is_sha256(&self.source.sha256)
                && self.jpeg.bytes == quality.inputs.page.bytes
                && self.jpeg.sha256 == quality.inputs.page.sha256,
            "{}: image provenance does not bind to quality source",
            quality.doc_id
        );
        Ok(())
    }
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct StagedSource {
    schema: u8,
    binding: ImageProvenance,
    quality_sha256: String,
}

fn image_provenance(root: &Path, quality: &QualityJob) -> anyhow::Result<Option<ImageProvenance>> {
    let path = root
        .join("texts")
        .join(format!("{}.image-provenance.json", quality.doc_id));
    if !path.try_exists()? {
        return Ok(None);
    }
    let binding: ImageProvenance = serde_json::from_slice(&read(&path, MAX_SOURCE_PROVENANCE)?)?;
    binding.validate(quality)?;
    Ok(Some(binding))
}

pub(super) fn retain_source(
    root: &Path,
    unit: &Path,
    quality: &QualityJob,
    quality_bytes: &[u8],
) -> anyhow::Result<()> {
    if let Some(binding) = image_provenance(root, quality)? {
        let receipt = StagedSource {
            schema: 1,
            binding,
            quality_sha256: sha256(quality_bytes),
        };
        // Both records precede any terminal marker or publishable job.
        atomic(&unit.join(crate::quality::JOB_FILE), quality_bytes)?;
        atomic(
            &unit.join(SOURCE_FILE),
            &serde_json::to_vec_pretty(&receipt)?,
        )?;
    }
    Ok(())
}

pub(super) fn check_retained_source(root: &Path, page: &Path, unit: &Path) -> anyhow::Result<()> {
    if !unit.join(SOURCE_FILE).try_exists()? {
        ensure!(
            !unit.join(crate::quality::JOB_FILE).try_exists()?
                || [JOB_FILE, "no_crops", TOO_LARGE]
                    .iter()
                    .any(|name| unit.join(name).exists()),
            "{}: incomplete retained source provenance; retain existing evidence",
            unit.display()
        );
        // Legacy markers are preserved, not rebound to a current source.
        return Ok(());
    }
    let receipt: StagedSource =
        serde_json::from_slice(&read(&unit.join(SOURCE_FILE), MAX_SOURCE_PROVENANCE)?)?;
    let retained = read(&unit.join(crate::quality::JOB_FILE), MAX_QUALITY_JOB)?;
    let current = read(&page.join(crate::quality::JOB_FILE), MAX_QUALITY_JOB)?;
    ensure!(
        receipt.schema == 1
            && sha256(&retained) == receipt.quality_sha256
            && sha256(&current) == receipt.quality_sha256,
        "{}: retained quality source changed; retain existing evidence",
        unit.display()
    );
    let quality: QualityJob = serde_json::from_slice(&retained)?;
    quality.validate()?;
    receipt.binding.validate(&quality)?;
    if let Some(current_binding) = image_provenance(root, &quality)? {
        ensure!(
            current_binding == receipt.binding,
            "{}: retained original source changed; retain existing evidence",
            unit.display()
        );
    }
    Ok(())
}

/// Writes one unit per staged `usnm_quality` page (those with a
/// `quality.json`), in doc id order, up to `max_pages` new ones. When
/// `bundle_size > 1`, single-page units are staged under `<root>/pages/` and
/// packed into multi-page bundle workunits under `<root>/units/`. A root
/// staged with bundles keeps them: `--bundle-size 1` on it is refused, since
/// its pages would be staged again as single-page units. A page whose ALTO
/// has no line the recipe can cut gets a `no_crops` marker and no unit; one
/// whose `qwen.json` would pass `STAGE_MAX_JOB_JSON` gets a `too_large` marker and
/// no unit. The quality unit's `sample.json`, when there, is copied along
/// for `collect`.
pub async fn run(opts: &Options) -> anyhow::Result<Summary> {
    run_selected(opts, None, false).await
}

/// Stages the pages `members` names, or every one. Packing takes all of the root's unbundled
/// pages, so bundling a named list must be allowed with `pack_whole_root`: a bundle that mixes
/// pages in and out of the list can't be submitted by the list.
pub async fn run_selected(
    opts: &Options,
    members: Option<&Path>,
    pack_whole_root: bool,
) -> anyhow::Result<Summary> {
    check_deadlines(opts.cpu_timeout_secs, opts.gpu_timeout_secs)?;
    let bundle_size = if opts.bundle_size == 0 {
        1
    } else {
        opts.bundle_size
    };
    ensure!(
        (1..=MAX_BUNDLE_PAGES).contains(&bundle_size),
        "--bundle-size must be 1 to {MAX_BUNDLE_PAGES}"
    );
    ensure!(
        members.is_none() || bundle_size == 1 || pack_whole_root,
        "--members with --bundle-size above 1 requires --pack-whole-root"
    );
    // Without bundles a unit is the staged page itself, which later bundling reads.
    ensure!(
        opts.precut.is_none() || bundle_size > 1,
        "--precut needs --bundle-size over 1"
    );
    // The refill controller (`boinc/scripts/qwen-auto-cohort.py`) binds a unit's shipped bytes
    // to its page images and admits version 1 jobs only, so a pre-cut unit would stop its
    // refill. Refuse here, where the message can say why.
    ensure!(
        opts.precut.is_none() || !opts.root.join(CONTROLLER_AUDIT_FILE).exists(),
        "--precut is not for a root the refill controller admits from ({} has {CONTROLLER_AUDIT_FILE}): \
         the controller binds version 1 units, which ship their pages. Stage pre-cut units into a \
         separate --root that no controller campaign names",
        opts.root.display()
    );
    super::check_digest(&opts.engine.image, "--engine-image")?;
    super::check_digest(&opts.engine.llama, "--engine-llama")?;
    super::check_digest(&opts.engine.weights, "--engine-weights")?;
    check_no_hold(&opts.root)?;
    check_crop_rule(&opts.root, opts.crop_rule)?;
    check_crop_res(&opts.root, opts.crop_res)?;
    let units_dir = units(&opts.root);
    let bundled_root = opts.root.join("pages");
    ensure!(
        bundle_size > 1 || !bundled_root.exists(),
        "{} was staged with --bundle-size above 1: keep bundling, or stage into a separate --root",
        opts.root.display()
    );
    std::fs::create_dir_all(&units_dir)?;
    // A bundling run holds its root from staging the page units to
    // publishing the last bundle, so no other run rewrites a page unit a
    // bundle's membership names or bundles the same pages.
    let bundling = if bundle_size > 1 {
        Some(
            crate::Lock::take(&bundle_lock(&units_dir)?)
                .context("another staging run is bundling this root")?,
        )
    } else {
        None
    };
    let page_dir = if bundle_size > 1 {
        std::fs::create_dir_all(&bundled_root)?;
        bundled_root
    } else {
        units_dir.clone()
    };
    let pages_dir = opts.quality_root.join("pages");
    let src = if pages_dir.exists() {
        pages_dir
    } else {
        crate::quality::units(&opts.quality_root)
    };
    // Named members are looked up one by one: listing a large campaign's pages takes long on a
    // shared filesystem, and the caller may hold a lock meanwhile. So may a run that stages none.
    let pages: Vec<PathBuf> = if let Some(members) = members {
        crate::selection::members(members)?
            .into_iter()
            .map(|doc| {
                let mut page = src.join(&doc);
                if !page.join(crate::quality::JOB_FILE).is_file() {
                    page = crate::quality::units(&opts.quality_root).join(&doc);
                }
                ensure!(
                    page.join(crate::quality::JOB_FILE).is_file(),
                    "{doc}: missing selected quality job"
                );
                Ok(page)
            })
            .collect::<anyhow::Result<_>>()?
    } else if opts.max_pages == 0 {
        Vec::new()
    } else {
        let mut pages: Vec<PathBuf> = std::fs::read_dir(&src)
            .with_context(|| format!("reading {}", src.display()))?
            .filter_map(|e| e.ok())
            .map(|e| e.path())
            .filter(|p| p.join(crate::quality::JOB_FILE).exists())
            .collect();
        pages.sort();
        pages
    };
    let mut summary = Summary::default();
    for page in pages {
        let full = summary.staged + summary.no_crops + summary.too_large >= opts.max_pages;
        // Of a named list, the pages staged before are still checked.
        if full && members.is_none() {
            break;
        }
        let name = page
            .file_name()
            .map(|n| n.to_string_lossy().into_owned())
            .unwrap_or_default();
        let unit = page_dir.join(&name);
        // A root first staged one page per unit keeps those units when it
        // moves to bundles: packing skips their doc ids, so they are not
        // staged again either.
        let staged = |dir: &Path| {
            [JOB_FILE, "no_crops", TOO_LARGE]
                .iter()
                .any(|f| dir.join(f).exists())
        };
        let old_unit = units_dir.join(&name);
        if bundle_size > 1 {
            // A crash may retain evidence before a job or terminal marker.
            // Switching layouts must not bypass that original binding.
            check_retained_source(&opts.quality_root, &page, &old_unit)?;
        }
        let existing = if staged(&unit) {
            Some(&unit)
        } else if bundle_size > 1 && staged(&old_unit) {
            Some(&old_unit)
        } else {
            None
        };
        if let Some(existing) = existing {
            check_retained_source(&opts.quality_root, &page, existing)?;
            check_same_reader(existing, opts)?;
            summary.already += 1;
            continue;
        }
        if full {
            continue;
        }
        let quality_bytes = read(&page.join(crate::quality::JOB_FILE), MAX_QUALITY_JOB)?;
        let quality: QualityJob = serde_json::from_slice(&quality_bytes)
            .with_context(|| format!("{name}: quality.json"))?;
        quality.validate()?;
        crate::quality::page_dims::require_image(&page, "qwen stage")?;
        let bytes = read(&page.join(crate::quality::PAGE_FILE), MAX_SCAN)?;
        ensure!(
            quality.inputs.page.matches(&bytes),
            "{name}: staged page changed"
        );
        let alto = read(&page.join(crate::quality::ALTO_FILE), MAX_ALTO)?;
        ensure!(
            quality.inputs.alto.matches(&alto),
            "{name}: staged ALTO changed"
        );
        let crops = cut_with(
            &bytes,
            &alto,
            quality.crop_seed,
            quality.k_crops,
            opts.crop_rule,
        )
        .with_context(|| format!("{name}: cutting crops"))?;
        std::fs::create_dir_all(&unit)?;
        check_retained_source(&opts.quality_root, &page, &unit)?;
        retain_source(&opts.quality_root, &unit, &quality, &quality_bytes)?;
        let sample = page.join(crate::quality::stage::SAMPLE_FILE);
        if sample.exists() {
            atomic(
                &unit.join(crate::quality::stage::SAMPLE_FILE),
                &std::fs::read(&sample)?,
            )?;
        }
        if crops.is_empty() {
            atomic(
                &unit.join("no_crops"),
                b"the ALTO has no line the recipe can cut\n",
            )?;
            summary.no_crops += 1;
            continue;
        }
        atomic(&unit.join(PAGE_FILE), &bytes)?;
        let mut job = Job {
            v: VERSION,
            id: String::new(),
            cpu_timeout_secs: opts.cpu_timeout_secs,
            crops,
            doc_id: quality.doc_id.clone(),
            engine: opts.engine.clone(),
            gpu_timeout_secs: opts.gpu_timeout_secs,
            group: quality.group.clone(),
            input: quality.inputs.page.clone(),
            language: quality.language.clone(),
            max_tokens_per_1000px2: opts.max_tokens_per_1000px2,
            pages: vec![],
            prompt_version: opts.prompt_version,
            model: opts.model.clone(),
            page_mode: None,
            precut: None,
        };
        job.id = job.identity()?;
        job.validate_source_candidate()
            .with_context(|| format!("{name}: staged source candidate"))?;
        let oversized: Vec<_> = job
            .crops
            .iter()
            .filter(|c| c.loc_text.len() > MAX_CROP_TEXT)
            .map(|c| {
                format!(
                    "crop {} {:?}: loc_text is {} UTF-8 bytes, over the {MAX_CROP_TEXT}-byte limit; sha256={}",
                    c.id, c.rect, c.loc_text.len(), usnm_ocr_contract::boinc::sha256(c.loc_text.as_bytes())
                )
            })
            .collect();
        if !oversized.is_empty() {
            // Evidence is not a publishable qwen.json. Keep the exact candidate
            // and source before the terminal marker makes retries skip this page.
            atomic(
                &unit.join("rejected-qwen.json"),
                &serde_json::to_vec_pretty(&job)?,
            )?;
            atomic(&unit.join(crate::quality::ALTO_FILE), &alto)?;
            atomic(&unit.join(crate::quality::JOB_FILE), &quality_bytes)?;
            let why = format!(
                "{}: {}\nquality.json sha256={}; loc.xml sha256={}; page.jpg sha256={}\n",
                job.doc_id,
                oversized.join("; "),
                sha256(&quality_bytes),
                quality.inputs.alto.sha256,
                quality.inputs.page.sha256,
            );
            eprintln!("{why}marked {TOO_LARGE}; source text retained without truncation");
            atomic(&unit.join(TOO_LARGE), why.as_bytes())?;
            summary.too_large += 1;
            continue;
        }
        job.validate()
            .with_context(|| format!("{name}: staged job"))?;
        if publish(&unit, &job)? {
            summary.staged += 1;
        } else {
            summary.too_large += 1;
        }
    }
    if let Some(held) = &bundling {
        let (bundles, too_large) = pack_bundles(
            &page_dir,
            &units_dir,
            bundle_size,
            opts.page_records.as_deref(),
            opts.max_pages.saturating_sub(summary.staged),
            Hold {
                secs: opts.max_hold_secs,
                now: std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)?
                    .as_secs(),
            },
            opts.precut,
            held,
        )?;
        summary.bundles = bundles;
        summary.too_large += too_large;
    }
    Ok(summary)
}

/// Writes a staged page's `qwen.json`, or, when that would pass
/// `STAGE_MAX_JOB_JSON`, keeps it as `rejected-qwen.json` and marks the page
/// `too_large`: as for an oversized crop text, the evidence is the page's
/// disposition for the feed. Returns whether the job was written. Staging
/// calls it only for a unit with no `qwen.json`, `no_crops` or `too_large`
/// yet, and it refuses a unit with any of them (`submitted` comes only after
/// a `qwen.json`). The one file it writes over is a `rejected-qwen.json`
/// with no marker beside it, left by a run stopped between the two writes:
/// it writes the evidence again, then the marker.
pub(super) fn publish(unit: &Path, job: &Job) -> anyhow::Result<bool> {
    ensure!(
        ![JOB_FILE, "no_crops", TOO_LARGE]
            .iter()
            .any(|f| unit.join(f).exists()),
        "{}: already staged",
        unit.display()
    );
    check_deadlines(job.cpu_timeout_secs, job.gpu_timeout_secs)?;
    let json = serde_json::to_vec_pretty(job)?;
    if json.len() > STAGE_MAX_JOB_JSON {
        atomic(&unit.join("rejected-qwen.json"), &json)?;
        mark_too_large(unit, &job.doc_id, "qwen.json", json.len())?;
        return Ok(false);
    }
    atomic(&unit.join(JOB_FILE), &json)?;
    Ok(true)
}

/// Refuses a time limit over [`STAGE_MAX_DEADLINE_SECS`] on either kind of device: the contract
/// allows more, but app versions up to 1.23 refuse it and `submit` stops at it.
fn check_deadlines(cpu: u32, gpu: u32) -> anyhow::Result<()> {
    for (device, secs) in [("CPU", cpu), ("GPU", gpu)] {
        ensure!(
            secs <= STAGE_MAX_DEADLINE_SECS,
            "the {device} time limit of {secs} s is over the {STAGE_MAX_DEADLINE_SECS} s a staged \
             unit may have"
        );
    }
    Ok(())
}

/// Marks a staged page `too_large`: its `qwen.json` (`what`) would be `len`
/// bytes, over the `STAGE_MAX_JOB_JSON` submit and the workers read it with.
pub(super) fn mark_too_large(
    unit: &Path,
    doc_id: &str,
    what: &str,
    len: usize,
) -> anyhow::Result<()> {
    let why = format!("{what} would be {len} bytes, over the {STAGE_MAX_JOB_JSON}-byte limit");
    eprintln!("{doc_id}: {why}; marked {TOO_LARGE}");
    atomic(&unit.join(TOO_LARGE), format!("{why}\n").as_bytes())
}

/// Packs any staged single-page units in `page_dir` that are not yet present in
/// a bundle under `units_dir` into multi-page bundle units of up to
/// `bundle_size` pages, each within `MAX_BUNDLE_SCAN` and `STAGE_MAX_BUNDLE_CROPS`,
/// with its `qwen.json` as written within `STAGE_MAX_JOB_JSON` (the limit submit and
/// the workers read it with) and its longest possible `readings.json` within
/// `STAGE_MAX_READINGS` (the limit the output upload and the validator allow). A
/// page whose one-page bundle would not fit gets a `too_large` marker and is
/// never published. With `page_records`, a page every bundle of which was
/// settled under `page-v1` with that page disagreed is packed again, into at
/// most [`MAX_PAGE_ATTEMPTS`] bundles in all; a bundle holding exactly the
/// pages of an earlier one would be that unit again, so it waits for other
/// pages. Returns the bundles written and the pages marked.
pub(super) fn bundle_lock(units_dir: &Path) -> anyhow::Result<PathBuf> {
    Ok(units_dir
        .parent()
        .context("units directory has no root")?
        .join(".bundle-lock"))
}

#[allow(clippy::too_many_arguments)]
fn pack_bundles(
    page_dir: &Path,
    units_dir: &Path,
    bundle_size: usize,
    page_records: Option<&Path>,
    // The most pages packed again in this call, so a run publishes no more
    // pages than it was admitted for.
    retry_budget: usize,
    hold: Hold,
    // Ship each new bundle's crops cut ahead, in this format (`Options::precut`).
    precut: Option<SnippetFormat>,
    // The root's bundle lock (see `run`), held for the whole call.
    _held: &crate::Lock,
) -> anyhow::Result<(usize, usize)> {
    let mut bundled_docs = BTreeSet::new();
    // With page records only: each bundle once, and the bundles holding
    // each page by index, for retries.
    let mut bundles: Vec<(PathBuf, Job)> = Vec::new();
    let mut holders: BTreeMap<String, Vec<usize>> = BTreeMap::new();
    let mut existing_sets: BTreeSet<Vec<String>> = BTreeSet::new();
    let mut single_docs = BTreeSet::new();
    let mut existing_bundles = 0usize;
    if units_dir.exists() {
        for entry in std::fs::read_dir(units_dir)?.filter_map(|e| e.ok()) {
            let p = entry.path();
            // A bundle a crashed run left without its `qwen.json` keeps
            // its number: the next is never reused.
            let partial = !p.join(JOB_FILE).exists()
                && p.is_dir()
                && p.file_name()
                    .and_then(|n| n.to_str())
                    .is_some_and(|n| n.starts_with("bundle-"));
            if partial {
                existing_bundles += 1;
            } else if p.join(JOB_FILE).exists() {
                existing_bundles += 1;
                if let Ok(job) =
                    serde_json::from_slice::<Job>(&read(&p.join(JOB_FILE), STAGE_MAX_JOB_JSON)?)
                {
                    if job.pages.is_empty() {
                        // A page with a single-page unit is never retried here.
                        bundled_docs.insert(job.doc_id.clone());
                        single_docs.insert(job.doc_id.clone());
                    } else {
                        let docs: Vec<String> =
                            job.pages.iter().map(|bp| bp.doc_id.clone()).collect();
                        for doc in &docs {
                            bundled_docs.insert(doc.clone());
                        }
                        let mut set = docs.clone();
                        set.sort_unstable();
                        existing_sets.insert(set);
                        if page_records.is_some() {
                            for doc in docs {
                                holders.entry(doc).or_default().push(bundles.len());
                            }
                            bundles.push((p.clone(), job));
                        }
                    }
                }
            }
        }
    }
    let retry = match page_records {
        Some(dir) => {
            holders.retain(|doc, _| !single_docs.contains(doc));
            // A retry already held from an earlier run was counted then; only new ones
            // take this run's budget.
            let (held, new): (BTreeSet<String>, BTreeSet<String>) =
                retry_pages(units_dir, dir, &bundles, &holders)?
                    .into_iter()
                    .partition(|doc| page_dir.join(doc).join(HELD_FILE).exists());
            held.into_iter()
                .chain(new.into_iter().take(retry_budget))
                .collect()
        }
        None => BTreeSet::new(),
    };
    let mut candidates: Vec<PathBuf> = std::fs::read_dir(page_dir)?
        .filter_map(|e| e.ok())
        .map(|e| e.path())
        // A page's directory is named after it, so a bundled page needs no file checks or read.
        .filter(|p| {
            p.file_name()
                .and_then(|n| n.to_str())
                .is_none_or(|doc| !bundled_docs.contains(doc) || retry.contains(doc))
        })
        .filter(|p| p.join(JOB_FILE).exists() && !p.join(TOO_LARGE).exists())
        .collect();
    candidates.sort();
    let mut unbundled: Vec<(String, PathBuf, Job)> = Vec::new();
    for p in candidates {
        let pj: Job = serde_json::from_slice(&read(&p.join(JOB_FILE), STAGE_MAX_JOB_JSON)?)
            .with_context(|| format!("reading {}/qwen.json", p.display()))?;
        if !bundled_docs.contains(&pj.doc_id) || retry.contains(&pj.doc_id) {
            unbundled.push((settings_key(&pj)?, p, pj));
        }
    }
    // Pages left from a run with other settings (engine, deadlines, token
    // allowance) are grouped apart: a bundle runs with one set of settings.
    unbundled.sort_by(|a, b| (&a.0, &a.1).cmp(&(&b.0, &b.1)));
    let mut created = 0usize;
    let mut too_large = 0usize;
    let mut chunk_dirs: Vec<PathBuf> = Vec::new();
    let mut chunk_jobs: Vec<Job> = Vec::new();
    let mut scan_bytes = 0usize;
    let mut crop_count = 0usize;
    let mut flush = |dirs: &mut Vec<PathBuf>, jobs: &mut Vec<Job>| -> anyhow::Result<()> {
        if dirs.is_empty() {
            return Ok(());
        }
        let mut docs: Vec<String> = jobs.iter().map(|j| j.doc_id.clone()).collect();
        docs.sort_unstable();
        if existing_sets.contains(&docs) {
            // The same pages again would be the same job and workunit.
            dirs.clear();
            jobs.clear();
            return Ok(());
        }
        created += 1;
        let first_doc = dirs[0]
            .file_name()
            .and_then(|n| n.to_str())
            .unwrap_or("bundle");
        let idx = existing_bundles + created;
        let dir = units_dir.join(format!("bundle-{idx:05}-{first_doc}"));
        write_bundle_with(&dir, dirs, &[], precut)?;
        for d in dirs.iter() {
            // Bundled now, so no longer held. Only once the bundle is written, so a run that
            // stops before leaves the pages marked for the idle drain to find.
            match std::fs::remove_file(d.join(HELD_FILE)) {
                Err(e) if e.kind() != std::io::ErrorKind::NotFound => return Err(e.into()),
                _ => {}
            }
        }
        dirs.clear();
        jobs.clear();
        Ok(())
    };
    for (_, u, pj) in unbundled {
        let alone = bundle_json_len(std::slice::from_ref(&pj))?;
        if alone > STAGE_MAX_JOB_JSON {
            mark_too_large(&u, &pj.doc_id, "a one-page bundle's qwen.json", alone)?;
            too_large += 1;
            continue;
        }
        let p_len = usize::try_from(pj.input.bytes).unwrap_or(usize::MAX);
        let mut fits = chunk_jobs.len() < bundle_size
            && scan_bytes.saturating_add(p_len) <= MAX_BUNDLE_SCAN
            && crop_count + pj.crops.len() <= STAGE_MAX_BUNDLE_CROPS
            && chunk_jobs.first().is_none_or(|f| same_settings(f, &pj));
        if fits && !chunk_jobs.is_empty() {
            chunk_jobs.push(pj.clone());
            fits = bundle_json_len(&chunk_jobs)? <= STAGE_MAX_JOB_JSON
                && longest_readings_len(&chunk_jobs)? <= STAGE_MAX_READINGS;
            chunk_jobs.pop();
        }
        if !fits {
            flush(&mut chunk_dirs, &mut chunk_jobs)?;
            scan_bytes = 0;
            crop_count = 0;
        }
        scan_bytes = scan_bytes.saturating_add(p_len);
        crop_count += pj.crops.len();
        chunk_dirs.push(u);
        chunk_jobs.push(pj);
    }
    let under_filled = !chunk_jobs.is_empty()
        && 2 * chunk_jobs.len() < bundle_size
        && 2 * crop_count < STAGE_MAX_BUNDLE_CROPS;
    if hold.secs > 0 && under_filled && !hold.expired(&chunk_dirs)? {
        return Ok((created, too_large));
    }
    flush(&mut chunk_dirs, &mut chunk_jobs)?;
    Ok((created, too_large))
}

/// How long `pack_bundles` holds an under-filled last bundle, and the time.
#[derive(Debug, Clone, Copy)]
pub(crate) struct Hold {
    pub secs: u64,
    pub now: u64,
}

impl Hold {
    /// Marks every page of the held bundle that is not marked yet and says
    /// whether the longest-held page has waited `secs`. A marker that can't
    /// be read counts as held from now.
    fn expired(&self, dirs: &[PathBuf]) -> anyhow::Result<bool> {
        let mut oldest = self.now;
        for d in dirs {
            let marker = d.join(HELD_FILE);
            let since = std::fs::read_to_string(&marker)
                .ok()
                .and_then(|t| t.trim().parse::<u64>().ok());
            match since {
                Some(t) => oldest = oldest.min(t),
                None => atomic(&marker, format!("{}\n", self.now).as_bytes())?,
            }
        }
        Ok(self.now.saturating_sub(oldest) >= self.secs)
    }
}

/// The pages to pack again (#1435), in doc order: each page held only by
/// bundles, fewer than [`MAX_PAGE_ATTEMPTS`], every one of which a `page-v1`
/// pair settled (`unit-verdict.json`) while the page ledger does not call the
/// page `accepted` there: `disagreed`, or `pending` because no record of it
/// counts, which no later pair of a settled unit will write. A page in an
/// unsettled bundle waits; an accepted one is done.
fn retry_pages(
    units_dir: &Path,
    page_records: &Path,
    bundles: &[(PathBuf, Job)],
    holders: &BTreeMap<String, Vec<usize>>,
) -> anyhow::Result<BTreeSet<String>> {
    let root = units_dir.parent().context("units directory has no root")?;
    let mut statuses: BTreeMap<PathBuf, BTreeMap<String, &'static str>> = BTreeMap::new();
    let mut out = BTreeSet::new();
    for (doc, held) in holders {
        if held.is_empty() || held.len() >= MAX_PAGE_ATTEMPTS {
            continue;
        }
        let mut all_disagreed = true;
        for (unit, job) in held.iter().map(|&i| &bundles[i]) {
            let settled = page_records
                .join(&job.id)
                .join(super::validate::UNIT_VERDICT_FILE)
                .is_file();
            if !settled {
                all_disagreed = false;
                break;
            }
            if !statuses.contains_key(unit) {
                let pages = super::ledger::unit_pages(root, unit, job, page_records)?
                    .into_iter()
                    .map(|p| (p.doc_id, p.status))
                    .collect();
                statuses.insert(unit.clone(), pages);
            }
            if !matches!(
                statuses[unit].get(doc).copied(),
                Some(super::ledger::DISAGREED | super::ledger::PENDING)
            ) {
                all_disagreed = false;
                break;
            }
        }
        if all_disagreed {
            out.insert(doc.clone());
        }
    }
    Ok(out)
}

/// The crops of a page: LoC's ALTO in the image's pixels, the recipe's
/// selection, LoC's text in each box.
pub fn cut(page: &[u8], alto: &[u8], seed: u64, k: u32) -> anyhow::Result<Vec<Crop>> {
    cut_with(page, alto, seed, k, crops::WidthRule::default())
}

/// [`cut`] with the line-width rule `rule`.
pub fn cut_with(
    page: &[u8],
    alto: &[u8],
    seed: u64,
    k: u32,
    rule: crops::WidthRule,
) -> anyhow::Result<Vec<Crop>> {
    let (w, h) = image::load_from_memory(page)
        .context("decoding page.jpg")?
        .dimensions();
    cut_dims_with((w, h), alto, seed, k, rule)
}

/// [`cut`] for a page of `(width, height)` pixels: the recipe needs only
/// the size, so collect can cut from a bundle's `dims.json` (#1743).
pub fn cut_dims(dims: (u32, u32), alto: &[u8], seed: u64, k: u32) -> anyhow::Result<Vec<Crop>> {
    cut_dims_with(dims, alto, seed, k, crops::WidthRule::default())
}

/// [`cut_dims`] with the line-width rule `rule`.
pub fn cut_dims_with(
    (w, h): (u32, u32),
    alto: &[u8],
    seed: u64,
    k: u32,
    rule: crops::WidthRule,
) -> anyhow::Result<Vec<Crop>> {
    let parsed = crate::quality::parse_alto(alto, f64::from(w), f64::from(h))?;
    Ok(crops::select_with(&parsed, seed, k as usize, rule)
        .into_iter()
        .map(|c| Crop {
            rect: c.rect,
            id: c.id,
            loc_text: crops::text_in_box(&parsed, c.rect),
            stratum: c.stratum,
        })
        .collect())
}

/// Writes a unit from a local page and ALTO, for checking a host or the
/// image without LoC or BOINC: `dir` gets `page.jpg` and `qwen.json`, and
/// `usnm-boinc work --dir <dir>` then runs it.
#[allow(clippy::too_many_arguments)]
pub fn local_unit(
    image: &Path,
    alto: &Path,
    dir: &Path,
    engine: Engine,
    seed: u64,
    k: u32,
    timeout_secs: u32,
    max_tokens_per_1000px2: u32,
) -> anyhow::Result<Job> {
    check_deadlines(timeout_secs, timeout_secs)?;
    let bytes = read(image, MAX_SCAN)?;
    let alto = read(alto, MAX_ALTO)?;
    let crops = cut(&bytes, &alto, seed, k)?;
    ensure!(!crops.is_empty(), "the ALTO has no line the recipe can cut");
    std::fs::create_dir_all(dir)?;
    atomic(&dir.join(PAGE_FILE), &bytes)?;
    let mut job = Job {
        v: VERSION,
        id: String::new(),
        cpu_timeout_secs: timeout_secs,
        crops,
        doc_id: "local".into(),
        engine,
        gpu_timeout_secs: timeout_secs,
        group: "local".into(),
        input: Input::of(&bytes, "local:page.jpg"),
        language: "und".into(),
        max_tokens_per_1000px2,
        pages: vec![],
        prompt_version: PROMPT_VERSION,
        model: None,
        page_mode: None,
        precut: None,
    };
    job.id = job.identity()?;
    job.validate()?;
    atomic(&dir.join(JOB_FILE), &serde_json::to_vec_pretty(&job)?)?;
    Ok(job)
}

/// Refuses a page already staged in this root for another reader: a
/// different pinned model, or a different request version where either is
/// Xiaomi-OCR-0's. Skipping it would leave the page unread by the reader
/// asked for. Qwen roots restaged at another unpinned request version keep
/// skipping their staged pages, as they always have.
fn check_same_reader(unit: &Path, opts: &Options) -> anyhow::Result<()> {
    let path = unit.join(JOB_FILE);
    if !path.is_file() {
        return Ok(());
    }
    let xiaomi = |v: u32| v == usnm_ocr_contract::qwen::PROMPT_VERSION_XIAOMI;
    let job: Job = match serde_json::from_slice(&read(&path, STAGE_MAX_JOB_JSON)?) {
        Ok(job) => job,
        // Legacy evidence that isn't a job keeps being skipped by an unpinned Qwen run; a
        // pinned or version 5 run can't tell whose it is, so it refuses.
        Err(_) if opts.model.is_none() && !xiaomi(opts.prompt_version) => return Ok(()),
        Err(e) => {
            return Err(e).with_context(|| {
                format!(
                    "{}: staged qwen.json is not a job; stage each reader into its own --root",
                    unit.display()
                )
            })
        }
    };
    let other_version = job.prompt_version != opts.prompt_version
        && (xiaomi(job.prompt_version) || xiaomi(opts.prompt_version));
    ensure!(
        job.model == opts.model && !other_version,
        "{}: staged for model {:?} at request version {}, not {:?} at {}; stage each reader into its own --root",
        unit.display(),
        job.model,
        job.prompt_version,
        opts.model,
        opts.prompt_version
    );
    Ok(())
}

/// Whether `a` and `b` share the settings a bundle runs every page with
/// (taken from its first page): the engine, deadlines and token allowance.
///
/// A page-mode page (#1998) has a deadline of its own, from its LoC text; a bundle's is the
/// sum of its pages', so only the page-mode flag has to match there.
pub(super) fn same_settings(a: &Job, b: &Job) -> bool {
    let page_mode = a.page_mode.is_some();
    page_mode == b.page_mode.is_some()
        && a.v == b.v
        && a.engine == b.engine
        && (page_mode
            || (a.gpu_timeout_secs == b.gpu_timeout_secs
                && a.cpu_timeout_secs == b.cpu_timeout_secs))
        && a.max_tokens_per_1000px2 == b.max_tokens_per_1000px2
        && a.prompt_version == b.prompt_version
        && a.model == b.model
}

/// [`same_settings`] as a sort key.
fn settings_key(j: &Job) -> anyhow::Result<String> {
    let key = serde_json::to_string(&(
        j.v,
        &j.engine,
        j.gpu_timeout_secs,
        j.cpu_timeout_secs,
        j.max_tokens_per_1000px2,
        j.prompt_version,
    ))?;
    // Unpinned pages keep the key they always had.
    Ok(match &j.model {
        Some(model) => format!("{key}{}", serde_json::to_string(model)?),
        None => key,
    })
}

/// The bundle job for `pages` (staged single-page jobs, in bundle order),
/// whose JPEGs lie end to end in that order in the `page.jpg` that `blob`
/// describes. Each page's slice is its own job's input at its offset.
pub(super) fn bundle_job(pages: &[Job], blob: Input) -> anyhow::Result<Job> {
    let first = pages.first().context("a qwen bundle needs a page")?;
    let mut offset = 0u64;
    let mut bundle_pages = Vec::with_capacity(pages.len());
    let mut crops = Vec::new();
    for pj in pages {
        for c in &pj.crops {
            crops.push(Crop {
                rect: c.rect,
                id: format!("{}:{}", pj.doc_id, c.id),
                loc_text: c.loc_text.clone(),
                stratum: c.stratum.clone(),
            });
        }
        bundle_pages.push(BundlePage {
            crops: pj.crops.clone(),
            doc_id: pj.doc_id.clone(),
            group: pj.group.clone(),
            input: BundleSlice {
                bytes: pj.input.bytes,
                offset,
                sha256: pj.input.sha256.clone(),
                source: pj.input.source.clone(),
            },
            language: pj.language.clone(),
        });
        offset = offset
            .checked_add(pj.input.bytes)
            .context("bundle page.jpg size overflow")?;
    }
    // Page-mode regions are listed like the crops: every page's, under `<doc_id>:<id>`, and
    // the deadline is the pages' own, summed.
    let page_mode = first.page_mode.as_ref().map(|_| PageMode {
        regions: pages
            .iter()
            .flat_map(|pj| {
                pj.page_mode.iter().flat_map(|pm| {
                    pm.regions.iter().map(|r| Region {
                        id: format!("{}:{}", pj.doc_id, r.id),
                        block: r.block.clone(),
                        lines: r.lines.clone(),
                    })
                })
            })
            .collect(),
        slots: None,
    });
    let (cpu_timeout_secs, gpu_timeout_secs) = if page_mode.is_some() {
        let sum = |f: fn(&Job) -> u32| {
            pages
                .iter()
                .fold(0u32, |n, pj| n.saturating_add(f(pj)))
                .min(STAGE_MAX_DEADLINE_SECS)
        };
        (sum(|j| j.cpu_timeout_secs), sum(|j| j.gpu_timeout_secs))
    } else {
        (
            bundle_deadline(first.cpu_timeout_secs, pages.len()),
            bundle_deadline(first.gpu_timeout_secs, pages.len()),
        )
    };
    let mut job = Job {
        v: VERSION,
        id: String::new(),
        cpu_timeout_secs,
        crops,
        doc_id: first.doc_id.clone(),
        engine: first.engine.clone(),
        gpu_timeout_secs,
        group: first.group.clone(),
        input: blob,
        language: first.language.clone(),
        max_tokens_per_1000px2: first.max_tokens_per_1000px2,
        pages: bundle_pages,
        prompt_version: first.prompt_version,
        model: first.model.clone(),
        page_mode,
        precut: None,
    };
    job.id = job.identity()?;
    Ok(job)
}

/// A bundle's deadline: each page's own deadline, once per page, up to the
/// longest a staged unit may have ([`STAGE_MAX_DEADLINE_SECS`]).
pub fn bundle_deadline(per_page_secs: u32, pages: usize) -> u32 {
    let pages = u32::try_from(pages.max(1)).unwrap_or(u32::MAX);
    per_page_secs
        .saturating_mul(pages)
        .min(STAGE_MAX_DEADLINE_SECS)
}

/// The size of the `qwen.json` a bundle of `pages` would be written as,
/// without reading a page: the blob's checksum is a placeholder of the same
/// length as the real one.
pub(super) fn bundle_json_len(pages: &[Job]) -> anyhow::Result<usize> {
    let bytes = pages
        .iter()
        .try_fold(0u64, |n, p| n.checked_add(p.input.bytes))
        .context("bundle page.jpg size overflow")?;
    let blob = Input {
        bytes,
        sha256: "0".repeat(64),
        source: BUNDLE_SOURCE.to_owned(),
    };
    Ok(serde_json::to_vec_pretty(&bundle_job(pages, blob)?)?.len())
}

/// The longest `readings.json` a bundle of `pages` can produce, as the workers
/// write it: every crop read, each reading's text at its budget
/// ([`Job::reading_budget`], which the page-mode worker holds a region to) in bytes
/// that all escape to two (a cleaned reading keeps no control character but
/// newline and tab, and serde_json writes other non-ASCII text unescaped), the
/// largest time and token count, the longest device, model and outcome
/// names, and [`READINGS_DIAG_RESERVE`] for the run's `diag` facts.
pub(super) fn longest_readings_len(pages: &[Job]) -> anyhow::Result<usize> {
    let first = pages.first().context("a qwen bundle needs a page")?;
    // The texts are counted, not built: a large unit's would take tens of MB.
    let texts: usize = pages
        .iter()
        .flat_map(|p| p.crops.iter().map(|c| 2 * p.reading_budget(c)))
        .sum();
    let readings = Readings {
        refused: Vec::new(),
        v: VERSION,
        job_id: "0".repeat(64),
        device: "vulkan".into(),
        diag: Default::default(),
        model: first
            .engine
            .models
            .iter()
            .map(|m| m.name.clone())
            .max_by_key(String::len),
        outcome: Outcome::UnitError,
        prompt_version: PROMPT_VERSION,
        readings: pages
            .iter()
            .flat_map(|p| {
                p.crops.iter().map(|c| Reading {
                    id: format!("{}:{}", p.doc_id, c.id),
                    ms: u64::MAX,
                    text: String::new(),
                    tokens: u32::MAX,
                })
            })
            .collect(),
    };
    Ok(serde_json::to_vec_pretty(&readings)?.len() + texts + READINGS_DIAG_RESERVE)
}

/// Packs `page_units` (1 to [`MAX_BUNDLE_PAGES`] staged single-page `usnm_qwen`
/// unit directories) into a single multi-page bundle unit directory `dir`.
/// Nothing is written unless the bundle's `page.jpg` and `qwen.json` are
/// within the limits the workers read them with.
pub fn write_bundle(dir: &Path, page_units: &[PathBuf]) -> anyhow::Result<Job> {
    write_bundle_with(dir, page_units, &[], None)
}

/// [`write_bundle`], also writing `extra` files into the bundle directory before its
/// `qwen.json`, so a unit is never visible without them. With `precut`, the bundle ships its
/// crops cut ahead in that format when that is smaller (see [`cut_ahead`]); its membership
/// names the pages the same either way.
pub(super) fn write_bundle_with(
    dir: &Path,
    page_units: &[PathBuf],
    extra: &[(&str, Vec<u8>)],
    precut: Option<SnippetFormat>,
) -> anyhow::Result<Job> {
    ensure!(
        !page_units.is_empty() && page_units.len() <= MAX_BUNDLE_PAGES,
        "a qwen bundle requires 1 to {MAX_BUNDLE_PAGES} page units"
    );
    let mut page_blob = Vec::new();
    let mut jobs = Vec::with_capacity(page_units.len());
    let mut members = Vec::with_capacity(page_units.len());
    for u_dir in page_units {
        let job_bytes = read(&u_dir.join(JOB_FILE), STAGE_MAX_JOB_JSON)?;
        let pj: Job = serde_json::from_slice(&job_bytes)
            .with_context(|| format!("reading {}/qwen.json", u_dir.display()))?;
        pj.validate()?;
        ensure!(
            pj.pages.is_empty(),
            "{} is already a multi-page bundle",
            u_dir.display()
        );
        let p_bytes = read(&u_dir.join(PAGE_FILE), MAX_SCAN)?;
        ensure!(
            pj.input.matches(&p_bytes),
            "{}: page.jpg checksum mismatch",
            pj.doc_id
        );
        if let Some(first) = jobs.first() {
            ensure!(
                same_settings(first, &pj),
                "{}: staged with other engine, deadline or token settings than {}",
                pj.doc_id,
                first.doc_id
            );
        }
        members.push(Member {
            doc_id: pj.doc_id.clone(),
            unit: u_dir
                .file_name()
                .and_then(|n| n.to_str())
                .context("page unit directory name")?
                .to_owned(),
            job_id: pj.id.clone(),
            job_sha256: sha256(&job_bytes),
            page_sha256: pj.input.sha256.clone(),
            offset: page_blob.len() as u64,
            bytes: pj.input.bytes,
        });
        page_blob.extend_from_slice(&p_bytes);
        jobs.push(pj);
    }
    ensure!(
        page_blob.len() <= MAX_BUNDLE_SCAN,
        "bundle page.jpg over size limit"
    );
    let job = bundle_job(&jobs, Input::of(&page_blob, BUNDLE_SOURCE))?;
    let max_crops = if job.page_mode.is_some() {
        usnm_ocr_contract::qwen::MAX_PAGE_REGIONS
    } else {
        STAGE_MAX_BUNDLE_CROPS
    };
    ensure!(
        job.crops.len() <= max_crops,
        "bundle crops exceed {max_crops}"
    );
    ensure!(
        longest_readings_len(&jobs)? <= STAGE_MAX_READINGS,
        "the bundle's readings.json could pass the {STAGE_MAX_READINGS}-byte limit"
    );
    job.validate().context("staged qwen bundle job")?;
    let (job, page_blob) = match precut {
        Some(format) => cut_ahead(&job, &page_blob, format)?.unwrap_or((job, page_blob)),
        None => (job, page_blob),
    };
    let json = serde_json::to_vec_pretty(&job)?;
    ensure!(
        json.len() <= STAGE_MAX_JOB_JSON,
        "bundle qwen.json is {} bytes, over the {STAGE_MAX_JOB_JSON}-byte limit",
        json.len()
    );
    let membership = Membership {
        v: MEMBERSHIP_VERSION,
        job_id: job.id.clone(),
        page_sha256: job.input.sha256.clone(),
        pages: members,
    };
    membership.check(&job)?;
    // Claims the directory, so two staging runs never interleave one
    // bundle's page, membership and job files.
    std::fs::create_dir_all(dir.parent().context("bundle directory")?)?;
    std::fs::create_dir(dir)
        .with_context(|| format!("{} already exists: another staging run", dir.display()))?;
    atomic(&dir.join(PAGE_FILE), &page_blob)?;
    atomic(
        &dir.join(MEMBERSHIP_FILE),
        &serde_json::to_vec_pretty(&membership)?,
    )?;
    for (name, bytes) in extra {
        atomic(&dir.join(name), bytes)?;
    }
    atomic(&dir.join(JOB_FILE), &json)?;
    Ok(job)
}

/// A bundle unit's `membership.json`: which staged single-page unit each
/// of its pages came from, by that unit's job id and `qwen.json` checksum,
/// so a page kept from the bundle traces back to the page job the producer
/// audited (its page, ALTO and provenance). Written with the bundle and
/// never changed; `qwen.json` is written last.
pub const MEMBERSHIP_FILE: &str = "membership.json";
pub const MEMBERSHIP_VERSION: u32 = 1;

#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Membership {
    pub v: u32,
    /// The bundle's job id.
    pub job_id: String,
    /// The bundled `page.jpg`'s checksum.
    pub page_sha256: String,
    pub pages: Vec<Member>,
}

#[derive(Debug, Clone, PartialEq, serde::Serialize, serde::Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Member {
    pub doc_id: String,
    /// The page unit's directory name under the root's `pages/`.
    pub unit: String,
    /// The page unit's own job id and `qwen.json` checksum.
    pub job_id: String,
    pub job_sha256: String,
    pub page_sha256: String,
    pub offset: u64,
    pub bytes: u64,
}

impl Membership {
    /// Checks the manifest against the bundle job it was written with:
    /// the same job, blob and pages, in order, at the same slices.
    pub fn check(&self, job: &Job) -> anyhow::Result<()> {
        job.validate().context("membership bundle job")?;
        ensure!(
            self.v == MEMBERSHIP_VERSION,
            "unsupported membership version"
        );
        ensure!(
            self.job_id == job.id && self.page_sha256 == job.input.sha256,
            "membership is for another bundle"
        );
        ensure!(
            !job.pages.is_empty() && self.pages.len() == job.pages.len(),
            "membership lists {} pages, the bundle has {}",
            self.pages.len(),
            job.pages.len()
        );
        for (m, bp) in self.pages.iter().zip(&job.pages) {
            ensure!(
                m.doc_id == bp.doc_id
                    && m.page_sha256 == bp.input.sha256
                    && m.offset == bp.input.offset
                    && m.bytes == bp.input.bytes,
                "membership page {} does not match the bundle",
                m.doc_id
            );
            ensure!(
                usnm_ocr_contract::boinc::is_sha256(&m.job_id)
                    && usnm_ocr_contract::boinc::is_sha256(&m.job_sha256),
                "membership page {} has no job checksum",
                m.doc_id
            );
            ensure!(
                !m.unit.is_empty() && !m.unit.contains('/') && !m.unit.starts_with('.'),
                "membership page {} has a bad unit name",
                m.doc_id
            );
        }
        Ok(())
    }

    /// Checks each page against the page unit it names under `pages`
    /// (the staging root's `pages/`): that unit's `qwen.json` must still
    /// hash to the recorded checksum and be the single-page job with the
    /// recorded id, page and checksum, so members cannot trade identities.
    pub fn check_sources(&self, pages: &Path) -> anyhow::Result<()> {
        for m in &self.pages {
            let bytes = read(&pages.join(&m.unit).join(JOB_FILE), STAGE_MAX_JOB_JSON)
                .with_context(|| format!("membership page {} source unit", m.doc_id))?;
            ensure!(
                sha256(&bytes) == m.job_sha256,
                "membership page {} source job checksum differs",
                m.doc_id
            );
            let pj: Job = serde_json::from_slice(&bytes)?;
            pj.validate()
                .with_context(|| format!("membership page {} source job", m.doc_id))?;
            ensure!(
                pj.pages.is_empty()
                    && pj.id == m.job_id
                    && pj.doc_id == m.doc_id
                    && pj.input.sha256 == m.page_sha256
                    && pj.input.bytes == m.bytes,
                "membership page {} is not its source unit's job",
                m.doc_id
            );
        }
        Ok(())
    }
}

/// The synthetic check page: two lines of block capitals in a 5 by 7
/// pixel font scaled up, with an ALTO naming each word's box, so the
/// image's build check can read a line with nothing but what the image
/// holds (no font, no Python). Returns the JPEG and the ALTO.
pub fn synthetic_page() -> (Vec<u8>, String) {
    const SCALE: u32 = 8;
    const ADVANCE: u32 = 6 * SCALE;
    const LINES: [&str; 2] = ["HELLO NEWSPAPER WORLD NOW", "QUICK BROWN FOX JUMPS"];
    let (width, height) = (1400u32, 1400u32);
    let mut img = image::GrayImage::from_pixel(width, height, image::Luma([245]));
    let mut blocks = Vec::new();
    for (li, line) in LINES.iter().enumerate() {
        let y = 100 + li as u32 * 200;
        let mut words = Vec::new();
        let mut x = 60u32;
        for word in line.split(' ') {
            let x0 = x;
            for ch in word.chars() {
                for (r, row) in glyph(ch).iter().enumerate() {
                    for (c, cell) in row.bytes().enumerate() {
                        if cell == b'#' {
                            for dy in 0..SCALE {
                                for dx in 0..SCALE {
                                    img.put_pixel(
                                        x + c as u32 * SCALE + dx,
                                        y + r as u32 * SCALE + dy,
                                        image::Luma([20]),
                                    );
                                }
                            }
                        }
                    }
                }
                x += ADVANCE;
            }
            words.push((x0, y, x - SCALE, y + 7 * SCALE, word, 0.9));
            x += ADVANCE;
        }
        blocks.push(words);
    }
    let mut jpeg = std::io::Cursor::new(Vec::new());
    image::DynamicImage::ImageLuma8(img)
        .write_to(&mut jpeg, image::ImageFormat::Jpeg)
        .expect("encoding the synthetic page");
    (
        jpeg.into_inner(),
        crate::quality::alto_xml(width, height, &[blocks]),
    )
}

/// A 5 by 7 capital, rows top to bottom; anything else is blank.
fn glyph(ch: char) -> [&'static str; 7] {
    match ch {
        'A' => [
            " ### ", "#   #", "#   #", "#####", "#   #", "#   #", "#   #",
        ],
        'B' => [
            "#### ", "#   #", "#   #", "#### ", "#   #", "#   #", "#### ",
        ],
        'C' => [
            " ####", "#    ", "#    ", "#    ", "#    ", "#    ", " ####",
        ],
        'D' => [
            "#### ", "#   #", "#   #", "#   #", "#   #", "#   #", "#### ",
        ],
        'E' => [
            "#####", "#    ", "#    ", "#### ", "#    ", "#    ", "#####",
        ],
        'F' => [
            "#####", "#    ", "#    ", "#### ", "#    ", "#    ", "#    ",
        ],
        'G' => [
            " ####", "#    ", "#    ", "# ###", "#   #", "#   #", " ####",
        ],
        'H' => [
            "#   #", "#   #", "#   #", "#####", "#   #", "#   #", "#   #",
        ],
        'I' => [
            "#####", "  #  ", "  #  ", "  #  ", "  #  ", "  #  ", "#####",
        ],
        'J' => [
            "    #", "    #", "    #", "    #", "#   #", "#   #", " ### ",
        ],
        'K' => [
            "#   #", "#  # ", "# #  ", "##   ", "# #  ", "#  # ", "#   #",
        ],
        'L' => [
            "#    ", "#    ", "#    ", "#    ", "#    ", "#    ", "#####",
        ],
        'M' => [
            "#   #", "## ##", "# # #", "# # #", "#   #", "#   #", "#   #",
        ],
        'N' => [
            "#   #", "##  #", "# # #", "#  ##", "#   #", "#   #", "#   #",
        ],
        'O' => [
            " ### ", "#   #", "#   #", "#   #", "#   #", "#   #", " ### ",
        ],
        'P' => [
            "#### ", "#   #", "#   #", "#### ", "#    ", "#    ", "#    ",
        ],
        'Q' => [
            " ### ", "#   #", "#   #", "#   #", "# # #", "#  # ", " ## #",
        ],
        'R' => [
            "#### ", "#   #", "#   #", "#### ", "# #  ", "#  # ", "#   #",
        ],
        'S' => [
            " ####", "#    ", "#    ", " ### ", "    #", "    #", "#### ",
        ],
        'T' => [
            "#####", "  #  ", "  #  ", "  #  ", "  #  ", "  #  ", "  #  ",
        ],
        'U' => [
            "#   #", "#   #", "#   #", "#   #", "#   #", "#   #", " ### ",
        ],
        'V' => [
            "#   #", "#   #", "#   #", "#   #", " # # ", " # # ", "  #  ",
        ],
        'W' => [
            "#   #", "#   #", "#   #", "# # #", "# # #", "## ##", "#   #",
        ],
        'X' => [
            "#   #", "#   #", " # # ", "  #  ", " # # ", "#   #", "#   #",
        ],
        'Y' => [
            "#   #", "#   #", " # # ", "  #  ", "  #  ", "  #  ", "  #  ",
        ],
        'Z' => [
            "#####", "    #", "   # ", "  #  ", " #   ", "#    ", "#####",
        ],
        _ => ["     "; 7],
    }
}

/// Writes a unit from the synthetic page, for the image's build check.
pub fn synthetic_unit(
    dir: &Path,
    engine: Engine,
    k: u32,
    timeout_secs: u32,
    max_tokens_per_1000px2: u32,
) -> anyhow::Result<Job> {
    let (jpeg, alto) = synthetic_page();
    std::fs::create_dir_all(dir)?;
    let image = dir.join("synthetic-page.jpg");
    let alto_path = dir.join("synthetic-loc.xml");
    atomic(&image, &jpeg)?;
    atomic(&alto_path, alto.as_bytes())?;
    let job = local_unit(
        &image,
        &alto_path,
        dir,
        engine,
        522,
        k,
        timeout_secs,
        max_tokens_per_1000px2,
    )?;
    std::fs::remove_file(image)?;
    std::fs::remove_file(alto_path)?;
    Ok(job)
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    #[test]
    fn a_root_holds_one_crop_rule() {
        use crops::WidthRule::{BlockShare60, Fixed600};
        let tmp = tempfile::tempdir().unwrap();
        // A root staged before rules were recorded keeps no file and stays a
        // default-rule root.
        let legacy = tmp.path().join("legacy");
        std::fs::create_dir_all(units(&legacy).join("u1")).unwrap();
        check_crop_rule(&legacy, Fixed600).unwrap();
        assert!(!legacy.join(CROP_RULE_FILE).exists());
        assert!(check_crop_rule(&legacy, BlockShare60).is_err());
        assert!(!legacy.join(CROP_RULE_FILE).exists());
        // A fresh root records its first run's rule, the default included.
        let old = tmp.path().join("old");
        check_crop_rule(&old, Fixed600).unwrap();
        assert_eq!(
            std::fs::read_to_string(old.join(CROP_RULE_FILE)).unwrap(),
            "fixed-600\n"
        );
        assert!(check_crop_rule(&old, BlockShare60).is_err());
        let new = tmp.path().join("new");
        check_crop_rule(&new, BlockShare60).unwrap();
        assert_eq!(
            std::fs::read_to_string(new.join(CROP_RULE_FILE)).unwrap(),
            "block-share-60\n"
        );
        check_crop_rule(&new, BlockShare60).unwrap();
        assert!(check_crop_rule(&new, Fixed600).is_err());
        // A run that saw no file but finds pages a claiming run already staged
        // reads that run's rule, so it can't take the root for a legacy one.
        let claimed = tmp.path().join("claimed");
        check_crop_rule(&claimed, BlockShare60).unwrap();
        std::fs::create_dir_all(units(&claimed).join("u1")).unwrap();
        assert!(check_crop_rule(&claimed, Fixed600).is_err());
        // No temporary file is left behind.
        assert!(std::fs::read_dir(&new).unwrap().all(|e| !e
            .unwrap()
            .file_name()
            .to_string_lossy()
            .starts_with('.')));
    }

    #[test]
    fn a_root_holds_one_crop_resolution() {
        let tmp = tempfile::tempdir().unwrap();
        // A root staged before resolutions were recorded is a half root.
        let legacy = tmp.path().join("legacy");
        std::fs::create_dir_all(units(&legacy).join("u1")).unwrap();
        assert_eq!(root_crop_res(&legacy).unwrap(), CropRes::Half);
        check_crop_res(&legacy, CropRes::Half).unwrap();
        assert!(check_crop_res(&legacy, CropRes::Full).is_err());
        assert!(!legacy.join(CROP_RES_FILE).exists());
        // A fresh root records its first run's resolution and refuses the other.
        let full = tmp.path().join("full");
        check_crop_res(&full, CropRes::Full).unwrap();
        assert_eq!(
            std::fs::read_to_string(full.join(CROP_RES_FILE)).unwrap(),
            "full\n"
        );
        assert_eq!(root_crop_res(&full).unwrap(), CropRes::Full);
        check_crop_res(&full, CropRes::Full).unwrap();
        assert!(check_crop_res(&full, CropRes::Half).is_err());
        let half = tmp.path().join("half");
        check_crop_res(&half, CropRes::Half).unwrap();
        assert_eq!(root_crop_res(&half).unwrap(), CropRes::Half);
        assert!(check_crop_res(&half, CropRes::Full).is_err());
        // An unknown recorded value is an error, never a guess.
        std::fs::write(half.join(CROP_RES_FILE), "quarter\n").unwrap();
        assert!(root_crop_res(&half).is_err());
    }

    #[test]
    fn two_runs_on_a_fresh_root_cannot_mix_crop_rules() {
        use crops::WidthRule::{BlockShare60, Fixed600};
        // Two runs start on one fresh root at once with different rules:
        // exactly one claims it, and the other is refused.
        for _ in 0..20 {
            let tmp = tempfile::tempdir().unwrap();
            let root = tmp.path().join("root");
            let a = {
                let root = root.clone();
                std::thread::spawn(move || check_crop_rule(&root, Fixed600).is_ok())
            };
            let b = {
                let root = root.clone();
                std::thread::spawn(move || check_crop_rule(&root, BlockShare60).is_ok())
            };
            let (a, b) = (a.join().unwrap(), b.join().unwrap());
            assert!(
                a ^ b,
                "exactly one rule may claim a fresh root (fixed-600 {a}, block-share-60 {b})"
            );
            let recorded = std::fs::read_to_string(root.join(CROP_RULE_FILE)).unwrap();
            assert_eq!(
                recorded.trim(),
                if a { "fixed-600" } else { "block-share-60" }
            );
        }
    }

    pub(crate) fn engine() -> Engine {
        Engine {
            image: format!("sha256:{}", "a".repeat(64)),
            llama: format!("sha256:{}", "b".repeat(64)),
            models: super::super::default_models(),
            weights: format!("sha256:{}", "c".repeat(64)),
        }
    }

    fn bind_source(root: &Path, unit: &Path) -> PathBuf {
        let job_path = unit.join(crate::quality::JOB_FILE);
        let mut job: QualityJob =
            serde_json::from_slice(&std::fs::read(&job_path).unwrap()).unwrap();
        job.doc_id = unit.file_name().unwrap().to_str().unwrap().into();
        job.id = job.identity().unwrap();
        atomic(&job_path, &serde_json::to_vec(&job).unwrap()).unwrap();
        let binding = serde_json::json!({
            "schema": 1,
            "source": {
                "doc_id": job.doc_id, "batch": "xx_test", "batch_version": 1,
                "bytes": 12, "sha256": "a".repeat(64),
            },
            "jpeg": {"bytes": job.inputs.page.bytes, "sha256": job.inputs.page.sha256},
        });
        let path = root
            .join("texts")
            .join(format!("{}.image-provenance.json", job.doc_id));
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        atomic(&path, &serde_json::to_vec(&binding).unwrap()).unwrap();
        path
    }

    #[test]
    fn local_unit_cuts_crops_from_the_alto() {
        let tmp = tempfile::tempdir().unwrap();
        let unit = tmp.path().join("q");
        crate::quality::work::tests::unit(&unit);
        let j = local_unit(
            &unit.join("page.jpg"),
            &unit.join("loc.xml"),
            &tmp.path().join("u"),
            engine(),
            522,
            4,
            600,
            4,
        )
        .unwrap();
        assert_eq!(j.crops.len(), 2);
        assert!(j.crops[0].loc_text.contains("mayor") || j.crops[1].loc_text.contains("mayor"));
        assert!(tmp.path().join("u/qwen.json").exists());
        let slow = tmp.path().join("slow");
        let e = local_unit(
            &unit.join("page.jpg"),
            &unit.join("loc.xml"),
            &slow,
            engine(),
            522,
            4,
            14_401,
            4,
        )
        .unwrap_err()
        .to_string();
        assert!(e.contains("14401 s"), "{e}");
        assert!(!slow.exists());
        let again = cut(
            &std::fs::read(unit.join("page.jpg")).unwrap(),
            &std::fs::read(unit.join("loc.xml")).unwrap(),
            522,
            4,
        )
        .unwrap();
        assert_eq!(again, j.crops);
    }

    #[test]
    fn a_job_over_the_manifest_limit_is_kept_as_evidence() {
        let tmp = tempfile::tempdir().unwrap();
        let source = tmp.path().join("q");
        crate::quality::work::tests::unit(&source);
        let mut job = local_unit(
            &source.join("page.jpg"),
            &source.join("loc.xml"),
            &tmp.path().join("u"),
            engine(),
            522,
            4,
            600,
            4,
        )
        .unwrap();
        let crop = job.crops[0].clone();
        // Every crop text within its limit, the page's qwen.json over its own.
        job.crops = (0..usnm_ocr_contract::qwen::MAX_CROPS)
            .map(|n| Crop {
                id: format!("c{n:02}"),
                loc_text: "\"".repeat(MAX_CROP_TEXT),
                ..crop.clone()
            })
            .collect();
        job.id = job.identity().unwrap();
        job.validate().unwrap();
        let unit = tmp.path().join("big");
        std::fs::create_dir(&unit).unwrap();
        assert!(!publish(&unit, &job).unwrap());
        let evidence = std::fs::read(unit.join("rejected-qwen.json")).unwrap();
        assert!(evidence.len() > STAGE_MAX_JOB_JSON);
        assert_eq!(serde_json::from_slice::<Job>(&evidence).unwrap(), job);
        assert!(unit.join(TOO_LARGE).exists() && !unit.join(JOB_FILE).exists());
        // Nor is a job with a longer time limit on either device than a staged unit may have.
        for (cpu, gpu) in [(14_401, 600), (600, 18_000)] {
            let mut slow = job.clone();
            (slow.cpu_timeout_secs, slow.gpu_timeout_secs) = (cpu, gpu);
            let dir = tmp.path().join(format!("slow-{cpu}"));
            std::fs::create_dir(&dir).unwrap();
            let e = publish(&dir, &slow).unwrap_err().to_string();
            assert!(e.contains(&format!("{} s", cpu.max(gpu))), "{e}");
            assert_eq!(std::fs::read_dir(&dir).unwrap().count(), 0);
        }
        // A unit already staged is refused, never written over.
        assert!(publish(&unit, &job).is_err());
        assert_eq!(
            std::fs::read(unit.join("rejected-qwen.json")).unwrap(),
            evidence
        );
        let staged = tmp.path().join("staged");
        std::fs::create_dir(&staged).unwrap();
        std::fs::write(staged.join(JOB_FILE), b"{}").unwrap();
        assert!(publish(&staged, &job).is_err());
        assert_eq!(std::fs::read(staged.join(JOB_FILE)).unwrap(), b"{}");
        assert!(!staged.join(TOO_LARGE).exists());
        // A run stopped between the evidence and its marker is finished.
        std::fs::remove_file(unit.join(TOO_LARGE)).unwrap();
        assert!(!publish(&unit, &job).unwrap());
        assert!(unit.join(TOO_LARGE).exists() && !unit.join(JOB_FILE).exists());
    }

    #[tokio::test]
    async fn stages_the_request_version_it_is_given() {
        let tmp = tempfile::tempdir().unwrap();
        let qroot = tmp.path().join("quality");
        let unit = crate::quality::units(&qroot).join("sn83045462_1890-05-03_ed-1_seq-1");
        crate::quality::work::tests::unit(&unit);
        std::fs::write(unit.join("sample.json"), b"{}").unwrap();
        let opts = Options {
            quality_root: qroot,
            root: tmp.path().join("qwen"),
            engine: engine(),
            gpu_timeout_secs: 1800,
            cpu_timeout_secs: 7200,
            max_tokens_per_1000px2: 4,
            prompt_version: usnm_ocr_contract::qwen::PROMPT_VERSION_LOOP_GUARD,
            model: None,
            max_pages: 20,
            bundle_size: 1,
            page_records: None,
            max_hold_secs: 0,
            crop_rule: Default::default(),
            crop_res: Default::default(),
            precut: None,
        };
        // A time limit no staged unit may have is refused before anything is written.
        for (cpu, gpu) in [(7200, 18_000), (18_000, 1800)] {
            let e = run(&Options {
                cpu_timeout_secs: cpu,
                gpu_timeout_secs: gpu,
                quality_root: opts.quality_root.clone(),
                root: opts.root.clone(),
                engine: engine(),
                model: None,
                page_records: None,
                ..opts
            })
            .await
            .unwrap_err()
            .to_string();
            assert!(e.contains("18000 s"), "{e}");
            assert!(!opts.root.exists());
        }
        run(&opts).await.unwrap();
        let out = units(&opts.root).join("sn83045462_1890-05-03_ed-1_seq-1");
        let job: Job = serde_json::from_slice(&std::fs::read(out.join(JOB_FILE)).unwrap()).unwrap();
        job.validate().unwrap();
        assert_eq!(job.prompt_version, opts.prompt_version);
    }

    #[tokio::test]
    async fn stages_pinned_readers_on_the_same_crops_each_in_its_own_root() {
        let tmp = tempfile::tempdir().unwrap();
        let qroot = tmp.path().join("quality");
        let doc = "sn83045462_1890-05-03_ed-1_seq-1";
        let unit = crate::quality::units(&qroot).join(doc);
        crate::quality::work::tests::unit(&unit);
        let opts = |root: &str, model: Option<&str>| {
            let (models, prompt_version) = super::super::stage_reader(model, None).unwrap();
            Options {
                quality_root: qroot.clone(),
                root: tmp.path().join(root),
                engine: Engine { models, ..engine() },
                gpu_timeout_secs: 1800,
                cpu_timeout_secs: 7200,
                max_tokens_per_1000px2: 4,
                prompt_version,
                model: model.map(str::to_owned),
                max_pages: 20,
                bundle_size: 1,
                page_records: None,
                max_hold_secs: 0,
                crop_rule: Default::default(),
                crop_res: Default::default(),
                precut: None,
            }
        };
        let staged = |o: &Options| -> Job {
            serde_json::from_slice(&std::fs::read(units(&o.root).join(doc).join(JOB_FILE)).unwrap())
                .unwrap()
        };
        let x = opts("xiaomi", Some(super::super::XIAOMI_MODEL));
        let q8 = opts("q8", Some("qwen3-vl-8b-q4km"));
        let q2 = opts("q2", Some("qwen3-vl-2b-q8"));
        for o in [&x, &q8, &q2] {
            assert_eq!(run(o).await.unwrap().staged, 1);
        }
        let (jx, j8, j2) = (staged(&x), staged(&q8), staged(&q2));
        for j in [&jx, &j8, &j2] {
            j.validate().unwrap();
        }
        assert_eq!(
            (jx.prompt_version, jx.model.as_deref()),
            (5, Some("xiaomi-ocr-0-q8"))
        );
        assert_eq!(jx.engine.models, super::super::xiaomi_models());
        assert_eq!(j8.model.as_deref(), Some("qwen3-vl-8b-q4km"));
        assert_eq!(j2.model.as_deref(), Some("qwen3-vl-2b-q8"));
        // The same crops for every reader (#968), in units of their own.
        assert!(jx.crops == j8.crops && j8.crops == j2.crops);
        assert!(jx.id != j8.id && j8.id != j2.id);
        // Restaging a root for the reader it holds skips the page as before.
        assert_eq!(run(&x).await.unwrap().already, 1);
        // Another reader into a root that holds one is refused, not skipped.
        for (o, other) in [
            (&x, Some("qwen3-vl-8b-q4km")),
            (&q8, None),
            (&q2, Some(super::super::XIAOMI_MODEL)),
        ] {
            let mut wrong = opts("unused", other);
            wrong.root = o.root.clone();
            let err = run(&wrong).await.unwrap_err();
            assert!(format!("{err:#}").contains("its own --root"), "{err:#}");
        }
        assert_eq!(staged(&x), jx);
    }

    #[tokio::test]
    async fn quality_only_partial_stage_cannot_rebind_but_completed_legacy_units_are_preserved() {
        let tmp = tempfile::tempdir().unwrap();
        let qroot = tmp.path().join("quality");
        let source = crate::quality::units(&qroot).join("sn83045462_1890-05-03_ed-1_seq-1");
        crate::quality::work::tests::unit(&source);
        let binding_path = bind_source(&qroot, &source);
        let original = std::fs::read(source.join("quality.json")).unwrap();
        let opts = Options {
            quality_root: qroot,
            root: tmp.path().join("qwen"),
            engine: engine(),
            gpu_timeout_secs: 1800,
            cpu_timeout_secs: 7200,
            max_tokens_per_1000px2: 4,
            prompt_version: PROMPT_VERSION,
            model: None,
            max_pages: 20,
            bundle_size: 1,
            page_records: None,
            max_hold_secs: 0,
            crop_rule: Default::default(),
            crop_res: Default::default(),
            precut: None,
        };
        let unit = units(&opts.root).join(source.file_name().unwrap());
        std::fs::create_dir_all(&unit).unwrap();
        atomic(&unit.join("quality.json"), &original).unwrap();
        for change_quality in [false, true] {
            if change_quality {
                let mut quality: QualityJob = serde_json::from_slice(&original).unwrap();
                quality.crop_seed += 1;
                quality.id = quality.identity().unwrap();
                atomic(
                    &source.join("quality.json"),
                    &serde_json::to_vec(&quality).unwrap(),
                )
                .unwrap();
            } else {
                let mut binding: serde_json::Value =
                    serde_json::from_slice(&std::fs::read(&binding_path).unwrap()).unwrap();
                binding["source"]["batch_version"] = serde_json::json!(2);
                atomic(&binding_path, &serde_json::to_vec(&binding).unwrap()).unwrap();
            }
            assert!(run(&opts)
                .await
                .unwrap_err()
                .to_string()
                .contains("incomplete retained source provenance"));
            assert_eq!(std::fs::read(unit.join("quality.json")).unwrap(), original);
            assert!(!unit.join(SOURCE_FILE).exists());
            assert!(!unit.join(JOB_FILE).exists());
        }
        for marker in [JOB_FILE, "no_crops", TOO_LARGE] {
            atomic(&unit.join(marker), b"legacy evidence").unwrap();
            assert_eq!(run(&opts).await.unwrap().already, 1);
            assert_eq!(
                std::fs::read(unit.join(marker)).unwrap(),
                b"legacy evidence"
            );
            assert_eq!(std::fs::read(unit.join("quality.json")).unwrap(), original);
            assert!(!unit.join(SOURCE_FILE).exists());
            std::fs::remove_file(unit.join(marker)).unwrap();
        }
    }

    #[tokio::test]
    async fn switching_to_bundles_checks_partial_single_page_evidence() {
        let tmp = tempfile::tempdir().unwrap();
        let qroot = tmp.path().join("quality");
        let source = crate::quality::units(&qroot).join("sn83045462_1890-05-03_ed-1_seq-1");
        crate::quality::work::tests::unit(&source);
        let binding_path = bind_source(&qroot, &source);
        let original_binding = std::fs::read(&binding_path).unwrap();
        let original = std::fs::read(source.join("quality.json")).unwrap();
        let quality: QualityJob = serde_json::from_slice(&original).unwrap();
        let opts = Options {
            quality_root: qroot,
            root: tmp.path().join("qwen"),
            engine: engine(),
            gpu_timeout_secs: 1800,
            cpu_timeout_secs: 7200,
            max_tokens_per_1000px2: 4,
            prompt_version: PROMPT_VERSION,
            model: None,
            max_pages: 20,
            bundle_size: 2,
            page_records: None,
            max_hold_secs: 0,
            crop_rule: Default::default(),
            crop_res: Default::default(),
            precut: None,
        };
        let unit = units(&opts.root).join(source.file_name().unwrap());
        std::fs::create_dir_all(&unit).unwrap();
        retain_source(&opts.quality_root, &unit, &quality, &original).unwrap();
        let retained = std::fs::read(unit.join(SOURCE_FILE)).unwrap();
        let mut binding: serde_json::Value = serde_json::from_slice(&original_binding).unwrap();
        binding["source"]["batch_version"] = serde_json::json!(2);
        atomic(&binding_path, &serde_json::to_vec(&binding).unwrap()).unwrap();
        assert!(run(&opts)
            .await
            .unwrap_err()
            .to_string()
            .contains("retained original source changed"));
        atomic(&binding_path, &original_binding).unwrap();
        let mut changed = quality.clone();
        changed.crop_seed += 1;
        changed.id = changed.identity().unwrap();
        atomic(
            &source.join("quality.json"),
            &serde_json::to_vec(&changed).unwrap(),
        )
        .unwrap();
        assert!(run(&opts)
            .await
            .unwrap_err()
            .to_string()
            .contains("retained quality source changed"));
        assert_eq!(std::fs::read(unit.join(SOURCE_FILE)).unwrap(), retained);
        std::fs::remove_file(unit.join(SOURCE_FILE)).unwrap();
        assert!(run(&opts)
            .await
            .unwrap_err()
            .to_string()
            .contains("incomplete retained source provenance"));
        assert!(!opts
            .root
            .join("pages")
            .join(source.file_name().unwrap())
            .exists());
        atomic(&unit.join("no_crops"), b"legacy evidence").unwrap();
        assert_eq!(run(&opts).await.unwrap().already, 1);
        assert_eq!(std::fs::read(unit.join("quality.json")).unwrap(), original);
    }

    #[tokio::test]
    async fn explicit_membership_does_not_stage_unrelated_quality_pages() {
        let tmp = tempfile::tempdir().unwrap();
        let qroot = tmp.path().join("quality");
        let selected = "sn83045462_1890-05-03_ed-1_seq-2";
        let unrelated = "sn83045462_1890-05-03_ed-1_seq-1";
        for doc in [selected, unrelated] {
            let unit = crate::quality::units(&qroot).join(doc);
            crate::quality::work::tests::unit(&unit);
            bind_source(&qroot, &unit);
        }
        let mut opts = Options {
            quality_root: qroot,
            root: tmp.path().join("qwen"),
            engine: engine(),
            gpu_timeout_secs: 1800,
            cpu_timeout_secs: 7200,
            max_tokens_per_1000px2: 4,
            prompt_version: PROMPT_VERSION,
            model: None,
            max_pages: 1,
            bundle_size: 1,
            page_records: None,
            max_hold_secs: 0,
            crop_rule: Default::default(),
            crop_res: Default::default(),
            precut: None,
        };
        let members = tmp.path().join("members.json");
        atomic(&members, &serde_json::to_vec(&[selected]).unwrap()).unwrap();
        assert_eq!(
            run_selected(&opts, Some(&members), false)
                .await
                .unwrap()
                .staged,
            1
        );
        assert!(units(&opts.root).join(selected).join(JOB_FILE).exists());
        assert!(!units(&opts.root).join(unrelated).exists());
        assert_eq!(
            run_selected(&opts, Some(&members), false)
                .await
                .unwrap()
                .already,
            1
        );
        assert!(!units(&opts.root).join(unrelated).exists());
        atomic(
            &members,
            &serde_json::to_vec(&[selected, unrelated]).unwrap(),
        )
        .unwrap();
        // --max-pages bounds the new pages, not the list: a staged one takes none of it.
        let s = run_selected(&opts, Some(&members), false).await.unwrap();
        assert_eq!((s.staged, s.already), (1, 1));
        assert!(units(&opts.root).join(unrelated).exists());
        // With the budget spent, a page not staged yet is left, and a staged one after it is
        // still checked.
        std::fs::remove_dir_all(units(&opts.root).join(unrelated)).unwrap();
        atomic(
            &members,
            &serde_json::to_vec(&[unrelated, selected]).unwrap(),
        )
        .unwrap();
        opts.max_pages = 0;
        let s = run_selected(&opts, Some(&members), false).await.unwrap();
        assert_eq!((s.staged, s.already), (0, 1));
        assert!(!units(&opts.root).join(unrelated).exists());
        let source = crate::quality::units(&opts.quality_root).join(selected);
        std::fs::write(source.join("quality.json"), b"{").unwrap();
        assert!(run_selected(&opts, Some(&members), false).await.is_err());
    }

    #[tokio::test]
    async fn a_bundled_membership_reads_and_packs_its_own_pages_only() {
        let tmp = tempfile::tempdir().unwrap();
        let qroot = tmp.path().join("quality");
        let doc = |n: usize| format!("sn83045462_1890-05-03_ed-1_seq-{n}");
        for n in 1..=3 {
            let unit = crate::quality::units(&qroot).join(doc(n));
            crate::quality::work::tests::unit(&unit);
            bind_source(&qroot, &unit);
        }
        let opts = Options {
            quality_root: qroot.clone(),
            root: tmp.path().join("qwen"),
            engine: engine(),
            gpu_timeout_secs: 1800,
            cpu_timeout_secs: 7200,
            max_tokens_per_1000px2: 4,
            prompt_version: PROMPT_VERSION,
            model: None,
            max_pages: 2,
            bundle_size: 2,
            page_records: None,
            max_hold_secs: 0,
            crop_rule: Default::default(),
            crop_res: Default::default(),
            precut: None,
        };
        let members = tmp.path().join("members.json");
        let choose =
            |docs: &[String]| atomic(&members, &serde_json::to_vec(docs).unwrap()).unwrap();
        choose(&[doc(1)]);
        assert!(run_selected(&opts, Some(&members), false)
            .await
            .unwrap_err()
            .to_string()
            .contains("--pack-whole-root"));
        let s = run_selected(&opts, Some(&members), true).await.unwrap();
        assert_eq!((s.staged, s.already, s.bundles), (1, 0, 1));
        // Neither the bundled page's own job nor another chunk's quality job is read.
        std::fs::write(opts.root.join("pages").join(doc(1)).join(JOB_FILE), b"{").unwrap();
        let other = crate::quality::units(&qroot).join(doc(3));
        std::fs::write(other.join("quality.json"), b"{").unwrap();
        choose(&[doc(2)]);
        let s = run_selected(&opts, Some(&members), true).await.unwrap();
        assert_eq!((s.staged, s.already, s.bundles), (1, 0, 1));
        assert!(!opts.root.join("pages").join(doc(3)).exists());
        let s = run_selected(&opts, Some(&members), true).await.unwrap();
        assert_eq!((s.staged, s.already, s.bundles), (0, 1, 0));
    }

    #[tokio::test]
    async fn stages_every_quality_unit_once() {
        let tmp = tempfile::tempdir().unwrap();
        let qroot = tmp.path().join("quality");
        let unit = crate::quality::units(&qroot).join("sn83045462_1890-05-03_ed-1_seq-1");
        crate::quality::work::tests::unit(&unit);
        std::fs::write(unit.join("sample.json"), b"{}").unwrap();
        let opts = Options {
            quality_root: qroot.clone(),
            root: tmp.path().join("qwen"),
            engine: engine(),
            gpu_timeout_secs: 1800,
            cpu_timeout_secs: 7200,
            max_tokens_per_1000px2: 4,
            prompt_version: PROMPT_VERSION,
            model: None,
            max_pages: 20,
            bundle_size: 1,
            page_records: None,
            max_hold_secs: 0,
            crop_rule: Default::default(),
            crop_res: Default::default(),
            precut: None,
        };
        let s = run(&opts).await.unwrap();
        assert_eq!((s.staged, s.no_crops, s.already), (1, 0, 0));
        let out = units(&opts.root).join("sn83045462_1890-05-03_ed-1_seq-1");
        let job: Job = serde_json::from_slice(&std::fs::read(out.join(JOB_FILE)).unwrap()).unwrap();
        job.validate().unwrap();
        assert_eq!(job.doc_id, "local");
        assert!(!job.crops.is_empty());
        assert!(out.join("sample.json").exists());
        assert_eq!(
            std::fs::read(out.join(PAGE_FILE)).unwrap(),
            std::fs::read(unit.join("page.jpg")).unwrap()
        );
        let s = run(&opts).await.unwrap();
        assert_eq!((s.staged, s.already), (0, 1));
        // A page whose ALTO has no cuttable line gets a marker, not a unit.
        let empty = crate::quality::units(&qroot).join("sn83045462_1890-05-04_ed-1_seq-1");
        crate::quality::work::tests::unit(&empty);
        let page = std::fs::read(empty.join("page.jpg")).unwrap();
        let alto =
            crate::quality::alto_xml(1000, 1400, &[vec![vec![(10, 10, 60, 40, "one", 0.9)]]]);
        let texts: usnm_ocr_contract::quality::Texts =
            serde_json::from_slice(&std::fs::read(empty.join("texts.json")).unwrap()).unwrap();
        crate::quality::stage::local_unit(&crate::quality::stage::LocalUnit {
            page: &page,
            alto: alto.as_bytes(),
            texts: &texts,
            places: "Albany\n",
            dir: &empty,
            engine: usnm_ocr_contract::quality::Engine {
                image: format!("sha256:{}", "a".repeat(64)),
            },
            function_words: vec![],
            crop_seed: 1,
            k_crops: 4,
        })
        .unwrap();
        let provenance = bind_source(&qroot, &empty);
        let original_binding = std::fs::read(&provenance).unwrap();
        let mut changed: serde_json::Value = serde_json::from_slice(&original_binding).unwrap();
        changed["jpeg"]["sha256"] = serde_json::json!("c".repeat(64));
        atomic(&provenance, &serde_json::to_vec(&changed).unwrap()).unwrap();
        assert!(run(&opts)
            .await
            .unwrap_err()
            .to_string()
            .contains("image provenance does not bind"));
        let rejected = units(&opts.root).join(empty.file_name().unwrap());
        assert!(!rejected.join("no_crops").exists());
        atomic(&provenance, &original_binding).unwrap();
        let s = run(&opts).await.unwrap();
        assert_eq!((s.staged, s.no_crops, s.already), (0, 1, 1));
        assert!(rejected.join("no_crops").exists());
        let retained = std::fs::read(rejected.join(SOURCE_FILE)).unwrap();
        let receipt: StagedSource = serde_json::from_slice(&retained).unwrap();
        assert_eq!(
            receipt.quality_sha256,
            sha256(&std::fs::read(empty.join("quality.json")).unwrap())
        );
        std::fs::remove_file(&provenance).unwrap();
        assert_eq!(run(&opts).await.unwrap().already, 2);
        assert_eq!(std::fs::read(rejected.join(SOURCE_FILE)).unwrap(), retained);
        atomic(&provenance, &original_binding).unwrap();
        changed = serde_json::from_slice(&original_binding).unwrap();
        changed["source"]["batch_version"] = serde_json::json!(2);
        atomic(&provenance, &serde_json::to_vec(&changed).unwrap()).unwrap();
        assert!(run(&opts)
            .await
            .unwrap_err()
            .to_string()
            .contains("retained original source changed"));
        atomic(&provenance, &original_binding).unwrap();
        // A crash before publishing the marker may replay only the same receipt.
        std::fs::remove_file(rejected.join("no_crops")).unwrap();
        assert_eq!(run(&opts).await.unwrap().no_crops, 1);
        assert_eq!(std::fs::read(rejected.join(SOURCE_FILE)).unwrap(), retained);
        std::fs::remove_file(rejected.join("no_crops")).unwrap();
        let path = empty.join("quality.json");
        let mut quality: QualityJob =
            serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        quality.crop_seed += 1;
        quality.id = quality.identity().unwrap();
        atomic(&path, &serde_json::to_vec(&quality).unwrap()).unwrap();
        assert!(run(&opts)
            .await
            .unwrap_err()
            .to_string()
            .contains("retained quality source changed"));
        assert!(!rejected.join("no_crops").exists());
        assert_eq!(std::fs::read(rejected.join(SOURCE_FILE)).unwrap(), retained);
    }

    #[tokio::test]
    async fn oversized_crop_retains_exact_evidence_and_does_not_block_valid_pages() {
        for bundle_size in [1, 2] {
            let tmp = tempfile::tempdir().unwrap();
            let qroot = tmp.path().join("quality");
            let bad = "sn83045838_1930-06-18_ed-1_seq-3";
            let good = "sn99999999_1930-06-18_ed-1_seq-1";
            let source = crate::quality::units(&qroot).join(bad);
            crate::quality::work::tests::unit(&source);
            let page = std::fs::read(source.join(PAGE_FILE)).unwrap();
            let text = "יי".repeat(100);
            let words: Vec<_> = (0..32)
                .map(|i| (10 + i * 27, 10, 35 + i * 27, 40, text.as_str(), 0.9))
                .collect();
            let alto = crate::quality::alto_xml(1000, 1400, &[vec![words]]);
            let texts =
                serde_json::from_slice(&std::fs::read(source.join("texts.json")).unwrap()).unwrap();
            crate::quality::stage::local_unit(&crate::quality::stage::LocalUnit {
                page: &page,
                alto: alto.as_bytes(),
                texts: &texts,
                places: "Albany\n",
                dir: &source,
                engine: usnm_ocr_contract::quality::Engine {
                    image: format!("sha256:{}", "a".repeat(64)),
                },
                function_words: vec![],
                crop_seed: 522,
                k_crops: 12,
            })
            .unwrap();
            bind_source(&qroot, &source);
            let quality = std::fs::read(source.join("quality.json")).unwrap();
            let valid = crate::quality::units(&qroot).join(good);
            let mut good_job = crate::quality::work::tests::unit(&valid);
            good_job.doc_id = good.into();
            good_job.id = good_job.identity().unwrap();
            std::fs::write(
                valid.join("quality.json"),
                serde_json::to_vec_pretty(&good_job).unwrap(),
            )
            .unwrap();
            let opts = Options {
                quality_root: qroot,
                root: tmp.path().join("qwen"),
                engine: engine(),
                gpu_timeout_secs: 14400,
                cpu_timeout_secs: 7200,
                max_tokens_per_1000px2: 4,
                prompt_version: PROMPT_VERSION,
                model: None,
                max_pages: 1,
                bundle_size,
                page_records: None,
                max_hold_secs: 0,
                crop_rule: Default::default(),
                crop_res: Default::default(),
                precut: None,
            };
            for invalid in [
                Options {
                    cpu_timeout_secs: 1,
                    ..opts.clone()
                },
                Options {
                    max_tokens_per_1000px2: 0,
                    ..opts.clone()
                },
            ] {
                let error = run(&invalid).await.unwrap_err();
                assert!(format!("{error:#}").contains("invalid"), "{error:#}");
                let rejected = invalid
                    .root
                    .join(if bundle_size == 1 { "units" } else { "pages" })
                    .join(bad);
                assert!(!rejected.join(TOO_LARGE).exists());
                assert!(!rejected.join(JOB_FILE).exists());
            }
            if bundle_size > 1 {
                // Another run bundling the root: nothing is staged.
                let other = held(&units(&opts.root));
                assert!(run(&opts).await.is_err());
                let page = opts.root.join("pages").join(bad);
                assert!(
                    !page.join(TOO_LARGE).exists() && !page.join("rejected-qwen.json").exists()
                );
                drop(other);
            }
            let first = run(&opts).await.unwrap();
            assert_eq!((first.too_large, first.staged), (1, 0));
            let rejected = opts
                .root
                .join(if bundle_size == 1 { "units" } else { "pages" })
                .join(bad);
            let evidence = std::fs::read(rejected.join("rejected-qwen.json")).unwrap();
            let provenance = std::fs::read(rejected.join(SOURCE_FILE)).unwrap();
            let receipt: StagedSource = serde_json::from_slice(&provenance).unwrap();
            assert_eq!(receipt.binding.source.doc_id, bad);
            assert_eq!(receipt.quality_sha256, sha256(&quality));
            let candidate: Job = serde_json::from_slice(&evidence).unwrap();
            assert_eq!(
                candidate.crops,
                cut(&page, alto.as_bytes(), 522, 12).unwrap()
            );
            assert!(candidate.crops.iter().any(|c| c.loc_text.contains(&text)));
            assert!(candidate
                .validate()
                .unwrap_err()
                .to_string()
                .contains("crop text over size limit"));
            assert!(!rejected.join(JOB_FILE).exists());
            assert_eq!(
                std::fs::read(rejected.join("loc.xml")).unwrap(),
                alto.as_bytes()
            );
            assert_eq!(
                std::fs::read(rejected.join("quality.json")).unwrap(),
                quality
            );
            let reason = std::fs::read(rejected.join(TOO_LARGE)).unwrap();
            assert!(String::from_utf8_lossy(&reason).contains("8192-byte limit"));
            assert!(String::from_utf8_lossy(&reason)
                .contains(&usnm_ocr_contract::boinc::sha256(alto.as_bytes())));
            let second = run(&opts).await.unwrap();
            assert_eq!((second.already, second.staged, second.too_large), (1, 1, 0));
            for entry in std::fs::read_dir(units(&opts.root)).unwrap() {
                let path = entry.unwrap().path().join(JOB_FILE);
                if path.exists() {
                    let job: Job = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
                    job.validate().unwrap();
                    assert!(job.crops.iter().all(|c| c.loc_text.len() <= MAX_CROP_TEXT));
                }
            }
            let third = run(&opts).await.unwrap();
            assert_eq!((third.already, third.staged, third.too_large), (2, 0, 0));
            assert_eq!(
                std::fs::read(rejected.join("rejected-qwen.json")).unwrap(),
                evidence
            );
            assert_eq!(std::fs::read(rejected.join(TOO_LARGE)).unwrap(), reason);
            assert_eq!(
                std::fs::read(rejected.join(SOURCE_FILE)).unwrap(),
                provenance
            );
        }
    }

    #[tokio::test]
    async fn stages_and_packs_multipage_qwen_bundles_idempotently() {
        let tmp = tempfile::tempdir().unwrap();
        let qroot = tmp.path().join("quality");
        for doc_id in [
            "sn83045462_1890-05-03_ed-1_seq-1",
            "sn83045462_1890-05-03_ed-1_seq-2",
            "sn83045462_1890-05-03_ed-1_seq-3",
        ] {
            let u = qroot.join("pages").join(doc_id);
            let mut qjob = crate::quality::work::tests::unit(&u);
            qjob.doc_id = doc_id.into();
            qjob.id = qjob.identity().unwrap();
            std::fs::write(
                u.join(crate::quality::JOB_FILE),
                serde_json::to_vec_pretty(&qjob).unwrap(),
            )
            .unwrap();
        }
        let opts = Options {
            quality_root: qroot,
            root: tmp.path().join("qwen-bundled"),
            engine: engine(),
            gpu_timeout_secs: 14_400,
            cpu_timeout_secs: 7200,
            max_tokens_per_1000px2: 4,
            prompt_version: PROMPT_VERSION,
            model: None,
            max_pages: 20,
            bundle_size: 2,
            page_records: None,
            max_hold_secs: 0,
            crop_rule: Default::default(),
            crop_res: Default::default(),
            precut: None,
        };
        let s = run(&opts).await.unwrap();
        assert_eq!(
            s,
            Summary {
                staged: 3,
                no_crops: 0,
                already: 0,
                bundles: 2,
                too_large: 0,
            }
        );
        let b1: Job = serde_json::from_slice(
            &std::fs::read(
                units(&opts.root)
                    .join("bundle-00001-sn83045462_1890-05-03_ed-1_seq-1")
                    .join(JOB_FILE),
            )
            .unwrap(),
        )
        .unwrap();
        b1.validate().unwrap();
        assert_eq!(b1.pages.len(), 2);
        assert!(b1.crops[0]
            .id
            .starts_with("sn83045462_1890-05-03_ed-1_seq-1:"));

        // Re-running with the same inputs creates zero duplicate pages or bundles.
        let s2 = run(&opts).await.unwrap();
        assert_eq!(
            s2,
            Summary {
                staged: 0,
                no_crops: 0,
                already: 3,
                bundles: 0,
                too_large: 0,
            }
        );

        // The bundled root refuses one-page staging, which would stage its
        // pages again as single-page units.
        let single = Options {
            bundle_size: 1,
            ..opts.clone()
        };
        let err = run(&single).await.unwrap_err();
        assert!(format!("{err:#}").contains("keep bundling"), "{err:#}");
        assert_eq!(std::fs::read_dir(units(&opts.root)).unwrap().count(), 2);
    }

    /// A staged single-page unit in `page_dir` with `crops` crops, each with
    /// the longest LoC text a crop may carry.
    fn held(units_dir: &Path) -> crate::Lock {
        crate::Lock::take(&bundle_lock(units_dir).unwrap()).unwrap()
    }

    const NO_HOLD: Hold = Hold { secs: 0, now: 0 };

    pub(crate) fn page_unit(page_dir: &Path, doc_id: &str, crops: usize) {
        let (jpeg, _) = synthetic_page();
        let u = page_dir.join(doc_id);
        std::fs::create_dir_all(&u).unwrap();
        std::fs::write(u.join(PAGE_FILE), &jpeg).unwrap();
        let mut job = Job {
            v: VERSION,
            id: String::new(),
            cpu_timeout_secs: 7200,
            crops: (1..=crops)
                .map(|i| Crop {
                    rect: [0, 0, 10, 10],
                    id: format!("c{i:02}"),
                    loc_text: "a".repeat(usnm_ocr_contract::qwen::MAX_CROP_TEXT),
                    stratum: "body".into(),
                })
                .collect(),
            doc_id: doc_id.into(),
            engine: engine(),
            gpu_timeout_secs: 14_400,
            group: "test".into(),
            input: Input::of(&jpeg, "test:page.jpg"),
            language: "eng".into(),
            max_tokens_per_1000px2: 4,
            pages: vec![],
            prompt_version: PROMPT_VERSION,
            model: None,
            page_mode: None,
            precut: None,
        };
        job.id = job.identity().unwrap();
        job.validate().unwrap();
        let json = serde_json::to_vec_pretty(&job).unwrap();
        assert!(json.len() <= STAGE_MAX_JOB_JSON);
        std::fs::write(u.join(JOB_FILE), json).unwrap();
    }

    #[test]
    fn page_verdicts_settle_a_bundle_and_pack_its_disagreed_pages_once() {
        use crate::qwen::{
            ledger::tests::result,
            validate::{compare_with, BundleVerdict, Compare, Rule, UNIT_VERDICT_FILE},
        };
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("root");
        let page_dir = root.join("pages");
        let units_dir = units(&root);
        std::fs::create_dir_all(&units_dir).unwrap();
        let docs: Vec<String> = (1..=5)
            .map(|i| format!("sn83045462_1890-05-03_ed-1_seq-{i}"))
            .collect();
        for d in &docs[..4] {
            page_unit(&page_dir, d, 2);
        }
        let records = tmp.path().join("qwen/pages");
        let pack = || {
            pack_bundles(
                &page_dir,
                &units_dir,
                8,
                Some(&records),
                8,
                NO_HOLD,
                None,
                &held(&units_dir),
            )
        };
        let bundle_jobs = || {
            let mut dirs: Vec<PathBuf> = std::fs::read_dir(&units_dir)
                .unwrap()
                .map(|e| e.unwrap().path())
                .collect();
            dirs.sort();
            dirs.iter()
                .map(|d| {
                    serde_json::from_slice::<Job>(&std::fs::read(d.join(JOB_FILE)).unwrap())
                        .unwrap()
                })
                .collect::<Vec<_>>()
        };
        assert_eq!(pack().unwrap(), (1, 0));
        let first = bundle_jobs().remove(0);
        assert_eq!(first.pages.len(), 4);
        let words = |doc: &str, crop: &str| format!("{doc} {crop} the ship sailed for england");
        let other = |_: &str, _: &str| "nothing in common at all".to_owned();
        let a = result(tmp.path(), &first, "a", words);
        // Host b reads the second page differently; three of four agree.
        let second = docs[1].clone();
        let b = result(tmp.path(), &first, "b", |doc, crop| {
            if doc == second {
                other(doc, crop)
            } else {
                words(doc, crop)
            }
        });
        let opts = |bundle_verdict| Compare {
            min_dice: 0.5,
            rule: Rule::StrictV1,
            bundle_verdict,
            log: None,
            pages: Some(&records),
            crop_states: None,
            guard_job: None,
        };
        // Under the unit verdict the pair is inconclusive and nothing is packed again.
        assert!(compare_with(&a, &b, opts(BundleVerdict::Unit)).is_err());
        assert!(!records.join(&first.id).join(UNIT_VERDICT_FILE).exists());
        assert_eq!(pack().unwrap(), (0, 0));
        // `page-v1` needs the page records.
        let err = compare_with(
            &a,
            &b,
            Compare {
                pages: None,
                ..opts(BundleVerdict::PageV1)
            },
        )
        .unwrap_err();
        assert!(err.to_string().contains("needs --pages"), "{err:#}");
        // Under `page-v1` the same pair settles the unit.
        compare_with(&a, &b, opts(BundleVerdict::PageV1)).unwrap();
        let verdict: serde_json::Value = serde_json::from_slice(
            &std::fs::read(records.join(&first.id).join(UNIT_VERDICT_FILE)).unwrap(),
        )
        .unwrap();
        assert_eq!(verdict["bundle_verdict"], "page-v1");
        assert_eq!(verdict["pages"][1]["agree"], false);
        assert_eq!(verdict["accuracy_established"], false);
        // A later result compared with the canonical one leaves the file as it was.
        let c = result(tmp.path(), &first, "c", words);
        compare_with(&a, &c, opts(BundleVerdict::PageV1)).unwrap();
        // c agreed with a on the second page, so it is accepted: nothing to pack.
        assert_eq!(pack().unwrap(), (0, 0));
        // Without that record the second page is disagreed and packed again, with a new page.
        std::fs::remove_dir_all(records.join(&first.id).join(&second)).unwrap();
        compare_with(&a, &b, opts(BundleVerdict::PageV1)).unwrap();
        // A run with no page budget left packs nothing again.
        assert_eq!(
            pack_bundles(
                &page_dir,
                &units_dir,
                8,
                Some(&records),
                0,
                NO_HOLD,
                None,
                &held(&units_dir)
            )
            .unwrap(),
            (0, 0)
        );
        // Packed alone it is under half a bundle, so it is held.
        assert_eq!(
            pack_bundles(
                &page_dir,
                &units_dir,
                8,
                Some(&records),
                8,
                Hold { secs: 3600, now: 1 },
                None,
                &held(&units_dir)
            )
            .unwrap(),
            (0, 0)
        );
        assert!(page_dir.join(&second).join(HELD_FILE).exists());
        // Held, it was counted already: a run with no retry budget still packs it.
        page_unit(&page_dir, &docs[4], 2);
        assert_eq!(
            pack_bundles(
                &page_dir,
                &units_dir,
                8,
                Some(&records),
                0,
                NO_HOLD,
                None,
                &held(&units_dir)
            )
            .unwrap(),
            (1, 0)
        );
        assert!(!page_dir.join(&second).join(HELD_FILE).exists());
        let retry = bundle_jobs().remove(1);
        let retried: Vec<&str> = retry.pages.iter().map(|p| p.doc_id.as_str()).collect();
        assert_eq!(retried, [docs[1].as_str(), docs[4].as_str()]);
        // Its pair disagrees on the retried page again and agrees on the new one:
        // half the pages, so it settles, and the page has had its two bundles.
        let a2 = result(tmp.path(), &retry, "a2", words);
        let b2 = result(tmp.path(), &retry, "b2", |doc, crop| {
            if doc == second {
                other(doc, crop)
            } else {
                words(doc, crop)
            }
        });
        compare_with(&a2, &b2, opts(BundleVerdict::PageV1)).unwrap();
        assert!(records.join(&retry.id).join(UNIT_VERDICT_FILE).is_file());
        assert_eq!(pack().unwrap(), (0, 0));
        // A pair agreeing on under half of the pages does not settle a unit.
        let fresh: Vec<String> = (6..=8)
            .map(|i| format!("sn83045462_1890-05-03_ed-1_seq-{i}"))
            .collect();
        for d in &fresh {
            page_unit(&page_dir, d, 2);
        }
        assert_eq!(pack().unwrap(), (1, 0));
        let third = bundle_jobs().remove(2);
        let a3 = result(tmp.path(), &third, "a3", words);
        let keep = fresh[0].clone();
        let b3 = result(tmp.path(), &third, "b3", |doc, crop| {
            if doc == keep {
                words(doc, crop)
            } else {
                other(doc, crop)
            }
        });
        assert!(compare_with(&a3, &b3, opts(BundleVerdict::PageV1)).is_err());
        assert!(!records.join(&third.id).join(UNIT_VERDICT_FILE).exists());
        assert_eq!(pack().unwrap(), (0, 0));
    }

    #[test]
    fn strict_v2_demoted_pages_leave_the_unit_to_the_page_count_1463() {
        use crate::qwen::{
            ledger::tests::result,
            validate::{compare_with, BundleVerdict, Compare, Rule, UNIT_VERDICT_FILE},
        };
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("root");
        let page_dir = root.join("pages");
        let units_dir = units(&root);
        std::fs::create_dir_all(&units_dir).unwrap();
        let docs: Vec<String> = (1..=3)
            .map(|i| format!("sn83045462_1890-05-03_ed-1_seq-{i}"))
            .collect();
        for d in &docs {
            page_unit(&page_dir, d, 2);
        }
        let records = tmp.path().join("qwen/pages");
        assert_eq!(
            pack_bundles(
                &page_dir,
                &units_dir,
                8,
                Some(&records),
                8,
                NO_HOLD,
                None,
                &held(&units_dir)
            )
            .unwrap(),
            (1, 0)
        );
        let dir = std::fs::read_dir(&units_dir)
            .unwrap()
            .next()
            .unwrap()
            .unwrap()
            .path();
        let job: Job = serde_json::from_slice(&std::fs::read(dir.join(JOB_FILE)).unwrap()).unwrap();
        // Hosts differ on the punctuation of every page but the first two, which have words.
        let wordless = |tag: &str, pages_with_words: usize, blank_last: bool| {
            let docs = docs.clone();
            result(tmp.path(), &job, tag, move |doc, crop| {
                if docs[..pages_with_words].iter().any(|d| d == doc) {
                    format!("{doc} {crop} the ship sailed for england")
                } else if doc == docs[2] && blank_last {
                    " ".into()
                } else if tag.starts_with('a') {
                    ". , ;".into()
                } else {
                    "* * *".into()
                }
            })
        };
        let opts = |rule| Compare {
            min_dice: 0.5,
            rule,
            bundle_verdict: BundleVerdict::PageV1,
            log: None,
            pages: Some(&records),
            crop_states: None,
            guard_job: None,
        };
        let marker = records.join(&job.id).join(UNIT_VERDICT_FILE);
        // One worded page of three: strict-v1 passes the unit outright; strict-v2 demotes the
        // two wordless pages, which leaves one of three, under half, so the unit is not settled.
        let (a, b) = (wordless("a1", 1, false), wordless("b1", 1, false));
        compare_with(&a, &b, opts(Rule::StrictV1)).unwrap();
        assert!(!marker.exists());
        let err = compare_with(&a, &b, opts(Rule::StrictV2))
            .unwrap_err()
            .to_string();
        assert!(err.contains("no crop with a word on either side"), "{err}");
        assert!(!marker.exists());
        // Two worded pages of three: the unit is inconclusive, but half or more agree, so
        // the pages settle it and the marker is written.
        let (a, b) = (wordless("a2", 2, false), wordless("b2", 2, false));
        compare_with(&a, &b, opts(Rule::StrictV2)).unwrap();
        assert!(marker.is_file());
        // One worded page and two blank or punctuation-only ones: a whitespace-only page is
        // unread, not demoted, but it still leaves the unit inconclusive and under half.
        let (a, b) = (wordless("a3", 1, true), wordless("b3", 1, true));
        std::fs::remove_file(&marker).unwrap();
        let err = compare_with(&a, &b, opts(Rule::StrictV2))
            .unwrap_err()
            .to_string();
        assert!(!err.is_empty());
        assert!(!marker.exists());
    }

    #[test]
    fn a_result_short_of_a_crop_does_not_settle_a_bundle_by_pages() {
        use crate::qwen::{
            ledger::tests::result,
            validate::{compare_with, BundleVerdict, Compare, Rule, UNIT_VERDICT_FILE},
        };
        use usnm_ocr_contract::{boinc::sha256, qwen::ResultManifest};
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("root");
        let page_dir = root.join("pages");
        let units_dir = units(&root);
        std::fs::create_dir_all(&units_dir).unwrap();
        for i in 1..=2 {
            page_unit(&page_dir, &format!("sn83045462_1890-05-03_ed-1_seq-{i}"), 2);
        }
        let records = tmp.path().join("qwen/pages");
        assert_eq!(
            pack_bundles(
                &page_dir,
                &units_dir,
                8,
                Some(&records),
                8,
                NO_HOLD,
                None,
                &held(&units_dir)
            )
            .unwrap(),
            (1, 0)
        );
        let dir = std::fs::read_dir(&units_dir)
            .unwrap()
            .next()
            .unwrap()
            .unwrap()
            .path();
        let job: Job = serde_json::from_slice(&std::fs::read(dir.join(JOB_FILE)).unwrap()).unwrap();
        let words = |doc: &str, crop: &str| format!("{doc} {crop} the ship sailed for england");
        let a = result(tmp.path(), &job, "a", words);
        let b = result(tmp.path(), &job, "b", words);
        // b leaves out the second page's last crop and says the unit has one crop fewer.
        let mut readings: Readings =
            serde_json::from_slice(&std::fs::read(&b[0]).unwrap()).unwrap();
        readings.readings.pop();
        let bytes = serde_json::to_vec(&readings).unwrap();
        let mut manifest: ResultManifest =
            serde_json::from_slice(&std::fs::read(&b[1]).unwrap()).unwrap();
        manifest.crops -= 1;
        manifest.read -= 1;
        manifest.readings_bytes = bytes.len() as u64;
        manifest.readings_sha256 = sha256(&bytes);
        std::fs::write(&b[0], &bytes).unwrap();
        std::fs::write(&b[1], serde_json::to_vec(&manifest).unwrap()).unwrap();
        let opts = Compare {
            min_dice: 0.5,
            rule: Rule::StrictV1,
            bundle_verdict: BundleVerdict::PageV1,
            log: None,
            pages: Some(&records),
            crop_states: None,
            guard_job: None,
        };
        // One page of two agreed, but the two results did not read the same crops.
        assert!(compare_with(&a, &b, opts).is_err());
        assert!(!records.join(&job.id).join(UNIT_VERDICT_FILE).exists());
    }

    #[test]
    fn an_under_filled_last_bundle_waits_for_more_pages_up_to_the_hold() {
        let tmp = tempfile::tempdir().unwrap();
        let page_dir = tmp.path().join("pages");
        let units_dir = tmp.path().join("units");
        std::fs::create_dir_all(&units_dir).unwrap();
        let doc = |i: usize| format!("sn83045462_1890-05-03_ed-1_seq-{i}");
        // Short LoC text, so only the page count closes a bundle.
        let page = |i: usize| {
            page_unit(&page_dir, &doc(i), 2);
            let path = page_dir.join(doc(i)).join(JOB_FILE);
            let mut job: Job = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
            for c in &mut job.crops {
                c.loc_text = "a".into();
            }
            job.id = job.identity().unwrap();
            std::fs::write(&path, serde_json::to_vec_pretty(&job).unwrap()).unwrap();
        };
        let pack = |now: u64| {
            pack_bundles(
                &page_dir,
                &units_dir,
                16,
                None,
                0,
                Hold { secs: 3600, now },
                None,
                &held(&units_dir),
            )
            .unwrap()
        };
        let bundles = || std::fs::read_dir(&units_dir).unwrap().count();
        // Three pages of a target of sixteen: held, each marked with the time.
        for i in 1..=3 {
            page(i);
        }
        assert_eq!(pack(1_000), (0, 0));
        assert_eq!(bundles(), 0);
        for i in 1..=3 {
            let marker = std::fs::read_to_string(page_dir.join(doc(i)).join(HELD_FILE)).unwrap();
            assert_eq!(marker.trim(), "1000");
        }
        // Two more pages: still under half, and the first marks keep their time.
        for i in 4..=5 {
            page(i);
        }
        assert_eq!(pack(2_000), (0, 0));
        let marker = std::fs::read_to_string(page_dir.join(doc(1)).join(HELD_FILE)).unwrap();
        assert_eq!(marker.trim(), "1000");
        // Once the oldest has waited the hold, the bundle goes as it is and the marks go.
        assert_eq!(pack(4_600), (1, 0));
        assert_eq!(bundles(), 1);
        assert!((1..=5).all(|i| !page_dir.join(doc(i)).join(HELD_FILE).exists()));
        // Half the target or more is published at once.
        for i in 6..=13 {
            page(i);
        }
        assert_eq!(pack(4_600), (1, 0));
        assert!((6..=13).all(|i| !page_dir.join(doc(i)).join(HELD_FILE).exists()));
        // A full bundle goes, and only the under-filled rest waits.
        for i in 14..=33 {
            page(i);
        }
        assert_eq!(pack(5_000), (1, 0));
        let waiting: Vec<usize> = (14..=33)
            .filter(|&i| page_dir.join(doc(i)).join(HELD_FILE).exists())
            .collect();
        assert_eq!(waiting.len(), 4);
    }

    #[test]
    fn pages_settle_at_half() {
        use crate::qwen::validate::pages_settle;
        assert!(!pages_settle(0, 0));
        assert!(!pages_settle(0, 1));
        assert!(pages_settle(1, 1));
        assert!(pages_settle(1, 2));
        assert!(!pages_settle(4, 10));
        assert!(pages_settle(5, 10));
        assert!(pages_settle(16, 32));
    }

    #[test]
    fn bundles_split_before_qwen_json_exceeds_the_reader_limit() {
        let tmp = tempfile::tempdir().unwrap();
        let page_dir = tmp.path().join("pages");
        let units_dir = tmp.path().join("units");
        std::fs::create_dir_all(&units_dir).unwrap();
        // Eight 8 KiB crop texts per page: about 133 KB of bundle manifest
        // each, so three pages fit in 512 KiB and four do not.
        for i in 1..=6 {
            page_unit(&page_dir, &format!("sn83045462_1890-05-03_ed-1_seq-{i}"), 8);
        }
        // Forty: its one-page bundle (crops listed twice) is over the limit.
        let big = "sn83045462_1890-05-03_ed-1_seq-9";
        page_unit(&page_dir, big, 40);

        assert_eq!(
            pack_bundles(
                &page_dir,
                &units_dir,
                16,
                None,
                0,
                NO_HOLD,
                None,
                &held(&units_dir)
            )
            .unwrap(),
            (2, 1)
        );
        assert!(page_dir.join(big).join(TOO_LARGE).exists());
        let mut pages = 0;
        for e in std::fs::read_dir(&units_dir).unwrap() {
            let bytes = std::fs::read(e.unwrap().path().join(JOB_FILE)).unwrap();
            assert!(bytes.len() <= STAGE_MAX_JOB_JSON, "{} bytes", bytes.len());
            let job: Job = serde_json::from_slice(&bytes).unwrap();
            job.validate().unwrap();
            assert_eq!(job.pages.len(), 3);
            pages += job.pages.len();
        }
        assert_eq!(pages, 6);

        // A rerun publishes nothing more.
        assert_eq!(
            pack_bundles(
                &page_dir,
                &units_dir,
                16,
                None,
                0,
                NO_HOLD,
                None,
                &held(&units_dir)
            )
            .unwrap(),
            (0, 0)
        );
    }

    #[test]
    fn bundles_split_before_readings_could_pass_the_upload_limit() {
        let tmp = tempfile::tempdir().unwrap();
        let page_dir = tmp.path().join("pages");
        let units_dir = tmp.path().join("units");
        std::fs::create_dir_all(&units_dir).unwrap();
        // 32 crops a page with short LoC text: the manifest stays small, but
        // each crop may come back as 8 KiB of text escaped to 16 KiB, so seven
        // pages (224 crops) fit in 4 MiB of readings and eight (256) do not.
        for i in 1..=16 {
            let doc = format!("sn83045462_1890-05-03_ed-1_seq-{i}");
            page_unit(&page_dir, &doc, 32);
            let path = page_dir.join(&doc).join(JOB_FILE);
            let mut job: Job = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
            for c in &mut job.crops {
                c.loc_text = "a".into();
            }
            job.id = job.identity().unwrap();
            std::fs::write(&path, serde_json::to_vec_pretty(&job).unwrap()).unwrap();
        }
        assert_eq!(
            pack_bundles(
                &page_dir,
                &units_dir,
                32,
                None,
                0,
                NO_HOLD,
                None,
                &held(&units_dir)
            )
            .unwrap(),
            (3, 0)
        );
        let mut sizes = Vec::new();
        for e in std::fs::read_dir(&units_dir).unwrap() {
            let job: Job =
                serde_json::from_slice(&std::fs::read(e.unwrap().path().join(JOB_FILE)).unwrap())
                    .unwrap();
            sizes.push(job.pages.len());
        }
        sizes.sort_unstable();
        assert_eq!(sizes, [2, 7, 7]);
    }

    #[test]
    fn longest_readings_len_is_the_written_worst_case() {
        // The count is the size of the worst readings.json written out, plus
        // the diag reserve.
        let tmp = tempfile::tempdir().unwrap();
        let page_dir = tmp.path().join("pages");
        let doc = "sn83045462_1890-05-03_ed-1_seq-1";
        page_unit(&page_dir, doc, 2);
        let job: Job =
            serde_json::from_slice(&std::fs::read(page_dir.join(doc).join(JOB_FILE)).unwrap())
                .unwrap();
        let readings = Readings {
            refused: Vec::new(),
            v: VERSION,
            job_id: "0".repeat(64),
            device: "vulkan".into(),
            diag: Default::default(),
            model: Some("qwen3-vl-8b-q4km".into()),
            outcome: Outcome::UnitError,
            prompt_version: PROMPT_VERSION,
            readings: job
                .crops
                .iter()
                .map(|c| Reading {
                    id: format!("{doc}:{}", c.id),
                    ms: u64::MAX,
                    text: "\"".repeat(MAX_CROP_TEXT),
                    tokens: u32::MAX,
                })
                .collect(),
        };
        let written = serde_json::to_vec_pretty(&readings).unwrap().len();
        assert!(written > 2 * 2 * MAX_CROP_TEXT);
        assert_eq!(
            longest_readings_len(std::slice::from_ref(&job)).unwrap(),
            written + READINGS_DIAG_RESERVE
        );
    }

    #[test]
    fn pages_staged_with_other_settings_are_bundled_apart() {
        let tmp = tempfile::tempdir().unwrap();
        let page_dir = tmp.path().join("pages");
        let units_dir = tmp.path().join("units");
        std::fs::create_dir_all(&units_dir).unwrap();
        // Pages 1 and 3 left by an earlier run with a two-hour GPU deadline,
        // pages 2 and 4 staged now with four hours.
        for i in 1..=4 {
            let doc = format!("sn83045462_1890-05-03_ed-1_seq-{i}");
            page_unit(&page_dir, &doc, 2);
            if i % 2 == 1 {
                let path = page_dir.join(&doc).join(JOB_FILE);
                let mut job: Job = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
                job.gpu_timeout_secs = 7200;
                job.id = job.identity().unwrap();
                std::fs::write(&path, serde_json::to_vec_pretty(&job).unwrap()).unwrap();
            }
        }
        assert_eq!(
            pack_bundles(
                &page_dir,
                &units_dir,
                16,
                None,
                0,
                NO_HOLD,
                None,
                &held(&units_dir)
            )
            .unwrap(),
            (2, 0)
        );
        let mut seen = Vec::new();
        for e in std::fs::read_dir(&units_dir).unwrap() {
            let job: Job =
                serde_json::from_slice(&std::fs::read(e.unwrap().path().join(JOB_FILE)).unwrap())
                    .unwrap();
            let mut per_page = BTreeSet::new();
            for bp in &job.pages {
                let page: Job = serde_json::from_slice(
                    &std::fs::read(page_dir.join(&bp.doc_id).join(JOB_FILE)).unwrap(),
                )
                .unwrap();
                assert_eq!(
                    bundle_deadline(page.gpu_timeout_secs, job.pages.len()),
                    job.gpu_timeout_secs,
                    "{}",
                    bp.doc_id
                );
                per_page.insert(page.gpu_timeout_secs);
            }
            assert_eq!(per_page.len(), 1);
            seen.push((*per_page.first().unwrap(), job.pages.len()));
        }
        seen.sort_unstable();
        assert_eq!(seen, [(7200, 2), (14_400, 2)]);

        // write_bundle refuses a mixed set outright.
        let mixed = [
            page_dir.join("sn83045462_1890-05-03_ed-1_seq-1"),
            page_dir.join("sn83045462_1890-05-03_ed-1_seq-2"),
        ];
        assert!(write_bundle(&tmp.path().join("mixed"), &mixed).is_err());
        assert!(!tmp.path().join("mixed").exists());
    }

    /// A staged page unit whose crops are `rects` of the synthetic page.
    fn page_unit_cropped(page_dir: &Path, doc_id: &str, rects: &[[u32; 4]]) {
        page_unit(page_dir, doc_id, rects.len());
        let path = page_dir.join(doc_id).join(JOB_FILE);
        let mut job: Job = serde_json::from_slice(&std::fs::read(&path).unwrap()).unwrap();
        for (c, rect) in job.crops.iter_mut().zip(rects) {
            c.rect = *rect;
            c.loc_text = "a".into();
        }
        job.id = job.identity().unwrap();
        job.validate().unwrap();
        std::fs::write(path, serde_json::to_vec_pretty(&job).unwrap()).unwrap();
    }

    /// Each crop's PNG as the native worker reads it from the unit in `dir`.
    fn crop_pngs(dir: &Path) -> Vec<Vec<u8>> {
        let job: Job = serde_json::from_slice(&std::fs::read(dir.join(JOB_FILE)).unwrap()).unwrap();
        job.validate().unwrap();
        let blob = std::fs::read(dir.join(PAGE_FILE)).unwrap();
        assert!(job.shipped().matches(&blob));
        let mut pages = usnm_ocr_quality::qwen_pages::QwenPages::open(&job, &blob).unwrap();
        job.crops
            .iter()
            .map(|c| {
                let (image, c) = pages.cut_for(&job, &blob, c).unwrap();
                crate::qwen::work::crop_png(image, &c).unwrap()
            })
            .collect()
    }

    #[test]
    fn a_precut_bundle_ships_its_crops_and_reads_the_same_pixels() {
        let tmp = tempfile::tempdir().unwrap();
        let page_dir = tmp.path().join("pages");
        let dirs: Vec<PathBuf> = ["doc_a", "doc_b"]
            .iter()
            .map(|d| {
                page_unit_cropped(&page_dir, d, &[[60, 100, 1260, 156], [60, 300, 1100, 356]]);
                page_dir.join(d)
            })
            .collect();
        let plain = write_bundle(&tmp.path().join("plain"), &dirs).unwrap();
        assert_eq!((plain.v, plain.precut.is_some()), (VERSION, false));
        let plain_json = std::fs::read(tmp.path().join("plain").join(JOB_FILE)).unwrap();
        assert!(
            !String::from_utf8(plain_json).unwrap().contains("precut"),
            "a bundle that ships its pages is written as before"
        );

        let dir = tmp.path().join("cut");
        let cut = write_bundle_with(&dir, &dirs, &[], Some(SnippetFormat::Png)).unwrap();
        cut.validate().unwrap();
        assert_eq!(cut.v, usnm_ocr_contract::qwen::VERSION_PRECUT);
        assert_ne!(cut.id, plain.id);
        // The pages, crops and settings are the full-page bundle's.
        assert_eq!(
            (&cut.input, &cut.pages, &cut.crops),
            (&plain.input, &plain.pages, &plain.crops)
        );
        let blob = std::fs::read(dir.join(PAGE_FILE)).unwrap();
        let precut = cut.precut.as_ref().unwrap();
        assert!(cut.shipped().matches(&blob));
        assert_eq!(precut.input.source, "precut:png");
        assert_eq!(precut.snippets.len(), 4);
        assert!(precut.input.bytes < plain.input.bytes);
        let membership: Membership =
            serde_json::from_slice(&std::fs::read(dir.join(MEMBERSHIP_FILE)).unwrap()).unwrap();
        membership.check(&cut).unwrap();
        assert_eq!(
            crop_pngs(&dir),
            crop_pngs(&tmp.path().join("plain")),
            "a PNG snippet is the crop the worker would have cut"
        );

        let dir = tmp.path().join("jpeg");
        let jpeg = write_bundle_with(&dir, &dirs, &[], Some(SnippetFormat::Jpeg)).unwrap();
        assert_eq!(jpeg.precut.as_ref().unwrap().input.source, "precut:jpeg");
        assert_ne!(jpeg.id, cut.id);
        for (png, c) in crop_pngs(&dir).iter().zip(&jpeg.crops) {
            let [x0, y0, x1, y1] = c.rect;
            assert_eq!(
                image::load_from_memory(png).unwrap().dimensions(),
                (x1 - x0, y1 - y0)
            );
        }
    }

    #[test]
    fn a_precut_bundle_that_would_not_be_smaller_ships_its_pages() {
        let tmp = tempfile::tempdir().unwrap();
        let page_dir = tmp.path().join("pages");
        // The whole page many times over is more bytes than the page.
        page_unit_cropped(&page_dir, "doc_a", &[[0, 0, 1400, 1400]; 24]);
        let dirs = [page_dir.join("doc_a")];
        let dir = tmp.path().join("bundle");
        let job = write_bundle_with(&dir, &dirs, &[], Some(SnippetFormat::Png)).unwrap();
        assert_eq!((job.v, job.precut.is_some()), (VERSION, false));
        assert!(job
            .input
            .matches(&std::fs::read(dir.join(PAGE_FILE)).unwrap()));
        assert_eq!(job, write_bundle(&tmp.path().join("plain"), &dirs).unwrap());
    }

    #[tokio::test]
    async fn precut_is_refused_without_bundles() {
        let tmp = tempfile::tempdir().unwrap();
        let opts = Options {
            quality_root: tmp.path().join("quality"),
            root: tmp.path().join("qwen"),
            engine: engine(),
            gpu_timeout_secs: 14_400,
            cpu_timeout_secs: 7200,
            max_tokens_per_1000px2: 4,
            prompt_version: PROMPT_VERSION,
            model: None,
            max_pages: 20,
            bundle_size: 1,
            page_records: None,
            max_hold_secs: 0,
            crop_rule: Default::default(),
            crop_res: Default::default(),
            precut: Some(SnippetFormat::Png),
        };
        let err = run(&opts).await.unwrap_err();
        assert!(format!("{err:#}").contains("--precut"), "{err:#}");
        assert!(!opts.root.exists());
    }

    #[tokio::test]
    async fn precut_is_refused_on_a_root_the_refill_controller_admits_from() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path().join("qwen");
        std::fs::create_dir_all(&root).unwrap();
        std::fs::write(root.join(CONTROLLER_AUDIT_FILE), "{}").unwrap();
        let opts = |precut| Options {
            quality_root: tmp.path().join("quality"),
            root: root.clone(),
            engine: engine(),
            gpu_timeout_secs: 14_400,
            cpu_timeout_secs: 7200,
            max_tokens_per_1000px2: 4,
            prompt_version: PROMPT_VERSION,
            model: None,
            max_pages: 20,
            bundle_size: 4,
            page_records: None,
            max_hold_secs: 0,
            crop_rule: Default::default(),
            crop_res: Default::default(),
            precut,
        };
        for format in [SnippetFormat::Png, SnippetFormat::Jpeg] {
            let err = run(&opts(Some(format))).await.unwrap_err();
            let message = format!("{err:#}");
            assert!(message.contains("--precut"), "{message}");
            assert!(message.contains("refill controller"), "{message}");
        }
        // Nothing was staged or claimed in the root.
        let left: Vec<_> = std::fs::read_dir(&root)
            .unwrap()
            .map(|e| e.unwrap().file_name())
            .collect();
        assert_eq!(left, [std::ffi::OsString::from(CONTROLLER_AUDIT_FILE)]);
        // Without --precut the same root is not refused for its audit file.
        if let Err(err) = run(&opts(None)).await {
            assert!(!format!("{err:#}").contains("refill controller"), "{err:#}");
        }
    }

    #[test]
    fn bundle_json_len_is_the_written_size() {
        let tmp = tempfile::tempdir().unwrap();
        let page_dir = tmp.path().join("pages");
        let docs = [
            "sn83045462_1890-05-03_ed-1_seq-1",
            "sn83045462_1890-05-03_ed-1_seq-2",
        ];
        for d in docs {
            page_unit(&page_dir, d, 2);
        }
        let dirs: Vec<PathBuf> = docs.iter().map(|d| page_dir.join(d)).collect();
        let jobs: Vec<Job> = dirs
            .iter()
            .map(|d| serde_json::from_slice(&std::fs::read(d.join(JOB_FILE)).unwrap()).unwrap())
            .collect();
        let out = tmp.path().join("bundle");
        write_bundle(&out, &dirs).unwrap();
        assert_eq!(
            bundle_json_len(&jobs).unwrap(),
            std::fs::read(out.join(JOB_FILE)).unwrap().len()
        );
    }

    #[test]
    fn synthetic_page_cuts_both_lines() {
        let tmp = tempfile::tempdir().unwrap();
        let j = synthetic_unit(tmp.path(), engine(), 2, 600, 4).unwrap();
        assert_eq!(j.crops.len(), 2);
        let mut texts: Vec<&str> = j.crops.iter().map(|c| c.loc_text.as_str()).collect();
        texts.sort();
        assert_eq!(
            texts,
            ["HELLO NEWSPAPER WORLD NOW", "QUICK BROWN FOX JUMPS"]
        );
        let page =
            image::load_from_memory(&std::fs::read(tmp.path().join(PAGE_FILE)).unwrap()).unwrap();
        for c in &j.crops {
            let png = crate::qwen::work::crop_png(&page, c).unwrap();
            let cut = image::load_from_memory(&png).unwrap().to_luma8();
            let ink = cut.pixels().filter(|p| p.0[0] < 128).count();
            assert!(ink > 2000, "crop {} has {ink} ink pixels", c.id);
        }
        assert!(!tmp.path().join("synthetic-page.jpg").exists());
    }
}
