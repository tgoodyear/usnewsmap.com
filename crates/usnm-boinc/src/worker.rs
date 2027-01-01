//! One page inside BOINC's job container. No Azure or LoC operations.
use crate::{atomic, read};
use anyhow::{ensure, Context};
use std::{
    path::Path,
    time::{Duration, Instant},
};
use usnm_ocr_contract::boinc::{self, Job, ResultManifest};
use usnm_ocr_worker::engine::{self, Engine, Runner, Tesseract, TesseractOptions};

pub async fn run(work: &Path) -> anyhow::Result<()> {
    let work = crate::plain_path(work.canonicalize().context("the slot's path")?);
    if work.join(crate::assess::JOB_FILE).exists() {
        return crate::assess::work::run(&work).await;
    }
    if work.join(crate::gold::job::JOB_FILE).exists() {
        return crate::gold::work::run(&work).await;
    }
    if work.join(crate::surya::JOB_FILE).exists() {
        return crate::surya::work::run(&work).await;
    }
    if work.join(crate::quality::JOB_FILE).exists() {
        return crate::quality::work::run(&work).await;
    }
    if work.join(crate::qwen::JOB_FILE).exists() {
        return crate::qwen::work::run(&work).await;
    }
    if work.join(crate::ndlocr::JOB_FILE).exists() {
        return crate::ndlocr::work(&work).await;
    }
    let bundle = work.join(crate::trial::BUNDLE_FILE).exists();
    if work.join(crate::trial::JOB_FILE).exists() {
        ensure!(!bundle, "the slot holds two kinds of trial");
        return crate::trial::work::run(&work).await;
    }
    if bundle {
        return crate::trial::bundle_work::run(&work).await;
    }
    if work
        .join(usnm_ocr_contract::boinc::bundle::JOB_FILE)
        .exists()
    {
        return crate::bundle::work::run(&work).await;
    }
    for name in ["result.json", "text.txt", "layout.xml", "fraction_done"] {
        let p = work.join(name);
        if p.exists() {
            std::fs::remove_file(p)?;
        }
    }
    let request = read(&work.join("request.json"), boinc::MAX_REQUEST)?;
    let job: Job = serde_json::from_slice(&request)?;
    job.validate()?;
    // Only a line job's request is over the page job's limit.
    ensure!(
        job.lines.is_some() || request.len() <= boinc::MAX_JSON,
        "file over size limit"
    );
    // Before the scan is read and the engine started: if the VM can't hold the task, the client
    // retries it later (#1934).
    let memory = crate::memgate::Memory::system(&work, job.engine.kind);
    if !memory.gate()? {
        return Ok(());
    }
    let page = work.join("page");
    let reading = async {
        let image = read(&page, boinc::MAX_SCAN)?;
        ensure!(
            image.len() as u64 == job.scan.bytes && boinc::sha256(&image) == job.scan.sha256,
            "input scan checksum mismatch"
        );
        check_complete(&image)?;
        check_models(&job.engine)?;
        let engine = tesseract(&job.engine).await?;
        check_route(&engine, &job)?;
        if job.lines.is_some() {
            crate::lines::ocr_lines(&engine, &job, &image).await
        } else {
            ocr_page(&engine, &job, &page).await
        }
    };
    // Killed for the VM's memory: the client retries it later (#2732).
    let Some(read) = memory.read(&job.id, reading).await? else {
        return Ok(());
    };
    let (result, text, alto) = read?;
    atomic(&work.join("text.txt"), text.as_bytes())?;
    atomic(&work.join("layout.xml"), &alto)?;
    atomic(
        &work.join("result.json"),
        &serde_json::to_vec_pretty(&result)?,
    )?;
    atomic(&work.join("fraction_done"), b"1.0\n")?;
    #[cfg(unix)]
    for name in ["text.txt", "layout.xml", "result.json", "fraction_done"] {
        let path = work.join(name);
        std::fs::File::open(&path)
            .and_then(|f| crate::slot_readable(&f))
            .with_context(|| format!("make {} readable by the BOINC client", path.display()))?;
    }
    Ok(())
}

/// A JP2 cut short at LoC (#1457) isn't read: Tesseract would fail on it or
/// read part of the page, and the page keeps LoC's text.
pub(crate) fn check_complete(image: &[u8]) -> anyhow::Result<()> {
    match usnm_ocr_contract::jp2::truncation(image) {
        Some(reason) => anyhow::bail!("source_truncated: LoC's JP2 is cut short: {reason}"),
        None => Ok(()),
    }
}

