//! GPU detection: which device BOINC assigned this task, and how much memory it has free.
use crate::{
    boinc::tag,
    report::{redact_paths, redacted_tail},
    server::{find_llama_server, library_env},
};
use std::{
    fmt::Write as _,
    path::Path,
    process::{Command, Stdio},
    time::{Duration, Instant},
};
use usnm_ocr_contract::{qwen::Job, surya::Host};
use usnm_ocr_quality::slot::{resolve_slot_file, Diag};

/// Runs a short command: whether it succeeded, and its output, which ends with the exit status
/// when it did not.
fn quick(program: &str, args: &[&str], deadline: Duration) -> Result<(bool, String), String> {
    let mut child = Command::new(program)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|e| format!("{program}: {e}"))?;
    let started = Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) if started.elapsed() > deadline => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!("{program}: no answer in {}s", deadline.as_secs()));
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(50)),
            Err(e) => return Err(format!("{program}: {e}")),
        }
    }
    let out = child
        .wait_with_output()
        .map_err(|e| format!("{program}: {e}"))?;
    let mut text = String::from_utf8_lossy(&out.stdout).into_owned();
    let err = String::from_utf8_lossy(&out.stderr);
    if !err.trim().is_empty() {
        text.push_str("\n[stderr]\n");
        text.push_str(&err);
    }
    if !out.status.success() {
        let _ = write!(text, "\n[{}]", out.status);
    }
    Ok((out.status.success(), text))
}

/// One device from `llama-server --list-devices`.
#[derive(Debug, Clone, PartialEq, Eq)]
struct VulkanDevice {
    index: u32,
    name: String,
    total_mib: u64,
    free_mib: u64,
}

/// Software rasterizers Mesa and others expose as Vulkan devices; never a GPU class's device.
const SOFTWARE_VULKAN: [&str; 3] = ["llvmpipe", "lavapipe", "swiftshader"];
pub(crate) const NVIDIA_6GB_PLAN: &str = "nvidia_vulkan_6gb_8b";
/// The Intel 8B class. Its integrated GPUs run the vision projector on the CPU: on an Iris Xe
/// (Mesa ANV, i915), a capped full-resolution crop's image encoding outlasts i915's 10 s fence
/// timeout, and the reading then comes back empty (28 Nov 2026, app_version 142).
pub(crate) const INTEL_8B_PLAN: &str = "intel_vulkan_8b";
/// 5,120 MiB at a 4,096-token context, plus 384 MiB for the 8,192-token one (#968, 26 Nov 2026):
/// the 8B's KV cache is 16 MiB a layer per 4,096 tokens (8 KV heads x 128 x K and V in f16),
/// and this class offloads 24 layers. An estimate: the first canary must record the peak.
pub(crate) const NVIDIA_6GB_FREE_MIB: u64 = 5504;
pub(crate) const NVIDIA_6GB_LAYERS: u32 = 24;
/// Full offload of the 2B Q8_0 model and projector on one NVIDIA Vulkan device (#1234). The two
/// files are 2,174 MiB and the KV cache 896 MiB at the 8,192-token context (448 MiB at 4,096). The 8B Vulkan run on an RTX 2060
/// SUPER peaked about 400 MiB above its own files and cache. The floor is an estimate, not a
/// measurement: the first canary must record the 2B peak.
pub(crate) const NVIDIA_2B_PLAN: &str = "nvidia_vulkan_2b";
pub(crate) const NVIDIA_2B_FREE_MIB: u64 = 4544;
/// The native CPU class for Xiaomi-OCR-0 units (#1776), CPU-only like `mt`.
pub(crate) const XIAOMI_CPU_PLAN: &str = "mt_x08";

/// The AMD classes: the device is assigned by PCI identity, not by ordinal.
pub(crate) fn amd_plan(plan: &str) -> bool {
    plan == "amd_vulkan_8b" || plan == "amd_vulkan_x08"
}

/// Parses `  Vulkan0: Intel(R) Iris(R) Xe Graphics (TGL GT2) (7917 MiB, 7125 MiB free)` lines
/// and returns the device BOINC assigned. BOINC numbers a vendor's GPUs among themselves
/// (`gpu_device_num` for `gpu_type intel` counts Intel GPUs only), so `wanted` is an ordinal
/// among the listed hardware devices of `vendor`, not a `VulkanN` index. There is no fallback to
/// another device: one BOINC did not assign may be running another task.
fn vulkan_device(list: &str, vendor: &str, wanted: u32) -> Option<VulkanDevice> {
    let devices: Vec<VulkanDevice> = list
        .lines()
        .filter_map(|l| {
            let rest = l.trim().strip_prefix("Vulkan")?;
            let (index, rest) = rest.split_once(": ")?;
            let index: u32 = index.parse().ok()?;
            let rest = rest.strip_suffix(" MiB free)")?;
            let open = rest.rfind(" (")?;
            let (name, mem) = (&rest[..open], &rest[open + 2..]);
            let (total, free) = mem.split_once(" MiB, ")?;
            Some(VulkanDevice {
                index,
                name: name.trim().to_string(),
                total_mib: total.trim().parse().ok()?,
                free_mib: free.trim().parse().ok()?,
            })
        })
        .filter(|d| {
            let n = d.name.to_ascii_lowercase();
            let matches_vendor = if vendor == "amd" {
                n.split(|c: char| !c.is_ascii_alphanumeric())
                    .any(|word| matches!(word, "amd" | "ati" | "radeon"))
                    || n.contains("advanced micro devices")
            } else {
                n.contains(vendor)
            };
            !SOFTWARE_VULKAN.iter().any(|s| n.contains(s)) && matches_vendor
        })
        .collect();
    devices.into_iter().nth(usize::try_from(wanted).ok()?)
}

/// Bounds GPU enumeration. Cold Vulkan driver loading on a busy volunteer host can take more
/// than a minute (65 s measured for a correct NVIDIA listing, #1252), so this leaves
/// room for that instead of misreporting a slow but healthy GPU as `no_gpu`.
pub(crate) const DEVICE_PROBE_DEADLINE: Duration = Duration::from_secs(300);

#[cfg(test)]
thread_local! {
    pub(crate) static TEST_PROBE_DEADLINE: std::cell::Cell<Option<Duration>> = const { std::cell::Cell::new(None) };
    /// The program that detection runs as `nvidia-smi`.
    pub(crate) static TEST_NVIDIA_SMI: std::cell::RefCell<String> = std::cell::RefCell::new("nvidia-smi".into());
}

const PROBE_TIMEOUT: &str = "GPU device probe: no answer in";

/// Whether a probe error is the bounded deadline (a slow, cold driver load) rather than an answer.
pub(crate) fn probe_timed_out(error: &str) -> bool {
    error.starts_with(PROBE_TIMEOUT)
}

/// `llama-server --list-devices`, bounded by [`DEVICE_PROBE_DEADLINE`].
fn list_devices(server_bin: &Path) -> Result<String, String> {
    let mut cmd = Command::new(server_bin);
    cmd.arg("--list-devices");
    let out = device_probe(&mut cmd, server_bin)?;
    let mut text = String::from_utf8_lossy(&out.stdout).into_owned();
    text.push_str(&String::from_utf8_lossy(&out.stderr));
    Ok(text)
}

/// What `usnm-amd-device-map` says when OpenCL no longer lists the AMD GPU BOINC assigned.
const AMD_GPU_GONE: &str = "assigned AMD GPU not listed by OpenCL";

