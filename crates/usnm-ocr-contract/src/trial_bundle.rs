//! Trial units of several pages and engine settings (docs/boinc/apps/trial-models.md). Every page
//! is read by the image's own `eng` with production's settings, the control, and then by each
//! other pair of a model and a variant of the settings. For study only, as [`crate::trial`],
//! whose units of one page this format stands beside.
use crate::boinc::{self, is_sha256, sha256, MAX_ALTO, MAX_TEXT};
use crate::trial::{
    check_campaign, check_detail, check_engine, check_figures, check_model_name, check_models,
    check_timeout, Control, FailureClass, Model, Scan, Span, CONTROL, MAX_MODELS,
};
use anyhow::{ensure, Context};
use serde::{Deserialize, Serialize};
use sha2::{Digest as _, Sha256};
use std::collections::BTreeSet;
use std::io::Read as _;

pub const VERSION: u32 = 1;
pub const KIND: &str = "trial_bundle";
/// The unit's request in the BOINC slot. The batch and the names of the results are
/// [`crate::trial`]'s.
pub const JOB_FILE: &str = "trial_bundle.json";
/// The slot input with every page's scan, one after the other, in the order of [`Job::pages`].
pub const SCANS_FILE: &str = "pages";
/// The name of the settings that production reads with, always the first variant.
pub const PRODUCTION: &str = "production";

pub const MAX_PAGES: usize = 32;
pub const MAX_TRY: u32 = 99;
pub const MAX_VARIANTS: usize = 8;
/// Readings of one page, the control included.
pub const MAX_READINGS: usize = 9;
/// Readings of the whole unit.
pub const MAX_UNIT_READINGS: usize = 90;
pub const MAX_SCANS: u64 = 512 << 20;
pub const MAX_JSON: usize = 256 << 10;
pub const MAX_BUDGET_SECS: u32 = 6 * 3600;
pub const MAX_MARGIN_SECS: u32 = 48 * 3600;
pub const MAX_RESULT: usize = 1 << 20;
/// The most bytes of every text together.
pub const MAX_TEXTS: u64 = 16 << 20;
/// The most bytes of every packed layout and extra output together.
pub const MAX_LAYOUTS: u64 = 64 << 20;

/// One page of the unit.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Page {
    pub doc_id: String,
    /// Which time the page is sent, from 1. A unit can hold first and repeated pages.
    pub r#try: u32,
    /// Where the scan starts in [`SCANS_FILE`].
    pub offset: u64,
    pub bytes: u64,
    pub sha256: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Engine {
    /// As [`crate::trial::Engine`]'s.
    pub image: String,
    pub bases: Vec<String>,
    pub version: String,
    /// The deadline of one reading.
    pub timeout_secs: u32,
}

/// How a grey scan is made black and white. Sizes and factors are in thousandths, so that a value
/// has one spelling only and its checksum is the same in every language.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum Binarisation {
    /// Tesseract's own, and production's.
    Otsu,
    LeptonicaOtsu {
        /// Of a tile, as a part of the dpi: `thresholding_tile_size`.
        tile_size_milli: u32,
        /// Of the smoothing, as a part of the dpi: `thresholding_smooth_kernel_size`.
        smooth_kernel_size_milli: u32,
        /// `thresholding_score_fraction`.
        score_fraction_milli: u32,
    },
    Sauvola {
        /// As a part of the dpi: `thresholding_window_size`.
        window_size_milli: u32,
        /// `thresholding_kfactor`.
        kfactor_milli: u32,
    },
}

/// What the worker makes of a page's scan before Tesseract reads it, in
/// `usnm_boinc::trial::prepare`. Each has fixed values. The form has the scan's size in pixels, so
/// the boxes of every reading can be compared. Tesseract reads a form as it reads a scan, and so
/// also makes one that is black and white already black and white again, as [`Settings`] say.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Preparation {
    /// Tesseract gets the scan itself, as production's does.
    None,
    /// Divided by the paper's grey, so that the paper is white.
    Flat80,
    /// Black and white by Wolf's threshold.
    Wolf,
    /// The same after the contrast was evened out (CLAHE).
    Clahewolf,
    /// Smoothed, but not across edges.
    Bilateral,
}

