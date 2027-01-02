//! File-based jobs for the vision-language readings on BOINC (#522), the
//! app `usnm_qwen`: one page per workunit, a stratified sample of crops cut
//! from LoC's ALTO, each transcribed by Qwen3-VL on llama.cpp's server at
//! temperature 0. The model is a reader, never a judge: the unit returns
//! its text per crop, and every number is computed from that text on the
//! server. The app has a GPU and a CPU version; the result records the
//! device and model every run used.
//!
//! Every way a run ends is an outcome, including a unit the host could not
//! run at all (`unit_error`): the result and its diagnostics still upload.
use crate::boinc::{is_sha256, sha256};
use crate::quality::{check_doc_id, check_name, BundleSlice, Input, MAX_BUNDLE_SCAN, MAX_SCAN};
use anyhow::ensure;
use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;

pub const VERSION: u32 = 1;
/// A unit whose crops were cut when it was staged (#2089): `page.jpg` in the slot holds the
/// crops' images end to end, not the page. Every other job is [`VERSION`]. An app version from
/// before #2089 refuses these units, so stage them only once every dispatchable app version
/// reads them.
pub const VERSION_PRECUT: u32 = 2;
/// `qwen.json`: the job holds the crops with LoC's text for each (single-page or multi-page
/// bundle). A pre-cut crop takes about 900 bytes, so a unit of [`MAX_BUNDLE_CROPS`] about 2 MiB.
pub const MAX_JOB_JSON: usize = 4 * 1024 * 1024;
/// `readings.json`: [`MAX_BUNDLE_CROPS`] readings of [`MAX_CROP_TEXT`] each, every byte escaped
/// to two. The upload limit in `boinc/apps/usnm_qwen_out` is the same number.
pub const MAX_READINGS: usize = 36 * 1024 * 1024;
/// `result.json`.
pub const MAX_RESULT_JSON: usize = 64 * 1024;
/// `diag.txt`.
pub const MAX_DIAG: usize = 64 * 1024;
pub const MAX_ERROR: usize = 1024;
pub const MAX_CROPS: usize = crate::quality::MAX_CROPS as usize;
/// Maximum pages in a multi-page `usnm_qwen` bundle workunit (e.g. 3–4 pages on CPU, 15–20 on GPU).
pub const MAX_BUNDLE_PAGES: usize = 32;
/// Maximum total crops across a multi-page `usnm_qwen` bundle workunit: 32 pages of 64.
pub const MAX_BUNDLE_CROPS: usize = MAX_BUNDLE_PAGES * MAX_CROPS;

/// The limits of app versions up to 1.23, which refuse a larger unit. `qwen stage` and page mode
/// still stage within them, so their units stay as they were and every released version reads
/// them; `qwen benchmark-stage` stages up to the limits above.
pub const STAGE_MAX_JOB_JSON: usize = 512 * 1024;
/// See [`STAGE_MAX_JOB_JSON`]: the longest `readings.json` a staged unit may come to.
pub const STAGE_MAX_READINGS: usize = 4 * 1024 * 1024;
/// See [`STAGE_MAX_JOB_JSON`]: crops a staged bundle may hold.
pub const STAGE_MAX_BUNDLE_CROPS: usize = 256;
/// A unit longer than this many crops may go on without the few crops that keep failing on its
/// host, one for each part of this many crops.
pub const CROPS_PER_LEFT_OUT: usize = 256;

/// How many crops the worker may leave out of a unit of `crops` because each kept failing on its
/// host, rather than fail the unit: none in a unit of [`CROPS_PER_LEFT_OUT`] crops or fewer.
/// Crops the server refuses outright are not counted here.
pub fn crops_left_out_allowed(crops: usize) -> usize {
    if crops <= CROPS_PER_LEFT_OUT {
        0
    } else {
        crops.div_ceil(CROPS_PER_LEFT_OUT)
    }
}
/// See [`STAGE_MAX_JOB_JSON`]: the longest deadline a staged unit may have.
pub const STAGE_MAX_DEADLINE_SECS: u32 = 14_400;
pub const MAX_MODELS: usize = 4;
/// Regions in a page-mode unit (#1998). A sample unit keeps [`MAX_CROPS`].
pub const MAX_PAGE_REGIONS: usize = 1024;
/// The most crops a result can report: a page-mode unit's regions or a bundle's crops.
const MAX_RESULT_CROPS: usize = if MAX_PAGE_REGIONS > MAX_BUNDLE_CROPS {
    MAX_PAGE_REGIONS
} else {
    MAX_BUNDLE_CROPS
};
/// The `diag` fact that says how the worker counted the GPU time in `gpu_ms_by_page`.
pub const GPU_MS_CLOCK_KEY: &str = "gpu_ms_clock";
/// Over every run of the task, without the time it was suspended. Workers before 1.25 give no
/// `gpu_ms_clock`, and their time has any suspension in it.
pub const GPU_MS_CLOCK_ACTIVE: &str = "active";

/// The `diag` fact that marks the looped readings, one bit a reading in hex.
pub const LOOP_BITS_KEY: &str = "repetition_loop_crop_bits";
/// Most concurrent requests (`llama-server --parallel`) a page-mode task runs.
pub const MAX_PAGE_SLOTS: u32 = 8;
/// The longest deadline a unit, single page or bundle, may carry.
pub const MAX_DEADLINE_SECS: u32 = 28_800;
/// One crop's text, LoC's or the model's.
pub const MAX_CROP_TEXT: usize = 8 * 1024;
/// How many times longer than LoC's text a page-mode region's reading may be (#2004). The
/// stager sizes a unit's `readings.json` with it and the worker holds each region to it, so a
/// unit of short regions whose readings run long cannot pass [`STAGE_MAX_READINGS`]. A sample crop
/// may reach [`MAX_CROP_TEXT`], which 1,024 regions would pass many times over.
pub const PAGE_READING_GROWTH: usize = 2;
/// The shortest budget a page-mode region's reading has, in bytes.
pub const PAGE_READING_FLOOR: usize = 64;
/// The transcription request version new jobs are staged with. A job's
/// `prompt_version` fixes the whole request a reading is made with: the
/// prompt text and how the crop is encoded for the model.
pub const PROMPT_VERSION: u32 = 1;
/// Request version 2: the same [`PROMPT`], with the vision encoder's
/// minimum image tokens raised to [`V2_IMAGE_MIN_TOKENS`]. Version 1 leaves
/// llama.cpp's default, which encodes a newspaper crop at its native
/// resolution of one token per 32x32 pixels (about 200-400 tokens), below
/// the 1,024 that llama.cpp says Qwen-VL needs; that is where the
/// unreadable, looping Hebrew-script readings came from (#529).
pub const PROMPT_VERSION_IMAGE_MIN_TOKENS: u32 = 2;
pub const V2_IMAGE_MIN_TOKENS: u32 = 1024;
/// Request version 3: version 1's encoding with the loop guard
/// ([`loop_guard`]). Version 4 is version 2's encoding with the same guard.
pub const PROMPT_VERSION_LOOP_GUARD: u32 = 3;
pub const PROMPT_VERSION_IMAGE_MIN_TOKENS_LOOP_GUARD: u32 = 4;
/// Request version 5: Xiaomi-OCR-0 (#1776) as Study 9 read with it on
/// llama.cpp: its region prompt [`XIAOMI_PROMPT`] placed before the image,
/// thinking off, a [`XIAOMI_CTX_SIZE`]-token context and at most
/// [`XIAOMI_MAX_TOKENS`] output tokens a crop, llama.cpp's default image
/// encoding and no loop guard. Only a job pinned to a Xiaomi-OCR-0 model
/// ([`is_xiaomi_model`]) reads with it, and such a job reads with nothing else.
pub const PROMPT_VERSION_XIAOMI: u32 = 5;
/// Every request version this contract's apps can read with.
pub const SUPPORTED_PROMPT_VERSIONS: [u32; 5] = [
    PROMPT_VERSION,
    PROMPT_VERSION_IMAGE_MIN_TOKENS,
    PROMPT_VERSION_LOOP_GUARD,
    PROMPT_VERSION_IMAGE_MIN_TOKENS_LOOP_GUARD,
    PROMPT_VERSION_XIAOMI,
];
/// The longest crop id a result may list as refused.
pub const MAX_REFUSED_ID: usize = 256;
/// llama-server's context for request versions 1 to 4. 8,192 since #968's half/full A/B (26 Nov
/// 2026): a crop at Xiaomi's 4.2 Mpx cap takes about 4,100 image tokens, so 4,096 refused it.
/// Context size changes no reading that fit before; it only lets a larger crop in.
pub const CTX_SIZE: u32 = 8192;
/// Xiaomi-OCR-0's region prompt, as upstream's region stage sends it.
pub const XIAOMI_PROMPT: &str = "Extract the text in the image.";
pub const XIAOMI_CTX_SIZE: u32 = 16_384;
pub const XIAOMI_MAX_TOKENS: u32 = 2048;
/// The name prefix of every Xiaomi-OCR-0 build in an engine's models.
pub const XIAOMI_MODEL_PREFIX: &str = "xiaomi-ocr-0";

/// Whether a model name is a Xiaomi-OCR-0 build. Its readings are never
/// compared with another model's ([`reader_mismatch`]).
pub fn is_xiaomi_model(name: &str) -> bool {
    name.starts_with(XIAOMI_MODEL_PREFIX)
}

/// The prompt text a request version sends.
pub fn prompt(prompt_version: u32) -> &'static str {
    if prompt_version == PROMPT_VERSION_XIAOMI {
        XIAOMI_PROMPT
    } else {
        PROMPT
    }
}

/// Whether a request version puts its prompt text before the image
/// (Xiaomi-OCR-0) rather than after it (Qwen).
pub fn prompt_before_image(prompt_version: u32) -> bool {
    prompt_version == PROMPT_VERSION_XIAOMI
}