fn device_probe(cmd: &mut Command, server_bin: &Path) -> Result<std::process::Output, String> {
    #[cfg(test)]
    let deadline = TEST_PROBE_DEADLINE
        .with(|d| d.get())
        .unwrap_or(DEVICE_PROBE_DEADLINE);
    #[cfg(not(test))]
    let deadline = DEVICE_PROBE_DEADLINE;
    device_probe_within(cmd, server_bin, deadline)
}

/// NTSTATUS codes with which Windows ends a program whose libraries are missing, broken or
/// blocked, before any of the program's own code runs. Such a program prints nothing.
const WINDOWS_LOADER_CODES: [u32; 7] = [
    0xC000_007B, // STATUS_INVALID_IMAGE_FORMAT
    0xC000_0135, // STATUS_DLL_NOT_FOUND
    0xC000_0138, // STATUS_ORDINAL_NOT_FOUND
    0xC000_0139, // STATUS_ENTRYPOINT_NOT_FOUND
    0xC000_0142, // STATUS_DLL_INIT_FAILED
    0xC000_0428, // STATUS_INVALID_IMAGE_HASH
    0xC0E9_0002, // STATUS_SYSTEM_INTEGRITY_POLICY_VIOLATION
];

/// Whether Windows ended the program before any of its own code ran. `code` is `status.code()`.
pub(crate) fn windows_did_not_load(code: Option<i32>) -> bool {
    code.is_some_and(|c| WINDOWS_LOADER_CODES.contains(&c.cast_unsigned()))
}

/// Why one of our own programs did not start, from the failure log in lower case: `blocked` by
/// Windows, `missing` with one of its files, or `not_started` for any other cause. `None` when
/// the log names no such program. The numbers count, since Windows words its messages in the
/// computer's language. A `llama-server` that ran and could not be restarted later in the task
/// does not count: the computer can start it.
pub(crate) fn program_not_started(log: &str) -> Option<&'static str> {
    // `find_llama_server` found no file to start.
    if log.contains("llama-server binary not found in slot") {
        return Some("missing");
    }
    let line = log
        .lines()
        .find(|line| line.contains(" did not start") && !line.contains(" did not restart"))?;
    let has = |signs: &[&str]| signs.iter().any(|sign| line.contains(sign));
    Some(
        // ERROR_SYSTEM_INTEGRITY_POLICY_VIOLATION (0x11c7), the same as an NTSTATUS code, and
        // STATUS_INVALID_IMAGE_HASH.
        if has(&["(os error 4551)", "0xc0e90002", "0xc0000428"]) {
            "blocked"
        // ERROR_FILE_NOT_FOUND and STATUS_DLL_NOT_FOUND.
        } else if has(&["(os error 2)", "0xc0000135"]) {
            "missing"
        } else {
            "not_started"
        },
    )
}

/// What a probe that ended unsuccessfully reports. The exit status always comes with it: a
/// program that Windows stopped, or that crashed, often leaves stderr empty. `code` is
/// `status.code()`, and `status` prints an NTSTATUS code in hex on Windows and the signal on Unix.
fn probe_failure(
    program: &str,
    code: Option<i32>,
    status: impl std::fmt::Display,
    stderr: &str,
) -> String {
    let ended = if windows_did_not_load(code) {
        format!("{program} did not start, {status}")
    } else {
        status.to_string()
    };
    let said = redacted_tail(stderr.trim(), 1024);
    let said = if said.is_empty() {
        "no error output"
    } else {
        &said
    };
    format!("GPU device probe failed ({ended}): {said}")
}

fn device_probe_within(
    cmd: &mut Command,
    server_bin: &Path,
    deadline: Duration,
) -> Result<std::process::Output, String> {
    cmd.stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    if let Some((var, value)) = library_env(server_bin) {
        cmd.env(var, value);
    }
    // The AMD helper runs through here too, so the name comes from the command.
    let program = Path::new(cmd.get_program())
        .file_name()
        .unwrap_or_default()
        .to_string_lossy()
        .into_owned();
    // A probe that hangs in the driver must not outlive an app that is killed meanwhile.
    let mut child = crate::spawn::spawn(std::mem::replace(cmd, Command::new("")))
        .map_err(|e| format!("{program} did not start: {e}"))?;
    let started = Instant::now();
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) if started.elapsed() > deadline => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!("{PROBE_TIMEOUT} {deadline:?}"));
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(50)),
            Err(e) => return Err(e.to_string()),
        }
    }
    let out = child.wait_with_output().map_err(|e| e.to_string())?;
    if !out.status.success() {
        return Err(probe_failure(
            &program,
            out.status.code(),
            out.status,
            &String::from_utf8_lossy(&out.stderr),
        ));
    }
    Ok(out)
}

fn nvidia_smi(args: &[&str]) -> Result<(bool, String), String> {
    #[cfg(test)]
    let program = TEST_NVIDIA_SMI.with_borrow(String::clone);
    #[cfg(not(test))]
    let program = String::from("nvidia-smi");
    quick(&program, args, Duration::from_secs(10))
}

/// What an `nvidia-smi` run said, paths redacted: its output, or the error that kept it from
/// starting or answering, which names the program itself.
fn smi_answer(run: &Result<(bool, String), String>) -> String {
    match run {
        Ok((_, text)) => format!("nvidia-smi: {}", redacted_tail(text.trim(), 512)),
        Err(e) => redacted_tail(e, 512),
    }
}

/// What the NVIDIA driver itself says when Vulkan lists none of its GPUs. After an update without
/// a restart, `nvidia-smi` reports that the driver and library versions differ.
fn nvidia_driver_facts() -> String {
    let smi = nvidia_smi(&["--query-gpu=name,driver_version", "--format=csv,noheader"]);
    let mut facts = format!("{}\n", smi_answer(&smi));
    if cfg!(target_os = "linux") {
        let loaded = std::fs::read_to_string("/sys/module/nvidia/version").unwrap_or_default();
        let _ = writeln!(facts, "loaded nvidia kernel module: {}", loaded.trim());
        for dir in ["/usr/share/vulkan/icd.d", "/etc/vulkan/icd.d"] {
            let found = Path::new(dir).join("nvidia_icd.json").exists();
            let _ = writeln!(facts, "{dir}/nvidia_icd.json: {found}");
        }
    }
    facts
}

/// The assigned AMD device in `llama-server`'s own listing. The helper finds it by PCI identity,
/// but in its own process, and Windows can number the GPUs of a laptop with two vendors
/// differently for each program. So the helper also names the device, on a second line, when no
/// other device it sees has that name; that name, listed once here, is the assigned device
/// whatever its number. Without a name the numbers must agree.
fn assigned_amd_device(work: &Path, host: &Host, list: &str) -> Result<VulkanDevice, String> {
    let init = std::fs::read_to_string(work.join("init_data.xml")).map_err(|e| e.to_string())?;
    let opencl_index = tag(&init, "gpu_opencl_dev_index")
        .and_then(|s| s.parse::<u32>().ok())
        .ok_or("missing assigned OpenCL index")?;
    if host.gpu_device_num.is_none_or(|n| n < 0)
        || !host
            .gpu_type
            .as_deref()
            .is_some_and(|t| t.eq_ignore_ascii_case("ati") || t.eq_ignore_ascii_case("amd"))
    {
        return Err("missing AMD resource assignment".into());
    }
    let server = find_llama_server(work).map_err(|e| e.to_string())?;
    let dir = server.parent().ok_or("missing Vulkan bundle directory")?;
    let helper = resolve_slot_file(
        work,
        if cfg!(windows) {
            "usnm-amd-device-map.exe"
        } else {
            "usnm-amd-device-map"
        },
    );
    let out = device_probe(
        Command::new(helper).arg(dir).arg(opencl_index.to_string()),
        &server,
    )?;
    let text = std::str::from_utf8(&out.stdout)
        .map_err(|e| e.to_string())?
        .trim();
    let mut lines = text.lines();
    let index = lines
        .next()
        .and_then(|s| s.trim().strip_prefix("Vulkan"))
        .and_then(|s| s.parse::<u32>().ok())
        .ok_or("invalid PCI device mapping")?;
    let name = lines.next().map(str::trim).filter(|n| !n.is_empty());
    let matches: Vec<_> = (0..256)
        .map_while(|n| vulkan_device(list, "amd", n))
        .filter(|d| name.map_or(d.index == index, |n| d.name == n))
        .collect();
    if matches.len() != 1 {
        return Err(format!(
            "PCI-verified AMD device Vulkan{index} ({}) missing or duplicated in Vulkan listing",
            name.unwrap_or("name not unique")
        ));
    }
    Ok(matches[0].clone())
}

