# Images and deployment steps

The production stack was deployed in Azure and checked as recorded in #470. CI builds and smoke-tests
the server image; this page does not claim a fresh live check. Remaining unverified behavior is
listed below. Prod's server runs on-prem since 21 October 2026 ([boinc-onprem.md](../server/onprem.md)):
the images below are the ones the host runs, but "Deploy, in order" and the work-volume workbook
describe the Azure server, whose app, jobs, MySQL, storage and workbook `"server": "onprem"` deletes.

## What is built

| Image      | Source                            | Contents                                                                                                                                                           |
| ---------- | --------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| base       | `images/base/Containerfile`       | Pinned BOINC source and runtime dependencies; cached in the shared ACR as `usnm-boinc-base:<input-key>`.                                                           |
| bridge-bin | `images/bridge-bin/Containerfile` | Release-built `usnm-boinc` binary; cached in the shared ACR as `usnm-boinc-bridge-bin:<input-key>`.                                                                |
| server     | `images/server/Containerfile`     | The base plus project configuration, Apache/PHP, scheduler and upload CGIs, and all daemons under `supervisord`; one container.                                    |
| bridge     | `images/bridge/Containerfile`     | The server image plus the bridge binary; used by the in-VNet bridge and optional gold-bundle jobs.                                                                 |
| appver     | `images/appver/Containerfile`     | The server image plus one signed app version, built by `boinc/scripts/boinc-app-release.sh` for the publish step ([app-release.md](app-release.md)).               |
| worker     | `boinc/apps/Containerfile` (#441) | Tesseract and `usnm-boinc work`; volunteers pull it from the public GHCR package. Built and published by `.github/workflows/boinc-worker.yml` (ADR-0019 addendum). |

One container holds Apache and the daemons because the feeder and the scheduler share a System V shared-memory segment (design.md, section 2.1).

The `db_purge` daemon runs continuously with `--min_age_days 30`, archiving and
removing eligible workunit and result database records after 30 days. With
`--max_wu_per_file 1000` it closes its archive files after every 1000 workunits and
opens new ones at the next eligible workunit. Do not add
a bare `--max`: it requires a numeric argument, and a limit makes the daemon exit
once it has purged that many workunits. With no eligible work, it sleeps rather
than exits. `maintenance_delay` is 1200 seconds, so a client told the project is down (no feeder
or one not yet ready, `stop_sched`, no database) asks again after about 20 minutes, not BOINC's
default hour ([client retry behaviour](../server/feeder-refresh.md#client-retry-behaviour)).
Changes to `config.xml.template` require an image rollout; the
entrypoint renders the project's configuration at container startup. They also change the
`config.xml` SHA-256 the Qwen auto-cohort controller pins, so disable its timer before the
restart and re-pin it after ([boinc-intel-gpu.md](intel-gpu.md)).

### Why the BOINC commit is master, not the 1.6.2 tag

`batch_collect_assimilator`, which PR #441's `daemons.xml` runs, is not in the `server_release/1.6/1.6.2` tree (searched on 2026-10-13) and is in master. The Containerfile pins master at `22bbebe08e2eaac5d5e88a6d93b88e800cb6341c` (2026-10-13). Move to the first release tag that contains it when one exists. The image is still unmodified upstream source.

### Facts about the stock tools that shaped the entry point

- `make_project` creates the schema, the project tree, and key pairs in its key directory (`py/Boinc/setup_project.py`). The init mode uses tmpfs and removes the generated signing private key. The in-VNet secrets job puts the upload keys in Key Vault; the in-VNet init job uses the mounted project share and the server entrypoint's safe ensure-project mode.
- `make_project` refuses an existing project root, so the project lives in a subdirectory of the share: `/project/usnmocr`. `/project/handoff` is its sibling.
- BOINC's key generator is `crypt_prog -genkey 1024`, built with the server. The secrets job runs the image's key-generation path inside the VNet and writes the upload keys directly to Key Vault. The code-signing private key remains offline and is never made by this deployment.
- The `docker_wrapper` that `install.py` copies into the app version is built from the same source (`samples/docker_wrapper`) and left at `/usr/local/lib/usnm-boinc/docker_wrapper`. It's linked statically, because one linked against this image's glibc (2.36) exited at once on volunteers' computers with an older one ([#2675](https://github.com/tgoodyear/usnewsmap.com/issues/2675)). `boinc/scripts/check-linux-wrapper.py` refuses a Linux wrapper that needs a glibc newer than 2.31 (Debian 11, Ubuntu 20.04), in the image build and again before a release is signed. Both this build and the Mac one apply `boinc/scripts/patch-wrapper-temporary-exit.py`: the stock wrapper leaves a finish file when a task asks to be retried later, and the client then aborts that task five minutes after it restarts ([#2732](https://github.com/tgoodyear/usnewsmap.com/issues/2732)). Both also apply `boinc/scripts/patch-wrapper-suspend.py`, described [below](#stopping-work-when-boinc-is-suspended-or-quits). Both builds also apply `boinc/scripts/patch-wrapper-cpu-limit.py`: where Podman can't limit a container's CPU use, the wrapper starts it without that limit, and it reports what Podman printed when a command fails ([#2748](https://github.com/tgoodyear/usnewsmap.com/issues/2748)). In the packaged Linux BOINC service, Podman can set no limits at all. If it uses `crun`, it ignores them without a message. If it uses `runc`, it refuses to start the container, and the wrapper starts it again without the CPU, memory and process limits. The security options stay in all cases. `boinc/scripts/patch-wrapper-build-retry.py` lets it build its image with a Podman that has no `build --retry`, such as 3.4.4 in Ubuntu 22.04 ([#2675](https://github.com/tgoodyear/usnewsmap.com/issues/2675)). It also makes the wrapper go by whether the image is there, and by words such as "Error" in the output only if it can't tell, try a failed build three more times over three and a half minutes, and report what Podman or Docker printed. For a user without subordinate ids (`/etc/subuid`), Podman can't unpack the image as it is, so the wrapper builds it with Podman's `ignore_chown_errors`: all files then belong to that user, which is also who the container's root is. Both also apply `boinc/scripts/patch-wrapper-start-retry.py`: when the container can't be created or started, as on a Mac whose Podman machine is overloaded, the wrapper removes it and asks BOINC to run the task again after 10, 20 and then 30 minutes. After a fourth failure the task fails. The Linux build alone applies `boinc/scripts/patch-wrapper-usage.py`, described [below](#what-the-wrapper-reports-to-the-client). The image build and the release checks for every platform refuse a wrapper that lacks the patch for a temporary exit, for suspend, for the CPU limit or for a later start. For Linux they also refuse one without the usage patch. They don't look for the build patch.

### Stopping work when BOINC is suspended or quits

A volunteer who suspends or quits BOINC must get the computer back at once. `docker_wrapper` does that with `podman pause`, which needs a cgroup for the container. The packaged Linux BOINC service has no systemd user session, so its containers have none and the pause fails. The stock wrapper then exited, and the container ran on while BOINC showed the task as suspended ([#2796](https://github.com/tgoodyear/usnewsmap.com/issues/2796)). Up to `usnm_ocr` 1.13, all our wrappers do this.

With `boinc/scripts/patch-wrapper-suspend.py`, the wrapper tries these in turn:

1. **Pause** the container.
2. **Freeze** it, on Linux: send each of its processes `SIGSTOP`, and check in two complete process lists in a row that all have stopped. A process is stopped only after its parent has, because a parent that is starting a program (`vfork`) can't stop until the child runs it. No work is lost, and `SIGCONT` lets them carry on.
3. **Kill** it. The worker starts again from its checkpoint when BOINC resumes the task. The wrapper leaves the file `usnm_wrapper_suspended` in the slot, so the worker doesn't count this as a kill for memory.

It does the same when the client asks it to quit or stops answering, and when it gets a signal. If none of the three works, it says so in the task's output (`can't stop the container`) and keeps trying. Until one works it doesn't exit, and it goes on asking for about five minutes when Podman can't tell the container's state, because one such failure used to end the task. It doesn't start or resume a container while the task is suspended. If Podman can't resume a container that is seen to be still stopped, the wrapper tries again, so the work isn't lost. When a task ends, it removes the container, and tries for about five minutes until the container is gone. A signal that arrives while the wrapper waits for a Podman command no longer fails the task.

A new wrapper may find a container that an earlier one left. If Podman doesn't answer at that moment, the wrapper asks again for about five minutes. A suspend, a quit or a signal in that time stops the container as soon as Podman answers. If the earlier wrapper had frozen only some of the processes, the new one first freezes the rest.

When the packaged BOINC service is stopped or restarted, systemd kills everything in it: the container's processes, and also Podman's monitor, which would have recorded their end. Podman then still takes the container for running, so it neither kills nor starts it. In `usnm_ocr` 1.14 to 1.16, the next wrapper waited for such a container with nothing running. Now, when a container can't be killed, the wrapper removes it and makes a new one, and the worker goes on from its checkpoint. Podman can't even remove a container that it takes for paused, so on Linux, where Podman runs on the same computer, the wrapper renames that one, once its process is seen to be gone, and BOINC's client clears it away later ([note](../../notes/2027-01-02-dead-container-after-a-service-stop.md)).

On Windows and on a Mac, BOINC's code doesn't tell the wrapper whether a Podman command failed. So the wrapper has the shell print `usnm_command_done` after a command that worked, and counts a pause, a kill or a look at the container as failed without it. On a Mac, BOINC's helper `Run_Podman` starts Podman in a second shell and always reports success, so that second shell prints the line. `test_patch_wrapper_suspend.py` checks this for each system.

Two gaps are left. A wrapper that is itself killed can't stop anything: its container runs until the client starts the task again. A suspend also doesn't interrupt an image build. The container that comes out of the build waits for the resume.

`boinc/scripts/check_wrapper_suspend.py` tests a built wrapper with a real Podman. It looks at the container's processes after a suspend, a quit, a lost client, a signal and an abort, also while Podman fails for a time, a new wrapper takes over or the service was stopped, and fails if any of them uses the CPU. The `contrib-images` job in `ci.yml` runs it on the server image's wrapper, once for each of the three ways, and with `runc` as well as `crun`. For the third, a stand-in for `podman` hides the container's process IDs, as when Podman is a client of another machine. It also compares the CPU time and memory that the wrapper reports with what the container used, while another process of the same user is busy.

### What the wrapper reports to the client

The client uses a task's CPU time and memory for more than display. CPU time that no task reports counts as other programs' use, and above the volunteer's limit (25% by default) the client suspends computing. It also holds tasks back when their reported memory doesn't fit.

The stock wrapper takes both figures from `podman stats`. In the packaged Linux BOINC service a container has no cgroup of its own, so Podman gives the use of the whole service: all tasks together, since the client started. `boinc/scripts/patch-wrapper-usage.py` makes the wrapper add up the CPU time and memory of the container's processes in `/proc`, and report every second instead of every 10 ([how this was found](../../notes/2027-01-02-cpu-time-of-all-tasks-together.md)). If it has never been able to see those processes, it assumes one busy CPU for each CPU of the task, and 100 MB. With Docker, which gives each container a cgroup, it still asks Docker for the figures.

On Windows and on a Mac the containers run in a virtual machine, so their processes aren't in the computer's own list. The patch isn't applied there. BOINC's client counts the CPU time of those tasks itself.

`boinc/scripts/check-ocr-image.sh` runs the real OCR image under that wrapper: it reads eight drawn pages, is suspended while Tesseract works, and is quit and started again after a page. While it is stopped, no process may use the CPU. The text and layout must be byte for byte those of a run that nothing stopped. The [worker build](worker-image.md#publish-the-worker-image) runs it on every x86-64 image, before anything is pushed. With `--app usnm_ndlocr` it does this for the [Japanese image](ndlocr-lite.md), whose build runs it too. That task is one page: it stays suspended for longer than the page may take and must go on afterwards, and it is then quit and started again.

To run the check and the wrapper's own tests on a published version, also one on hold, or on another public image:

```sh
gh workflow run boinc-image-check.yml --ref main -f version=1.14
gh workflow run boinc-image-check.yml --ref main -f app=usnm_ndlocr -f version=1.1
gh workflow run boinc-image-check.yml --ref main -f image=ghcr.io/tgoodyear/usnm-boinc-worker@sha256:FULL_DIGEST
```

Both cover x86-64 Linux only. For Intel Macs, `boinc-mac-image-check.yml` makes the same stops with a published version's own Mac wrapper, a real Podman and BOINC's `Run_Podman`, on GitHub's Intel Mac runner. It has no BOINC client.

```sh
gh workflow run boinc-mac-image-check.yml --ref main -f version=1.14
```

Apple Silicon Macs, Windows and arm64 Linux still need the [check on a real computer](version-checkout.md).

## Build

The supported image builder is `boinc/scripts/build-boinc-images.sh --env <prod|dev>`. It builds
inside Azure Container Registry Tasks in the app's shared registry, tags the server and bridge
with the committed Git revision, and writes their registry digests into
`boinc/infra/boinc/env/<env>.json`. The script refuses a dirty tree for production.
Submit the updated settings through a pull request before deploying them.

The slow layers are reused when their inputs have not changed:

- `usnm-boinc-base` is keyed on the base Containerfile, BOINC source patches, and MySQL TLS
  options.
- `usnm-boinc-bridge-bin` is keyed on the Rust sources, embedded BOINC templates, lockfiles,
  `.dockerignore`, toolchain (when present), and its Containerfile.

When either key changes, only that layer is rebuilt. The server image is then built on the base
digest using the repository root as its context, and the bridge on the server and bridge-bin
digests. The shared context lets the server image copy `.well-known` files from `web/public`,
which is the single source also used by the API image. Each image is pinned in settings by
the registry-reported digest, not the local image ID. The shared registry is the app's existing
ACR; the BOINC stack grants its runtime and secrets-job identities `AcrPull` there. It has no
anonymous pull or registry admin access.

## Deploy, in order

The production BOINC regional resources use `westus2`; Static Web Apps retains its limited-region
`eastus2` setting. `boinc/scripts/provision-boinc.sh --env <prod|dev>`
uses committed settings, creates a retained stack-aware What-If preview, and deploys the Bicep.
The custom-domain CNAME and `asuid` TXT records are declared in Bicep; provisioning advances
the Container App binding and managed certificate in stages.

With images configured, provisioning starts the in-VNet secrets and project-init jobs, registers
applications, replays the configured signed app version using the publish job, and checks public
health. Project initialization is safe to rerun: completed init is skipped, and partial project
data or an existing database is not dropped automatically. The secrets job creates runtime and
upload secrets only when absent, without routing their values through the maintainer's machine.
`--what-if` creates only the retained preview, not managed resources.

The VNet includes the private Key Vault DNS zone `privatelink.vaultcore.azure.net` and its link.
The Azure Files share mounts over SMB with `mfsymlinks` plus explicit uid/gid, mode and cache
options. The MySQL server's `require_secure_transport` remains OFF pending #464's
Azure-chain and copied-project migration/rollback gates. New images require verified TLS,
but persisted project files need separate acceptance. The BOINC template's explicit
`requireSecureTransport` parameter defaults to `false`; do not opt in until those gates
pass and the maintainer has approved the deployment. The database is private to the VNet.

To record a work-volume sample, run
`boinc/scripts/start-boinc-bridge.sh --env prod --step work-volume`. This emits one JSON record
containing aggregate workunit and result counts plus BOINC's recent-credit user and host counts;
the workbook reads it from console logs. Its KQL uses a fuzzy union of both Container Apps
resource-specific tables (`ContainerAppConsoleLogs`, `ContainerAppSystemLogs`) and legacy `_CL`
tables, mapping their unsuffixed and `_s` columns and removing identical rows when both sources
are present. The standard system-log schema has no execution-name column, so the workbook
reports job activity and events rather than claiming to count job executions. Workunit
validation, assimilation and file-deletion counts are separate, potentially overlapping flags.
The bridge job is manual-triggered, so the time chart gains a point only when this step is run.

#### Work-volume acceptance after #633

Release #633's successful lifecycle jobs are not exporter acceptance: execution
`usnm-boinc-bridge-caj-prod-yjzy92x` failed with the sanitized aggregate-query error.
The follow-up for #510 reproduces a defect in the checked-in work-volume option file:
the generated file had a literal masked line instead of a password option, which
MySQL rejects before executing SQL. The work-volume branch now quotes and escapes the
tmpfs option values. TLS and certificate verification remain mandatory. This
reproduction does not prove that the deployed failure had the same cause.

CI runs the unchanged aggregate query against MySQL 8.4 using synthetic temporary
tables with the referenced columns and types from BOINC commit `22bbebe0`,
including empty tables, all state buckets and the recent-credit threshold. It
also checks option-file permissions, parsing and authentication with a synthetic
password. To run these tests locally, point `USNM_WORK_VOLUME_MYSQL_PORT` at a
disposable, loopback-only MySQL 8.4 fixture with an empty-password root account,
then run
`python3 -m unittest -v boinc/images/server/test_work_volume.py` from
the repository root. Never point this fixture test at a deployed database. These
tests do not establish the production schema or runtime grants.

Keep #510 acceptance open until an authorized operator can:

1. Build and release the reviewed server and bridge images through the normal PR
   and provisioning process; record the deployed digest and revision. Do not
   patch the running container or dispatch volunteer work.
2. From the bridge's VNet and runtime identity, verify the installed client
   version, readable CA bundle, certificate-verified TLS connection, effective
   SELECT access on `workunit`, `result`, `user` and `host`, and the referenced
   column names and types. Do not print the option file, credentials, raw rows or
   unrestricted database errors. If the query still fails, retain only an
   allowlisted numeric MySQL error code or SQLSTATE and the failure stage for
   diagnosis.
3. Run `boinc/scripts/start-boinc-bridge.sh --env prod --step work-volume`, record its
   execution ID and successful exit, and verify exactly one schema-version-1
   aggregate event in the BOINC workspace.
4. Deploy the workbook through the normal main-stack process with its required
   drift checks, and verify the latest tiles, state table and time chart consume
   that event.

Live verification requires a recent BOINC log sample and an in-VNet runtime check.
The intermittent `InsufficientAccessError` in #528 was isolated to a faulty Traffic
Manager query frontend, not missing Reader permissions. Resource-context constant
queries with no visible workspace sources did not prove absence of ingestion.
Later A/B evidence showed a changing subset of pods deny this workspace while
serving other workspaces successfully; deny assignments and the resource-ID
route were ruled out. Even the initially healthy workspace-region host later
failed. The shared client now tries independent hosts in order: workspace
region, westus, eastus, northcentralus, westcentralus, global. Retryable denial,
throttling, server or connect errors advance immediately, with at most one extra
pass and a 90s cap. Configure the order with `LOG_ANALYTICS_QUERY_HOSTS` CSV.
All use the same `https://api.loganalytics.io` audience, without IP pinning,
resolver changes or permission changes. Earlier regional 9/9 acceptance remains
historical evidence, not a guarantee of continued single-host health.
Use `boinc/scripts/validate-boinc-workbook.py --workspace <customer-GUID> --location westus2` for the nine
panels; see [query routing and retries](../server/boundaries-and-monitoring.md#workbook-query-validation).
Successful empty panels do not establish status/filter or recent-sample acceptance.

`boinc/scripts/build-boinc-images.sh` builds and pins the server and bridge artifacts.
`boinc/scripts/boinc-app-release.sh` stages, signs and publishes a selected app version on the
designated signing host without exporting its private key. These are release inputs, not
steps printed after every deployment. See [app-release.md](app-release.md) for signing and
acceptance boundaries. The code-signing private key stays offline.

## Submission file permissions

The bridge CLI stages public download inputs with mode `0644` before publication
and before `create_work`, so Apache can read them immediately. The hand-off
journal and original input snapshots remain owner-only. The bridge wrapper
executes the CLI directly; it performs no chmod or chgrp scan after submission.
Rebuild and deploy the bridge image with the updated CLI and wrapper together.
Ensure the Apache identity can traverse the existing download fan-out directories
and read a staged scan and request on the deployed Azure Files mount. Local
POSIX-mode regressions do not verify Azure Files ACLs or mount behavior.

## Known blockers and risks

- **Guardrails.** ADR-0019 documents the dedicated BOINC resource group and the two required policy waivers for Azure Files shared-key mounting and the Log Analytics shared key.
- **Network path.** Key Vault and the Files share are private-endpoint only. The secrets and init jobs run inside the VNet; the maintainer still needs a VNet path for the manual share hand-off.
- **Remaining checks.** Full Azure Files POSIX permission and lock semantics; the MySQL runtime grants and MyISAM/8.4 compatibility; required-TLS migration (#464); job managed-identity behavior beyond the successful deployment checks; shared-memory and image-size bounds.
