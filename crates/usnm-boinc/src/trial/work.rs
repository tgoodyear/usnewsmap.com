//! The worker's side of a trial unit, inside BOINC's job container. No network use.
use super::{
    prepare::{self, Grey},
    JOB_FILE,
};
use crate::memgate::{Memory, ASSEMBLY, SETUP};
use crate::{atomic_in_slot, read, worker};
use anyhow::{ensure, Context};
use std::{
    path::{Path, PathBuf},
    process::Stdio,
    time::Duration,
};
use tokio::io::AsyncReadExt as _;
use tokio::process::{Child, Command};
use usnm_ocr_contract::{
    boinc::{self, sha256, MAX_ALTO, MAX_SCAN, MAX_TEXT},
    trial::{
        Control, FailureClass, Job, Model, Outcome, Reading, Result as TrialResult, Span,
        LAYOUTS_FILE, MAX_JSON, MAX_MODEL, RESULT_FILE, TEXTS_FILE, VERSION,
    },
    trial_bundle::Preparation,
};
use usnm_ocr_worker::engine::{
    self,
    page_clock::{Over, PageClock},
    EngineFailure, EngineKind, Exited, ReadFailed,
};

const FRACTION_FILE: &str = "fraction_done";
/// Where the job's models are laid out for the engine.
const TESSDATA: &str = "tessdata";
/// How often a running engine's memory is looked at.
pub(super) const SAMPLE: Duration = Duration::from_millis(100);
/// How long an engine that was killed for its time may take to end.
const KILLED: Duration = Duration::from_secs(5);

/// What a unit is read with. Tests put their own in place of the image's.
pub(super) struct Bench {
    /// The Tesseract image the worker was built on.
    pub(super) base: String,
    pub(super) program: PathBuf,
    pub(super) memory: Memory,
    /// Checks the image's own models against its lock.
    pub(super) check_installed: fn(&boinc::Engine) -> anyhow::Result<()>,
    /// Makes a page's prepared form.
    pub(super) prepare: fn(Grey, Preparation) -> Option<Vec<u8>>,
    /// Measures a page.
    pub(super) measure: fn(Grey) -> prepare::Measures,
}

/// What was measured of one reading, kept also when the reading fails.
#[derive(Debug, Default)]
pub(super) struct Measured {
    pub(super) seconds: Option<f64>,
    pub(super) cpu_seconds: Option<f64>,
    pub(super) peak_rss_kib: Option<u64>,
    /// The reading was ended by the clock, with its pauses, and is not known to be slow.
    pub(super) paused_too_long: bool,
}

/// The engine ended well, but what it wrote is not a reading.
#[derive(Debug, thiserror::Error)]
#[error("{0}")]
struct BadOutput(String);

pub async fn run(work: &Path) -> anyhow::Result<()> {
    let job = read_job(work)?;
    unit(work, &job, &Bench::of_image(work)?).await
}

impl Bench {
    /// The image that this runs in.
    pub(super) fn of_image(work: &Path) -> anyhow::Result<Self> {
        Ok(Self {
            base: std::env::var("USNM_TESSERACT_IMAGE")
                .context("the worker image does not name its Tesseract image")?,
            program: worker::engine_program(),
            memory: Memory::system(work, EngineKind::Tesseract),
            check_installed: worker::check_models,
            prepare: prepare::prepare,
            measure: prepare::measure,
        })
    }

    /// Checks that the image has the job's engine and control, and returns the engine's version.
    pub(super) async fn check_engine(
        &self,
        spec: &boinc::Engine,
        control: &Control,
    ) -> anyhow::Result<String> {
        ensure!(
            locked_sum(engine::MODELS_LOCK, &control.name) == Some(control.sha256.as_str()),
            "the control is not this image's {}",
            control.name
        );
        (self.check_installed)(spec)?;
        let version = worker::tesseract_at(spec, self.program.clone())
            .await?
            .version()
            .to_owned();
        ensure!(version == spec.version, "engine version differs from job");
        Ok(version)
    }
}

/// Reads the slot `work` as the image does, with the Tesseract image `base` and the engine `program`
/// in place of the image's own.
#[cfg(all(test, unix))]
pub(super) async fn run_as(work: &Path, base: &str, program: PathBuf) -> anyhow::Result<()> {
    let bench = Bench {
        base: base.to_owned(),
        program,
        memory: Memory::unreadable(work),
        check_installed: |_| Ok(()),
        prepare: prepare::prepare,
        measure: prepare::measure,
    };
    unit(work, &read_job(work)?, &bench).await
}

/// Reads the unit, and removes the laid-out models however that ends. In a Docker job container
/// they belong to root, and the client then can't empty the slot.
async fn unit(work: &Path, job: &Job, bench: &Bench) -> anyhow::Result<()> {
    let ended = read_unit(work, job, bench).await;
    let _ = std::fs::remove_dir_all(work.join(TESSDATA));
    ended
}

fn read_job(work: &Path) -> anyhow::Result<Job> {
    let job: Job = serde_json::from_slice(&read(&work.join(JOB_FILE), MAX_JSON)?)?;
    job.validate()?;
    Ok(job)
}

