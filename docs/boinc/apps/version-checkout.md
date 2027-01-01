# Checking a new app version before release

Every new version of an OCR app goes through the same six steps before volunteers get it. The
version stays [on hold](app-release.md#held-versions) the whole time, except for one short window
in step 4 that sends the test jobs to the project's own computers.

A release needs a pass on **every** row of the platform table. A row that wasn't tested, or only
in part, keeps that platform's version on hold.

## The platforms

"1.12 on Windows" isn't one build. Computers with Docker or Podman run the container app
(`usnm_ocr`). Windows volunteers run the native app (`usnm_ocr_native`), which has its own
version numbers. Test both apps, built from the same commit, as one release.

| #   | Platform                                            | App               | What only this row can show                     |
| --- | --------------------------------------------------- | ----------------- | ----------------------------------------------- |
| 1   | Linux, no graphics card                             | `usnm_ocr`        | the plain case                                  |
| 2   | Linux, NVIDIA card                                  | `usnm_ocr`        | a graphics card task keeps running beside it    |
| 3   | Linux, Intel graphics                               | `usnm_ocr`        | the same, on the other driver                   |
| 4   | Oldest supported Linux (Ubuntu 22.04, Podman 3.4.4) | `usnm_ocr`        | old system libraries, old Podman options        |
| 5   | Apple Silicon Mac                                   | `usnm_ocr`        | Podman's small virtual machine, low memory      |
| 6   | Windows 11, no graphics card                        | `usnm_ocr_native` | the Windows build at all                        |
| 7   | Windows 11, NVIDIA card                             | `usnm_ocr_native` | a graphics card task keeps running beside it    |
| 8   | Intel Mac                                           | `usnm_ocr`        | no project computer; this version stays on hold |

The OCR itself runs on the processor on every row. Rows 2, 3 and 7 check that it lives
alongside graphics card work, not that it uses the card.

Rows 6 and 7 are one virtual machine, started without and then with the card. It is started for
the test and stopped afterwards. Its evaluation copy of Windows expires after 90 days, so check
the date first.

## The test pages

Two fixed English bundles, the same for every version, so results can be compared over time:

| Name  | Pages | Bundle id                                                          |
| ----- | ----- | ------------------------------------------------------------------ |
| short | 3     | `98fa67e5bc292a165c44927039763dcfa3298618c7465fc87ffac8f2a9aa3cfa` |
| long  | 31    | `5ae5f29ec9aca09abdb267bd791f236e593b32e5a7eb7a44f4a6c323b20228e9` |

Their inputs are `<bundle id>_pages` and `<bundle id>_ocr_bundle_json` in the project's download
tree. The bundle id covers the manifest, which names every page's scan by its sha256.

The baseline is what `usnm_ocr` 1.06, the production version, returned for them. It is kept
outside the repository. Check it against these sha256 sums before each use:

| Bundle | File           | sha256                                                             |
| ------ | -------------- | ------------------------------------------------------------------ |
| short  | `results.json` | `d5101fc7b721130b8636cf97dad045e6f508bc40208dc99bb97d9f24921c99f8` |
| short  | `texts`        | `ed79b5ec2d63476d26e78818b014257ced10df5e73590b60a5e4288190178107` |
| short  | `layouts`      | `b4f9114024d5b42c1c9995bc82eeaf7c2bd614f6b30a19d00790c14519601e13` |
| long   | `results.json` | `3129110f1c9429f2b4f6ce5ca745a19d437f5f5d9543b5ff4a0c233c4109452c` |
| long   | `texts`        | `b54dc58eeeb21cb148200cc5b0aebbb38942f4c0db0f30ecb4b558358959e957` |
| long   | `layouts`      | `42535604e6a15b89d696ca452cc71807d312c9a22b9153240e0c90d8dab5f49c` |

## The steps

### 1. Try it outside BOINC

Before the rows below, let CI pause and restart the published x86-64 Linux version on drawn pages:
`gh workflow run boinc-image-check.yml --ref main -f version=VERSION`. It must pass. It doesn't
replace row 4, whose Podman is older.

On rows 4 and 6, run the short bundle by hand with the version's real files, before any test
job exists.

**Row 4.** `check_old_podman.py` stands in for the BOINC client and runs the version's own wrapper
on the computer's own Podman, so every option the wrapper passes is tried. Run it as an ordinary
user with a lingering session (`sudo loginctl enable-linger USER`), not through sudo: without that
session, Podman can't pause a container.

```sh
python3 check_old_podman.py --wrapper docker_wrapper --dockerfile Dockerfile --job-toml job.toml \
  --pages pages --bundle ocr_bundle.json --work EMPTY_DIR --pause --restart
```

Exit status 0 means that the image was built, pause, resume and a restart worked, the task
finished and every page was read. Then compare the outputs in `EMPTY_DIR/slots/0` as in step 5.

The script removes the image name an earlier check left, so the wrapper has to build its own.

**Row 6.** That script is for Linux only. A native build refuses a job that names another build or
the container's worker, so first make the bundle's manifest into one for this build. The `pages`
file stays the same.

```sh
python3 boinc/scripts/native_test_bundle.py --bundle ocr_bundle.json --build usnm_native_build.json \
  --out native/ocr_bundle.json
```

Start the native app in a folder with the build's files, `pages` and the new `ocr_bundle.json`, and
check that it ends with `boinc_finish_called` there. Compare the outputs as in step 5, with
`--by-scan`. Do the same with the long bundle: stop the app after about 5 pages, start it again in
the same folder, and check that it goes on from there. The Windows test jobs in step 3 are single
pages, too short for that. A new
Windows build also needs its [challenge run](native-ocr.md#trust-per-build) recorded before it can
be published.

These two rows fail most, and this step costs no database write and no release window.

### 2. Check that the server is ready

- The version is published and on hold, on every platform being tested.
- The running server image binds the version's worker in `gold-engine-platforms.json`.
- `min_version` still loads the version that production jobs are pinned to.
- **Every** unfinished ordinary job of the app is pinned to the production version. An unpinned
  job could go out on the version under test during the window.
- No server image change is planned during the test.

### 3. Create the test jobs

**Container app.** Two jobs (short and long) for each computer, with `create_work`, the templates
`usnm_ocr_bundle_in` and `usnm_ocr_bundle_out`, and the bundle's two input files:

- `--target_host` names the computer, and `--app_version_num` the version.
- `--batch 1`. The scheduler refuses any other batch above 0 for plan class `docker`, and the
  only sign is `App version for assigned WU not found` in its log. The results go to `results/1`,
  which also holds [trial readings](trial-models.md) (`usnm_trial_*`), so pick the test jobs' files
  by name.
- `--min_quorum 1 --target_nresults 1 --max_error_results 1 --max_total_results 1`, so a failure
  is reported once and not retried.
- The name is `usnm_test<version>_h<host>_<1|2>`.

**Native app.** `usnm_ocr_native` has no plan class and takes single pages, not bundles. Submit the
three short pages, each as a job of its own, through `usnm-boinc submit --app usnm_ocr_native
--target-host`. It pins the version and leaves the batch at 0. It also needs:

- `--trust`, the trust file, in which the test computer is [trusted](native-ocr.md#trust) for this build.
- `--native-versions`, the versions the feeder can load now. `bridge-job.sh` reads them from the
  database when it submits; without them there is no version to pick. A version on hold isn't
  among them, so submit inside the window of step 4.

Creating jobs writes to the production database, so it needs approval. Ask once for the whole
test: the jobs, the window, the pause and resume, and deleting the test outputs.

### 4. Open the window, send, close it

1. Release the version with `app-version-hold.php --action release --apply`. It takes both apps.
2. Ask each test computer to contact the project.
3. When every test job has been sent, or after 15 minutes, hold the version again with
   `--action hold --accept-stranded --apply`. The test jobs are pinned to the version and not
   finished yet, and the tool refuses to hold it without that option.
4. Check that the hold took effect: the tool ended with 0, and every row of the version is held.
5. Check that no other job was sent on it.

A hold doesn't affect jobs already on a computer. Hold at once if an ordinary job goes out on
the new version.

### 5. Watch and compare

| Check                        | Pass                                                                                                                                                         |
| ---------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| Version                      | the result's app version is the one under test                                                                                                               |
| Outcome                      | success, exit status 0, validated                                                                                                                            |
| Engine                       | no `usnm_engine_failure` line in stderr                                                                                                                      |
| Pause and resume             | the long job, paused mid-page after about 5 pages, continues from that page. Rows 6 and 7: the stop and restart of step 1, and a page job paused and resumed |
| Pages                        | every page of the bundle is in the result, none twice                                                                                                        |
| Text and layout              | `compare_ocr_version.py` says PASS, or REVIEW and a person accepted the listed pages                                                                         |
| Graphics card (rows 2, 3, 7) | a graphics card task that was running keeps running and validates                                                                                            |
| Low memory (row 5)           | when the machine or Podman's virtual machine runs out of memory, the page is retried after a few minutes and the job doesn't fail with exit 137              |

A page that goes over the container's own memory limit fails at once, by design, and isn't a pass
for the last check. Don't force a memory shortage on a computer in use. If none happens, row 5 is
only partly tested: the Apple Silicon version stays on hold until the maintainer accepts that gap
or a later run shows the retry.

Compare a bundle's outputs with the baseline:

```sh
python3 boinc/scripts/compare_ocr_version.py --baseline OLD_RESULTS_JSON OLD_TEXTS OLD_LAYOUTS \
  --new NEW_RESULTS_JSON NEW_TEXTS NEW_LAYOUTS
```

The image digest in `results.json` is the one the job names. A test job made from one of these
bundles names the 1.06 worker whichever worker ran, so the version check above is what shows that.

For the native app, compare the outputs of step 1 with `--by-scan`. Then compare what its test jobs
returned, with one `--new-page RESULT_JSON TEXT LAYOUT` for each of the three pages in place of
`--new`. The script exits with 0 (PASS), 1 (FAIL) or 2 (REVIEW).
Its limits are at the top of the file. They were set before any 1.12 result was seen. If a
version misses them, report that; don't change the limits to fit.

### 6. Decide and record

- **Any failure:** the version stays on hold. Fix it, publish a new version number, and start
  again at step 1 with **all** rows, not just the one that failed.
- **All rows pass:** run the [gold check](../server/gold-check.md) for the new worker, then ask for
  the release. [Rotating a plan](ocr-bundles.md#rotating-a-plan-onto-a-new-worker-version) has
  the rest.

Record one line per row on the release's issue: platform, version, commit, result, and what
wasn't tested. Then delete the test jobs' output files, by name: `results/1` can hold trial
readings too.

## What the first run found

The first test in this form was `usnm_ocr` 1.12, on 28 December 2026. Its findings are why some
steps above exist:

- Test jobs made with batch 112 were never sent (step 3).
- On row 4, both jobs failed before reading a page: the wrapper runs `podman build --retry 0`,
  and Podman 3.4.4 doesn't have that option (step 1).
- The tools could not publish a native OCR version on hold, or release one (steps 3 and 4).
- No Windows build from the same source had been published. The native app's only eight Windows
  results, all on version 1.00 and from one computer, had failed with "too many exit(0)s". Version
  1.01 has a fix for that, but no job had run on it (rows 6 and 7).
