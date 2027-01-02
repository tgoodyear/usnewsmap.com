//! Hand staged units to stock `create_work`, two results per unit, with the
//! assessment's write-ahead markers (`submitting`, then `submitted`).
use super::{units, APP, JOB_FILE, MODEL_DIR, PAGE_FILE};
use crate::{atomic, read};
use anyhow::{ensure, Context};
use sha2::Digest as _;
use std::collections::BTreeMap;
use std::io::{Read as _, Write as _};
use std::path::{Path, PathBuf};
use tokio::process::Command;
use usnm_ocr_contract::{
    quality::{MAX_BUNDLE_SCAN, MAX_SCAN},
    qwen::{Job, MAX_JOB_JSON},
};

const EMBEDDED_WEIGHTS_LOCK: &str = include_str!("../../../../boinc/apps/qwen/weights.lock");

/// Execution target and input template routing for `usnm_qwen` workunits.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, clap::ValueEnum)]
pub enum Target {
    /// 2B CPU Docker/Podman container (`templates/usnm_qwen_in`, model baked into image).
    #[default]
    #[value(name = "container")]
    Container,
    /// Model-specific 8B GPU container; never sent to a CPU/2B app version.
    #[value(name = "container-8b")]
    Container8b,
    /// Native 8B GPU worker (`templates/usnm_qwen_8b_in`, stages sticky 8B GGUF + mmproj).
    #[value(name = "native-8b", alias = "native8b")]
    Native8b,
    /// The native 8B worker for a root staged with `--crop-res full` (#968 A/B, #2168): the
    /// same template and model, as batch 9, which every 8B class but `nvidia_vulkan_6gb_8b`
    /// takes. A capped full-resolution crop needs the full offload's memory, so a 6 GB card
    /// stays on half-resolution (batch 8) work.
    #[value(name = "native-8b-full")]
    Native8bFull,
    /// Native 2B GPU/CPU worker (`templates/usnm_qwen_2b_in`, stages sticky 2B GGUF + mmproj).
    #[value(name = "native-2b", alias = "native2b")]
    Native2b,
    /// Native Xiaomi-OCR-0 GPU/CPU worker (`templates/usnm_qwen_x08_in`, stages sticky
    /// Xiaomi-OCR-0 GGUF + mmproj) for jobs pinned to it at request version 5 (#1776).
    #[value(name = "native-xiaomi")]
    NativeXiaomi,
    /// The same worker and template for Xiaomi-OCR-0 page mode (#1998): regions of a page,
    /// sent to the `_x08p` plan classes as batch 109, so a page-mode unit never reaches an
    /// `_x08` host that does not read it, nor a region read an `_x08p` one.
    #[value(name = "native-xiaomi-page")]
    NativeXiaomiPage,
    /// The native Xiaomi-OCR-0 worker on the CPU (#1776): the same crop jobs and model
    /// files as [`Self::NativeXiaomi`], with templates that leave its limits to `submit`, sent to `mt_x08` alone as batch 110. A CPU and a
    /// GPU host never read copies of one unit, and the results are kept by batch, so CPU
    /// readings stay apart from GPU ones. A workunit is named by its job, so one job goes out
    /// as one of the two targets: `create_work` refuses the name a second time.
    #[value(name = "native-xiaomi-cpu")]
    NativeXiaomiCpu,
}

/// `workunit.batch` of capped full-resolution 8B units (#2168): the 8B classes take it, all
/// but [`SIX_GB_8B_PLAN`].
pub const FULL_RES_8B_BATCH: i32 = 9;
/// The partial-offload 8B class for 6 GB cards: half-resolution (batch 8) work only.
pub const SIX_GB_8B_PLAN: &str = "nvidia_vulkan_6gb_8b";
/// `workunit.batch` of Xiaomi-OCR-0 units for GPUs: only the four `_x08` GPU classes take it.
pub const XIAOMI_BATCH: i32 = 108;
/// `workunit.batch` of Xiaomi-OCR-0 page-mode units: only the `_x08p` plan classes take it.
pub const XIAOMI_PAGE_BATCH: i32 = 109;
/// `workunit.batch` of Xiaomi-OCR-0 units for CPUs: only [`XIAOMI_CPU_PLAN`] takes it.
pub const XIAOMI_CPU_BATCH: i32 = 110;
/// The native CPU class for Xiaomi-OCR-0 units.
pub const XIAOMI_CPU_PLAN: &str = "mt_x08";

impl Target {
    /// The target's benchmark input template (the target's `wu_template` plus the
    /// source `NOTICE.txt` as the last input): its project-relative path and the
    /// bytes `submit` installs there. The native ones keep the sticky model
    /// inputs of their plain template, so a benchmark unit stages the same files.
    /// The GPU ones leave out the plain template's estimate and bound, which
    /// `limits` passes to `create_work` for the crops in the unit.
    pub fn benchmark_template(self) -> (&'static str, &'static [u8]) {
        match self {
            Self::Container | Self::Container8b => (
                "templates/usnm_qwen_benchmark_in",
                include_bytes!("../../../../boinc/apps/usnm_qwen_benchmark_in"),
            ),
            Self::Native8b | Self::Native8bFull => (
                "templates/usnm_qwen_8b_benchmark_in",
                include_bytes!("../../../../boinc/apps/usnm_qwen_8b_benchmark_in"),
            ),
            Self::Native2b => (
                "templates/usnm_qwen_2b_benchmark_in",
                include_bytes!("../../../../boinc/apps/usnm_qwen_2b_benchmark_in"),
            ),
            Self::NativeXiaomi | Self::NativeXiaomiPage => (
                "templates/usnm_qwen_x08_benchmark_in",
                include_bytes!("../../../../boinc/apps/usnm_qwen_x08_benchmark_in"),
            ),
            Self::NativeXiaomiCpu => (
                "templates/usnm_qwen_x08_cpu_benchmark_in",
                include_bytes!("../../../../boinc/apps/usnm_qwen_x08_cpu_benchmark_in"),
            ),
        }
    }

    pub fn wu_template(self) -> &'static str {
        match self {
            Self::Container | Self::Container8b => "templates/usnm_qwen_in",
            Self::Native8b | Self::Native8bFull => "templates/usnm_qwen_8b_in",
            Self::Native2b => "templates/usnm_qwen_2b_in",
            Self::NativeXiaomi | Self::NativeXiaomiPage => "templates/usnm_qwen_x08_in",
            // `create_work` reads the template after its options, so a limit named in both is
            // the template's. This one names none: a CPU unit's limits are `Target::limits`.
            Self::NativeXiaomiCpu => "templates/usnm_qwen_x08_cpu_in",
        }
    }

    /// Whether `job` may be sent as this target's units: a Xiaomi-OCR-0 job
    /// only as one of the Xiaomi targets, which take nothing else, and a job
    /// pinned to a Qwen model only by a target that carries that model.
    pub fn check_job(self, job: &Job) -> anyhow::Result<()> {
        use usnm_ocr_contract::qwen::is_xiaomi_model;
        let pin = job.model.as_deref();
        let ok = match self {
            // The two batches isolate two job formats: a page-mode job only as the page
            // target (`_x08p` clients), and a crop job never as it.
            Self::NativeXiaomi | Self::NativeXiaomiCpu => {
                pin == Some(super::XIAOMI_MODEL) && job.page_mode.is_none()
            }
            Self::NativeXiaomiPage => pin == Some(super::XIAOMI_MODEL) && job.page_mode.is_some(),
            _ if pin.is_some_and(is_xiaomi_model) => false,
            // The container worker encodes request version 1 only and refuses any other
            // (`work::prepare`); a unit sent with one would only come back failed.
            Self::Container | Self::Container8b
                if job.prompt_version != usnm_ocr_contract::qwen::PROMPT_VERSION =>
            {
                false
            }
            Self::Container | Self::Native2b => pin.is_none_or(|p| p == "qwen3-vl-2b-q8"),
            Self::Container8b | Self::Native8b | Self::Native8bFull => {
                pin.is_none_or(|p| p == "qwen3-vl-8b-q4km")
            }
        };
        ensure!(
            ok,
            "{}: a job pinned to {pin:?} at request version {} is not for the {self:?} target",
            job.doc_id,
            job.prompt_version
        );
        // A native worker reads with the model its plan class carries, out of the job's engine:
        // an unpinned job whose engine lacks the target's model would only fail there.
        if let Some(name) = self
            .qwen_model()
            .filter(|_| !matches!(self, Self::Container | Self::Container8b))
        {
            ensure!(
                job.engine.models.iter().any(|m| m.name == name),
                "{}: the job's engine has no {name} model for the {self:?} target",
                job.doc_id
            );
        }
        Ok(())
    }

    /// The Qwen model a target reads with, by the name an engine lists it under.
    fn qwen_model(self) -> Option<&'static str> {
        match self {
            Self::Container | Self::Native2b => Some("qwen3-vl-2b-q8"),
            Self::Container8b | Self::Native8b | Self::Native8bFull => Some("qwen3-vl-8b-q4km"),
            Self::NativeXiaomi | Self::NativeXiaomiPage | Self::NativeXiaomiCpu => None,
        }
    }

    /// BOINC `workunit.batch` identifier passed via `create_work --batch` so
    /// `sched/plan_class_spec.cpp` (`wu_is_infeasible_for_plan_class`) binds each
    /// Qwen target exclusively to compatible app-version plan classes:
    /// - `12` (`Container`): `docker_mt_2b` (2B CPU)
    /// - `18` (`Container8b`): `docker_nvidia_cuda_8b` (8B GPU)
    /// - `2` (`Native2b`): native 2B/CPU plan classes (`mt`, `nvidia_cuda_2b`, `nvidia_vulkan_2b`)
    /// - `8` (`Native8b`): native 8B GPU plan classes (`apple_gpu_8b`, `nvidia_cuda_8b`,
    ///   `intel_vulkan_8b`, `nvidia_vulkan_8b`, `amd_vulkan_8b`)
    /// - `9` ([`FULL_RES_8B_BATCH`], `Native8bFull`): the same 8B classes but
    ///   `nvidia_vulkan_6gb_8b`, which keeps `max_batch` 8
    /// - `108` ([`XIAOMI_BATCH`], `NativeXiaomi`): the Xiaomi-OCR-0 GPU classes
    ///   (`apple_gpu_x08`, `nvidia_vulkan_x08`, `intel_vulkan_x08`, `amd_vulkan_x08`)
    /// - `109` ([`XIAOMI_PAGE_BATCH`], `NativeXiaomiPage`): the `_x08p` classes
    /// - `110` ([`XIAOMI_CPU_BATCH`], `NativeXiaomiCpu`): [`XIAOMI_CPU_PLAN`]
    pub fn batch(self) -> i32 {
        match self {
            Self::Container => 12,
            Self::Container8b => 18,
            Self::Native2b => 2,
            Self::Native8b => 8,
            Self::Native8bFull => FULL_RES_8B_BATCH,
            Self::NativeXiaomi => XIAOMI_BATCH,
            Self::NativeXiaomiPage => XIAOMI_PAGE_BATCH,
            Self::NativeXiaomiCpu => XIAOMI_CPU_BATCH,
        }
    }

    /// `workunit.priority` for this target's units, when not BOINC's default 0. The feeder
    /// serves `priority desc, workunitid`, so when it fills free shared-memory slots, waiting
    /// production Qwen units (0) go in before Xiaomi-OCR-0 units (-1). It preempts nothing
    /// already cached or sent (#1867).
    pub fn priority(self) -> Option<&'static str> {
        match self {
            Self::NativeXiaomi | Self::NativeXiaomiPage | Self::NativeXiaomiCpu => Some("-1"),
            _ => None,
        }
    }

    pub fn batch_str(self) -> &'static str {
        match self {
            Self::Container => "12",
            Self::Container8b => "18",
            Self::Native2b => "2",
            Self::Native8b => "8",
            Self::Native8bFull => "9",
            Self::NativeXiaomi => "108",
            Self::NativeXiaomiPage => "109",
            Self::NativeXiaomiCpu => "110",
        }
    }

    /// Returns whether `plan_class` is eligible to execute workunits created for `self`.
    pub fn is_plan_class_compatible(self, plan_class: &str) -> bool {
        match self {
            Self::Container => plan_class == "docker_mt_2b",
            Self::Container8b => plan_class == "docker_nvidia_cuda_8b",
            Self::Native8b => !plan_class.starts_with("docker") && plan_class.ends_with("_8b"),
            Self::Native8bFull => {
                !plan_class.starts_with("docker")
                    && plan_class.ends_with("_8b")
                    && plan_class != SIX_GB_8B_PLAN
            }
            Self::Native2b => {
                !plan_class.starts_with("docker")
                    && (plan_class == "mt" || plan_class.ends_with("_2b"))
            }
            Self::NativeXiaomi => {
                !plan_class.starts_with("docker")
                    && plan_class.ends_with("_x08")
                    && plan_class != XIAOMI_CPU_PLAN
            }
            Self::NativeXiaomiCpu => plan_class == XIAOMI_CPU_PLAN,
            Self::NativeXiaomiPage => {
                !plan_class.starts_with("docker") && plan_class.ends_with("_x08p")
            }
        }
    }

    pub fn model_files(self) -> &'static [&'static str] {
        match self {
            Self::Container | Self::Container8b => &[],
            Self::Native8b | Self::Native8bFull => &[
                "Qwen3VL-8B-Instruct-Q4_K_M.gguf",
                "mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf",
            ],
            Self::Native2b => &[
                "Qwen3-VL-2B-Instruct-Q8_0.gguf",
                "mmproj-Qwen3-VL-2B-Instruct-Q8_0.gguf",
            ],
            Self::NativeXiaomi | Self::NativeXiaomiPage | Self::NativeXiaomiCpu => {
                &[super::XIAOMI_FILE, super::XIAOMI_MMPROJ]
            }
        }
    }

    /// Conservative cold-cache admission, including transfer/extraction overlap,
    /// shared payload, slot workspace and reserve. Never discounts unproven caches.
    pub fn disk_bound(self) -> u64 {
        let policy: serde_json::Value =
            serde_json::from_str(include_str!("../../../../boinc/apps/qwen/disk-policy.json"))
                .expect("valid embedded Qwen disk policy");
        let (model, kind) = match self {
            Self::Container => ("2b", "container_cold_bytes"),
            Self::Container8b => ("8b", "container_cold_bytes"),
            Self::Native2b => ("2b", "native_cold_bytes"),
            Self::Native8b | Self::Native8bFull => ("8b", "native_cold_bytes"),
            Self::NativeXiaomi | Self::NativeXiaomiPage | Self::NativeXiaomiCpu => {
                ("x08", "native_cold_bytes")
            }
        };
        policy["models"][model][kind].as_u64().expect("disk bound")
    }
}