async fn read_unit(work: &Path, job: &Job, bench: &Bench) -> anyhow::Result<()> {
    for name in [RESULT_FILE, TEXTS_FILE, LAYOUTS_FILE, FRACTION_FILE] {
        let path = work.join(name);
        if path.exists() {
            std::fs::remove_file(path)?;
        }
    }
    ensure!(
        job.engine.bases.contains(&bench.base),
        "the unit was staged for another Tesseract image"
    );
    if !bench.memory.gate()? {
        return Ok(());
    }
    let Some(ready) = bench.memory.read(SETUP, set_up(work, job, bench)).await? else {
        return Ok(());
    };
    let engine_version = ready?;

    let total = job.readings().count();
    let (mut texts, mut layouts) = (Vec::new(), Vec::new());
    let mut readings = Vec::with_capacity(total);
    for (i, (name, model_sha256)) in job.readings().enumerate() {
        let control = i == 0;
        if !control && !bench.memory.gate_next()? {
            return Ok(());
        }
        let mut measured = Measured::default();
        let label = format!("trial_{name}");
        let one = async {
            let tessdata = work.join(TESSDATA);
            let call = Call {
                program: &bench.program,
                model: name,
                tessdata: (!control).then_some(tessdata.as_path()),
                psm: job.engine.psm,
                dpi: job.engine.dpi,
                parameters: vec![],
                extra: vec![],
                timeout_secs: job.engine.timeout_secs,
            };
            let place = |input: &Path| {
                std::fs::copy(work.join("page"), input)
                    .map(drop)
                    .context("copying the scan into the scratch directory")
            };
            let read = read_page(&call, place, &mut measured, |_| Ok(())).await?;
            Ok((
                Span::push(&mut texts, &read.text),
                Span::push(&mut layouts, &read.layout),
            ))
        };
        // Killed for the VM's memory: the client retries the whole unit later.
        let Some(output) = bench.memory.read(&label, one).await? else {
            return Ok(());
        };
        let outcome = match output {
            Ok((text, layout)) => Outcome::Ok { text, layout },
            // Nothing to compare the models with.
            Err(e) if control => return Err(e.context("the control reading failed")),
            Err(e) => match failed(&e) {
                Some((class, code, signal, detail)) => Outcome::Failed {
                    class,
                    code,
                    signal,
                    detail,
                },
                None => return Err(e),
            },
        };
        readings.push(Reading {
            name: name.to_owned(),
            model_sha256: model_sha256.to_owned(),
            outcome,
            seconds: measured.seconds,
            cpu_seconds: measured.cpu_seconds,
            peak_rss_kib: measured.peak_rss_kib,
        });
        // Short of 1 until the results are written.
        let done = (i + 1) as f64 / (total + 1) as f64;
        atomic_in_slot(&work.join(FRACTION_FILE), format!("{done:.4}\n").as_bytes())?;
    }
    let assembled = async {
        let result = TrialResult {
            v: VERSION,
            job_sha256: job.identity()?,
            engine_version,
            engine_base: bench.base.clone(),
            host_id: crate::gold::work::host_id(work),
            readings,
            completed_at: chrono::Utc::now().to_rfc3339(),
        };
        result.check(job, &texts, &layouts)?;
        atomic_in_slot(&work.join(TEXTS_FILE), &texts)?;
        atomic_in_slot(&work.join(LAYOUTS_FILE), &layouts)?;
        atomic_in_slot(
            &work.join(RESULT_FILE),
            &serde_json::to_vec_pretty(&result)?,
        )
    };
    let Some(written) = bench.memory.read(ASSEMBLY, assembled).await? else {
        return Ok(());
    };
    written?;
    atomic_in_slot(&work.join(FRACTION_FILE), b"1.0\n")
}

/// Checks everything the unit reads with and lays out the job's models. Returns the engine's
/// version.
async fn set_up(work: &Path, job: &Job, bench: &Bench) -> anyhow::Result<String> {
    let scan = read(&work.join("page"), MAX_SCAN)?;
    ensure!(
        scan.len() as u64 == job.scan.bytes && sha256(&scan) == job.scan.sha256,
        "input scan checksum mismatch"
    );
    worker::check_complete(&scan)?;
    drop(scan);

    let version = bench
        .check_engine(&production_engine(job)?, &job.control)
        .await?;

    // Left by a run that BOINC stopped.
    let tessdata = work.join(TESSDATA);
    if tessdata.exists() {
        std::fs::remove_dir_all(&tessdata)?;
    }
    let configs = tessdata.join("configs");
    for dir in [&tessdata, &configs] {
        std::fs::create_dir(dir)?;
        // The client, another user than this container's, must be able to empty the slot, also
        // after a run that was killed here.
        #[cfg(unix)]
        crate::slot_removable(dir)?;
    }
    for (name, text) in worker::CONFIGS {
        std::fs::write(configs.join(name), text)?;
    }
    for (n, m) in job.models.iter().enumerate() {
        let model = read(&work.join(Model::input(n)), MAX_MODEL)?;
        ensure!(
            model.len() as u64 == m.bytes && sha256(&model) == m.sha256,
            "checksum mismatch of model {}",
            m.name
        );
        std::fs::write(tessdata.join(format!("{}.traineddata", m.name)), model)?;
    }
    Ok(version)
}

