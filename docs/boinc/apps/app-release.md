# Releasing a BOINC app version

Runtime rebuilds retain the deployed feeder's `--allapps` interleaving and 4,096
shared-memory work slots, with an explicit query budget as described below.
Re-rendering an existing project also leaves already-correct config and
key symlinks intact; a runtime upgrade must not transiently remove its signing
paths.

### Feeder visibility

The feeder also uses stock `--purge_stale 5`: the pinned implementation multiplies
this argument by **60**, so cached slots rotate after five minutes, not five
seconds despite upstream's help text. Enumeration headroom alone cannot replace
occupied slots. On 28 October, all 111 Qwen slots remained occupied for over six
hours while an audited, untouched two-replica bounded unit was absent from the
cache and ordinary eligible host requests received zero work.

This expires cache entries, not tasks, and does not widen any plan-class window,
change validator thresholds or cancel assignments. The current project uses no
homogeneous redundancy (HR); verify all live app HR fields and workunit HR classes
remain zero before rollout. Stock stale purging can otherwise uncommit an HR
workunit and increment its target replicas, which is outside this operation's
authority. Preserve resource/quorum gates and the exact bounded policy SHA.
Rollout needs a separately coordinated feeder-only inactive boundary and proof
that the intended unit enters shared memory and is actually assigned; registration
or an unchanged ready count alone is not acceptance. Do not restart the whole
server, stop clients, or gate dispatch on a collector. The rotation does not create
new paired work; a drained production feed remains a separate failure.