/// The image's Tesseract, set up for `spec` (one thread, the page deadline, and the column cut
/// when the job asks for it, #2467).
pub(crate) async fn tesseract(
    spec: &usnm_ocr_contract::boinc::Engine,
) -> anyhow::Result<Tesseract> {
    tesseract_at(spec, engine_program()).await
}

pub(crate) async fn tesseract_at(
    spec: &usnm_ocr_contract::boinc::Engine,
    program: std::path::PathBuf,
) -> anyhow::Result<Tesseract> {
    ensure!(
        !spec.column_cut || spec.kind == engine::EngineKind::Tesseract,
        "the column cut is for Tesseract jobs only"
    );
    // The native worker's CPU limit is per engine process, and the cut runs one per strip, so
    // a cut page could use the page deadline once per strip. Until one budget covers the whole
    // page, the native worker refuses the cut.
    ensure!(
        !spec.column_cut || std::env::var_os(CPU_DEADLINE_ENV).is_none(),
        "the native worker does not take the column cut"
    );
    Ok(Tesseract::detect(TesseractOptions {
        runner: Runner::Host(program),
        psm: spec.psm,
        dpi: spec.dpi.into(),
        threads: 1,
        timeout: read_timeout(spec.timeout_secs),
        wall_limit: read_wall_limit(),
    })
    .await?
    .with_column_cut(spec.column_cut))
}

/// The output configs of a tessdata directory that isn't the image's own, as Debian's package has
/// them.
pub(crate) const CONFIGS: [(&str, &str); 2] = [
    ("alto", "tessedit_create_alto 1\n"),
    (
        "txt",
        "# This config file should be used with other config files which create renderers.\n\
         # usage example: tesseract eurotext.tif eurotext txt hocr pdf\n\
         tessedit_create_txt 1\n",
    ),
];

/// What runs the engine: `tesseract`, found on `PATH`, which is the container's engine and, on
/// Linux and macOS, the native worker's link to its engine. Windows has no link, so the native
/// worker's unit names the engine's path.
pub(crate) fn engine_program() -> std::path::PathBuf {
    #[cfg(all(windows, target_arch = "x86_64"))]
    if let Some(path) = std::env::var_os(crate::native::REAL_TESSERACT_ENV) {
        return path.into();
    }
    "tesseract".into()
}

/// Set in the native worker's unit to the deadline of one read, in CPU seconds
/// ([`crate::native`]).
pub(crate) const CPU_DEADLINE_ENV: &str = "USNM_TESSERACT_CPU_SECS";
/// A native task's reads by the clock: long enough for any suspension BOINC allows a task.
const NATIVE_WALL_TIMEOUT: Duration = Duration::from_secs(30 * 24 * 3600);

/// The container worker's outer limit on one page by the clock, suspensions included: a unit's
/// BOINC deadline (`delay_bound`), after which its result is late anyway.
const CONTAINER_WALL_LIMIT: Duration = Duration::from_secs(72 * 3600);

/// The limit on one page. In the container it is the time the worker runs: BOINC pauses the whole
/// container, and [`read_wall_limit`] bounds the page by the clock. Under the native worker the
/// engine has a CPU limit instead, which doesn't run during a suspension either. A gold unit
/// keeps its limit by the clock: it starts again after a suspension, and its validator bounds
/// crop times.
pub(crate) fn read_timeout(secs: u32) -> Duration {
    if std::env::var_os(CPU_DEADLINE_ENV).is_some() {
        NATIVE_WALL_TIMEOUT
    } else {
        Duration::from_secs(secs.into())
    }
}

/// The limit on one page by the clock, for the container worker. The native worker isn't paused
/// with its engine in one container, and its limit by the clock is `NATIVE_WALL_TIMEOUT`.
pub(crate) fn read_wall_limit() -> Option<Duration> {
    std::env::var_os(CPU_DEADLINE_ENV)
        .is_none()
        .then_some(CONTAINER_WALL_LIMIT)
}

/// The installed engine is the job's version and routes its language to its profile: a line
/// job's line language to its line route (#1621), whatever the page's language is.
pub(crate) fn check_route(engine: &Tesseract, job: &Job) -> anyhow::Result<()> {
    let route = match &job.lines {
        // The words route (#1666): the line model and the English model, by the job's profile.
        Some(lines) if job.engine.profile == boinc::LINE_WORDS_PROFILE => {
            engine::route_line_words(&lines.language, engine.installed())
        }
        Some(lines) => engine::route_lines(&lines.language, engine.installed()),
        None => engine::route(&job.message.language, engine.installed()),
    };
    ensure!(
        engine.version() == job.engine.version
            && route
                == Some(engine::EngineRoute {
                    kind: job.engine.kind,
                    profile: job.engine.profile.clone()
                }),
        "engine version/route differs from job"
    );
    Ok(())
}

