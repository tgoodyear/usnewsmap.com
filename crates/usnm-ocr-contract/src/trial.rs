//! File-based jobs for trial readings of Tesseract models (docs/boinc/apps/trial-models.md): one
//! page per BOINC workunit, read by the image's own `eng` as the control and then by each model
//! sent with the job. For study only: nothing here is a production job or result.
use crate::boinc::{is_sha256, sha256, MAX_ALTO, MAX_TEXT};
use anyhow::{ensure, Context};
use serde::{Deserialize, Serialize};

pub const VERSION: u32 = 1;
pub const KIND: &str = "trial";
/// The BOINC batch of every trial workunit, used by nothing else: results go to `results/7301`.
/// The server's scripts name it too, and boinc/project/test_config.py checks that they agree.
pub const BATCH: u32 = 7301;
/// The unit's request in the BOINC slot.
pub const JOB_FILE: &str = "trial.json";
pub const RESULT_FILE: &str = "result.json";
/// Every reading's text, one after the other, in the order of [`Result::readings`].
pub const TEXTS_FILE: &str = "texts.bin";
/// Every reading's ALTO, as [`TEXTS_FILE`].
pub const LAYOUTS_FILE: &str = "layouts.bin";
/// The model of the control reading. It comes from the worker's image, never with the job.
pub const CONTROL: &str = "eng";
pub const MAX_MODELS: usize = 8;
pub const MAX_MODEL: usize = 64 << 20;
pub const MAX_BASES: usize = 4;
pub const MAX_JSON: usize = 16 << 10;
pub const MAX_RESULT: usize = 64 << 10;
/// The most characters a failed reading keeps of what went wrong.
pub const MAX_DETAIL_CHARS: usize = 400;

/// The most bytes of [`TEXTS_FILE`] for a job of `readings` readings, the control included.
pub const fn max_texts(readings: usize) -> usize {
    readings * MAX_TEXT
}
/// The most bytes of [`LAYOUTS_FILE`], as [`max_texts`].
pub const fn max_layouts(readings: usize) -> usize {
    readings * MAX_ALTO
}

/// A slot input: the page's scan.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Scan {
    pub sha256: String,
    pub bytes: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Engine {
    /// The worker image's full digest.
    pub image: String,
    /// The Tesseract images it was built on, pinned by digest: one for each processor kind in the
    /// worker image. A worker names its own as `USNM_TESSERACT_IMAGE` and refuses a unit that does
    /// not list it.
    pub bases: Vec<String>,
    pub version: String,
    pub psm: u8,
    pub dpi: u16,
    /// The deadline of one reading.
    pub timeout_secs: u32,
}

/// The reading the others are compared with.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Control {
    /// Always [`CONTROL`].
    pub name: String,
    /// Its `.traineddata` file's sum in the engine image's models.lock.
    pub sha256: String,
}