/// An 8B root's crop resolution picks its target (#2168): a `full` root goes only as
/// [`Target::Native8bFull`] (batch 9, never a 6 GB card), and that target takes nothing else.
pub fn check_target_res(target: Target, root: &Path) -> anyhow::Result<()> {
    let full = super::stage::root_crop_res(root)? == super::stage::CropRes::Full;
    match target {
        Target::Native8bFull => ensure!(
            full,
            "{}: native-8b-full is for roots staged with --crop-res full",
            root.display()
        ),
        Target::Native8b | Target::Container8b => ensure!(
            !full,
            "{}: a --crop-res full root's 8B units go as --target native-8b-full",
            root.display()
        ),
        _ => {}
    }
    Ok(())
}

#[derive(Debug, Clone)]
pub struct Options {
    pub root: PathBuf,
    pub project: PathBuf,
    pub max_units: usize,
    pub target: Target,
    pub model_dir: Option<PathBuf>,
    /// Whether the shared model files are read again here (see [`Models`]).
    pub models: Models,
    /// Submit although no class takes the work yet: its range is opened straight after.
    pub before_opening: bool,
    /// Whether a unit that app versions up to 1.23 refuse may be submitted (see
    /// [`needs_a_later_app`]).
    pub large_units: bool,
}

/// What a submission does about the shared model files in the download hierarchy.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub enum Models {
    /// Stage them, and hash a file that is already there against `weights.lock`: several GiB read
    /// every run.
    #[default]
    Verify,
    /// An earlier full check of this root recorded the files it hashed ([`CHECKED_FILE`]), and
    /// one that has not changed since is not hashed again. Any other is hashed here. A file that
    /// is missing or wrong is an error, never a copy: a submission that holds the bridge step lock
    /// must not spend minutes on it.
    Prechecked,
}

/// What in this unit app versions up to 1.23 refuse, if anything does: they took no more crops,
/// job bytes or time than the `STAGE_MAX_` limits, which one-page units are still staged to. The
/// regions of a page-mode job have a limit of their own, which those versions know.
fn needs_a_later_app(job: &Job, job_bytes: usize) -> Option<String> {
    use usnm_ocr_contract::qwen::{
        STAGE_MAX_BUNDLE_CROPS, STAGE_MAX_DEADLINE_SECS, STAGE_MAX_JOB_JSON,
    };
    let seconds = job.cpu_timeout_secs.max(job.gpu_timeout_secs);
    if job.page_mode.is_none() && job.crops.len() > STAGE_MAX_BUNDLE_CROPS {
        Some(format!("{} crops", job.crops.len()))
    } else if job_bytes > STAGE_MAX_JOB_JSON {
        Some(format!("{job_bytes} bytes of {JOB_FILE}"))
    } else if seconds > STAGE_MAX_DEADLINE_SECS {
        Some(format!("a time limit of {seconds} s"))
    } else {
        None
    }
}

#[derive(Debug, Default, serde::Serialize)]
pub struct Summary {
    pub submitted: usize,
    /// Units with a `submitting` marker and no `submitted` receipt: create_work may or may
    /// not have made their work, and they are never replayed blindly.
    pub uncertain: usize,
}

/// Twelve crops through an 8B model at Q4: a few hundred prefill tokens
/// and a few hundred output tokens each, about 1e13 operations. UNVERIFIED
/// until the probe measures it; each crop has the unit's deadline anyway.
pub const FPOPS_EST: &str = "1e13";
pub const FPOPS_BOUND: &str = "1e16";

/// A unit's estimate and bound: [`FPOPS_EST`] and [`FPOPS_BOUND`] per page,
/// so a bundle's runtime estimate and the client's work buffer scale with
/// the pages in it. A benchmark unit counts its crops: each was a page until
/// `benchmark-stage --crops-per-page` put several on one.
pub fn fpops(job: &Job) -> (String, String) {
    let pages = if job.input.source.starts_with("benchmark:") {
        job.crops.len().max(1)
    } else {
        job.pages.len().max(1)
    };
    if pages == 1 {
        return (FPOPS_EST.into(), FPOPS_BOUND.into());
    }
    (format!("{pages}e13"), format!("{pages}e16"))
}

/// Crops in a full benchmark unit before `benchmark-stage --crops-per-page`.
const BENCHMARK_UNIT_CROPS: u64 = 32;

/// A GPU benchmark unit's estimate and bound: `unit_est` and 1e16 for up to
/// [`BENCHMARK_UNIT_CROPS`] crops, and in proportion above that. BOINC's record of each
/// computer's speed is elapsed time over this estimate, so a unit of the usual size keeps
/// the estimate that record was made with.
fn gpu_benchmark_fpops(job: &Job, unit_est: u64) -> (String, String) {
    let crops = (job.crops.len() as u64).max(BENCHMARK_UNIT_CROPS);
    let scaled = |unit: u64| (unit / BENCHMARK_UNIT_CROPS * crops).to_string();
    (scaled(unit_est), scaled(10_000_000_000_000_000))
}

/// One crop through Xiaomi-OCR-0 on the CPU, in units of 1e11 operations. 32
/// page-size crops on 4 threads of a 3.3 GHz server core took 30 s each on average (18 s median,
/// 204 s at most), which is this many operations at the 4e9 a second and thread that BOINC's
/// benchmark gives such a core.
const XIAOMI_CPU_CROP_E11: usize = 4;

/// What the scheduler is told of a unit's size and time.
struct Limits {
    fpops_est: String,
    fpops_bound: String,
    memory_bound: &'static str,
    delay_bound: &'static str,
}

impl Target {
    /// The estimate of a benchmark unit of up to [`BENCHMARK_UNIT_CROPS`] crops on the
    /// native GPU targets.
    fn gpu_benchmark_est(self) -> Option<u64> {
        match self {
            Self::Native8b | Self::Native8bFull => Some(10_000_000_000_000),
            Self::Native2b | Self::NativeXiaomi | Self::NativeXiaomiPage => Some(5_000_000_000_000),
            Self::Container | Self::Container8b | Self::NativeXiaomiCpu => None,
        }
    }

    fn limits(self, job: &Job) -> Limits {
        // `create_work` lets a template's limits replace its options. The plain native GPU
        // templates name all of theirs; the benchmark ones leave these two to the options.
        let (fpops_est, fpops_bound) = match self.gpu_benchmark_est() {
            Some(est) if job.input.source.starts_with("benchmark:") => {
                gpu_benchmark_fpops(job, est)
            }
            _ => fpops(job),
        };
        match self {
            // A CPU unit's time follows its crops, and a page's crops vary; the bound stays a
            // page's. A home computer that is on for part of the day gets a week.
            Self::NativeXiaomiCpu => Limits {
                fpops_est: format!("{}e11", XIAOMI_CPU_CROP_E11 * job.crops.len().max(1)),
                fpops_bound,
                memory_bound: XIAOMI_CPU_MEMORY_BOUND,
                delay_bound: "604800",
            },
            _ => Limits {
                fpops_est,
                fpops_bound,
                memory_bound: MEMORY_BOUND,
                delay_bound: "259200",
            },
        }
    }
}

/// 6 GiB: the 8B model at Q4 needs about 7 GB of GPU memory and 4 GiB of
/// RAM; the 2B model at Q8 about 3 GiB of RAM (`boinc/apps/qwen/`).
pub const MEMORY_BOUND: &str = "6442450944";
/// 3 GiB for a Xiaomi-OCR-0 unit on the CPU: `llama-server` peaked at 2.6 GiB over 612
/// crops, with its prompt cache off, and the app holds the page beside it.
pub const XIAOMI_CPU_MEMORY_BOUND: &str = "3221225472";

pub fn create_work_args(job: &Job) -> Vec<String> {
    create_work_args_for_target(job, Target::Container)
}

pub fn create_work_args_for_target(job: &Job, target: Target) -> Vec<String> {
    create_work_args_with_lock(job, target, EMBEDDED_WEIGHTS_LOCK)
        .expect("embedded weights.lock is valid")
}

pub fn create_work_args_with_lock(
    job: &Job,
    target: Target,
    weights_lock_text: &str,
) -> anyhow::Result<Vec<String>> {
    target.check_job(job)?;
    let limits = target.limits(job);
    let mut args: Vec<String> = [
        "--appname",
        APP,
        "--wu_name",
        &job.workunit(),
        "--wu_template",
        target.wu_template(),
        "--result_template",
        "templates/usnm_qwen_out",
        "--batch",
        target.batch_str(),
        "--min_quorum",
        "2",
        "--target_nresults",
        "2",
        "--max_error_results",
        "3",
        "--max_total_results",
        "4",
        "--max_success_results",
        "3",
        "--rsc_fpops_est",
        &limits.fpops_est,
        "--rsc_fpops_bound",
        &limits.fpops_bound,
        "--rsc_memory_bound",
        limits.memory_bound,
        "--rsc_disk_bound",
        &target.disk_bound().to_string(),
        "--delay_bound",
        limits.delay_bound,
    ]
    .iter()
    .map(|s| s.to_string())
    .collect();
    if let Some(priority) = target.priority() {
        args.extend(["--priority".to_string(), priority.to_string()]);
    }
    args.extend(workunit_physical_names_with_lock(
        job,
        target,
        weights_lock_text,
    )?);
    Ok(args)
}

/// Physical names in the download tree for a per-unit staging step, in input
/// template order for container workunits, with the unit file each comes from.
pub fn physical_names(job: &Job) -> Vec<(String, &'static str)> {
    vec![
        (format!("{}_page_jpg", job.id), PAGE_FILE),
        (format!("{}_qwen_json", job.id), JOB_FILE),
    ]
}

/// Digest-qualified physical name for a shared sticky model file in the BOINC
/// download tree so different `weights.lock` revisions coexist without colliding
/// on server URLs or client caches, while keeping the template's `<open_name>`
/// logical basename unchanged.
pub fn model_physical_name(logical: &str, sha256: &str) -> String {
    format!("usnm_qwen_{sha256}_{logical}")
}

pub fn workunit_physical_names_with_lock(
    job: &Job,
    target: Target,
    weights_lock_text: &str,
) -> anyhow::Result<Vec<String>> {
    let mut out = Vec::with_capacity(2 + target.model_files().len());
    out.push(format!("{}_page_jpg", job.id));
    out.push(format!("{}_qwen_json", job.id));
    if !target.model_files().is_empty() {
        let digests = parse_weights_lock(weights_lock_text)?;
        for &model_file in target.model_files() {
            let sha = digests
                .get(model_file)
                .with_context(|| format!("missing {model_file} in weights.lock"))?;
            out.push(model_physical_name(model_file, sha));
        }
    }
    Ok(out)
}