/// Reads one page's scan at `image` and checks the output: the result manifest, the text and
/// the ALTO, as a single-page unit returns them.
pub(crate) async fn ocr_page(
    engine: &dyn Engine,
    job: &Job,
    image: &Path,
) -> anyhow::Result<(ResultManifest, String, Vec<u8>)> {
    let started = Instant::now();
    let scratch = tempfile::tempdir()?;
    let mut output = engine
        .ocr(image, &job.message.language, scratch.path())
        .await?;
    // A cut read's ALTO carries its options (#2122): where the page was cut, or why it was read
    // whole. A whole-page job's ALTO is as before.
    if job.engine.column_cut {
        let alto = std::str::from_utf8(&output.alto).context("the engine's ALTO isn't UTF-8")?;
        output.alto = crate::retry::splice_notes(
            alto,
            &[(crate::retry::ALTO_READ_OPTIONS, &output.read.options_json)],
        )?
        .into_bytes();
    }
    ensure!(
        output.text.len() <= boinc::MAX_TEXT && output.alto.len() <= boinc::MAX_ALTO,
        "result over limit"
    );
    usnm_alto::check(&output.alto, &usnm_alto::Limits::default())?;
    let result = ResultManifest {
        v: job.v,
        job_id: job.id.clone(),
        scan_sha256: job.scan.sha256.clone(),
        engine: job.engine.clone(),
        text_sha256: boinc::sha256(output.text.as_bytes()),
        alto_sha256: boinc::sha256(&output.alto),
        elapsed_ms: u64::try_from(started.elapsed().as_millis()).unwrap_or(u64::MAX),
        completed_at: chrono::Utc::now().to_rfc3339(),
    };
    Ok((result, output.text, output.alto))
}