/// Whether a request version turns the chat template's thinking off.
pub fn thinking_off(prompt_version: u32) -> bool {
    prompt_version == PROMPT_VERSION_XIAOMI
}

/// llama-server's `--ctx-size` for a request version.
pub fn context_size(prompt_version: u32) -> u32 {
    if prompt_version == PROMPT_VERSION_XIAOMI {
        XIAOMI_CTX_SIZE
    } else {
        CTX_SIZE
    }
}

/// A request version's fixed output-token cap a crop, in place of the job's
/// allowance by crop area; `None` for versions 1 to 4.
pub fn max_output_tokens(prompt_version: u32) -> Option<u32> {
    (prompt_version == PROMPT_VERSION_XIAOMI).then_some(XIAOMI_MAX_TOKENS)
}

/// `--image-min-tokens` for a job's request version; `None` keeps the
/// engine default, as version 1 always has.
pub fn image_min_tokens(prompt_version: u32) -> Option<u32> {
    matches!(
        prompt_version,
        PROMPT_VERSION_IMAGE_MIN_TOKENS | PROMPT_VERSION_IMAGE_MIN_TOKENS_LOOP_GUARD
    )
    .then_some(V2_IMAGE_MIN_TOKENS)
}

/// Whether a job's request version stops a reading that starts to repeat
/// (Study 5's `stop` rule, #1420): generation ends when [`tail_repetition`]
/// fires, and the reading keeps the text before the repeated run plus one
/// period of it ([`loop_cut`]).
pub fn loop_guard(prompt_version: u32) -> bool {
    matches!(
        prompt_version,
        PROMPT_VERSION_LOOP_GUARD | PROMPT_VERSION_IMAGE_MIN_TOKENS_LOOP_GUARD
    )
}
pub const PROMPT: &str = "Transcribe exactly the printed text in the image. Keep the original spelling, punctuation, line breaks and hyphenation. Do not correct or modernise anything, and do not add anything that is not printed. If a word is unreadable, write [?] for it. Output only the transcription.";
/// The repeated run that ends `text`, ignoring trailing whitespace: the
/// shortest period of at most 400 chars that repeats at least three times
/// over at least 30 chars, as `(period, span)` in chars. Printed text can
/// repeat (a shelf of "SHAKESPEARE'S WORKS" spines); a reading that also
/// ran out of tokens on such a run is the model looping.
pub fn tail_repetition(text: &str) -> Option<(usize, usize)> {
    let s: Vec<char> = text.trim_end().chars().collect();
    let n = s.len();
    (1..=400.min(n / 3)).find_map(|p| {
        let mut i = n - 1;
        while i >= p && s[i] == s[i - p] {
            i -= 1;
        }
        let span = n - 1 - i + p;
        (span >= 3 * p && span >= 30).then_some((p, span))
    })
}

/// `text` cut by the `stop` rule: the text before the repeated run that ends
/// it, plus one period of the run. `None` when no such run ends it.
pub fn loop_cut(text: &str) -> Option<String> {
    let trimmed = text.trim_end();
    let (period, span) = tail_repetition(trimmed)?;
    let kept = trimmed.chars().count() - span + period;
    Some(trimmed.chars().take(kept).collect())
}

/// The probe's acceptance floor for word-bag Dice between two hosts'
/// readings of one crop. Vision-language output can differ between
/// devices, so the threshold proper is measured on the probe's pairs
/// (every compared pair is logged) and set from them; this floor only
/// rejects unrelated text.
pub const PROBE_MIN_DICE: f64 = 0.5;

/// A LoC ALTO id (`P1_TB00005`, or `P1_TB00005.2` for a split run): ASCII letters, digits and
/// `_ - .`, at most 64 bytes.
fn check_loc_id(s: &str, what: &str) -> anyhow::Result<()> {
    ensure!(
        !s.is_empty()
            && s.len() <= 64
            && s.bytes()
                .all(|b| b.is_ascii_alphanumeric() || b"_-.".contains(&b)),
        "invalid {what} {s:?}"
    );
    Ok(())
}

/// One crop to read.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Crop {
    /// `[x0, y0, x1, y1]` in page pixels.
    #[serde(rename = "box")]
    pub rect: [u32; 4],
    pub id: String,
    /// LoC's words in the box, in visual line order: the reference a
    /// reading is compared with when nothing else is at hand.
    pub loc_text: String,
    pub stratum: String,
}
impl Crop {
    pub fn area_px2(&self) -> u64 {
        u64::from(self.rect[2].saturating_sub(self.rect[0]))
            * u64::from(self.rect[3].saturating_sub(self.rect[1]))
    }
}

/// One crop's image inside a pre-cut unit's `page.jpg`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Snippet {
    pub bytes: u64,
    pub offset: u64,
    pub sha256: String,
}
impl Snippet {
    pub fn extract<'a>(&self, blob: &'a [u8]) -> anyhow::Result<&'a [u8]> {
        let start = usize::try_from(self.offset)?;
        let end = start
            .checked_add(usize::try_from(self.bytes)?)
            .filter(|end| *end <= blob.len());
        let Some(end) = end else {
            anyhow::bail!("snippet at offset {start} is outside page.jpg");
        };
        ensure!(
            sha256(&blob[start..end]) == self.sha256,
            "snippet checksum mismatch at offset {start}"
        );
        Ok(&blob[start..end])
    }
}

/// The crops of a [`VERSION_PRECUT`] unit, cut when it was staged (#2089). Each image has its
/// crop's width and height in pixels; the crop's `box` still says where on the page it was cut.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Precut {
    /// `page.jpg` in the slot: the snippets end to end. The job's `input` (and each bundle
    /// page's) still names the page images they were cut from, which the unit doesn't carry.
    pub input: Input,
    /// One per entry of `Job::crops`, in the crops' order, with no gaps.
    pub snippets: Vec<Snippet>,
}

/// One model in the image.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Model {
    /// The GGUF file under the image's model directory.
    pub file: String,
    /// GPU memory the model needs to be chosen on a GPU; 0 for the CPU
    /// fallback.
    pub min_gpu_mb: u32,
    /// The vision projector file.
    pub mmproj: String,
    /// `qwen3-vl-8b-q4km`, ...
    pub name: String,
}

/// The engine build a unit was staged for. The image carries the same
/// values in its environment and the host refuses a unit staged for another.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Engine {
    /// The worker image's registry digest (`sha256:...`).
    pub image: String,
    /// The llama.cpp server image the worker is built on, by digest.
    pub llama: String,
    /// The models in the image, largest first: the host takes the first
    /// whose `min_gpu_mb` its GPU has free, or the last on CPU.
    pub models: Vec<Model>,
    /// `sha256:` of the weights lock lines (path, URL, sha256) in the image.
    pub weights: String,
}

/// One page inside a multi-page `usnm_qwen` bundle workunit.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BundlePage {
    pub crops: Vec<Crop>,
    pub doc_id: String,
    pub group: String,
    /// Byte slice of this page's JPEG inside the bundled `page.jpg`.
    pub input: BundleSlice,
    pub language: String,
}

/// One region of a page-mode unit: the LoC `TextBlock` (or a run of its lines) that the crop with
/// the same id reads, so a reading can be put back into LoC's ALTO (#1997).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Region {
    /// The id of the crop in `Job::crops` this region is read from.
    pub id: String,
    /// LoC's `TextBlock` id.
    pub block: String,
    /// LoC's `TextLine` ids in the region, in LoC's order.
    pub lines: Vec<String>,
}

/// A page-mode unit (#1997): every `crops` entry is a region, read with several requests in
/// flight on one `llama-server`.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PageMode {
    /// One entry per crop, in the crops' order.
    pub regions: Vec<Region>,
    /// Forces the number of slots, for calibration units only; production units leave the
    /// client to pick it from free GPU memory.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub slots: Option<u32>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Job {
    pub v: u32,
    pub id: String,
    pub cpu_timeout_secs: u32,
    pub crops: Vec<Crop>,
    pub doc_id: String,
    pub engine: Engine,
    pub gpu_timeout_secs: u32,
    pub group: String,
    /// The full-size IIIF JPEG (`page.jpg` in the slot, or bundled JPEGs when `pages` is
    /// non-empty). In a pre-cut unit the slot holds `precut.input` instead, and this is where
    /// its crops came from.
    pub input: Input,
    /// ISO 639-3.
    pub language: String,
    /// Output tokens allowed per 1,000 square pixels of crop.
    pub max_tokens_per_1000px2: u32,
    /// Optional multi-page bundle entries (`3–4 pages/WU` CPU, `15–20 pages/WU` GPU).
    /// Empty for single-page workunits.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub pages: Vec<BundlePage>,
    pub prompt_version: u32,
    /// The one model of `engine.models`, by name, the unit must be read
    /// with; the host refuses to read it with any other. `None` (every job
    /// staged before #1776) leaves the choice to the host's plan class.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub model: Option<String>,
    /// Set on a page-mode unit; none on every unit staged before #1998.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub page_mode: Option<PageMode>,
    /// Set on a [`VERSION_PRECUT`] unit, and only on one.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub precut: Option<Precut>,
}
impl Job {
    /// What `page.jpg` in the slot holds: the page or pages, or a pre-cut unit's snippets.
    pub fn shipped(&self) -> &Input {
        self.precut.as_ref().map_or(&self.input, |p| &p.input)
    }

    /// This job with its crops cut ahead (#2089): the same pages, crops and settings under
    /// [`VERSION_PRECUT`] and a new identity.
    pub fn with_precut(&self, precut: Precut) -> anyhow::Result<Self> {
        let mut job = self.clone();
        job.v = VERSION_PRECUT;
        job.precut = Some(precut);
        job.id = job.identity()?;
        job.validate_source_candidate()?;
        Ok(job)
    }