/// The engine production reads a page with, in the terms of an OCR job.
fn production_engine(job: &Job) -> anyhow::Result<boinc::Engine> {
    let e = &job.engine;
    engine_spec(
        &e.image,
        &e.version,
        &job.control,
        (e.psm, e.dpi),
        e.timeout_secs,
    )
}

pub(super) fn engine_spec(
    image: &str,
    version: &str,
    control: &Control,
    (psm, dpi): (u8, u16),
    timeout_secs: u32,
) -> anyhow::Result<boinc::Engine> {
    Ok(boinc::Engine {
        kind: EngineKind::Tesseract,
        image: image.to_owned(),
        version: version.to_owned(),
        profile: control.name.clone(),
        models: engine::models_digest(engine::MODELS_LOCK, &control.name)
            .context("model digest")?
            .to_string(),
        psm,
        dpi,
        timeout_secs,
        column_cut: false,
    })
}

/// The sum of the model `name` in an engine image's models.lock.
pub(super) fn locked_sum<'a>(lock: &'a str, name: &str) -> Option<&'a str> {
    let file = format!("tessdata/{name}.traineddata");
    lock.lines()
        .map(|l| l.split_whitespace().collect::<Vec<_>>())
        .find(|f| f.first() == Some(&file.as_str()))
        .and_then(|f| f.get(2).copied())
}

/// One run of the engine on a page. The control and the other models are read the same way: they
/// differ only in the model's name and in where the engine finds it.
pub(super) struct Call<'a> {
    pub(super) program: &'a Path,
    pub(super) model: &'a str,
    /// Where the engine finds the model, none for the image's own.
    pub(super) tessdata: Option<&'a Path>,
    pub(super) psm: u8,
    pub(super) dpi: u16,
    /// Each a `name=value` for `-c`.
    pub(super) parameters: Vec<String>,
    /// The suffixes of the files that those parameters make it write besides the text and ALTO.
    pub(super) extra: Vec<&'static str>,
    pub(super) timeout_secs: u32,
}

/// What the engine wrote.
pub(super) struct Output {
    pub(super) text: Vec<u8>,
    pub(super) layout: Vec<u8>,
    /// In the order of [`Call::extra`].
    pub(super) extra: Vec<Vec<u8>>,
}

/// Reads the scan that `place` puts at the path it is given. `running` is told again and again
/// how long the reading has run so far.
pub(super) async fn read_page(
    call: &Call<'_>,
    place: impl FnOnce(&Path) -> anyhow::Result<()>,
    measured: &mut Measured,
    mut running: impl FnMut(Duration) -> anyhow::Result<()>,
) -> anyhow::Result<Output> {
    let scratch = tempfile::tempdir()?;
    // As production's runner does: the engine writes the scan's name, as it was given, in the ALTO.
    place(&scratch.path().join("input.img"))?;
    let mut cmd = Command::new(call.program);
    cmd.args(["input.img", "page", "-l", call.model])
        .args(["--psm", &call.psm.to_string()])
        .args(["--dpi", &call.dpi.to_string()])
        .args(call.parameters.iter().flat_map(|p| ["-c", p.as_str()]))
        .args(["txt", "alto"])
        .env("OMP_THREAD_LIMIT", "1")
        .current_dir(scratch.path())
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .kill_on_drop(true);
    if let Some(tessdata) = call.tessdata {
        cmd.env("TESSDATA_PREFIX", tessdata);
    }
    let clock = PageClock::new(
        worker::read_timeout(call.timeout_secs),
        worker::read_wall_limit(),
    );
    let mut child = cmd.spawn().context("starting tesseract")?;
    let pid = child.id();
    #[cfg(target_os = "linux")]
    if let Some(pid) = pid {
        // As the engine's own runner does (#2732): when memory runs out, the kernel should kill
        // the engine and not this worker.
        let _ = std::fs::write(format!("/proc/{pid}/oom_score_adj"), "1000");
    }
    let mut stderr = child.stderr.take().context("tesseract has no stderr")?;
    let mut said = vec![];
    let ended = {
        let read = clock.within(async {
            tokio::try_join!(
                wait(&mut child, &mut measured.cpu_seconds),
                stderr.read_to_end(&mut said)
            )
        });
        tokio::pin!(read);
        let mut sample = tokio::time::interval(SAMPLE);
        sample.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);
        loop {
            tokio::select! {
                ended = &mut read => break ended,
                _ = sample.tick() => {
                    measured.peak_rss_kib = measured.peak_rss_kib.max(pid.and_then(engine_peak_kib));
                    running(clock.running())?;
                }
            }
        }
    };
    measured.seconds = Some(clock.running().as_secs_f64()).filter(|s| *s > 0.0);
    let (status, _) = match ended {
        Ok(ended) => ended.context("waiting for tesseract")?,
        Err(over) => {
            measured.paused_too_long = matches!(over, Over::Wall(_));
            // Its figures can be read once it has ended.
            let _ = child.start_kill();
            let killed = wait(&mut child, &mut measured.cpu_seconds);
            let _ = tokio::time::timeout(KILLED, killed).await;
            return Err(ReadFailed::error(
                "timeout",
                "engine_timeout",
                over.to_string(),
            ));
        }
    };
    if !status.success() {
        let said = String::from_utf8_lossy(&said);
        return Err(anyhow::Error::new(Exited {
            status,
            stderr: engine::tail(&said, engine::FAILURE_TAIL_CHARS),
        }));
    }
    let output = |file: &str, max| {
        read(&scratch.path().join(file), max).map_err(|e| {
            // A file that is there and can't be read is this computer's fault, not the model's.
            match e.downcast_ref::<std::io::Error>() {
                Some(io) if io.kind() != std::io::ErrorKind::NotFound => {
                    e.context(format!("reading the engine's {file}"))
                }
                _ => BadOutput(format!("{file}: {e:#}")).into(),
            }
        })
    };
    let text = output("page.txt", MAX_TEXT)?;
    if std::str::from_utf8(&text).is_err() {
        return Err(BadOutput("the text is not UTF-8".into()).into());
    }
    let layout = output("page.xml", MAX_ALTO)?;
    usnm_alto::check(&layout, &usnm_alto::Limits::default())
        .map_err(|e| BadOutput(format!("the ALTO is not valid: {e:#}")))?;
    let extra = call
        .extra
        .iter()
        .map(|suffix| output(&format!("page.{suffix}"), MAX_ALTO))
        .collect::<anyhow::Result<_>>()?;
    Ok(Output {
        text,
        layout,
        extra,
    })
}