pub fn parse_weights_lock(text: &str) -> anyhow::Result<BTreeMap<String, String>> {
    let mut map = BTreeMap::new();
    for line in text.lines() {
        let trimmed = line.trim();
        if trimmed.is_empty() || trimmed.starts_with('#') {
            continue;
        }
        let parts: Vec<&str> = trimmed.split_whitespace().collect();
        ensure!(parts.len() >= 3, "invalid weights.lock line: {trimmed}");
        map.insert(parts[0].to_string(), parts[2].to_ascii_lowercase());
    }
    ensure!(!map.is_empty(), "weights.lock contained no model digests");
    Ok(map)
}

/// What the last full check of the shared model files saw, in the campaign root: a [`Stamp`] for
/// each physical name, which carries the digest the file was checked against.
const CHECKED_FILE: &str = "models-checked.json";
const MAX_CHECKED: usize = 1 << 20;
/// Held while [`CHECKED_FILE`] is read, changed and written back, so that two runs on one campaign
/// keep each other's entries.
const CHECKED_LOCK: &str = ".models-checked.lock";
/// In the BOINC project, held by [`stage_shared_models`]: one run at a time reads or copies these
/// files of several GiB, whichever script started it and whatever the campaign.
const MODELS_LOCK: &str = ".qwen-models.lock";

/// Takes an exclusive lock on `path`, waiting for it. It ends with the returned file.
fn wait_for_lock(path: &Path) -> anyhow::Result<std::fs::File> {
    let file = std::fs::OpenOptions::new()
        .write(true)
        .create(true)
        .truncate(false)
        .open(path)
        .with_context(|| format!("opening the lock {}", path.display()))?;
    match file.try_lock() {
        Ok(()) => return Ok(file),
        Err(std::fs::TryLockError::WouldBlock) => {
            eprintln!("waiting for another run to let go of {}", path.display());
        }
        Err(std::fs::TryLockError::Error(e)) => {
            return Err(e).with_context(|| format!("locking {}", path.display()))
        }
    }
    file.lock()
        .with_context(|| format!("locking {}", path.display()))?;
    Ok(file)
}

/// Identifies the bytes a full check read. Writing to a file moves its ctime, which cannot be set
/// back as the mtime can, and a file put in its place has another inode.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
struct Stamp {
    size: u64,
    inode: u64,
    mtime: (i64, i64),
    ctime: (i64, i64),
}

impl Stamp {
    /// `None` where the platform has no inode or ctime: such a file is always hashed.
    fn of(meta: &std::fs::Metadata) -> Option<Self> {
        #[cfg(unix)]
        {
            use std::os::unix::fs::MetadataExt;
            Some(Self {
                size: meta.size(),
                inode: meta.ino(),
                mtime: (meta.mtime(), meta.mtime_nsec()),
                ctime: (meta.ctime(), meta.ctime_nsec()),
            })
        }
        #[cfg(not(unix))]
        {
            let _ = meta;
            None
        }
    }

    /// The stamp of the file an open of `path` finds: on NFS, opening revalidates the attributes
    /// (close-to-open), where a bare stat may answer from the attribute cache.
    fn of_path(path: &Path) -> anyhow::Result<Option<Self>> {
        let file = std::fs::File::open(path)
            .with_context(|| format!("opening model file {}", path.display()))?;
        Ok(Self::of(&file.metadata()?))
    }
}

/// The stamps of `root`'s last full checks. One that is missing or unreadable only costs a full
/// check, so it is no error.
fn checked_models(root: &Path) -> BTreeMap<String, Stamp> {
    read(&root.join(CHECKED_FILE), MAX_CHECKED)
        .ok()
        .and_then(|bytes| serde_json::from_slice(&bytes).ok())
        .unwrap_or_default()
}

/// Records what a full check saw. A failure only makes the next submission hash the files.
fn record_checked(root: &Path, physical: &str, stamp: Option<Stamp>) {
    let Some(stamp) = stamp.filter(|_| root.is_dir()) else {
        return;
    };
    let record = || -> anyhow::Result<()> {
        let _lock = wait_for_lock(&root.join(CHECKED_LOCK))?;
        let mut checked = checked_models(root);
        if checked.get(physical) == Some(&stamp) {
            return Ok(());
        }
        checked.insert(physical.to_owned(), stamp.clone());
        atomic(&root.join(CHECKED_FILE), &serde_json::to_vec(&checked)?)?;
        Ok(())
    };
    if let Err(e) = record() {
        eprintln!("warning: the check of {physical} was not recorded: {e:#}");
    }
}

/// Hashes `path`; its digest and its stamp. An error if the file changed meanwhile: the digest is
/// then not that of the file now there.
fn hash_and_stamp(path: &Path) -> anyhow::Result<(String, Option<Stamp>)> {
    hash_and_stamp_with(path, sha256_file_streaming)
}

fn hash_and_stamp_with(
    path: &Path,
    hash: impl FnOnce(&Path) -> anyhow::Result<String>,
) -> anyhow::Result<(String, Option<Stamp>)> {
    let before = Stamp::of_path(path)?;
    let digest = hash(path)?;
    let after = Stamp::of_path(path)?;
    ensure!(
        before == after,
        "{} changed while it was being checked",
        path.display()
    );
    Ok((digest, after))
}

fn sha256_file_streaming(path: &Path) -> anyhow::Result<String> {
    let mut reader = std::fs::File::open(path)
        .with_context(|| format!("opening file for sha256 {}", path.display()))?;
    let mut hasher = sha2::Sha256::new();
    let mut buf = vec![0u8; 8 * 1024 * 1024];
    loop {
        let n = reader
            .read(&mut buf)
            .with_context(|| format!("reading file for sha256 {}", path.display()))?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
    }
    Ok(hasher
        .finalize()
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect())
}

/// Lets everybody read a staged model file and pass the directories up to `download` that lead to
/// it, as the upload server must. Only adds what is missing: a mode that is right is not set again,
/// which would move the file's ctime and with it its [`Stamp`].
fn open_to_everybody(download: &Path, file: &Path) -> anyhow::Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let dirs = file
            .ancestors()
            .skip(1)
            .take_while(|dir| dir.starts_with(download))
            .map(|dir| (dir, 0o055));
        for (path, needed) in std::iter::once((file, 0o044)).chain(dirs) {
            let mode = std::fs::metadata(path)
                .with_context(|| format!("reading the mode of {}", path.display()))?
                .permissions()
                .mode()
                & 0o7777;
            if mode & needed != needed {
                let open = std::fs::Permissions::from_mode(mode | needed);
                std::fs::set_permissions(path, open)
                    .with_context(|| format!("making {} readable", path.display()))?;
            }
        }
    }
    #[cfg(not(unix))]
    let _ = (download, file);
    Ok(())
}

/// Streams `src` through a SHA-256 hasher into a temporary file in `dir_hier_path`'s
/// directory, verifies the digest against `expected_sha256`, and atomically publishes
/// the file with `0o664` permissions without loading the multi-GiB GGUF into RAM.
/// If `dst` already exists in the download hierarchy with the expected digest,
/// reuses it in place without copying or rewriting. What it hashed is recorded in `root` for
/// [`Models::Prechecked`].
async fn stage_shared_model_streaming(
    project: &Path,
    root: &Path,
    physical: &str,
    src: &Path,
    expected_sha256: &str,
    models: Models,
) -> anyhow::Result<()> {
    let output = Command::new(project.join("bin/dir_hier_path"))
        .arg(physical)
        .current_dir(project)
        .output()
        .await?;
    ensure!(output.status.success(), "dir_hier_path failed");
    let rel_or_abs = String::from_utf8(output.stdout)?;
    let rel_or_abs = Path::new(rel_or_abs.trim());
    ensure!(!rel_or_abs.as_os_str().is_empty(), "empty staging path");
    let dst = if rel_or_abs.is_absolute() {
        rel_or_abs.to_owned()
    } else {
        project.join(rel_or_abs)
    };
    if models == Models::Prechecked {
        ensure!(
            dst.is_file(),
            "{} is not staged; stage the models first (`qwen submit --models-only`)",
            dst.display()
        );
        open_to_everybody(&project.join("download"), &dst)?;
        let now = Stamp::of_path(&dst)?;
        if now.is_some() && checked_models(root).get(physical) == now.as_ref() {
            return Ok(());
        }
        eprintln!("{physical} has no check on record since it last changed: hashing it");
        let (digest, stamp) = hash_and_stamp(&dst)?;
        ensure!(
            digest == expected_sha256,
            "{} does not have its weights.lock sha256; stage the models first (`qwen submit --models-only`)",
            dst.display()
        );
        record_checked(root, physical, stamp);
        return Ok(());
    }
    if dst.is_file() {
        // Before the check, whose stamp a later change of the mode would void.
        open_to_everybody(&project.join("download"), &dst)?;
        if let Ok((digest, stamp)) = hash_and_stamp(&dst) {
            if digest == expected_sha256 {
                record_checked(root, physical, stamp);
                return Ok(());
            }
        }
    }
    let parent = dst.parent().context("download path has no parent")?;
    std::fs::create_dir_all(parent)?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let download_root = project.join("download");
        let mut dir = parent;
        while dir.starts_with(&download_root) {
            std::fs::set_permissions(dir, std::fs::Permissions::from_mode(0o2775))?;
            if dir == download_root {
                break;
            }
            let Some(next) = dir.parent() else { break };
            dir = next;
        }
    }

    let mut reader = std::fs::File::open(src)
        .with_context(|| format!("opening model file {}", src.display()))?;
    let mut temp = tempfile::NamedTempFile::new_in(parent)
        .with_context(|| format!("creating temp file in {}", parent.display()))?;
    let mut hasher = sha2::Sha256::new();
    let mut buf = vec![0u8; 8 * 1024 * 1024];
    loop {
        let n = reader
            .read(&mut buf)
            .with_context(|| format!("reading model file {}", src.display()))?;
        if n == 0 {
            break;
        }
        hasher.update(&buf[..n]);
        temp.write_all(&buf[..n])
            .with_context(|| format!("writing staged model {}", dst.display()))?;
    }
    let actual: String = hasher
        .finalize()
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect();
    ensure!(
        actual == expected_sha256,
        "model file {} sha256 mismatch against weights.lock: expected {}, got {}",
        src.display(),
        expected_sha256,
        actual
    );
    temp.as_file().sync_all()?;
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(temp.path(), std::fs::Permissions::from_mode(0o664))?;
    }
    let published = temp
        .persist(&dst)
        .map_err(|e| e.error)
        .with_context(|| format!("publishing {}", dst.display()))?;
    // Of the open file, so of the bytes hashed above whatever the name leads to by now.
    record_checked(root, physical, Stamp::of(&published.metadata()?));
    Ok(())
}

async fn stage_shared_models_with_lock(
    project: &Path,
    root: &Path,
    model_dir: Option<&Path>,
    target: Target,
    weights_lock_text: &str,
    models: Models,
) -> anyhow::Result<()> {
    if matches!(target, Target::Container | Target::Container8b) {
        return Ok(());
    }
    let dir = model_dir.unwrap_or_else(|| Path::new(MODEL_DIR));
    let expected_digests = parse_weights_lock(weights_lock_text)?;
    for &file in target.model_files() {
        let expected = expected_digests
            .get(file)
            .with_context(|| format!("missing {file} in weights.lock"))?;
        let physical = model_physical_name(file, expected);
        let path = dir.join(file);
        stage_shared_model_streaming(project, root, &physical, &path, expected, models).await?;
    }
    Ok(())
}

pub fn benchmark_work_args(job: &Job) -> Vec<String> {
    benchmark_work_args_for_target(job, Target::Container).expect("CPU container benchmark")
}

pub fn benchmark_work_args_for_target(job: &Job, target: Target) -> anyhow::Result<Vec<String>> {
    benchmark_work_args_with_lock(job, target, EMBEDDED_WEIGHTS_LOCK)
}

/// [`benchmark_work_args_for_target`] with the `weights.lock` the models were staged under, so
/// the digest-qualified model names `create_work` is given are the ones staged.
pub fn benchmark_work_args_with_lock(
    job: &Job,
    target: Target,
    weights_lock_text: &str,
) -> anyhow::Result<Vec<String>> {
    let mut args = create_work_args_with_lock(job, target, weights_lock_text)?;
    let (benchmark_template, _) = target.benchmark_template();
    let template = args
        .iter_mut()
        .find(|s| *s == target.wu_template())
        .expect("Qwen input template");
    *template = benchmark_template.into();
    args.push(format!("{}_notice_txt", job.id));
    Ok(args)
}