    /// The job's checksum. A pinned model is appended to the hashed tuple, so
    /// every unpinned job keeps the identity it was staged with.
    pub fn identity(&self) -> anyhow::Result<String> {
        let mut bytes = self.unpinned_identity_bytes()?;
        // A pinned model, then a page-mode block, are appended to the hashed tuple, so every
        // job without them keeps the identity it was staged with.
        if self.model.is_some() || self.page_mode.is_some() || self.precut.is_some() {
            ensure!(bytes.pop() == Some(b']'), "identity tuple is an array");
            if let Some(model) = &self.model {
                bytes.push(b',');
                bytes.extend(serde_json::to_vec(model)?);
            }
            if let Some(page_mode) = &self.page_mode {
                bytes.extend(b",{\"page_mode\":");
                bytes.extend(serde_json::to_vec(page_mode)?);
                bytes.push(b'}');
            }
            if let Some(precut) = &self.precut {
                bytes.extend(b",{\"precut\":");
                bytes.extend(serde_json::to_vec(precut)?);
                bytes.push(b'}');
            }
            bytes.push(b']');
        }
        Ok(sha256(&bytes))
    }

    fn unpinned_identity_bytes(&self) -> anyhow::Result<Vec<u8>> {
        if self.pages.is_empty() {
            Ok(serde_json::to_vec(&(
                self.v,
                &self.doc_id,
                &self.group,
                &self.language,
                &self.input,
                &self.crops,
                &self.engine,
                self.prompt_version,
                self.gpu_timeout_secs,
                self.cpu_timeout_secs,
                self.max_tokens_per_1000px2,
            ))?)
        } else {
            Ok(serde_json::to_vec(&(
                self.v,
                &self.doc_id,
                &self.group,
                &self.language,
                &self.input,
                &self.crops,
                &self.engine,
                self.prompt_version,
                self.gpu_timeout_secs,
                self.cpu_timeout_secs,
                self.max_tokens_per_1000px2,
                &self.pages,
            ))?)
        }
    }
    pub fn workunit(&self) -> String {
        format!("usnm_qwen_{}", self.id)
    }
    /// The pinned model's entry in `engine.models`, when the job pins one.
    pub fn pinned_model(&self) -> Option<&Model> {
        let name = self.model.as_deref()?;
        self.engine.models.iter().find(|m| m.name == name)
    }
    /// The most UTF-8 bytes a crop's reading may be. A page-mode region's follows LoC's text
    /// for it ([`PAGE_READING_GROWTH`] times as long, [`PAGE_READING_FLOOR`] at least); any
    /// other crop's is [`MAX_CROP_TEXT`], which bounds both.
    pub fn reading_budget(&self, crop: &Crop) -> usize {
        if self.page_mode.is_some() {
            crop.loc_text
                .len()
                .saturating_mul(PAGE_READING_GROWTH)
                .clamp(PAGE_READING_FLOOR, MAX_CROP_TEXT)
        } else {
            MAX_CROP_TEXT
        }
    }
    /// Output tokens a crop may use: the request version's fixed cap when it
    /// has one, else the job's allowance by crop area.
    pub fn max_tokens(&self, crop: &Crop) -> u32 {
        if let Some(cap) = max_output_tokens(self.prompt_version) {
            return cap;
        }
        let per = u64::from(self.max_tokens_per_1000px2);
        u32::try_from((crop.area_px2() * per).div_ceil(1000).max(16)).unwrap_or(u32::MAX)
    }
    pub fn validate(&self) -> anyhow::Result<()> {
        self.validate_source_candidate()?;
        for c in &self.crops {
            ensure!(
                c.loc_text.len() <= MAX_CROP_TEXT,
                "crop text over size limit"
            );
        }
        Ok(())
    }