/// A model sent with the job.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Model {
    pub name: String,
    pub sha256: String,
    pub bytes: u64,
}
impl Model {
    /// The open name of model number `n` in the slot.
    pub fn input(n: usize) -> String {
        format!("model_{n}")
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Job {
    pub v: u32,
    /// Always [`KIND`].
    pub kind: String,
    pub campaign: String,
    /// The sum that tells this staging of the campaign from another under the same name, so that
    /// their units never share a workunit name.
    pub instance: String,
    pub doc_id: String,
    pub scan: Scan,
    pub engine: Engine,
    pub control: Control,
    pub models: Vec<Model>,
}

/// The campaign rule of `bridge-job.sh`: 1 to 41 of [a-z0-9-], not first a dash.
pub fn check_campaign(name: &str) -> anyhow::Result<()> {
    ensure!(
        (1..=41).contains(&name.len())
            && !name.starts_with('-')
            && name
                .bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-'),
        "the campaign must be 1 to 41 of [a-z0-9-] and not start with a dash"
    );
    Ok(())
}

pub fn check_model_name(name: &str) -> anyhow::Result<()> {
    ensure!(
        (1..=32).contains(&name.len())
            && name
                .bytes()
                .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_'),
        "invalid model name {name:?}: 1 to 32 of [a-z0-9_]"
    );
    ensure!(
        name != CONTROL,
        "{CONTROL} is the control, from the worker's image"
    );
    Ok(())
}

/// What every trial job says of its engine, whatever its format.
pub(crate) fn check_engine(image: &str, bases: &[String], version: &str) -> anyhow::Result<()> {
    ensure!(
        image.strip_prefix("sha256:").is_some_and(is_sha256),
        "engine image must be a full digest"
    );
    ensure!(
        (1..=MAX_BASES).contains(&bases.len()),
        "a trial names 1 to {MAX_BASES} engine bases"
    );
    let mut seen = std::collections::BTreeSet::new();
    for base in bases {
        ensure!(
            base.rsplit_once("sha256:")
                .is_some_and(|(_, d)| is_sha256(d))
                && base.len() <= 256
                && !base.chars().any(|c| c.is_control() || c.is_whitespace()),
            "engine base must be pinned by full digest"
        );
        ensure!(seen.insert(base), "engine base {base} is named twice");
    }
    ensure!(
        (1..=64).contains(&version.len())
            && !version.chars().any(|c| c.is_control() || c.is_whitespace()),
        "invalid engine version"
    );
    Ok(())
}

/// The deadline of one reading.
pub(crate) fn check_timeout(secs: u32) -> anyhow::Result<()> {
    ensure!((1..=3600).contains(&secs), "invalid page deadline");
    Ok(())
}

/// The models sent with a job, apart from how many there may be.
pub(crate) fn check_models(models: &[Model]) -> anyhow::Result<()> {
    let mut seen = std::collections::BTreeSet::new();
    for m in models {
        check_model_name(&m.name)?;
        ensure!(seen.insert(&m.name), "model {} is named twice", m.name);
        ensure!(is_sha256(&m.sha256), "invalid checksum of model {}", m.name);
        ensure!(
            (1..=MAX_MODEL as u64).contains(&m.bytes),
            "invalid size of model {}",
            m.name
        );
    }
    Ok(())
}

/// What was measured of the reading `name`.
pub(crate) fn check_figures(
    name: &str,
    seconds: Option<f64>,
    cpu_seconds: Option<f64>,
    peak_rss_kib: Option<u64>,
) -> anyhow::Result<()> {
    ensure!(
        [seconds, cpu_seconds]
            .into_iter()
            .flatten()
            .all(|s| s.is_finite() && s > 0.0)
            && peak_rss_kib.is_none_or(|k| k > 0),
        "{name}: an unknown time or peak must be null"
    );
    Ok(())
}

/// What a failure keeps of the cause.
pub(crate) fn check_detail(name: &str, detail: Option<&String>) -> anyhow::Result<()> {
    ensure!(
        detail.is_none_or(|d| {
            d.chars().count() <= MAX_DETAIL_CHARS && !d.chars().any(char::is_control)
        }),
        "{name}: invalid failure detail"
    );
    Ok(())
}

impl Job {
    /// The sha256 of the whole job: another scan, model, engine or campaign is another job.
    pub fn identity(&self) -> anyhow::Result<String> {
        Ok(sha256(&serde_json::to_vec(self)?))
    }
    pub fn workunit(&self) -> anyhow::Result<String> {
        Ok(format!("usnm_trial_{}", self.identity()?))
    }
    /// The control and the sent models, in the order they are read, with their models' sums.
    pub fn readings(&self) -> impl Iterator<Item = (&str, &str)> {
        std::iter::once((self.control.name.as_str(), self.control.sha256.as_str())).chain(
            self.models
                .iter()
                .map(|m| (m.name.as_str(), m.sha256.as_str())),
        )
    }
    pub fn validate(&self) -> anyhow::Result<()> {
        ensure!(self.v == VERSION, "unsupported trial job version");
        ensure!(self.kind == KIND, "not a trial job");
        check_campaign(&self.campaign)?;
        ensure!(is_sha256(&self.instance), "invalid campaign instance");
        crate::quality::check_doc_id(&self.doc_id)?;
        ensure!(is_sha256(&self.scan.sha256), "invalid scan checksum");
        ensure!(
            (1..=crate::boinc::MAX_SCAN as u64).contains(&self.scan.bytes),
            "invalid scan size"
        );
        let e = &self.engine;
        check_engine(&e.image, &e.bases, &e.version)?;
        ensure!(
            e.psm == 3 && e.dpi == 300,
            "a trial uses the production profile: PSM 3, DPI 300"
        );
        check_timeout(e.timeout_secs)?;
        ensure!(
            self.control.name == CONTROL && is_sha256(&self.control.sha256),
            "the control must be {CONTROL} with its checksum"
        );
        ensure!(
            (1..=MAX_MODELS).contains(&self.models.len()),
            "a trial sends 1 to {MAX_MODELS} models"
        );
        check_models(&self.models)
    }
}

/// Where one reading's bytes are in [`TEXTS_FILE`] or [`LAYOUTS_FILE`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Span {
    pub offset: u64,
    pub length: u64,
    pub sha256: String,
}
impl Span {
    /// Appends `bytes` to `all` and says where they are.
    pub fn push(all: &mut Vec<u8>, bytes: &[u8]) -> Self {
        let offset = all.len() as u64;
        all.extend_from_slice(bytes);
        Self {
            offset,
            length: bytes.len() as u64,
            sha256: sha256(bytes),
        }
    }
    /// The span's bytes, when it is inside `all` and its checksum is right.
    pub fn of<'a>(&self, all: &'a [u8]) -> anyhow::Result<&'a [u8]> {
        let bytes = usize::try_from(self.offset)
            .ok()
            .zip(usize::try_from(self.length).ok())
            .and_then(|(at, len)| all.get(at..at.checked_add(len)?))
            .context("a reading is outside its file")?;
        ensure!(
            sha256(bytes) == self.sha256,
            "a reading's checksum does not match"
        );
        Ok(bytes)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FailureClass {
    Exit,
    Signal,
    Timeout,
    Memory,
    /// The engine ended well but its text or ALTO is missing, too large or not valid.
    Output,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum Outcome {
    Ok {
        text: Span,
        layout: Span,
    },
    Failed {
        class: FailureClass,
        code: Option<i32>,
        signal: Option<i32>,
        /// The end of the engine's stderr, or what was wrong with its output.
        detail: Option<String>,
    },
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Reading {
    pub name: String,
    pub model_sha256: String,
    pub outcome: Outcome,
    /// How long the engine ran. Each time the computer pauses the task adds at most a few seconds.
    /// `None` when it is not known.
    pub seconds: Option<f64>,
    /// The processor time, user and system, of the engine's own process, from the kernel's figures
    /// when it ended. `None` when it is not known.
    pub cpu_seconds: Option<f64>,
    /// The highest `VmHWM` of the engine seen while it ran. It is looked at about 10 times a
    /// second, so the true peak can be higher. `None` when it was never seen.
    pub peak_rss_kib: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Result {
    pub v: u32,
    pub job_sha256: String,
    /// What the worker's Tesseract says its version is.
    pub engine_version: String,
    /// The one of the job's [`Engine::bases`] that the worker was built on.
    pub engine_base: String,
    /// The computer's id, as its BOINC client wrote it. It tells readings of one page on two
    /// computers apart. It proves nothing. `None` when it is not known.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub host_id: Option<u64>,
    /// The control, then the job's models in the job's order.
    pub readings: Vec<Reading>,
    pub completed_at: String,
}
impl Result {
    /// Checks that this is a whole and undamaged result of `job`.
    pub fn check(&self, job: &Job, texts: &[u8], layouts: &[u8]) -> anyhow::Result<()> {
        ensure!(self.v == VERSION, "unsupported trial result version");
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
        chrono::DateTime::parse_from_rfc3339(&self.completed_at)?;
        ensure!(
            self.readings
                .iter()
                .map(|r| (r.name.as_str(), r.model_sha256.as_str()))
                .eq(job.readings()),
            "the readings are not the job's control and models in order"
        );
        let (mut text_end, mut layout_end) = (0, 0);
        for (i, r) in self.readings.iter().enumerate() {
            check_figures(&r.name, r.seconds, r.cpu_seconds, r.peak_rss_kib)?;
            match &r.outcome {
                Outcome::Ok { text, layout } => {
                    ensure!(
                        text.offset == text_end && layout.offset == layout_end,
                        "{}: the readings do not follow each other",
                        r.name
                    );
                    let bytes = text.of(texts).with_context(|| r.name.clone())?;
                    ensure!(bytes.len() <= MAX_TEXT, "{}: text over size limit", r.name);
                    ensure!(
                        std::str::from_utf8(bytes).is_ok(),
                        "{}: text is not UTF-8",
                        r.name
                    );
                    let bytes = layout.of(layouts).with_context(|| r.name.clone())?;
                    ensure!(bytes.len() <= MAX_ALTO, "{}: ALTO over size limit", r.name);
                    // No overflow: both spans are inside their files.
                    text_end += text.length;
                    layout_end += layout.length;
                }
                Outcome::Failed { detail, .. } => {
                    ensure!(i > 0, "a result needs its control reading");
                    check_detail(&r.name, detail.as_ref())?;
                }
            }
        }
        ensure!(
            text_end == texts.len() as u64 && layout_end == layouts.len() as u64,
            "the files hold more than the readings"
        );
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn job() -> Job {
        Job {
            v: VERSION,
            kind: KIND.into(),
            campaign: "test-1".into(),
            instance: "0".repeat(64),
            doc_id: "sn00000001_1900-01-01_ed-1_seq-1".into(),
            scan: Scan {
                sha256: "a".repeat(64),
                bytes: 10,
            },
            engine: Engine {
                image: format!("sha256:{}", "b".repeat(64)),
                bases: vec![
                    format!("registry.example/tesseract@sha256:{}", "c".repeat(64)),
                    format!("sha256:{}", "9".repeat(64)),
                ],
                version: "5.5.0".into(),
                psm: 3,
                dpi: 300,
                timeout_secs: 1200,
            },
            control: Control {
                name: CONTROL.into(),
                sha256: "d".repeat(64),
            },
            models: vec![
                Model {
                    name: "first".into(),
                    sha256: "e".repeat(64),
                    bytes: 5,
                },
                Model {
                    name: "second".into(),
                    sha256: "f".repeat(64),
                    bytes: 6,
                },
            ],
        }
    }

    #[test]
    fn a_job_round_trips_and_names_its_control() {
        let j = job();
        j.validate().unwrap();
        let text = serde_json::to_vec_pretty(&j).unwrap();
        assert!(text.len() <= MAX_JSON);
        let back: Job = serde_json::from_slice(&text).unwrap();
        assert_eq!(back, j);
        assert_eq!(back.identity().unwrap(), j.identity().unwrap());
        let names: Vec<_> = j.readings().map(|(n, _)| n).collect();
        assert_eq!(names, ["eng", "first", "second"]);
    }

    #[test]
    fn the_identity_changes_with_what_is_read_and_how() {
        let id = job().identity().unwrap();
        let changes: [fn(&mut Job); 9] = [
            |j| j.models[1].sha256 = "0".repeat(64),
            |j| j.models[1].name = "other".into(),
            |j| j.models.swap(0, 1),
            |j| j.scan.sha256 = "0".repeat(64),
            |j| j.engine.image = format!("sha256:{}", "0".repeat(64)),
            |j| j.engine.bases[1] = format!("sha256:{}", "0".repeat(64)),
            |j| j.control.sha256 = "0".repeat(64),
            |j| j.campaign = "test-2".into(),
            |j| j.instance = "1".repeat(64),
        ];
        for (i, change) in changes.iter().enumerate() {
            let mut j = job();
            change(&mut j);
            j.validate().unwrap();
            assert_ne!(j.identity().unwrap(), id, "change {i}");
        }
    }

    #[test]
    fn a_job_outside_the_rules_is_refused() {
        let bad: [fn(&mut Job); 24] = [
            |j| j.v = 2,
            |j| j.kind = "page".into(),
            |j| j.campaign = "-a".into(),
            |j| j.campaign = "a".repeat(42),
            |j| j.campaign = "../a".into(),
            |j| j.instance.clear(),
            |j| j.doc_id = "../a".into(),
            |j| j.scan.bytes = 0,
            |j| j.scan.sha256 = "A".repeat(64),
            |j| j.engine.image = "local".into(),
            |j| j.engine.bases[1] = "tesseract:latest".into(),
            |j| j.engine.bases[1] = j.engine.bases[0].clone(),
            |j| j.engine.bases.clear(),
            |j| {
                j.engine.bases = (0..=MAX_BASES)
                    .map(|i| format!("sha256:{}", i.to_string().repeat(64)))
                    .collect()
            },
            |j| j.engine.psm = 6,
            |j| j.engine.timeout_secs = 0,
            |j| j.control.name = "first".into(),
            |j| j.models.clear(),
            |j| j.models = vec![j.models[0].clone(); 9],
            |j| j.models[1].name = "first".into(),
            |j| j.models[1].name = "eng".into(),
            |j| j.models[1].name = "a/b".into(),
            |j| j.models[1].bytes = MAX_MODEL as u64 + 1,
            |j| j.models[1].bytes = 0,
        ];
        for (i, change) in bad.iter().enumerate() {
            let mut j = job();
            change(&mut j);
            assert!(j.validate().is_err(), "change {i}");
        }
        // Eight models are allowed.
        let mut j = job();
        j.models = (0..MAX_MODELS)
            .map(|i| Model {
                name: format!("m{i}"),
                sha256: "e".repeat(64),
                bytes: MAX_MODEL as u64,
            })
            .collect();
        j.validate().unwrap();
        assert!(serde_json::to_vec_pretty(&j).unwrap().len() <= MAX_JSON);
    }

    #[test]
    fn unknown_fields_are_refused() {
        for at in ["", "/scan", "/engine", "/control", "/models/0"] {
            let mut v = serde_json::to_value(job()).unwrap();
            v.pointer_mut(at).unwrap()["extra"] = 1.into();
            assert!(serde_json::from_value::<Job>(v).is_err(), "{at:?}");
        }
    }

    #[cfg(feature = "pipeline")]
    #[test]
    fn a_trial_is_no_production_job_and_no_production_job_is_a_trial() {
        use crate::boinc;
        let trial = serde_json::to_vec(&job()).unwrap();
        assert!(serde_json::from_slice::<boinc::Job>(&trial).is_err());
        assert!(serde_json::from_slice::<boinc::bundle::Bundle>(&trial).is_err());
        // The fields that are the same in both don't make one of the other.
        let page: boinc::Job =
            serde_json::from_str(include_str!("fixtures/boinc-tesseract.json")).unwrap();
        assert!(serde_json::from_slice::<boinc::Job>(&serde_json::to_vec(&page).unwrap()).is_ok());
        assert!(serde_json::from_slice::<Job>(&serde_json::to_vec(&page).unwrap()).is_err());
        let mut second = page.clone();
        second.message.page = "sn12345678/1900-01-01/ed-1/seq-2".into();
        second.id = second.identity().unwrap();
        let bundle = boinc::bundle::Bundle::new(vec![page, second]).unwrap();
        assert!(serde_json::from_slice::<Job>(&serde_json::to_vec(&bundle).unwrap()).is_err());
        let name = job().workunit().unwrap();
        for production in ["usnm_ocrb_", "usnm_ocr_"] {
            assert!(!name.starts_with(production));
        }
        // A production page is `usnm_<sha256>`.
        assert!(!is_sha256(name.strip_prefix("usnm_").unwrap()));
        assert!(is_sha256(name.strip_prefix("usnm_trial_").unwrap()));
    }

    fn result(job: &Job) -> (Result, Vec<u8>, Vec<u8>) {
        let (mut texts, mut layouts) = (vec![], vec![]);
        let readings = job
            .readings()
            .map(|(name, sum)| Reading {
                name: name.into(),
                model_sha256: sum.into(),
                outcome: if name == "first" {
                    Outcome::Failed {
                        class: FailureClass::Exit,
                        code: Some(1),
                        signal: None,
                        detail: Some("bad model".into()),
                    }
                } else {
                    Outcome::Ok {
                        text: Span::push(&mut texts, name.as_bytes()),
                        layout: Span::push(&mut layouts, format!("<{name}/>").as_bytes()),
                    }
                },
                seconds: Some(1.5),
                cpu_seconds: Some(1.25),
                peak_rss_kib: None,
            })
            .collect();
        let r = Result {
            v: VERSION,
            job_sha256: job.identity().unwrap(),
            engine_version: "5.5.0".into(),
            engine_base: job.engine.bases[1].clone(),
            host_id: Some(4217),
            readings,
            completed_at: "2026-12-31T00:00:00Z".into(),
        };
        (r, texts, layouts)
    }

    #[test]
    fn a_result_round_trips_and_is_checked_against_its_job() {
        let j = job();
        let (r, texts, layouts) = result(&j);
        r.check(&j, &texts, &layouts).unwrap();
        let back: Result = serde_json::from_slice(&serde_json::to_vec(&r).unwrap()).unwrap();
        assert_eq!(back, r);
        let unknown = Result {
            host_id: None,
            ..r.clone()
        };
        let bytes = serde_json::to_vec(&unknown).unwrap();
        assert!(!String::from_utf8_lossy(&bytes).contains("host_id"));
        assert_eq!(serde_json::from_slice::<Result>(&bytes).unwrap(), unknown);
        let mut other = j.clone();
        other.models[1].sha256 = "0".repeat(64);
        assert!(r.check(&other, &texts, &layouts).is_err());
        let bad: [fn(&mut Result, &mut Vec<u8>); 12] = [
            |r, _| r.readings.swap(1, 2),
            |r, _| r.readings[2].model_sha256 = "0".repeat(64),
            |r, _| {
                r.readings.pop();
            },
            |r, _| r.readings[0].outcome = r.readings[1].outcome.clone(),
            |r, _| r.readings[0].seconds = Some(0.0),
            |r, _| r.readings[0].cpu_seconds = Some(0.0),
            |r, _| r.readings[0].cpu_seconds = Some(f64::NAN),
            |r, _| r.readings[0].peak_rss_kib = Some(0),
            |r, _| r.engine_version = "5.4.0".into(),
            |r, _| r.engine_base = format!("sha256:{}", "0".repeat(64)),
            |_, t| t[4] ^= 1,
            |_, t| t.push(b'x'),
        ];
        for (i, change) in bad.iter().enumerate() {
            let (mut r, mut t) = (r.clone(), texts.clone());
            change(&mut r, &mut t);
            assert!(r.check(&j, &t, &layouts).is_err(), "change {i}");
        }
        // A span past the end, also one whose end overflows.
        for (offset, length) in [(0, 1000), (u64::MAX, 2)] {
            let span = Span {
                offset,
                length,
                sha256: sha256(b""),
            };
            assert!(span.of(&texts).is_err());
        }
    }
}