/// Everything a variant can change. Each but the preparation is a parameter of Tesseract 5.5.0 and
/// none of them makes it read or write another file. Its switches for the dictionaries (`load_system_dawg` and
/// `load_freq_dawg`) are left out: 5.5.0 doesn't give them to its LSTM recogniser, so they change
/// nothing.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Settings {
    /// 3, 4, 6 or 11. Modes 1 and 12 need `osd`, which the image leaves out.
    pub psm: u8,
    pub dpi: u16,
    pub preparation: Preparation,
    pub binarisation: Binarisation,
    /// `invert_threshold`, in thousandths. 0 never looks for light text on dark.
    pub invert_threshold_milli: u32,
    /// Also return the words with their boxes and confidence.
    pub tsv: bool,
    /// Also return the hOCR, with baselines and letter heights.
    pub hocr: bool,
    /// Boxes of single characters in the hOCR.
    pub hocr_char_boxes: bool,
}
impl Settings {
    pub fn production() -> Self {
        Self {
            psm: 3,
            dpi: 300,
            preparation: Preparation::None,
            binarisation: Binarisation::Otsu,
            invert_threshold_milli: 700,
            tsv: false,
            hocr: false,
            hocr_char_boxes: false,
        }
    }

    /// The sha256 of the settings as JSON with sorted keys and no spaces.
    pub fn sha256(&self) -> anyhow::Result<String> {
        // A `Value`'s keys are sorted.
        let canonical = serde_json::to_vec(&serde_json::to_value(self)?)?;
        Ok(sha256(&canonical))
    }

    pub fn validate(&self) -> anyhow::Result<()> {
        ensure!(
            [3, 4, 6, 11].contains(&self.psm),
            "the page segmentation mode must be 3, 4, 6 or 11"
        );
        ensure!(
            (70..=1200).contains(&self.dpi),
            "the dpi must be 70 to 1200"
        );
        let within = |name: &str, value: u32, least: u32, most: u32| {
            ensure!(
                (least..=most).contains(&value),
                "{name} must be {least} to {most}"
            );
            Ok(())
        };
        match self.binarisation {
            Binarisation::Otsu => {}
            Binarisation::LeptonicaOtsu {
                tile_size_milli,
                smooth_kernel_size_milli,
                score_fraction_milli,
            } => {
                within("tile_size_milli", tile_size_milli, 50, 4000)?;
                within("smooth_kernel_size_milli", smooth_kernel_size_milli, 0, 500)?;
                within("score_fraction_milli", score_fraction_milli, 0, 500)?;
            }
            Binarisation::Sauvola {
                window_size_milli,
                kfactor_milli,
            } => {
                within("window_size_milli", window_size_milli, 20, 2000)?;
                within("kfactor_milli", kfactor_milli, 0, 1000)?;
            }
        }
        within(
            "invert_threshold_milli",
            self.invert_threshold_milli,
            0,
            1000,
        )?;
        ensure!(
            self.hocr || !self.hocr_char_boxes,
            "character boxes need the hOCR"
        );
        Ok(())
    }

    /// Every setting but the dpi as a Tesseract parameter, `name=value`. All are named, also when
    /// they are as in production: a model file can hold values of its own, which apply where
    /// nothing is said. They would even replace the mode of `--psm`, which Tesseract takes only
    /// while its mode is still the default.
    pub fn parameters(&self) -> Vec<String> {
        let milli = |name: &str, v: u32| format!("{name}={}.{:03}", v / 1000, v % 1000);
        let mut p = vec![format!("tessedit_pageseg_mode={}", self.psm)];
        match self.binarisation {
            Binarisation::Otsu => p.push("thresholding_method=0".to_owned()),
            Binarisation::LeptonicaOtsu {
                tile_size_milli,
                smooth_kernel_size_milli,
                score_fraction_milli,
            } => p.extend([
                "thresholding_method=1".to_owned(),
                milli("thresholding_tile_size", tile_size_milli),
                milli("thresholding_smooth_kernel_size", smooth_kernel_size_milli),
                milli("thresholding_score_fraction", score_fraction_milli),
            ]),
            Binarisation::Sauvola {
                window_size_milli,
                kfactor_milli,
            } => p.extend([
                "thresholding_method=2".to_owned(),
                milli("thresholding_window_size", window_size_milli),
                milli("thresholding_kfactor", kfactor_milli),
            ]),
        }
        p.push(milli("invert_threshold", self.invert_threshold_milli));
        for (name, on) in [
            ("tessedit_create_tsv", self.tsv),
            ("tessedit_create_hocr", self.hocr),
            ("hocr_char_boxes", self.hocr_char_boxes),
        ] {
            p.push(format!("{name}={}", u8::from(on)));
        }
        p
    }
}