/// Waits until the engine has ended, and notes the processor time it used.
async fn wait(
    child: &mut Child,
    cpu_seconds: &mut Option<f64>,
) -> std::io::Result<std::process::ExitStatus> {
    #[cfg(target_os = "linux")]
    {
        *cpu_seconds = cpu_at_end(child).await;
    }
    #[cfg(not(target_os = "linux"))]
    let _ = cpu_seconds;
    child.wait().await
}

/// Waits until the engine has ended, and returns the processor time it used, none when that can't
/// be known.
///
/// Waiting for a process the usual way also discards its figures, and getting them in the same call
/// (`wait4`) is unsafe. So this leaves the ended process to be waited for, and reads what the
/// kernel still keeps of it. Those are the same figures, in hundredths of a second, and of no other
/// process.
#[cfg(target_os = "linux")]
async fn cpu_at_end(child: &Child) -> Option<f64> {
    use rustix::process::{waitid, Pid, WaitId, WaitIdOptions};
    use tokio::signal::unix::{signal, SignalKind};
    let pid = Pid::from_raw(i32::try_from(child.id()?).ok()?)?;
    // From before the first look, so that an end between two looks is not missed.
    let mut ended = signal(SignalKind::child()).ok()?;
    let look = WaitIdOptions::EXITED | WaitIdOptions::NOHANG | WaitIdOptions::NOWAIT;
    while waitid(WaitId::Pid(pid), look).ok()?.is_none() {
        ended.recv().await?;
    }
    let stat = std::fs::read_to_string(format!("/proc/{}/stat", pid.as_raw_nonzero())).ok()?;
    Some(cpu_ticks(&stat)? as f64 / rustix::param::clock_ticks_per_second() as f64)
}

/// The user and system time in a `/proc/<pid>/stat`, none when it is too short to show.
#[cfg(target_os = "linux")]
fn cpu_ticks(stat: &str) -> Option<u64> {
    // The program's name is in brackets and can hold spaces and brackets.
    let (_, fields) = stat.rsplit_once(')')?;
    let mut times = fields.split_whitespace().skip(11).map(str::parse::<u64>);
    let (user, system) = (times.next()?.ok()?, times.next()?.ok()?);
    Some(user + system).filter(|ticks| *ticks > 0)
}

/// The most memory the engine has used so far. For a moment after its start, a new process still
/// shows this worker's program and memory, and that is not the engine's peak.
fn engine_peak_kib(pid: u32) -> Option<u64> {
    let program = |of: &str| std::fs::read_link(format!("/proc/{of}/exe")).ok();
    if program(&pid.to_string())? == program("self")? {
        return None;
    }
    crate::assess::work::vm_hwm_kib(pid).filter(|k| *k > 0)
}

/// How the engine or the model failed: the class, the exit status, the signal and the detail.
pub(super) type Failure = (FailureClass, Option<i32>, Option<i32>, Option<String>);

/// What is recorded of a failed reading. None for an error that is not the engine's or the
/// model's, such as a full disk: it fails the unit.
pub(super) fn failed(error: &anyhow::Error) -> Option<Failure> {
    if let Some(f) = EngineFailure::from_error(error) {
        let class = match f.class.as_str() {
            "exit" => FailureClass::Exit,
            "signal" => FailureClass::Signal,
            "timeout" => FailureClass::Timeout,
            "memory" => FailureClass::Memory,
            _ => return None,
        };
        return Some((class, f.exit_status, f.signal, f.stderr_tail));
    }
    error.downcast_ref::<BadOutput>()?;
    let detail = one_line(&error.to_string());
    Some((FailureClass::Output, None, None, Some(detail)))
}

/// `said` as a failure's detail may be: short and without control characters.
pub(super) fn one_line(said: &str) -> String {
    said.chars()
        .map(|c| if c.is_control() { ' ' } else { c })
        .take(usnm_ocr_contract::trial::MAX_DETAIL_CHARS)
        .collect()
}

