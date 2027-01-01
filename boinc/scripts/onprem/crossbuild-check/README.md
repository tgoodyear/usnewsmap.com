# Native OCR cross-build check

[#1418](https://github.com/tgoodyear/usnewsmap.com/issues/1418). Once a day, `native_crossbuild_check.py` takes 10 pages that Windows native hosts returned in the last 24 hours (seeded by the date, spread evenly over hosts), reads each scan again with the Linux build, and compares the two texts. No agent is involved.

Per page it records the CER of the Windows text against the Linux text and the character ratio Windows/Linux. Before reading, it refuses to run unless `usnm_tesseract` is a recorded Linux build's `engine_base` and each model is the locked one. A returned result that doesn't match its dispatch request (job id, scan sha256, engine), its text checksum or UTF-8, or whose scan isn't the named bytes, is reported as `invalid`, not as a build difference. A missing `spool/` or `dispatch/jobs/` is an error that records nothing, and a job is sampled once. The window is the result's `completed_at`. A page is flagged at a CER over 10%, a word-multiset F1 under 0.9, a ratio outside 0.9 to 1.1, a scan whose bytes aren't the ones the job named, or a Linux read that failed. It writes `crossbuild-<date>.json` and `state.json` to `/var/lib/usnm-crossbuild-check/`, prints one summary line to the journal, and exits 3 if any page was flagged.

The Linux read is the worker's: `usnm_tesseract <scan> <base> -l <profile> --psm 3 --dpi 300 txt alto` with `OMP_THREAD_LIMIT=1` and the locked models, from the Linux build's own `usnm_tesseract` (compare its sha256 with `engine_base` in `native-build-trust.json`; the report records it). Two pages are read at a time, one thread each, niced, in a 200% CPU quota.

## Hard pages (Windows instance only)

Some pages are bad for both builds (small-type ads; LoC's own text is poor). With `XB_LOC_TEXTS` set in the env file to a directory of LoC text (`<sn>/<date>/ed-<n>/seq-<m>.txt`, the same layout `native_ocr_parity.py` reads as references), the check also compares each page's two texts with LoC's. A page that would be flagged, whose Windows and Linux CERs against LoC are both over 0.5 and within 0.05 of each other, is reported as `hard_page` and not flagged (#1919: 10-17 seq-4 was 0.796 and 0.798). The row keeps the CER and word F1 of all three pairs (`windows_vs_loc`, `linux_vs_loc`). More than 3 hard pages in one day is an alert (`HARD-PAGE-ALERT`, exit 3, counts as a flagged day), since it means the sample or the build has drifted. A page with no LoC text is judged on the two builds alone (`"loc": "missing"`). The Linux replication instance leaves `XB_LOC_TEXTS` unset, so its limits (CER 0.01, ratio 0.98-1.02, F1 0.98) are unchanged.

## What to expect

The same engine and models differ by 1% to 8% per page across builds, mostly page layout and not characters (the 30-crop challenge gave CER 7.19% on Windows against 7.16% on Linux). Measured on 13 Nov 2026, Windows `fd620775...` against the Linux engine `21877bc3...`: CER 0.9%, 1.3%, 2.1%, 4.5% and 8.0% (a page with a segmentation miss), with character ratios of 0.99 to 1.01. So the limits are loose: ratio 0.9 to 1.1, word F1 0.9 (insensitive to column order), CER 10%. Each daily JSON records the CER, F1 and ratio distributions (`summary.*_distribution`); tighten the limits after two weeks of them.

## Escalation

- A flagged day: with `TRACKING_ISSUE` set the script appends the flagged pages to that issue through `gh` (needs a `gh` login or `GH_TOKEN` for the service user; failure is logged and not fatal).
- Two flagged days in a row: the summary line ends `PAUSE-REVIEW`. That is the cue to ask the Compute Coordinator to pause the native plan. The check pauses nothing.

## Install

Runs on the scan-fetch container, which has the kept scans on a local path. `<scans>` and `<loc-bulk-ocr>` below stand for the scan root and the directory of LoC's bulk OCR archives. The real paths are in the private operations repository. As root:

1. `useradd --system usnm-crossbuild`. Copy `native_crossbuild_check.py`, `boinc/project/native-build-trust.json` and `ocr/engines/tesseract/models.lock` to `/opt/usnm-crossbuild/`. Put the Linux native artifact's `usnm_tesseract` (sha256 `21877bc3...`) in `/opt/usnm-crossbuild/linux-build/` and the locked models there as `tessdata/<model>.traineddata` (at least `eng`), plus `tessdata/configs/alto` (`tessedit_create_alto 1`) and `tessdata/configs/txt` (`tessedit_create_txt 1`). The service user needs read access to all of it.
2. `/etc/usnm-crossbuild-check.env`:
   ```
   HANDOFF_DIR=<directory with spool/<job>/ and dispatch/jobs/<job>/ for native-feed-5's collected results>
   SCANS_DIR=<scans>
   TRACKING_ISSUE=1418
   CER_LIMIT=0.10
   F1_LIMIT=0.90
   ```
   `HANDOFF_DIR` has the layout the bridge's `spool-out` step writes (`spool/<id>/host_id`, `usnm_<id>__file_result.json`, `usnm_<id>__file_text.txt`) next to the dispatch records (`dispatch/jobs/<id>/request.json`). Read it from where the plan's collect step leaves it; the check opens no new path.
3. Copy the two units and `usnm-crossbuild.slice` to `/etc/systemd/system/`, then `systemctl daemon-reload && systemctl enable --now usnm-crossbuild-check.timer` (06:30 daily, Nice=19, CPUQuota=200%). Try it with `systemctl start usnm-crossbuild-check.service` and read `journalctl -u usnm-crossbuild-check`. `gh` for the issue comments needs a login or `GH_TOKEN` for the service user; without it the check still writes its JSON.

## Second instance: Linux replication check

A same-build check of Linux native while Linux results have no other cross-check: `usnm-crossbuild-linux.service` and `.timer` (07:00 daily) sample plan native-feed-4 results from host 13 whose `engine.image` starts with `4d6e2a3b` and re-read them with the identical Linux build (`/opt/usnm-crossbuild`, the same `usnm_tesseract`). The same build should reproduce its own text almost exactly, so the limits are tight: CER at most 0.01, ratio 0.98 to 1.02, word F1 at least 0.98.

Where it runs, and which tier that makes it. The scan-fetch container's CPU has AVX2 and no AVX-512: `/proc/cpuinfo` there lists `avx2` and no `avx512f` (checked on 14 Nov 2026). The check re-reads host 13's output, and host 13 is a Ryzen 9 3900X, also AVX2 with no AVX-512. So the check compares **same build, same SIMD level**, and the strict limits above are the right tier. Pointed at a host with AVX-512 (host 9, an i7-1185G7), it would be a **cross-SIMD** pair of one build, whose tier is CER at most 0.002 and word F1 at least 0.995 (`CROSS_SIMD_SAME_BUILD` in `native_spot.rs`, [native-ocr.md](../../../../docs/boinc/apps/native-ocr.md)); label and judge such a run by that tier, not by the strict one.

Instances differ only in selector, limits, state and tag (the script takes each as a flag, with an `XB_*` env fallback: `--image`/`XB_IMAGE`, `--host`/`XB_HOSTS`, `--plan`/`XB_PLAN`, `--cer-limit`, `--f1-limit`, `--ratio-min`, `--ratio-max`, `--label`). With no selector the script samples the Windows builds, as above. `--image` takes a digest prefix and must match a build in `native-build-trust.json`.

|                                                    | Windows                          | Linux replication                |
| -------------------------------------------------- | -------------------------------- | -------------------------------- |
| Units                                              | `usnm-crossbuild-check`          | `usnm-crossbuild-linux`          |
| Time                                               | 06:30                            | 07:00                            |
| Env file                                           | `/etc/usnm-crossbuild-check.env` | `/etc/usnm-crossbuild-linux.env` |
| State dir (`state.json`, `crossbuild-<date>.json`) | `/var/lib/usnm-crossbuild-check` | `/var/lib/usnm-crossbuild-linux` |
| Syslog tag                                         | `usnm-crossbuild-check`          | `usnm-crossbuild-linux`          |
| Summary line starts                                | `crossbuild <date>`              | `crossbuild [linux] <date>`      |

Both services run in `usnm-crossbuild.slice` (200% CPU, 4 GB in all), so overlapping runs share the two-core budget instead of adding up. Streaks (`PAUSE-REVIEW` after two flagged days) and the checked-job list live in each state dir, so they never mix. The Linux instance's `/etc/usnm-crossbuild-linux.env`:

```
HANDOFF_DIR=<directory with spool/ and dispatch/jobs/ for native-feed-4's collected results>
SCANS_DIR=<scans>
TRACKING_ISSUE=1418
CER_LIMIT=0.01
F1_LIMIT=0.98
RATIO_MIN=0.98
RATIO_MAX=1.02
IMAGE_PREFIX=4d6e2a3b
HOST_ID=13
PLAN=native-feed-4
```

Install (after the handoff pre-step below): the first install step above already provides `/opt/usnm-crossbuild`; add the env file, copy `usnm-crossbuild.slice`, `usnm-crossbuild-linux.service` and `.timer` to `/etc/systemd/system/`, then `systemctl daemon-reload && systemctl enable --now usnm-crossbuild-linux.timer`, and try `systemctl start usnm-crossbuild-linux.service` and `journalctl -t usnm-crossbuild-linux`. The handoff directory is filled by the pre-step drop-in below.

Both units set `TimeoutStartSec=6h`: the Linux re-read took 2h20m under load. Do not keep a local drop-in for it.

Tests: `python3 -m unittest boinc/scripts/test_native_crossbuild_check.py`.

## Handoff pre-step (scan-fetch container)

The check reads `HANDOFF_DIR`; on the scan-fetch container a pre-step fills it from the hand-off store before each run. Since the on-prem move (#1367) that store is a directory on the BOINC server container, and `fetch_handoff.py` reads it through the host's step runner: `archive-list` and `archive-read` over the controller's ssh key (`step_command` in `--config`, default `/etc/usnm/boinc-priority-controller.json`; `handoff_ssh.py` from `--scripts-dir`, default `/opt/usnm/boinc/scripts`), as the plan's own tick reads journals. `--handoff auto` (the default) does so when the plan's flags file beside `--config` has `--ssh-reads`; `--handoff azure` keeps the old route. Nothing is written to the store and no Azure request is made. It lists `spool/*__file_result.json` changed within the window plus a day (a result file is written when the job is collected, after its `completed_at`), reads them, and then proceeds as below. The Azure route, still available, downloads with `az storage blob download-batch --auth-mode login`, that is the machine's own managed identity (the one the BOINC controller reads the store with). No SAS, keys or connection strings, and nothing is written to the store. It downloads every `spool/*/*__file_result.json` manifest, keeps those whose `engine.image` is selected and completed within `--days` (newest first, up to `--max-jobs`), then copies each kept job's `spool/<job>/` files and `dispatch/jobs/<job>/request.json` into `--dest`, replaced as a whole.

Selection: with no `--image`, the Windows builds in `native-build-trust.json`; with `--image <prefix>`, the recorded builds that digest prefix matches (any platform); with `--host <id>` (repeatable), only jobs whose `spool/<job>/host_id` matches. The handoff data has no plan name, so there is no plan selector: the image and host pair identify the plan.

Install, as root, after the units are in place (copy `fetch_handoff.py` to `/opt/usnm-crossbuild/`; on the BOINC-host route root needs the controller's ssh key, `/root/.ssh/usnm-boinc-step`, and the controller checkout in `/opt/usnm`; the Azure route also needs `az login --identity` once as root so `/root/.azure` holds the identity):

1. Copy each instance's drop-ins into `/etc/systemd/system/`: `usnm-crossbuild-check.service.d/handoff.conf`, `usnm-crossbuild-check.timer.d/eastern.conf`, `usnm-crossbuild-linux.service.d/handoff.conf` and `usnm-crossbuild-linux.timer.d/eastern.conf`. The `handoff.conf` files add `ExecStartPre=+` (root, outside the unit's sandbox; `AZURE_CONFIG_DIR=/root/.azure` and, for that step only, `HOME=/root` so `az` finds the identity while the check itself keeps the service user's `HOME` for `gh`) and `TasksMax=128` for `az`'s threads. The Windows instance fetches into `/var/lib/usnm-crossbuild/handoff` and the Linux one (`--image 4d6e2a3b --host 13`, last 2 days, at most 30 jobs) into `/var/lib/usnm-crossbuild-linux/handoff`. Each `eastern.conf` resets `OnCalendar` and sets 06:30 and 07:00 in `America/New_York`, whatever the host's time zone.
2. Set `HANDOFF_DIR` in each env file to the same directory as its drop-in's `--dest` (`/var/lib/usnm-crossbuild/handoff` for the Windows instance, `/var/lib/usnm-crossbuild-linux/handoff` for the Linux one).
3. `systemctl daemon-reload && systemctl restart usnm-crossbuild-check.timer usnm-crossbuild-linux.timer`; check `systemctl list-timers 'usnm-crossbuild*'`.

## LoC text staging (Windows instance, scan-fetch container)

The hard-page rule needs LoC's text for the pages the day's run will sample, and the sample is only known after the handoff fetch. `stage_loc_texts.py` ([#1929](https://github.com/tgoodyear/usnewsmap.com/pull/1929) follow-up) runs as a second `ExecStartPre=-` in `usnm-crossbuild-check.service.d/handoff.conf`, right after `fetch_handoff.py`. It imports the check's own `selected_images`, `returned_pages` and `sample` and uses the same inputs (trust file, handoff, `checked_jobs` from `state.json`, UTC date, count 10, and the `XB_IMAGE` and `XB_HOSTS` environment the check also reads), so it stages the pages the check is about to pick. Because reading archives takes time and the 24 h window moves, it picks again after each pass and stages any new page, up to 3 passes. Any LCCN of 1 to 16 lowercase letters and digits is accepted. It reads and writes nothing else: no queue, no store, no Azure.

For each sampled page without a file in the output directory it takes LoC's text from the first source that has it:

1. **local**: a `<seq>.txt` or `<seq>/ocr.txt` beside the scan in the keep store. The keep store holds scans only today, so this is normally empty.
2. **archive**: LoC's bulk OCR archive for the page's batch, `<loc-bulk-ocr>/<batch>.tar.bz2` (else the highest `<batch>_verNN`), member `<sn>/<yyyy>/<mm>/<dd>/ed-<n>/seq-<m>/ocr.txt`. The page's batch names the archive, so there is no index to build. A bz2 stream can't be seeked, so each archive the run needs is read once from the start, all of that run's pages from it are taken in that pass, and reading stops at the last one. The pass is bounded by `--archive-budget-secs` (default 1800). The unit's `Nice=19` and `IOSchedulingClass=idle` apply to the step.
3. **loc.gov**, only for pages the first two lack, at most `--loc-max` (10) a run, or none with `--no-loc-gov`. Per page: `https://www.loc.gov/item/<sn>/<date>/ed-<n>/?fo=json` (the page's entry in `resources[0].files` carries a `fulltext_service` URL on `tile.loc.gov`), then that URL, whose JSON holds `full_text`. Both requests are 5 s apart (`Crawl-Delay: 5` in robots.txt), have timeouts, and send the project's own User-Agent (`usnewsmap-ocr-worker/...`, the one `usnm-ocr-worker` uses). The tier reads the host's shared LoC pacer file (`--loc-pacer /var/lib/usnm-loc/pacer.json`, the fetcher's `USNM_LOC_GLOBAL_PACER`) and is skipped while the file holds all requests, is slowed after a push-back, or can't be read. The step never writes that file (it belongs to the fetcher's user): at most 10 pages, 20 requests, a day, 5 s apart. `--loc-max` counts pages attempted, not fetched. The first 403, 429 or 503 ends the tier for that run. The raw answers are kept under `_loc-gov/`.

Every staged file is kept; nothing is deleted. The step prints one line to the journal, for example `stage_loc_texts 2026-11-14 have=0 local=0 archive=9 loc.gov=1 missing=0`, so loc.gov use is visible. It fails soft: any error is logged, the exit status is 0, and the check runs as before, judging a page with no text on the two builds alone. With no new returns (an empty sample) it stages nothing and says so.

Install: copy `stage_loc_texts.py` to `/opt/usnm-crossbuild/`, the updated `handoff.conf` to `usnm-crossbuild-check.service.d/`, add `XB_LOC_TEXTS=/var/lib/usnm-crossbuild-loc-texts` to `/etc/usnm-crossbuild-check.env` (not the Linux env), then `systemctl daemon-reload`. The drop-in's `StateDirectory=usnm-crossbuild-loc-texts` creates the directory, owned by `usnm-crossbuild` and writable in the sandbox. Tests: `python3 -m unittest boinc/scripts/test_stage_loc_texts.py`.