/// A named set of settings.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Variant {
    pub name: String,
    /// [`Settings::sha256`].
    pub sha256: String,
    pub settings: Settings,
}
impl Variant {
    pub fn new(name: &str, settings: Settings) -> anyhow::Result<Self> {
        Ok(Self {
            name: name.to_owned(),
            sha256: settings.sha256()?,
            settings,
        })
    }
}

/// One reading that every page gets.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct JobReading {
    pub name: String,
    /// [`CONTROL`] or the name of a sent model.
    pub model: String,
    /// The name of a variant.
    pub variant: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Job {
    pub v: u32,
    /// Always [`KIND`].
    pub kind: String,
    pub campaign: String,
    /// [`SCANS_FILE`].
    pub scans: Scan,
    pub pages: Vec<Page>,
    pub engine: Engine,
    /// `eng`, which the image has.
    pub control: Control,
    /// The models sent with the unit, as `model_0`, `model_1` and so on.
    pub models: Vec<Model>,
    pub variants: Vec<Variant>,
    /// The readings of each page, in their order. The first is the control's.
    pub readings: Vec<JobReading>,
    /// Whether to return the [`Measures`] of each page.
    pub measure_pages: bool,
    /// The engine time after which no new page is started.
    pub budget_secs: u32,
    /// How long before BOINC's deadline the last new page may start.
    pub page_margin_secs: u32,
    /// How long before BOINC's deadline the last new reading may start.
    pub reading_margin_secs: u32,
}

/// The names of the models, variants or readings of a job.
fn check_names<'a>(what: &str, names: impl Iterator<Item = &'a String>) -> anyhow::Result<()> {
    let mut seen = BTreeSet::new();
    for name in names {
        check_model_name(name).with_context(|| format!("a {what}'s name"))?;
        ensure!(seen.insert(name), "{what} {name} is named twice");
    }
    Ok(())
}

impl Job {
    /// The bytes of [`JOB_FILE`]. A job has this one spelling.
    pub fn to_file(&self) -> anyhow::Result<Vec<u8>> {
        Ok(serde_json::to_vec(self)?)
    }
    /// The valid job in the bytes of a [`JOB_FILE`].
    pub fn from_file(file: &[u8]) -> anyhow::Result<Self> {
        ensure!(file.len() <= MAX_JSON, "the job is over its size limit");
        let job: Self = serde_json::from_slice(file)?;
        job.validate()?;
        ensure!(
            job.to_file()? == file,
            "the job file is not spelled as its identity needs"
        );
        Ok(job)
    }
    /// The sha256 of the job file.
    pub fn identity(&self) -> anyhow::Result<String> {
        Ok(sha256(&self.to_file()?))
    }
    pub fn workunit(&self) -> anyhow::Result<String> {
        Ok(format!("usnm_trial_{}", self.identity()?))
    }
    /// The checksum of a reading's model, and its variant. Not none in a valid job.
    pub fn of(&self, reading: &JobReading) -> Option<(&str, &Variant)> {
        let model = if reading.model == CONTROL {
            &self.control.sha256
        } else {
            &self.models.iter().find(|m| m.name == reading.model)?.sha256
        };
        let variant = self.variants.iter().find(|v| v.name == reading.variant)?;
        Some((model, variant))
    }

    pub fn validate(&self) -> anyhow::Result<()> {
        ensure!(self.v == VERSION, "unsupported trial bundle version");
        ensure!(self.kind == KIND, "not a trial bundle");
        check_campaign(&self.campaign)?;
        self.check_pages()?;
        let e = &self.engine;
        check_engine(&e.image, &e.bases, &e.version)?;
        check_timeout(e.timeout_secs)?;
        ensure!(
            self.control.name == CONTROL && is_sha256(&self.control.sha256),
            "the control must be {CONTROL} with its checksum"
        );
        ensure!(
            self.models.len() <= MAX_MODELS,
            "a trial sends at most {MAX_MODELS} models"
        );
        check_models(&self.models)?;
        self.check_variants()?;
        self.check_readings()?;
        ensure!(
            (1..=MAX_BUDGET_SECS).contains(&self.budget_secs),
            "invalid time budget"
        );
        // A reading may start this close to the deadline, so it must be able to end before it.
        ensure!(
            e.timeout_secs <= self.reading_margin_secs
                && self.reading_margin_secs <= self.page_margin_secs
                && self.page_margin_secs <= MAX_MARGIN_SECS,
            "the margins must be at least one reading's deadline, the page's the longer one"
        );
        ensure!(
            self.to_file()?.len() <= MAX_JSON,
            "the job is over its size limit"
        );
        Ok(())
    }