`shmem_work_items` sizes the cache, **not** the database enumeration. In the
[pinned BOINC feeder](https://github.com/BOINC/boinc/blob/22bbebe08e2eaac5d5e88a6d93b88e800cb6341c/sched/feeder.cpp),
the default query budget is independently `MAX_WU_RESULTS * 2 = 200`.
With `--allapps`, each application's enumeration limit is
`floor(0.5 + feeder_query_size * app_weight / total_app_weight)`.
Nine equally weighted applications therefore got only 22 candidates each,
despite 1,000 cache slots (about 111 per app). Replicas already completed by
the requesting host still occupy that prefix: distinct-host validation correctly
blocks them, leaving eligible work beyond enumeration invisible (#860).

The cache share is a separate limit. The feeder computes each app's slot
share once at startup from weights. With nine equal weights, Qwen got 111
slots while 624–635 Qwen replicas were unsent and fewer than 20 other-app
results were waiting. Purge rotation then showed a strict GPU window for only
about 5 of every 22 minutes, so eligible pilot requests mostly received empty
replies and the client backed off (6→22→48 minutes on host 10). Qwen
therefore received weight 16 of 24: about 666 Qwen slots and 41–42 for each
other app, whose backlog was at most nine results.

On 30 October, 1,788–1,798 unsent Qwen replicas exceeded that cache share again.
With the then-active nine apps and weight 16 of 24, 4,096 slots meant about
2,730 for Qwen and 170–171 for each other app. Retirements change the active
weight sum; calculate actual shares from the database, not that historical
denominator. The larger cache requires approximately 380 MB of shared memory
rather than 93 MB; verify container memory headroom before applying it. With
that same denominator, `feeder_query_size=196608` meant 8,192 candidates per
weight-1 app and 131,072 for Qwen. The sizing invariant is that **each
positive-weight app's rounded query budget covers at least twice the entire
cache capacity**, Qwen's covers at least four times its 1,800-result ready
baseline, and Qwen's cache share covers that baseline. A Qwen feed can be set
deeper than the share, up to 20,000 ready results ([Deeper
queues](quality.md#deeper-queues)). The query budget covers that ceiling more
than four times, but **the cache share does not**: the slots rotate through such
a queue a share at a time, about 40 minutes for 20,000 results, and a class that
takes only one batch can get empty replies for most of that. To keep a deeper
queue visible at once, re-size the share before raising the target: either
Qwen's weight or `shmem_work_items`, with `feeder_query_size` raised to keep the
invariant. At weight 16 of 24, 10,000 Qwen slots need `shmem_work_items` of
about 15,000, some 1.4 GB of shared memory by the figure above, and a
`feeder_query_size` of about 720,000. The query is bounded by the rows that
exist: the Qwen enumeration returned 624 rows in 3 ms on 28 October. Tests
derive the budgets and slot shares from `project.xml` weights, so app additions,
weight changes and cache growth must still satisfy the invariant. That test
includes declared retired apps conservatively; the live database is
authoritative.

Registering apps with `xadd` does not update an existing app's weight. Apply
the `app.weight` change in the database and the rendered `feeder_query_size`
together, at a feeder-only boundary. The feeder reread trigger does not
recompute the slot shares, so the feeder process must restart; do not restart
the whole server. The Qwen auto-cohort controller pins the `config.xml` SHA-256,
so update that pin in the same rollout (its own timer is disabled first) or it
releases its window. If the half-completed replicas that only a different host
can take keep accumulating beyond the Qwen share, visibility degrades again.

This is a bounded fix, not infinite fairness: queries may enumerate roughly
196,608 joined result/workunit rows across apps per pass (rounding can vary the
total), increasing database, feeder memory and collision-check costs without
allocating more shared-memory slots. A larger blocked prefix or a full cache
of infeasible work can still hide eligible results. Recheck actual registered
app weights, ready counts, cache contents and feeder/database load before
backlog growth exhausts this headroom; update the sizing baseline and budget
together. Do not clear queues or weaken `one_result_per_host_per_wu` or quorum
to improve apparent dispatch.

#### Allocation drift detection

The guarded feeder records its actual ordered app IDs and full-precision weights
from the startup scan that creates `--allapps` slot and enumeration allocations.
The snapshot is in the container-local
`${USNM_PID_ROOT:-/var/lib/usnm-boinc}/pid_<host>/usnm-feeder-slots.json`; it is tied
to the feeder PID, Linux process start ticks and boot ID, and refreshed about once
per minute as the feeder loop advances. A snapshot over three minutes old is
unknown, even if a long-running scan or I/O delay is the cause. A reload that
changes the ordered app IDs or weights is latched even if the registry later
reverts. The independent
`feeder-slot-guard.py` checks the current **active** database apps through verified
TLS against that allocation, including changes made outside `xadd`. It rejects
stale, malformed, missing, uninstrumented, in-progress or wrong-process snapshots
and failed database checks rather than inventing a baseline for an existing feeder.
If publication and removal of the preceding snapshot both fail, that snapshot may
still appear valid until its three-minute expiry; also monitor the feeder's
`usnm-feeder-guard: allocation status unavailable` warning.

The server image's separate supervisor program emits a
`boinc_feeder_slot_guard` JSON event about every five minutes: `match`, `drift`,
`unknown`, or `maintenance`. `drift` and `unknown` both need attention; `match`
only means the allocation and registry agree, **not** that any work is eligible or
visible to a scheduler. On-prem, install and inspect the
[failed-unit check](../server/onprem.md#feeder-allocation-guard-1462);
it has no external paging by itself. Ensure the event stream and missing reports
are monitored in other environments. An old binary, a failed binary refresh, or a
stalled feeder reports `unknown`, not a clean result. A new base/server/bridge
image and a separately coordinated feeder start are required before the guard can
observe the actual allocation; merging this code does not deploy or restart it.

The guard does not change the app table, trigger `reread_db`, touch queues, widen
admission or restart anything. For drift, coordinate a **single feeder-only**
refresh under the existing supervisor and verify the resulting snapshot, actual
shared-memory visibility and eligible host assignment. Do not repeatedly restart
on `unknown` or a failed database check. [Feeder-only refresh](../server/feeder-refresh.md)
defines when a refresh is warranted, its preconditions, the operator procedure and readbacks,
the retry limit, rollback and what must stay manual; rollout acceptance is tracked in
[#1462](https://github.com/tgoodyear/usnewsmap.com/issues/1462).

Release verification remains separate from these configuration tests: confirm
the rendered runtime query size, feeder restart/cache visibility and actual
GPU returns, distinct-host validation and collection before claiming recovery.
Ship the reviewed `refresh-plan-policy.py` startup path and Vulkan definitions
already on main, not the old unconditional policy copy. The refresher preserves
operator-controlled cohort bounds while restoring missing classes closed;
registration alone does not admit work. Preview then open at most ten audited
units through `native-qwen-cohort.php --plan-class shared_8b`, under the existing
release coordination and locks. Preserve live configuration, quality metrics,
queues and pins; this code change neither deploys nor opens a cohort.

`boinc/scripts/boinc-app-release.sh` builds, stages, signs and publishes one app version on the
live server in one command:

```sh
boinc/scripts/boinc-app-release.sh --env prod --app usnm_ocr --version 1.0 --signing-host HOST --what-if
boinc/scripts/boinc-app-release.sh --env prod --app usnm_ocr --version 1.0 --signing-host HOST
```

With `"server": "onprem"` in the settings (prod since 21 October 2026) the script stops
unless it also gets `--onprem-host` and `--onprem-ct` (step 4 below). Every `--env prod`
release command on this page then takes them.

`--signing-key-dir` and `--signing-dataset` name where the private key is on the signing host:
the directory that holds `code_sign_private`, and the ZFS dataset that directory is in. Both have
defaults in the script, which match the signing host as it is set up now. `--what-if` runs the
read-only checks and prints the plan.

For a **PR-first release**, use `--prepare-only` to stage, sign and build the
immutable app-version image without publishing. On the Azure server it changes only
`images.appver`; the key stays on the signing host. After pin review, green CI and merge,
run `boinc/scripts/provision-boinc.sh --env prod` to publish and verify registration. On the
on-prem server it writes no pin: it builds the image there and prints the
`usnm-boinc-step --target publish` command to publish it with.
Preparation proves neither publication nor volunteer execution. Omit
`--prepare-only` only when immediate publication is authorized.

The release script and `boinc/scripts/install.py` support two distribution kinds
(`--kind`), listed below.

Operator staging uses a unique mode-0700 directory beneath the checkout and a
private directory beneath the signing host's root home, removed on exit. Build
inputs stay on those filesystems rather than relying on system temporary storage.

On macOS, prefix release commands with `COPYFILE_DISABLE=1` so BSD tar does not
inject AppleDouble `._*` sidecars from downloaded files' extended metadata.
These are not runtime dependencies; do not bypass the logical-name, payload-hash,
or signature checks to include them.

### Native NVIDIA experimental canary

Project participation includes production and experimental tasks, including
`nvidia_cuda_2b` and `nvidia_cuda_8b`. There is no Qwen-specific enrollment.
Ignore legacy `qwen_native_cuda_canary` values; do not rewrite account rows.
Honor effective-venue CPU and GPU choices, resource limits, pause and No new
tasks. Do not enable GPUs or change volunteers' preferences.

Rebuild the BOINC **base and server** through `build-boinc-images.sh` before
enabling this policy. Removing only the web control or XML tag is insufficient:
the older CGI contains an additional account-flag check. The base cache key
includes its removal. After rollout, verify the hashes of the CGI and image
actually served.

Native NVIDIA campaigns remain operator-bounded, independently of user profiles.
Shipped plan classes have an impossible WU interval (`min_wu_id=2`, `max_wu_id=1`),
so publishing a version does not broadly release unvalidated work. After staging
one audited native workunit through the existing CLI, preview then apply:

```sh
php boinc/scripts/native-qwen-cohort.php --project /project/usnmocr \
  --plan-class nvidia_cuda_2b --workunit ID
php boinc/scripts/native-qwen-cohort.php --project /project/usnmocr \
  --plan-class nvidia_cuda_2b --workunit ID --apply
# Operator stop: closes this class and NVIDIA/Intel Vulkan, without canceling in-flight results.
# nvidia_cuda_8b, AMD, the 6 GB class and the other independent windows have their own stops.
php boinc/scripts/native-qwen-cohort.php --project /project/usnmocr --stop --apply
```

`nvidia_vulkan_8b` can also take general admission, as `amd_vulkan_8b` does: no workunit
bounds, so any NVIDIA host the class admits takes any Qwen work. It qualified on 17 audited
units on a project host (RTX 2060 SUPER, 13 valid and none failed, October 2026). The
2B CUDA class has no such record and stays bounded. Preview, then apply:

```sh
php boinc/scripts/native-qwen-cohort.php --project /project/usnmocr --plan-class nvidia_vulkan_8b --general
php boinc/scripts/native-qwen-cohort.php --project /project/usnmocr --plan-class nvidia_vulkan_8b --general --apply
```

The marker comment `usnm-nvidia-general-admission-v1` records it, and
`refresh-plan-policy.py` keeps it across restarts. A bounded window for another class leaves
it as it is; a window that includes `nvidia_vulkan_8b` (its own, or `shared_8b`) replaces it
with that window's bounds, and the operator stop above closes it. `--stop --keep-general` is
that stop without closing general admission: it bounds-closes the same classes
(`intel_vulkan_8b`, `nvidia_vulkan_8b` and `nvidia_cuda_2b`, plus `docker_nvidia_cuda_8b`
with `--plan-class shared_8b`). Neither stop touches the independent `amd_vulkan_8b`, `nvidia_cuda_8b`,
`nvidia_vulkan_6gb_8b` or `nvidia_vulkan_2b` windows; close those with their own
`--plan-class` and `--stop`.
`intel_vulkan_8b` can take general admission too, but only after `nvidia_vulkan_8b` has it:
`--plan-class intel_vulkan_8b --general` refuses otherwise. Its marker is
`usnm-intel-general-admission-v1`, and a policy refresh keeps it. With both markers the refill
controller owns no window: each tick reports `no-owned-window` and changes nothing. `--stop
--keep-general` keeps both; `--stop` closes both. Intel went to general admission on
8 November 2026, after the fresh-pair window had found nothing to open since 4 November and
Intel's last 104 replicas were 102 valid and 2 inconclusive.

`nvidia_vulkan_6gb_8b` (partial offload for 6 GB NVIDIA cards) takes general admission on its
own, independent of NVIDIA's and Intel's, as `amd_vulkan_8b` does. Its marker is
`usnm-nvidia-6gb-general-admission-v1`, and a policy refresh keeps it. Its plan class has
`<max_gpu_ram_mb>6999</max_gpu_ram_mb>`, one below `nvidia_vulkan_8b`'s 7000 floor, so a card
the full 8B class admits never gets the 6 GB version. That matters for throughput: on the RTX
2060 SUPER the Windows 6 GB build read 25 of 25 crops (23 identical to Linux Vulkan, 3
character edits in 7,217) at a median 24.6 s per crop, against 1.8 s with full offload, about
13 times slower. Stock BOINC has no `max_gpu_ram_mb` (its plan class parser skips unknown
tags), so the base image patches the scheduler (`boinc/scripts/patch-server-gpu-ram-cap.py`).
The helper refuses `--general` for this class unless the live scheduler binary
(`cgi-bin/cgi` under `--project`) has that patch. Preview, then apply with the preview's
digest:

```sh
php boinc/scripts/native-qwen-cohort.php --project /project/usnmocr --plan-class nvidia_vulkan_6gb_8b --general
php boinc/scripts/native-qwen-cohort.php --project /project/usnmocr --plan-class nvidia_vulkan_6gb_8b --general \
  --expected-policy-sha256 BEFORE_SHA256 --apply
```

**Full-resolution 8B work stays off 6 GB cards (#2168).** A Qwen root staged with `--crop-res full` submits as `--target native-8b-full`, batch 9 (`qwen_submit.py` picks it from the root's `crop-res`, and `qwen submit` refuses either target with the other kind of root). `apple_gpu_8b`, `nvidia_cuda_8b`, `nvidia_vulkan_8b`, `intel_vulkan_8b` and `amd_vulkan_8b` take batches 8 and 9. #2173 had held Apple, Intel and AMD at `<max_batch>8</max_batch>`, because 1.20's 4,096-token context fails a whole unit on a capped full-resolution crop. Each reopened once its `usnm_qwen` 1.22 (8,192-token context) was live. On 28 November 2026 that was Linux Intel (app_version 142) and macOS Apple (145), then AMD on Linux (144) and Windows (146). Batch 9 is set per plan class, not per platform, so a class reopens only when every platform it runs on has 1.22 live.

Before deploying a change to any class's batch range, check the Qwen refill controller
(`usnm-qwen-cohort-auto.service`, `qwen-auto-cohort.py`). Its saved state fingerprints every
class's gates apart from admission bounds (`resource_gates`), so a changed batch range stops it
("Reviewed GPU resource gates changed") whenever it owns a bounded window. Deploy only while it
owns none: its last tick reports `"status": "no-owned-window"`, which it does while
`nvidia_vulkan_8b` and `intel_vulkan_8b` both have general admission (as on 27 November 2026),
and it never reaches the fingerprint check. If it owns a window, wait until that window has
closed and its `pending` is empty, and agree the change on #1445 first: moving its state aside
would also drop its admission accounting. `nvidia_vulkan_6gb_8b` keeps `<max_batch>8</max_batch>`, so a 6 GB card only ever gets half-resolution work, even with general admission. The capped full-resolution crops need the full offload's memory: the A/B peaked at 7,519 MiB on the 8 GB RTX 2060 SUPER.

`--plan-class nvidia_vulkan_6gb_8b --stop --apply` closes it and removes the marker. The
operator stop, `--stop --keep-general` and every other class's window leave it open. The
bounded fresh-pair window (`--workunit ID --fresh-pair --admit-until UNIX`) still works, and
opening one replaces general admission with that window's bounds.

`nvidia_cuda_8b` (#2314) has a window of its own, so it opens and closes while the Vulkan classes
stay as they are. A card that both the CUDA class and the Vulkan class admit gets whichever version the scheduler expects to be faster, and
closing CUDA leaves that card on Vulkan.

The class also has an `<os_regex>`, which BOINC matches against the operating system version the
client reports. The pinned Linux CUDA archive needs glibc 2.38, while the Vulkan one needs 2.34. On an
older system (Ubuntu 22.04, Linux Mint 21, Debian 12) the CUDA program ends before it reads
anything, and those computers get the Vulkan version instead. When `llama.lock` pins a new CUDA
archive, look up the glibc it needs with
`objdump -T libllama-server-impl.so | grep -o 'GLIBC_[0-9.]*' | sort -Vu | tail -1` and change the
rule if the number moved.

Open the class in three steps, each previewed first:

1. One workunit on project computers. Stage it with `create_work --no_new_results` and
   `--app_version_num` set to a loaded version that only the CUDA class has; the window refuses a
   unit without that pin. Open the window for it, then add one assignment row per test host. The
   window takes this staging (no results, `TRANSITION_NO_NEW_RESULTS`, a future transition time) as
   well as an ordinary pair of unsent results.
2. Up to ten ordinary workunits for volunteers: `--workunit ID --workunit-end ID`.
3. All work: `--plan-class nvidia_cuda_8b --general`. Its marker is
   `usnm-nvidia-cuda-general-admission-v1`. Deploy a server image whose `refresh-plan-policy.py`
   knows that marker first: an older one refuses to start rather than drop it.

`--plan-class nvidia_cuda_8b --stop --apply` closes it alone, in any of the three.

The automatic refill ([Intel GPU](intel-gpu.md#persistent-finite-nvidiaintel-refill)) runs its own
installed copies of `qwen-auto-cohort.py` and this helper, which a server image rollout does not
replace. A copy from before CUDA had its own window stops with an error while CUDA is open, unless
the refill owns no window (`"status": "no-owned-window"`). If it owns one, do this before opening
CUDA: stop its timer, install both reviewed files, set `HELPER_SHA256` to
the new helper, pin the changed settings again with `usnm-qwen-window-renew --print-pin`, run one tick
without `--apply`, and start the timer again. The new copy reads the state the old one saved.

`intel_vulkan_8b`, like `shared_8b`, takes a range of up to ten workunits (`--workunit-end`).
With both, the automatic refill keeps an Intel-only window beside NVIDIA's general admission
([Intel GPU](intel-gpu.md#persistent-finite-nvidiaintel-refill)).

The helper checks Qwen identity, model batch, disk bound, independent quorum and
target of 2, and two unsent results. It journals the old plan, atomically opens
one WU in one class and closes the other. Stock scheduler range and batch checks
enforce that window. It creates no work and changes no scientific rows, account
rows or resource choices. Normal server startup refreshes reviewed policy while
preserving existing bounded admission, including the shared Vulkan window and
closed container class. Newly introduced classes start closed; reinitialization
uses the closed template. Re-audit before opening or widening any cohort. Stop
after the cohort. The helper does not authorize general unvalidated dispatch.

AMD native Vulkan (`amd_vulkan_8b`, Linux x86-64 and Windows x64 only) installs
closed, then uses the explicitly authorized `--plan-class amd_vulkan_8b --general`
(preview, then `--apply`) after signed publication for automatic compatible-host
GPU-only batch-8 scheduling. Initial use is hardware-unverified (#885), not blocked
on a manual cohort for each volunteer. The persistent XML admission marker survives
refresh; normal GPU, memory and independent quorum gates remain intact.
It also retains an optional exact-one-WU
diagnostic window: `--plan-class amd_vulkan_8b --workunit ID` (preview, then `--apply`),
and `--plan-class amd_vulkan_8b --stop --apply` to close **only AMD**. It never
joins `shared_8b`, and neither AMD nor legacy/shared operations reset the other's
window or general mode. In particular, unqualified `--stop` does not stop AMD.
An explicit AMD stop removes the general marker and remains closed across restart.
See [AMD onboarding and pending hardware evidence](amd-gpu.md)
for signed Vulkan bundle, driver, model, quorum and optional diagnostic requirements.
Unlike the generic native cohorts above, optional AMD acceptance stages with
`acceptance_server.py --stage-fixture` and the reviewed
`create_work --no_new_results` base-image extension. Audit/admission requires
**zero results**, `TRANSITION_NO_NEW_RESULTS` and a future transition time.
After admission, dispatch adds the exact client/peer assignments to the same
audited workunit; stock targeted scheduling creates the two results itself.
Never delete generic replicas to convert an old fixture or reduce quorum/target 2. Publish the signed registry (`libggml.so` / `ggml.dll`), base and Vulkan
libraries alongside the AMD PCI helper.
`audited_workunit_id` is accepted only for this AMD targeted-staging route.
Other plans must omit it and retain their existing fresh create-on-dispatch flow;
generic unsent replicas cannot be resumed through targeted assignments.

### Linux NVIDIA 2B (`nvidia_vulkan_2b`)

`nvidia_vulkan_2b` (Linux x86-64 only, #1234) runs the 2B `Q8_0` model and projector fully
on NVIDIA cards too small for the 8B classes, such as a 6 GB GTX 1660 SUPER. BOINC detects
and assigns the card through CUDA; the app runs the same pinned `ubuntu-vulkan-x64`
llama.cpp runtime as `nvidia_vulkan_8b`, and refuses to start with less than 4,096 MiB of
free Vulkan memory. The scheduler wants >= 4,500 MB of GPU RAM and, as for
`nvidia_vulkan_6gb_8b`, BOINC 8.2.9. Both memory numbers are estimates from the model files
(2,174 MiB) plus context, not measurements; measure the peak on the first unit. The class
ships closed. Its own window admits one batch-2 workunit staged with
`usnm-boinc qwen submit --target native-2b`: `--plan-class nvidia_vulkan_2b --workunit ID`
(preview, then `--apply`), and `--plan-class nvidia_vulkan_2b --stop --apply` closes only it.

Every `boinc-quality-native.yml` run uploads the release inputs as the
`boinc-native-qwen-nvidia_vulkan_2b` artifact. `boinc/scripts/qwen_vulkan_bundle.py`
builds them from that commit's musl `usnm_qwen`, the `llama.lock`-pinned archive (links
copied as files, the two locks added) and the `libgomp.lock`-pinned `libgomp.so.1` with its
notice (`--libgomp-deb`, the package at the lock's URL); its `release.json` holds the on-prem
manifest's `release` and `worker` entries. The byte-for-byte runtime check against the signed
`nvidia_vulkan_6gb_8b` manifest returns with the first signed b12084 manifest (usnm_qwen 1.20).
Download the artifact of the merged commit, then verify it
and hand its files to the release script (on-prem flags as in step 4):

```sh
python3 boinc/scripts/qwen_vulkan_bundle.py verify --bundle "$PWD/target/qwen-2b" \
  --same-runtime-as boinc/infra/boinc/releases/prod-onprem-usnm_qwen-nvidia_vulkan_6gb_8b.json
mapfile -t inputs < <(python3 boinc/scripts/qwen_vulkan_bundle.py args --bundle "$PWD/target/qwen-2b")
boinc/scripts/boinc-app-release.sh --env prod --app usnm_qwen --version VERSION --kind native \
  --plan-class nvidia_vulkan_2b --platform x86_64-pc-linux-gnu "${inputs[@]}" --signing-host HOST ... --what-if
```

The server must first run a build with this class in its `plan_class_spec.xml`.

For `windows_x86_64` (`nvidia_vulkan_8b`, `nvidia_vulkan_6gb_8b` or `intel_vulkan_8b`, #1672),
`build-windows` takes the `llama.lock`-pinned `win-vulkan-x64` zip unchanged (`llama-server.exe`,
every `ggml*.dll`, `llama.dll`, `mtmd.dll` and `libomp140.x86_64.dll`). It adds the merged commit's
`boinc-native-windows_x86_64` artifact: `usnm_qwen_windows_x86_64.exe`, the signed
app-local Microsoft runtime DLLs and the `llama.lock` and `weights.lock` that binary was built
against (and checks at run time), each checked against the artifact's `SHA256SUMS` and
`GIT_COMMIT`. The artifact's `llama.lock` also pins the zip. Publish it held (`--hold`) until the qualification window above has passed:

```sh
python3 boinc/scripts/qwen_vulkan_bundle.py build-windows --archive llama-b8799-bin-win-vulkan-x64.zip \
  --artifact boinc-native-windows_x86_64 --source-commit COMMIT --plan-class nvidia_vulkan_8b --out target/qwen-win
mapfile -t inputs < <(python3 boinc/scripts/qwen_vulkan_bundle.py args --bundle "$PWD/target/qwen-win")
boinc/scripts/boinc-app-release.sh --env prod --app usnm_qwen --version VERSION --kind native \
  --plan-class nvidia_vulkan_8b --platform windows_x86_64 "${inputs[@]}" --hold --signing-host HOST ... --what-if
```

For `amd_vulkan_8b` ([AMD](amd-gpu.md)), both builds also take the PCI identity helper from the
same commit's native artifact, checked against its `SHA256SUMS` and `GIT_COMMIT`. On Linux, pass
the `boinc-native-x86_64-pc-linux-gnu` artifact as `--artifact`: `--binary` must be its
`usnm_qwen`, and its `usnm-amd-device-map` is added. On Windows, `build-windows` adds
`usnm-amd-device-map.exe` and takes `--amd-runtime`, an `amd-vulkan-runtime-windows_x86_64`
artifact (a `workflow_dispatch` run on `main`). It replaces only `ggml-vulkan.dll` with that
artifact's patched DLL and adds `AMD_RUNTIME_BUILD.json`, once the receipt records that DLL, the
pinned llama.cpp source and this checkout's `patch_amd_vulkan_identity.py`. The runtime artifact
may come from a later commit than the app; the manifest records its `GIT_COMMIT` for those two files. `args` then lists the
receipt as an `--extra-file`. `verify --same-runtime-as` against the last reviewed AMD manifest
leaves out the files this repository builds (the helper and, on Windows, the patched DLL and its
receipt), which differ at each commit, and requires them on both sides:

```sh
python3 boinc/scripts/qwen_vulkan_bundle.py build --archive llama-b12084-bin-ubuntu-vulkan-x64.tar.gz \
  --binary boinc-native-x86_64-pc-linux-gnu/usnm_qwen_x86_64-pc-linux-gnu --artifact boinc-native-x86_64-pc-linux-gnu \
  --libgomp-deb libgomp1.deb --source-commit COMMIT --plan-class amd_vulkan_8b --out target/qwen-amd
python3 boinc/scripts/qwen_vulkan_bundle.py build-windows --archive llama-b12084-bin-win-vulkan-x64.zip \
  --artifact boinc-native-windows_x86_64 --amd-runtime amd-vulkan-runtime-windows_x86_64 \
  --source-commit COMMIT --plan-class amd_vulkan_8b --out target/qwen-amd-win
python3 boinc/scripts/qwen_vulkan_bundle.py verify --bundle target/qwen-amd-win \
  --same-runtime-as boinc/infra/boinc/releases/prod-onprem-usnm_qwen-1.20-amd_vulkan_8b-windows_x86_64.json
```

For `nvidia_cuda_8b` on `x86_64-pc-linux-gnu` (#2314), `build-cuda` assembles the same layout as
`build` from the `llama.lock`-pinned `ubuntu-cuda-12.8-x64` tarball, which carries
`libggml-cuda.so` in place of `libggml-vulkan.so`. It adds `libcudart.so.12`, `libcublas.so.12`
and `libcublasLt.so.12` from the pinned `ubuntu-cuda-12.8-runtime-x64` tarball (nothing else from
it), and `release.json` records that tarball as `cuda_runtime`. The bundle is about 1.1 GB, inside
the 2 GiB envelope in `disk-policy.json`; `libcublasLt.so.12` alone is about 750 MB. The locks are
the checkout's, so run it from a checkout of `COMMIT`. `install.py` and `check_appver.py` refuse a
Linux CUDA version without the CUDA backend and those three libraries. Any CUDA app version for
volunteers needs the maintainer's approval, and the class stays closed (`min_wu_id`/`max_wu_id`)
until an audited workunit is opened:

```sh
python3 boinc/scripts/qwen_vulkan_bundle.py build-cuda --archive llama-b12084-bin-ubuntu-cuda-12.8-x64.tar.gz \
  --cuda-runtime cudart-llama-b12084-bin-ubuntu-cuda-12.8-x64.tar.gz \
  --binary boinc-native-x86_64-pc-linux-gnu/usnm_qwen_x86_64-pc-linux-gnu \
  --libgomp-deb libgomp1.deb --source-commit COMMIT --plan-class nvidia_cuda_8b --out target/qwen-cuda
```

On `windows_x86_64`, `build-windows-cuda` assembles `build-windows`'s layout from the pinned
`win-cuda-12.4-x64` zip, which carries `ggml-cuda.dll` in place of `ggml-vulkan.dll`. It adds
`cudart64_12.dll`, `cublas64_12.dll` and `cublasLt64_12.dll` from the pinned
`win-cuda-12.4-runtime-x64` zip, recorded as `cuda_runtime`. The locks, `usnm_qwen` and the
Microsoft runtime come from the Windows native CI artifact. The bundle is about 1.2 GB. The
approval rule and the closed class above apply here too. A bundle ran twice on Windows with an RTX
2060 SUPER on 31 December 2026, outside the BOINC client. Each run read 25 of 25 crops, with 3 of
7,187 characters different from the Windows Vulkan bundle's readings, at a peak of 7,035 MiB of GPU
memory. The project's validator accepts those CUDA and Vulkan readings as a pair
([note](../../notes/2026-12-31-qwen-cuda-vulkan-validation.md)). On 1 January 2027 one
task went through a BOINC client on each platform. Both read 32 of 32 crops on CUDA,
passed the checker and agreed with each other: 40 of 18,056 characters differed. The first two tries
on Windows failed because the model did not load within the app's 300-second limit on a computer
with 8 GB of memory. With 12 GB it loaded in 8 seconds:

```sh
python3 boinc/scripts/qwen_vulkan_bundle.py build-windows-cuda \
  --archive llama-b12084-bin-win-cuda-12.4-x64.zip --cuda-runtime cudart-llama-bin-win-cuda-12.4-x64.zip \
  --artifact boinc-native-windows_x86_64 --source-commit COMMIT --plan-class nvidia_cuda_8b \
  --out target/qwen-cuda-win
```

For `arm64-apple-darwin` (`apple_gpu_8b`, `apple_gpu_x08`), `build-macos` takes the
`llama.lock`-pinned `macos-arm64` tarball's `llama-server` and the ten dylibs the reviewed 1.20
release ships (links copied as files; nothing else from the tarball), and from the merged
commit's `boinc-native-arm64-apple-darwin` artifact its `usnm_qwen_arm64-apple-darwin` and the
`llama.lock` and `weights.lock` that binary was built against (and checks at run time), each
checked against the artifact's `SHA256SUMS`, with `GIT_COMMIT`. The artifact's `llama.lock` also
pins the tarball. Check the runtime against the last reviewed Apple
release before signing, and publish it held like any other first build:

```sh
python3 boinc/scripts/qwen_vulkan_bundle.py build-macos --archive llama-b12084-bin-macos-arm64.tar.gz \
  --artifact boinc-native-arm64-apple-darwin --source-commit COMMIT --plan-class apple_gpu_8b --out target/qwen-mac
python3 boinc/scripts/qwen_vulkan_bundle.py verify --bundle target/qwen-mac \
  --same-runtime-as boinc/infra/boinc/releases/prod-onprem-usnm_qwen-1.20-apple_gpu_8b-arm64-apple-darwin.json
```

For `mt_x08`, the CPU class, `build-cpu` assembles a bundle for x86-64 Linux, Windows and both
Macs from the `llama.lock`-pinned archives: `ubuntu-x64`, `win-vulkan-x64` without
`ggml-vulkan.dll` (the rest of that archive is the CPU build), `macos-arm64` and `macos-x64`.
`boinc-quality-native.yml` builds each on its own platform, starts its `llama-server --version`
and uploads it as `boinc-native-qwen-mt_x08-PLATFORM`. There is no ARM Linux bundle: the
upstream `ubuntu-arm64` build needs glibc 2.38, which few of our ARM computers have. The x86-64
Linux build needs glibc 2.34 and OpenSSL 3, and the Mac builds macOS 13.3.

These native-only classes do not require a container runtime. The NVIDIA and AMD Vulkan 8B and
x08 classes admit stable BOINC 8.2.4+, the NVIDIA Vulkan 6 GB and 2B profiles 8.2.9+, and the other
native classes 8.2.11+. The ordinary OCR `docker` class also admits stable 8.2.11 when
its platform runtime is available; do not require a development Mac client for it.
Native CUDA classes require a CUDA 12.4-capable NVIDIA driver (the pinned runtime
includes CUDA libraries; no toolkit, WSL or Podman), 3 GB and 7 GB of detected GPU
memory respectively, and cold disk bounds of 12 GiB and 18 GiB. This is admission
policy, **not measured Windows acceptance**. Signed publication is not evidence of
successful inference.

Windows publication must include both pinned CUDA archives in `llama.lock`: the
llama archive does **not** include `cudart64_12.dll` or the cuBLAS DLLs. The
companion runtime archive contributes 574,138,880 bytes; the selected llama-server
and DLL payload contributes 654,432,768 bytes before the small driver, locks and
Microsoft runtime. Together they fit the reviewed 2 GiB native bundle envelope
(enforced by staging). The Windows native CI artifact supplies app-local Microsoft
CRT DLLs from the installed Visual Studio redistributable, verifies their
Microsoft Authenticode signatures and records versions and hashes in
`VC_REDIST_SOURCE.json` and `SHA256SUMS`. Stage these DLLs as signed
`--extra-file` members too; staging rejects a missing mandatory CUDA or CRT
dependency, including the portable `ggml-cpu-x64.dll` backend and its
`libomp.dll` dependency from the pinned llama archive (CPU backend
discovery is required even for CUDA offload; optimized CPU variants are optional).
No volunteer should install a CUDA toolkit or manually fetch DLLs. The NVIDIA
driver's `nvcuda.dll` and Windows system APIs remain platform prerequisites.

Publication needs the maintainer's approval and runs through the session that
owns production. Preserve all existing OCR and training pins and queues. Publish only the intended Windows platform version;
the scheduler must also be upgraded, not just its plan-class XML. The persistent
project CGI is a copy, not necessarily a link to the new image's executable.
Server startup atomically refreshes it from the reviewed image before serving,
preserving already-running CGI requests. Verify the project CGI SHA256 matches
`/usr/local/boinc/sched/cgi` after the single-active-revision rollout; otherwise
old batch and account-gate code can silently prevent or misroute dispatch.
Inventory ordinarily eligible participating hosts without publishing identities.
Initially stage at most **one** audited workunit with two independent results,
digest-qualified sticky models, the correct native target and existing idempotency
journal. Record exact workunit and result IDs, then stop submitting until the
results have been examined. Do not reduce independent quorum to make a single
volunteer pass. Collect BOINC exit status, bounded stderr, backend, model and
runtime identities and available resource diagnostics; report missing measurements
rather than inferring successful CUDA execution from registration. Do not run
arbitrary commands on volunteers or override CPU, GPU or resource choices to
bypass missing hardware.

Native failures write a nonzero `boinc_finish_called` and exit nonzero; BOINC may
show **Computation error**. A bounded, fixed-schema `USNM_QWEN_FAILURE` JSON
summary enters task stderr and the scheduler result report even if output upload
fails. Windows appends it to the slot's `stderr.txt`; Unix uses stderr. Fields
cover outcome, runtime and model identities, driver, memory, timings and failure
category. They exclude raw paths, input text, prompts, account data and full logs.
BOINC uploads no output files for a failed task, so `diag.txt` follows the summary
between `USNM_QWEN_DIAG_BEGIN` and `USNM_QWEN_DIAG_END`. It is the same file a
successful task uploads, cut to its first 2 KB and last 4 KB, with absolute paths
reduced to file names. A slot I/O failure sends its error chain the same way.
Successful tasks upload three checksummed outputs. Download, signature and loader
failures can precede app startup and lack an application summary; inspect normal
BOINC status, stderr and event reports. Verify server receipt with real canary
results. Volunteers should not need to upload logs manually.

#### Production delivery snapshot (2026-10-16)

The coherent runtime from `00fbdd96` was deployed after paired-pin PR #648: the
served CGI matched the image and the public About page and footer changes were
present. That earlier rollout used an experiment flag; the new
project-participation policy removes it and requires a fresh coordinated runtime
rollout. Signed Windows native version 1.3 is registered as app versions 18
(`nvidia_cuda_2b`) and 19 (`nvidia_cuda_8b`). Each complete 38-file application
payload is 1,122,771,473 bytes, excluding the separately staged model weights. All
76 server-side file hashes and anonymous download headers were verified; both
drivers' signatures and anonymous full driver and lock downloads were also
checked. Large DLLs were not downloaded again merely to repeat those checks.

This is **publication**, not Windows GPU or failure-report acceptance. The
native versions had no assigned results at that snapshot. No extra experiment
opt-in is now required; use an ordinarily eligible host with its existing GPU choice
honored and the operator's bounded window deployed. Real GPU inference, ordinary server receipt
of the bounded failure summary, and isolated live disk-only rejection remain
open acceptance items in #559. The earlier CPU quorum canary 74 is independent
evidence, not a substitute for these Windows checks.

### Holding legacy Qwen dispatch

Before enabling split-payload inference, inventory app versions, workunits and
results read-only. For each **legacy Qwen inference container** version only, run
the reviewed operator tool in the existing server:

```sh
php boinc/scripts/hold-legacy-qwen.php --project /project/usnmocr --app-version ID
php boinc/scripts/hold-legacy-qwen.php --project /project/usnmocr --app-version ID --apply
```

Preview is the default. Apply journals the original state before deprecating that
exact app version and notifying the feeder. Replaying it is safe. It never
cancels results, rewrites workunits, changes quorum, or touches OCR, training,
native, or split-payload versions. In-flight results remain reportable. Preserve
the journal and the queue inventory from before and after. Do not re-enable the
legacy version until its cold bounds and payload are safe.

Partially completed workunits cannot simply be reissued against a new engine
digest: that would mix campaign identities and lose independent-quorum semantics.
Leave those originals held with their inputs and results intact pending an
explicit scientific disposition. Only fully unsent, audited work can be
considered for a separate idempotently staged campaign with the new engine
identity and bounds; never edit campaign submission markers or database rows to
fake migration.

1. **`--kind container` (default)**: stages a signed `docker_wrapper`, `Dockerfile`, `job.toml`
   and `version.xml` under `apps/<app>/<version>/<platform>__<plan_class>` across the five
   registered platforms (`x86_64-pc-linux-gnu`, `aarch64-unknown-linux-gnu`,
   `arm64-apple-darwin`, `x86_64-apple-darwin`, `windows_x86_64`) and the container plan
   classes (`docker`, `docker_mt`, `docker_nvidia_cuda`, `docker_mt_2b`, `docker_nvidia_cuda_8b`).
   - `usnm_ocr`, `usnm_assess`, `usnm_gold` and container `usnm_quality` use `--plan-class docker`
     (the default) and `images.worker` from `boinc/infra/boinc/env/<env>.json`.
   - Container `usnm_qwen` (#522) has its own worker images
     (`.github/workflows/boinc-qwen.yml`). Qwen uses **separate immutable 2B/8B images** with
     `docker_mt_2b` and `docker_nvidia_cuda_8b`, passed with `--plan-class` and the
     corresponding digest-pinned `--worker-image`. Qwen release checks reject legacy dual-model
     or wrong-model images using anonymous config metadata; signing is unchanged. See
     [disk policy and rollout](quality.md#qwen-disk-admission-and-cold-cache-acceptance-559).

   ```sh
   boinc/scripts/boinc-app-release.sh --env prod --app usnm_quality --version 1.0 --signing-host HOST
   boinc/scripts/boinc-app-release.sh --env prod --app usnm_qwen --version 1.0 --plan-class docker_mt_2b \
     --worker-image ghcr.io/tgoodyear/usnm-boinc-worker@sha256:... --signing-host HOST
   boinc/scripts/boinc-app-release.sh --env prod --app usnm_qwen --version 1.1 --plan-class docker_nvidia_cuda_8b \
     --worker-image ghcr.io/tgoodyear/usnm-boinc-worker@sha256:... --signing-host HOST
   ```

2. **`--kind native --binary`**: stages a native executable built by CI without `docker_wrapper`
   or a container image (#533):
   - **`usnm_quality`**: `.github/workflows/boinc-quality-native.yml` builds static musl, Mach-O
     and static-runtime MSVC executables (`usnm_quality_<ver>_<platform>[.exe]`) plus `SHA256SUMS` across all
     five platforms (`x86_64-pc-linux-gnu`, `aarch64-unknown-linux-gnu`, `arm64-apple-darwin`,
     `x86_64-apple-darwin`, `windows_x86_64`). Stage and sign each platform binary with
     `--kind native --binary <FILE> --binary-sha256 <HEX>` (writes
     `apps/usnm_quality/<version>/<platform>/` with no plan-class suffix):

   ```sh
   boinc/scripts/boinc-app-release.sh --env prod --app usnm_quality --version 1.1 --kind native \
     --platform x86_64-pc-linux-gnu \
     --binary /path/to/usnm_quality_1.1_x86_64-pc-linux-gnu \
     --binary-sha256 CHECKED_SHA256 --signing-host HOST
   boinc/scripts/boinc-app-release.sh --env prod --app usnm_quality --version 1.1 --kind native \
     --platform arm64-apple-darwin \
     --binary /path/to/usnm_quality_1.1_arm64-apple-darwin \
     --binary-sha256 CHECKED_SHA256 --signing-host HOST
   boinc/scripts/boinc-app-release.sh --env prod --app usnm_quality --version 1.1 --kind native \
     --platform windows_x86_64 \
     --binary /path/to/usnm_quality_1.1_windows_x86_64.exe \
     --binary-sha256 CHECKED_SHA256 --signing-host HOST
   ```

   - **`usnm_qwen`**: stages the native `usnm_qwen` driver binary together with the platform's
     pinned `llama-server` executable (`llama-server.exe` on `windows_x86_64`),
     `boinc/apps/qwen/llama.lock`, and `boinc/apps/qwen/weights.lock` (plus any runtime shared
     libraries) passed via repeatable `--extra-file LOGICAL=PATH` flags under
     `apps/usnm_qwen/<version>/<platform>__<plan_class>` for plan classes `apple_gpu_8b`
     (`arm64-apple-darwin`), `nvidia_cuda_8b` and `nvidia_cuda_2b` (`x86_64-pc-linux-gnu`,
     `aarch64-unknown-linux-gnu`, `windows_x86_64`), `intel_vulkan_8b`, `nvidia_vulkan_8b`,
     `nvidia_vulkan_6gb_8b` and `amd_vulkan_8b` (`x86_64-pc-linux-gnu`, `windows_x86_64`),
     `nvidia_vulkan_2b` (`x86_64-pc-linux-gnu`), and `mt` (all five
     platforms). Model files
     are staged separately as `<sticky/><no_delete/>` inputs in `download/` using the
     plan-class-specific model input templates (`usnm_qwen_8b_in` for 8B classes and
     `usnm_qwen_2b_in` for 2B/`mt` classes).
   - **`usnm_ocr_native` and `usnm_gold_native`** (#1418, `docs/boinc/apps/native-ocr.md`):
     `.github/workflows/boinc-ocr-native.yml` builds the worker, the static Tesseract and the
     locked models into one directory with its manifest, `usnm_native_build.json`, and uploads it
     as an artifact, one per platform. `--build-dir` takes that directory whole, for
     `x86_64-pc-linux-gnu`, `arm64-apple-darwin`, `x86_64-apple-darwin` or `windows_x86_64`
     (`--platform`), with no plan class. The Windows build isn't made yet: the tooling accepts it,
     and CI has no job for it (#1779). Before anything reaches the signing host,
     `boinc/scripts/check-native-ocr-build.py --platform` refuses a build for another platform, one
     whose executables aren't that platform's, one whose Tesseract isn't the version
     `ocr/engines/tesseract/Containerfile` installs, whose models aren't exactly
     `ocr/engines/tesseract/models.lock`, or whose files aren't the ones its manifest lists. It
     prints the build's `engine.image` and `engine.base`, the identity for the Gold binding in
     `gold-engine-platforms.json`. Files are named for their content, so the two apps share one
     download, and the models aren't copied into each slot. `check_appver.py` checks that layout.
     Publishing needs the app in `boinc/project/project.xml` first; both are there at weight 0,
     `usnm_gold_native` since #1607 and `usnm_ocr_native` since #1780
     (`docs/boinc/apps/native-ocr.md`, Rollout):

   ```sh
   boinc/scripts/boinc-app-release.sh --env prod --app usnm_gold_native --version 1.0 --kind native \
     --build-dir /path/to/boinc-ocr-native-x86_64-pc-linux-gnu/build --signing-host HOST
   ```

### A worker for line jobs only (`docker_lines`)

A `usnm_ocr` or `usnm_gold` version for Cherokee line jobs goes under `--plan-class
docker_lines`, on the same platforms and wrappers as `docker`, with a version number its app
hasn't used. It loads beside the live `docker` version instead of outranking it, and serves
only batch-1621 units. Why, and how line jobs and their gold are submitted, is in
`docs/boinc/apps/ocr-bundles.md`, "Line jobs".

## What it needs

- The server and bridge images in `boinc/infra/boinc/env/<env>.json` (`boinc/scripts/build-boinc-images.sh`).
  Provisioning ensures the project is initialised automatically.
- `codeSignPublicKey` in the settings: the public half of the key on the signing host.
- `images.worker`: the public GHCR worker image, by digest (below).
- SSH as root to the signing host, with the key's dataset unlocked by hand:
  `zfs load-key <dataset> && zfs mount <dataset>`, where `<dataset>` is the `--signing-dataset`
  value. The script never unlocks it.
- podman on the signing host.

## Operator-authorized Key Vault signing

The usual signing key is `code_sign_private` in an encrypted dataset on the signing host,
whose passphrase only the maintainer holds (`keylocation=prompt`). When the maintainer can't
unlock it and explicitly authorizes a release anyway, `--signing-key-file FILE` signs with the
key's backup in the home Key Vault (secret `boinc-code-sign-private`, base64, with a `sha256` tag
of the decoded key; the private operations repository describes the backup). It replaces `--signing-dataset`
and `--signing-key-dir` (giving either with it is refused), and changes nothing else:

- **Where the key may be.** A path under `/dev/shm` or `/run` on the signing host, and there a
  regular file (not a symlink) on tmpfs or ramfs, owned by root, mode 0600, not empty. Anything
  else is refused before the release stages a file. The check prints why it refuses, never the
  key.
- **That it's the right key.** Before any release file is signed, the key signs a fresh nonce
  and `crypt_prog -verify` checks it against the project's `codeSignPublicKey`, in the same
  `--network=none` server-image container, the key mounted read-only. A key that isn't the
  published one stops the release.
- **Signing.** The same `sign_executable` step as the dataset's, with the key file mounted
  read-only at `/key/code_sign_private`. Only the `.sig` files leave the signing host.
- **The log.** The release prints `OPERATOR-AUTHORIZED FALLBACK` with the file's path, never its
  contents.

Use it only with the maintainer's explicit authorization for that release. From a machine
signed in to Azure that the vault's firewall admits, with SSH to the signing host as root
(`HOST` and `VAULT` stand for them):

```sh
set -euo pipefail
dir=$(ssh root@HOST 'umask 077; mktemp -d /dev/shm/usnm-sign.XXXXXX')
# Shred and remove the key however this shell ends: success, a failed step or an interrupt.
trap 'ssh root@HOST "shred -u $dir/code_sign_private 2>/dev/null; rm -rf $dir"' EXIT INT TERM
sum=$(az keyvault secret show --vault-name VAULT -n boinc-code-sign-private --query tags.sha256 -o tsv)
[[ $sum =~ ^[0-9a-f]{64}$ ]] || { echo "error: the secret has no valid sha256 tag" >&2; exit 1; }
# The secret goes straight from Key Vault into the tmpfs file: never a variable, an argument,
# a log or a disk.
az keyvault secret show --vault-name VAULT -n boinc-code-sign-private --query value -o tsv |
  ssh root@HOST "set -euo pipefail; umask 077
    tr -d '\r\n' | base64 -d > $dir/code_sign_private
    echo '$sum  $dir/code_sign_private' | sha256sum -c --quiet -"
boinc/scripts/boinc-app-release.sh --env prod --app APP --version VERSION ... \
  --signing-host HOST --signing-key-file "$dir/code_sign_private" --onprem-host ... --onprem-ct ...
```

The trap runs when the shell exits, so run each release in its own shell, or fetch once and
make every release of a batch before the shell ends. Afterwards, check on the signing host that
nothing is left: `ls -d /dev/shm/usnm-sign.* 2>/dev/null` prints nothing.

## Steps

```mermaid
flowchart LR
  GH["GHCR worker image (public)"] -.digest.-> Stage
  subgraph sign [Signing host]
    Stage["install.py in the server image, --network=none"] --> Sign["sign_executable, --network=none, key read-only"]
  end
  Sign -->|".sig files only"| Bake["ACR Tasks: usnm-boinc-appver:app-version (re-staged, signatures verified)"]
  Bake --> Job["usnm-boinc-publish-caj-env: copy to apps/app/version, bin/update_versions"]
```

1. **Worker image.** Volunteers' Docker pulls it, so it must be public, and the project's ACR
   has no anonymous pull (ADR-0019, addendum). `.github/workflows/boinc-worker.yml` builds the
   Tesseract engine and `boinc/apps/Containerfile` on it and pushes
   `ghcr.io/tgoodyear/usnm-boinc-worker`; it runs by hand from main and writes the digest to the
   run's summary. Make the package public once in its settings, put the digest in
   `images.worker`, and commit. The script checks that an anonymous client can read that
   digest. With `images.worker` empty it builds the engine and worker in ACR Tasks instead
   (cached by input key), as a build check, and stops.
2. **Stage.** The server image goes to the signing host with a short-lived ACR pull token
   (deleted after the pull). `boinc/scripts/install.py` and `boinc/apps/`, from the committed
   HEAD, run in it with `--network=none` and write either
   `apps/<app>/<version>/<platform>__<plan_class>/` for `--kind container` (`x86_64-pc-linux-gnu`
   and `docker` by default: wrapper, `job.toml`, a `Dockerfile` pinned to the worker digest,
   `version.xml` with `<is_wrapper/>`) or `apps/<app>/<version>/<platform>[__<plan_class>]/` for
   `--kind native --binary` (the native `<main_program/>` binary, plus the `llama.lock` archive
   for `usnm_qwen`, and `version.xml` without `<is_wrapper/>`).
3. **Sign.** BOINC's `sign_executable` runs in the server image with `--network=none` and the
   key directory mounted read-only, and signs every file but `version.xml`. Only the `.sig`
   files come back. The work directory on the signing host is removed on exit.
4. **Publish.** ACR Tasks builds `usnm-boinc-appver:<app>-<version>` from
   `boinc/images/appver/`: the server image with the version directory staged again
   from the same inputs, the `.sig` files added, and the result checked by `check_appver.py`.
   The build fails on a `.sig` with no staged file, a staged file without a `.sig`, anything in
   the signatures that isn't a `.sig`, a `version.xml` that names a file that wasn't staged, or
   a signature that `crypt_prog -verify` rejects against `codeSignPublicKey`.
   `provision-boinc.sh --publish-image <digest>` deploys and runs the job
   `usnm-boinc-publish-caj-<env>` with that image (it has the share, the database and the vault,
   as the init job does). The job copies the version to the share, installs the app's templates,
   copies the committed project metadata, runs `bin/xadd` to register platforms, and runs the
   unmodified `bin/update_versions --noconfirm` in a temporary layout containing only the
   requested app, version and platform. The configuration still names the real download and key
   directories. It explicitly verifies the exact database app-version row before notifying the
   feeder: PHP `die(string)` can otherwise exit zero even though registration failed. A platform
   already on the share must be identical, byte for byte (`diff -r`): a rerun with changed bytes
   is refused, because versions are immutable and a change is a new version. The script then
   writes the image's digest to `images.appver` in the settings; commit it. Every
   `provision-boinc.sh` deploys and runs the publish job on `images.appver`, so the job stays
   and always holds the last published version (rerunning it is safe: it changes nothing when
   the version is already there). `--publish-image` overrides it for one deployment.
   Provisioning also ensures secrets, skips a completed project initialization, registers apps
   and checks the public project configuration. It refuses to overwrite partial project data or
   an existing database, and never prints a manual bootstrap checklist.

   **On-prem server** (`"server": "onprem"` in the settings, `docs/boinc/server/onprem.md`, #961).
   Give `--onprem-host` (the hypervisor host) and `--onprem-ct` (the BOINC container). Stages 1
   to 3 are the same. Step 4 sends the same build context to the container and builds
   `localhost/usnm-boinc-appver:<tag>` there with podman, `--network=none`, on the
   `SERVER_IMAGE` the server runs (`/etc/usnm-boinc/server.env`), with the same
   `check_appver.py` checks. `usnm-boinc-step --target publish` then runs the image's
   `publish-appver.sh` with the server's settings and mounts, as the Azure job did. Nothing goes
   to ACR, and `images.appver` isn't written: the on-prem host has no publish job to keep on
   it. `--prepare-only` builds the image and stops, printing the publish command to run there.

### New jobs in released workers (#2600)

A job that a released worker refuses fails on every computer it is sent to. CI's "new jobs in
released BOINC workers" check builds one job of each kind with the commit's own exporter and runs
it in the `usnm_ocr` container images volunteers have now, with the worker smoke test's options. It
fails when a worker refuses a job, or finishes it with a wrong or incomplete result.

`boinc/project/served-ocr-workers.json` lists those workers by app version and image digest, with
the job kinds each is sent. Edit it by hand in the change that releases a version, retires one or
starts sending a new kind of job; nothing compares it with the server's own versions. A new kind
also needs a job in `crates/usnm-boinc/tests/support/job_set.rs`. The server can refuse a job whose
kind isn't listed for its worker ([job-gate.md](../server/job-gate.md)); it reads the copy of the
list built into its image, so deploy the server image after a change to the list. `refuses` names jobs a worker is
known to refuse, which shows that the check can fail.

It covers one small synthetic page of each kind. `usnm_ocr_native` and the other applications
aren't in it yet.

### The column cut (#2122)

A job's engine may set `column_cut` (`usnm-boinc export --column-cut`, or a plan's `column_cut`). The engine is `deny_unknown_fields`, so a worker built before the field refuses every such job instead of reading the page whole. Release a `usnm_ocr` version whose worker has the field, and onboard its hosts with gold for the new image, before any plan sets the key; the plan's `column_cut_app_version` names that version, and its tick submits nothing while an older page version is loaded. `usnm_ocr_native` doesn't take the cut: its CPU limit is per Tesseract process, so the strips of one page would each get a full limit, and the native worker refuses the job. Jobs without the cut are unchanged: the field is not written when off, and their ids stay the same.

### Held versions

Before any OCR version comes off hold, it goes through the platform test in
[Checking a new app version before release](version-checkout.md).

A new app version outranks the older ones of its platform and plan class. BOINC's feeder
(stock `sched_shmem.cpp`) loads, of an app's versions not deprecated in the database, every
one at or above the app's `min_version` when that is set, and otherwise only the highest. A
workunit pinned with `app_version_num` is sent only with a loaded version of that number. So
when `usnm_ocr` 1.7 (107) was published on 9 November, the feeder dropped 106, and the
controller's bundles, pinned to 106, went unsent (#1687). A `usnm_gold` version whose worker
the running server's `gold-engine-platforms.json` doesn't bind gets every gold unit refused
("Gold image/base has no compatible reviewed platform binding").

So `usnm_ocr` and `usnm_gold` releases take one of two flags:

- `--hold` publishes the version deprecated. The image carries the hold (`APPVER_HOLD=1`), so
  a `--prepare-only` image published later with `usnm-boinc-step` is held too.
  `publish-appver.sh` runs a private copy of `update_versions` whose one `app_version` INSERT
  adds `deprecated=1`, so the row is held from the moment it exists: no feeder reload can load
  it, and a job that fails after the insert leaves it held. If the stock script doesn't have
  exactly one such INSERT, the publication refuses before registering anything. A journal
  (`publish-held-<app>-<version>-<platform>-<time>.json`) goes under `<project>/ops-app-versions/`
  first, and verification refuses a row it finds live.
- `--outrank-pinned` publishes it live, for an app with no pinned work.

Native `usnm_qwen` (#1672) and `usnm_ocr_native` versions may take `--hold` too, but don't have to.

For `usnm_qwen`, a class with general admission (on
Linux, `nvidia_vulkan_8b`, `amd_vulkan_8b` and `intel_vulkan_8b`) sends a new version at once,
so a version for a platform no real client has run yet, such as `nvidia_vulkan_8b` on
`windows_x86_64`, goes out held and is released with `app-version-hold.php` once a client has
downloaded, run, suspended and resumed, uploaded and validated it.

A held version can't be sent, so the client run needs a short qualification window. The class
has no per-platform admission, so for `nvidia_vulkan_8b` the window is the release itself,
isolated by checking who could receive it:

1. In the BOINC database, list the hosts that could take it: `os_name` Windows, an `nvidia`
   entry in the `gpus` list of `host.misc`, and an RPC within the last week. This server
   leaves `host.serialnum` empty, so it can't answer the question. Go on only if the test
   host (the project's Windows 11 VM with the RTX 2060 SUPER) is the only one. The read-only bridge
   step `host-eligibility` answers it without anyone reading the database credentials: as root on
   the BOINC host, `usnm-boinc-step --env prod --target bridge --step host-eligibility --wait-mins 10` (optional
   `--var ELIGIBILITY_APP=usnm_qwen --var ELIGIBILITY_DAYS=7`) prints, for each of the app's
   versions, the recently seen hosts of its OS family with a GPU of the plan class's type and
   memory bounds (`candidates`), and those whose GPU list can't be read (`uncertain`). Isolation
   holds only if `candidates` is the test host alone and `uncertain` is empty. It is a superset of
   what the scheduler would send (drivers and core versions aren't checked), the safe direction. On 10 Nov 2026
   the one other Windows host reported an AMD Radeon RX 9070 XT, which takes `amd_vulkan_8b`.
2. Release with `app-version-hold.php --action release --apply`, and confirm the test host gets
   `usnm_qwen` work on that version.
3. On the test host, check download, the run itself, suspend and resume (BOINC Manager or
   `boinccmd --task ... suspend`), upload, and that the result validates against its quorum.
4. If any check fails, hold the version again at once (`--action hold --apply`). If they all
   pass, it stays released, and the Windows helper (`setup_windows_volunteer.ps1`) and docs
   admit NVIDIA.

The first release went this way on 10 Nov 2026: app version 90 (`usnm_qwen` 1.18,
`windows_x86_64`, `nvidia_vulkan_8b`) ran two pages on the test VM. One was suspended and
resumed mid-run. Both uploaded and validated against the AMD Windows host's results, and
both became canonical. The release script in the running server image predated #1719, so
the copy from `main` went in with `podman cp`, as described below.

**A class with no host of the project's own** (Intel, AMD, Apple) can't be isolated to a test
host, so its release window is open to volunteers and has to bound itself instead.
`boinc/scripts/onprem/release-window.py` does that, as root on the BOINC host, with the operator's
authorization recorded in the journal:

```sh
python3 boinc/scripts/onprem/release-window.py --app-version ID --validated 3 --max-hours 48   # print only
python3 boinc/scripts/onprem/release-window.py --app-version ID --validated 3 --max-hours 48 --apply
```

Before opening it previews a hold: if holding would strand unfinished workunits pinned to a
version (`stranded_workunits`), it refuses to open unless `--accept-stranded` is given, and then
passes that flag to every hold, so a hold can't be refused later. Every hold that fails prints
`HOLD FAILED` on stderr with `app-version-hold.php`'s own message and the exact command to hold the
version by hand. It releases the held version with `app-version-hold.php`, then every `--poll-secs` (300) reads
the version's results reported since the release with the read-only `app-version-outcomes` bridge
step, so no database credentials leave the server container. The validator log adds an early count
of its Valid results (the log ties a Valid result to its app version, an Invalid one not). It holds
the version again at once on the first client error, validate error or invalid result, or if fewer
than `--validated` results have validated after `--max-hours`. With `--validated` valid results it
ends, leaving the version released, but only once that qualification is journaled; if the entry
can't be written it holds again. Every action and poll goes to
`/root/release-window/release-window-av<ID>-<time>.jsonl`. When a hold leaves unfinished trial units
pinned to the version, stderr and the journal say how many, and they have to be
[cancelled](trial-models.md#stop-a-trial). A read after the deadline can't qualify:
expiry is checked first. Any other exit after the release (Ctrl-C, SIGTERM, SIGHUP, a failed command
or a journal write failure) holds the version again before the tool exits, and that hold doesn't
depend on the journal; the print-only run returns at once. Exit status: 0 qualified, 2 held on a
failure, 3 held on expiry, 1 stopped or a tool error (held again; if even that hold fails, stderr
says so and the version must be held by hand).

`nvidia_vulkan_6gb_8b` on `windows_x86_64` is built and published the same way, with
`--plan-class nvidia_vulkan_6gb_8b`. The Windows build was checked on the Windows 11 test VM's
8 GB RTX 2060 SUPER: 25 of 25 crops read, 23 identical to Linux Vulkan, 3 character edits in
7,217, median 24.6 s per crop against 1.8 s with full offload. That card is above the class's
`max_gpu_ram_mb` (6999), so once the patched scheduler is live it never gets this version
again; a later check of the partial-offload path needs a card with 5,500 to 6,999 MB, or a
build run by hand. The class takes general admission as described above. The Windows helper
(`setup_windows_volunteer.ps1`) and the volunteer docs admit NVIDIA cards from 5,500 MB and
say that a 6 GB-class card runs this slower build and needs 5,120 MiB free when a task starts.
A real 6 GB card having that much free is still unmeasured.

**The first container version with the static wrapper** (#2675, `x86_64-pc-linux-gnu`) goes out
with `--hold`. CI starts that wrapper without any shared libraries, but no container job has run
with it yet. After `app-version-hold.php --action release --apply`, any Linux host the scheduler
finds eligible can get the version. Have a test host with glibc older than 2.36 attached, such as
Ubuntu 22.04 (2.35), and check there that a job downloads, runs, suspends and resumes, uploads and
validates. If any check fails, hold the version again at once.

That version was `usnm_ocr` 1.14 (114), released for Linux and both Mac platforms on 30 December 2026.
Versions 1.12 and 1.13 were published on hold and stay on hold for good. Version 1.12 failed on a
computer with Podman 3.4.4, which doesn't know `podman build --retry`. Since 1.13 the wrapper builds
without that option when Podman refuses it (#2761). It also starts the container without the CPU limit
when Podman refuses the limit (#2753), the other failure seen with Podman 3.4.4. Version 1.14 added the
suspend and quit fix (#2805), the page limit (#2764) and the build retry (#2769).

Version 1.15 (115), on worker `a5a396d1`, was released for Linux and both Mac platforms on
1 January 2027. The 1.14 wrapper can't start a container where rootless Podman uses runc and has no
cgroup to put it in. The 1.15 wrapper starts it there without the limits that runc refuses (#2835), and tries a task
again later when its container can't be started (#2858). The worker also runs in a slot whose file modes
can't be changed (#2842). Version 1.15 was the first container version of `usnm_ocr` for
`windows_x86_64`. No task has run with it on Windows yet, so it stays on hold on that platform.

**The next version is `usnm_ocr` 1.16** (116), on worker `2515087e`. It also goes out with `--hold`, for
Linux and both Mac platforms. It is the first version that can read [model trials](trial-models.md)
(#2910). Its wrapper also suspends a container whose process is just starting a program (#2885). Three
things come before the release of 1.16:

- the BOINC server runs an image built from a commit that binds this worker in
  `gold-engine-platforms.json`,
- the app's `min_version` is set to the version the live plan pins, so its unsent work still goes out,
- a gold campaign is ready for the new worker image, because `collect` holds a host's results until
  that host passes gold on it.

[Rotating a plan onto a new worker version](ocr-bundles.md#rotating-a-plan-onto-a-new-worker-version)
has the steps.

For `usnm_gold` the script also reads `gold-engine-platforms.json` from the running
`usnm-boinc-server` container. Without a binding for the worker on `--platform` it refuses,
unless `--hold`, and then it warns. Without `"server": "onprem"` it can't read the running
copy and treats the binding as missing.

`boinc/scripts/app-version-hold.php` holds and releases. It runs in the server container,
which carries it at `/usr/local/lib/usnm-boinc/app-version-hold.php` from #1687 on (copy it in
with `podman cp` on an older image). Preview is the default; `--apply` changes the database:

```sh
podman exec usnm-boinc-server php /usr/local/lib/usnm-boinc/app-version-hold.php \
  --project /project/usnmocr --journal-dir /project/usnmocr/ops-app-versions \
  --app-version ID --action release
podman exec usnm-boinc-server php /usr/local/lib/usnm-boinc/app-version-hold.php \
  --project /project/usnmocr --journal-dir /project/usnmocr/ops-app-versions \
  --action min-version --min-version 106
```

- `--action hold` and `--action release` set `deprecated` on one `usnm_ocr` or `usnm_gold`
  container (`docker`) version, or on one native `usnm_qwen`, `usnm_ocr_native` or
  `usnm_gold_native` version. `--action min-version` sets `usnm_ocr`'s `min_version`, which
  keeps every version from that number up loaded, so units pinned to an older version are still
  sent after a newer one is released. Registration keeps it: `register-apps.php` writes the
  database's `min_version` into `project.xml` for each app already registered before BOINC's
  `xadd` runs, so a later publication doesn't reset it to `project.xml`'s 0.
- Each change writes a journal first (`<action>-app-version-<id>-<time>-<random>.json` or
  `min-version-usnm_ocr-...`, with the value before), then makes the change, checks it and
  touches `reread_db`. Revert with the opposite action. A version already in the target state
  is left alone and journals nothing, but an `--apply` still touches `reread_db` again, so
  rerunning a run that stopped before its notice finishes it.
- It refuses a change that would stop a pinned version number loading on any platform while
  workunits pinned to it are unfinished, and names the platforms. Unfinished is anything that
  may still need a result sent: no canonical result and no error yet (unsent, in progress,
  awaiting validation or a retry), `need_validate` set, or not yet assimilated. A result that
  fails or times out gets a replacement, which needs the pinned version loaded. Wait for them
  to finish, set `min_version` first, or pass `--accept-stranded`.
  Units of a [model trial](trial-models.md#stop-a-trial) never make it refuse. It prints how
  many the change strands as `stranded_trial_workunits`.
- A `usnm_gold` release also needs `/usr/local/lib/usnm-boinc/gold-engine-platforms.json` (or
  `--gold-bindings FILE`) to bind the worker that the version's `Dockerfile` pins on its
  platform. A `usnm_gold_native` release needs the same for its native build.

The controller checks the other side. Before it submits bundles, it refuses a tick whose
`bundle_app_version` the scheduler wouldn't send: held, unpublished, or outranked on a
platform where it is published. The tick fails after collection, so `controller_tick` pages
on the second one. That needs a server image whose `batch-inventory` reports
`ocr_app_versions` (#1687). With an older one, each tick prints a `boinc_batch_pin_unchecked`
warning and submits as before. The order for a plan rotation is in
[boinc-ocr-bundles.md](ocr-bundles.md#rotating-a-plan-onto-a-new-worker-version).

Deployment previews use GA `az stack-whatif group create`, with the same unmanage and deny
settings as deployment, three-hour retention and Azure's baseline-based noise reduction.
Existing managed-identity principal IDs are resolved before template evaluation so role
assignment IDs remain unchanged and deterministic. Preview results still require review;
noise reduction is not evidence that all differences are real or safe.

## Test client

An end-to-end test needs a BOINC client with Docker (and an NVIDIA GPU for `docker_nvidia_cuda`
versions), attached to the master URL with a test account, that downloads a staged workunit
and returns a result that validates and is assimilated (#484). Container Apps and ACI cannot
run Docker in a container, so `boinc/scripts/boinc-test-client.sh` and
`boinc/infra/boinc/test-client.bicep` deploy a short-lived VM in its own resource
group (`usnm-boinc-test-rg-<env>`) and delete the group when the test is done:

```sh
boinc/scripts/boinc-test-client.sh --env prod --create [--sku Standard_NC4as_T4_v3] [--spot|--paygo] \
  [--authenticator-file <path>] [--what-if]
boinc/scripts/boinc-test-client.sh --env prod --delete [--what-if]
```

Flags:

- `--env <prod|dev>`: reads subscription, location and `projectUrl` from
  `boinc/infra/boinc/env/<env>.json`, and checks that the `usnm-boinc-<env>` stack is
  deployed.
- `--create`: creates `usnm-boinc-test-rg-<env>` and deploys
  `boinc/infra/boinc/test-client.bicep`. By default, cloud-init creates a fresh
  disposable test volunteer account on the server with `boinccmd --create_account`; if
  `--authenticator-file <PATH>` is given, the script reads that file into a mode-`0600`
  `@params` file and passes it to the `@secure()` `projectAuthenticator` parameter without
  putting the value in process arguments or stdout.
- `--delete`: deletes the resource group `usnm-boinc-test-rg-<env>` and everything in it, so
  nothing stands between tests.
- `--sku <SKU>`: Azure VM size (default `Standard_NC4as_T4_v3`, 4 vCPUs, 28 GiB RAM, 1x NVIDIA
  T4 16 GiB, which exercises `docker`, `docker_mt` and `docker_nvidia_cuda`).
- `--spot` / `--paygo`: deploys as an Azure Spot VM with `Delete` eviction policy (`--spot`,
  the default) or a regular pay-as-you-go VM (`--paygo`).
- `--what-if`: checks settings and prints the plan without creating or deleting resources.

`boinc/infra/boinc/test-client.bicep` provisions an Ubuntu 24.04 LTS x86-64 VM in
its own VNet (`100.64.0.0/24`, RFC 6598 shared address space) with an NSG that denies all
inbound traffic; outbound HTTPS reaches `https://<masterHost>/usnmocr/`, `ghcr.io`, and the
Ubuntu, BOINC (`https://boinc.berkeley.edu/dl/linux/stable/noble`), and NVIDIA package
repositories. Cloud-init installs Docker, `boinc-client` (>= 8.2.13 from the upstream BOINC
noble repository, using `/var/lib/boinc`), and (when an NVIDIA GPU is present) the NVIDIA
driver and `nvidia-container-toolkit`, adds `boinc` to the `docker` group, starts the client,
creates a disposable account when `projectAuthenticator` is empty, and attaches to the exact
configured BOINC master URL (for production, `https://boinc.usnewsmap.com/`). The project's
filesystem path `/project/usnmocr` is not part of that URL.

UNVERIFIED against a live deployment: cloud-init package installation, GPU detection by
`boinc-client`, workunit execution on the VM, and end-to-end result assimilation.

### Opt-in bounded client acceptance (#548)

Registration/public health is **not** execution acceptance. Add
`--acceptance-config FILE --acceptance-evidence FILE` to `boinc-app-release.sh`
to run acceptance after publication. Only a successful matching client result,
independently validated canonical result, expected nonempty outputs, and confirmed
cleanup print `release-ready`. A failure exits nonzero **without rolling back the
published version**. `--prepare-only` cannot be combined with acceptance.
`--what-if` validates and prints the acceptance plan without reserving or driving
clients. This does not change existing signing-host isolation or deployment locks.

Already-published versions can be tested without building/signing/publishing:

```sh
python3 boinc/scripts/acceptance.py --env prod \
  --app usnm_qwen --version 1.0 --platform x86_64-pc-linux-gnu \
  --plan-class docker_mt_2b --config acceptance-config.json \
  --evidence acceptance-receipt.json --timeout 1800 --dry-run
```

Remove `--dry-run` only with the maintainer's approval for the production run.
The scripts no longer take a `--coordination-claim` URL: #529, the issue it
pointed to, is closed. `acceptance.py` and `boinc-app-release.sh` both reject it.
No automation here approves paid resources or publishes an app on its own.

Example **operator-local, secret-free** config for an existing dedicated client
(the paths/transport must be adapted to the actual test installation):

```json
{
  "fixture": "qwen-cpu",
  "server_command": ["ssh", "test-server", "python3 /reviewed/boinc/scripts/acceptance_server.py --project /project --fixtures /project/acceptance"],
  "client": {
    "mode": "existing",
    "dedicated_test_client": true,
    "python_command": ["ssh", "CLIENT-HOST", "runuser -u boinc -- python3 -"]
  }
}
```

`server_command` is an argv transport accepting one JSON request on stdin and
returning one JSON receipt. Exit status 75 (`EX_TEMPFAIL`) means the transport ran
nothing: `acceptance.py` sends the same request again after `--poll-interval`, until
the run's deadline (or, for the final release, the cleanup deadline), and counts
these retries as `server_busy_retries` in the evidence. Any other failure ends the
run. Use the included server adapter **on the project
host**, as project owner, never on the signing host. It uses the existing TLS
MySQL connector and project configuration; no DB credentials leave the server.

For the current on-prem server, `boinc/scripts/onprem_acceptance.py` is a
root-local transport for that same adapter. Install it **and its adjacent reviewed
`acceptance_server.py`** in an operator-owned directory on the BOINC host. It
shares `/run/usnm-boinc-step.lock` with the bridge runner and never waits for it:
while another step holds the lock it exits 75 before reading the request, so a
production step, which can hold the lock for minutes, delays a run rather than
failing it. It checks the running `usnm-boinc-server`
container against an explicitly reviewed **local image ID**, then runs the adapter
inside that existing container as project owner UID/GID 1000. It neither creates
nor restarts a container, installs a daemon, enables assignment, stages fixtures,
nor expands the controller's forced-command SSH allowlist.

For example, an administrator's separately authorized SSH transport can use:

```json
{
  "server_command": ["ssh", "-o", "BatchMode=yes", "root@BOINC-HOST",
    "python3 /opt/reviewed/boinc/scripts/onprem_acceptance.py --expected-image sha256:REVIEWED_64_HEX_ID --project /project/usnmocr"]
}
```

Replace the example host, path and image ID with verified operator records.
Use an existing administrator transport, **not** the controller's restricted
key, and never bypass SSH host-key verification. The local image ID comes from
the inspected running container, not a mutable tag or a registry manifest digest;
both Podman's bare 64-hex form and the equivalent `sha256:`-prefixed form are accepted.
All existing fixture isolation, independent quorum, canonical output and cleanup
requirements still apply. An in-container 90-second deadline (with a five-second
termination grace) bounds the adapter even if its transport disconnects; killing
the Podman client alone would not stop a container exec process.
The host lock descriptor is also inherited by the container exec, so interruption
cannot release the project lock before that bounded backend stops. This requires
Podman's `--preserve-fds` support with the `crun` runtime (the current on-prem
configuration); unsupported runtimes fail rather than falling back without the lock.
A transport timeout is an uncertain outcome: reconcile
the durable reservation/dispatch journal before retrying; this transport never
replays a request. Installing or running this adapter is not authorized by these
instructions and needs a scoped coordination window.

`python_command` executes Python source from stdin as the **BOINC service user**,
with its normal local RPC-password lookup. For nonstandard data directories,
put `env BOINC_DIR=/path/to/data` before `python3 -`. This also permits Mac,
Windows (with an appropriate transport), and ARM test clients. Before any attachment/update, the server must verify a **dedicated assignment-only
account**: stock pinned BOINC uses the existing `user.seti_id` only-run-own-jobs
gate to serve targeted assignments and then skip ordinary/broadcast scheduling.
The account must have no team, unrelated active assignments, or unrelated
in-progress results. Its hosts/peers must belong to that account. Establish this
account deliberately, with the maintainer's approval; the runner does not change account
flags, trust, project preferences, or scheduler policy. Every dispatch/status
rechecks isolation; fixture targeting alone is not sufficient. Existing clients
must already be attached to that isolated account; acceptance only probes and requests scheduler updates,
never detaches, deletes, or rewrites their preferences. Do not select a volunteer
or any client running unrelated work.

There is **no automatic paid fallback**. To explicitly opt into the existing
Azure ephemeral infrastructure, use `"client": {"mode": "ephemeral", "sku":
"Standard_D8s_v5", "authenticator_file": "/private/test-account.auth"}` (CPU), or an explicitly approved NVIDIA SKU for a CUDA plan.
Only Linux x86 CPU/NVIDIA clients are provisionable by that template; unsupported
platform/GPU combinations fail before reservation. Each run uses a random,
run-specific resource group, including partial creates. Dedicated acceptance
VMs use the **existing isolated account**, never the template's default new
disposable account. The private regular authenticator file must have mode 0600
or stricter. Its fingerprint is verified against the isolated server account
before provisioning; the key is copied once to a run-private 0600 file to avoid
attachment to changed credentials, and removed during teardown. Provisioning uses
a parent-owned mode-0700 `.boinc-provision-<run_id>` directory so the runner also
removes credential-bearing ARM parameters if its child must be forcibly killed.
Failure to remove either private staging artifact fails cleanup. Keys are never
placed in JSON config, logs, evidence, or command arguments. Dedicated acceptance
VMs expose all CPUs and 90% RAM; existing volunteer defaults remain unchanged.
The runner invokes VM commands as `boinc` and waits for attachment. CPU counts
are **effective preference-limited CPUs**, not physical cores (`max_ncpus_pct=0`
means unrestricted); memory/disk, client
version, GPU vendor/VRAM/CUDA/compute/OpenCL capability, platform, and container runtime must meet the fixture
and current server plan class. Closed cohorts/batch mismatches are rejected;
acceptance never opens experimental cohorts or changes production trust policy.
On macOS, the probe discovers Podman through BOINC's Terminal-PATH/installer/Homebrew
locations and runs `info` through `/Library/Application Support/BOINC Data/Run_Podman`,
not the login user's separate Podman machine. Structured runtime output must confirm
a working server; an empty successful helper response is insufficient. Unavailable,
timed-out, or unlaunchable optional runtimes do not reject native apps or prevent
trying a fallback runtime. Mac RPC updates also discover the installed BOINC app's
`boinccmd` when the service user's PATH is restricted.
Because stock workunit routing binds a numeric version rather than an exact
app-version ID, reservation rejects another active platform/plan at the same app
and numeric version. Use distinct candidate version numbers per platform/plan;
the runner never globally deprecates other versions to force routing.

#### Pre-staging an acceptance fixture

Before running, the operator stages licensed test inputs in the project's normal
hashed download hierarchy, installs the reviewed app's existing input/output
templates and any app-specific validator job registry, and writes
`/project/acceptance/qwen-cpu.json`. The fixture includes its app-native workunit
identity (for example, `usnm_qwen_` plus its actual job hash); the adapter refuses
an identity already present in the database rather than renaming it and breaking
validator identity binding. Stage a fresh job identity for each acceptance run.
The adapter creates one fresh host-targeted workunit, **not** a claim on production queue work. Example
manifest shape (replace input names/digests and resource bounds with the reviewed
fixture's actual requirements, including cold image/model extraction space):

```json
{
  "release": {"app": "usnm_qwen", "version_num": 100, "platform": "x86_64-pc-linux-gnu", "plan_class": "docker_mt_2b"},
  "workunit_name": "REPLACE_WITH_ACTUAL_APP_WORKUNIT_NAME",
  "account_id": 42,
  "batch": 12,
  "min_quorum": 2,
  "peer_host_ids": [3],
  "profile": {"cpus": 4, "memory_bytes": 6442450944, "disk_bytes": 42949672960, "gpu": "none"},
  "input_template": "usnm_qwen_acceptance_in",
  "output_template": "usnm_qwen_out",
  "inputs": [{"name": "fixture-physical-input", "sha256": "REPLACE_WITH_ACTUAL_SHA256"}],
  "outputs": [{"name": "result.json", "kind": "json", "equals": {"unit_error": null}, "nonempty": ["transcription"]}]
}
```

Stage an acceptance-specific input template whose explicit quorum, replica,
RAM/disk, error/result limits and deadline match the manifest/runner bounds:
`min_quorum=target_nresults=Q`, `max_error_results=1`,
`max_total_results=max_success_results=Q+1`, resource bounds equal `profile`,
and `delay_bound=14400`. A stock production template may override CLI flags;
conflicts are rejected before reservation/provisioning, and effective database
workunit fields are verified after creation and before accepting output. The
manifest quorum must also be satisfied by successful validated results from all
approved distinct hosts, not merely by an early canonical ID. Input hashing is
streamed in bounded chunks, including multi-gigabyte native model payloads.

List **all** template inputs in positional order, with actual content hashes, and
all required canonical outputs. JSON checks use dotted object keys; `text` checks
require non-whitespace UTF-8, `xml` checks require well-formed XML. Use the
application's actual result schema; this example is not a ready-to-submit Qwen
job. Project host assignments must already be enabled. The manifest quorum is
never reduced by the runner: `peer_host_ids` must name exactly quorum-minus-one
existing dedicated independent peers (distinct from the driven client). The adapter
adds only exact-workunit, exact-host assignments for these peers; it never opens
work to an entire account/team. Those peers must already be compatible and
attached/running on the same isolated account; absent consensus correctly times out. A
single-client structural-validation fixture is suitable only where the app's
existing scientific/trust policy permits it, not as a consensus bypass.

Fixture reservation and dispatch intent are durable and serialized per fixture.
An interrupted/uncertain dispatch is never retried automatically. After a
transport failure, inspect the server's `*.reservation.json` and actual BOINC
workunit before manual recovery. Releasing a fixture does not delete/cancel its
workunit, outputs, or validation history; late results remain reportable. The
runner never mutates project trust, validation, or queue-allocation policy.

Every catchable exit (success, timeout, command failure, SIGINT/SIGTERM/SIGHUP)
attempts fixture release and ephemeral-client teardown. Teardown has its own
bounded budget and polls until the resource group is absent; an unconfirmed
delete makes acceptance fail and records the exact group for recovery. Recovery
can use `boinc/scripts/boinc-test-client.sh --env prod --delete --resource-suffix <run_id>`
without an authenticator file. If the runner itself is killed or its host fails,
also reconcile/remove its local `.boinc-acceptance-<run_id>` credential copy and
`.boinc-provision-<run_id>` parameter directory; these private artifacts are ignored
by Git but must not be retained or committed. As with
any process, SIGKILL, host failure, or an unavailable control plane needs operator
reconciliation using the run ID/resource group; no cleanup guarantee is possible
under those conditions. Total run defaults to 30 minutes (maximum 4 hours),
commands to 120 seconds, cleanup to 10 minutes (maximum 30 minutes).

Evidence is created exclusively with mode 0600 and contains the exact release,
host/resource preflight, canonical result ID, output hashes/sizes, and cleanup
outcome. Raw RPC state, authenticators, DB errors, output transcription, and
subprocess stdout/stderr are never logged or persisted. Canonical bytes are
retrieved only to check their hashes/lengths and the server-side output contract.
Canonical bytes can be read from the upload hierarchy or, after completed
assimilation, the exact workunit/batch collected-output path. Moves during
collection are retried safely. Missing files in both locations, registration
alone, and a successful upload without independent validation cannot pass. Evidence paths must be new for each run.

Offline tests (mock Azure/BOINC; no Docker or resources needed):

```sh
python3 -m unittest discover -s boinc/scripts -p test_acceptance.py
```

## Mac app versions

Contribute build scripts and public settings through a PR. Runtime changes made
inside the Container App disappear on rebuild. A contributor can build and test
native ARM workers and wrappers without server or signing-key access; the
maintainer publishes and signs from the merged commit.

1. Merge the native build changes, then dispatch `boinc-worker.yml` from `main`.
   Verify both architecture checks and anonymous pulls, and commit its index
   digest as `images.worker` through a PR. Follow the cohort drain procedure in
   [docs/boinc/apps/worker-image.md](worker-image.md#publish-the-worker-image).
2. Dispatch `boinc-mac-wrapper.yml` from the same reviewed commit. Download the
   `boinc-mac-wrappers` artifact: `docker_wrapper_arm64`, `docker_wrapper_x86_64`,
   `BOINC_COMMIT`, and `SHA256SUMS`. Alternatively, on a Mac with Xcode:

   ```sh
   bash boinc/scripts/build-mac-wrapper.sh --out /tmp/mac-wrappers
   ```

   The script checks out exactly the BOINC commit pinned by the server Containerfile,
   applies `boinc/scripts/patch-mac-wrapper.py` to fix the `Run_Podman` `--format` pipe
   quoting bug in `samples/docker_wrapper/docker_wrapper.cpp` (`get_container_state`),
   `boinc/scripts/patch-wrapper-temporary-exit.py` so a task short of memory can be
   retried later ([#2732](https://github.com/tgoodyear/usnewsmap.com/issues/2732)),
   `boinc/scripts/patch-wrapper-suspend.py` so a suspend stops the work where a container
   can't be paused ([#2796](https://github.com/tgoodyear/usnewsmap.com/issues/2796)),
   `boinc/scripts/patch-wrapper-cpu-limit.py` so the wrapper reports why Podman failed
   and starts a container without the limits Podman refuses
   ([#2748](https://github.com/tgoodyear/usnewsmap.com/issues/2748)), and
   `boinc/scripts/patch-wrapper-build-retry.py` so it can build with an older Podman
   and doesn't fail a task over a build that worked or could work
   ([#2675](https://github.com/tgoodyear/usnewsmap.com/issues/2675)). It then
   builds both Mach-O executables and records checksums. The artifact is a BOINC
   code-signing candidate, not an Apple-notarized installer. The checksum file and the
   source-pin file check integrity and consistency; use artifacts from a trusted, reviewed
   build. Record the workflow run, commit and SDK in the release evidence.

3. On the maintainer's checkout, verify the artifact checksums and use the
   existing offline-signing release path with the selected platform:

   ```sh
   (cd /tmp/mac-wrappers && shasum -a 256 -c SHA256SUMS)
   # Run from the clean repository checkout, using the checked checksum below.
   boinc/scripts/boinc-app-release.sh --env prod --app usnm_ocr --version 1.1 \
     --signing-host HOST --platform arm64-apple-darwin \
     --wrapper /tmp/mac-wrappers/docker_wrapper_arm64 \
     --wrapper-sha256 CHECKED_SHA256 \
     --wrapper-source-pin /tmp/mac-wrappers/BOINC_COMMIT --what-if
   ```

   Remove `--what-if` to stage, sign and publish. For Intel Mac use
   `x86_64-apple-darwin` and `docker_wrapper_x86_64`. The script requires a worker
   index containing the corresponding native Linux child, validates the wrapper's
   architecture, checksum and source pin, and signs the frozen bytes on the
   signing host. Mac binaries are never executed on that Linux host. A new
   platform can share a version number only when its shared templates agree;
   existing platform files remain immutable. Changed image, wrapper or job
   configuration requires a new version. On the Azure server, commit the resulting
   `images.appver` setting; the on-prem server writes none.

4. Reserve a synthetic or cached-page `usnm_ocr` job for an ARM Mac client,
   then verify scheduler selection, signed download, native execution, upload,
   validation, assimilation and bridge collection. Repeat on an Intel Mac when
   available. Check pause and resume, client restart and reboot, then run a
   matched gold campaign before calling Mac support complete.

### Linux ARM and Windows wrappers

The `boinc-windows-wrapper` workflow builds `docker_wrapper_windows_x86_64.exe` with
`boinc/scripts/build-windows-wrapper.ps1 -Out DIR`, from the BOINC commit that the server
Containerfile pins and with the four patches below. Its artifact also holds `SHA256SUMS` and
`BOINC_COMMIT`. The workflow checks the platform, the patches and the source pin, and that the
program loads only Windows' own DLLs. It doesn't start a container: test each new build by hand on
Windows with WSL, including suspend, resume, quit and reopen, before publishing it.

The repository has no build for the `aarch64-unknown-linux-gnu` wrapper. Build it from the same
BOINC commit, after patching the source with `python3 boinc/scripts/patch-wrapper-temporary-exit.py
--source samples/docker_wrapper/docker_wrapper.cpp` and then the same command with
`patch-wrapper-cpu-limit.py`, `patch-wrapper-build-retry.py`, `patch-wrapper-suspend.py`,
`patch-wrapper-start-retry.py` and `patch-wrapper-usage.py`, in that order.

The release script refuses a wrapper without any of these patches except `patch-wrapper-build-retry.py`
on every platform. It looks for `patch-wrapper-usage.py` only in Linux wrappers, as it applies to no other. A stock one can lose a task that asks to be retried later
([#2732](https://github.com/tgoodyear/usnewsmap.com/issues/2732)), and lets a container run on after
a suspend where it can't be paused ([#2796](https://github.com/tgoodyear/usnewsmap.com/issues/2796)).

### Mac test findings

The standalone Mac spike found an upstream `Run_Podman` command-quoting failure
when restarting a paused container, which `boinc/scripts/patch-mac-wrapper.py`
fixes during `boinc/scripts/build-mac-wrapper.sh` ([Mac tests without a project
server](../../notes/2026-10-14-buda-mac-offline-tests.md)). Native image execution
succeeds; BOINC lifecycle behavior still needs full client and server validation
on a reserved Mac workunit. See
[#476](https://github.com/tgoodyear/usnewsmap.com/issues/476),
[#533](https://github.com/tgoodyear/usnewsmap.com/issues/533) and the separate
[BUDA evaluation PR #503](https://github.com/tgoodyear/usnewsmap.com/pull/503).
These release tools contribute to #476 without closing it or the BUDA spike
#481.
