# Contribute compute to usnewsmap OCR (BOINC)

Run OCR and quality checks on historical newspapers with BOINC on Linux, macOS or Windows. Tasks process page images, extracted text or word crops. The project checks returned outputs before using them in search or quality audits.

Status: open to anyone. Create an account at <https://boinc.usnewsmap.com/> and join. Work goes out as pages become ready, and it sometimes runs short. Every step below that has not been tried on a real host is marked UNVERIFIED. Operator docs: [docs/boinc/README.md](../README.md) and [boinc-quality.md](../apps/quality.md).

## Why volunteer?

Searchable newspapers help genealogists find family names, historians trace
stories and students study changes in language and public discussion.
[US News Map](https://usnewsmap.com/) maps where and when search matches were
printed. The project aims to include any historic American newspaper, whoever
holds it. Today the scans come primarily from
[Chronicling America](https://www.loc.gov/collections/chronicling-america/),
the Library of Congress and National Endowment for the Humanities newspaper
collection.

Search depends on optical character recognition (OCR), which turns images into
text. Faded ink, damaged paper, unusual typefaces and complex columns cause
errors that hide names and passages from search. Your computer transcribes pages
or checks existing OCR. Some tasks test methods such as Qwen on image crops.
Fluent text can still misread a scan; outputs need checks, and not every task
changes the public index.

### What you contribute, and what you control

BOINC downloads tasks and applications, runs them, and returns results and
diagnostics automatically. **Participation includes production and experimental
tasks, including Qwen**, through the same account and client. Your CPU/GPU and
resource choices apply to both; experiments need no separate checkbox.
Operators control campaign rollout.

Processing uses electricity, produces heat and fan noise, and consumes disk
space and bandwidth. Models can require several gigabytes of downloads.
Use only a computer you own or have permission to use. BOINC lets you limit
resources, run only while idle, pause, or select **No new tasks** while existing
work finishes. Local computing preferences affect other BOINC projects too.

There may be no work or supported app for your device. You can install
BOINC and register or attach later. Start with the
[Linux quick start](linux.md), [Windows quick start](windows.md),
[macOS quick start](macos.md)
or the [Linux reference](#11-linux-x86_64-pc-linux-gnu-and-aarch64-unknown-linux-gnu),
then review [resources, network and privacy](#4-resources-network-and-privacy).

## Single-Script Onboarding (One Script per Platform)

Every platform has a single onboarding script that validates prerequisites, configures BOINC preferences (`leave_apps_in_memory=1`, RAM/CPU limits), and attaches or updates the project (`https://boinc.usnewsmap.com/`):

| Platform                          | Onboarding Script                           | Preview (Read-Only)                                                           | Apply & Attach                                                                                  |
| --------------------------------- | ------------------------------------------- | ----------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------- |
| **Linux** (`x86_64` / `aarch64`)  | `boinc/scripts/setup_volunteer.py`          | `python3 boinc/scripts/setup_volunteer.py`                                    | `sudo python3 boinc/scripts/setup_volunteer.py --apply`                                         |
| **Proxmox VE LXC** (Debian 13 CT) | `boinc/scripts/pve-boinc-ct.sh`             | `boinc/scripts/pve-boinc-ct.sh --ctid 901 --name boinc-volunteer-2 --what-if` | `boinc/scripts/pve-boinc-ct.sh --ctid 901 --name boinc-volunteer-2 --authenticator-file <PATH>` |
| **macOS** (Apple Silicon & Intel) | `boinc/scripts/setup_mac_volunteer.py`      | `python3 boinc/scripts/setup_mac_volunteer.py`                                | `python3 boinc/scripts/setup_mac_volunteer.py --apply --authenticator <AUTHENTICATOR>`          |
| **Windows** (`windows_x86_64`)    | `boinc/scripts/setup_windows_volunteer.ps1` | `.\boinc\scripts\setup_windows_volunteer.ps1`                                 | `.\boinc\scripts\setup_windows_volunteer.ps1 -Apply -InstallBoinc`                              |

### Workunit Sizing & Per-Page / Per-Crop Checkpointing

To amortize BOINC scheduler/upload overhead and keep `llama-server` model weights warm in RAM/VRAM, workunits support multi-page bundles with atomic slot-level checkpointing:

- **`usnm_ocr` (container CPU)**: one page per workunit by default. A plan can bundle up to 32 pages of one queue (10 for bulk, priority pages alone; [boinc-ocr-bundles.md](../apps/ocr-bundles.md)). After each page, its outputs and `ocr_checkpoint.json` are saved in the slot directory and `fraction_done` is updated, so a restarted task resumes at the next page. A page that fails is returned as failed and requeued alone; the rest of the bundle still counts.
- **`usnm_quality` (native CPU)**: bundles **32–50 pages per workunit** (~1–2 minutes of CPU work, ~45–70 MiB download). Each completed page is atomically checkpointed to `quality_checkpoint.json` in the slot directory with `fraction_done` updated after every page; if BOINC suspends or restarts the client, execution resumes at the next uncompleted page.
- **`usnm_qwen` (native Metal / CUDA GPU or CPU)**: bundles **3–4 pages per workunit** on CPU (`2B Q8_0`, `k_crops = 6`, 18–24 crops/WU) and **15–20 pages per workunit** on GPU (`8B Q4_K_M` or `2B Q8_0`, 90–120 crops/WU), amortizing the 2–5 s GGUF model load across the bundle. Each completed crop is atomically checkpointed to `qwen_checkpoint.json` with `fraction_done` updated after every crop.

## 1. Set up and check the host

The project ships two kinds of BOINC app versions:

- **Native apps** (`usnm_quality` on CPU, and `usnm_qwen` on GPU or multi-thread CPU): programs for your operating system that the stock BOINC client runs directly in the task slot with no container runtime required. They carry BOINC's signature, which your BOINC client checks. The Windows programs have no signature that Windows itself knows, so Windows can [refuse to start them](#a-program-that-does-not-start-on-windows).
- **Container apps** (`usnm_ocr`, `usnm_assess`, `usnm_gold`, `usnm_surya`, and the `usnm_qwen` container fallback on Linux): signed `docker_wrapper` app versions that run a pinned OCI worker image inside rootless Podman (or Docker).

Choose the section below for your operating system (`Linux`, `macOS`, or `Windows`).

### 1.1 Linux (`x86_64-pc-linux-gnu` and `aarch64-unknown-linux-gnu`)

The short version is the [Linux quick start](linux.md); this section is
the full reference. Linux supports both `x86_64-pc-linux-gnu` (AMD/Intel 64-bit) and `aarch64-unknown-linux-gnu` (64-bit ARM, `UNVERIFIED` on live volunteer hosts).

#### Native CPU app (`usnm_quality`)

`usnm_quality` runs directly as a static Linux executable (`x86_64-unknown-linux-musl` or `aarch64-unknown-linux-musl`) under any stock BOINC client (`boinc-client` 8.2.13+ recommended). It requires **no container runtime**: neither Podman nor Docker is needed if your host only runs native apps.

#### Native GPU and multi-thread CPU app (`usnm_qwen`)

`usnm_qwen` runs `llama-server` directly on the host to transcribe deterministic word crops with Qwen3-VL:

- **NVIDIA CUDA (`nvidia_cuda_8b` and `nvidia_cuda_2b`, on `x86_64-pc-linux-gnu`)**: requires a proprietary or open NVIDIA Linux driver supporting CUDA 12.4+. Neither class has had a live version since 2 November 2026; Linux NVIDIA work now uses `nvidia_vulkan_8b` ([app versions](../apps/quality.md#app-versions-and-plan-classes)). Hosts with at least 7,000 MB of free VRAM receive `nvidia_cuda_8b` (Qwen3-VL-8B-Instruct at `Q4_K_M`, ~5.38 GiB total with projector); hosts with at least 3,000 MB of free VRAM receive `nvidia_cuda_2b` (Qwen3-VL-2B-Instruct at `Q8_0`, ~2.12 GiB total).
- **Multi-thread CPU (`mt`, on `x86_64-pc-linux-gnu` and `aarch64-unknown-linux-gnu`)**: runs on hosts with at least 4 usable CPUs (using up to 8 threads) without a supported GPU, using the 2B `Q8_0` model. It has had no live version since 2 November 2026.
- **Sticky model caching (`<sticky/><no_delete/>`)**: the GGUF model and multimodal projector files (`usnm_qwen_model_<sha256>`) are marked `<sticky/>` and `<no_delete/>` in the workunit input templates. Your BOINC client downloads the model weights once into the project directory (`projects/boinc.usnewsmap.com/`) and reuses them across subsequent tasks without re-downloading.

#### Container apps (`usnm_ocr`, `usnm_assess`, `usnm_gold`, `usnm_surya`, and `usnm_qwen` container fallback)

Use a dedicated BOINC service on Linux (`x86_64-pc-linux-gnu` or `aarch64-unknown-linux-gnu`) with enough RAM for the task profile (at least 4 GiB is recommended for the default 1536 MiB `usnm_ocr` profile; at least 8–12 GiB for 6 GiB `usnm_surya` or `usnm_qwen` container tasks). The rootless Podman profile below needs systemd, cgroup v2, Python 3.9 or later, Podman, and a stock BOINC client version 8.2.13 or later. The stock wrapper supports Podman directly; a Docker daemon and Docker-group membership are not required. BOINC still calls the scheduler plan classes `docker`, `docker_mt`, and `docker_nvidia_cuda` and logs `Docker: version ... (podman)`.

A successful container start does not verify resource limits or pausing. On RHEL, Podman accepted CPU and memory flags without a usable cgroup, and SELinux blocked the slot mount. The startup preflight checks kernel limits and slot access; failure prevents BOINC startup. See the [live measurement](../../notes/2026-10-14-boinc-volunteer-preflight.md).

##### Install prerequisites

Get a recent client from the [BOINC project's packages](https://boinc.berkeley.edu/linux_install.php), then check `boinc --version`. Some distribution clients are older than the required 8.2.13. Upstream packages may put `boinc` and `boinccmd` in `/usr/local/bin`; use their full paths if needed.

On Debian/Ubuntu, install the runtime and user-session prerequisites:

```sh
sudo apt-get install podman uidmap dbus-user-session python3 ca-certificates
```

On RHEL, install the runtime and SELinux policy-management tools:

```sh
sudo dnf install podman shadow-utils python3 ca-certificates policycoreutils-python-utils
```

The official BOINC package must give its unprivileged service user a non-overlapping subordinate UID/GID allocation. The helper verifies an allocation exists; it does not invent ranges that could overlap another user. It also refuses a root BOINC service, cgroup v1, nonstandard or symlinked configuration files, or queued or running work. For an existing client, select **No new tasks** and finish and report its tasks before reconfiguration.

##### Preview, install, then attach

From a current checkout of this repository, preview the setup and then install it:

```sh
python3 boinc/scripts/setup_volunteer.py

# After reviewing the preview:
sudo python3 boinc/scripts/setup_volunteer.py --apply
```

The helper accepts both `x86_64` and `aarch64` Linux hosts, detects the service's existing data directory, and uses the published worker digest in this checkout's `boinc/infra/boinc/env/prod.json` (`images.worker`). It does not move data. The default service is `boinc-client.service`; use `--service` if the installed package names it differently. `--data-dir` and `--image` can override the detected directory and released image, but the directory must still be the service's existing working directory and the image must use its full immutable digest.

The helper preserves account data and unrelated settings, backs up the preference and configuration XML it changes, and sets a conservative pilot profile: one BOINC CPU, no GPUs (see the `--gpu` section below), idle-only processing after five minutes, no battery use, 50% memory allowance, and no extra work buffer. Apps stay in memory while suspended so the wrapper can pause their container. CPU-load suspension is disabled because the client can count whole-machine load against its simulated single CPU; the idle policy and actual per-container CPU limit remain active.

##### NVIDIA GPU work (opt-in)

GPUs stay off unless you pass `--gpu`. It also needs a GPU job profile, so that every start of the service checks that a container can see the GPU:

```sh
sudo python3 boinc/scripts/setup_volunteer.py --apply --gpu \
  --job-toml "$PWD/boinc/apps/job.toml" --job-toml "$PWD/boinc/apps/qwen/job-gpu.toml"
```

Before you run it:

1. Install the NVIDIA driver and the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html).
2. Generate the CDI spec that Podman's `--gpus all` uses: `sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml`.

The scheduler sends GPU work by plan class:

| Work                       | Plan class           | NVIDIA GPU                                                  | Host |
| -------------------------- | -------------------- | ----------------------------------------------------------- | ---- |
| `usnm_qwen` container work | `docker_nvidia_cuda` | at least 3,000 MB of VRAM, compute capability 5.0+, CUDA 12 |      |

Installation enables the BOINC user's systemd session at boot and configures Podman to use that session for cgroups. It makes the service's cgroups writable (`ProtectControlGroups=false`); the unprivileged UID still limits which cgroups it can modify. It allows read-only home-directory traversal while keeping the data directory writable and retaining the service's other restrictions. The service unsets `INVOCATION_ID`, so Podman starts each container's monitor (conmon) in its own scope in the BOINC user's session rather than in the service's cgroup. A BOINC restart then pauses and later resumes running tasks instead of killing their monitors and losing the exit status (seen on node 4 on 16 October 2026). Runtime files survive service restarts. Only the slots directory receives a persistent `container_file_t` label when SELinux is enabled; SELinux remains enabled and the account and configuration files outside slots retain their labels. The helper does not grant Docker access or change other users' Podman settings. If this dedicated account already belongs to `docker`, an administrator can remove that unused access.

Each service's private runtime directory is
`/run/user/<uid>/usnm-boinc-<service-without-.service>`, mode `0700`.
Keeping it under `/run/user/<uid>/` lets Debian's packaged `pasta` AppArmor
profile open Podman's network namespace during stock BOINC's hello-world
capability probe. No AppArmor policy change or rootful runtime is required.
Older profiles used `/run/usnm-boinc-*`; drain and report all work before
rerunning setup to change paths. Never switch a running task's runtime path.

The preflight (`boinc/scripts/volunteer_preflight.py`) runs in `ExecStartPre` as the service user, with the same service restrictions the client will have. It uses a disposable slot, the pinned worker image, and the task's `job.toml` runtime options (`boinc/apps/job.toml` by default, or any app's job file via `--job-toml`) to check:

- a mode-0600 input can be read through the same mount the wrapper uses, and a mode-0644 output is readable by the host;
- the **kernel** cgroup v2 files (`cpu.max`, `memory.max`, `memory.swap.max`, `pids.max`) match the limits requested by the selected `job.toml` (1 CPU, 1536 MiB memory, no extra swap, and 64 processes for `boinc/apps/job.toml`; multi-CPU `--cpus`, 6 GiB memory, no extra swap, 1024 PIDs, and `--gpus all` device visibility when testing `boinc/apps/qwen/job-*.toml` with `--job-toml`);
- the root filesystem is read-only and the container has no network routes;
- Podman actually enters paused and running states, and its probe can be removed.

To run the preflight manually against a multi-CPU (6 GiB) or GPU `job.toml` profile (`usnm_surya` or `usnm_qwen` container fallback):

```sh
sudo -u boinc python3 boinc/scripts/volunteer_preflight.py \
  --data-dir /var/lib/boinc \
  --image ghcr.io/tgoodyear/usnm-boinc-worker@sha256:FULL_DIGEST \
  --job-toml boinc/apps/qwen/job-cpu.toml
```

It does not add `:z` or `:Z` to hide a broken slots label. The installer also rejects conflicting service overrides. Each restart repeats the checks; a failure prevents BOINC startup. The initial run may pull the worker image and the upstream hello-world image used by stock BOINC runtime detection. No account key is required by setup or preflight.

Inspect the result:

```sh
sudo journalctl -u boinc-client.service --no-pager -n 30
# expect: BOINC host preflight passed ...
```

This is host readiness, not server acceptance. After attaching, still verify one task's output upload, validation, and collection. A scheduler completion report or exit code 0 alone is insufficient.

Measured profiles are RHEL 10.2 x86-64, SELinux enforcing, BOINC 8.2.13, Podman
5.8.2; and a clean Debian 13 x86-64 full VM, AppArmor enabled, official BOINC
8.2.13, Podman 5.4.2 (16 October 2026, #469). The Debian setup and subsequent
service restart passed the real slot, network and root-filesystem isolation,
pause and resume, and kernel-limit probes: `cpu.max=100000 100000`,
`memory.max=1610612736`, `memory.swap.max=0`, `pids.max=64`. The host was not
attached to a project; this establishes setup readiness, not a new
task-validation or Gold cache reuse result. An unprivileged nested LXC failed
`newuidmap` and was not counted as full-host acceptance. Ubuntu,
`aarch64-unknown-linux-gnu` hosts, and other distributions remain UNVERIFIED
until the same live checks are recorded. Docker remains an existing pilot
option; this helper and its rootless guarantees apply to Podman only.

### 1.2 macOS (`arm64-apple-darwin` Apple Silicon and `x86_64-apple-darwin` Intel)

The short version is the [macOS quick start](macos.md); this section is
the full reference. Install the official **recommended stable** universal macOS BOINC client
(currently **8.2.11**) from [BOINC's Mac downloads](https://boinc.berkeley.edu/download_all.php?platform=mac).
Do not install a development client just to volunteer. Upstream 8.2.12 and
8.2.13 are Linux hotfix releases, not Mac container prerequisites; stable
8.2.11 already includes `Run_Podman`. Apple Silicon Macs report
`arm64-apple-darwin` as their primary platform; Intel Macs report
`x86_64-apple-darwin`.

#### Single-script macOS onboarding (`boinc/scripts/setup_mac_volunteer.py`)

After installing BOINC Manager and launching it once so `/Library/Application Support/BOINC Data` exists, run the macOS onboarding script to check hardware eligibility (Apple Silicon Metal GPU vs CPU), configure `global_prefs_override.xml` (`leave_apps_in_memory=1` and 75%/85% RAM limits so 6 GiB `usnm_qwen` tasks can run), reload preferences, and attach or update the project:

```sh
# 1. Preview detected hardware, eligible native apps, and preference changes:
python3 boinc/scripts/setup_mac_volunteer.py

# 2. Apply preferences and attach (or update if already attached):
python3 boinc/scripts/setup_mac_volunteer.py --apply --authenticator <YOUR_ACCOUNT_KEY>
```

On a Mac with Podman, the script also limits the container tasks to what BOINC's VM can hold ([how it does that](#container-task-limits)).

#### Native CPU app (`usnm_quality`)

`usnm_quality` is published as a native Mach-O executable for both `arm64-apple-darwin` and `x86_64-apple-darwin`. It runs directly in the BOINC slot directory with **no Podman installation or Linux VM required**.

#### Native GPU and CPU app (`usnm_qwen`)

- **Apple Silicon Metal GPU (`apple_gpu_8b` on `arm64-apple-darwin`)**: Macs with Apple Silicon (`<gpu_type>apple</gpu_type>`, Metal support) and at least **8 GiB of unified memory** (~7,000 MB reported available by BOINC) receive the native `apple_gpu_8b` app version. It runs a Metal-enabled `llama-server` directly on macOS and caches the 8B `Q4_K_M` GGUF model and multimodal projector (~5.38 GiB) in the BOINC project directory via `<sticky/><no_delete/>`.
- **Multi-thread CPU fallback (`mt` on `arm64-apple-darwin` and `x86_64-apple-darwin`)**: Macs with at least 4 CPU threads (up to 8 used) that do not use the Metal GPU class run the native `mt` version (no live version since 2 November 2026) with the 2B `Q8_0` model (~2.12 GiB sticky download).
- Because Podman Machine on macOS does not pass the Apple Metal GPU into its Linux guest VM, Mac GPU work is always routed to the native `apple_gpu_8b` app rather than a container.

#### Container apps (`usnm_ocr`, `usnm_assess`, `usnm_gold`, `usnm_surya`)

The standard `usnm_ocr` container app on macOS requires Podman (Docker Desktop
is not supported by BOINC's macOS wrapper integration) and stable BOINC
**8.2.11+**, which includes the setuid
`/Library/Application Support/BOINC Data/Run_Podman` helper. Older deployed
scheduler rules may reject 8.2.11 until the server release containing this
version-gate correction is deployed. This does not change the separately
documented Linux multi-CPU and GPU pilot requirements or task resource limits.

1. **Install Podman** (via Podman Desktop, Homebrew or the installer). The stable client recognizes `/opt/podman/bin/podman`, `/usr/local/bin/podman`, and Apple Silicon Homebrew's `/opt/homebrew/bin/podman`. Restart BOINC normally after installation so its cached runtime-path detection is refreshed; finish and report existing tasks first.
2. **Inspect and size BOINC's own VM**, not a separate VM belonging to your login account. The installed `Run_Podman` helper runs Podman as `boinc_project`, with configuration and data under `/Library/Application Support/BOINC podman`. Plain `podman machine init` in your Terminal account does **not** configure the runtime BOINC uses:

   ```sh
   "/Library/Application Support/BOINC Data/Run_Podman" "$(command -v podman)" machine list
   ```

   BOINC normally creates and starts its VM at startup and omits container
   capability from scheduler requests until it is running
   (`client/cs_scheduler.cpp`). If no BOINC-owned VM exists, a bounded **ordinary
   OCR** profile tested with stable 8.2.11 is 2 CPUs, 4 GiB RAM, and 30 GiB disk.
   With the client stopped and no outstanding tasks, initialize it through the
   same helper:

   ```sh
   "/Library/Application Support/BOINC Data/Run_Podman" "$(command -v podman)" machine init --cpus 2 --memory 4096 --disk-size 30 -v /Library:/Library
   "/Library/Application Support/BOINC Data/Run_Podman" "$(command -v podman)" machine start
   ```

   Do not reinitialize an existing machine. To change its size, see
   [Raise the VM's memory](#raise-the-vms-memory) below.

   Budget **1.5 GiB per concurrent ordinary OCR task plus VM overhead**; the
   scheduler sees the Mac's host RAM, not just the VM allocation. A conservative
   pilot uses one project task at a time via
   `<project_max_concurrent>1</project_max_concurrent>` inside the project's
   existing `app_config.xml` `<app_config>` element, followed by Manager's
   **Read config files** command. Preserve any existing app configuration.
   Higher concurrency requires proportionately more guest RAM and host headroom.

   **Sizing the VM for concurrent tasks.** BOINC starts one task per CPU
   it may use, so a Mac that allows all 14 of its CPUs runs 14 at once, and the
   VM must hold them. The 4 GiB profile above holds 2 (4 GiB minus about 1 GiB of
   VM overhead, divided by 1.5 GiB). Use this rule, rounding down:

   `tasks at once = (VM RAM in GiB - 1) / 1.5`

   | VM RAM | Tasks at once |
   | ------ | ------------- |
   | 4 GiB  | 2             |
   | 8 GiB  | 4             |
   | 16 GiB | 10            |
   | 24 GiB | 15            |

   The scheduler cannot do this for you, because it sees the Mac's host RAM, not
   the VM's. The onboarding script sets the limit, as described next. To run more
   tasks at once, raise the VM's RAM. Other containers in the same VM use its
   memory too, so leave room for them.

   <a id="container-task-limits"></a>**Let the script set the limit.** Once
   BOINC's VM exists, run `setup_mac_volunteer.py` from the section above. It reads
   the VM's memory through `Run_Podman`, applies the rule, and sets a
   `<max_concurrent>` for each container app in the project's `app_config.xml`.
   BOINC has no limit for a group of apps, so the script divides the number: 1 for
   `usnm_gold` and the rest for `usnm_ocr`. An 8 GiB VM gets 1 and 3. When there is
   no `usnm_gold` work, that one place stays empty.

   - The preview shows the limits under `container_task_limits` and writes nothing.
     `--apply` writes them, and BOINC reads them without a restart. If tasks already
     run out of memory, click **No new tasks** and let the container tasks finish
     first: a paused task keeps its memory in the VM.
   - Every other setting in the file stays, and so does a limit of yours that is
     lower. The previous version is saved beside it as
     `app_config.xml.usnm-backup`.
   - Native apps, such as `usnm_qwen` and `usnm_quality`, are not limited. The script
     does not set `<project_max_concurrent>`, because that would hold them back too.
   - If BOINC has no VM yet, the script says so and sets no limits. Run it again
     when the VM exists.
   - A VM below 4 GiB can't hold one task of each app. BOINC can't limit an app to
     less than one task, so the script sets 1 for each and warns you to raise the
     memory.
   - If this Mac has not had work from one of the two apps yet, the Event Log may say
     that `app_config.xml` refers to an unknown application. The limit applies once
     that app's work arrives.

   <a id="raise-the-vms-memory"></a>**Raise the VM's memory.** Do this if a task
   log shows `tesseract exited with signal: 9 (SIGKILL)` or
   `tesseract was killed for memory`, or if tasks end with exit code 137. Leave
   macOS enough memory of its own: a VM of half the Mac's RAM is a cautious
   upper limit.

   1. In Manager, select the project and click **No new tasks**. Wait until its
      tasks have finished and reported. Never stop the VM under running tasks.
   2. Quit BOINC Manager and let it stop the running tasks, so that the client
      stops too.
   3. In Terminal, look at the VM's current memory, then set the new one. The
      number is in MiB: 8192 is 8 GiB, enough for 4 tasks at once.

      ```sh
      "/Library/Application Support/BOINC Data/Run_Podman" "$(command -v podman)" machine list
      "/Library/Application Support/BOINC Data/Run_Podman" "$(command -v podman)" machine stop
      "/Library/Application Support/BOINC Data/Run_Podman" "$(command -v podman)" machine set --memory 8192
      "/Library/Application Support/BOINC Data/Run_Podman" "$(command -v podman)" machine start
      "/Library/Application Support/BOINC Data/Run_Podman" "$(command -v podman)" machine list
      ```

      The last command should show the new memory.

   4. Open BOINC Manager, then raise the task limits to match the new memory:

      ```sh
      python3 boinc/scripts/setup_mac_volunteer.py --apply --raise-task-limits
      ```

      Without `--raise-task-limits` the script keeps the lower limits from before.

   5. Click **Allow new tasks**.

   **When the VM runs out of memory** its kernel kills a process, even though
   every task is inside its own limit. The VM's kernel log then shows
   `Out of memory: Killed process`. In a week of results from an 8-CPU Mac in
   December 2026, none of the 88 tasks that ran with 4 or fewer at once had a
   kill, and 31 of the 158 that ran 8 at once did. If the kernel kills Tesseract, the worker
   asks BOINC to retry the task in three to five minutes, and the task resumes
   at the same page. If it kills the whole container, the task is retried the same
   way. After three kills on one page, that page is returned as failed and the
   rest of the task goes on. A page that needs more than the container's own
   1.5 GiB is not retried. Versions up to 1.11 don't retry: a killed page is
   returned as failed, and a killed container fails the task with exit code 137
   ([#2732](https://github.com/tgoodyear/usnewsmap.com/issues/2732)).

   This small OCR profile is **not** a Surya profile: the current Surya CPU job
   requires **12 GiB**, so the previous 8 GiB example was insufficient. Separate
   multi-CPU and GPU admission and publication requirements still apply.

   **Memory check before each page.** Before it starts Tesseract (for a single
   page or a bundle of pages), the container worker reads its free memory: the
   smaller of what is left under the container's own limit (cgroup v2, or v1)
   and the VM's `MemAvailable`. A page needs about 1.25 GiB free (an estimate of
   1 GiB, plus a 256 MiB margin). If less is free, the worker asks BOINC to
   retry the task in three to five minutes and exits without starting. The
   client log then shows "postponed for ... seconds: not enough free memory to
   start Tesseract". Stderr has a one-line `usnm memory check:` record of each
   decision. Between the pages of a bundle only the VM's memory counts. A postponed
   task isn't an error. After 20 postponements the task
   starts anyway. The check can't see tasks that are starting at the same
   moment, so it softens an undersized VM but does not replace the sizing rule
   above. Version 1.11 checks only once, when a bundle starts or resumes, and
   earlier versions may not check at all.

3. **Verify `Run_Podman` pause and resume**: upstream `docker_wrapper` release 22 failed to resume paused containers on macOS because `Run_Podman` re-joins its arguments into a second shell command, so the unquoted `|` in `--format "{{.Names}}|{{.Status}}"` was parsed as a shell pipe (`client/Run_Podman.cpp`, `docker_wrapper.cpp` `get_container_state`). Our Mac app versions build `docker_wrapper` from the pinned BOINC commit with `boinc/scripts/patch-mac-wrapper.py` applied so `--format` pipe quoting survives `Run_Podman` and pause and resume work ([details](../../notes/2026-10-15-boinc-cross-platform-distribution.md)). This is a project application fix, not a replacement for the installed BOINC client or helper. After attaching, verify in Activity Monitor and the helper's `podman ps` output that suspending and resuming a task in BOINC Manager pauses and unpauses the container cleanly without duplicate-name errors.
4. **Status**: runtime readiness was measured on a macOS Apple Silicon host (M1/16 GiB) with the unmodified stable **BOINC 8.2.11**, Homebrew **Podman 6.1.4**, and the BOINC-owned ARM VM above. Live client RPC reported that runtime after an idle-client restart. The pinned ARM OCR worker enforced `cpu.max=100000 100000`, `memory.max=1610612736`, `memory.swap.max=0`, `pids.max=64`, `NoNewPrivs=1`, and only `DAC_OVERRIDE`. This is **not** end-to-end acceptance: a reserved server cohort must still complete signed download, execution, client-controlled pause and resume, upload, validation, and bridge collection; Intel Mac acceptance remains unverified.

### 1.3 Windows (`windows_x86_64`)

The short version is the [Windows quick start](windows.md); this section
is the full reference. **Start here for native Windows GPU volunteering.** Use the same one-time setup
for experimental Qwen and production work: one official BOINC client, one
account, one project attachment, and the usual BOINC Manager controls.
Participation includes both experimental and production work under your normal
CPU, GPU and resource choices; cohort selection and signed application versions
are server-side. There is no experimental script flag, alternate client,
`app_info.xml`, manual runtime or model installation, or remove-and-reattach
step.

#### One PowerShell entrypoint

Get a current reviewed checkout of this repository, open **64-bit PowerShell as
your regular user**, and change to its root directory. Windows PowerShell 5.1
(included with Windows) or PowerShell 7 is supported. First preview:

```powershell
.\boinc\scripts\setup_windows_volunteer.ps1
```

The default only reads local host and client information (including the display
adapters in the registry). It does not contact the project, download software, start BOINC,
edit preferences, or attach a project. After reviewing the preview:

```powershell
# Same command whether BOINC already exists or needs installing:
.\boinc\scripts\setup_windows_volunteer.ps1 -Apply -InstallBoinc
```

Later, `-Status` is a read-only local check: it reports whether the PC is
attached and how many usnewsmap tasks it holds, by state, using only
`boinccmd` in the data directory. It opens nothing and contacts no server.

`-InstallBoinc` permits an installation **prompt**, not a silent install. An
existing eligible client is reused. If you already installed BOINC, `-Apply`
alone suffices. A nonstandard program location can be supplied with
`-BoincDirectory 'D:\Applications\BOINC'`; the existing registry data directory
is preserved. For a fresh installation, hardware is checked first but
model-space verification waits until you select the real data directory in the
installer's Advanced options; a full default C: volume does not block choosing
D:. Existing installations check their current data directory. Disk queries
follow the actual directory's backing volume, including NTFS mount points and
junctions, rather than assuming the drive-letter root. The helper refuses to
upgrade a running older client or Manager: finish and report existing work, then
exit them first. It never kills or restarts BOINC.

For a new or older installation, you must type `YES` before the download and
again before execution. The helper downloads the official recommended **8.2.11
x64** installer (about 17 MB), checks its pinned SHA256 **and** Windows
Authenticode trust and publisher `BOINC`, then opens the interactive installer
with its own UAC prompt. Do not elevate the whole PowerShell session. In
**Advanced** options keep **Service install** off: Windows service-mode BOINC
cannot use the GPU. Leave BOINC protected-application execution at its secure
default; do not disable it. At **Finish**, verify **Launch BOINC Manager** is
unchecked. The helper explicitly passes `LAUNCHPROGRAM=0` to the signed
installer's MSI (the upstream default is `1`), including upgrades, so the
Manager and client cannot auto-launch before the separate Manager-consent
prompt. Leave any optional WSL installer unchecked as well. Review all installer
options; finish and reboot if requested before continuing. The helper removes
its installer download afterward and does not change execution policy, firewall
rules or TLS validation. A hash or signature failure stops without execution; do
not bypass it.

Installer sources:
[official recommended downloads](https://boinc.berkeley.edu/download.php),
[official version feed](https://boinc.berkeley.edu/download_all.php?xml=1),
and the matching
[Microsoft winget package hash](https://github.com/microsoft/winget-pkgs/blob/master/manifests/u/UCBerkeley/BOINC/8.2.11/UCBerkeley.BOINC.installer.yaml).
Pins were checked against the official download on 2026-10-15. A changed upstream
file requires a reviewed pin update, not disabling verification.

Windows PowerShell 5.1 can default to `Restricted`, which blocks `.ps1` files
even when they are local and have no Mark-of-the-Web. Inspect the effective policy
first with `Get-ExecutionPolicy` and `Get-ExecutionPolicy -List`. Only if the
effective policy is `Restricted` and neither `MachinePolicy` nor `UserPolicy` is
set, you can permit this reviewed checkout **for this PowerShell window only**:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned
```

Then run the command above in that same window. This does not persist after the
window closes. Do not lower a stricter local policy. If a downloaded checkout's
reviewed script still has Mark-of-the-Web, `Unblock-File` may be used on that
single reviewed file if permitted. Do not set a global execution-policy bypass
or work around an enforced Group Policy; ask your administrator instead.

#### Prerequisites and current availability

- Use Intel/AMD **x64 Windows 11**, or Windows 10 22H2 with current ESU security
  updates. This helper does not support Windows ARM, 32-bit Windows, older desktop
  Windows, or Windows Server.
- For GPU work, use an AMD GPU with at least **7,000 MB** of video memory or an
  NVIDIA GPU with at least **5,500 MB**, and a current driver, which provides Vulkan
  (`amd_vulkan_8b`, [AMD](../apps/amd-gpu.md), `nvidia_vulkan_8b`, or
  `nvidia_vulkan_6gb_8b` for NVIDIA cards under 7,000 MB). These are the Windows GPU classes
  ([app versions](../apps/quality.md#app-versions-and-plan-classes));
  no Windows version is currently available for Intel GPUs, though they get GPU
  work on Linux ([#2314](https://github.com/tgoodyear/usnewsmap.com/issues/2314)). The helper reads each display adapter's
  vendor and memory size from the Windows registry and checks for the driver's
  `vulkan-1.dll`. It cannot see free video memory; the app needs 7,000 MiB free
  when a task starts (5,120 MiB for the 6 GB class), so close GPU-heavy applications.
  If less is free, the task waits and BOINC Manager shows why; if the memory stays in use, the
  task ends with an error.
  The 6 GB class keeps part of the model on the CPU and is about 13 times slower per
  page than full offload; a card with 7,000 MB or more always gets the full build. Hardware checks are not a
  guarantee that a particular GPU and driver can execute work.
- Have at least **6 GiB host RAM** and allow **12 GiB disk**, or **18 GiB** with
  an eligible AMD or NVIDIA GPU for the 8B model. The data volume must have the reported
  free space, and BOINC's own disk allowance must also permit it. Prefer a
  desktop with comfortable spare RAM and VRAM rather than using your last
  available resources.
- Scheduling also depends on BOINC's GPU and memory report and your resource
  preferences. CPU participation is **optional**. GPU-only volunteers disable
  **Use CPU** in normal project preferences. To knowingly onboard a CPU-only or unsupported-GPU host use
  `-AllowCpuOnly` with the same command; this only relaxes the local GPU check,
  does not enable CPU work, and does not promise a published CPU app. Ask the
  operator about `usnm_quality` or the multi-threaded Qwen CPU class before
  expecting work.
- **Release status (2026-10-16): native Windows Qwen 1.3 is signed and
  published; live GPU, pause and validation acceptance and automatic
  failure-report acceptance remain unverified.** Native CUDA supports stable
  BOINC **8.2.11+**. Operators open only bounded workunit cohorts while
  validating it. A successful attachment can safely wait for eligible work,
  without another experiment preference update. Do not install a development
  client to work around a closed cohort. No WSL2, Podman, Docker, VM, or CUDA
  toolkit is needed for native apps.

#### Account, attachment, and normal BOINC controls

The helper asks permission before opening **BOINC Manager**, which may start its
local client and resume existing projects. It then walks you through the same
normal Manager flow used for production:

1. At **<https://boinc.usnewsmap.com/>**, create your own account or sign in to
   your existing one. Review normal **project preferences**, including CPU and
   GPU choices. Participation includes production and experimental tasks; no
   Qwen-specific enrollment or repeated profile update is needed. Existing
   experiment-flag values are ignored after the project-participation policy
   rollout. [Project
   preferences](https://boinc.usnewsmap.com/usnmocr/prefs.php?subset=project)
   still control CPU and GPU choices for the host's venue. Never enable a GPU
   you do not want to use. Do not share an account or key with another
   volunteer. Operators bound pilot campaigns server-side.
2. In Manager, complete the **Add project** wizard. It opens by itself when
   Manager starts with no projects attached; otherwise choose **Tools → Add
   project** (or **Add project/account manager**). Enter
   `https://boinc.usnewsmap.com/` and sign in with that same account.
   Passwords go only into Manager or the HTTPS account site, never into this
   script, shell history, command arguments, or a support ticket. The helper
   neither creates accounts nor handles keys or passwords. It
   intentionally uses Manager for attachment rather than a credential-bearing
   `boinccmd` command. If already attached, **do not remove and re-add** the
   project.
3. Straight away, set conservative **computing preferences** (**Options →
   Computing preferences**): CPU and GPU only while idle, no battery use, and
   reviewed CPU, memory and disk limits. Local Manager preferences affect **all
   projects**; do not overwrite settings blindly. Tasks can start as soon as
   the project is attached; to keep them from running until the limits are
   set, use **Activity → Suspend**, then **Activity → Run based on
   preferences**.
4. Return to PowerShell and press Enter for its **read-only local attachment
   check**. This uses `boinccmd --get_project_status` in the existing data
   directory without passing a GUI RPC password or printing raw client output.
   For local-client or authorization errors, open Manager on the local computer
   or repair the official installation or user access; do not expose RPC to the
   network or weaken data-directory permissions.
5. In Manager's **Event Log**, confirm the AMD GPU is detected and look for
   **Scheduler request completed**. Use normal project **Update** after changing
   account preferences. No work can mean unpublished apps, a closed cohort, or
   resource or preference limits; it does not mean you need WSL. For connection
   errors check DNS, clock, firewall or proxy and the HTTPS site. For login
   errors recover your account on that site; never post account keys.

BOINC automatically downloads signed app versions and shared sticky models, runs
tasks, and uploads and reports results for **both experimental and production
work**. Use Manager's ordinary suspend and resume controls and resource
preferences for both. Use **No new tasks** to stop accepting work and let
existing tasks finish and report. Do not sideload executables or models, create
`app_info.xml`, or delete sticky cached models
(`C:\ProgramData\BOINC\projects\boinc.usnewsmap.com\` by default) to switch
cohorts. Nothing must be reconfigured or reattached when the server graduates an
app version.

If a task fails, leave its normal BOINC report and diagnostic path intact; this
onboarding does not ask volunteers to harvest or manually upload log files or
share account keys. The Manager Event Log is for local troubleshooting, not a
required support-ticket attachment.

**UNVERIFIED live Windows acceptance:** local attachment and an HTTP 200
response are not scheduler acceptance or useful results. A real authorized host
still must complete download and run, GPU detection, pause and resume, result
upload and report, server-side validation and collection. The automated mocked
PowerShell tests check the helper's contract, not this end-to-end acceptance.

#### Optional container apps (not required for native Windows volunteering)

The separate container apps (`usnm_ocr`, `usnm_assess`, `usnm_gold`,
`usnm_surya`) use BOINC's WSL2 `boinc-buda-runner` Podman integration with an
appropriate **8.2.13+** client, and remain **UNVERIFIED** on a live Windows
volunteer host. That is a different app capability, not a prerequisite or a
workaround for native Qwen availability. The native onboarding helper does not
enable or install it.

## 2. Attach to the project

**Windows volunteers:** the [PowerShell/BOINC Manager flow
above](#13-windows-windows_x86_64) already covers this step without putting
credentials on a command line. Do not repeat the command-line account-key
examples below.

The master URL is `https://boinc.usnewsmap.com/`. It is fixed for the life of the project.

Check that the server is up:

```sh
curl --silent --show-error --fail --output /dev/null --write-out '%{http_code}\n' https://boinc.usnewsmap.com/
# expect: 200. Anything else: the project isn't open yet; stop here.
```

Create an account (the client prints the account key), or get the key of an existing account. Account creation is open; the server asks for no invitation code (checked 2026-10-14):

```sh
boinccmd --create_account https://boinc.usnewsmap.com/ YOUR_EMAIL YOUR_PASSWORD YOUR_NAME
boinccmd --lookup_account https://boinc.usnewsmap.com/ YOUR_EMAIL YOUR_PASSWORD
```

BOINC Manager can add the project using its URL and your account login. For a command-line client, attach with the key:

```sh
boinccmd --project_attach https://boinc.usnewsmap.com/ ACCOUNT_KEY
boinccmd --get_project_status   # expect: an entry whose master URL is https://boinc.usnewsmap.com/
```

`boinccmd --get_messages 0` then shows `Master file download succeeded` and `Scheduler request completed`. For **container apps only**, the client also logs `Docker: version ... (podman)` at start-up; a missing runtime prevents container work, not native CPU or GPU apps.

Set idle-only processing and conservative limits in your BOINC preferences, as the project asks. On a headless host or a container, the client may log `Suspending computation - CPU is busy` because it sees the whole machine's load; set `<suspend_cpu_usage>0</suspend_cpu_usage>` in `/var/lib/boinc/global_prefs_override.xml` and run `boinccmd --read_global_prefs_override`.

To view your task history, log in to the project website with the same account and open your account page's **Tasks** link. The account-scoped list checks ownership. **Privacy limitation:** BOINC also accepts a `hostid` on the results page without checking that the signed-in user owns that host, so another signed-in volunteer with a host ID can view its task history.

## 3. What you will run

Most work comes from an automatic queue ([how the queue is fed](../server/batch-scheduler.md#queue-fed-work)). It sometimes runs short, so it's normal to see no tasks for a while. Container apps pull a pinned OCI worker image named in the app version; native apps (`usnm_quality` and `usnm_qwen`) run directly on the host without a container runtime.

| App            | Runtime                                                                                                                  | What a task does                                                                                                                                                                                          | Downloads                                                                                              | Returns                                                                                                         |
| -------------- | ------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------------- |
| `usnm_ocr`     | Container (`docker`)                                                                                                     | OCR of one newspaper page with Tesseract 5.5.0 and the project's model lock                                                                                                                               | the page image and a job file, from the project server                                                 | the page's text (`text.txt`), its layout as ALTO XML (`layout.xml`) and `result.json` (checksums, engine, time) |
| `usnm_assess`  | Container (`docker`)                                                                                                     | Retired on 2 November 2026; never sent work. It read one page twice, as JP2 and as JPEG ([boinc-assessment.md](../../notes/2026-10-16-boinc-assessment.md))                                               | the JP2, the JPEG (OCR units) and a job file, from the project server                                  | both texts and `result.json` (outcome, exit code, time, memory per format)                                      |
| `usnm_gold`    | Container (`docker`)                                                                                                     | scores your engine on public hand-transcribed text ([gold check](../server/gold-check.md#gold-check))                                                                                                     | see below                                                                                              | `gold-result.json`: counts only                                                                                 |
| `usnm_surya`   | Container (`docker_mt`, `docker_nvidia_cuda`)                                                                            | Retired on 2 November 2026; sends no work. It read one newspaper page with Surya 2                                                                                                                        | the page image and `surya.json`, from the project server                                               | `text.txt`, `lines.json`, `result.json` and `diag.txt`                                                          |
| `usnm_quality` | Native CPU (all 5 platforms) or Container (`docker`)                                                                     | measures the scans and compares the existing readings of about 200 pages per task: OCR accuracy, completeness, findability and scan features ([boinc-quality.md](../apps/quality.md))                     | `page.jpg`, `loc.xml`, `texts.json`, sticky `places.txt` and `quality.json`                            | `result.json`, `confusions.json` and `diag.txt`                                                                 |
| `usnm_qwen`    | Native (`apple_gpu_8b`, `nvidia_cuda_8b`, `nvidia_cuda_2b`, `mt`) or Container (`docker_mt_2b`, `docker_nvidia_cuda_8b`) | transcribes deterministic word crops of one page with Qwen3-VL via `llama-server`; since November 2026 only GPU versions are live (NVIDIA, AMD, Intel and Apple) ([boinc-quality.md](../apps/quality.md)) | `page.jpg`, `qwen.json`, and (native only) sticky `<sticky/><no_delete/>` GGUF model + projector files | `readings.json`, `result.json` and `diag.txt`                                                                   |

The OCR text from `usnm_ocr` is what the project uses. It is published as ALTO and Parquet and goes through the same import and release as the project's own OCR nodes.

**The gold check, `usnm_gold`.** Bundle version 1 ([ocr-gold-set.md](../../ocr/gold-set.md#volunteer-bundle)):

- `bundle.tar`, 9.6 MB, from the project server: crops and transcriptions the licences allow us to share, with their licence files.
- The BLN600 zip, 68 MB, and 18 page images, served by the BOINC project from its verified mirror. Your client checks each file and keeps it as a sticky input.

The input template marks all of these `<sticky/>` and `<no_delete/>` (written by `usnm-boinc gold submit`). On 14 October 2026, production hosts returned multiple valid Gold tasks, but no client transfer log was retained to confirm that a later task reused each file without downloading it again; see the [live acceptance record](../server/gold-check.md#live-acceptance-record-and-remaining-checks). By taking gold tasks you use these datasets under their licences: BLN600 under CC BY-NC-ND 4.0; Overproof transcriptions under CC BY-NC-SA 4.0, with Library of Congress page images; NewsEye under CC BY 4.0; NZZ under the licence in `licenses/nzz/` in the bundle. Each source's licence and attribution files are in `licenses/<source>/` in the bundle. The NC licences allow non-commercial use only. Nothing derived from BLN600 is shared: your host cuts the crops itself, and nothing it cuts leaves the machine.

`gold-result.json` holds, per crop: reference characters, character edits, reference words, word edits, the model profile and the time; then a summary per source, the crops it skipped and why, the engine version, the bundle version and manifest checksum, the job id and your BOINC host id. It holds no page text and no transcription. Counts are enough to compare engines across hosts, and the licences (BLN600's No-Derivatives terms in particular) rule out sending anything else. Crops in a language the worker image has no model for are listed as skipped.

**How gold results are used.** The OCR app's stock validator accepts any
well-formed result; it does not establish text agreement. The central
[host-trust collector](../server/gold-check.md#host-trust-for-usnm_ocr) gates production OCR
publication on a calibrated Gold policy for the host's exact worker image,
source language, model profile, PSM and DPI. Unsupported jobs are held in
quarantine rather than inheriting another language's calibration. Main's v5
policy also binds reports to native BOINC host/result identities and server
timestamps, and accounts for attributable terminal client errors. Source
implementation is not rollout: the recorded English-only v4 pilot does not
establish v5 live acceptance or authorize other languages. Automatic first-Gold
and independent-host spot-check commands exist, but their scheduling and live
acceptance remain operator-controlled (#468). This is a quality signal for
trusted volunteers, not identity verification or malicious-host protection.

## 4. Resources, network and privacy

Per container task, from `boinc/apps/job.toml` (`usnm_ocr`, `usnm_assess`, `usnm_gold`, and container `usnm_quality`): one CPU, 1536 MiB of memory with no extra swap, at most 64 processes, a read-only root filesystem, a 512 MiB `/tmp`, all capabilities dropped except `DAC_OVERRIDE`, and `--network=none`. Container `usnm_qwen` (`boinc/apps/qwen/job-*.toml`) uses 6 GiB of memory with no extra swap, at most 1024 processes, `--cpus` from the plan class (`4`–`8` for `docker_mt`, `2` plus `--gpus all` for `docker_nvidia_cuda`), a read-only root filesystem, and `--network=none`. If Podman can't limit CPU use for the user running BOINC (seen on Ubuntu 22.04 when BOINC runs from a login), wrappers built with [#2748](https://github.com/tgoodyear/usnewsmap.com/issues/2748)'s fix start the container without the CPU limit and keep the others. The packaged BOINC service on Linux gives Podman no way to set any of these CPU, memory and process limits, unless you have run the [setup helper](#preview-install-then-attach). A container then runs without them, and all the other options still apply. If Podman there uses `runc` (`podman info` shows it as `ociRuntime`), container tasks with an older wrapper fail at the start instead. That includes `usnm_ocr` and `usnm_gold` up to 1.14. Every container sees only the task's slot directory. Native `usnm_quality` runs single-threaded on the slot's files with no network calls; native `usnm_qwen` spawns `llama-server` bound exclusively to `127.0.0.1` on an ephemeral loopback port.

Network, step by step:

| Step                                                        | Who connects                               | To where                                          |
| ----------------------------------------------------------- | ------------------------------------------ | ------------------------------------------------- |
| scheduler requests, downloads of inputs, uploads of results | the BOINC client                           | `https://boinc.usnewsmap.com/`                    |
| worker image (container apps only)                          | Podman (or Docker), started by the wrapper | the registry named in the app version             |
| gold originals                                              | the BOINC client                           | the BOINC project's download server               |
| the task itself                                             | nobody                                     | no network inside containers; loopback-only local |

What leaves your machine: the result files in the table in section 3, and what any stock BOINC client sends its project (host description, account details). The project stores your email address, name, IP address and account key. Other volunteers don't see your computers unless you allow it, and you can delete your account ([design](../design.md), Privacy).

Once a day the project publishes statistics at `https://boinc.usnewsmap.com/stats/`, which BOINC statistics sites read. They include your account name, country, team and credit, and your computers' hardware, but no email or IP address. To opt out, open your project preferences on the website, choose **Edit preferences**, and clear the box about exporting your data to statistics sites. The next daily export leaves you out; statistics sites may keep earlier copies, and a team founder's name stays in the team list.

Web server and scheduler logs keep IP addresses for 30 days.

Disk: the gold check keeps about 78 MB of sticky files plus the 18 page images for as long as you stay attached, and each running gold task copies them into its slot. `usnm_quality` keeps the campaign's sticky `places.txt` (`usnm_quality_places_<sha256>`). Native `usnm_qwen` keeps the sticky `<sticky/><no_delete/>` GGUF model and multimodal projector files (`usnm_qwen_model_<sha256>`) in the project directory: 5.38 GiB for the 8B `Q4_K_M` set (`apple_gpu_8b` and `nvidia_cuda_8b`) or 2.12 GiB for the 2B `Q8_0` set (`nvidia_cuda_2b` and `mt`).

## 5. Check that it works

```sh
boinccmd --get_tasks              # tasks with project URL https://boinc.usnewsmap.com/ and their state
boinccmd --get_messages 0 | grep --ignore-case usnewsmap   # the event log for this project
```

Success: a task moves from downloading to running to uploaded, and the event log shows no error for it. The project's website lists your host and tasks under your account (stock BOINC pages).

## 6. Troubleshooting

- **No tasks.** The queue sometimes runs short, so there may be none waiting. Run `boinccmd --project https://boinc.usnewsmap.com/ update` and check the event log.
- **Client will not start.** Read `journalctl -u boinc-client.service`. A slot or SELinux error needs the slots-only label; missing limits need a working user systemd session, cgroup v2 and writable delegated cgroups. Re-run the setup preview and fix its diagnostic. Do not disable the preflight to accept work.
- **The preflight says a Podman command timed out.** BOINC was not started, so it took no new tasks. The preflight tried to stop the command and the processes it had started, and left your other containers and images alone. If the message says the command could not be stopped, it may still be running and may block the next start. Podman may be stuck, or the disk or network may be slow. Run `sudo systemctl restart boinc-client.service`, which repeats the checks and starts BOINC if they pass. If the same command times out, restart the computer. That ends every program and container running on it, and clears Podman's runtime files in `/run`, where a stale file can keep Podman stuck.
- **Tasks fail at once.** Check the event log for a runtime or slot error. A hello-world check alone is insufficient; the startup preflight exercises the real task limits and mount.
- **Upload fails.** An upload error is not a completed acceptance test even if the scheduler receives a completion report. Preserve a local result when diagnosing, stop requesting new tasks, and report the upload-server message to the project operator.
- **Tasks fail after a while.** A page may need more than 1536 MiB, or the engine may have crashed. Either is a failed task, which the project sees ([boinc/allocation-and-recovery.md](../server/allocation-and-recovery.md#allocation-and-recovery)). If every task fails, detach and report it.
- **Gold downloads fail.** Make sure your network allows the BOINC project's download server. The 14 October production reports predate the project mirror and only establish that publisher-sourced inputs passed the worker's hash checks; they do not establish mirror or sticky-cache acceptance. See the [live acceptance record](../server/gold-check.md#live-acceptance-record-and-remaining-checks).

### A program that does not start on Windows

A task that fails within a second may have one of these two messages. To see it, open the task from your account page's **Tasks** list. Windows writes the sentence in your computer's language, so look for the number.

**`(0x11c7)`: "An Application Control policy has blocked this file."** Windows did not let our program run. Windows 11 has a feature called Smart App Control that only starts programs Microsoft knows or that have a signature Windows trusts. Our programs don't have such a signature. A rule set by a workplace or school can give the same message. Nothing is wrong with your computer, and you didn't do anything wrong.

**`(0x2)`: "The system cannot find the file specified", or `file missing`.** The program was downloaded, but its file was gone when the task should have started. Antivirus software that moved the file away would explain this, though we have not confirmed it on any computer. Your antivirus program's history shows whether it did.

In both cases, leave your security settings as they are. You don't need to do anything in BOINC either. The project sees these failures. When three in a row come in within a day, it can limit your computer to about one task a day for that program, to find out whether it starts now. The limit is set at the project's next check, so tasks that were already sent may still fail, and now and then a few more can arrive. Your computer can still get work for other programs, and a new version of the blocked one is tried afresh. If Windows blocks all our programs, your computer will have little or no work from us. You can leave the project attached, or remove it like any other project.

A message that no usable GPU was found is something else. Our main program did start, but it found no GPU it could use, or the part that looks for one did not work. See the GPU requirements for your system above.

## Detach

```sh
boinccmd --project https://boinc.usnewsmap.com/ detach
```

The client stops its tasks for this project and deletes the project's files, sticky files included. To delete your account too, use the project website.

## Proxmox VE (PVE) LXC client template

To provision an unprivileged Debian 13 (`trixie`) LXC container as a BOINC volunteer client on a Proxmox VE host, run `boinc/scripts/pve-boinc-ct.sh` on the Proxmox host as `root`:

```sh
boinc/scripts/pve-boinc-ct.sh --ctid 901 --name boinc-volunteer-2 --what-if
boinc/scripts/pve-boinc-ct.sh --ctid 901 --name boinc-volunteer-2
```

The script creates an unprivileged LXC container with `--features nesting=1,keyctl=1`, installs Docker and `boinc-client >= 8.2.13` from Berkeley's official Debian `trixie` repository, configures `global_prefs_override.xml`, and attaches to `https://boinc.usnewsmap.com/` using either `--authenticator-file <path>` or a newly created account named after `--account-name` (defaulting to `--name`). Because the BOINC server sets `<one_result_per_user_per_wu/>` with `--min_quorum 2`, each PVE container intended to validate a second replica of the same workunit should use a distinct BOINC account.

BOINC may use `--ram-max-pct` of the container's RAM (default 90). An 8B Qwen workunit declares a 6144 MiB memory bound, and the client compares this limit with that bound before it starts the task, so the percentage times `--memory` must be at least 6144 MiB plus headroom of about 512 MiB: 55 for a 12 GiB container (6,758 MiB). At 45 the same container's limit is 5,530 MiB, and its downloaded 8B tasks wait with "Some tasks need more memory than allowed by your preferences".

When the GPU shares system RAM, as an Intel iGPU passed into the container does, the limit doesn't cover the model. Its Vulkan buffers are GPU driver objects in shared memory: about 7 GiB for the 8B model on Iris Xe, charged to the container's memory cgroup but not to the task's working set, and not swappable while the GPU holds them. On 11 November 2026 a 12 GiB container with no swap ran such a task, and `boinc-client.service` peaked at 11.7 GiB on a 16 GiB host whose other containers and services held the rest; the host's OOM killer stopped the task. Lowering the percentage would not have prevented that. For such a container, keep `--swap` (default 2048 MiB; 4096 for a 12 GiB container) so its own process memory can move out while the GPU buffers stay, and size `--memory` so the host can hold all of it alongside its other containers' memory that cannot swap. The script also adds a `boinc-client` drop-in (`restart.conf`) that restarts the client after a failure or OOM kill, since Debian's unit has `Restart=no`.

## Remove the managed profile

First select **No new tasks** and let BOINC finish and report all queued and running work before stopping the service. Stopping BOINC with unfinished work can leave task containers paused in the profile's managed Podman storage. Removing the drop-in also removes `CONTAINERS_STORAGE_CONF` and `XDG_RUNTIME_DIR`, so restarting cannot find those containers and may recreate tasks while leaving the originals stranded. Once all work is reported, stop BOINC, remove `/etc/systemd/system/boinc-client.service.d/zz-usnm-volunteer.conf`, and restore the XML state recorded on first installation in `/etc/usnm-boinc-volunteer/boinc-client.service/backups/` (substitute the service name if different): copy back each backed-up XML file, or if `<file>.absent` is present because the file did not exist before installation, delete that XML file (or remove only this profile's settings if you added others afterward). Run `systemctl daemon-reload` before starting the client. Account data and container images are retained. Only disable the user's lingering session or remove its slots-label rule when that user or slots tree no longer needs them. Do not remove the preflight while continuing to rely on this profile's resource and isolation guarantees.

## Qwen disk requirements

Qwen's container CPU (2B) and GPU (8B) releases require **32 GiB** and **48 GiB
free** respectively, not the old 2 GiB bound. Native 2B and 8B workunits
advertise 12 GiB and 18 GiB instead. These conservative cold-cache admission
bounds also apply to warm hosts; they include extraction overlap, workspace and
reserve, not just model files. Keep image graph storage and extraction scratch
on BOINC's filesystem so its scheduler reports include that consumption. The
managed Podman profile does this and rejects insufficient free disk before
pulling or accepting work. Do not prune or reset a volunteer's existing cache to
make room automatically. See [Qwen disk accounting and
acceptance](../apps/quality.md#qwen-disk-admission-and-cold-cache-acceptance-559)
for metadata sources, exact byte bounds, native shared-model layout and live
acceptance limitations.