    fn check_pages(&self) -> anyhow::Result<()> {
        ensure!(
            (1..=MAX_PAGES).contains(&self.pages.len()),
            "a trial bundle has 1 to {MAX_PAGES} pages"
        );
        ensure!(is_sha256(&self.scans.sha256), "invalid scans checksum");
        let (mut end, mut seen) = (0, BTreeSet::new());
        for p in &self.pages {
            crate::quality::check_doc_id(&p.doc_id)?;
            ensure!(seen.insert(&p.doc_id), "page {} is there twice", p.doc_id);
            ensure!((1..=MAX_TRY).contains(&p.r#try), "invalid try number");
            ensure!(is_sha256(&p.sha256), "invalid scan checksum");
            ensure!(
                (1..=boinc::MAX_SCAN as u64).contains(&p.bytes),
                "invalid scan size"
            );
            ensure!(p.offset == end, "the scans do not follow each other");
            end += p.bytes;
        }
        ensure!(
            end == self.scans.bytes && end <= MAX_SCANS,
            "invalid size of the scans"
        );
        Ok(())
    }

    fn check_variants(&self) -> anyhow::Result<()> {
        ensure!(
            (1..=MAX_VARIANTS).contains(&self.variants.len()),
            "a trial bundle has 1 to {MAX_VARIANTS} variants"
        );
        check_names("variant", self.variants.iter().map(|v| &v.name))?;
        let first = &self.variants[0];
        ensure!(
            first.name == PRODUCTION && first.settings == Settings::production(),
            "the first variant must be {PRODUCTION}'s settings"
        );
        let mut seen = BTreeSet::new();
        for v in &self.variants {
            let checked = || {
                v.settings.validate()?;
                ensure!(
                    v.sha256 == v.settings.sha256()?,
                    "its checksum is not its settings'"
                );
                Ok(())
            };
            checked().with_context(|| format!("variant {}", v.name))?;
            ensure!(
                seen.insert(&v.sha256),
                "variant {} has another's settings",
                v.name
            );
        }
        Ok(())
    }

    fn check_readings(&self) -> anyhow::Result<()> {
        ensure!(
            (1..=MAX_READINGS).contains(&self.readings.len()),
            "a page has 1 to {MAX_READINGS} readings"
        );
        ensure!(
            self.readings.len() * self.pages.len() <= MAX_UNIT_READINGS,
            "a unit has at most {MAX_UNIT_READINGS} readings"
        );
        let first = &self.readings[0];
        ensure!(
            first.name == CONTROL && first.model == CONTROL && first.variant == PRODUCTION,
            "the first reading must be {CONTROL} with {PRODUCTION}'s settings"
        );
        check_names("reading", self.readings[1..].iter().map(|r| &r.name))?;
        let mut seen = BTreeSet::new();
        for r in &self.readings {
            ensure!(
                self.of(r).is_some(),
                "reading {} has a model or variant that the job does not",
                r.name
            );
            ensure!(
                seen.insert((&r.model, &r.variant)),
                "reading {} is there twice",
                r.name
            );
        }
        for m in &self.models {
            ensure!(
                self.readings.iter().any(|r| r.model == m.name),
                "model {} is sent for no reading",
                m.name
            );
        }
        for v in &self.variants {
            ensure!(
                self.readings.iter().any(|r| r.variant == v.name),
                "no reading has variant {}",
                v.name
            );
        }
        Ok(())
    }
}

/// An output kept as gzip.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Packed {
    /// Where the gzip is in [`crate::trial::LAYOUTS_FILE`], and its sum.
    pub gzip: Span,
    /// Of the output itself.
    pub bytes: u64,
    pub sha256: String,
}
impl Packed {
    /// Packs `bytes`. The gzip has no time or name in it, so the same bytes pack the same way.
    pub fn pack(bytes: &[u8]) -> std::io::Result<(Self, Vec<u8>)> {
        use std::io::Write as _;
        let mut gz = flate2::write::GzEncoder::new(vec![], flate2::Compression::default());
        gz.write_all(bytes)?;
        let gz = gz.finish()?;
        let packed = Self {
            gzip: Span::push(&mut vec![], &gz),
            bytes: bytes.len() as u64,
            sha256: sha256(bytes),
        };
        Ok((packed, gz))
    }
    /// The output in `all`, never more than [`MAX_ALTO`] bytes whatever the gzip says.
    pub fn unpack(&self, all: &[u8]) -> anyhow::Result<Vec<u8>> {
        ensure!(self.bytes <= MAX_ALTO as u64, "an output is over its limit");
        let mut bytes = vec![];
        flate2::read::GzDecoder::new(self.gzip.of(all)?)
            .take(self.bytes + 1)
            .read_to_end(&mut bytes)
            .context("unpacking an output")?;
        ensure!(
            bytes.len() as u64 == self.bytes && sha256(&bytes) == self.sha256,
            "an unpacked output's checksum does not match"
        );
        Ok(bytes)
    }
}

/// Why a page or a reading was not read. None of these says anything of the model.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Reason {
    /// The unit had used its engine time.
    Budget,
    /// Too near BOINC's deadline.
    Deadline,
    /// The results were at their size limit.
    OutputCap,
    /// The computer had too little memory, or ended the engine for it.
    Memory,
    /// The engine was killed again and again, and nothing said why.
    Killed,
    /// The worker was stopped during the reading each time it started it.
    CutOff,
    /// The worker could not decode the scan to prepare it. Tesseract has a decoder of its own.
    Undecoded,
}