/// Fails unless a plan class of the target can take its batch: units sent while every such class
/// is closed wait unseen until somebody opens one. A missing or unreadable spec also fails. Whether
/// the window holds the new ids isn't asked, because a range is opened after its units exist.
/// Benchmark roots are exempt: each is opened by hand after it is sent.
fn check_a_class_is_open(opts: &Options, project: &Path) -> anyhow::Result<()> {
    if opts.before_opening || opts.root.join("benchmark.json").exists() {
        return Ok(());
    }
    let path = project.join("plan_class_spec.xml");
    let hint = "pass --before-opening (QWEN_BEFORE_OPENING=1 in the bridge step) if its range \
                is opened straight after this";
    let classes = std::fs::read_to_string(&path)
        .map_err(anyhow::Error::from)
        .and_then(|xml| crate::host_trust::capability::parse_plan_classes(&xml))
        .with_context(|| {
            format!(
                "nothing submitted: cannot tell from {} whether a plan class is open; {hint}",
                path.display()
            )
        })?;
    let batch = opts.target.batch();
    let takers: Vec<_> = classes
        .iter()
        .filter(|(name, class)| {
            opts.target.is_plan_class_compatible(name) && class.takes_batch(name, batch)
        })
        .collect();
    let names: Vec<_> = takers.iter().map(|(name, _)| name.as_str()).collect();
    ensure!(
        takers.iter().any(|(_, class)| !class.is_closed()),
        "nothing submitted: no open plan class takes batch {batch} (closed: {}); open one first \
         with native-qwen-cohort.php, or {hint}",
        if names.is_empty() {
            "none exists".into()
        } else {
            names.join(", ")
        }
    );
    Ok(())
}

pub async fn run(opts: &Options) -> anyhow::Result<Summary> {
    run_with_lock(opts, EMBEDDED_WEIGHTS_LOCK).await
}

/// Stages and verifies the target's shared model files and submits nothing. It needs no step
/// lock: files are published whole and named by their digests. It waits for another such run on
/// the same project. A later submission with [`Models::Prechecked`] and the same root then reads
/// none of them that has not changed.
pub async fn stage_shared_models(opts: &Options) -> anyhow::Result<()> {
    stage_shared_models_alone(opts, EMBEDDED_WEIGHTS_LOCK).await
}

async fn stage_shared_models_alone(opts: &Options, weights_lock_text: &str) -> anyhow::Result<()> {
    if opts.target.model_files().is_empty() {
        return Ok(());
    }
    let project = opts.project.canonicalize()?;
    let _alone = wait_for_lock(&project.join(MODELS_LOCK))?;
    stage_shared_models_with_lock(
        &project,
        &opts.root,
        opts.model_dir.as_deref(),
        opts.target,
        weights_lock_text,
        Models::Verify,
    )
    .await
}

pub async fn run_with_lock(opts: &Options, weights_lock_text: &str) -> anyhow::Result<Summary> {
    run_selected_with_lock(opts, weights_lock_text, None).await
}

pub async fn run_selected(opts: &Options, members: Option<&Path>) -> anyhow::Result<Summary> {
    run_selected_with_lock(opts, EMBEDDED_WEIGHTS_LOCK, members).await
}

async fn run_selected_with_lock(
    opts: &Options,
    weights_lock_text: &str,
    members: Option<&Path>,
) -> anyhow::Result<Summary> {
    let project = opts.project.canonicalize()?;
    check_target_res(opts.target, &opts.root)?;
    let dir = units(&opts.root);
    let names = crate::selection::units(&dir, JOB_FILE, members)?;
    let mut summary = Summary::default();
    let mut models_staged = false;
    for unit in names {
        if summary.submitted >= opts.max_units {
            break;
        }
        if unit.join("submitted").exists() {
            continue;
        }
        if unit.join("submitting").exists() {
            summary.uncertain += 1;
            continue;
        }
        let job_json = read(&unit.join(JOB_FILE), MAX_JOB_JSON)?;
        let job: Job = serde_json::from_slice(&job_json)?;
        job.validate()?;
        if let Some(over) = needs_a_later_app(&job, job_json.len()) {
            // The container worker counts the time limit from the start of each run and fails the
            // whole unit for one crop its server hangs at, which a long unit would not survive.
            ensure!(
                !matches!(opts.target, Target::Container | Target::Container8b),
                "{} has {over}: the container targets do not take large units. Submit it to a \
                 native target",
                job.workunit()
            );
            ensure!(
                opts.large_units,
                "{} has {over}: app versions up to 1.23 refuse it. Pass --large-units once every \
                 version that takes the target's batch is newer",
                job.workunit()
            );
        }
        let max_scan = if job.pages.is_empty() {
            MAX_SCAN
        } else {
            MAX_BUNDLE_SCAN
        };
        let page = read(&unit.join(PAGE_FILE), max_scan)?;
        ensure!(
            job.shipped().matches(&page),
            "staged page changed for {}",
            job.doc_id
        );
        let benchmark = opts.root.join("benchmark.json").exists();
        let work_args = if benchmark {
            benchmark_work_args_with_lock(&job, opts.target, weights_lock_text)?
        } else {
            create_work_args_with_lock(&job, opts.target, weights_lock_text)?
        };
        if !models_staged {
            check_a_class_is_open(opts, &project)?;
        }
        let mut names = physical_names(&job);
        if benchmark {
            let notice = read(
                &unit.join(super::benchmark::NOTICE_FILE),
                super::benchmark::MAX_NOTICE,
            )?;
            ensure!(
                job.input.source
                    == format!("benchmark:{}", usnm_ocr_contract::boinc::sha256(&notice)),
                "source notices changed"
            );
            names.push((
                format!("{}_notice_txt", job.id),
                super::benchmark::NOTICE_FILE,
            ));
            let (template, bytes) = opts.target.benchmark_template();
            atomic(&project.join(template), bytes)?;
        }
        if !models_staged {
            stage_shared_models_with_lock(
                &project,
                &opts.root,
                opts.model_dir.as_deref(),
                opts.target,
                weights_lock_text,
                opts.models,
            )
            .await?;
            models_staged = true;
        }
        atomic(&unit.join("submitting"), job.workunit().as_bytes())?;
        for (physical, file) in names {
            let limit = if file == JOB_FILE {
                MAX_JOB_JSON
            } else if file == super::benchmark::NOTICE_FILE {
                super::benchmark::MAX_NOTICE
            } else {
                max_scan
            };
            crate::assess::submit::stage_file(&project, &physical, &read(&unit.join(file), limit)?)
                .await?;
        }
        let status = Command::new(project.join("bin/create_work"))
            .current_dir(&project)
            .args(work_args)
            .status()
            .await?;
        ensure!(
            status.success(),
            "create_work failed for {}; {} is uncertain until checked",
            job.workunit(),
            unit.display()
        );
        std::fs::rename(unit.join("submitting"), unit.join("submitted"))?;
        std::fs::File::open(&unit)?.sync_all()?;
        summary.submitted += 1;
    }
    Ok(summary)
}

#[cfg(test)]
mod tests {

    #[test]
    fn full_resolution_8b_work_skips_the_6_gb_class() {
        let full = Target::Native8bFull;
        assert_eq!((full.batch(), full.batch_str()), (FULL_RES_8B_BATCH, "9"));
        assert_eq!(full.wu_template(), Target::Native8b.wu_template());
        assert_eq!(full.model_files(), Target::Native8b.model_files());
        assert_eq!(full.disk_bound(), Target::Native8b.disk_bound());
        for class in [
            "apple_gpu_8b",
            "nvidia_cuda_8b",
            "nvidia_vulkan_8b",
            "intel_vulkan_8b",
            "amd_vulkan_8b",
        ] {
            assert!(full.is_plan_class_compatible(class), "{class}");
        }
        assert!(!full.is_plan_class_compatible(SIX_GB_8B_PLAN));
        assert!(Target::Native8b.is_plan_class_compatible(SIX_GB_8B_PLAN));
        assert!(!full.is_plan_class_compatible("docker_nvidia_cuda_8b"));
        assert!(!full.is_plan_class_compatible("nvidia_vulkan_2b"));
        // The plan classes agree: every 8B class but the 6 GB one takes batch 9.
        let spec = include_str!("../../../../boinc/project/plan_class_spec.xml");
        let max_batch = |name: &str| {
            let at = spec.find(&format!("<name>{name}</name>")).unwrap();
            let block = &spec[at..at + spec[at..].find("</plan_class>").unwrap()];
            let tag = block.find("<max_batch>").unwrap() + "<max_batch>".len();
            block[tag..tag + block[tag..].find('<').unwrap()].to_owned()
        };
        assert_eq!(max_batch(SIX_GB_8B_PLAN), "8");
        // Every 8B class but the 6 GB one takes batch 9 with usnm_qwen 1.22.
        for class in [
            "apple_gpu_8b",
            "nvidia_cuda_8b",
            "nvidia_vulkan_8b",
            "intel_vulkan_8b",
            "amd_vulkan_8b",
        ] {
            assert_eq!(max_batch(class), "9", "{class}");
        }
    }

    #[test]
    fn a_roots_crop_resolution_picks_its_8b_target() {
        let tmp = tempfile::tempdir().unwrap();
        let half = tmp.path().join("half");
        let full = tmp.path().join("full");
        std::fs::create_dir_all(&half).unwrap();
        std::fs::create_dir_all(&full).unwrap();
        std::fs::write(full.join(crate::qwen::stage::CROP_RES_FILE), "full\n").unwrap();
        check_target_res(Target::Native8b, &half).unwrap();
        check_target_res(Target::Native8bFull, &full).unwrap();
        assert!(check_target_res(Target::Native8b, &full).is_err());
        assert!(check_target_res(Target::Native8bFull, &half).is_err());
        // Other targets don't depend on it.
        check_target_res(Target::NativeXiaomi, &full).unwrap();
    }

    use super::*;
    #[cfg_attr(not(unix), allow(unused_imports))]
    use usnm_ocr_contract::boinc::sha256;

    const SHIPPED: &str = include_str!("../../../../boinc/project/plan_class_spec.xml");

    fn write_spec(project: &Path, spec: &str) {
        std::fs::write(project.join("plan_class_spec.xml"), spec).unwrap();
    }

    fn opening(project: &Path, target: Target) -> Options {
        Options {
            root: project.join("campaign"),
            project: project.to_owned(),
            max_units: 1,
            target,
            model_dir: None,
            models: Models::Verify,
            large_units: false,
            before_opening: false,
        }
    }

    #[test]
    fn work_no_open_class_takes_is_refused_until_one_opens() {
        let tmp = tempfile::tempdir().unwrap();
        let check = |target| check_a_class_is_open(&opening(tmp.path(), target), tmp.path());
        write_spec(tmp.path(), SHIPPED);
        for target in [
            Target::Container,
            Target::Container8b,
            Target::Native2b,
            Target::Native8b,
            Target::Native8bFull,
        ] {
            check(target).unwrap_or_else(|e| panic!("{target:?}: {e:#}"));
        }
        let error = format!("{:#}", check(Target::NativeXiaomi).unwrap_err());
        for part in [
            "batch 108",
            "apple_gpu_x08",
            "native-qwen-cohort.php",
            "--before-opening",
        ] {
            assert!(error.contains(part), "{error}");
        }
        assert!(check(Target::NativeXiaomiCpu).is_err());
        // No class has the page target's batch at all.
        let error = format!("{:#}", check(Target::NativeXiaomiPage).unwrap_err());
        assert!(error.contains("none exists"), "{error}");

        // A window over an earlier root is open: the new units' range is opened after they exist.
        let at = SHIPPED.find("<name>nvidia_vulkan_x08</name>").unwrap();
        let (before, class) = SHIPPED.split_at(at);
        let opened = class
            .replacen("<min_wu_id>2<", "<min_wu_id>500<", 1)
            .replacen("<max_wu_id>1<", "<max_wu_id>600<", 1);
        assert_ne!(class, opened);
        write_spec(tmp.path(), &format!("{before}{opened}"));
        check(Target::NativeXiaomi).unwrap();
        assert!(check(Target::NativeXiaomiCpu).is_err());
    }

    #[test]
    fn an_open_class_without_batch_bounds_takes_only_the_schedulers_own_batch() {
        let tmp = tempfile::tempdir().unwrap();
        let check = |bounds: &str, target| {
            let spec = format!(
                "<plan_classes><plan_class><name>apple_gpu_8b</name>{bounds}</plan_class></plan_classes>"
            );
            write_spec(tmp.path(), &spec);
            check_a_class_is_open(&opening(tmp.path(), target), tmp.path())
        };
        check("", Target::Native8b).unwrap();
        let error = format!("{:#}", check("", Target::Native8bFull).unwrap_err());
        assert!(
            error.contains("batch 9") && error.contains("none exists"),
            "{error}"
        );
        // One bound of its own replaces that rule.
        check("<min_batch>8</min_batch>", Target::Native8bFull).unwrap();
        check("<max_batch>9</max_batch>", Target::Native8bFull).unwrap();
        check("<max_batch>8</max_batch>", Target::Native8bFull).unwrap_err();
    }