    /// Validate every invariant except source crop-text size. Staging uses
    /// this before retaining oversized evidence; publishable jobs must still
    /// pass [`Self::validate`].
    pub fn validate_source_candidate(&self) -> anyhow::Result<()> {
        ensure!(
            self.v == VERSION || self.v == VERSION_PRECUT,
            "unsupported qwen job version"
        );
        ensure!(
            (self.v == VERSION_PRECUT) == self.precut.is_some(),
            "version {VERSION_PRECUT} is a pre-cut job's, and only its"
        );
        ensure!(
            is_sha256(&self.id) && self.id == self.identity()?,
            "job identity mismatch"
        );
        let max_scan = if self.pages.is_empty() {
            MAX_SCAN
        } else {
            MAX_BUNDLE_SCAN
        };
        self.input.validate(max_scan, "page")?;
        for d in [&self.engine.image, &self.engine.llama, &self.engine.weights] {
            ensure!(
                d.strip_prefix("sha256:").is_some_and(is_sha256),
                "engine digests must be full sha256 digests"
            );
        }
        ensure!(
            !self.engine.models.is_empty() && self.engine.models.len() <= MAX_MODELS,
            "an engine has 1 to {MAX_MODELS} models"
        );
        for m in &self.engine.models {
            check_name(&m.name, "model name")?;
            for f in [&m.file, &m.mmproj] {
                ensure!(
                    !f.is_empty()
                        && f.len() <= 128
                        && f.bytes()
                            .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
                        && !f.starts_with('.'),
                    "invalid model file name"
                );
            }
            ensure!(m.min_gpu_mb <= 1 << 20, "invalid model memory");
        }
        ensure!(
            self.engine
                .models
                .windows(2)
                .all(|w| w[0].min_gpu_mb >= w[1].min_gpu_mb),
            "models must be listed largest first"
        );
        let (max_crops, max_bundle_crops) = if self.page_mode.is_some() {
            (MAX_PAGE_REGIONS, MAX_PAGE_REGIONS)
        } else {
            (MAX_CROPS, MAX_BUNDLE_CROPS)
        };
        if self.pages.is_empty() {
            ensure!(
                !self.crops.is_empty() && self.crops.len() <= max_crops,
                "a job has 1 to {max_crops} crops"
            );
        } else {
            ensure!(
                self.pages.len() <= MAX_BUNDLE_PAGES,
                "a bundle has at most {MAX_BUNDLE_PAGES} pages"
            );
            ensure!(
                !self.crops.is_empty() && self.crops.len() <= max_bundle_crops,
                "a bundle job has 1 to {max_bundle_crops} crops"
            );
            let mut seen_docs = std::collections::BTreeSet::new();
            let mut expected_crops = Vec::new();
            for p in &self.pages {
                check_doc_id(&p.doc_id)?;
                ensure!(
                    seen_docs.insert(p.doc_id.as_str()),
                    "duplicate doc_id {} in bundle",
                    p.doc_id
                );
                check_name(&p.group, "group")?;
                check_name(&p.language, "language")?;
                p.input.validate(MAX_SCAN, "page")?;
                ensure!(
                    p.input
                        .offset
                        .checked_add(p.input.bytes)
                        .is_some_and(|end| end <= self.input.bytes),
                    "bundle page slice exceeds page.jpg bytes"
                );
                ensure!(
                    !p.crops.is_empty() && p.crops.len() <= max_crops,
                    "a bundle page has 1 to {max_crops} crops"
                );
                for c in &p.crops {
                    check_name(&c.id, "crop id")?;
                    expected_crops.push(Crop {
                        rect: c.rect,
                        id: format!("{}:{}", p.doc_id, c.id),
                        loc_text: c.loc_text.clone(),
                        stratum: c.stratum.clone(),
                    });
                }
            }
            ensure!(
                self.crops == expected_crops,
                "bundle top-level crops must match flattened <doc_id>:<crop_id> list"
            );
        }
        let mut ids: Vec<&str> = self.crops.iter().map(|c| c.id.as_str()).collect();
        ids.sort_unstable();
        ids.dedup();
        ensure!(ids.len() == self.crops.len(), "a crop id is listed twice");
        for c in &self.crops {
            if self.pages.is_empty() {
                check_name(&c.id, "crop id")?;
            } else {
                let (doc, cid) =
                    c.id.split_once(':')
                        .ok_or_else(|| anyhow::anyhow!("bundle crop id missing doc_id prefix"))?;
                check_doc_id(doc)?;
                check_name(cid, "crop id")?;
            }
            check_name(&c.stratum.replace('/', "-"), "stratum")?;
            ensure!(
                c.rect[0] < c.rect[2]
                    && c.rect[1] < c.rect[3]
                    && c.rect[2] <= 1 << 16
                    && c.rect[3] <= 1 << 16,
                "invalid crop box"
            );
        }
        ensure!(
            SUPPORTED_PROMPT_VERSIONS.contains(&self.prompt_version),
            "unsupported prompt version"
        );
        if let Some(pin) = &self.model {
            check_name(pin, "pinned model")?;
            ensure!(
                self.pinned_model().is_some(),
                "pinned model {pin} is not in the engine's models"
            );
        }
        let xiaomi_pin = self.model.as_deref().is_some_and(is_xiaomi_model);
        ensure!(
            xiaomi_pin == (self.prompt_version == PROMPT_VERSION_XIAOMI),
            "request version {PROMPT_VERSION_XIAOMI} is for a job pinned to a Xiaomi-OCR-0 model, and only for one"
        );
        ensure!(
            xiaomi_pin || !self.engine.models.iter().any(|m| is_xiaomi_model(&m.name)),
            "an engine that lists a Xiaomi-OCR-0 model must pin it"
        );
        if let Some(page_mode) = &self.page_mode {
            ensure!(
                self.prompt_version == PROMPT_VERSION_XIAOMI,
                "page mode reads with request version {PROMPT_VERSION_XIAOMI}"
            );
            ensure!(
                page_mode.regions.len() == self.crops.len()
                    && page_mode
                        .regions
                        .iter()
                        .zip(&self.crops)
                        .all(|(r, c)| r.id == c.id),
                "page-mode regions must list the crops, in order"
            );
            for r in &page_mode.regions {
                check_loc_id(&r.block, "region block")?;
                ensure!(
                    !r.lines.is_empty() && r.lines.len() <= 1024,
                    "a region has 1 to 1024 lines"
                );
                for l in &r.lines {
                    check_loc_id(l, "region line")?;
                }
            }
            ensure!(
                page_mode
                    .slots
                    .is_none_or(|n| (1..=MAX_PAGE_SLOTS).contains(&n)),
                "page-mode slots are 1 to {MAX_PAGE_SLOTS}"
            );
        }
        if let Some(precut) = &self.precut {
            // A page-mode unit reads the whole page, so cutting it ahead saves nothing.
            ensure!(
                self.page_mode.is_none(),
                "a page-mode unit is never pre-cut"
            );
            precut.input.validate(max_scan, "snippets")?;
            ensure!(
                precut.snippets.len() == self.crops.len(),
                "a pre-cut job has one snippet per crop"
            );
            let mut offset = 0u64;
            for s in &precut.snippets {
                ensure!(
                    s.bytes > 0 && s.offset == offset && is_sha256(&s.sha256),
                    "invalid snippet"
                );
                offset = offset
                    .checked_add(s.bytes)
                    .ok_or_else(|| anyhow::anyhow!("snippet sizes overflow"))?;
            }
            ensure!(
                offset == precut.input.bytes,
                "the snippets must fill page.jpg"
            );
        }
        for t in [self.gpu_timeout_secs, self.cpu_timeout_secs] {
            ensure!((60..=MAX_DEADLINE_SECS).contains(&t), "invalid deadline");
        }
        ensure!(
            (1..=4096).contains(&self.max_tokens_per_1000px2),
            "invalid token budget"
        );
        for (s, what) in [(&self.group, "group"), (&self.language, "language")] {
            check_name(s, what)?;
        }
        check_doc_id(&self.doc_id)?;
        Ok(())
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum Outcome {
    /// Every crop was read.
    Ok,
    /// The deadline passed; the crops read so far are in the readings.
    Timeout,
    /// llama-server did not start or answer, or died.
    Failed,
    /// The GPU version ran, but no usable GPU was visible (no NVIDIA GPU for
    /// a CUDA class; no hardware Vulkan device, or too little free device
    /// memory for the model, for a Vulkan class), so nothing was read.
    NoGpu,
    /// The unit could not run at all (bad input, an engine that differs
    /// from the job).
    UnitError,
}

/// One crop's reading.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Reading {
    pub id: String,
    /// Wall time of the request.
    pub ms: u64,
    pub text: String,
    /// Completion tokens the server reported.
    pub tokens: u32,
}

/// `readings.json`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Readings {
    pub v: u32,
    pub job_id: String,
    /// `cuda`, `cpu` or `none`.
    pub device: String,
    /// Short facts about the run, bounded: the context size, the layers
    /// offloaded, the server's version line.
    pub diag: BTreeMap<String, String>,
    /// The model read with, by name; none when nothing ran.
    pub model: Option<String>,
    pub outcome: Outcome,
    pub prompt_version: u32,
    pub readings: Vec<Reading>,
    /// Crops that failed alone (#2168): the live server refused the request (a 4xx, such as one
    /// past the context), the crop could not be cut, or a page-mode region's reading was over
    /// its budget ([`Job::reading_budget`], #2004). They have no reading; a finished
    /// (`ok`) result lists every crop it did not read here, so its readings and these add up to
    /// the job's crops. Absent (empty) in every result before this, and in every result whose
    /// crops were all read.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub refused: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ResultManifest {
    pub v: u32,
    pub job_id: String,
    pub completed_at: String,
    /// Crops in the job.
    pub crops: u32,
    pub device: String,
    pub diag_bytes: u64,
    pub diag_sha256: String,
    pub engine: Engine,
    /// Wall time from the first request to the last answer.
    pub engine_ms: u64,
    /// Highest GPU memory in use while the unit ran, less what was in use
    /// before it started.
    pub gpu_mem_peak_mib: Option<u64>,
    pub host: crate::surya::Host,
    /// Time to start llama-server and load the model.
    pub load_ms: u64,
    pub model: Option<String>,
    pub outcome: Outcome,
    /// Highest summed RSS of llama-server, sampled while it ran.
    pub peak_rss_kib: Option<u64>,
    /// Crops read.
    pub read: u32,
    pub readings_bytes: u64,
    pub readings_sha256: String,
    pub unit_error: Option<String>,
}
impl ResultManifest {
    /// Checks one host's result on its own: shape, sizes and checksums.
    pub fn check(&self, readings: &[u8], diag: &[u8]) -> anyhow::Result<Readings> {
        ensure!(self.v == VERSION, "unsupported result version");
        ensure!(is_sha256(&self.job_id), "invalid job id");
        chrono::DateTime::parse_from_rfc3339(&self.completed_at)?;
        ensure!(diag.len() <= MAX_DIAG, "diagnostics over size limit");
        ensure!(
            self.diag_sha256 == sha256(diag) && self.diag_bytes == diag.len() as u64,
            "diagnostics checksum mismatch"
        );
        ensure!(readings.len() <= MAX_READINGS, "readings over size limit");
        ensure!(
            self.readings_sha256 == sha256(readings)
                && self.readings_bytes == readings.len() as u64,
            "readings checksum mismatch"
        );
        let r: Readings = serde_json::from_slice(readings)?;
        ensure!(
            r.v == VERSION && r.job_id == self.job_id && r.outcome == self.outcome,
            "readings do not match the result"
        );
        ensure!(
            r.device == self.device && r.model == self.model,
            "readings device or model differs"
        );
        if let Some(model) = &self.model {
            ensure!(
                is_xiaomi_model(model) == (r.prompt_version == PROMPT_VERSION_XIAOMI),
                "model {model} did not read with its request version"
            );
        }
        ensure!(
            ["cpu", "cuda", "metal", "vulkan", "none"].contains(&self.device.as_str()),
            "unknown device"
        );
        ensure!(
            self.unit_error
                .as_ref()
                .is_none_or(|e| e.len() <= MAX_ERROR),
            "error text too long"
        );
        ensure!(
            (self.outcome == Outcome::UnitError) == self.unit_error.is_some(),
            "a unit error has a reason and nothing else does"
        );
        ensure!(
            self.read as usize == r.readings.len() && self.read <= self.crops,
            "read count does not match the readings"
        );
        ensure!(
            self.crops as usize <= MAX_RESULT_CROPS && r.readings.len() <= MAX_RESULT_CROPS,
            "too many crops"
        );
        let mut ids: Vec<&str> = r.readings.iter().map(|x| x.id.as_str()).collect();
        ids.sort_unstable();
        ids.dedup();
        ensure!(ids.len() == r.readings.len(), "a crop is read twice");
        for x in &r.readings {
            ensure!(x.text.len() <= MAX_CROP_TEXT, "reading over size limit");
            ensure!(
                !x.text
                    .chars()
                    .any(|c| c.is_control() && c != '\n' && c != '\t'),
                "control characters in a reading"
            );
        }
        // Refused crops (#2168): each once, never also read, and their ids bounded like a reading's.
        let mut refused: Vec<&str> = r.refused.iter().map(String::as_str).collect();
        refused.sort_unstable();
        refused.dedup();
        ensure!(refused.len() == r.refused.len(), "a crop is refused twice");
        ensure!(
            r.refused
                .iter()
                .all(|id| !id.is_empty() && id.len() <= MAX_REFUSED_ID),
            "refused crop id empty or too long"
        );
        ensure!(
            refused.iter().all(|id| ids.binary_search(id).is_err()),
            "a crop is both read and refused"
        );
        let done = self.read as usize + r.refused.len();
        let consistent = match self.outcome {
            // Finished: every crop is read or listed as refused, and something was read.
            Outcome::Ok => {
                done == self.crops as usize && self.model.is_some() && self.device != "none"
            }
            Outcome::NoGpu | Outcome::UnitError => {
                self.read == 0 && r.refused.is_empty() && self.model.is_none()
            }
            Outcome::Timeout | Outcome::Failed => done < self.crops as usize,
        };
        ensure!(consistent, "outcome does not match the readings");
        ensure!(
            r.diag.len() <= 32
                && r.diag.iter().all(|(k, v)| {
                    v.len()
                        <= if k == LOOP_BITS_KEY {
                            256.max(MAX_RESULT_CROPS.div_ceil(4))
                        } else {
                            256
                        }
                }),
            "readings diag too long"
        );
        Ok(r)
    }
}

/// One crop both results read, with how far the readings agree.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct CropAgreement {
    pub dice: Option<f64>,
    pub id: String,
    pub read: (bool, bool),
    /// Whether each side refused the crop (#2168): a refusal is not a blank reading, so one side
    /// refusing and the other answering blank is no agreement. Not written when neither did, so a
    /// record of a pair without refusals keeps its bytes.
    #[serde(default, skip_serializing_if = "neither")]
    pub refused: (bool, bool),
}

fn neither(pair: &(bool, bool)) -> bool {
    !pair.0 && !pair.1
}

/// The first crop one result refused and the other didn't (#2168), as a verdict: a refused crop
/// has no reading, and a blank one from the other host must not stand in for it.
pub fn refusal_mismatch(a: &Readings, b: &Readings) -> Option<String> {
    let mut ids: Vec<&str> = a
        .refused
        .iter()
        .filter(|id| !b.refused.contains(id))
        .chain(b.refused.iter().filter(|id| !a.refused.contains(id)))
        .map(String::as_str)
        .collect();
    ids.sort_unstable();
    ids.first()
        .map(|id| format!("{id}: refused by one host only"))
}