// A unit has at most 90 of these.
#[allow(clippy::large_enum_variant)]
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum Outcome {
    Ok {
        text: Span,
        layout: Packed,
        /// There when the variant asks for it, and only then. So is the hOCR.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        tsv: Option<Packed>,
        #[serde(default, skip_serializing_if = "Option::is_none")]
        hocr: Option<Packed>,
    },
    /// The model or variant failed on the page.
    Failed {
        class: FailureClass,
        code: Option<i32>,
        signal: Option<i32>,
        /// The end of the engine's stderr, or what was wrong with its output.
        detail: Option<String>,
    },
    NotRead {
        reason: Reason,
    },
}
impl Outcome {
    /// The packed outputs, in the order of the file.
    pub fn packed(&self) -> impl Iterator<Item = &Packed> {
        let (layout, tsv, hocr) = match self {
            Self::Ok {
                layout, tsv, hocr, ..
            } => (Some(layout), tsv.as_ref(), hocr.as_ref()),
            _ => (None, None, None),
        };
        [layout, tsv, hocr].into_iter().flatten()
    }
    /// As [`Outcome::packed`], to say where they are.
    pub fn packed_mut(&mut self) -> impl Iterator<Item = &mut Packed> {
        let (layout, tsv, hocr) = match self {
            Self::Ok {
                layout, tsv, hocr, ..
            } => (Some(layout), tsv.as_mut(), hocr.as_mut()),
            _ => (None, None, None),
        };
        [layout, tsv, hocr].into_iter().flatten()
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Reading {
    pub name: String,
    pub model: String,
    pub model_sha256: String,
    pub variant: String,
    /// The sum that the worker itself made of the settings it read with.
    pub variant_sha256: String,
    pub outcome: Outcome,
    /// As [`crate::trial::Reading`]'s, of the last try. None for a reading that was not tried.
    pub seconds: Option<f64>,
    pub cpu_seconds: Option<f64>,
    pub peak_rss_kib: Option<u64>,
    /// The form that Tesseract was given. None when the variant prepares none, or when it was not
    /// made.
    pub preparation: Option<Prepared>,
}

/// A prepared form. The form itself is not returned.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Prepared {
    /// [`Prepared::sum`].
    pub sha256: String,
    /// The time to decode the scan and to make the form. Readings of a page that share a form
    /// have the same.
    pub seconds: f64,
}
impl Prepared {
    /// The sha256 of a grey picture: its width and its height, each as 4 bytes with the lowest
    /// first, and then one byte for each pixel, row by row from the top.
    pub fn sum(width: u32, height: u32, pixels: &[u8]) -> String {
        let mut sum = Sha256::new();
        sum.update(width.to_le_bytes());
        sum.update(height.to_le_bytes());
        sum.update(pixels);
        sum.finalize().iter().map(|b| format!("{b:02x}")).collect()
    }
}

/// What a page's picture is like, measured on the grey scan before any preparation. Ink is what is
/// darker than four fifths of the mean of the 101 by 101 pixels around it. The paper is the page
/// without its letters: a closing by a disc of three capitals' height, smoothed.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Measures {
    /// The height of capitals in pixels. None when the page has too few letters to tell.
    pub capital: Option<f64>,
    /// The connected parts of the page that look like a letter.
    pub letters: u64,
    /// The median grey of the paper, 255 being white.
    pub paper: f64,
    /// The standard deviation of the paper's grey.
    pub unevenness: f64,
    /// The part of the pixels that is ink.
    pub ink_share: f64,
    /// The mean grey of everything but ink, less that of ink.
    pub contrast: f64,
    /// The mean width of a stroke in pixels: twice the ink, divided by the pixels along its edge.
    pub stroke: f64,
}
impl Measures {
    fn check(&self) -> anyhow::Result<()> {
        let grey = 0.0..=255.0;
        ensure!(
            self.capital.is_none_or(|c| (1.0..=1000.0).contains(&c))
                && grey.contains(&self.paper)
                && grey.contains(&self.unevenness)
                && (0.0..=1.0).contains(&self.ink_share)
                && (-255.0..=255.0).contains(&self.contrast)
                && self.stroke.is_finite()
                && self.stroke >= 0.0,
            "a measure of the picture is out of its range"
        );
        Ok(())
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum PageState {
    /// The control read the page. Each of the job's readings is there with its own outcome.
    Read,
    /// The control failed, so there is nothing to compare with. Only its reading is there.
    ControlFailed,
    /// The scan is not the job's, or can't be decoded. No readings.
    BadScan { detail: String },
    /// The control did not read the page. No readings.
    NotRead { reason: Reason },
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PageResult {
    pub doc_id: String,
    /// The job's.
    pub r#try: u32,
    pub state: PageState,
    /// None when the job asks for none, or when the page was not loaded, or could not be decoded or
    /// measured.
    pub measures: Option<Measures>,
    pub readings: Vec<Reading>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Result {
    pub v: u32,
    /// Always [`KIND`].
    pub kind: String,
    pub job_sha256: String,
    /// The next three are as [`crate::trial::Result`]'s.
    pub engine_version: String,
    pub engine_base: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub host_id: Option<u64>,
    /// The engine time of the unit, also of readings that were cut off, and the time to prepare and
    /// measure the pages.
    pub engine_seconds: f64,
    /// The job's pages in the job's order.
    pub pages: Vec<PageResult>,
    pub completed_at: String,
}

impl Result {
    /// Checks that this is a whole result of `job`, and returns how many bytes its texts and its
    /// layouts have. What those bytes are is for [`Result::check_bytes`].
    pub fn check(&self, job: &Job) -> anyhow::Result<(u64, u64)> {
        ensure!(
            self.v == VERSION && self.kind == KIND,
            "unsupported trial bundle result version"
        );
        ensure!(
            self.job_sha256 == job.identity()?,
            "the result is of another job"
        );
        ensure!(
            self.engine_version == job.engine.version,
            "the result is of another engine version"
        );
        ensure!(
            job.engine.bases.contains(&self.engine_base),
            "the result is of another Tesseract image"
        );
        ensure!(
            self.engine_seconds.is_finite() && self.engine_seconds >= 0.0,
            "invalid engine time"
        );
        chrono::DateTime::parse_from_rfc3339(&self.completed_at)?;
        ensure!(
            self.pages
                .iter()
                .map(|p| (&p.doc_id, p.r#try))
                .eq(job.pages.iter().map(|p| (&p.doc_id, p.r#try))),
            "the pages are not the job's in order"
        );
        let mut ends = (0, 0);
        for page in &self.pages {
            page.check(job, &mut ends)
                .with_context(|| page.doc_id.clone())?;
        }
        ensure!(
            ends.0 <= MAX_TEXTS && ends.1 <= MAX_LAYOUTS,
            "the readings are over their size limit"
        );
        Ok(ends)
    }

    /// Checks a result that [`Result::check`] took against its files.
    pub fn check_bytes(&self, texts: &[u8], layouts: &[u8]) -> anyhow::Result<()> {
        let mut ends = (0, 0);
        for page in &self.pages {
            for r in &page.readings {
                let Outcome::Ok { text, .. } = &r.outcome else {
                    continue;
                };
                let checked = || {
                    std::str::from_utf8(text.of(texts)?).context("the text is not UTF-8")?;
                    for p in r.outcome.packed() {
                        p.unpack(layouts)?;
                    }
                    Ok::<_, anyhow::Error>(())
                };
                checked().with_context(|| format!("{} {}", page.doc_id, r.name))?;
                ends.0 += text.length;
                ends.1 += r.outcome.packed().map(|p| p.gzip.length).sum::<u64>();
            }
        }
        ensure!(
            ends == (texts.len() as u64, layouts.len() as u64),
            "the files hold more than the readings"
        );
        Ok(())
    }
}

impl PageResult {
    /// `ends` is where the readings so far end in the two files.
    fn check(&self, job: &Job, ends: &mut (u64, u64)) -> anyhow::Result<()> {
        let expected = match &self.state {
            PageState::Read => job.readings.len(),
            PageState::ControlFailed => 1,
            PageState::BadScan { detail } => {
                check_detail("the scan", Some(detail))?;
                0
            }
            PageState::NotRead { .. } => 0,
        };
        ensure!(
            self.readings.len() == expected,
            "the readings are not those of its state"
        );
        if let Some(measures) = &self.measures {
            ensure!(
                !matches!(self.state, PageState::BadScan { .. }),
                "a bad scan has no measures"
            );
            ensure!(job.measure_pages, "measures that the job did not ask for");
            measures.check()?;
        }
        if let Some(control) = self.readings.first() {
            ensure!(
                match self.state {
                    PageState::Read => matches!(control.outcome, Outcome::Ok { .. }),
                    _ => matches!(control.outcome, Outcome::Failed { .. }),
                },
                "the control's reading is not that of the page's state"
            );
        }
        for (r, of) in self.readings.iter().zip(&job.readings) {
            let (model_sha256, variant) = job.of(of).context("no such model or variant")?;
            ensure!(
                (&r.name, &r.model, &r.variant) == (&of.name, &of.model, &of.variant)
                    && r.model_sha256 == model_sha256
                    && r.variant_sha256 == variant.sha256,
                "the readings are not the job's in order"
            );
            r.check(&variant.settings, ends)?;
        }
        Ok(())
    }
}

impl Reading {
    fn check(&self, settings: &Settings, ends: &mut (u64, u64)) -> anyhow::Result<()> {
        let name = &self.name;
        check_figures(name, self.seconds, self.cpu_seconds, self.peak_rss_kib)?;
        let tried = !matches!(self.outcome, Outcome::NotRead { .. });
        match &self.preparation {
            Some(p) => ensure!(
                settings.preparation != Preparation::None
                    && is_sha256(&p.sha256)
                    && p.seconds.is_finite()
                    && p.seconds >= 0.0,
                "{name}: invalid or unasked preparation"
            ),
            None => ensure!(
                settings.preparation == Preparation::None || !tried,
                "{name}: read without the variant's preparation"
            ),
        }
        match &self.outcome {
            Outcome::Ok {
                text, tsv, hocr, ..
            } => {
                ensure!(
                    tsv.is_some() == settings.tsv && hocr.is_some() == settings.hocr,
                    "{name}: the extra outputs are not the variant's"
                );
                ensure!(
                    text.offset == ends.0,
                    "{name}: the texts do not follow each other"
                );
                ensure!(
                    text.length <= MAX_TEXT as u64,
                    "{name}: text over size limit"
                );
                ends.0 += text.length;
                for p in self.outcome.packed() {
                    ensure!(
                        p.gzip.offset == ends.1,
                        "{name}: the layouts do not follow each other"
                    );
                    ensure!(
                        p.gzip.length <= MAX_LAYOUTS && p.bytes <= MAX_ALTO as u64,
                        "{name}: an output is over its size limit"
                    );
                    ends.1 += p.gzip.length;
                }
            }
            Outcome::Failed { detail, .. } => check_detail(name, detail.as_ref())?,
            Outcome::NotRead { .. } => {}
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests;