#[cfg(all(test, unix))]
pub(super) mod tests {
    use super::*;
    use std::os::unix::fs::PermissionsExt as _;
    use usnm_ocr_contract::trial::{Engine, Scan, KIND, MAX_MODELS};
    use usnm_ocr_worker::engine::Engine as _;

    pub(crate) const ALTO: &str = r#"<?xml version="1.0" encoding="UTF-8"?>
<alto xmlns="http://www.loc.gov/standards/alto/ns-v3#"><Description><MeasurementUnit>pixel</MeasurementUnit><sourceImageInformation><fileName>page</fileName></sourceImageInformation></Description><Layout><Page ID="P1" WIDTH="100" HEIGHT="100" PHYSICAL_IMG_NR="1"><PrintSpace HPOS="0" VPOS="0" WIDTH="100" HEIGHT="100"></PrintSpace></Page></Layout></alto>"#;
    const BASE: &str = "registry.example/tesseract@sha256:";

    /// A slot with a scan, two models and a `tesseract` that logs its tessdata and arguments and
    /// then does `$on_<model>`. Its text is the model's name and the end of the scan.
    struct Slot {
        dir: tempfile::TempDir,
        bin: tempfile::TempDir,
        job: Job,
    }

    impl Slot {
        fn new(on_eng: &str, on_first: &str, on_second: &str) -> Self {
            let (dir, bin) = (tempfile::tempdir().unwrap(), tempfile::tempdir().unwrap());
            std::fs::write(bin.path().join("alto"), ALTO).unwrap();
            let program = bin.path().join("tesseract");
            usnm_test_support::write_executable(
                &program,
                format!(
                    "#!/bin/sh\n\
                     case \"$1\" in\n\
                     --version) echo 'tesseract 5.5.0'; exit ;;\n\
                     --list-langs) printf 'List of available languages (1):\\neng\\n'; exit ;;\n\
                     esac\n\
                     bin='{bin}'\n\
                     echo \"${{TESSDATA_PREFIX-unset}} $OMP_THREAD_LIMIT $*\" >> \"$bin/log\"\n\
                     case $4 in eng) {on_eng} ;; first) {on_first} ;; second) {on_second} ;; esac\n\
                     printf '%s read%s\\n' \"$4\" \"$(tail -c 7 \"$1\")\" > \"$2.txt\"\n\
                     [ -e \"$2.xml\" ] || cat \"$bin/alto\" > \"$2.xml\"\n",
                    bin = bin.path().display()
                ),
            )
            .unwrap();
            let scan = b"\xff\xd8 a scan";
            std::fs::write(dir.path().join("page"), scan).unwrap();
            let models = ["first", "second"]
                .iter()
                .enumerate()
                .map(|(n, name)| {
                    let bytes = format!("model {name}");
                    std::fs::write(dir.path().join(Model::input(n)), &bytes).unwrap();
                    Model {
                        name: (*name).into(),
                        sha256: sha256(bytes.as_bytes()),
                        bytes: bytes.len() as u64,
                    }
                })
                .collect();
            let job = Job {
                v: VERSION,
                kind: KIND.into(),
                campaign: "test".into(),
                instance: "0".repeat(64),
                doc_id: "sn00000001_1900-01-01_ed-1_seq-1".into(),
                scan: Scan {
                    sha256: sha256(scan),
                    bytes: scan.len() as u64,
                },
                engine: Engine {
                    image: format!("sha256:{}", "a".repeat(64)),
                    bases: ["b", "c"].map(|d| format!("{BASE}{}", d.repeat(64))).into(),
                    version: "5.5.0".into(),
                    psm: 3,
                    dpi: 300,
                    timeout_secs: 10,
                },
                control: Control {
                    name: "eng".into(),
                    sha256: locked_sum(engine::MODELS_LOCK, "eng").unwrap().into(),
                },
                models,
            };
            Self { dir, bin, job }
        }

        fn work(&self) -> &Path {
            self.dir.path()
        }

        fn bench(&self, memory: Memory) -> Bench {
            Bench {
                base: self.job.engine.bases[1].clone(),
                program: self.bin.path().join("tesseract"),
                memory,
                check_installed: |_| Ok(()),
                prepare: prepare::prepare,
                measure: prepare::measure,
            }
        }

        async fn run(&self) -> anyhow::Result<()> {
            self.job.validate()?;
            let bench = self.bench(Memory::unreadable(self.work()));
            unit(self.work(), &self.job, &bench).await
        }

        fn result(&self) -> TrialResult {
            let file = |name: &str| std::fs::read(self.work().join(name)).unwrap();
            let result: TrialResult = serde_json::from_slice(&file(RESULT_FILE)).unwrap();
            result
                .check(&self.job, &file(TEXTS_FILE), &file(LAYOUTS_FILE))
                .unwrap();
            result
        }

        fn log(&self) -> Vec<String> {
            std::fs::read_to_string(self.bin.path().join("log"))
                .unwrap_or_default()
                .lines()
                .map(str::to_owned)
                .collect()
        }

        fn has_tessdata(&self) -> bool {
            self.work().join(TESSDATA).exists()
        }