/// Compares two hosts' results for one unit. They agree when they are for
/// the same job and engine, both read the page or neither did, and for
/// every crop both read or neither did and, where both did, the word-bag
/// Dice of the readings is at least `min_dice`.
pub fn agree(
    a: &ResultManifest,
    a_readings: &Readings,
    b: &ResultManifest,
    b_readings: &Readings,
    min_dice: f64,
) -> (Vec<CropAgreement>, Result<(), String>) {
    let mut out = Vec::new();
    if a.job_id != b.job_id || a.engine != b.engine {
        return (out, Err("different job or engine".into()));
    }
    if let Some(why) = reader_mismatch(a, b) {
        return (out, Err(why));
    }
    let mut verdict = Ok(());
    let a_ok = matches!(a.outcome, Outcome::Ok);
    let b_ok = matches!(b.outcome, Outcome::Ok);
    if a_ok != b_ok {
        verdict = Err(format!("outcomes {:?} and {:?}", a.outcome, b.outcome));
    } else if let Some(why) = refusal_mismatch(a_readings, b_readings) {
        verdict = Err(why);
    }
    let bt: BTreeMap<&str, &Reading> = b_readings
        .readings
        .iter()
        .map(|r| (r.id.as_str(), r))
        .collect();
    let at: BTreeMap<&str, &Reading> = a_readings
        .readings
        .iter()
        .map(|r| (r.id.as_str(), r))
        .collect();
    let mut ids: Vec<&str> = at.keys().chain(bt.keys()).copied().collect();
    ids.sort_unstable();
    ids.dedup();
    for id in ids {
        let (ra, rb) = (at.get(id), bt.get(id));
        let read = (
            ra.is_some_and(|r| !r.text.trim().is_empty()),
            rb.is_some_and(|r| !r.text.trim().is_empty()),
        );
        let dice = (read.0 && read.1)
            .then(|| crate::boinc::dice(ra.map_or("", |r| &r.text), rb.map_or("", |r| &r.text)));
        if verdict.is_ok() {
            if read.0 != read.1 {
                verdict = Err(format!("{id}: read by one host only"));
            } else if let Some(d) = dice.filter(|d| *d < min_dice) {
                verdict = Err(format!("{id}: reading agreement {d:.4}"));
            }
        }
        out.push(CropAgreement {
            dice,
            id: id.to_owned(),
            read,
            refused: (
                a_readings.refused.iter().any(|r| r == id),
                b_readings.refused.iter().any(|r| r == id),
            ),
        });
    }
    if verdict.is_ok() {
        if a.unit_error.is_some() || b.unit_error.is_some() {
            if a.unit_error.is_none() || b.unit_error.is_none() {
                verdict = Err("one result could not run the unit".into());
            }
        } else if out.is_empty() && (a_ok || b_ok) {
            verdict = Err("no crop in common".into());
        }
    }
    (out, verdict)
}

/// Why two results can't vouch for each other because different readers
/// made them: a Xiaomi-OCR-0 reading is never paired with another model's
/// (#1776). Pairs of Qwen models keep the rule they always had.
pub fn reader_mismatch(a: &ResultManifest, b: &ResultManifest) -> Option<String> {
    let (Some(ma), Some(mb)) = (a.model.as_deref(), b.model.as_deref()) else {
        return None;
    };
    (ma != mb && (is_xiaomi_model(ma) || is_xiaomi_model(mb)))
        .then(|| format!("read by different models, {ma} and {mb}"))
}

/// One page of a bundle unit, judged on its own from a pair's per-crop
/// agreement (#529): the unit's own verdict still needs every page.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct PageAgreement {
    pub doc_id: String,
    pub agree: bool,
    pub crops: Vec<CropAgreement>,
    pub reason: Option<String>,
}