    #[test]
    fn a_first_opening_and_a_benchmark_pass_closed_classes() {
        let tmp = tempfile::tempdir().unwrap();
        let mut opts = opening(tmp.path(), Target::NativeXiaomi);
        // A spec that is missing or broken says nothing about the classes, so it refuses too.
        let error = format!(
            "{:#}",
            check_a_class_is_open(&opts, tmp.path()).unwrap_err()
        );
        assert!(error.contains("cannot tell"), "{error}");
        write_spec(tmp.path(), "<plan_classes><plan_class>");
        assert!(check_a_class_is_open(&opts, tmp.path()).is_err());
        write_spec(tmp.path(), SHIPPED);
        assert!(check_a_class_is_open(&opts, tmp.path()).is_err());
        opts.before_opening = true;
        check_a_class_is_open(&opts, tmp.path()).unwrap();
        opts.before_opening = false;
        std::fs::create_dir_all(&opts.root).unwrap();
        std::fs::write(opts.root.join("benchmark.json"), "{}").unwrap();
        check_a_class_is_open(&opts, tmp.path()).unwrap();
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn bounded_submission_never_drains_unrelated_pending_units() {
        let tmp = tempfile::tempdir().unwrap();
        let quality = tmp.path().join("quality");
        crate::quality::work::tests::unit(&quality);
        let root = tmp.path().join("qwen");
        let a = "sn1_1900-01-01_ed-1_seq-1";
        let b = "sn1_1900-01-01_ed-1_seq-2";
        for doc in [a, b] {
            let unit = units(&root).join(doc);
            let mut job = super::super::stage::local_unit(
                &quality.join("page.jpg"),
                &quality.join("loc.xml"),
                &unit,
                super::super::stage::tests::engine(),
                1,
                4,
                600,
                4,
            )
            .unwrap();
            job.doc_id = doc.into();
            job.id = job.identity().unwrap();
            atomic(&unit.join(JOB_FILE), &serde_json::to_vec(&job).unwrap()).unwrap();
        }
        let project = tmp.path().join("project");
        crate::bundle::submit::tests::executable(
            &project.join("bin/dir_hier_path"),
            "#!/bin/sh\nprintf 'download/%s\\n' \"$1\"\n",
        );
        crate::bundle::submit::tests::executable(
            &project.join("bin/create_work"),
            "#!/bin/sh\nprintf '%s\\n' \"$@\" >> args\n",
        );
        let members = tmp.path().join("members.json");
        atomic(&members, &serde_json::to_vec(&[b]).unwrap()).unwrap();
        write_spec(&project, SHIPPED);
        let opts = Options {
            root: root.clone(),
            project: project.clone(),
            max_units: 1,
            target: Target::Container,
            model_dir: None,
            models: Models::Verify,
            before_opening: false,
            large_units: false,
        };
        // While no class takes the work nothing is marked or sent, so the next run sends it.
        let closed = SHIPPED.replacen(
            "<name>docker_mt_2b</name>",
            "<name>docker_mt_2b</name><min_wu_id>2</min_wu_id><max_wu_id>1</max_wu_id>",
            1,
        );
        write_spec(&project, &closed);
        assert!(run_selected(&opts, Some(&members)).await.is_err());
        assert!(!units(&root).join(b).join("submitting").exists());
        assert!(!project.join("args").exists());
        write_spec(&project, SHIPPED);
        assert_eq!(
            run_selected(&opts, Some(&members)).await.unwrap().submitted,
            1
        );
        assert_eq!(
            run_selected(&opts, Some(&members)).await.unwrap().submitted,
            0
        );
        assert!(units(&root).join(b).join("submitted").is_file());
        assert!(!units(&root).join(a).join("submitting").exists());
        assert!(!units(&root).join(a).join("submitted").exists());
        assert_eq!(
            std::fs::read_to_string(project.join("args"))
                .unwrap()
                .matches("--wu_name")
                .count(),
            1
        );
    }

    /// The released versions refuse such a unit on every computer it reaches, so it is not
    /// submitted unless the operator says a later one takes it, and nothing is written for it.
    #[cfg(unix)]
    #[tokio::test]
    async fn a_unit_the_released_versions_refuse_needs_the_large_units_option() {
        let tmp = tempfile::tempdir().unwrap();
        let quality = tmp.path().join("quality");
        crate::quality::work::tests::unit(&quality);
        let root = tmp.path().join("qwen");
        let unit = units(&root).join("sn1_1900-01-01_ed-1_seq-1");
        let small = super::super::stage::local_unit(
            &quality.join("page.jpg"),
            &quality.join("loc.xml"),
            &unit,
            super::super::stage::tests::engine(),
            1,
            4,
            600,
            4,
        )
        .unwrap();
        assert_eq!(needs_a_later_app(&small, 512 * 1024), None);
        assert_eq!(
            needs_a_later_app(&small, 512 * 1024 + 1).as_deref(),
            Some("524289 bytes of qwen.json")
        );
        let mut many = small.clone();
        many.crops = vec![small.crops[0].clone(); 257];
        assert_eq!(needs_a_later_app(&many, 1).as_deref(), Some("257 crops"));
        many.crops.pop();
        assert_eq!(needs_a_later_app(&many, 1), None);
        // A page-mode job may have up to 1,024 regions in every version.
        many.crops = vec![small.crops[0].clone(); 1_024];
        many.page_mode = Some(usnm_ocr_contract::qwen::PageMode {
            regions: vec![],
            slots: None,
        });
        assert_eq!(needs_a_later_app(&many, 1), None);

        let mut slow = small;
        slow.gpu_timeout_secs = 14_402;
        assert_eq!(
            needs_a_later_app(&slow, 1).as_deref(),
            Some("a time limit of 14402 s")
        );
        slow.gpu_timeout_secs = 1_800;
        slow.cpu_timeout_secs = 14_401;
        slow.id = slow.identity().unwrap();
        atomic(&unit.join(JOB_FILE), &serde_json::to_vec(&slow).unwrap()).unwrap();
        let project = tmp.path().join("project");
        crate::bundle::submit::tests::executable(
            &project.join("bin/dir_hier_path"),
            "#!/bin/sh\nprintf 'download/%s\\n' \"$1\"\n",
        );
        crate::bundle::submit::tests::executable(
            &project.join("bin/create_work"),
            "#!/bin/sh\nprintf '%s\\n' \"$@\" >> args\n",
        );
        let (small, lock) = small_models(tmp.path());
        write_spec(&project, SHIPPED);
        let mut opts = Options {
            root,
            project: project.clone(),
            max_units: 1,
            target: Target::Native2b,
            model_dir: Some(small.model_dir.unwrap()),
            models: Models::Verify,
            before_opening: false,
            large_units: false,
        };
        let refused = run(&opts).await.unwrap_err().to_string();
        assert!(refused.contains("a time limit of 14401 s"), "{refused}");
        assert!(refused.contains("--large-units"), "{refused}");
        assert!(!unit.join("submitting").exists() && !project.join("args").exists());
        opts.large_units = true;
        // The container worker has none of what a long unit needs, so the option does not help.
        for target in [Target::Container, Target::Container8b] {
            opts.target = target;
            let refused = run(&opts).await.unwrap_err().to_string();
            assert!(refused.contains("container targets"), "{refused}");
            assert!(!unit.join("submitting").exists() && !project.join("args").exists());
        }
        opts.target = Target::Native2b;
        assert_eq!(run_with_lock(&opts, &lock).await.unwrap().submitted, 1);
        assert!(unit.join("submitted").is_file() && project.join("args").is_file());
    }

    #[test]
    fn two_inputs_in_template_order() {
        let tmp = tempfile::tempdir().unwrap();
        let unit = tmp.path().join("q");
        crate::quality::work::tests::unit(&unit);
        let j = super::super::stage::local_unit(
            &unit.join("page.jpg"),
            &unit.join("loc.xml"),
            &tmp.path().join("u"),
            super::super::stage::tests::engine(),
            1,
            4,
            600,
            4,
        )
        .unwrap();
        let names = physical_names(&j);
        assert_eq!(names[0].1, PAGE_FILE);
        assert_eq!(names[1].1, JOB_FILE);
        let args = create_work_args(&j);
        assert!(args.contains(&"templates/usnm_qwen_in".to_string()));
        assert!(args.windows(2).any(|w| w == ["--batch", "12"]));
        assert!(args.ends_with(&[names[0].0.clone(), names[1].0.clone()]));
        let args = benchmark_work_args(&j);
        assert!(args.contains(&"templates/usnm_qwen_benchmark_in".into()));
        assert!(args.ends_with(&[
            names[0].0.clone(),
            names[1].0.clone(),
            format!("{}_notice_txt", j.id)
        ]));
        let gpu_args = benchmark_work_args_for_target(&j, Target::Container8b).unwrap();
        assert!(gpu_args.windows(2).any(|w| w == ["--batch", "18"]));
        assert!(gpu_args
            .windows(2)
            .any(|w| w == ["--rsc_disk_bound", "51539607552"]));
        assert!(gpu_args.ends_with(&[
            names[0].0.clone(),
            names[1].0.clone(),
            format!("{}_notice_txt", j.id)
        ]));
        // The native targets take the same unit with their own template, batch and sticky models.
        let lock = parse_weights_lock(EMBEDDED_WEIGHTS_LOCK).unwrap();
        for (target, template, batch) in [
            (Target::Native8b, "templates/usnm_qwen_8b_benchmark_in", "8"),
            (Target::Native2b, "templates/usnm_qwen_2b_benchmark_in", "2"),
        ] {
            let args = benchmark_work_args_for_target(&j, target).unwrap();
            assert!(args.contains(&template.to_string()), "{args:?}");
            assert!(!args.contains(&target.wu_template().to_string()));
            assert!(args.windows(2).any(|w| w == ["--batch", batch]));
            let mut files: Vec<String> = names.iter().map(|n| n.0.clone()).collect();
            files.extend(
                target
                    .model_files()
                    .iter()
                    .map(|f| model_physical_name(f, &lock[*f])),
            );
            files.push(format!("{}_notice_txt", j.id));
            assert!(args.ends_with(&files), "{args:?}");
        }
    }

    /// A GPU benchmark unit of up to 32 crops keeps the estimate and bound its template used
    /// to fix, a larger one scales them, and no template overrides what is passed.
    #[test]
    fn a_large_gpu_benchmark_unit_scales_its_estimate_and_bound() {
        let tmp = tempfile::tempdir().unwrap();
        let unit = tmp.path().join("q");
        crate::quality::work::tests::unit(&unit);
        let mut j = super::super::stage::local_unit(
            &unit.join("page.jpg"),
            &unit.join("loc.xml"),
            &tmp.path().join("u"),
            super::super::stage::tests::engine(),
            1,
            4,
            600,
            400,
        )
        .unwrap();
        j.input.source = format!("benchmark:{}", "0".repeat(64));
        let crop = j.crops[0].clone();
        for (target, est) in [
            (Target::Native8b, 1e13),
            (Target::Native8bFull, 1e13),
            (Target::Native2b, 5e12),
            (Target::NativeXiaomi, 5e12),
        ] {
            for (crops, times) in [(1, 1.0), (32, 1.0), (48, 1.5), (128, 4.0), (1920, 60.0)] {
                j.crops = vec![crop.clone(); crops];
                let limits = target.limits(&j);
                let number = |s: &str| s.parse::<f64>().unwrap();
                assert_eq!(number(&limits.fpops_est), est * times, "{target:?} {crops}");
                assert_eq!(number(&limits.fpops_bound), 1e16 * times);
            }
            let template = std::str::from_utf8(target.benchmark_template().1).unwrap();
            assert!(!template.contains("rsc_fpops"), "{target:?}");
        }
    }

    /// A benchmark unit at a request version the container worker refuses (the loop
    /// guard's 3) goes to the native targets only, with its own template per target.
    #[test]
    fn a_guarded_benchmark_unit_reaches_native_targets_and_not_the_containers() {
        let tmp = tempfile::tempdir().unwrap();
        let unit = tmp.path().join("q");
        crate::quality::work::tests::unit(&unit);
        let mut j = super::super::stage::local_unit(
            &unit.join("page.jpg"),
            &unit.join("loc.xml"),
            &tmp.path().join("u"),
            super::super::stage::tests::engine(),
            1,
            4,
            600,
            4,
        )
        .unwrap();
        for version in [3, 4] {
            j.prompt_version = version;
            j.id = j.identity().unwrap();
            for target in [Target::Container, Target::Container8b] {
                let e = benchmark_work_args_for_target(&j, target).unwrap_err();
                assert!(format!("{e:#}").contains("request version"), "{e:#}");
                assert!(create_work_args_with_lock(&j, target, EMBEDDED_WEIGHTS_LOCK).is_err());
            }
            // A native target needs its model in the job's engine.
            let mut one_model = j.clone();
            one_model
                .engine
                .models
                .retain(|m| m.name == "qwen3-vl-2b-q8");
            assert!(benchmark_work_args_for_target(&one_model, Target::Native2b).is_ok());
            let e = benchmark_work_args_for_target(&one_model, Target::Native8b).unwrap_err();
            assert!(
                format!("{e:#}").contains("no qwen3-vl-8b-q4km model"),
                "{e:#}"
            );
            // The model names follow the lock the models are staged under.
            let mut lock = String::new();
            for (file, sha) in parse_weights_lock(EMBEDDED_WEIGHTS_LOCK).unwrap() {
                lock += &format!(
                    "{file} https://example.invalid/{file} {}\n",
                    sha.replace('0', "1")
                );
            }
            let args = benchmark_work_args_with_lock(&j, Target::Native8b, &lock).unwrap();
            let embedded = benchmark_work_args_for_target(&j, Target::Native8b).unwrap();
            assert_ne!(args, embedded);
            for file in Target::Native8b.model_files() {
                let sha = &parse_weights_lock(&lock).unwrap()[*file];
                assert!(args.contains(&model_physical_name(file, sha)), "{args:?}");
            }
            for (target, batch) in [(Target::Native8b, "8"), (Target::Native2b, "2")] {
                let args = benchmark_work_args_for_target(&j, target).unwrap();
                assert!(args.windows(2).any(|w| w == ["--batch", batch]));
                assert!(args.contains(&target.benchmark_template().0.to_string()));
            }
        }
    }

    /// Each benchmark template is its plain template plus the notice as the last, per-unit
    /// input, and so lists the model files `create_work` is given in the same places.
    #[test]
    fn benchmark_templates_are_the_plain_templates_plus_the_notice() {
        for target in [
            Target::Container,
            Target::Native8b,
            Target::Native2b,
            Target::NativeXiaomi,
            Target::NativeXiaomiCpu,
        ] {
            let (path, bytes) = target.benchmark_template();
            let text = std::str::from_utf8(bytes).unwrap();
            assert_ne!(path, target.wu_template().to_string());
            assert!(text.contains("<open_name>NOTICE.txt</open_name>"));
            assert!(text.contains("<open_name>page.jpg</open_name>"));
            assert!(text.contains("<open_name>qwen.json</open_name>"));
            let n = target.model_files().len();
            for (i, f) in target.model_files().iter().enumerate() {
                assert!(
                    text.contains(&format!(
                        "<file_number>{}</file_number>\n            <open_name>{f}</open_name>",
                        2 + i
                    )),
                    "{path}: {f}"
                );
            }
            // The notice is numbered after the models, as create_work receives it.
            let notice = text.find("<open_name>NOTICE.txt").unwrap();
            let number = text[..notice].rfind("<file_number>").unwrap();
            assert!(
                text[number..].starts_with(&format!("<file_number>{}<", 2 + n)),
                "{path}"
            );
            // Sticky models stay sticky; the per-unit inputs stay per-unit.
            assert_eq!(text.matches("<sticky/>").count(), n, "{path}");
            if n > 0 {
                let plain = std::fs::read_to_string(
                    Path::new(env!("CARGO_MANIFEST_DIR"))
                        .join("../../boinc/apps")
                        .join(Path::new(target.wu_template()).file_name().unwrap()),
                )
                .unwrap();
                // The estimate and its bound depend on the crops in the unit,
                // so create_work is given them and the template has neither.
                for line in plain.lines().filter(|l| {
                    (l.contains("<rsc_") && !l.contains("<rsc_fpops_")) || l.contains("quorum")
                }) {
                    assert!(text.contains(line), "{path}: {line}");
                }
            }
        }
    }

    #[test]
    fn target_plan_class_compatibility_rejects_incompatible_assignments() {
        assert!(Target::Container.is_plan_class_compatible("docker_mt_2b"));
        assert!(!Target::Container.is_plan_class_compatible("docker_mt"));
        assert!(!Target::Container.is_plan_class_compatible("docker_nvidia_cuda"));
        assert!(!Target::Container.is_plan_class_compatible("docker_nvidia_cuda_8b"));
        assert!(Target::Container8b.is_plan_class_compatible("docker_nvidia_cuda_8b"));
        assert!(!Target::Container8b.is_plan_class_compatible("docker_mt_2b"));
        assert!(!Target::Container8b.is_plan_class_compatible("nvidia_cuda_8b"));
        assert!(!Target::Container.is_plan_class_compatible("mt"));
        assert!(!Target::Container.is_plan_class_compatible("apple_gpu_8b"));
        assert!(!Target::Container.is_plan_class_compatible("nvidia_cuda_2b"));

        assert!(Target::Native8b.is_plan_class_compatible("apple_gpu_8b"));
        assert!(Target::Native8b.is_plan_class_compatible("nvidia_cuda_8b"));
        assert!(Target::Native8b.is_plan_class_compatible("amd_vulkan_8b"));
        assert!(!Target::Native2b.is_plan_class_compatible("amd_vulkan_8b"));
        assert!(!Target::Container8b.is_plan_class_compatible("amd_vulkan_8b"));
        assert!(!Target::Native8b.is_plan_class_compatible("mt"));
        assert!(!Target::Native8b.is_plan_class_compatible("nvidia_cuda_2b"));
        assert!(!Target::Native8b.is_plan_class_compatible("docker_nvidia_cuda"));

        assert!(Target::Native2b.is_plan_class_compatible("mt"));
        assert!(Target::Native2b.is_plan_class_compatible("nvidia_cuda_2b"));
        assert!(!Target::Native2b.is_plan_class_compatible("apple_gpu_8b"));
        assert!(!Target::Native2b.is_plan_class_compatible("nvidia_cuda_8b"));
        assert!(!Target::Native2b.is_plan_class_compatible("docker_mt"));

        // The CPU class and the GPU classes take different targets, so no unit is read by both.
        assert!(Target::NativeXiaomiCpu.is_plan_class_compatible("mt_x08"));
        assert!(!Target::NativeXiaomi.is_plan_class_compatible("mt_x08"));
        assert!(!Target::Native2b.is_plan_class_compatible("mt_x08"));
        assert!(!Target::NativeXiaomiCpu.is_plan_class_compatible("mt"));
        for plan in [
            "apple_gpu_x08",
            "nvidia_vulkan_x08",
            "intel_vulkan_x08",
            "amd_vulkan_x08",
        ] {
            assert!(
                Target::NativeXiaomi.is_plan_class_compatible(plan),
                "{plan}"
            );
            for other in [
                Target::Container,
                Target::Container8b,
                Target::Native8b,
                Target::Native2b,
                Target::NativeXiaomiCpu,
            ] {
                assert!(!other.is_plan_class_compatible(plan), "{other:?} {plan}");
            }
        }
        for plan in ["mt", "nvidia_vulkan_8b", "nvidia_vulkan_2b", "docker_mt_2b"] {
            assert!(
                !Target::NativeXiaomi.is_plan_class_compatible(plan),
                "{plan}"
            );
        }
    }

    #[test]
    fn the_xiaomi_target_sends_only_xiaomi_units_with_their_own_files() {
        let tmp = tempfile::tempdir().unwrap();
        let unit = tmp.path().join("q");
        crate::quality::work::tests::unit(&unit);
        let qwen = super::super::stage::local_unit(
            &unit.join("page.jpg"),
            &unit.join("loc.xml"),
            &tmp.path().join("u"),
            super::super::stage::tests::engine(),
            1,
            4,
            600,
            4,
        )
        .unwrap();
        let mut x = qwen.clone();
        x.engine.models = super::super::xiaomi_models();
        x.prompt_version = usnm_ocr_contract::qwen::PROMPT_VERSION_XIAOMI;
        x.model = Some(super::super::XIAOMI_MODEL.into());
        x.id = x.identity().unwrap();
        x.validate().unwrap();
        // The two batches isolate two job formats: a crop job is the `_x08` target's only, and
        // a page-mode job the `_x08p` target's only.
        assert!(Target::NativeXiaomi.check_job(&x).is_ok());
        assert!(Target::NativeXiaomiPage.check_job(&x).is_err());
        let mut pm = x.clone();
        pm.page_mode = Some(usnm_ocr_contract::qwen::PageMode {
            regions: vec![],
            slots: None,
        });
        assert!(Target::NativeXiaomiPage.check_job(&pm).is_ok());
        assert!(Target::NativeXiaomi.check_job(&pm).is_err());
        assert!(Target::NativeXiaomiCpu.check_job(&x).is_ok());
        assert!(Target::NativeXiaomiCpu.check_job(&pm).is_err());

        // A lock without Xiaomi-OCR-0's lines sends nothing.
        let qwen_only: String = EMBEDDED_WEIGHTS_LOCK
            .lines()
            .filter(|l| !l.contains("xiaomi-ocr-0"))
            .map(|l| format!("{l}\n"))
            .collect();
        let err = create_work_args_with_lock(&x, Target::NativeXiaomi, &qwen_only).unwrap_err();
        assert!(
            format!("{err:#}").contains("missing xiaomi-ocr-0-q8_0.gguf in weights.lock"),
            "{err:#}"
        );
        // The embedded lock pins Study 9's GGUF and projector (#1776).
        let (model_sha, mmproj_sha) = (
            "61f0667bb08342f99fa83b56df7f5808b21aea3ebf6bae03462610b7d519b34a",
            "77dc7cf20404cf95ae9015634d818159382549a69f655f798f803eb7ec08ac4e",
        );
        let args =
            create_work_args_with_lock(&x, Target::NativeXiaomi, EMBEDDED_WEIGHTS_LOCK).unwrap();
        assert!(args.contains(&"templates/usnm_qwen_x08_in".to_string()));
        assert!(args.windows(2).any(|w| w == ["--batch", "108"]));
        // Below every production Qwen unit in the feeder's order; the others keep BOINC's default.
        assert!(args.windows(2).any(|w| w == ["--priority", "-1"]));
        for t in [
            Target::Container,
            Target::Container8b,
            Target::Native8b,
            Target::Native2b,
        ] {
            assert_eq!(t.priority(), None);
        }
        assert_eq!(Target::NativeXiaomi.batch(), XIAOMI_BATCH);
        assert_eq!(Target::NativeXiaomi.batch_str(), XIAOMI_BATCH.to_string());
        // Page mode (#1998) is batch 109, read by the `_x08p` classes only.
        assert_eq!(Target::NativeXiaomiPage.batch(), XIAOMI_PAGE_BATCH);
        assert_eq!(Target::NativeXiaomiPage.batch_str(), "109");
        assert!(Target::NativeXiaomiPage.is_plan_class_compatible("nvidia_vulkan_x08p"));
        assert!(!Target::NativeXiaomiPage.is_plan_class_compatible("nvidia_vulkan_x08"));
        assert!(!Target::NativeXiaomi.is_plan_class_compatible("nvidia_vulkan_x08p"));
        assert!(args
            .windows(2)
            .any(|w| w == ["--rsc_disk_bound", "12884901888"]));
        assert!(args.ends_with(&[
            format!("{}_page_jpg", x.id),
            format!("{}_qwen_json", x.id),
            model_physical_name("xiaomi-ocr-0-q8_0.gguf", model_sha),
            model_physical_name("mmproj-xiaomi-ocr-0-f16.gguf", mmproj_sha),
        ]));
        // The CPU target differs only in its batch, its template and what the scheduler is told:
        // time by crop, less memory and a longer deadline.
        let cpu =
            create_work_args_with_lock(&x, Target::NativeXiaomiCpu, EMBEDDED_WEIGHTS_LOCK).unwrap();
        assert_eq!(Target::NativeXiaomiCpu.batch(), XIAOMI_CPU_BATCH);
        assert_eq!(cpu.len(), args.len());
        let changed: Vec<(&str, &str)> = (1..cpu.len())
            .filter(|&i| cpu[i] != args[i])
            .map(|i| (cpu[i - 1].as_str(), cpu[i].as_str()))
            .collect();
        let est = format!("{}e11", XIAOMI_CPU_CROP_E11 * x.crops.len());
        assert_eq!(
            changed,
            [
                ("--wu_template", "templates/usnm_qwen_x08_cpu_in"),
                ("--batch", "110"),
                ("--rsc_fpops_est", est.as_str()),
                ("--rsc_memory_bound", XIAOMI_CPU_MEMORY_BOUND),
                ("--delay_bound", "604800"),
            ]
        );
        // `create_work` lets a template's limits replace its options, so the CPU templates are
        // the GPU ones without them, and the GPU benchmark ones leave out the two that follow
        // the crops.
        let read = |name: &str| {
            let apps = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../boinc/apps");
            std::fs::read_to_string(apps.join(name)).unwrap()
        };
        let is_limit =
            |l: &&str| l.trim().starts_with("<rsc_") || l.trim().starts_with("<delay_bound>");
        for (gpu, cpu, limits) in [
            ("usnm_qwen_x08_in", "usnm_qwen_x08_cpu_in", 5),
            (
                "usnm_qwen_x08_benchmark_in",
                "usnm_qwen_x08_cpu_benchmark_in",
                3,
            ),
        ] {
            let (gpu, cpu) = (read(gpu), read(cpu));
            assert_eq!(gpu.lines().filter(is_limit).count(), limits);
            assert!(cpu.lines().eq(gpu.lines().filter(|l| !is_limit(l))));
        }
        for limit in ["fpops_est", "fpops_bound", "memory_bound", "disk_bound"] {
            assert!(cpu.contains(&format!("--rsc_{limit}")), "{limit}");
        }
        assert_eq!(
            Target::NativeXiaomiCpu.benchmark_template().0,
            "templates/usnm_qwen_x08_cpu_benchmark_in"
        );
        // The template's sticky files are the pinned model's.
        // Read, not embedded: the binary never carries this template (install.py copies it).
        let template = std::fs::read_to_string(
            Path::new(env!("CARGO_MANIFEST_DIR")).join("../../boinc/apps/usnm_qwen_x08_in"),
        )
        .unwrap();
        for f in Target::NativeXiaomi.model_files() {
            assert!(
                template.contains(&format!("<open_name>{f}</open_name>")),
                "{f}"
            );
        }
        let pinned = x.pinned_model().unwrap();
        assert_eq!(
            Target::NativeXiaomi.model_files(),
            [pinned.file.as_str(), pinned.mmproj.as_str()]
        );

        // A Xiaomi job goes out as no other target, and the Xiaomi target takes no Qwen job.
        for t in [
            Target::Container,
            Target::Container8b,
            Target::Native8b,
            Target::Native2b,
        ] {
            assert!(
                create_work_args_with_lock(&x, t, EMBEDDED_WEIGHTS_LOCK).is_err(),
                "{t:?}"
            );
        }
        assert!(
            create_work_args_with_lock(&qwen, Target::NativeXiaomi, EMBEDDED_WEIGHTS_LOCK).is_err()
        );
        assert!(Target::NativeXiaomiCpu.check_job(&qwen).is_err());
        // Qwen pins go only to the targets that carry the pinned model (#968).
        let mut q2 = qwen.clone();
        q2.model = Some("qwen3-vl-2b-q8".into());
        q2.id = q2.identity().unwrap();
        assert!(Target::Native2b.check_job(&q2).is_ok());
        assert!(Target::Container.check_job(&q2).is_ok());
        assert!(Target::Native8b.check_job(&q2).is_err());
        let mut q8 = qwen.clone();
        q8.model = Some("qwen3-vl-8b-q4km".into());
        q8.id = q8.identity().unwrap();
        assert!(Target::Native8b.check_job(&q8).is_ok());
        assert!(Target::Native2b.check_job(&q8).is_err());
        assert!(Target::NativeXiaomi.check_job(&q8).is_err());
    }

    #[test]
    fn native_targets_select_model_templates_and_four_physical_names() {
        let tmp = tempfile::tempdir().unwrap();
        let unit = tmp.path().join("q");
        crate::quality::work::tests::unit(&unit);
        let j = super::super::stage::local_unit(
            &unit.join("page.jpg"),
            &unit.join("loc.xml"),
            &tmp.path().join("u"),
            super::super::stage::tests::engine(),
            1,
            4,
            600,
            4,
        )
        .unwrap();

        let digests = parse_weights_lock(EMBEDDED_WEIGHTS_LOCK).unwrap();
        for (target, batch, bound) in [
            (Target::Container, "12", "34359738368"),
            (Target::Container8b, "18", "51539607552"),
            (Target::Native2b, "2", "12884901888"),
            (Target::Native8b, "8", "19327352832"),
        ] {
            let args = create_work_args_for_target(&j, target);
            assert!(args.windows(2).any(|w| w == ["--batch", batch]));
            assert!(args.windows(2).any(|w| w == ["--rsc_disk_bound", bound]));
            assert!(args
                .windows(2)
                .any(|w| w == ["--rsc_memory_bound", MEMORY_BOUND]));
            assert_eq!(args, create_work_args_for_target(&j, target));
        }
        let args_8b = create_work_args_for_target(&j, Target::Native8b);
        assert!(args_8b.contains(&"templates/usnm_qwen_8b_in".to_string()));
        assert!(args_8b.windows(2).any(|w| w == ["--batch", "8"]));
        assert!(args_8b.ends_with(&[
            format!("{}_page_jpg", j.id),
            format!("{}_qwen_json", j.id),
            model_physical_name(
                "Qwen3VL-8B-Instruct-Q4_K_M.gguf",
                digests.get("Qwen3VL-8B-Instruct-Q4_K_M.gguf").unwrap(),
            ),
            model_physical_name(
                "mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf",
                digests.get("mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf").unwrap(),
            ),
        ]));

        let args_2b = create_work_args_for_target(&j, Target::Native2b);
        assert!(args_2b.contains(&"templates/usnm_qwen_2b_in".to_string()));
        assert!(args_2b.windows(2).any(|w| w == ["--batch", "2"]));
        assert!(args_2b.ends_with(&[
            format!("{}_page_jpg", j.id),
            format!("{}_qwen_json", j.id),
            model_physical_name(
                "Qwen3-VL-2B-Instruct-Q8_0.gguf",
                digests.get("Qwen3-VL-2B-Instruct-Q8_0.gguf").unwrap(),
            ),
            model_physical_name(
                "mmproj-Qwen3-VL-2B-Instruct-Q8_0.gguf",
                digests
                    .get("mmproj-Qwen3-VL-2B-Instruct-Q8_0.gguf")
                    .unwrap(),
            ),
        ]));
    }

    /// A project whose two 2B model files are to be staged in `download/ab/`, and the weights.lock
    /// that lists them.
    #[cfg(unix)]
    fn small_models(tmp: &Path) -> (Options, String) {
        let opts = Options {
            root: tmp.join("root"),
            project: tmp.join("project"),
            max_units: 1,
            target: Target::Native2b,
            model_dir: Some(tmp.join("models")),
            models: Models::Verify,
            before_opening: false,
            large_units: false,
        };
        std::fs::create_dir_all(&opts.root).unwrap();
        std::fs::create_dir_all(opts.project.join("bin")).unwrap();
        std::fs::create_dir_all(opts.project.join("download")).unwrap();
        std::fs::create_dir_all(tmp.join("models")).unwrap();
        usnm_test_support::write_executable(
            opts.project.join("bin/dir_hier_path"),
            "#!/bin/sh\necho \"download/ab/$1\"\n",
        )
        .unwrap();
        let mut lock = String::new();
        for file in Target::Native2b.model_files() {
            std::fs::write(tmp.join("models").join(file), file).unwrap();
            lock += &format!(
                "{file} https://example.invalid/m {}\n",
                sha256(file.as_bytes())
            );
        }
        (opts, lock)
    }

    #[cfg(unix)]
    async fn stage_small(opts: &Options, lock: &str, models: Models) -> anyhow::Result<()> {
        stage_shared_models_with_lock(
            &opts.project.canonicalize().unwrap(),
            &opts.root,
            opts.model_dir.as_deref(),
            opts.target,
            lock,
            models,
        )
        .await
    }

    #[tokio::test]
    #[cfg(unix)]
    async fn a_staged_model_nobody_else_can_read_is_opened_up_when_it_is_used_again() {
        use std::os::unix::fs::{MetadataExt, PermissionsExt};
        let tmp = tempfile::tempdir().unwrap();
        let (opts, lock) = small_models(tmp.path());
        stage_small(&opts, &lock, Models::Verify).await.unwrap();
        let dir = opts.project.join("download/ab");
        let name = Target::Native2b.model_files()[0];
        let file = dir.join(model_physical_name(name, &sha256(name.as_bytes())));
        let mode = |path: &Path| std::fs::metadata(path).unwrap().mode() & 0o7777;
        let set = |path: &Path, mode| {
            std::fs::set_permissions(path, std::fs::Permissions::from_mode(mode)).unwrap()
        };
        let stamp = |path: &Path| Stamp::of_path(path).unwrap();

        for models in [Models::Verify, Models::Prechecked] {
            let inode = std::fs::metadata(&file).unwrap().ino();
            set(&file, 0o600);
            set(&dir, 0o700);
            stage_small(&opts, &lock, models).await.unwrap();
            assert_eq!((mode(&file), mode(&dir)), (0o644, 0o755), "{models:?}");
            // Opened up in place, and the record is of the file as it is now.
            assert_eq!(std::fs::metadata(&file).unwrap().ino(), inode);
            let recorded = checked_models(&opts.root);
            let physical = file.file_name().unwrap().to_str().unwrap();
            assert_eq!(recorded.get(physical), stamp(&file).as_ref());
        }

        // Modes that are wide enough stay as they are, so the recorded stamps stay good.
        let before = stamp(&file);
        stage_small(&opts, &lock, Models::Verify).await.unwrap();
        stage_small(&opts, &lock, Models::Prechecked).await.unwrap();
        assert_eq!(stamp(&file), before);
    }

    #[test]
    #[cfg(unix)]
    fn a_second_model_check_waits_for_the_first() {
        let tmp = tempfile::tempdir().unwrap();
        let (opts, lock) = small_models(tmp.path());
        let first = wait_for_lock(&opts.project.join(MODELS_LOCK)).unwrap();
        let (sent, done) = std::sync::mpsc::channel();
        let download = opts.project.join("download/ab");
        let second = std::thread::spawn(move || {
            let result = tokio::runtime::Runtime::new()
                .unwrap()
                .block_on(stage_shared_models_alone(&opts, &lock));
            sent.send(()).unwrap();
            result
        });
        assert!(done
            .recv_timeout(std::time::Duration::from_millis(300))
            .is_err());
        assert!(!download.exists());
        drop(first);
        second.join().unwrap().unwrap();
        assert_eq!(std::fs::read_dir(download).unwrap().count(), 2);
    }

    #[test]
    #[cfg(unix)]
    fn checks_recorded_at_the_same_time_are_all_kept() {
        let tmp = tempfile::tempdir().unwrap();
        let root = tmp.path();
        std::fs::write(root.join("model"), "x").unwrap();
        let stamp = Stamp::of_path(&root.join("model")).unwrap();
        std::thread::scope(|scope| {
            for i in 0..16 {
                let stamp = stamp.clone();
                scope.spawn(move || record_checked(root, &format!("model-{i}"), stamp));
            }
        });
        assert_eq!(checked_models(root).len(), 16);
    }

    #[tokio::test]
    #[cfg(unix)]
    async fn stage_shared_models_stages_verified_gguf_and_rejects_mismatch() {
        let tmp = tempfile::tempdir().unwrap();
        let project = tmp.path().join("project");
        let bin_dir = project.join("bin");
        let download_dir = project.join("download");
        let model_dir = tmp.path().join("models");
        std::fs::create_dir_all(&bin_dir).unwrap();
        std::fs::create_dir_all(&download_dir).unwrap();
        std::fs::create_dir_all(&model_dir).unwrap();
        let root = tmp.path().join("root");
        std::fs::create_dir_all(&root).unwrap();

        let dir_hier = bin_dir.join("dir_hier_path");
        usnm_test_support::write_executable(&dir_hier, "#!/bin/sh\necho \"download/$1\"\n")
            .unwrap();

        let gguf_8b = b"synthetic-8b-gguf";
        let mmproj_8b = b"synthetic-8b-mmproj";
        let gguf_2b = b"synthetic-2b-gguf";
        let mmproj_2b = b"synthetic-2b-mmproj";
        std::fs::write(model_dir.join("Qwen3VL-8B-Instruct-Q4_K_M.gguf"), gguf_8b).unwrap();
        std::fs::write(
            model_dir.join("mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf"),
            mmproj_8b,
        )
        .unwrap();
        std::fs::write(model_dir.join("Qwen3-VL-2B-Instruct-Q8_0.gguf"), gguf_2b).unwrap();
        std::fs::write(
            model_dir.join("mmproj-Qwen3-VL-2B-Instruct-Q8_0.gguf"),
            mmproj_2b,
        )
        .unwrap();

        // Embedded weights.lock rejects synthetic test bytes whose SHA-256 differs from production.
        let err = stage_shared_models_with_lock(
            &project,
            &root,
            Some(&model_dir),
            Target::Native8b,
            EMBEDDED_WEIGHTS_LOCK,
            Models::Verify,
        )
        .await
        .unwrap_err();
        assert!(format!("{err:#}").contains("sha256 mismatch"));

        // Matching lock stages both 8B and 2B sticky files into download/ under digest-qualified names.
        let sha_8b = sha256(gguf_8b);
        let sha_8b_mm = sha256(mmproj_8b);
        let sha_2b = sha256(gguf_2b);
        let sha_2b_mm = sha256(mmproj_2b);
        let lock = format!(
            "Qwen3VL-8B-Instruct-Q4_K_M.gguf https://example.invalid/8b.gguf {sha_8b}\n\
             mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf https://example.invalid/8b.mmproj {sha_8b_mm}\n\
             Qwen3-VL-2B-Instruct-Q8_0.gguf https://example.invalid/2b.gguf {sha_2b}\n\
             mmproj-Qwen3-VL-2B-Instruct-Q8_0.gguf https://example.invalid/2b.mmproj {sha_2b_mm}\n",
        );
        stage_shared_models_with_lock(
            &project,
            &root,
            Some(&model_dir),
            Target::Native8b,
            &lock,
            Models::Verify,
        )
        .await
        .unwrap();
        assert_eq!(
            std::fs::read(download_dir.join(model_physical_name(
                "Qwen3VL-8B-Instruct-Q4_K_M.gguf",
                &sha_8b
            )))
            .unwrap(),
            gguf_8b
        );
        assert_eq!(
            std::fs::read(download_dir.join(model_physical_name(
                "mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf",
                &sha_8b_mm
            )))
            .unwrap(),
            mmproj_8b
        );

        stage_shared_models_with_lock(
            &project,
            &root,
            Some(&model_dir),
            Target::Native2b,
            &lock,
            Models::Verify,
        )
        .await
        .unwrap();
        assert_eq!(
            std::fs::read(download_dir.join(model_physical_name(
                "Qwen3-VL-2B-Instruct-Q8_0.gguf",
                &sha_2b
            )))
            .unwrap(),
            gguf_2b
        );
        assert_eq!(
            std::fs::read(download_dir.join(model_physical_name(
                "mmproj-Qwen3-VL-2B-Instruct-Q8_0.gguf",
                &sha_2b_mm
            )))
            .unwrap(),
            mmproj_2b
        );

        // A submission after a verifying run needs neither hashing nor the source, and a missing
        // or truncated file is an error rather than a copy.
        stage_shared_models_with_lock(
            &project,
            &root,
            Some(&model_dir),
            Target::Native2b,
            &lock,
            Models::Prechecked,
        )
        .await
        .unwrap();
        let staged = download_dir.join(model_physical_name(
            "Qwen3-VL-2B-Instruct-Q8_0.gguf",
            &sha_2b,
        ));
        std::fs::write(&staged, &gguf_2b[..gguf_2b.len() - 1]).unwrap();
        let err = stage_shared_models_with_lock(
            &project,
            &root,
            Some(&model_dir),
            Target::Native2b,
            &lock,
            Models::Prechecked,
        )
        .await
        .unwrap_err();
        assert!(format!("{err:#}").contains("--models-only"));
        std::fs::remove_file(&staged).unwrap();
        assert!(stage_shared_models_with_lock(
            &project,
            &root,
            Some(&model_dir),
            Target::Native2b,
            &lock,
            Models::Prechecked
        )
        .await
        .is_err());
        stage_shared_models_with_lock(
            &project,
            &root,
            Some(&model_dir),
            Target::Native2b,
            &lock,
            Models::Verify,
        )
        .await
        .unwrap();

        // Existing verified downloads are reused in place without reading/copying from model_dir.
        std::fs::remove_dir_all(&model_dir).unwrap();
        stage_shared_models_with_lock(
            &project,
            &root,
            Some(&model_dir),
            Target::Native2b,
            &lock,
            Models::Verify,
        )
        .await
        .unwrap();

        // When no work is pending (empty units directory or max_units == 0), run_with_lock
        // does not stage models at all.
        let campaign_root = tmp.path().join("campaign");
        std::fs::create_dir_all(units(&campaign_root)).unwrap();
        let empty_summary = run_with_lock(
            &Options {
                root: campaign_root,
                project: project.clone(),
                max_units: 10,
                target: Target::Native8b,
                model_dir: Some(tmp.path().join("nonexistent-models")),
                models: Models::Verify,
                before_opening: false,
                large_units: false,
            },
            &lock,
        )
        .await
        .unwrap();
        assert_eq!(empty_summary.submitted, 0);
    }

    /// A project with one staged target's synthetic models, and the lock that names them.
    #[cfg(unix)]
    async fn staged_2b(tmp: &Path) -> (PathBuf, PathBuf, String, Vec<PathBuf>) {
        let project = tmp.join("project");
        let root = tmp.join("root");
        let model_dir = tmp.join("models");
        for dir in [
            &project.join("bin"),
            &project.join("download"),
            &root,
            &model_dir,
        ] {
            std::fs::create_dir_all(dir).unwrap();
        }
        usnm_test_support::write_executable(
            project.join("bin/dir_hier_path"),
            "#!/bin/sh\necho \"download/$1\"\n",
        )
        .unwrap();
        let mut lock = String::new();
        let mut staged = Vec::new();
        for file in Target::Native2b.model_files() {
            let bytes = format!("synthetic {file}");
            std::fs::write(model_dir.join(file), &bytes).unwrap();
            let sha = sha256(bytes.as_bytes());
            lock.push_str(&format!("{file} https://example.invalid/{file} {sha}\n"));
            staged.push(
                project
                    .join("download")
                    .join(model_physical_name(file, &sha)),
            );
        }
        stage_shared_models_with_lock(
            &project,
            &root,
            Some(&model_dir),
            Target::Native2b,
            &lock,
            Models::Verify,
        )
        .await
        .unwrap();
        // The submitting container may not have the sources at all.
        std::fs::remove_dir_all(&model_dir).unwrap();
        (project, root, lock, staged)
    }

    #[cfg(unix)]
    async fn prechecked(project: &Path, root: &Path, lock: &str) -> anyhow::Result<()> {
        stage_shared_models_with_lock(
            project,
            root,
            None,
            Target::Native2b,
            lock,
            Models::Prechecked,
        )
        .await
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_recorded_check_stands_until_the_file_changes() {
        let tmp = tempfile::tempdir().unwrap();
        let (project, root, lock, staged) = staged_2b(tmp.path()).await;
        let record = root.join(CHECKED_FILE);
        let recorded = std::fs::read(&record).unwrap();
        prechecked(&project, &root, &lock).await.unwrap();
        assert_eq!(std::fs::read(&record).unwrap(), recorded);

        // Other bytes of the same size with the old mtime put back: the ctime gives them away.
        let good = std::fs::read(&staged[0]).unwrap();
        let mtime = std::fs::metadata(&staged[0]).unwrap().modified().unwrap();
        let bad = vec![b'x'; good.len()];
        let write_in_place = |bytes: &[u8]| {
            std::fs::write(&staged[0], bytes).unwrap();
            std::fs::File::options()
                .write(true)
                .open(&staged[0])
                .unwrap()
                .set_modified(mtime)
                .unwrap();
        };
        write_in_place(&bad);
        let err = prechecked(&project, &root, &lock).await.unwrap_err();
        assert!(format!("{err:#}").contains("--models-only"), "{err:#}");
        assert_eq!(std::fs::read(&record).unwrap(), recorded);

        // The right bytes again: hashed once, and that check is then the recorded one.
        write_in_place(&good);
        prechecked(&project, &root, &lock).await.unwrap();
        let second = std::fs::read(&record).unwrap();
        assert_ne!(second, recorded);

        // A replacement has another inode.
        let copy = staged[0].with_extension("copy");
        std::fs::write(&copy, &bad).unwrap();
        std::fs::rename(&copy, &staged[0]).unwrap();
        assert!(prechecked(&project, &root, &lock).await.is_err());

        // Shows that a matching record is what spares the read: these bytes are wrong.
        let physical = staged[0].file_name().unwrap().to_str().unwrap();
        record_checked(
            &root,
            physical,
            Stamp::of(&std::fs::metadata(&staged[0]).unwrap()),
        );
        prechecked(&project, &root, &lock).await.unwrap();
        // The full check reads them whatever is on record.
        assert!(stage_shared_models_with_lock(
            &project,
            &root,
            None,
            Target::Native2b,
            &lock,
            Models::Verify
        )
        .await
        .is_err());
    }

    #[cfg(unix)]
    #[test]
    fn a_file_that_changes_while_it_is_hashed_is_an_error() {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("model");
        std::fs::write(&path, b"good").unwrap();
        let (digest, stamp) = hash_and_stamp(&path).unwrap();
        assert_eq!(digest, sha256(b"good"));
        assert!(stamp.is_some());
        // Another file takes its place after the read; then the file itself is written to.
        let other = tmp.path().join("other");
        std::fs::write(&other, b"evil").unwrap();
        let replace = || std::fs::rename(&other, &path).unwrap();
        let rewrite = || std::fs::write(&path, b"longer").unwrap();
        for change in [&replace as &dyn Fn(), &rewrite] {
            let err = hash_and_stamp_with(&path, |path| {
                let digest = sha256_file_streaming(path)?;
                change();
                Ok(digest)
            })
            .unwrap_err();
            assert!(format!("{err:#}").contains("changed while"), "{err:#}");
        }
    }

    /// Only an open makes NFS revalidate the attributes. A file that can be stat'ed and not opened
    /// tells the two apart on any file system.
    #[cfg(unix)]
    #[tokio::test]
    async fn a_recorded_check_is_compared_with_the_opened_file() {
        use std::os::unix::fs::PermissionsExt;
        let tmp = tempfile::tempdir().unwrap();
        let (project, root, lock, staged) = staged_2b(tmp.path()).await;
        std::fs::set_permissions(&staged[0], std::fs::Permissions::from_mode(0o000)).unwrap();
        if std::fs::File::open(&staged[0]).is_ok() {
            return; // root opens it all the same
        }
        let physical = staged[0].file_name().unwrap().to_str().unwrap();
        let stamp = Stamp::of(&std::fs::metadata(&staged[0]).unwrap());
        record_checked(&root, physical, stamp);
        let err = prechecked(&project, &root, &lock).await.unwrap_err();
        assert!(format!("{err:#}").contains("opening model file"), "{err:#}");
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn without_a_usable_record_the_files_are_hashed() {
        let tmp = tempfile::tempdir().unwrap();
        let (project, root, lock, staged) = staged_2b(tmp.path()).await;
        let record = root.join(CHECKED_FILE);
        for unusable in [None, Some("{"), Some("{}")] {
            std::fs::remove_file(&record).unwrap();
            if let Some(text) = unusable {
                std::fs::write(&record, text).unwrap();
            }
            prechecked(&project, &root, &lock).await.unwrap();
            assert_eq!(checked_models(&root).len(), staged.len());
        }
        // Without a record a wrong file of the right size does not pass.
        std::fs::remove_file(&record).unwrap();
        let len = std::fs::metadata(&staged[1]).unwrap().len() as usize;
        std::fs::write(&staged[1], vec![b'x'; len]).unwrap();
        assert!(prechecked(&project, &root, &lock).await.is_err());
        // One campaign's check is not another's, and a root that is not there is not made.
        let other = tmp.path().join("other");
        assert!(prechecked(&project, &other, &lock).await.is_err());
        assert!(!other.exists());
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn a_wrong_model_file_stops_the_submission_before_any_marker() {
        let tmp = tempfile::tempdir().unwrap();
        let (project, root, lock, staged) = staged_2b(tmp.path()).await;
        let quality = tmp.path().join("quality");
        crate::quality::work::tests::unit(&quality);
        let unit = units(&root).join("u");
        super::super::stage::local_unit(
            &quality.join("page.jpg"),
            &quality.join("loc.xml"),
            &unit,
            super::super::stage::tests::engine(),
            1,
            4,
            600,
            4,
        )
        .unwrap();
        crate::bundle::submit::tests::executable(
            &project.join("bin/create_work"),
            "#!/bin/sh\nprintf '%s\\n' \"$@\" >> args\n",
        );
        write_spec(&project, SHIPPED);
        let opts = Options {
            root: root.clone(),
            project: project.clone(),
            max_units: 1,
            target: Target::Native2b,
            model_dir: None,
            models: Models::Prechecked,
            before_opening: false,
            large_units: false,
        };
        let good = std::fs::read(&staged[0]).unwrap();
        std::fs::write(&staged[0], vec![b'x'; good.len()]).unwrap();
        assert!(run_with_lock(&opts, &lock).await.is_err());
        assert!(!unit.join("submitting").exists() && !unit.join("submitted").exists());
        assert!(!project.join("args").exists());

        std::fs::write(&staged[0], &good).unwrap();
        assert_eq!(run_with_lock(&opts, &lock).await.unwrap().submitted, 1);
        assert!(unit.join("submitted").is_file());
        // What a submission publishes is readable by everybody from the start, models included:
        // the submit step makes nothing in the download tree readable afterwards.
        use std::os::unix::fs::PermissionsExt;
        let mut files = 0;
        for entry in std::fs::read_dir(project.join("download")).unwrap() {
            let mode = entry.unwrap().metadata().unwrap().permissions().mode();
            assert_eq!(mode & 0o444, 0o444);
            files += 1;
        }
        assert_eq!(files, staged.len() + 2);
    }
}