/// The free device memory (MiB) the job's model needs on this Vulkan device, or why no amount
/// of it would do. `None` for a job with no models.
fn vulkan_need(gpu: &GpuState, job: &Job) -> Option<Result<u64, String>> {
    if let Some(error) = &gpu.probe_error {
        return Some(Err(format!("Vulkan plan class assigned, but {error}")));
    }
    if gpu.vulkan_device.is_none() {
        return Some(Err(
            "Vulkan plan class assigned, but llama-server lists no hardware Vulkan device"
                .to_string(),
        ));
    }
    Some(Ok(if gpu.partial_offload {
        // Native manifests may also list the CPU class's 2B payload.
        let mut candidates = job
            .engine
            .models
            .iter()
            .filter(|m| m.min_gpu_mb > 0 || m.name.contains("8b"));
        let reviewed = candidates.next().is_some_and(|model| {
            model.name == "qwen3-vl-8b-q4km"
                && model.min_gpu_mb == 7000
                && model.file == "Qwen3VL-8B-Instruct-Q4_K_M.gguf"
                && model.mmproj == "mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf"
        }) && candidates.next().is_none();
        if !reviewed {
            return Some(Err(
                "NVIDIA 6 GB profile requires one unambiguous reviewed 8B Q4_K_M model".into(),
            ));
        }
        NVIDIA_6GB_FREE_MIB
    } else if gpu.nvidia_2b {
        // Native manifests also list the 8B payload; this class reads only with the 2B one,
        // chosen as `resolve_model` chooses it.
        let mut candidates = job
            .engine
            .models
            .iter()
            .filter(|m| m.min_gpu_mb == 0 || m.name.contains("2b"));
        let reviewed = candidates.next().is_some_and(|model| {
            model.name == "qwen3-vl-2b-q8"
                && model.min_gpu_mb == 0
                && model.file == "Qwen3-VL-2B-Instruct-Q8_0.gguf"
                && model.mmproj == "mmproj-Qwen3-VL-2B-Instruct-Q8_0.gguf"
        }) && candidates.next().is_none();
        if !reviewed {
            return Some(Err(
                "NVIDIA 2B profile requires one unambiguous reviewed 2B Q8_0 model".into(),
            ));
        }
        NVIDIA_2B_FREE_MIB
    } else if let Some(pinned) = job.pinned_model() {
        // A pinned unit reads with that model alone, so it needs only that model's memory.
        u64::from(pinned.min_gpu_mb)
    } else {
        job.engine
            .models
            .iter()
            .map(|m| u64::from(m.min_gpu_mb))
            .max()?
    }))
}

/// Why a Vulkan unit can't run on this host, if it can't: no hardware device, or less free
/// device memory than the job's largest model needs (#786).
pub(crate) fn vulkan_refusal(gpu: &GpuState, job: &Job) -> Option<String> {
    let need = match vulkan_need(gpu, job)? {
        Ok(need) => need,
        Err(reason) => return Some(reason),
    };
    match gpu.free_mb {
        Some(free) if free < need => Some(format!(
            "Vulkan device has {free} MiB free; the model needs {need} MiB"
        )),
        None if gpu.partial_offload => {
            Some("NVIDIA 6 GB profile requires known free GPU memory".into())
        }
        None if gpu.nvidia_2b => Some("NVIDIA 2B profile requires known free GPU memory".into()),
        _ => None,
    }
}

/// The free and the needed memory (MiB) when all that [`vulkan_refusal`] has against this card
/// is that other programs use it now: the card's `total_mb` would be enough. A card that is too
/// small, or whose size is unknown, is not busy.
pub(crate) fn vulkan_busy(gpu: &GpuState, job: &Job, total_mb: Option<u64>) -> Option<(u64, u64)> {
    let need = vulkan_need(gpu, job)?.ok()?;
    let free = gpu.free_mb?;
    (free < need && total_mb? >= need).then_some((free, need))
}

#[derive(Debug, Clone)]
pub(crate) struct GpuState {
    pub(crate) cuda_device: Option<u32>,
    /// The `VulkanN` ordinal of the assigned device, as `llama-server --list-devices` names it and
    /// `--device` takes it (#786).
    pub(crate) vulkan_device: Option<u32>,
    pub(crate) free_mb: Option<u64>,
    pub(crate) used_before_mb: Option<u64>,
    pub(crate) use_gpu: bool,
    pub(crate) partial_offload: bool,
    /// Run the vision projector on the CPU (`--no-mmproj-offload`): the NVIDIA 6 GB profile, for
    /// memory, and the Intel 8B class, for i915's fence timeout. The model's layers stay as
    /// `partial_offload` sets them.
    pub(crate) cpu_projector: bool,
    /// The NVIDIA Vulkan 2B class: one reviewed 2B model and at least [`NVIDIA_2B_FREE_MIB`] free.
    pub(crate) nvidia_2b: bool,
    pub(crate) device_label: String,
    /// Why the GPU could not be looked up, paths redacted, as the end of "... plan class assigned,
    /// but": `llama-server` or `nvidia-smi` gave no list, or the assigned AMD GPU was not
    /// identified. `None` when the lookup worked, whatever it found.
    pub(crate) probe_error: Option<String>,
    /// The device probe hit its deadline without answering, so the GPU is unknown, not absent.
    pub(crate) probe_timed_out: bool,
    /// BOINC assigned an NVIDIA or AMD GPU and the listing worked, but that GPU is not in it.
    pub(crate) driver_missing: bool,
}