/// Splits a bundle pair's `crops` (from [`agree`]) by page, the
/// `<doc_id>:` prefix of each crop id, and judges each page by the rule
/// [`agree`] applies to a whole unit. A page is only judged when both
/// results are for the same job and engine, both ran to the end
/// (`Outcome::Ok`, so every crop of every page was read or left blank),
/// and neither is a unit error; a timed-out or failed result leaves every
/// page unjudged, since which of its pages were complete is not in the
/// result. Single-page units have no pages.
pub fn agree_pages(
    a: &ResultManifest,
    b: &ResultManifest,
    crops: &[CropAgreement],
    min_dice: f64,
) -> Vec<PageAgreement> {
    if a.job_id != b.job_id
        || a.engine != b.engine
        || a.outcome != Outcome::Ok
        || b.outcome != Outcome::Ok
        || a.unit_error.is_some()
        || b.unit_error.is_some()
        || reader_mismatch(a, b).is_some()
        || crops.is_empty()
        || !crops.iter().all(|c| c.id.contains(':'))
    {
        return Vec::new();
    }
    let mut pages: BTreeMap<&str, Vec<CropAgreement>> = BTreeMap::new();
    for c in crops {
        let (doc, _) = c.id.split_once(':').expect("checked above");
        pages.entry(doc).or_default().push(c.clone());
    }
    pages
        .into_iter()
        .map(|(doc, crops)| {
            let mut reason = None;
            for c in &crops {
                if c.refused.0 != c.refused.1 {
                    reason = Some(format!("{}: refused by one host only", c.id));
                    break;
                }
                if c.read.0 != c.read.1 {
                    reason = Some(format!("{}: read by one host only", c.id));
                    break;
                }
                if let Some(d) = c.dice.filter(|d| *d < min_dice) {
                    reason = Some(format!("{}: reading agreement {d:.4}", c.id));
                    break;
                }
            }
            if reason.is_none() && !crops.iter().any(|c| c.read.0) {
                reason = Some("no crop read".into());
            }
            PageAgreement {
                doc_id: doc.to_owned(),
                agree: reason.is_none(),
                crops,
                reason,
            }
        })
        .collect()
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    pub(crate) fn engine() -> Engine {
        Engine {
            image: format!("sha256:{}", "a".repeat(64)),
            llama: format!("sha256:{}", "b".repeat(64)),
            models: vec![
                Model {
                    file: "Qwen3VL-8B-Instruct-Q4_K_M.gguf".into(),
                    min_gpu_mb: 7000,
                    mmproj: "mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf".into(),
                    name: "qwen3-vl-8b-q4km".into(),
                },
                Model {
                    file: "Qwen3-VL-2B-Instruct-Q8_0.gguf".into(),
                    min_gpu_mb: 0,
                    mmproj: "mmproj-Qwen3-VL-2B-Instruct-Q8_0.gguf".into(),
                    name: "qwen3-vl-2b-q8".into(),
                },
            ],
            weights: format!("sha256:{}", "c".repeat(64)),
        }
    }

    pub(crate) fn job() -> Job {
        let mut j = Job {
            v: VERSION,
            id: String::new(),
            cpu_timeout_secs: 5400,
            crops: vec![
                Crop {
                    rect: [10, 10, 800, 200],
                    id: "c01".into(),
                    loc_text: "one two three four".into(),
                    stratum: "wc-low/top".into(),
                },
                Crop {
                    rect: [10, 3000, 800, 3200],
                    id: "c02".into(),
                    loc_text: "five six seven eight".into(),
                    stratum: "wc-high/bottom".into(),
                },
            ],
            doc_id: "sn85055101_1917-04-03_ed-1_seq-3".into(),
            engine: engine(),
            gpu_timeout_secs: 1800,
            group: "serbian".into(),
            input: Input::of(b"jpeg", "https://tile.loc.gov/x/full/full/0/default.jpg"),
            language: "srp".into(),
            max_tokens_per_1000px2: 4,
            pages: vec![],
            prompt_version: PROMPT_VERSION,
            model: None,
            page_mode: None,
            precut: None,
        };
        j.id = j.identity().unwrap();
        j
    }

    pub(crate) fn result(
        outcome: Outcome,
        texts: &[(&str, &str)],
    ) -> (ResultManifest, Readings, Vec<u8>) {
        let unit = outcome == Outcome::UnitError;
        let ran = !matches!(outcome, Outcome::UnitError | Outcome::NoGpu);
        let readings = Readings {
            refused: Vec::new(),
            v: VERSION,
            job_id: job().id,
            device: if ran { "cuda".into() } else { "none".into() },
            diag: BTreeMap::new(),
            model: ran.then(|| "qwen3-vl-8b-q4km".into()),
            outcome,
            prompt_version: PROMPT_VERSION,
            readings: texts
                .iter()
                .map(|(id, t)| Reading {
                    id: id.to_string(),
                    ms: 1,
                    text: t.to_string(),
                    tokens: 4,
                })
                .collect(),
        };
        let bytes = serde_json::to_vec_pretty(&readings).unwrap();
        (
            ResultManifest {
                v: VERSION,
                job_id: job().id,
                completed_at: "2026-10-14T00:00:00Z".into(),
                crops: 2,
                device: readings.device.clone(),
                diag_bytes: 0,
                diag_sha256: sha256(b""),
                engine: engine(),
                engine_ms: 1,
                gpu_mem_peak_mib: None,
                host: Default::default(),
                load_ms: 1,
                model: readings.model.clone(),
                outcome,
                peak_rss_kib: None,
                read: texts.len() as u32,
                readings_bytes: bytes.len() as u64,
                readings_sha256: sha256(&bytes),
                unit_error: unit.then(|| "checksum".into()),
            },
            readings,
            bytes,
        )
    }

    #[test]
    fn longer_gpu_budget_is_valid_and_has_a_new_immutable_identity() {
        let original = job();
        let mut longer = original.clone();
        longer.gpu_timeout_secs = 14_400;
        longer.id = longer.identity().unwrap();
        longer.validate().unwrap();
        assert_ne!(longer.id, original.id);
        assert_eq!(longer.crops, original.crops);
        longer.gpu_timeout_secs = MAX_DEADLINE_SECS;
        longer.id = longer.identity().unwrap();
        longer.validate().unwrap();
        longer.gpu_timeout_secs = MAX_DEADLINE_SECS + 1;
        longer.id = longer.identity().unwrap();
        assert!(longer.validate().is_err());
    }

    #[test]
    fn job_identity_and_limits() {
        let j = job();
        j.validate().unwrap();
        assert_eq!(
            j.max_tokens(&j.crops[0]),
            (790 * 190 * 4u64).div_ceil(1000) as u32
        );
        let mut bad = j.clone();
        bad.crops[1].id = "c01".into();
        bad.id = bad.identity().unwrap();
        assert!(bad.validate().is_err());
        let mut order = j.clone();
        order.engine.models.reverse();
        order.id = order.identity().unwrap();
        assert!(order.validate().is_err());
        let mut tampered = j.clone();
        tampered.prompt_version = PROMPT_VERSION_IMAGE_MIN_TOKENS;
        assert!(tampered.validate().is_err());
        tampered.id = tampered.identity().unwrap();
        assert!(tampered.validate().is_ok());
        assert_ne!(tampered.id, j.id);
        let mut unknown = j;
        unknown.prompt_version = 6;
        unknown.id = unknown.identity().unwrap();
        assert!(unknown.validate().is_err());
    }

    #[test]
    fn request_versions_set_the_encoding_and_the_guard_apart() {
        for (version, tokens, guard) in [
            (PROMPT_VERSION, None, false),
            (
                PROMPT_VERSION_IMAGE_MIN_TOKENS,
                Some(V2_IMAGE_MIN_TOKENS),
                false,
            ),
            (PROMPT_VERSION_LOOP_GUARD, None, true),
            (
                PROMPT_VERSION_IMAGE_MIN_TOKENS_LOOP_GUARD,
                Some(V2_IMAGE_MIN_TOKENS),
                true,
            ),
        ] {
            assert!(SUPPORTED_PROMPT_VERSIONS.contains(&version));
            assert_eq!(image_min_tokens(version), tokens);
            assert_eq!(loop_guard(version), guard);
            // Versions 1 to 4 keep Qwen's prompt, its place, the context and the area allowance.
            assert_eq!(prompt(version), PROMPT);
            assert!(!prompt_before_image(version));
            assert!(!thinking_off(version));
            assert_eq!(context_size(version), CTX_SIZE);
            assert_eq!(CTX_SIZE, 8192);
            assert_eq!(max_output_tokens(version), None);
        }
    }

    pub(crate) fn xiaomi() -> Model {
        Model {
            file: "xiaomi-ocr-0-q8_0.gguf".into(),
            min_gpu_mb: 2000,
            mmproj: "mmproj-xiaomi-ocr-0-f16.gguf".into(),
            name: "xiaomi-ocr-0-q8".into(),
        }
    }

    pub(crate) fn xiaomi_job() -> Job {
        let mut j = job();
        j.engine.models = vec![xiaomi()];
        j.prompt_version = PROMPT_VERSION_XIAOMI;
        j.model = Some("xiaomi-ocr-0-q8".into());
        j.id = j.identity().unwrap();
        j
    }

    #[test]
    fn version_5_is_xiaomis_request() {
        let v = PROMPT_VERSION_XIAOMI;
        assert_eq!(v, 5);
        assert!(SUPPORTED_PROMPT_VERSIONS.contains(&v));
        assert_eq!(prompt(v), "Extract the text in the image.");
        assert!(prompt_before_image(v));
        assert!(thinking_off(v));
        assert_eq!(context_size(v), 16_384);
        assert_eq!(max_output_tokens(v), Some(2048));
        assert_eq!(image_min_tokens(v), None);
        assert!(!loop_guard(v));
        let j = xiaomi_job();
        j.validate().unwrap();
        // A fixed cap, whatever the crop's area.
        assert_eq!(j.max_tokens(&j.crops[0]), 2048);
        assert_eq!(j.pinned_model().unwrap().file, "xiaomi-ocr-0-q8_0.gguf");
        let back: Job = serde_json::from_slice(&serde_json::to_vec(&j).unwrap()).unwrap();
        assert_eq!(back, j);
        back.validate().unwrap();
    }

    #[test]
    fn an_unpinned_job_keeps_its_old_shape_and_identity() {
        let j = job();
        let json = serde_json::to_value(&j).unwrap();
        assert!(json.get("model").is_none());
        let parsed: Job = serde_json::from_value(json).unwrap();
        assert_eq!(parsed.model, None);
        parsed.validate().unwrap();
        let old = sha256(
            &serde_json::to_vec(&(
                j.v,
                &j.doc_id,
                &j.group,
                &j.language,
                &j.input,
                &j.crops,
                &j.engine,
                j.prompt_version,
                j.gpu_timeout_secs,
                j.cpu_timeout_secs,
                j.max_tokens_per_1000px2,
            ))
            .unwrap(),
        );
        assert_eq!(j.id, old);
        // A pin is part of the identity: the pinned twin of a job is another unit.
        let mut pinned = j.clone();
        pinned.model = Some("qwen3-vl-2b-q8".into());
        pinned.id = pinned.identity().unwrap();
        pinned.validate().unwrap();
        assert_ne!(pinned.id, j.id);
        let with_pin = sha256(
            &serde_json::to_vec(&(
                j.v,
                &j.doc_id,
                &j.group,
                &j.language,
                &j.input,
                &j.crops,
                &j.engine,
                j.prompt_version,
                j.gpu_timeout_secs,
                j.cpu_timeout_secs,
                j.max_tokens_per_1000px2,
                "qwen3-vl-2b-q8",
            ))
            .unwrap(),
        );
        assert_eq!(pinned.id, with_pin);
    }

    /// `j` with one made-up snippet per crop.
    fn precut(j: &Job) -> Precut {
        let blob: Vec<Vec<u8>> = j
            .crops
            .iter()
            .map(|c| format!("png of {}", c.id).into_bytes())
            .collect();
        let mut offset = 0;
        let snippets = blob
            .iter()
            .map(|b| {
                let s = Snippet {
                    bytes: b.len() as u64,
                    offset,
                    sha256: sha256(b),
                };
                offset += s.bytes;
                s
            })
            .collect();
        Precut {
            input: Input::of(&blob.concat(), "precut:png"),
            snippets,
        }
    }

    #[test]
    fn a_precut_job_is_another_version_with_its_own_identity() {
        let j = job();
        // A job that ships its page is written as before, so an app from before pre-cut
        // units still reads it.
        assert!(serde_json::to_value(&j).unwrap().get("precut").is_none());
        assert_eq!(j.shipped(), &j.input);

        let cut = j.with_precut(precut(&j)).unwrap();
        cut.validate().unwrap();
        assert_eq!(cut.v, VERSION_PRECUT);
        assert_ne!(cut.id, j.id);
        assert_eq!(cut.id, cut.identity().unwrap());
        // The page and its crops are still named, for provenance; the slot holds the snippets.
        assert_eq!((&cut.input, &cut.crops), (&j.input, &j.crops));
        assert_eq!(cut.shipped().source, "precut:png");
        let parsed: Job = serde_json::from_slice(&serde_json::to_vec(&cut).unwrap()).unwrap();
        assert_eq!(parsed, cut);

        // Other snippets are another unit.
        let mut other = precut(&j);
        other.snippets[0].sha256 = "0".repeat(64);
        assert_ne!(j.with_precut(other).unwrap().id, cut.id);

        let blob: Vec<u8> = j
            .crops
            .iter()
            .flat_map(|c| format!("png of {}", c.id).into_bytes())
            .collect();
        let p = cut.precut.as_ref().unwrap();
        assert_eq!(p.snippets[1].extract(&blob).unwrap(), b"png of c02");
        assert!(p.snippets[1].extract(&blob[..blob.len() - 1]).is_err());
        let mut changed = blob.clone();
        changed[0] ^= 1;
        assert!(p.snippets[0].extract(&changed).is_err());
    }

    #[test]
    fn a_precut_job_needs_its_version_and_one_whole_snippet_per_crop() {
        let j = job();
        let cut = j.with_precut(precut(&j)).unwrap();
        let bad = |change: &dyn Fn(&mut Job)| {
            let mut b = cut.clone();
            change(&mut b);
            b.id = b.identity().unwrap();
            b.validate().is_err()
        };
        assert!(bad(&|b| b.v = VERSION), "snippets under the old version");
        assert!(
            bad(&|b| b.precut = None),
            "the new version without snippets"
        );
        assert!(bad(&|b| {
            b.precut.as_mut().unwrap().snippets.pop();
        }));
        assert!(bad(&|b| b.precut.as_mut().unwrap().snippets[1].offset += 1));
        assert!(bad(&|b| b.precut.as_mut().unwrap().snippets[0].bytes = 0));
        assert!(bad(&|b| b.precut.as_mut().unwrap().input.bytes += 1));
        assert!(bad(
            &|b| b.precut.as_mut().unwrap().snippets[0].sha256 = "x".into()
        ));
        assert!(bad(&|b| b.v = 3));
        // An unknown field in the block is refused like any other.
        let mut json = serde_json::to_value(&cut).unwrap();
        json["precut"]["format"] = "png".into();
        assert!(serde_json::from_value::<Job>(json).is_err());
    }

    #[test]
    fn page_mode_lists_its_regions_and_has_its_own_identity() {
        let reid = |mut j: Job| {
            j.id = j.identity().unwrap();
            j
        };
        let paged = |n: usize, slots: Option<u32>| {
            let mut j = xiaomi_job();
            j.crops = (0..n)
                .map(|i| Crop {
                    rect: [0, 10 * i as u32, 50, 10 * i as u32 + 8],
                    id: format!("r{i:03}"),
                    loc_text: "word".into(),
                    stratum: "region".into(),
                })
                .collect();
            j.page_mode = Some(PageMode {
                regions: (0..n)
                    .map(|i| Region {
                        id: format!("r{i:03}"),
                        block: format!("P1_TB{i:05}"),
                        lines: vec![format!("P1_TL{i:05}"), format!("P1_TL{i:05}.2")],
                    })
                    .collect(),
                slots,
            });
            reid(j)
        };
        // Past the sample limit, up to the page limit.
        paged(MAX_CROPS + 1, None).validate().unwrap();
        paged(MAX_PAGE_REGIONS, Some(8)).validate().unwrap();
        assert!(paged(MAX_PAGE_REGIONS + 1, None).validate().is_err());
        // Without page mode the sample limit still holds.
        let mut sample = paged(MAX_CROPS + 1, None);
        sample.page_mode = None;
        assert!(reid(sample).validate().is_err());
        // The block is covered by the identity, and a plain job does not carry it.
        let a = paged(3, None);
        let b = paged(3, Some(2));
        assert_ne!(a.id, b.id);
        let mut plain = a.clone();
        plain.page_mode = None;
        assert_ne!(reid(plain.clone()).id, a.id);
        assert!(serde_json::to_value(&plain)
            .unwrap()
            .get("page_mode")
            .is_none());
        let again: Job = serde_json::from_slice(&serde_json::to_vec(&a).unwrap()).unwrap();
        assert_eq!(again, a);
        // Slots are 1 to 8, and forcing is the calibration units' business only in the stager.
        for bad in [0, 9] {
            assert!(paged(3, Some(bad)).validate().is_err());
        }
        // One region per crop, in the crops' order.
        let mut j = paged(3, None);
        j.page_mode.as_mut().unwrap().regions.swap(0, 1);
        assert!(reid(j).validate().is_err());
        let mut j = paged(3, None);
        j.page_mode.as_mut().unwrap().regions.pop();
        assert!(reid(j).validate().is_err());
        // LoC ids are mixed case with underscores; nothing else gets through.
        let mut j = paged(2, None);
        j.page_mode.as_mut().unwrap().regions[0].block = "P1/TB1".into();
        assert!(reid(j).validate().is_err());
        let mut j = paged(2, None);
        j.page_mode.as_mut().unwrap().regions[0].lines.clear();
        assert!(reid(j).validate().is_err());
        // Page mode reads with Xiaomi's request.
        let mut j = job();
        j.page_mode = Some(PageMode {
            regions: vec![Region {
                id: "c01".into(),
                block: "TB1".into(),
                lines: vec!["TL1".into()],
            }],
            slots: None,
        });
        j.crops.truncate(1);
        assert!(reid(j).validate().is_err());
    }

    #[test]
    fn a_region_s_reading_budget_follows_loc_s_text_and_a_sample_crop_s_does_not() {
        let mut j = job();
        j.page_mode = Some(PageMode {
            regions: Vec::new(),
            slots: None,
        });
        let mut budget = |loc: String| {
            j.crops[0].loc_text = loc;
            j.reading_budget(&j.crops[0])
        };
        // Twice LoC's bytes, 64 at least, and never past what any reading may be.
        assert_eq!(budget(String::new()), PAGE_READING_FLOOR);
        assert_eq!(budget("a".repeat(32)), 64);
        assert_eq!(budget("a".repeat(100)), 200);
        assert_eq!(budget("é".repeat(100)), 400);
        assert_eq!(budget("a".repeat(MAX_CROP_TEXT)), MAX_CROP_TEXT);
        // A sample crop is not sized by its text.
        j.page_mode = None;
        j.crops[0].loc_text = "a".into();
        assert_eq!(j.reading_budget(&j.crops[0]), MAX_CROP_TEXT);
    }

    #[test]
    fn pins_and_request_versions_go_together() {
        let reid = |mut j: Job| {
            j.id = j.identity().unwrap();
            j
        };
        // 8B and 2B can each be pinned to the same crops (#968).
        for name in ["qwen3-vl-8b-q4km", "qwen3-vl-2b-q8"] {
            let mut j = job();
            j.model = Some(name.into());
            reid(j).validate().unwrap();
        }
        // A pin must name one of the engine's models.
        let mut j = job();
        j.model = Some("qwen3-vl-4b".into());
        assert!(reid(j).validate().is_err());
        // Version 5 without a Xiaomi pin, or a Xiaomi pin on another version.
        let mut j = job();
        j.prompt_version = PROMPT_VERSION_XIAOMI;
        assert!(reid(j).validate().is_err());
        let mut j = xiaomi_job();
        j.prompt_version = PROMPT_VERSION_LOOP_GUARD;
        assert!(reid(j).validate().is_err());
        let mut j = xiaomi_job();
        j.model = None;
        j.prompt_version = PROMPT_VERSION;
        assert!(
            reid(j).validate().is_err(),
            "a listed Xiaomi model is pinned"
        );
        // A Qwen pin on an engine that also lists Xiaomi-OCR-0.
        let mut j = xiaomi_job();
        j.engine.models = vec![engine().models[0].clone(), xiaomi()];
        j.model = Some("qwen3-vl-8b-q4km".into());
        j.prompt_version = PROMPT_VERSION;
        assert!(reid(j).validate().is_err());
        // The pin is covered by the identity.
        let mut j = xiaomi_job();
        j.model = Some("xiaomi-ocr-0-other".into());
        assert!(j.validate().is_err());
    }

    #[test]
    fn a_xiaomi_reading_never_pairs_with_another_model() {
        let texts = [
            ("c01", "one two three four"),
            ("c02", "five six seven eight"),
        ];
        let (a, ar, _) = result(Outcome::Ok, &texts);
        let (mut b, mut br, _) = result(Outcome::Ok, &texts);
        b.model = Some("xiaomi-ocr-0-q8".into());
        br.model = b.model.clone();
        let (crops, verdict) = agree(&a, &ar, &b, &br, 0.5);
        assert!(crops.is_empty());
        assert_eq!(
            verdict.unwrap_err(),
            "read by different models, qwen3-vl-8b-q4km and xiaomi-ocr-0-q8"
        );
        assert!(reader_mismatch(&b, &a).is_some());
        assert!(reader_mismatch(&b, &b).is_none());
        // Qwen pairs keep their rule, whatever the models.
        let (mut q, mut qr, _) = result(Outcome::Ok, &texts);
        q.model = Some("qwen3-vl-2b-q8".into());
        qr.model = q.model.clone();
        assert!(reader_mismatch(&a, &q).is_none());
        agree(&a, &ar, &q, &qr, 0.5).1.unwrap();
        // Bundle pages are not judged across readers either.
        let page_texts = [("p1:c01", "one two"), ("p1:c02", "three four")];
        let (pa, par, _) = result(Outcome::Ok, &page_texts);
        let (mut pb, _, _) = result(Outcome::Ok, &page_texts);
        pb.model = Some("xiaomi-ocr-0-q8".into());
        let (same, _) = agree(&pa, &par, &pa, &par, 0.5);
        assert!(!agree_pages(&pa, &pa, &same, 0.5).is_empty());
        assert!(agree_pages(&pa, &pb, &same, 0.5).is_empty());
    }

    #[test]
    fn a_result_names_the_request_its_model_reads_with() {
        let texts = [("c01", "one"), ("c02", "two")];
        let (mut a, mut ar, _) = result(Outcome::Ok, &texts);
        a.model = Some("xiaomi-ocr-0-q8".into());
        ar.model = a.model.clone();
        let bytes = serde_json::to_vec(&ar).unwrap();
        a.readings_bytes = bytes.len() as u64;
        a.readings_sha256 = sha256(&bytes);
        assert!(a.check(&bytes, b"").is_err(), "Xiaomi read with version 1");
        ar.prompt_version = PROMPT_VERSION_XIAOMI;
        let bytes = serde_json::to_vec(&ar).unwrap();
        a.readings_bytes = bytes.len() as u64;
        a.readings_sha256 = sha256(&bytes);
        a.check(&bytes, b"").unwrap();
        ar.model = Some("qwen3-vl-8b-q4km".into());
        a.model = ar.model.clone();
        let bytes = serde_json::to_vec(&ar).unwrap();
        a.readings_bytes = bytes.len() as u64;
        a.readings_sha256 = sha256(&bytes);
        assert!(a.check(&bytes, b"").is_err(), "Qwen read with version 5");
    }

    #[test]
    fn loop_cut_keeps_the_head_and_one_period() {
        let looped = format!("Head line.\n{}", "[?] ".repeat(40));
        assert_eq!(loop_cut(&looped).unwrap(), "Head line.\n[?] ");
        // Cutting twice changes nothing: one period no longer repeats.
        assert_eq!(loop_cut("Head line.\n[?] "), None);
        // Multibyte text is cut on chars, not bytes.
        let hebrew = format!("\u{5d0}\u{5d1} {}", "\u{5d2}\u{5d3} ".repeat(20));
        assert_eq!(loop_cut(&hebrew).unwrap(), "\u{5d0}\u{5d1} \u{5d2}\u{5d3}");
        assert_eq!(loop_cut("a plain reading that stops"), None);
    }

    #[test]
    fn tail_repetition_finds_the_run_that_ends_a_reading() {
        let looped = format!("Head line.\n{}", "[?] ".repeat(40));
        assert_eq!(tail_repetition(&looped), Some((4, 159)));
        assert_eq!(tail_repetition("word\nword\nword"), None);
        assert_eq!(
            tail_repetition("The ship sailed for England, and the enemy sank it."),
            None
        );
        assert_eq!(tail_repetition(""), None);
    }

    /// `result`, with `refused` listed (#2168): `crops` counts both.
    fn refused_result(
        outcome: Outcome,
        texts: &[(&str, &str)],
        refused: &[&str],
    ) -> (ResultManifest, Vec<u8>) {
        let (mut r, mut readings, _) = result(outcome, texts);
        readings.refused = refused.iter().map(|s| s.to_string()).collect();
        let bytes = serde_json::to_vec_pretty(&readings).unwrap();
        r.crops = (texts.len() + refused.len()) as u32;
        r.readings_bytes = bytes.len() as u64;
        r.readings_sha256 = sha256(&bytes);
        (r, bytes)
    }

    #[test]
    fn a_result_lists_the_crops_that_failed_alone() {
        // Read plus refused make the crops of a finished result.
        let (r, b) = refused_result(Outcome::Ok, &[("c01", "one two")], &["c02"]);
        assert_eq!(r.check(&b, b"").unwrap().refused, ["c02"]);
        // Listing one fewer leaves a crop unaccounted for.
        let (mut r, b) = refused_result(Outcome::Ok, &[("c01", "one two")], &["c02"]);
        r.crops = 3;
        assert!(r.check(&b, b"").is_err());
        // A crop refused twice, or both read and refused, is refused.
        let (r, b) = refused_result(Outcome::Ok, &[("c01", "x")], &["c02", "c02"]);
        assert!(r.check(&b, b"").is_err());
        let (mut r, b) = refused_result(Outcome::Ok, &[("c01", "x")], &["c01"]);
        r.crops = 1;
        assert!(r.check(&b, b"").is_err());
        // A result that never ran refuses nothing; an unfinished one stays short of the crops.
        let (r, b) = refused_result(Outcome::NoGpu, &[], &["c01"]);
        assert!(r.check(&b, b"").is_err());
        let (mut r, b) = refused_result(Outcome::Timeout, &[("c01", "x")], &["c02"]);
        r.crops = 3;
        r.check(&b, b"").unwrap();
        // An empty list isn't written, so a result without refusals is as it always was.
        let (_, readings, bytes) = result(Outcome::Ok, &[("c01", "a"), ("c02", "b")]);
        assert!(readings.refused.is_empty());
        assert!(!String::from_utf8(bytes).unwrap().contains("refused"));
    }

    #[test]
    fn a_refusal_never_agrees_with_a_blank_reading() {
        // Host a refused c02; host b read it blank. Both have no text there, but a refusal isn't
        // a reading, so the pair disagrees, crop by crop and page by page (#2168).
        let (a, ar0, _) = result(Outcome::Ok, &[("p1:c01", "one two three four")]);
        let mut ar = ar0;
        ar.refused = vec!["p1:c02".into()];
        let mut a = a;
        a.crops = 2;
        let (b, br, _) = result(
            Outcome::Ok,
            &[("p1:c01", "one two three four"), ("p1:c02", "   ")],
        );
        let (crops, verdict) = agree(&a, &ar, &b, &br, 0.5);
        assert_eq!(verdict.unwrap_err(), "p1:c02: refused by one host only");
        let c02 = crops.iter().find(|c| c.id == "p1:c02").unwrap();
        assert_eq!((c02.read, c02.refused), ((false, false), (true, false)));
        let pages = agree_pages(&a, &b, &crops, 0.5);
        assert_eq!(pages.len(), 1);
        assert!(!pages[0].agree);
        assert_eq!(
            pages[0].reason.as_deref(),
            Some("p1:c02: refused by one host only")
        );
        // Both refusing it agrees on the rest, and the refused crop is in no verdict.
        let mut br2 = br.clone();
        br2.readings.retain(|r| r.id != "p1:c02");
        br2.refused = vec!["p1:c02".into()];
        let (crops, verdict) = agree(&a, &ar, &b, &br2, 0.5);
        verdict.unwrap();
        assert!(crops.iter().all(|c| c.id != "p1:c02"));
        assert!(agree_pages(&a, &b, &crops, 0.5)[0].agree);
        // A crop record without refusals keeps the bytes it always had.
        let plain = CropAgreement {
            dice: Some(1.0),
            id: "p1:c01".into(),
            read: (true, true),
            refused: (false, false),
        };
        assert!(!serde_json::to_string(&plain).unwrap().contains("refused"));
    }

    #[test]
    fn check_and_agree() {
        let (a, ar, ab) = result(
            Outcome::Ok,
            &[
                ("c01", "one two three four"),
                ("c02", "five six seven eight"),
            ],
        );
        a.check(&ab, b"").unwrap();
        assert!(a.check(&ab, b"diag").is_err());
        let (b, br, bb) = result(
            Outcome::Ok,
            &[
                ("c01", "one two three five"),
                ("c02", "five six seven eight"),
            ],
        );
        b.check(&bb, b"").unwrap();
        let (crops, v) = agree(&a, &ar, &b, &br, 0.7);
        v.unwrap();
        assert_eq!(crops.len(), 2);
        assert_eq!(crops[0].dice, Some(0.75));
        assert!(agree(&a, &ar, &b, &br, 0.8).1.is_err());
        let (t, tr, tb) = result(Outcome::Timeout, &[("c01", "one two three four")]);
        t.check(&tb, b"").unwrap();
        assert!(agree(&a, &ar, &t, &tr, 0.5).1.is_err());
        let (u, ur, ub) = result(Outcome::UnitError, &[]);
        u.check(&ub, b"").unwrap();
        assert!(agree(&u, &ur, &u, &ur, 0.5).1.is_ok());
        assert!(agree(&a, &ar, &u, &ur, 0.5).1.is_err());
        let (n, nr, nb) = result(Outcome::NoGpu, &[]);
        n.check(&nb, b"").unwrap();
        assert!(agree(&n, &nr, &n, &nr, 0.5).1.is_ok());
        // An ok result must have read every crop.
        let (mut short, _, sb) = result(Outcome::Ok, &[("c01", "x")]);
        short.crops = 2;
        assert!(short.check(&sb, b"").is_err());
    }

    #[test]
    fn bundle_pages_are_judged_apart_while_the_unit_stays_inconclusive() {
        let a_texts = [
            ("p1:c01", "one two three four"),
            ("p1:c02", "five six seven eight"),
            ("p2:c01", "the ship sailed"),
            ("p2:c02", "for england"),
            ("p3:c01", ""),
        ];
        let b_texts = [
            ("p1:c01", "one two three five"),
            ("p1:c02", "five six seven eight"),
            ("p2:c01", "the ship sailed"),
            ("p2:c02", "[?] [?] [?] [?] [?] [?]"),
            ("p3:c01", ""),
        ];
        let (a, ar, _) = result(Outcome::Ok, &a_texts);
        let (b, br, _) = result(Outcome::Ok, &b_texts);
        let (crops, unit) = agree(&a, &ar, &b, &br, 0.5);
        assert!(
            unit.is_err(),
            "one disagreeing page keeps the unit inconclusive"
        );
        let pages = agree_pages(&a, &b, &crops, 0.5);
        let verdicts: Vec<(&str, bool)> =
            pages.iter().map(|p| (p.doc_id.as_str(), p.agree)).collect();
        assert_eq!(verdicts, [("p1", true), ("p2", false), ("p3", false)]);
        assert_eq!(pages[0].crops.len(), 2);
        assert!(pages[1].reason.as_deref().unwrap().starts_with("p2:c02"));
        assert_eq!(pages[2].reason.as_deref(), Some("no crop read"));
        // A timed-out result says nothing about which of its pages were whole.
        let (t, tr, _) = result(Outcome::Timeout, &a_texts[..2]);
        let (crops, _) = agree(&a, &ar, &t, &tr, 0.5);
        assert!(agree_pages(&a, &t, &crops, 0.5).is_empty());
        // Single-page units have no pages to judge.
        let (s, sr, _) = result(Outcome::Ok, &[("c01", "x"), ("c02", "y")]);
        let (crops, _) = agree(&s, &sr, &s, &sr, 0.5);
        assert!(agree_pages(&s, &s, &crops, 0.5).is_empty());
    }

    #[test]
    fn a_unit_over_the_crop_limit_is_refused() {
        let cut = job().with_precut(precut(&job())).unwrap();
        let unit = |pages: usize, per_page: usize| {
            let mut j = cut.clone();
            j.pages = (0..pages)
                .map(|n| BundlePage {
                    crops: (0..per_page)
                        .map(|i| Crop {
                            id: format!("c{i:02}"),
                            ..cut.crops[0].clone()
                        })
                        .collect(),
                    doc_id: format!("sn85055101_1917-04-{:02}_ed-1_seq-3", n + 1),
                    group: cut.group.clone(),
                    input: BundleSlice {
                        bytes: cut.input.bytes,
                        offset: 0,
                        sha256: cut.input.sha256.clone(),
                        source: cut.input.source.clone(),
                    },
                    language: cut.language.clone(),
                })
                .collect();
            j.crops = (j.pages.iter())
                .flat_map(|p| {
                    p.crops.iter().map(|c| Crop {
                        id: format!("{}:{}", p.doc_id, c.id),
                        ..c.clone()
                    })
                })
                .collect();
            let crops = j.crops.len();
            let p = j.precut.as_mut().unwrap();
            let one = p.snippets[0].clone();
            p.snippets = (0..crops as u64)
                .map(|i| Snippet {
                    offset: i * one.bytes,
                    ..one.clone()
                })
                .collect();
            p.input.bytes = one.bytes * crops as u64;
            j.id = j.identity().unwrap();
            j.validate()
        };
        unit(32, 60).unwrap();
        unit(MAX_BUNDLE_PAGES, MAX_CROPS).unwrap();
        assert!(unit(MAX_BUNDLE_PAGES + 1, MAX_CROPS).is_err());
        assert!(unit(MAX_BUNDLE_PAGES, MAX_CROPS + 1).is_err());
    }

    #[test]
    fn a_result_of_a_full_unit_lists_every_looped_crop_and_no_more() {
        let (mut r, mut readings, _) = result(Outcome::Ok, &[("c01", "one")]);
        let mut check = |crops: usize, key: &str, bits: usize| {
            readings.readings = (0..crops)
                .map(|i| Reading {
                    id: format!("c{i:04}"),
                    ms: 1,
                    text: "text".into(),
                    tokens: 1,
                })
                .collect();
            readings.diag = [(key.to_string(), "f".repeat(bits))].into();
            let bytes = serde_json::to_vec(&readings).unwrap();
            (r.crops, r.read) = (crops as u32, crops as u32);
            (r.readings_bytes, r.readings_sha256) = (bytes.len() as u64, sha256(&bytes));
            r.check(&bytes, b"").map(|_| ())
        };
        check(1920, LOOP_BITS_KEY, 480).unwrap();
        check(MAX_BUNDLE_CROPS, LOOP_BITS_KEY, 512).unwrap();
        assert!(check(MAX_BUNDLE_CROPS + 1, LOOP_BITS_KEY, 512).is_err());
        assert!(check(1920, LOOP_BITS_KEY, 513).is_err());
        assert!(check(1920, "other", 257).is_err());
    }
}