        fn has_result(&self) -> bool {
            [RESULT_FILE, TEXTS_FILE, LAYOUTS_FILE]
                .iter()
                .any(|n| self.work().join(n).exists())
        }
    }

    #[tokio::test]
    async fn the_control_is_read_first_and_each_model_from_the_units_own_tessdata() {
        let slot = Slot::new(":", ":", "cp -r \"$TESSDATA_PREFIX\" \"$bin/seen\"");
        // Left by a run that BOINC stopped.
        std::fs::write(slot.work().join(RESULT_FILE), "{}").unwrap();
        std::fs::create_dir(slot.work().join(TESSDATA)).unwrap();
        std::fs::write(slot.work().join(TESSDATA).join("old.traineddata"), "").unwrap();
        // The client writes this file into every slot.
        std::fs::write(
            slot.work().join("init_data.xml"),
            "<app_init_data>\n<hostid>4217</hostid>\n</app_init_data>\n",
        )
        .unwrap();
        slot.run().await.unwrap();

        // The control inherits the image's tessdata, which here is the test's environment.
        let inherited = std::env::var("TESSDATA_PREFIX").unwrap_or_else(|_| "unset".into());
        let sent = slot.work().join(TESSDATA);
        let line = |tessdata: &str, name: &str| {
            format!("{tessdata} 1 input.img page -l {name} --psm 3 --dpi 300 txt alto")
        };
        assert_eq!(
            slot.log(),
            [
                line(&inherited, "eng"),
                line(sent.to_str().unwrap(), "first"),
                line(sent.to_str().unwrap(), "second"),
            ]
        );
        assert!(!slot.has_tessdata());
        let seen = slot.bin.path().join("seen");
        let mut laid_out: Vec<_> = std::fs::read_dir(&seen)
            .unwrap()
            .map(|e| e.unwrap().file_name().into_string().unwrap())
            .collect();
        laid_out.sort();
        assert_eq!(
            laid_out,
            ["configs", "first.traineddata", "second.traineddata"]
        );
        assert_eq!(
            std::fs::read(seen.join("second.traineddata")).unwrap(),
            b"model second"
        );
        for (name, text) in worker::CONFIGS {
            let config = std::fs::read_to_string(seen.join("configs").join(name)).unwrap();
            assert_eq!(config, text);
        }

        let result = slot.result();
        assert_eq!(result.engine_version, "5.5.0");
        assert_eq!(result.engine_base, slot.job.engine.bases[1]);
        assert_eq!(result.host_id, Some(4217));
        let texts = std::fs::read(slot.work().join(TEXTS_FILE)).unwrap();
        for (r, name) in result.readings.iter().zip(["eng", "first", "second"]) {
            let Outcome::Ok { text, .. } = &r.outcome else {
                panic!("{r:?}");
            };
            assert_eq!(
                text.of(&texts).unwrap(),
                format!("{name} read a scan\n").as_bytes()
            );
            assert!(r.seconds.is_some_and(|s| s > 0.0), "{r:?}");
        }
        for name in [RESULT_FILE, TEXTS_FILE, LAYOUTS_FILE, FRACTION_FILE] {
            let mode = std::fs::metadata(slot.work().join(name)).unwrap();
            assert_eq!(mode.permissions().mode() & 0o777, 0o644, "{name}");
        }
        let done = std::fs::read_to_string(slot.work().join(FRACTION_FILE)).unwrap();
        assert_eq!(done, "1.0\n");
    }

    /// The client isn't this container's user. It has to empty the slot, also after a run that was
    /// killed with the models still in it.
    #[tokio::test]
    async fn any_user_may_remove_the_models_while_a_page_is_read() {
        let slot = Slot::new(":", "cp -Rp \"$TESSDATA_PREFIX\" \"$bin/modes\"", ":");
        slot.run().await.unwrap();
        let copy = slot.bin.path().join("modes");
        for dir in [&copy, &copy.join("configs")] {
            let mode = std::fs::metadata(dir).unwrap().permissions().mode();
            assert_eq!(mode & 0o777, 0o777, "{dir:?}");
        }
    }

    #[tokio::test]
    async fn the_control_is_read_with_productions_own_command() {
        let slot = Slot::new(":", ":", ":");
        slot.run().await.unwrap();
        let program = slot.bin.path().join("tesseract");
        let production = worker::tesseract_at(&production_engine(&slot.job).unwrap(), program)
            .await
            .unwrap();
        let scratch = tempfile::tempdir().unwrap();
        let read = production
            .ocr(&slot.work().join("page"), "eng", scratch.path())
            .await
            .unwrap();
        let log = slot.log();
        assert_eq!(log.len(), 4);
        assert_eq!(log[0], log[3]);
        assert_eq!(read.text, "eng read a scan\n");
    }

    #[tokio::test]
    async fn a_failed_control_fails_the_unit() {
        let slot = Slot::new("seq 1000 >&2; echo broken >&2; exit 3", ":", ":");
        let error = slot.run().await.unwrap_err();
        let says = format!("{error:#}");
        assert!(says.contains("the control reading failed"), "{says}");
        // Only the end of what the engine wrote.
        assert!(says.ends_with("broken\n") && says.len() < 600, "{says}");
        // The worker's last stderr line still says how the engine ended.
        let failure = EngineFailure::from_error(&error).unwrap();
        assert_eq!(failure.exit_status, Some(3));
        assert_eq!(slot.log().len(), 1);
        assert!(!slot.has_result());
        assert!(!slot.has_tessdata());
    }