pub(crate) fn detect_gpu(work: &Path, host: &mut Host, diag: &mut Diag) -> GpuState {
    let mut body = String::new();
    let plan = host.plan_class.as_deref().unwrap_or("");
    let gpu_type = host.gpu_type.as_deref().unwrap_or("");

    if plan == "mt" || plan == "docker_mt" || plan == "cpu" || plan == XIAOMI_CPU_PLAN {
        let _ = writeln!(body, "CPU-only plan class ({plan})");
        diag.section("gpu", &body, 1024);
        return GpuState {
            cuda_device: None,
            vulkan_device: None,
            free_mb: None,
            used_before_mb: None,
            use_gpu: false,
            partial_offload: false,
            cpu_projector: false,
            nvidia_2b: false,
            device_label: "cpu".into(),
            probe_error: None,
            probe_timed_out: false,
            driver_missing: false,
        };
    }

    if plan.contains("vulkan") {
        // No CPU fallback inside a GPU class: without a hardware Vulkan device the GPU is
        // `None` and the unit ends `no_gpu` (#786).
        let devices = find_llama_server(work)
            .map_err(|e| format!("{e:#}"))
            .and_then(|bin| list_devices(&bin));
        let wanted = if (plan == NVIDIA_6GB_PLAN || plan == NVIDIA_2B_PLAN)
            && (!gpu_type.eq_ignore_ascii_case("nvidia") || host.gpu_device_num.is_none())
        {
            None
        } else {
            u32::try_from(host.gpu_device_num.unwrap_or(0)).ok()
        };
        let mut probe_timeout = false;
        let mut driver_missing = false;
        let mut probe_error = None;
        let (vulkan_device, free_mb) = match &devices {
            Ok(text) => {
                let _ = writeln!(body, "llama-server --list-devices:\n{}", text.trim());
                let vendor = if plan.contains("intel") {
                    "intel"
                } else if plan.contains("nvidia") {
                    "nvidia"
                } else if amd_plan(plan) {
                    "amd"
                } else {
                    "unsupported-vulkan-vendor"
                };
                let selected = if amd_plan(plan) {
                    match assigned_amd_device(work, host, text) {
                        Ok(d) => Some(d),
                        Err(error) => {
                            probe_timeout = probe_timed_out(&error);
                            driver_missing = error.contains(AMD_GPU_GONE);
                            let _ = writeln!(body, "AMD PCI identity mapping refused: {error}");
                            probe_error = Some(format!(
                                "the assigned AMD GPU was not identified: {}",
                                redact_paths(&error)
                            ));
                            None
                        }
                    }
                } else {
                    wanted.and_then(|ordinal| vulkan_device(text, vendor, ordinal))
                };
                match selected {
                    Some(d) => {
                        host.gpu = Some(d.name.chars().take(64).collect());
                        host.gpu_mem_total_mib = Some(d.total_mib);
                        (Some(d.index), Some(d.free_mib))
                    }
                    None => {
                        let _ = writeln!(body, "no hardware Vulkan device");
                        // The assigned one: another NVIDIA GPU may still be listed.
                        if vendor == "nvidia" && wanted.is_some() {
                            driver_missing = true;
                            body.push_str(&nvidia_driver_facts());
                        }
                        (None, None)
                    }
                }
            }
            Err(e) => {
                probe_timeout = probe_timed_out(e);
                let _ = writeln!(body, "listing Vulkan devices failed: {e}");
                probe_error = Some(format!(
                    "llama-server gave no device list: {}",
                    redact_paths(e)
                ));
                (None, None)
            }
        };
        let _ = writeln!(body, "Vulkan via plan_class, device {vulkan_device:?}");
        let partial_offload = plan == NVIDIA_6GB_PLAN;
        let cpu_projector = partial_offload || plan == INTEL_8B_PLAN;
        let nvidia_2b = plan == NVIDIA_2B_PLAN;
        if partial_offload {
            let _ = writeln!(
                body,
                "NVIDIA 6 GB profile: {NVIDIA_6GB_LAYERS} GPU layers, CPU projector, \
                 minimum {NVIDIA_6GB_FREE_MIB} MiB free GPU memory"
            );
        }
        if plan == INTEL_8B_PLAN {
            let _ = writeln!(body, "Intel 8B profile: full offload, CPU projector");
        }
        if nvidia_2b {
            let _ = writeln!(
                body,
                "NVIDIA 2B profile: full offload, minimum {NVIDIA_2B_FREE_MIB} MiB free GPU memory"
            );
        }
        diag.section("gpu", &body, 2048);
        return GpuState {
            cuda_device: None,
            vulkan_device,
            free_mb,
            used_before_mb: None,
            use_gpu: vulkan_device.is_some(),
            partial_offload,
            cpu_projector,
            nvidia_2b,
            device_label: "vulkan".into(),
            probe_error,
            probe_timed_out: probe_timeout,
            driver_missing,
        };
    }

    // Check NVIDIA via nvidia-smi.
    let smi = nvidia_smi(&[
        "--query-gpu=index,name,memory.total,memory.free,memory.used,driver_version",
        "--format=csv,noheader,nounits",
    ]);
    if let Ok((true, out)) = &smi {
        let _ = writeln!(body, "nvidia-smi:\n{}", out.trim());
        let lines: Vec<&str> = out.lines().filter(|l| !l.trim().is_empty()).collect();
        if !lines.is_empty() {
            let wanted = u32::try_from(host.gpu_device_num.unwrap_or(0)).unwrap_or(0);
            let chosen = lines
                .iter()
                .find_map(|l| {
                    let i: u32 = l.split(',').next()?.trim().parse().ok()?;
                    (i == wanted).then_some((i, *l))
                })
                .or_else(|| {
                    let i: u32 = lines[0].split(',').next()?.trim().parse().ok()?;
                    Some((i, lines[0]))
                });
            if let Some((idx, line)) = chosen {
                let parts: Vec<&str> = line.split(',').map(str::trim).collect();
                host.gpu = parts.get(1).map(|s| s.chars().take(64).collect());
                host.gpu_mem_total_mib = parts.get(2).and_then(|s| s.parse().ok());
                host.gpu_driver = parts.get(5).map(|s| s.chars().take(32).collect());
                let free_mb = parts.get(3).and_then(|s| s.parse().ok());
                let used_before_mb = parts.get(4).and_then(|s| s.parse().ok());
                diag.section("gpu", &body, 2048);
                return GpuState {
                    cuda_device: Some(idx),
                    vulkan_device: None,
                    free_mb,
                    used_before_mb,
                    use_gpu: true,
                    partial_offload: false,
                    cpu_projector: false,
                    nvidia_2b: false,
                    device_label: "cuda".into(),
                    probe_error: None,
                    probe_timed_out: false,
                    driver_missing: false,
                };
            }
        }
    }

    if plan.contains("apple_gpu")
        || plan.contains("metal")
        || gpu_type.eq_ignore_ascii_case("apple")
        || gpu_type.eq_ignore_ascii_case("apple_gpu")
    {
        let _ = writeln!(body, "Apple Metal active via plan_class/gpu_type");
        diag.section("gpu", &body, 1024);
        return GpuState {
            cuda_device: None,
            vulkan_device: None,
            free_mb: None,
            used_before_mb: None,
            use_gpu: true,
            partial_offload: false,
            cpu_projector: false,
            nvidia_2b: false,
            device_label: "metal".into(),
            probe_error: None,
            probe_timed_out: false,
            driver_missing: false,
        };
    }

    // Only a CUDA class needs `nvidia-smi`. A Mac, for example, has none, and that is no fault.
    let probe_error = (plan.contains("cuda") && !matches!(smi, Ok((true, _))))
        .then(|| format!("listing NVIDIA GPUs failed: {}", smi_answer(&smi)));
    if let Some(error) = &probe_error {
        let _ = writeln!(body, "{error}");
    }
    let _ = writeln!(body, "running on CPU");
    diag.section("gpu", &body, 1024);
    GpuState {
        cuda_device: None,
        vulkan_device: None,
        free_mb: None,
        used_before_mb: None,
        use_gpu: false,
        partial_offload: false,
        cpu_projector: false,
        nvidia_2b: false,
        device_label: "cpu".into(),
        probe_error,
        probe_timed_out: false,
        driver_missing: false,
    }
}

