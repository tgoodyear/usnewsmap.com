# Checking a new app version before release

Every new version of an OCR app goes through the same six steps before volunteers get it. The
version stays [on hold](app-release.md#held-versions) the whole time, except for one short window
in step 4 that sends the test jobs to the project's own computers.

A release needs a pass on **every** row of the platform table. A row nobody could test is a
reason to hold that platform's version, not a reason to skip the row.

## The platforms

"1.12 on Windows" isn't one build. Computers with Docker or Podman run the container app
(`usnm_ocr`). Windows volunteers run the native app (`usnm_ocr_native`), which has its own
version numbers. Test both apps, built from the same commit, as one release.

| # | Platform | App | What only this row can show |
| --- | --- | --- | --- |
| 1 | Linux, no graphics card | `usnm_ocr` | the plain case |
| 2 | Linux, NVIDIA card | `usnm_ocr` | a graphics card task keeps running beside it |
| 3 | Linux, Intel graphics | `usnm_ocr` | the same, on the other driver |
| 4 | Oldest supported Linux (Ubuntu 22.04, Podman 3.4.4) | `usnm_ocr` | old system libraries, old Podman options |
| 5 | Apple Silicon Mac | `usnm_ocr` | Podman's small virtual machine, low memory |
| 6 | Windows 11, no graphics card | `usnm_ocr_native` | the Windows build at all |
| 7 | Windows 11, NVIDIA card | `usnm_ocr_native` | a graphics card task keeps running beside it |
| 8 | Intel Mac | `usnm_ocr` | no project computer; this version stays on hold |

The OCR itself runs on the processor on every row. Rows 2, 3 and 7 check that it lives
alongside graphics card work, not that it uses the card.

Rows 6 and 7 are one virtual machine, started without and then with the card. It is started for
the test and stopped afterwards. Its evaluation copy of Windows expires after 90 days, so check
the date first.

## The test pages

Two fixed bundles, the same for every version, so results can be compared over time:

- **short**, 3 pages: a quick end-to-end check,
- **long**, 31 pages: long enough to pause and resume.

Both have a stored baseline: the text, layout and result files that the version now in
production returned.

## The steps

### 1. Try it outside BOINC

On rows 4 and 6, run the short bundle by hand with the version's real files, before any test
job exists. On row 4, use the version's own wrapper, so that every option it passes to Podman is
tried. On row 6, start the task the way the client does, and check that it ends with
`boinc_finish_called` in its folder.

These two rows fail most, and this step costs no database write and no release window.

### 2. Check that the server is ready

- The version is published and on hold, on every platform being tested.
- The running server image binds the version's worker in `gold-engine-platforms.json`.
- `min_version` still loads the version that production jobs are pinned to.
- **Every** unfinished ordinary job of the app is pinned to the production version. An unpinned
  job could go out on the version under test during the window.
- No server image change is planned during the test.

### 3. Create the test jobs

Two jobs (short and long) for each computer, with `create_work`:

- `--target_host` names the computer, and `--app_version_num` the version.
- `--batch 1` for the container app (plan class `docker`). The scheduler refuses any other
  batch above 0 for that class, and the only sign is `App version for assigned WU not found` in
  its log. For the native app, first check the batch rule in `patch-server-apple-gpu.py`.
- `--min_quorum 1 --target_nresults 1 --max_error_results 1 --max_total_results 1`, so a failure
  is reported once and not retried.
- The name is `usnm_test<version>_h<host>_<1|2>`.

Creating jobs writes to the production database, so it needs approval. Ask once for the whole
test: the jobs, the window, the pause and resume, and deleting the test outputs.

### 4. Open the window, send, close it

1. Release the version with `app-version-hold.php --action release --apply`.
2. Ask each test computer to contact the project.
3. When every test job has been sent, or after 15 minutes, hold the version again.
4. Check that no other job was sent on it.

A hold doesn't affect jobs already on a computer. Hold at once if an ordinary job goes out on
the new version.

### 5. Watch and compare

| Check | Pass |
| --- | --- |
| Version | the result's app version is the one under test |
| Outcome | success, exit status 0, validated |
| Engine | no `usnm_engine_failure` line in stderr |
| Pause and resume | the long job, paused mid-page after about 5 pages, continues from that page |
| Pages | every page of the bundle is in the result, none twice |
| Text, container app | the same as the baseline |
| Text, native app | within the limits for [two different builds](native-ocr.md), because Windows and Linux builds don't give identical text |
| Graphics card (rows 2, 3, 7) | a graphics card task that was running keeps running and validates |
| Low memory (row 5) | a page stopped for lack of memory is retried after a few minutes; the job doesn't fail with exit 137 |

Don't force a memory shortage on a computer in use. If none happens, record that row 5 didn't
test it.

### 6. Decide and record

- **Any failure:** the version stays on hold. Fix it, publish a new version number, and start
  again at step 1 with **all** rows, not just the one that failed.
- **All pass:** run the [gold check](../server/gold-check.md) for the new worker, then ask for
  the release. [Rotating a plan](ocr-bundles.md#rotating-a-plan-onto-a-new-worker-version) has
  the rest.

Record one line per row on the release's issue: platform, version, commit, result, and what
wasn't tested. Then delete the test jobs' output files.

## What the first run found

The first test in this form was `usnm_ocr` 1.12, on 28 December 2026. Its findings are why some
steps above exist:

- Test jobs made with batch 112 were never sent (step 3).
- On row 4, both jobs failed before reading a page: the wrapper runs `podman build --retry 0`,
  and Podman 3.4.4 doesn't have that option (step 1).
- No Windows build from the same source had been published. The native app's only eight Windows
  results, all on version 1.00 and from one computer, had failed with "too many exit(0)s". Version
  1.01 has a fix for that, but no job had run on it (rows 6 and 7).