    #[tokio::test]
    async fn a_failed_model_is_recorded_and_the_next_one_still_reads() {
        for (first, class, code, signal) in [
            (
                "echo 'bad model' >&2; exit 3",
                FailureClass::Exit,
                Some(3),
                None,
            ),
            ("kill -11 $$", FailureClass::Signal, None, Some(11)),
            ("exit 0", FailureClass::Output, None, None),
            (
                "echo 'not alto' > \"$2.xml\"",
                FailureClass::Output,
                None,
                None,
            ),
        ] {
            let slot = Slot::new(":", first, ":");
            slot.run().await.unwrap();
            let result = slot.result();
            let Outcome::Failed {
                class: got,
                code: got_code,
                signal: got_signal,
                detail,
            } = &result.readings[1].outcome
            else {
                panic!("{first}: {result:?}");
            };
            assert_eq!(
                (*got, *got_code, *got_signal),
                (class, code, signal),
                "{first}"
            );
            assert_eq!(detail.is_none(), class == FailureClass::Signal, "{first}");
            assert!(matches!(result.readings[2].outcome, Outcome::Ok { .. }));
            assert_eq!(slot.log().len(), 3, "{first}");
        }
    }

    /// A file in the place of the output's directory makes reading fail as a failing disk would,
    /// also for root.
    #[tokio::test]
    async fn an_output_that_the_computer_can_not_read_fails_the_unit() {
        let slot = Slot::new(":", "d=$PWD; rm -r \"$d\"; : > \"$d\"; exit 0", ":");
        let error = format!("{:#}", slot.run().await.unwrap_err());
        assert!(error.contains("reading the engine's page.txt"), "{error}");
        assert!(!slot.has_result());
        assert!(!slot.has_tessdata());
    }

    #[tokio::test]
    async fn an_input_or_engine_that_is_not_the_jobs_is_refused() {
        type Change = fn(&mut Slot);
        let cases: [(&str, Change); 6] = [
            ("input scan checksum mismatch", |s| {
                std::fs::write(s.work().join("page"), b"\xff\xd8 a scam").unwrap();
            }),
            ("checksum mismatch of model second", |s| {
                std::fs::write(s.work().join("model_1"), b"model sekond").unwrap();
            }),
            ("another Tesseract image", |s| {
                s.job.engine.bases = vec![format!("{BASE}{}", "0".repeat(64))];
            }),
            ("engine version differs", |s| {
                s.job.engine.version = "5.4.0".into();
            }),
            ("the control is not this image's eng", |s| {
                s.job.control.sha256 = "0".repeat(64);
            }),
            ("cut short", |s| {
                // A 'jp2c' box that declares 256 bytes and holds 4.
                let cut = b"\x00\x00\x00\x0cjP  \r\n\x87\n\x00\x00\x01\x00jp2c\xff\x4f\xff\x51";
                std::fs::write(s.work().join("page"), cut).unwrap();
                s.job.scan.sha256 = sha256(cut);
                s.job.scan.bytes = cut.len() as u64;
            }),
        ];
        for (says, change) in cases {
            let mut slot = Slot::new(":", ":", ":");
            let mut bench = slot.bench(Memory::unreadable(slot.work()));
            change(&mut slot);
            bench.base = format!("{BASE}{}", "b".repeat(64));
            slot.job.validate().unwrap();
            let error = unit(slot.work(), &slot.job, &bench).await.unwrap_err();
            let error = format!("{error:#}");
            assert!(error.contains(says), "{says}: {error}");
            assert!(slot.log().is_empty(), "{says}");
            assert!(!slot.has_result(), "{says}");
            assert!(!slot.has_tessdata(), "{says}");
        }
    }

    /// The clock jumps by far more than the page's limit while the engine runs, as it does when
    /// the client pauses the container.
    #[tokio::test]
    async fn a_paused_computer_does_not_time_a_reading_out() {
        let slot = Slot::new("sleep 2", ":", ":");
        let (done, ()) = tokio::join!(slot.run(), async {
            while slot.log().is_empty() {
                tokio::time::sleep(Duration::from_millis(20)).await;
            }
            tokio::time::pause();
            tokio::time::advance(Duration::from_secs(30 * 60)).await;
            tokio::time::resume();
        });
        done.unwrap();
        let seconds = slot.result().readings[0].seconds.unwrap();
        assert!(seconds < 30.0, "{seconds}");
    }

    #[tokio::test]
    async fn a_reading_over_its_limit_is_recorded_as_a_timeout() {
        let mut slot = Slot::new(":", "while :; do :; done", ":");
        slot.job.engine.timeout_secs = 1;
        slot.run().await.unwrap();
        let reading = &slot.result().readings[1];
        assert!(matches!(
            reading.outcome,
            Outcome::Failed {
                class: FailureClass::Timeout,
                ..
            }
        ));
        assert!(reading.seconds.is_some_and(|s| s >= 1.0), "{reading:?}");
        // The fake engine is far smaller than this process.
        #[cfg(target_os = "linux")]
        assert!(
            reading.peak_rss_kib.unwrap()
                < crate::assess::work::vm_hwm_kib(std::process::id()).unwrap(),
            "{reading:?}"
        );
        // What it used until it was stopped, which on a busy computer can be less than the limit.
        #[cfg(target_os = "linux")]
        assert!(reading.cpu_seconds.is_some_and(|s| s > 0.0), "{reading:?}");
    }