/// Checks the installed models of `engine.profile` against the lock and
/// the job's profile digest.
pub fn check_models(spec: &usnm_ocr_contract::boinc::Engine) -> anyhow::Result<()> {
    ensure!(
        spec.kind == engine::EngineKind::Tesseract,
        "this worker only supports Tesseract jobs"
    );
    let models = std::env::var_os("TESSDATA_PREFIX")
        .context("TESSDATA_PREFIX must point to the locked image's models")?;
    for name in spec.profile.split('+') {
        let physical = format!("tessdata/{name}.traineddata");
        let expected = engine::MODELS_LOCK
            .lines()
            .filter(|s| !s.starts_with('#'))
            .find_map(|s| {
                let fields: Vec<_> = s.split_whitespace().collect();
                if fields.len() == 3 && fields[0] == physical {
                    Some(fields[2])
                } else {
                    None
                }
            })
            .context("model not in lock")?;
        ensure!(
            boinc::sha256(&read(
                &Path::new(&models).join(format!("{name}.traineddata")),
                64 << 20
            )?) == expected,
            "installed model checksum mismatch"
        );
    }
    ensure!(
        engine::models_digest(engine::MODELS_LOCK, &spec.profile)
            .context("model digest")?
            .to_string()
            == spec.models,
        "profile digest mismatch"
    );
    Ok(())
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use usnm_ocr_contract::{boinc, routing::EngineKind};

    fn spec(column_cut: bool) -> boinc::Engine {
        boinc::Engine {
            kind: EngineKind::Tesseract,
            image: format!("sha256:{}", "a".repeat(64)),
            version: "5.5.0".into(),
            profile: "eng".into(),
            models: "sha256:0123456789ab".into(),
            psm: 3,
            dpi: 300,
            timeout_secs: 600,
            column_cut,
        }
    }

    #[tokio::test]
    async fn the_job_turns_the_column_cut_on() {
        let dir = tempfile::tempdir().unwrap();
        let program = dir.path().join("tesseract");
        usnm_test_support::write_executable(
            &program,
            "#!/bin/sh\ncase \"$1\" in\n--version) echo 'tesseract 5.5.0' ;;\n\
             --list-langs) printf 'List of available languages (1):\\neng\\n' ;;\nesac\n",
        )
        .unwrap();
        for on in [false, true] {
            let t = tesseract_at(&spec(on), program.clone()).await.unwrap();
            assert_eq!(
                t.execution_config().get("column_cut"),
                on.then_some(&serde_json::Value::Bool(true)),
                "{on}"
            );
        }
        let mut other = spec(true);
        other.kind = EngineKind::NdlocrLite;
        let err = tesseract_at(&other, program).await.unwrap_err().to_string();
        assert!(err.contains("column cut"), "{err}");
    }

    /// The trial file decides, whatever else the slot holds: its reader refuses this version.
    #[tokio::test]
    async fn a_slot_with_a_trial_is_read_as_one() {
        let slot = tempfile::tempdir().unwrap();
        for other in ["request.json", boinc::bundle::JOB_FILE] {
            std::fs::write(slot.path().join(other), "{}").unwrap();
        }
        let job = serde_json::json!({
            "v": 2, "kind": "trial", "campaign": "test", "instance": "",
            "doc_id": "a",
            "scan": {"sha256": "", "bytes": 1},
            "engine": {"image": "", "bases": [], "version": "", "psm": 3, "dpi": 300,
                       "timeout_secs": 1},
            "control": {"name": "eng", "sha256": ""},
            "models": [],
        });
        std::fs::write(slot.path().join(crate::trial::JOB_FILE), job.to_string()).unwrap();
        let error = run(slot.path()).await.unwrap_err().to_string();
        assert!(error.contains("unsupported trial job version"), "{error}");
        // Two trials are neither.
        std::fs::write(slot.path().join(crate::trial::BUNDLE_FILE), "{}").unwrap();
        let error = run(slot.path()).await.unwrap_err().to_string();
        assert!(error.contains("two kinds of trial"), "{error}");
        // A bundle alone goes to its own reader.
        std::fs::remove_file(slot.path().join(crate::trial::JOB_FILE)).unwrap();
        let error = run(slot.path()).await.unwrap_err().to_string();
        assert!(error.contains("missing field `v`"), "{error}");
    }

    /// Reads every page with one ALTO and one set of read options.
    #[derive(Debug)]
    struct Fixed;
    #[async_trait::async_trait]
    impl Engine for Fixed {
        fn source(&self) -> &str {
            "fixed"
        }
        fn can_read(&self, _: &str) -> bool {
            true
        }
        async fn ocr(
            &self,
            _: &Path,
            _: &str,
            _: &Path,
        ) -> Result<engine::EngineOutput, engine::EngineError> {
            let mut read = engine::ReadInfo::local("fixed");
            read.options_json = r#"{"column_cut":"none","dpi":300,"psm":3}"#.into();
            Ok(engine::EngineOutput {
                alto: FIXED_ALTO.as_bytes().to_vec(),
                text: "word".into(),
                page: None,
                layout_from: "ALTO",
                engine: "tesseract/5.5.0".into(),
                read,
            })
        }
    }
    const FIXED_ALTO: &str = "<?xml version=\"1.0\" encoding=\"UTF-8\"?>\n<alto xmlns=\"http://www.loc.gov/standards/alto/ns-v3#\"><Description><MeasurementUnit>pixel</MeasurementUnit><sourceImageInformation><fileName>page</fileName></sourceImageInformation></Description><Layout><Page ID=\"P1\" WIDTH=\"100\" HEIGHT=\"100\" PHYSICAL_IMG_NR=\"1\"><PrintSpace HPOS=\"0\" VPOS=\"0\" WIDTH=\"100\" HEIGHT=\"100\"></PrintSpace></Page></Layout></alto>";

    #[tokio::test]
    async fn a_cut_reads_options_go_into_its_alto_and_a_whole_page_alto_is_unchanged() {
        let dir = tempfile::tempdir().unwrap();
        let image = dir.path().join("page");
        std::fs::write(&image, [1u8]).unwrap();
        let whole = crate::bundle::work::tests::job(1);
        let (result, _, a) = ocr_page(&Fixed, &whole, &image).await.unwrap();
        assert_eq!(a, FIXED_ALTO.as_bytes());
        assert_eq!(result.alto_sha256, boinc::sha256(FIXED_ALTO.as_bytes()));
        let mut cut = whole.clone();
        cut.engine.column_cut = true;
        let (result, _, a) = ocr_page(&Fixed, &cut, &image).await.unwrap();
        let a = String::from_utf8(a).unwrap();
        assert!(
            a.contains(&format!(
                "<fileName>page</fileName><fileIdentifier fileIdentifierLocation=\"{}\">{{\"column_cut\":\"none\",\"dpi\":300,\"psm\":3}}</fileIdentifier></sourceImageInformation>",
                crate::retry::ALTO_READ_OPTIONS
            )),
            "{a}"
        );
        // The hash is of the ALTO as published, note and all.
        assert_eq!(result.alto_sha256, boinc::sha256(a.as_bytes()));
    }
}