pub(crate) fn gpu_used_mib(dev: u32) -> Option<u64> {
    let (ok, out) = quick(
        "nvidia-smi",
        &[
            &format!("--id={dev}"),
            "--query-gpu=memory.used",
            "--format=csv,noheader,nounits",
        ],
        Duration::from_secs(5),
    )
    .ok()?;
    if !ok {
        return None;
    }
    out.lines().next()?.trim().parse().ok()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::boinc::boinc_info;
    #[cfg(unix)]
    use crate::test_support::write_qwen_unit;

    #[test]
    fn apple_gpu_plan_class_and_gpu_type_enable_metal() {
        let tmp = tempfile::tempdir().unwrap();
        let slot = tmp.path().join("slot");
        std::fs::create_dir_all(&slot).unwrap();
        std::fs::write(
            slot.join("init_data.xml"),
            "<app_init_data><plan_class>apple_gpu_8b</plan_class><gpu_type>apple_gpu</gpu_type></app_init_data>",
        )
        .unwrap();
        let mut host = Host::default();
        let mut diag = Diag::new();
        boinc_info(&slot, &mut host, &mut diag);
        let gpu = detect_gpu(&slot, &mut host, &mut diag);
        assert!(gpu.use_gpu);
        assert_eq!(gpu.device_label, "metal");
    }

    #[test]
    fn vulkan_device_list_skips_software_devices() {
        let list = "load_backend: loaded Vulkan backend\nAvailable devices:\n  Vulkan0: llvmpipe (LLVM 19.1.7, 256 bits) (15834 MiB, 15000 MiB free)\n  Vulkan1: Intel(R) Iris(R) Xe Graphics (TGL GT2) (7917 MiB, 7125 MiB free)\n";
        let d = vulkan_device(list, "intel", 0).unwrap();
        assert_eq!(d.index, 1);
        assert_eq!(d.name, "Intel(R) Iris(R) Xe Graphics (TGL GT2)");
        assert_eq!((d.total_mib, d.free_mib), (7917, 7125));
        let soft = "  Vulkan0: llvmpipe (LLVM 19.1.7, 256 bits) (1 MiB, 1 MiB free)";
        assert!(vulkan_device(soft, "", 0).is_none());
        let two = "  Vulkan0: Intel(R) Arc(TM) A770 Graphics (16384 MiB, 16000 MiB free)\n  Vulkan1: Intel(R) UHD Graphics 770 (7000 MiB, 6500 MiB free)";
        assert_eq!(vulkan_device(two, "intel", 1).unwrap().index, 1);
        // No fallback to an unassigned device.
        assert!(vulkan_device(two, "intel", 5).is_none());
        // BOINC's Intel device 0 is the first Intel device, not Vulkan0.
        let mixed = "  Vulkan0: NVIDIA GeForce RTX 3060 (12288 MiB, 11000 MiB free)\n  Vulkan1: Intel(R) Iris(R) Xe Graphics (TGL GT2) (7917 MiB, 7125 MiB free)";
        assert_eq!(vulkan_device(mixed, "intel", 0).unwrap().index, 1);
        assert!(vulkan_device(mixed, "intel", 1).is_none());
        assert_eq!(vulkan_device(mixed, "nvidia", 0).unwrap().index, 0);
        assert!(vulkan_device(mixed, "nvidia", 1).is_none());
        assert!(vulkan_device("no devices", "intel", 0).is_none());
    }

    #[cfg(unix)]
    fn fake_llama_server(slot: &Path, listing: &str) {
        let bin = slot.join("llama-server");
        usnm_test_support::write_executable(
            &bin,
            format!("#!/bin/sh\nprintf '%s\\n' '{listing}'\n"),
        )
        .unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn device_probe_waits_for_slow_enumeration_but_kills_a_hung_one() {
        let tmp = tempfile::tempdir().unwrap();
        let bin = tmp.path().join("llama-server");
        usnm_test_support::write_executable(&bin, "#!/bin/sh\nsleep \"$1\"\necho Vulkan0\n")
            .unwrap();
        let out = device_probe_within(Command::new(&bin).arg("1"), &bin, Duration::from_secs(10))
            .unwrap();
        assert_eq!(String::from_utf8_lossy(&out.stdout).trim(), "Vulkan0");
        let started = Instant::now();
        let err = device_probe_within(
            Command::new(&bin).arg("30"),
            &bin,
            Duration::from_millis(300),
        )
        .unwrap_err();
        assert_eq!(err, "GPU device probe: no answer in 300ms");
        assert!(probe_timed_out(&err));
        assert!(!probe_timed_out("GPU device probe failed: no device"));
        assert!(started.elapsed() < Duration::from_secs(10));
        assert!(DEVICE_PROBE_DEADLINE > Duration::from_secs(65));
        assert!(DEVICE_PROBE_DEADLINE <= crate::server::LOAD_DEADLINE);
    }

    #[test]
    fn a_failed_probe_names_its_exit_status_and_says_when_windows_never_started_it() {
        let failure = |code: u32, status: &str, stderr: &str| {
            probe_failure("llama-server.exe", Some(code.cast_signed()), status, stderr)
        };
        // As std prints them on Windows: hex from 0x80000000 up, decimal below.
        for code in WINDOWS_LOADER_CODES {
            let status = format!("exit code: {code:#x}");
            #[cfg(windows)]
            {
                use std::os::windows::process::ExitStatusExt as _;
                let real = std::process::ExitStatus::from_raw(code);
                assert_eq!(real.to_string(), status);
                assert_eq!(real.code(), Some(code.cast_signed()));
            }
            assert_eq!(
                failure(code, &status, " \r\n"),
                format!(
                    "GPU device probe failed (llama-server.exe did not start, {status}): \
                     no error output"
                )
            );
        }
        let why = |code: u32| {
            let status = format!("exit code: {code:#x}");
            program_not_started(&failure(code, &status, "").to_lowercase())
        };
        assert_eq!(why(0xC0E9_0002), Some("blocked"));
        assert_eq!(why(0xC000_0428), Some("blocked"));
        assert_eq!(why(0xC000_0135), Some("missing"));
        assert_eq!(why(0xC000_0142), Some("not_started"));
        assert_eq!(why(0xC000_0005), None);
        // As `spawn` fails on Windows, whose message is in the computer's language.
        for (error, expected) in [
            ("blokkert denne filen. (os error 4551)", "blocked"),
            ("die datei nicht finden. (os error 2)", "missing"),
            ("(os error 225)", "not_started"),
        ] {
            let log = format!("gpus: 0\nprobe: llama-server.exe did not start: {error}\nend");
            assert_eq!(program_not_started(&log), Some(expected), "{error}");
        }
        // The program ran earlier in this task, so the computer can start it.
        let log = "restart 1/2 after: llama-server did not restart: llama-server did not start: \
                   spawning .../llama-server.exe: weg (os error 2)";
        assert_eq!(program_not_started(log), None);
        // An access violation comes from a program that ran.
        assert_eq!(
            failure(0xC000_0005, "exit code: 0xc0000005", ""),
            "GPU device probe failed (exit code: 0xc0000005): no error output"
        );
        assert_eq!(
            failure(1, "exit code: 1", "no backend\r\n"),
            "GPU device probe failed (exit code: 1): no backend"
        );
    }

    #[cfg(unix)]
    #[test]
    fn a_probe_that_fails_reports_its_exit_status_signal_or_start_error() {
        let tmp = tempfile::tempdir().unwrap();
        let bin = tmp.path().join("llama-server");
        let probe = || {
            device_probe_within(&mut Command::new(&bin), &bin, Duration::from_secs(10)).unwrap_err()
        };
        for (script, expected) in [
            (
                "exit 3",
                "GPU device probe failed (exit status: 3): no error output",
            ),
            (
                "kill -KILL $$",
                "GPU device probe failed (signal: 9 (SIGKILL)): no error output",
            ),
            (
                "echo 'no backend in /home/alice/boinc/x' >&2; exit 1",
                "GPU device probe failed (exit status: 1): no backend in .../x",
            ),
        ] {
            usnm_test_support::write_executable(&bin, format!("#!/bin/sh\n{script}\n")).unwrap();
            let error = probe();
            assert_eq!(error, expected);
            assert!(!probe_timed_out(&error));
        }
        // Not executable, so it cannot be started at all.
        std::fs::remove_file(&bin).unwrap();
        std::fs::write(&bin, "").unwrap();
        let error = probe();
        assert!(
            error.starts_with("llama-server did not start: ") && error.contains("os error 13"),
            "{error}"
        );
        assert!(!probe_timed_out(&error));
    }

    /// The helper runs through the same probe as `llama-server`, which works here and must not be
    /// blamed.
    #[cfg(unix)]
    #[test]
    fn a_failed_amd_helper_is_named_and_is_the_reason_for_refusing() {
        let tmp = tempfile::tempdir().unwrap();
        let slot = tmp.path();
        let job = write_qwen_unit(slot);
        std::fs::write(slot.join("init_data.xml"), "<app_init_data><plan_class>amd_vulkan_8b</plan_class><gpu_type>ATI</gpu_type><gpu_device_num>0</gpu_device_num><gpu_opencl_dev_index>0</gpu_opencl_dev_index></app_init_data>").unwrap();
        fake_llama_server(
            slot,
            "  Vulkan0: AMD Radeon RX 9070 XT (16384 MiB, 15000 MiB free)",
        );
        let refusal = || {
            let mut host = Host::default();
            let mut diag = Diag::new();
            boinc_info(slot, &mut host, &mut diag);
            vulkan_refusal(&detect_gpu(slot, &mut host, &mut diag), &job).unwrap()
        };
        let refused = "Vulkan plan class assigned, but the assigned AMD GPU was not identified: ";
        let helper = slot.join("usnm-amd-device-map");
        // Not executable, so it cannot be started at all.
        std::fs::write(&helper, "").unwrap();
        let reason = refusal();
        assert!(
            reason.starts_with(&format!("{refused}usnm-amd-device-map did not start: ")),
            "{reason}"
        );
        usnm_test_support::write_executable(
            &helper,
            "#!/bin/sh\necho 'no OpenCL in /home/alice/boinc/x' >&2\nexit 5\n",
        )
        .unwrap();
        assert_eq!(
            refusal(),
            format!("{refused}GPU device probe failed (exit status: 5): no OpenCL in .../x")
        );
    }

    #[test]
    fn a_missing_engine_is_reported_without_the_slot_path() {
        let tmp = tempfile::tempdir().unwrap();
        let slot = tmp.path();
        let mut host = Host {
            plan_class: Some("intel_vulkan_8b".into()),
            ..Host::default()
        };
        let error = detect_gpu(slot, &mut host, &mut Diag::new())
            .probe_error
            .unwrap();
        let name = slot.file_name().unwrap().to_str().unwrap();
        assert_eq!(
            error,
            format!(
                "llama-server gave no device list: llama-server binary not found in slot \
                 .../{name} or USNM_LLAMA_SERVER"
            )
        );
        assert_eq!(program_not_started(&error.to_lowercase()), Some("missing"));
    }

    #[cfg(unix)]
    #[test]
    fn a_failed_quick_command_ends_its_output_with_the_exit_status() {
        let run = |script| quick("sh", &["-c", script], Duration::from_secs(10)).unwrap();
        assert_eq!(run("exit 9"), (false, "\n[exit status: 9]".into()));
        assert_eq!(
            run("echo mismatch; exit 18"),
            (false, "mismatch\n\n[exit status: 18]".into())
        );
        assert_eq!(run("echo fine"), (true, "fine\n".into()));
    }

    #[cfg(unix)]
    #[test]
    fn amd_vulkan_assignment_and_memory_are_fail_closed() {
        let tmp = tempfile::tempdir().unwrap();
        let slot = tmp.path().join("slot");
        let mut job = write_qwen_unit(&slot);
        job.engine.models[0].min_gpu_mb = 7000;
        let listing = "  Vulkan0: NVIDIA GeForce RTX 3060 (12288 MiB, 11000 MiB free)
  Vulkan1: AMD llvmpipe (LLVM 19) (16384 MiB, 16000 MiB free)
  Vulkan2: AMD Radeon RX 9070 XT (16384 MiB, 15000 MiB free)
  Vulkan3: Intel Arc A770 (16384 MiB, 16000 MiB free)
  Vulkan4: Advanced Micro Devices, Inc. [RADV NAVI48] (16384 MiB, 6000 MiB free)";
        fake_llama_server(&slot, listing);
        let helper = slot.join("usnm-amd-device-map");
        usnm_test_support::write_executable(
            &helper,
            "#!/bin/sh\ncase \"$2\" in 0) echo Vulkan2;; 1) echo Vulkan4;; *) exit 1;; esac\n",
        )
        .unwrap();
        for (physical, opencl, expected) in [
            (12, 0, Some(2)),
            (0, 1, Some(4)),
            (0, 2, None),
            (-1, 0, None),
        ] {
            std::fs::write(
                slot.join("init_data.xml"),
                format!("<app_init_data><plan_class>amd_vulkan_8b</plan_class><gpu_type>ATI</gpu_type><gpu_device_num>{physical}</gpu_device_num><gpu_opencl_dev_index>{opencl}</gpu_opencl_dev_index></app_init_data>"),
            )
            .unwrap();
            let mut host = Host::default();
            let mut diag = Diag::new();
            boinc_info(&slot, &mut host, &mut diag);
            let gpu = detect_gpu(&slot, &mut host, &mut diag);
            assert_eq!(gpu.vulkan_device, expected);
            assert_eq!(gpu.cuda_device, None);
            assert_eq!(gpu.use_gpu, expected.is_some());
            assert_eq!(vulkan_refusal(&gpu, &job).is_none(), expected == Some(2));
            if expected == Some(4) {
                assert!(vulkan_refusal(&gpu, &job)
                    .unwrap()
                    .contains("6000 MiB free"));
            }
        }
        // Only the second AMD adapter remains visible. A PCI mapping of the assigned
        // first adapter must not be reinterpreted as an ordinal into this shorter list.
        fake_llama_server(
            &slot,
            "  Vulkan4: AMD Radeon RX 9070 XT (16384 MiB, 15000 MiB free)",
        );
        std::fs::write(slot.join("init_data.xml"), "<app_init_data><plan_class>amd_vulkan_8b</plan_class><gpu_type>ATI</gpu_type><gpu_device_num>0</gpu_device_num><gpu_opencl_dev_index>0</gpu_opencl_dev_index></app_init_data>").unwrap();
        let mut host = Host::default();
        let mut diag = Diag::new();
        boinc_info(&slot, &mut host, &mut diag);
        assert!(!detect_gpu(&slot, &mut host, &mut diag).use_gpu);
        fake_llama_server(&slot, listing);
        for response in ["Vulkan1", "Vulkan0", "Vulkan3", "Vulkan999", "ambiguous"] {
            std::fs::write(&helper, format!("#!/bin/sh\necho {response}\n")).unwrap();
            assert!(!detect_gpu(&slot, &mut host, &mut diag).use_gpu);
        }
        std::fs::remove_file(&helper).unwrap();
        assert!(!detect_gpu(&slot, &mut host, &mut diag).use_gpu);
        usnm_test_support::write_executable(&helper, "#!/bin/sh\necho Vulkan2\n").unwrap();
        for name in [
            "AMD Radeon RX 9070 XT",
            "Radeon RX 9070 XT (RADV NAVI48)",
            "Advanced Micro Devices, Inc.",
            "ATI Radeon",
        ] {
            let line = format!("  Vulkan7: {name} (16384 MiB, 15000 MiB free)");
            assert_eq!(vulkan_device(&line, "amd", 0).unwrap().index, 7);
            assert!(vulkan_device(&line, "amd", 1).is_none());
        }
        for name in [
            "AMD lavapipe",
            "Radeon SwiftShader",
            "Intel Arc",
            "NVIDIA RTX",
        ] {
            let line = format!("  Vulkan0: {name} (16384 MiB, 15000 MiB free)");
            assert!(vulkan_device(&line, "amd", 0).is_none());
        }
        for assignment in [
            "<gpu_type>NVIDIA</gpu_type><gpu_device_num>0</gpu_device_num><gpu_opencl_dev_index>0</gpu_opencl_dev_index>",
            "<gpu_type>ATI</gpu_type><gpu_opencl_dev_index>0</gpu_opencl_dev_index>",
            "<gpu_device_num>0</gpu_device_num><gpu_opencl_dev_index>0</gpu_opencl_dev_index>",
            "<gpu_type>ATI</gpu_type><gpu_device_num>invalid</gpu_device_num><gpu_opencl_dev_index>0</gpu_opencl_dev_index>",
            "<gpu_type>ATI</gpu_type><gpu_device_num>0</gpu_device_num>",
            "<gpu_type>ATI</gpu_type><gpu_device_num>0</gpu_device_num><gpu_opencl_dev_index>-1</gpu_opencl_dev_index>",
        ] {
            let init = format!(
                "<app_init_data><plan_class>amd_vulkan_8b</plan_class>{assignment}</app_init_data>"
            );
            std::fs::write(slot.join("init_data.xml"), init).unwrap();
            let mut host = Host::default();
            let mut diag = Diag::new();
            boinc_info(&slot, &mut host, &mut diag);
            let gpu = detect_gpu(&slot, &mut host, &mut diag);
            assert!(!gpu.use_gpu);
            assert!(vulkan_refusal(&gpu, &job).is_some());
        }
    }

    #[cfg(unix)]
    #[test]
    fn amd_device_numbered_differently_by_the_helper_is_found_by_its_unique_name() {
        let tmp = tempfile::tempdir().unwrap();
        let slot = tmp.path();
        std::fs::write(slot.join("init_data.xml"), "<app_init_data><plan_class>amd_vulkan_8b</plan_class><gpu_type>ATI</gpu_type><gpu_device_num>0</gpu_device_num><gpu_opencl_dev_index>0</gpu_opencl_dev_index></app_init_data>").unwrap();
        let laptop = "  Vulkan0: AMD Radeon(TM) Graphics (16226 MiB, 15414 MiB free)
  Vulkan1: NVIDIA GeForce RTX 3060 Laptop GPU (5994 MiB, 5226 MiB free)";
        let twins = "  Vulkan0: AMD Radeon(TM) Graphics (16226 MiB, 15414 MiB free)
  Vulkan1: AMD Radeon(TM) Graphics (16226 MiB, 15414 MiB free)";
        let helper = slot.join("usnm-amd-device-map");
        for (listing, answer, expected) in [
            (laptop, "Vulkan1\\nAMD Radeon(TM) Graphics", Some(0)),
            (laptop, "Vulkan1\\r\\nAMD Radeon(TM) Graphics\\r", Some(0)),
            (laptop, "Vulkan1", None),
            (laptop, "Vulkan0", Some(0)),
            (laptop, "Vulkan0\\nAMD Radeon RX 9070 XT", None),
            (laptop, "Vulkan1\\nNVIDIA GeForce RTX 3060 Laptop GPU", None),
            (twins, "Vulkan1\\nAMD Radeon(TM) Graphics", None),
            (twins, "Vulkan1", Some(1)),
        ] {
            fake_llama_server(slot, listing);
            usnm_test_support::write_executable(
                &helper,
                format!("#!/bin/sh\nprintf '{answer}\\n'\n"),
            )
            .unwrap();
            let mut host = Host::default();
            let mut diag = Diag::new();
            boinc_info(slot, &mut host, &mut diag);
            let gpu = detect_gpu(slot, &mut host, &mut diag);
            assert_eq!(gpu.vulkan_device, expected, "{answer}");
            assert!(!gpu.driver_missing);
        }
    }

    #[cfg(unix)]
    #[test]
    fn vulkan_plan_class_uses_the_listed_device_and_refuses_too_little_memory() {
        let tmp = tempfile::tempdir().unwrap();
        let slot = tmp.path().join("slot");
        let job = write_qwen_unit(&slot);
        std::fs::write(
            slot.join("init_data.xml"),
            "<app_init_data><plan_class>intel_vulkan_8b</plan_class><gpu_type>intel_gpu</gpu_type></app_init_data>",
        )
        .unwrap();
        fake_llama_server(
            &slot,
            "  Vulkan0: Intel(R) Iris(R) Xe Graphics (TGL GT2) (7917 MiB, 6000 MiB free)",
        );
        let mut host = Host::default();
        let mut diag = Diag::new();
        boinc_info(&slot, &mut host, &mut diag);
        let gpu = detect_gpu(&slot, &mut host, &mut diag);
        assert!(gpu.use_gpu);
        // Intel 8B: every layer on the GPU, the vision projector on the CPU (i915's fence timeout).
        assert!(gpu.cpu_projector && !gpu.partial_offload);
        assert_eq!(gpu.device_label, "vulkan");
        assert_eq!((gpu.vulkan_device, gpu.free_mb), (Some(0), Some(6000)));
        assert_eq!(host.gpu_mem_total_mib, Some(7917));
        let mut big = job.clone();
        big.engine.models[0].min_gpu_mb = 7000;
        assert!(vulkan_refusal(&gpu, &big)
            .unwrap()
            .contains("6000 MiB free"));
        big.engine.models[0].min_gpu_mb = 5000;
        assert!(vulkan_refusal(&gpu, &big).is_none());

        // Only a software device: no GPU, and the unit is refused rather than run on the CPU.
        fake_llama_server(
            &slot,
            "  Vulkan0: llvmpipe (LLVM 19.1.7, 256 bits) (15834 MiB, 15000 MiB free)",
        );
        let gpu = detect_gpu(&slot, &mut host, &mut diag);
        assert!(!gpu.use_gpu);
        assert!(vulkan_refusal(&gpu, &job)
            .unwrap()
            .contains("no hardware Vulkan device"));
    }

    #[cfg(unix)]
    #[test]
    fn xiaomi_classes_take_a_4_gb_card_and_mt_x08_stays_on_the_cpu() {
        use crate::test_support::{qwen_models, write_xiaomi_unit, xiaomi_model};
        let tmp = tempfile::tempdir().unwrap();
        let slot = tmp.path();
        let job = write_xiaomi_unit(slot);
        fake_llama_server(
            slot,
            "  Vulkan0: NVIDIA GeForce GTX 1650 (4096 MiB, 3600 MiB free)",
        );
        let mut host = Host {
            plan_class: Some("nvidia_vulkan_x08".into()),
            gpu_type: Some("NVIDIA".into()),
            gpu_device_num: Some(0),
            ..Host::default()
        };
        let mut diag = Diag::new();
        let mut gpu = detect_gpu(slot, &mut host, &mut diag);
        assert!(gpu.use_gpu && !gpu.partial_offload && !gpu.nvidia_2b);
        assert_eq!((gpu.vulkan_device, gpu.free_mb), (Some(0), Some(3600)));
        assert!(vulkan_refusal(&gpu, &job).is_none());
        // The pinned model's memory decides, not the largest model the engine lists.
        let mut listed = job.clone();
        listed.engine.models = qwen_models();
        listed.engine.models.push(xiaomi_model());
        assert!(vulkan_refusal(&gpu, &listed).is_none());
        listed.model = None;
        assert!(vulkan_refusal(&gpu, &listed).unwrap().contains("7000 MiB"));
        gpu.free_mb = Some(1999);
        assert!(vulkan_refusal(&gpu, &job).unwrap().contains("2000 MiB"));

        let mut cpu = Host {
            plan_class: Some("mt_x08".into()),
            gpu_type: Some("NVIDIA".into()),
            ..Host::default()
        };
        let gpu = detect_gpu(slot, &mut cpu, &mut diag);
        assert!(!gpu.use_gpu);
        assert_eq!(gpu.device_label, "cpu");
    }

    #[cfg(unix)]
    #[test]
    fn six_gb_profile_is_explicit_bounded_and_never_falls_back_to_cpu_or_another_model() {
        let tmp = tempfile::tempdir().unwrap();
        let slot = tmp.path();
        let job = write_qwen_unit(slot);
        fake_llama_server(
            slot,
            "  Vulkan0: llvmpipe (8192 MiB, 8000 MiB free)\n\
             Vulkan1: NVIDIA GeForce GTX 1660 SUPER (6144 MiB, 5600 MiB free)",
        );
        let mut host = Host {
            plan_class: Some("nvidia_vulkan_8b".into()),
            gpu_type: Some("NVIDIA".into()),
            gpu_device_num: Some(0),
            ..Host::default()
        };
        let mut diag = Diag::new();
        let full = detect_gpu(slot, &mut host, &mut diag);
        assert!(!full.partial_offload && !full.cpu_projector);
        assert!(vulkan_refusal(&full, &job).unwrap().contains("7000 MiB"));
        host.plan_class = Some(NVIDIA_6GB_PLAN.into());
        let mut partial = detect_gpu(slot, &mut host, &mut diag);
        assert!(partial.partial_offload && partial.cpu_projector && partial.use_gpu);
        assert_eq!(partial.vulkan_device, Some(1));
        assert!(vulkan_refusal(&partial, &job).is_none());
        let mut single_model = job.clone();
        single_model.engine.models.truncate(1);
        assert!(vulkan_refusal(&partial, &single_model).is_none());
        partial.free_mb = Some(NVIDIA_6GB_FREE_MIB);
        assert!(vulkan_refusal(&partial, &job).is_none());
        partial.free_mb = Some(NVIDIA_6GB_FREE_MIB - 1);
        assert!(vulkan_refusal(&partial, &job)
            .unwrap()
            .contains(&format!("{NVIDIA_6GB_FREE_MIB} MiB")));
        partial.free_mb = None;
        assert!(vulkan_refusal(&partial, &job).is_some());
        partial.free_mb = Some(5600);
        for models in [
            vec![],
            vec![job.engine.models[0].clone(), job.engine.models[0].clone()],
            vec![job.engine.models[1].clone()],
        ] {
            let mut wrong = job.clone();
            wrong.engine.models = models;
            assert!(vulkan_refusal(&partial, &wrong).is_some());
        }
        let mut disguised = single_model.clone();
        disguised.engine.models[0].file = job.engine.models[1].file.clone();
        assert!(vulkan_refusal(&partial, &disguised).is_some());
        for assignment in [None, Some(1), Some(-1)] {
            host.gpu_device_num = assignment;
            let missing = detect_gpu(slot, &mut host, &mut diag);
            assert!(!missing.use_gpu);
            assert!(vulkan_refusal(&missing, &job).is_some());
        }
        host.gpu_device_num = Some(0);
        host.gpu_type = Some("intel_gpu".into());
        assert!(!detect_gpu(slot, &mut host, &mut diag).use_gpu);
    }

    #[cfg(unix)]
    #[test]
    fn two_b_profile_fully_offloads_only_the_reviewed_2b_model_on_a_6_gb_card() {
        let tmp = tempfile::tempdir().unwrap();
        let slot = tmp.path();
        let job = write_qwen_unit(slot);
        fake_llama_server(
            slot,
            "  Vulkan0: llvmpipe (8192 MiB, 8000 MiB free)\n\
             Vulkan1: NVIDIA GeForce GTX 1660 SUPER (6144 MiB, 5600 MiB free)",
        );
        let mut host = Host {
            plan_class: Some(NVIDIA_2B_PLAN.into()),
            gpu_type: Some("NVIDIA".into()),
            gpu_device_num: Some(0),
            ..Host::default()
        };
        let mut diag = Diag::new();
        let mut gpu = detect_gpu(slot, &mut host, &mut diag);
        assert!(gpu.use_gpu && gpu.nvidia_2b && !gpu.partial_offload);
        assert_eq!((gpu.vulkan_device, gpu.free_mb), (Some(1), Some(5600)));
        // The job also lists the 8B model and its 7000 MiB; the 2B class never reads with it.
        assert!(vulkan_refusal(&gpu, &job).is_none());
        gpu.free_mb = Some(NVIDIA_2B_FREE_MIB);
        assert!(vulkan_refusal(&gpu, &job).is_none());
        gpu.free_mb = Some(NVIDIA_2B_FREE_MIB - 1);
        assert!(vulkan_refusal(&gpu, &job)
            .unwrap()
            .contains(&format!("{NVIDIA_2B_FREE_MIB} MiB")));
        gpu.free_mb = None;
        assert!(vulkan_refusal(&gpu, &job).is_some());
        gpu.free_mb = Some(5600);
        let mut unlabelled_8b = job.engine.models[0].clone();
        unlabelled_8b.min_gpu_mb = 0;
        let mut disguised = job.engine.models[1].clone();
        disguised.file = job.engine.models[0].file.clone();
        for models in [
            vec![],
            vec![job.engine.models[0].clone()],
            vec![job.engine.models[1].clone(), job.engine.models[1].clone()],
            vec![unlabelled_8b, job.engine.models[1].clone()],
            vec![disguised],
        ] {
            let mut wrong = job.clone();
            wrong.engine.models = models;
            assert!(vulkan_refusal(&gpu, &wrong).is_some());
        }
        for assignment in [None, Some(1), Some(-1)] {
            host.gpu_device_num = assignment;
            let missing = detect_gpu(slot, &mut host, &mut diag);
            assert!(!missing.use_gpu);
            assert!(vulkan_refusal(&missing, &job).is_some());
        }
        host.gpu_device_num = Some(0);
        host.gpu_type = Some("intel_gpu".into());
        assert!(!detect_gpu(slot, &mut host, &mut diag).use_gpu);
    }
}