    /// Each reading has the processor time of its own engine: not the time that passed, not what
    /// the reading before it used, and not what this process did meanwhile.
    #[cfg(target_os = "linux")]
    #[tokio::test]
    async fn each_reading_has_its_own_engines_processor_time() {
        // Runs in the shell itself until the kernel has counted this many ticks for it.
        let burn = |ticks: u32| {
            format!(
                "used() {{ [ $((${{14}} + ${{15}})) -ge {ticks} ]; }}; \
                 until read -r s < /proc/$$/stat && used $s; do \
                 i=0; while [ $i -lt 500 ]; do i=$((i+1)); done; done"
            )
        };
        let mut slot = Slot::new(&burn(60), "sleep 1", &burn(25));
        slot.job.engine.timeout_secs = 300;
        slot.run().await.unwrap();
        let readings = slot.result().readings;
        let tick = 1.0 / rustix::param::clock_ticks_per_second() as f64;
        for (reading, ticks) in [(&readings[0], 60.0), (&readings[2], 25.0)] {
            let cpu = reading.cpu_seconds.unwrap();
            assert!(
                cpu >= ticks * tick && cpu < (ticks + 15.0) * tick,
                "{ticks}: {reading:?}"
            );
        }
        // A wait is not processor time, and too little of that to show is not written as 0.
        let waited = &readings[1];
        assert!(waited.seconds.unwrap() >= 1.0, "{waited:?}");
        assert!(
            waited
                .cpu_seconds
                .is_none_or(|s| s > 0.0 && s < 15.0 * tick),
            "{waited:?}"
        );
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn processor_time_that_is_not_known_is_none() {
        let stat = |name: &str, user: &str, system: &str| {
            format!("12 ({name}) Z 1 2 3 4 5 6 7 8 9 10 {user} {system} 99 98 20 0")
        };
        assert_eq!(cpu_ticks(&stat("tesseract", "70", "5")), Some(75));
        assert_eq!(cpu_ticks(&stat("a) S 1 (b", "70", "5")), Some(75));
        assert_eq!(cpu_ticks(&stat("tesseract", "0", "0")), None);
        assert_eq!(cpu_ticks(&stat("tesseract", "-", "5")), None);
        assert_eq!(cpu_ticks("12 (tesseract) Z 1 2 3"), None);
        assert_eq!(cpu_ticks(""), None);
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn the_workers_own_memory_is_not_taken_for_the_engines() {
        let own = std::process::id();
        assert!(crate::assess::work::vm_hwm_kib(own).is_some());
        assert_eq!(engine_peak_kib(own), None);
    }

    /// A model the VM has no memory for: the client retries the unit, and only the last kill
    /// makes it a recorded outcome.
    #[tokio::test]
    async fn a_reading_killed_for_memory_defers_the_unit_first() {
        let figures = tempfile::tempdir().unwrap();
        let events = figures.path().join("v2/memory.events");
        let kill = format!(
            "n=$(wc -l < \"$bin/log\"); printf 'low 0\\nhigh 0\\nmax 0\\noom 0\\noom_kill %s\\n' $n > '{}'; kill -9 $$",
            events.display()
        );
        let slot = Slot::new(":", &kill, ":");
        let memory = || crate::memgate::tests::vm_with(slot.work(), figures.path(), 8000);
        for run in 1..=2 {
            let bench = slot.bench(memory());
            unit(slot.work(), &slot.job, &bench).await.unwrap();
            assert!(!slot.has_result(), "run {run}");
            assert!(!slot.has_tessdata(), "run {run}");
            let exit = slot.work().join(crate::memgate::TEMPORARY_EXIT_FILE);
            std::fs::remove_file(exit).unwrap();
        }
        let bench = slot.bench(memory());
        unit(slot.work(), &slot.job, &bench).await.unwrap();
        let result = slot.result();
        assert!(
            matches!(
                result.readings[1].outcome,
                Outcome::Failed {
                    class: FailureClass::Memory,
                    ..
                }
            ),
            "{result:?}"
        );
        assert!(matches!(result.readings[2].outcome, Outcome::Ok { .. }));
    }

    #[test]
    fn the_slot_reads_only_a_valid_job() {
        let slot = Slot::new(":", ":", ":");
        let write = |job: &Job| {
            let bytes = serde_json::to_vec(job).unwrap();
            std::fs::write(slot.work().join(JOB_FILE), bytes).unwrap();
        };
        write(&slot.job);
        assert_eq!(read_job(slot.work()).unwrap(), slot.job);
        let mut many = slot.job.clone();
        many.models = vec![many.models[0].clone(); MAX_MODELS + 1];
        write(&many);
        assert!(read_job(slot.work()).is_err());
    }
}
