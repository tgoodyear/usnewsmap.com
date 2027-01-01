# OCR bundles: several pages in one `usnm_ocr` workunit

Issue [#1059](https://github.com/tgoodyear/usnewsmap.com/issues/1059). Without bundles, `usnm_ocr`
sends one page per workunit, so every page pays for its own container start, scheduler request,
download, upload, report, validation and assimilation. A bundle puts up to 32 pages of one
queue into one workunit. Only the BOINC unit is shared: each page keeps its claim, export,
ledger reservation, dispatch record, hand-off spool, trust and gold check, and publication.

Bundling is off until a controller plan sets `pages_per_unit`. Without it, the controller,
bridge and worker take the same single-page path as before.

## Measurement

Measured on 24 October 2026 from the BOINC server container's database and spool (read-only): 975 successful
`usnm_ocr` results over 14 days, each BOINC `elapsed_time` set against the worker's own
Tesseract time (`elapsed_ms` in its `result.json`).

| Host | CPU                  | Results | Median elapsed (s) | Median Tesseract (s) | Median overhead (s) | Overhead share |
| ---- | -------------------- | ------: | -----------------: | -------------------: | ------------------: | -------------: |
| 1    | Apple M1, 8 threads  |     373 |               66.8 |                 54.5 |                 9.5 |            15% |
| 2    | i7-7700K, 12 threads |     371 |              281.7 |                272.8 |                11.9 |             4% |
| 10   | i7-7700K, 2 threads  |     149 |              117.7 |                102.8 |                13.2 |            13% |
| 9    | i7-1185G7, 6 threads |      82 |               50.4 |                 40.8 |                 9.5 |            18% |
| All  |                      |     975 |               87.1 |                 75.8 |                10.8 |             7% |

In-task overhead is a nearly fixed 9.5–13 s a task. That leaves out what happens outside the
task (scheduler, transfers, report, validation, assimilation and one hand-off record per
workunit). The chosen sizes are 10 pages a unit for `ocr-bulk` and 1 for `ocr-priority`, so
priority latency is unchanged. A bulk bundle runs about 9–10 minutes on hosts 1 and 9 and
about 45 minutes on host 2. Staged scans average 5.2 MiB, so a 10-page bundle is about
55 MiB to download.

## Layout

The app and plan class stay the same (`usnm_ocr`, `docker`). A bundle uses its own templates
and its workunit is named `usnm_ocrb_<bundle id>`, which `^usnm_[0-9a-f]{64}$` (a single
page) never matches. The bundle id is the sha256 of the bundle version and the member job ids
in order (`usnm_ocr_contract::boinc::bundle`).

|                             | File              | What it holds                                                                                                                       |
| --------------------------- | ----------------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| In (`usnm_ocr_bundle_in`)   | `pages`           | the scans, back to back                                                                                                             |
|                             | `ocr_bundle.json` | each page's unchanged `Job` and its scan's offset in `pages`                                                                        |
| Out (`usnm_ocr_bundle_out`) | `results.json`    | one entry per page: `ok` with the page's standard `ResultManifest` and the offsets of its text and ALTO, or `error` with the reason |
|                             | `texts`           | the pages' texts, back to back (16 MiB limit)                                                                                       |
|                             | `layouts`         | the pages' ALTO files, back to back (256 MiB limit)                                                                                 |

A bundle holds 2 to 32 pages with one worker image, engine version, page deadline and queue.
Its scans total at most 512 MiB.

## The worker

`usnm-boinc work` sees `ocr_bundle.json` and runs `bundle::work`. It sets up Tesseract once,
then reads the pages in order. For each page it checks the scan's sha256, the models and the
route, as for a single page. After each page it saves that page's outputs and
`ocr_checkpoint.json` in the slot directory and writes `fraction_done`. A task the client
restarts resumes at the next page. It ignores a checkpoint from another bundle, or one whose
saved outputs changed. A page that fails (Tesseract error, output over its limit, bad ALTO,
wrong scan, refused model) is returned as `error`, and the rest still run. Only an unusable
unit fails the whole task: a missing or short `pages`, an invalid manifest, or no Tesseract.

A Tesseract killed with SIGKILL is the exception (#2732): the page is not recorded, and the
worker asks the client to restart the task three to five minutes later, at that page. One kill
is not retried: when cgroup v2 says the container went over its own limit, the page fails at
once, because it would again. The worker also checks free memory, when the task starts and
between pages, and too little of it makes the same request to restart later. Between pages it
looks only at the machine's (or VM's) memory, because waiting frees nothing the container
itself holds. Scans are read from `pages` one at a time.

While the engine is looked up, while a page is read and while the outputs are written, the
worker also keeps the request (`boinc_temporary_exit`) in the slot, so a container that is
killed whole is restarted too instead of failing with exit code 137. It puts the file back if a
restarted client deletes it. A worker that crashes is not restarted: the task fails with its
own exit code.

Kills are counted in `usnm_memory_kills.json` in the slot; a run that ended because the machine
restarted, or that `docker_wrapper` stopped because it couldn't get the container's status,
isn't charged to a page. A page killed three times is returned as `error`, and after 30 kills
in one task none is
retried. When the engine caused a page's `error`, the text ends with a `usnm_engine_failure`
line that has the class. The server keeps it in the note it writes for the page. The code is
`crates/usnm-boinc/src/memgate.rs`; a single-page unit works the same way.

## The server

- **Submission.** `submit-remote` takes `JOB_UNITS=<id>+<id>...,<id>` and
  `BUNDLE_APP_VERSION`. A step holds up to 256 pages (eight bundles of 32); the bridge job
  that accepts a step this size is deployed before the scheduler that sends it. It pulls every page of the step from the hand-off container in one
  `usnm-boinc handoff pull --list --parallel N` call, which copies N pages at a time under
  one hold of the hand-off root's lock and prints `<id> <state>` for each. N is 4 unless the
  host's `bridge.env` sets `USNM_PULL_PARALLEL` (1 to 16): a pull holds its page in memory, a
  page may be 128 MiB, and the Azure bridge job has 1 GiB. If that call fails,
  no unit of the step is submitted; a repeat of the call reports the state of a page it pulled
  before. With `USNM_SHARE_SCANS=1` the pages stay in the staging tree and are read from there
  ([batch-scheduler.md](../server/batch-scheduler.md#sharing-scans-instead-of-copying-them-2653)),
  or from the scan cache when the plan reads scans in place.
  Then it runs
  `usnm-boinc submit-bundle` once for the step, with a `--unit <id>+<id>...` for each unit
  that still has reserved pages, and `--parallel M`. M is 1 unless the host's `bridge.env`
  sets `USNM_SUBMIT_PARALLEL` (1 to 16): a bundle's pages are held in memory while it is
  created, a bundle may be 512 MiB, and the Azure bridge job has 1 GiB. Every unit is checked
  from its pages' records before anything is created: each page is reserved, each bundle's
  pages belong to one plan and make a valid bundle, and the call holds line jobs or bundles,
  not both. The single-page units go first, one at a time; the bundles
  follow, M at a time under one hold of the hand-off root's lock. After a failure nothing
  more is started, the command prints what it created and names the earliest failed unit,
  and the units it did not start stay reserved for the next submit. With M over 1, another
  bundle may fail beside the named one: the error lists each by its first page, and each
  needs the same check in BOINC before it is reconciled. When the failed bundle is not the
  first of a unit cut at 512 MiB, the error also gives that bundle's own first page, since
  the unit's first page is then in a bundle that was created. If the root's lock is held
  when the bundles are due, none is started, the single pages already created are still
  printed, and the bundles stay reserved; a call of single pages only does not take that
  lock. For each bundle the command
  writes the bundle's
  inputs under `<hand-off root>/bundles/<id>/` and into the download tree. It moves every
  member to `submitting` with `bundle` set on its server record, then runs stock `create_work`
  with `--app_version_num` set to the version whose worker reads bundles, so an older worker
  never gets one. Delay bound and priority come from the queue as for a single page;
  `rsc_fpops_est`, `rsc_fpops_bound` and `rsc_disk_bound` scale with the bundle. A group whose
  scans pass 512 MiB is cut into more bundles. A group of one, and a page that failed by
  itself in an earlier bundle (`unbundled`), go as single-page units. A page taken out of a
  bundle that failed as a whole (`left_bundle`) can join another bundle. A bundle's id comes from
  its pages, so if the same pages would make the bundle they left again, the last page goes alone
  and the others make a new one.
- **Inventory.** `batch-inventory` also reads `usnm_ocrb_` workunits and spools and reports
  them as their pages. A bundle workunit's pending and existing state, and its spool once it
  is assimilated, go to each page whose server record names it. So the controller's counts,
  holds and checks still work page by page.
- **Spool-out.** For a bundled page (`put-spool --root`), `spool-out` reads that page's entry
  from the bundle's assimilated files, reading only that page's ranges of `texts` and `layouts`, checks it against the page's
  job, and writes the
  standard `spool/<id>/usnm_<id>__file_{result.json,text.txt,layout.xml}`, with the bundle's
  canonical host as the page's host. The hand-off `collect`, the trust and gold checks, and
  publication don't change.
- **Partial failure.** The page is requeued if its entry is `error`, if its bytes don't match
  its manifest, or if the whole bundle failed on BOINC (`_error` or `_no_output_files`).
  `spool-out` puts it back to `reserved` on the server and writes `spool/<id>/requeued`. A
  page that failed by itself (its own entry is `error` or its bytes don't match) is the
  suspect: it is marked `unbundled` and goes alone from then on. When the whole bundle failed
  (its workunit failed or returned nothing, or its result is unreadable, lists none of its pages or is
  for another bundle), no page is a suspect: each is marked `left_bundle` and may join one more bundle.
  A page whose bundle fails as a whole a second time is marked `unbundled` too, so one bad
  page can't keep breaking bundles. The hand-off `collect` sees only the marker, changes
  nothing and succeeds. The dispatch record stays `reserved`, so the next tick submits the
  page again. If its single-page unit fails too, the page ends as a terminal failure, as it
  would have before. A single-page unit that runs past the Tesseract limit gets three tries and is
  then set aside
  ([A single page that runs past the Tesseract limit](../server/batch-scheduler.md#a-single-page-that-runs-past-the-tesseract-limit-2518)).
- **Reconciliation.** An uncertain bundle submission leaves every member `submitting`, and
  the controller stops as it does for a page. `usnm-boinc status` names the bundle's
  workunit. Reconciling any member reconciles all of them; `--found absent` also takes them
  out of the bundle. The bridge's `batch-inventory` step marks them submitted by itself when
  the database has the bundle's workunit
  ([A submit that stopped part way](../server/batch-scheduler.md#a-submit-that-stopped-part-way-1698)).
- **Validation.** `sample_trivial_validator` and `batch_collect_assimilator` are unchanged.
  Per-page validation is the hand-off `collect`'s, as before.

## Bundles from the originals

A bundle's `pages` input is its scans end to end. As a file in the download tree it is a second copy
of scans the kept store already holds, and these copies are most of what the job file area stores.
With `USNM_BUNDLE_FROM_ORIGINALS=1` in the host's `bridge.env`, submit passes
`--bundle-from-originals` and the web server joins the scans on each download instead. It is off by
default.

- **Submit** still reads every scan and checks its size and SHA-256. Then it writes a recipe,
  `<project>/bundle-scans/<fan-out>/<id>_pages.json`: the originals in order, their sizes, and the
  size and MD5 of the whole. While `create_work` runs, an empty `<id>_pages` and its `.md5` file
  stand in the download tree, because stock `create_work` takes an input's size and MD5 from the
  `.md5` file when `config.xml` has `<cache_md5_info>1`. An empty `<id>_pages.joined` tells the front
  proxy that the first is not the real file. Submit removes all three afterwards. If it is killed
  before that, they stay and downloads work all the same.
- **It applies to a whole bundle or not at all.** Every page must be read in place
  ([batch-scheduler.md](../server/batch-scheduler.md#reading-the-original-scans-in-place-2653)), from a
  file whose mode lets owner, group and others read it, in directories that all three may enter, since
  Apache's user opens it. An access list on one of them counts as a no; NFS 4 does not show the list a
  file has on its server, so do not put one on the kept store. If one is not, or `cache_md5_info` is not plainly on, submit writes the full file as before.
- **Download.** `apache-project.conf.template` sends a request for an `<id>_pages` that has a recipe
  and no full file to `usnm-boinc bundle-pages serve`. The front proxy passes a bundle it has no file
  of on to Apache. The URL, size, MD5 and bytes are the same as before, and a resumed
  download (`Range`) works, so no client or worker changes. Every scan is opened and its size checked
  before the first byte goes out. A scan that is missing, or a store that does not answer within 10 seconds, gives 503,
  and the BOINC client tries again later. If the store stops answering for 30 seconds in the middle, the
  download is cut off and the client goes on from there later. The reason is in Apache's error log on the server only.
- **The originals must stay until the job is over.** With a download copy they were needed only up to
  submit. Do not remove or change an original while a job with a recipe is open. A batch moved to
  another pool must leave a link under its old name.

To turn it on:

1. Install `boinc/scripts/onprem/kept-scans-mounts.sh` as `/usr/local/sbin/usnm-boinc-kept-scans-mounts`
   and the new `usnm-boinc-server.service`, and set `SERVER_IMAGE` to an image that has `bundle-pages`.
2. Restart the server. It mounts each directory of `kept-scans`, read-only, at the same path as on the
   host. A directory that is not there, has no `keep/` or `buffer/`, or does not answer within 10 seconds is left out with a warning in
   the journal, so that the server starts: its bundles give 503 until a restart finds it. Check with
   `podman inspect usnm-boinc-server` that all of them are mounted.
3. If the front proxy ([front-proxy.md](../server/front-proxy.md)) runs on this host, install the new
   `boinc/scripts/onprem/front/Caddyfile` and restart `usnm-boinc-front.service`. The old one answers
   404, or sends the empty file, for these bundles.
4. Set `USNM_BUNDLE_FROM_ORIGINALS=1` in `bridge.env`. The next submit uses it. Download one new bundle
   through the public address, whole and resumed, and compare its MD5 with the recipe's.

To go back, remove the setting. Recipes already made keep working. An image without `bundle-pages`
would answer 404 for them, so before a return to one:

1. Remove the setting, stop the submissions and wait for a running one to end. Keep them stopped until
   the older image runs. A submit that has read the setting still makes recipes.
2. List the files that open jobs still need. Recipes stay after their job is over, and a finished job's
   file should not come back:

   ```sql
   SELECT REGEXP_SUBSTR(w.xml_doc, '[0-9a-f]{64}_pages') FROM workunit w
   WHERE w.name LIKE 'usnm\_ocrb\_%' AND (w.assimilate_state <> 2 OR EXISTS
     (SELECT 1 FROM result r WHERE r.workunitid = w.id AND r.server_state <> 5));
   ```

3. Run `usnm-boinc bundle-pages restore --project /project/usnmocr --needed FILE` in the server
   container. It writes the full file of each of these that has only a recipe, checked against its MD5.
   Go on only at `0 failed`.

## The controller

Two optional fields in the controller config:

```json
"pages_per_unit": {"ocr-bulk": 10, "ocr-priority": 1},
"bundle_app_version": 106
```

`pages_per_unit` takes 1 to 32 per queue; a queue left out gets 1. `bundle_app_version` is
required once any value is over 1. The tick groups the pages it would submit by queue (from
each job's `reason`) and splits each group into units of at most that size. Admission stays
counted in pages. Both fields are part of the configuration's hash, so turning bundles on
makes a new plan, with fresh state.

To change the size of a plan that already bundles, set `unit_pages_now`, for example
`"unit_pages_now": {"ocr-bulk": 32}`. It takes 1 to 32 for a queue whose `pages_per_unit` is over
1, and replaces that number for the units made from the next submission on. It isn't part of the
hash, so the plan keeps its state, and units already sent keep their size. A checkout from before
this field refuses a config that has it: take it out before going back to one.

Before it submits bundles, the tick checks `bundle_app_version` against the inventory's
`ocr_app_versions` (#1687): the `usnm_ocr` versions not deprecated in the database, and the
app's `min_version`. It refuses, after collection and before any submission, when the pinned
version is held, isn't published, or is outranked on a platform where it is published, since
the scheduler would never send those units. A page that goes alone from such a plan
is pinned to that version and checked too, so a newer released worker, whose hosts aren't
trusted yet, never gets it. A step whose units are all one page goes as `JOB_IDS` with
`BUNDLE_APP_VERSION`. Pages of a plan without bundles carry no pin.

## Rollout runbook (waits for the maintainer's go)

Each production step needs the maintainer's approval and runs through the session that owns
production. Times are US Eastern.

1. **Merge and build.** After this PR merges (crate changes roll the prod API), build
   the worker image from `boinc/apps/Containerfile` and the bridge image from
   `boinc/images/bridge/Containerfile` at the merge commit. Record the worker
   image's full digest.
2. **Release the worker as a new `usnm_ocr` app version** (docs/boinc/apps/app-release.md):
   for every platform the current version 105 has (`x86_64-pc-linux-gnu`,
   `arm64-apple-darwin`, `x86_64-apple-darwin`), with the signing host, `--what-if` first.
   Use the next version number (106 unless one is already taken; check the `app_version`
   table). Since #1687, publish it held and release it as in
   [Rotating a plan onto a new worker version](#rotating-a-plan-onto-a-new-worker-version).
   Then check the feeder sends 106 for a single-page unit. The new worker runs
   single-page units exactly as 105 did, so nothing else changes yet.

   **Host trust starts over with the new worker image.** `gold/trust.json` lists trusted hosts
   under the full worker digest ([gold-check.md](../server/gold-check.md)), so until a host
   passes gold on the new image, `collect` holds its results. Before the server image is built,
   add the new digest to `boinc/project/gold-engine-platforms.json` with each architecture's
   `USNM_TESSERACT_IMAGE` (read from the published image configs). Release a `usnm_gold`
   version whose Dockerfile pins the same worker. The English threshold carries over only if a
   project host scores challenge `d8cd7279…` with the same per-crop edit counts on both images
   ([boinc-native-ocr.md](native-ocr.md), "Threshold carry-over"). Then point the plan's
   `gold_onboarding` at a campaign prepared for the new image, with `engine_base` set to its
   amd64 engine. Gold onboarding matches hosts by the campaign's exact engine base, and the
   controller takes one scope per language and profile, so it never reaches arm64 hosts.
   Calibrate those with a separate campaign on the arm64 engine, submitted and promoted by
   hand, as `current247c-arm-calibration-20261017` was for `247c`.

3. **Server.** Stop the scan-fetch container's controller timer and wait for any running tick to finish. Move
   the BOINC server container to the new bridge image, as in the 24 October image switch on #529 (stop the server,
   `refresh-project-code.py apply` with a backup, point `SERVER_IMAGE` at it, start, check
   `get_project_config` and the daemons). Install main's `onprem-step.sh` as
   `usnm-boinc-step`. Then:
   - `batch-inventory` from the new image must still list the in-flight single-page jobs as
     before. Run `usnm-boinc-step` `batch-inventory` and compare `pending_jobs` with the
     previous tick's.
   - The bundle templates go into `<project>/templates/` on the first `JOB_UNITS` submission
     (`submit-remote` copies them).
4. **Hand-off image.** `collect` must understand `get-spool`'s `requeued` before any bundle can
   fail. With `--onprem-handoff collect` (#967), collect runs from the BOINC server container's `SERVER_IMAGE`, so
   step 3 covers it. Prod has had no Azure hand-off job since 6 November 2026 (#308); only an
   environment whose settings still name `USNM_BOINC_HANDOFF_IMAGE` needs it set to the new
   bridge image.
5. **Canary plan.** Start a new plan on the scan-fetch container, `queue-feed-<n+1>`, once the old plan has
   drained or is left to drain under its own state. Only the plan name, image and the fields
   below change; keep everything else as in the live config:

   - `image`: the new worker image digest from step 1;
   - `pages_per_unit`: `{"ocr-bulk": 10, "ocr-priority": 1}`;
   - `bundle_app_version`: the version from step 2;
   - `pages_per_host`: 20 (two bundles a host) and `max_pending`: 80, so a 10-page unit
     doesn't hold all of admission;
   - `batch_size`: 20, so one tick claims and submits two bulk units.

   Run one `--apply` tick by hand with the timer stopped. Check that it submits
   `usnm_ocrb_` workunits, that a host picks one up, that `fraction_done` advances page by
   page in its BOINC Manager, and that the result spools, splits, collects and publishes each
   page. Then resume the timer.

6. **Watch.** Pages per hour, `collection_held`, and requeued pages (the server's records with
   `unbundled` or `left_bundle`, and `requeued` markers under `spool/`). To roll back, start a plan without
   `pages_per_unit`. Bundles already in flight finish and collect under the new images.
   Rolling back the images too would strand them, so let them drain first.

   Draining is not enough to go back to a server image older than `left_bundle`. That field stays
   on a page's server record after the page is done, and an older image refuses to read a record
   that has it. Before installing such an image, stop the plans, list the records that have the field
   (`grep -l '"left_bundle"' <hand-off root>/jobs/*/record.json`, the server's own records), and
   move every listed job out with `archive_history.py bridge` once it is drained. Install the
   older image only when the list is empty. If a listed job can't be drained, stay on an image
   that knows the field. The same goes for `exporter_build` ([job-gate.md](../server/job-gate.md)).

## Line jobs: the `docker_lines` plan class

Cherokee line jobs (#1621) need a newer worker than the live plan's. Publishing that worker as the
next `docker` version outranks the live one: stock `sched_shmem.cpp` loads, per app, platform and
plan class, only the highest undeprecated version (unless the app's `min_version` is set), so the
units pinned to the older number go unsent (#1687, 9 November). Line jobs instead get their own
`usnm_ocr` and `usnm_gold` versions under the `docker_lines` plan class
(`boinc/project/plan_class_spec.xml`). It loads beside `docker` and outranks nothing.

How the scheduler at BOINC `22bbebe0` picks a version for a unit (`sched/sched_version.cpp`,
`get_app_version`), and what that means here:

- **A pinned unit gets only its pinned number.** The request's cache of best versions is checked
  first. When the cached version's number differs from the unit's, the code is

  ```cpp
  if (wu.app_version_num) {
      if (bavp->avp->version_num != wu.app_version_num) {
          break;
      }
  }
  ```

  and the scan that follows skips every other number:

  ```cpp
  if (wu.app_version_num) {
      if (av.version_num != wu.app_version_num) {
          continue;
      }
  } else {
      if (av.deprecated) {
          continue;
      }
  }
  ```

  So a unit pinned to 106 is sent with 106 whatever the host's best version is, and a line
  job pinned to the `docker_lines` version only with that one.

- **An unpinned unit gets the fastest feasible version.** Both classes would be feasible on the
  same host, so `docker_lines` admits only batch 1621 (`min_batch` = `max_batch` = 1621;
  `plan_class_spec.cpp`, `wu_is_infeasible_for_plan_class`). Live single-page and gold units are
  batch 0, so `app_plan` refuses `docker_lines` for them and they keep the `docker` version.
- **The cache can defer an unpinned unit for one request.** If a line unit is looked at first in a
  request, its version is cached, and a later unpinned unit of the same app is handed that cached
  version. The plan class's batch check (`wu_is_infeasible_custom`) then refuses it, and it waits
  for the next request. Pinned units are not affected: they rescan, as above.
- **A host must have a feasible version for every pinned unit it is offered.** When a pinned unit
  finds none, `get_app_version` caches "no version" for the whole app, and every later unit of
  the app in that request is refused (`if (!bavp->present) return NULL;`). So `docker_lines`
  has exactly `docker`'s host gates (`boinc/project/test_config.py` checks this). Restricting it
  to a few hosts would make every other host skip its `docker` work whenever it met a line unit.
- **Targeted units never enter the feeder's array.** `--target_host` makes an assignment, and
  `sched_assign.cpp` sends it only to that host. Line jobs and their gold are submitted targeted
  at hosts calibrated on the line worker, so no other host ever looks at them.

`usnm-boinc` puts every line job, retries included, in batch 1621 (`LINE_BATCH`), pinned
(`--app-version-num`, bridge `LINE_APP_VERSION`) and optionally targeted (`--target-host`,
bridge `LINE_TARGET_HOST`). Gold for the line worker takes `gold submit --docker-lines-version N`
(bridge `GOLD_DOCKER_LINES_VERSION`): pinned, because the live `docker` gold version also
admits batch 1621, and the gold routing hook refuses a unit sent with another worker. Their
results are in `results/1621`, so give `GOLD_SPOOL` and `HANDOFF_SPOOL` that directory.

The feed monitor (`feed_collect.supply`) treats the two classes as one CPU profile: both ask
for one CPU, and each unit counts only for the version that can serve it. Targeted units count
for none.

Release the two apps with `--plan-class docker_lines --hold` and a version number neither app
has used, so a pin can't match a deprecated `docker` row: 1.8 (108) for the Cherokee roll.
Release them with `app-version-hold.php --action release` once the server image has the class.
They are their own platform and plan class group, so the release strands nothing pinned to
106 and needs no `min_version`; the hold tool's check confirms that.

## Running Cherokee line jobs (#1621)

The steps after the release, from the plan on #1621. Live since 11 November 2026:

| App         | Version   | `app_version` rows                                                          |
| ----------- | --------- | --------------------------------------------------------------------------- |
| `usnm_ocr`  | 1.8 (108) | 91 `x86_64-pc-linux-gnu`, 92 `arm64-apple-darwin`, 94 `x86_64-apple-darwin` |
| `usnm_gold` | 1.8 (108) | 93 `x86_64-pc-linux-gnu`                                                    |

Both run worker `sha256:840487b2aaa5a696dae61ded8fdcf0217cdf683e24c14e50ef0e728406aa122c`
(`840487b2…` below), which the server image binds in `gold-engine-platforms.json`. Its
Tesseract base is `sha256:942f5e0261c0cf465261515440972c1ff213ad0043831d32732895bf9c5839e5` on
x86-64 and `sha256:e27b699ef219d4fdf291d6eb2f44f49e21f838d2abf92e0b22733bc2378f36ef` on arm64.

Every step runs as root in the BOINC server container through `usnm-boinc-step` (`boinc/scripts/onprem-step.sh`),
which needs `--wait-mins`. Each production step needs the maintainer's approval and runs
through the session that owns production. The scan-fetch container's controller never touches these jobs: they belong to their own plan, and
`batch_scheduler.py` skips every journal of another plan. So each step below is run by hand.
Nothing here changes the live OCR plan, its pin (106) or the `docker` versions.

**Before the first step**, the BOINC server container needs:

- `<enable_assignment>1</enable_assignment>` in the project's `config.xml`, since the gold units
  and the line jobs are targeted (`gold submit` refuses without it). Set on 11 November.
- `usnm-boinc-step` from a main that has the line-job export (`HANDOFF_LINE_READ`, the staged
  ALTO and manifests, the `line-report` step) and the line trust scope (#1753). Install it as
  `onprem.md` describes.
- A hand-off image with the same `usnm-boinc` and `handoff-job.sh`: a `SERVER_IMAGE` built from
  that main, or an overlay named in `/etc/usnm-boinc/handoff-image`
  ([onprem.md](../server/onprem.md), "To ship a hand-off fix without a new server image"). The
  bridge's `gold-trust` step needs the same `usnm-boinc` in the server image.
- A scheduler built from main 7dadcf14 or later (#1772). Before it, the scheduler's batch patch
  (`patch-server-apple-gpu.py`) expected batch 1 of every docker plan class it didn't list and
  refused every batch-1621 unit for `docker_lines`, silently. A targeted unit then never gets a
  `result` row, and `scheduler.log` says `App version for assigned WU not found` and
  `failed to send targeted job: not found` on each RPC of the target host. Check before the
  first submit that the server image includes #1772 (the image's source commit is in its
  `org.usnewsmap.source` label). To see the scheduler's reason, turn on
  `<debug_version_select>1</debug_version_select>` in the live `config.xml` for a few RPCs:
  `[version] [AV#<id>] app_plan(docker_lines) returned false` is this fault. The setting changes
  `config.xml`'s sha256, which the Qwen cohort controller pins (`CONFIG_SHA256`, with the renewal
  pin; the procedure is in [intel-gpu.md](intel-gpu.md)). A tick that finds another hash releases
  its window. So back up `config.xml`, `qwen-cohort-auto.env` and `qwen-window-renew.sha256`, then
  edit `config.xml` and set both pins in one hold of `/run/usnm-boinc-step.lock` (the controller's
  tick and the renewer take the same lock), or stop `usnm-qwen-cohort-auto.timer` for the window.
  Revert the same way: restore `config.xml`, then both pins, and check each file against its
  backup.

**The approved values** (the maintainer, 11 November). The evidence for each is in #1730:

| Value                                         | Approved                                                                                      |
| --------------------------------------------- | --------------------------------------------------------------------------------------------- |
| Line scope `max_cer` (`GOLD_MAX_CER`)         | `0.08734328574534386`, `eng`/`eng`'s                                                          |
| Line scope challenge (`GOLD_MANIFEST_SHA256`) | `d8cd7279090a6427c0cc6f0e82573e3771c27f90df6500bf5a44b268f6e0f05f`, the English challenge     |
| Line scope evidence (`GOLD_LINE_EVIDENCE`)    | the line in step 2 below                                                                      |
| Hosts                                         | 2, 9 and 10                                                                                   |
| Plan id (`HANDOFF_PLAN`)                      | `chr-lines-1621`                                                                              |
| Test batch                                    | the 5 pages in step 3                                                                         |
| Whether the 29 test-set pages are read        | yes, in the later exports; they are not in the 5-page test batch                              |
| When to stop                                  | any `line_changed` verdict, any collect failure, or fewer than 4 of the 5 test pages admitted |

### 1. Gold on the line worker

`gold/trust.json` lists no host under `840487b2…` in any scope (checked 11 November: `eng`/`eng`
lists hosts under `247c131a…` and `dac9c123…` only). So hosts 2, 9 and 10 each need a gold
report on `840487b2…`. All three are x86-64 Linux containers, so the Linux-only `usnm_gold`
108 fits them. The reports are read in the English page configuration (`eng`/`eng`, PSM 3,
300 DPI), and they admit the hosts to the line scope only (step 2), never to `eng`/`eng`.

**One fresh campaign root per host.** The first `gold submit --target-host` for a root refuses
one that already has units ("cannot target a pre-existing campaign; use a fresh campaign
root", `gold::submit::run`). Make one root per host under the share's `gold/` directory, named
`[a-z0-9-]`, 41 characters at most, for example `lines8404-amd64-h2-20261112`. Copy
`bundle.tar`, `prepared.json` and `cache/` into it from
`current8404-amd64-calibration-20261109` (`cp -a`). Don't run `gold-prepare`: it downloads the
bundle's originals again, and LoC is refusing our requests. `gold submit` checks `bundle.tar`
against `prepared.json` and each cached original before it makes any unit; if it refuses, stop.

**Recovering a partial submit.** Never make a new root for a host whose submit failed part way:
that makes a second set of units for the host. Run the same submit again on the original root;
it skips units already marked `submitted` and the retry is allowed once the root has its
`assignment.json`. A unit left with a `submitting` marker is skipped (the run counts it as
uncertain) until someone checks the server for its workunit, `usnm_gold_<job id>`: remove the
marker if there is none, or rename it to `submitted` if there is.

**Submit**, once per host, pinned to the `docker_lines` gold version (batch 1621):

```sh
usnm-boinc-step --env prod --target bridge --step gold-submit --wait-mins 30 \
  --var GOLD_CAMPAIGN=lines8404-amd64-h2-20261112 \
  --var GOLD_ENGINE_IMAGE=sha256:840487b2aaa5a696dae61ded8fdcf0217cdf683e24c14e50ef0e728406aa122c \
  --var GOLD_ENGINE_BASE=sha256:942f5e0261c0cf465261515440972c1ff213ad0043831d32732895bf9c5839e5 \
  --var GOLD_TARGET_HOST=2 --var GOLD_DOCKER_LINES_VERSION=108
```

`GOLD_UNITS` defaults to 20 and `GOLD_ENGINE_VERSION` to 5.5.0.

**A targeted unit queues behind the host's running work.** It takes a CPU slot like any other
docker task, so a host whose slots hold long OCR tasks starts its gold late: on 11 November host 9
(6 CPUs) finished its 20 units in about 80 minutes, host 2 took them in about 4 minutes each once
started, and host 10 (2 CPUs, OCR tasks that average 2.5 hours) had finished none after 3 hours.
A host whose client is paused or off reports nothing. Don't wait for the slowest host: collect and
trust the roots that are complete (the next section), run the test batch on a trusted host, and
re-run `gold-trust` over all complete roots when the others finish.

**Collect** each root once its units are assimilated. The results are in `results/1621`:

```sh
usnm-boinc-step --env prod --target bridge --step gold-collect --wait-mins 30 \
  --var GOLD_CAMPAIGN=lines8404-amd64-h2-20261112 \
  --var GOLD_SPOOL=/project/usnmocr/results/1621 \
  --var GOLD_LANGUAGE=eng --var GOLD_PROFILE=eng
```

### 2. The line trust scope

A line-job scope lists its own hosts (#1753): those whose gold reports pass in the page
configuration its `line_basis` names. `gold-trust` with `GOLD_LINE_SCOPE` builds it from the
reports and writes only that entry of `gold/trust.json`. The top-level fields and every other
scope, `eng`/`eng` included, stay byte for byte as they were. `GOLD_CAMPAIGNS` adds the other
hosts' roots to the same build, so one run covers all three.
The entry is replaced, not merged (`Trust::promote_line_scope`): a later run lists the hosts of
the roots it is given, so give it every complete root, the earlier ones included, or it drops
their hosts. Where a root isn't complete (its units still out, or its host off), leave it out:
`GOLD_CAMPAIGN` names the first complete root, `GOLD_CAMPAIGNS` only the other complete ones,
and the check below expects only those roots' hosts. On 11 November the first run had host 9's
root only (`GOLD_CAMPAIGN=lines8404-amd64-h9-…`, no `GOLD_CAMPAIGNS`), because that was the only
complete one, and the `chr` entry listed host 9.

Back up the list first:

```sh
cp -p /srv/usnm-boinc/project/gold/trust.json \
  /srv/usnm-boinc/project/gold/trust.json.pre-chr-lines-$(date -u +%Y%m%dT%H%M%SZ)
```

Then, with the approved values:

```sh
usnm-boinc-step --env prod --target bridge --step gold-trust --wait-mins 30 \
  --var GOLD_CAMPAIGN=lines8404-amd64-h2-20261112 \
  --var GOLD_CAMPAIGNS=lines8404-amd64-h9-20261112,lines8404-amd64-h10-20261112 \
  --var GOLD_MAX_CER=0.08734328574534386 \
  --var GOLD_MANIFEST_SHA256=d8cd7279090a6427c0cc6f0e82573e3771c27f90df6500bf5a44b268f6e0f05f \
  --var GOLD_LANGUAGE=eng --var GOLD_PROFILE=eng \
  --var GOLD_LINE_SCOPE=chr/chr_phoenix \
  --var "GOLD_LINE_EVIDENCE=#1621 chr_phoenix line route: test set v2 silver CER 10.2% vs LoC 18.0% (report 2026-11-cherokee step 3); e2e 9 Nov: 3 pages, 700 of 734 lines took the model, 3 admitted by line-merge-v1; hosts by English gold on 840487b2"
```

`usnm-boinc` loads and validates the list before it writes, and refuses a line policy in
place of a page scope. Check what changed: everything but the `chr` entry must equal the
backup.

```sh
cd /srv/usnm-boinc/project/gold
diff <(jq -S 'del(.policies[] | select(.scope.language == "chr"))' trust.json) \
  <(jq -S . trust.json.pre-chr-lines-<stamp>)
jq '.policies[] | select(.scope.language == "chr")' trust.json
```

The `chr` entry must list the hosts of the roots you gave (2, 9 and 10 once all three are
complete) under `840487b2…`, PSM 13. If anything else
differs, stop and report. Don't `mv` the backup over the list: it is a whole-file snapshot, and
`gold-promote` or a hold may have changed the list since. Keep both copies. `spool-out` copies the share's
`gold/trust.json` to the hand-off container, so the next `spool-out` makes the change live
for collection.

### 3. Stage the pages

[`phoenix-pages.jsonl`](../../reports/2026-11-cherokee/phoenix-pages.jsonl) lists the 324
_Phoenix_ pages: each page's batch, ALTO sha256, the lines `export --line-read chr` reads,
whether test set v2 holds it, and the local copy of its scan (LoC's full-size IIIF JPEG) by
sha256. It was made from LoC's two OCR archives and the scans already on our storage, without
fetching anything ([the report](../../reports/2026-11-cherokee/report.md), "Reproducing").

| Batch                   | Pages | With lines | With lines and a local scan | Of them in the test set |
| ----------------------- | ----: | ---------: | --------------------------: | ----------------------: |
| `dlc_misctopsn83020866` |    84 |         66 |                          66 |                      13 |
| `dlc_misctopsn83020874` |   240 |        125 |                         124 |                      16 |

The 133 pages without lines would be skipped by `export` anyway. One page with lines,
`sn83020874/1829-03-04/ed-1/seq-2`, has no local scan; it waits until a scan can be fetched.
The 161 pages with lines outside the test set are the pages the model's real training lines
were cut from, so `line-report` on them isn't held-out evidence.

An export takes up to 100 pages of one batch. So, in order:

1. **Test batch**, 5 pages outside the test set (approved 11 November): `sn83020866/1828-03-06/ed-1/seq-1`,
   `sn83020866/1828-03-06/ed-1/seq-3`, `sn83020866/1828-03-20/ed-1/seq-1`,
   `sn83020866/1828-03-20/ed-1/seq-2` and `sn83020866/1828-03-20/ed-1/seq-3` (648 lines).
2. The other 61 pages of `dlc_misctopsn83020866` (13 of them in the test set).
3. `dlc_misctopsn83020874` in two exports of 62 (124 pages, 16 of them in the test set).

The production run reads the 29 test-set pages too (approved 11 November). They stay out of
the test batch, and `line-report` on them is production output, not a held-out score.

`usnm-boinc line-stage` writes one export's staging tree on the host that holds the scan
copies and the unpacked ALTO. It checks each scan and ALTO against the page list, gives each
scan a sidecar in the scan fetcher's layout (its `user_agent` says it is a local copy), and
writes a prefetch manifest of the pages. It prints the export's four `HANDOFF_` values:

```sh
usnm-boinc line-stage --pages docs/reports/2026-11-cherokee/phoenix-pages.jsonl \
  --select <page keys, one per line> --scans <scan copies> [--scans ...] \
  --loc-alto <the archives' ocr.xml, unpacked> --manifest-name chr-lines-1621-<n> --out <new dir>
```

Send the tree to the BOINC server container from that host, never through a workstation:

```sh
tar -C <tree> -c keep loc-alto manifests |
  <to the BOINC server container> usnm-boinc-step --env prod --target scans --step receive --wait-mins 10
```

The receive step takes only that layout. Staged files are pruned 4 days after they arrive, by
the first receive of each hour, so export and submit each staged batch within 4 days.

### 4. Export the line jobs

```sh
usnm-boinc-step --env prod --target handoff --step export --wait-mins 30 \
  --var HANDOFF_LINE_READ=chr --var HANDOFF_PLAN=chr-lines-1621 \
  --var ENGINE_IMAGE=sha256:840487b2aaa5a696dae61ded8fdcf0217cdf683e24c14e50ef0e728406aa122c \
  --var HANDOFF_BATCH=<from line-stage> --var HANDOFF_MANIFEST=<from line-stage> \
  --var HANDOFF_PAGES=<from line-stage> --var HANDOFF_SCANS=<from line-stage> \
  --var EXPECTED_HANDOFF_URL=<HANDOFF_URL from handoff.env>
```

Every `--target handoff` step needs `--var EXPECTED_HANDOFF_URL=<HANDOFF_URL from handoff.env>`
(this one, `collect` and `line-report`): with the local hand-off backend (`/handoff-state`),
`usnm-boinc-step` refuses the step without it, and it also refuses a value that differs from
the host's setting.

With `HANDOFF_LINE_READ`, the step mounts the staging area and reads each page's scan, its
LoC ALTO and the manifest from there; nothing comes from the hand-off container. It runs
`usnm-boinc export --line-read chr --loc-alto ...` against Cosmos (`COSMOS_ENDPOINT` in
`handoff.env`), writes the new journal entries back with their `line-read/` sidecars, and
prints the job ids. Each line job keeps LoC's ALTO beside it (`lines::LOC_ALTO_FILE`).

**If the export fails after it reserved some jobs**, don't run it again as it stands: a second
run can make a different `queued_at` for the same job, which the ledger rejects, and can
overwrite the first run's journal. A failed export prints no job ids, so find the ones it
reserved in the hand-off store. With the local backend (`HANDOFF_URL=/handoff-state`, the path
inside the step's container), the store is the host's `${USNM_BOINC_HANDOFF_ROOT:-/srv/usnm-boinc/handoff-state}`.
With an Azure `HANDOFF_URL`, copy the journals down first, as root on the host, with
`usnm-boinc handoff get --from-url <HANDOFF_URL> --prefix dispatch --to <new dir>` (the command
`handoff-job.sh` uses), and work in `<new dir>`, which then holds `jobs/`. Then, in the store's `dispatch/` directory
(or in `<new dir>`):

```sh
jq -r 'select(.plan == "chr-lines-1621") | "\(.job.id) \(.stage) \(.job.message.page)"' jobs/*/record.json
```

Each line is a job id, its stage and its page. Keep the jobs of this export's pages, including
any still at `prepared`. Run the export again with the same variables plus `--var HANDOFF_JOBS=<those job ids>`, so the existing
records load.

If a write-back failed, first settle the jobs the store lost. The log has their records, on
`USNM-HANDOFF-RECORD` lines, along with those of some jobs that were written after all. Hold the
hand-off lock while you do it. For each job with such a line:

- **The store has `jobs/<job id>/record.json`:** leave the job alone. A job's record is written
  after its other files, so the job is complete. It may also have moved on since, and the log's
  record would undo that.
- **The store has no record:** that alone doesn't show that the write failed, because the archive
  removes a finished job's record. Restore the record only if all of these are true:
  - No later line of the log says the job was written.
  - The controller's journal has no such job, and neither has any archive batch.
  - BOINC has no workunit for it.
  - Its scan is still in the staging area or the kept store, with the sha256 that the record names.
    The log doesn't have the scan, and `HANDOFF_JOBS` doesn't stage it again.
  - For a line job, its LoC ALTO and `line-read` files are in the store. The log doesn't have those
    either.

  Then write the job's last `USNM-HANDOFF-RECORD` line there as `record.json`, after its
  `request.json` if that is missing. The request is the record's `job` field (`jq .job`). If any
  of these is false or you can't tell, leave the job out and settle it by hand.

### 5. Submit, collect and check

Run the test batch through this step and check it before any other export. Then do the same
for each export.

**Submit** each host's share of the jobs, pinned to `usnm_ocr` 108 and targeted
(`submit_ocr_job` in `bridge-job.sh`). `JOB_IDS` takes up to 100 jobs, and every job in the
call goes to the one `LINE_TARGET_HOST`. Split each export's jobs about evenly over the hosts
the `chr` entry lists at that time (2, 9 and 10 once all three are trusted; a host that isn't in
the entry has its line results quarantined, so send nothing to it):

```sh
usnm-boinc-step --env prod --target bridge --step submit-remote --wait-mins 30 \
  --var HANDOFF_URL=<HANDOFF_URL from handoff.env> \
  --var JOB_IDS=<id>,<id>,... --var LINE_APP_VERSION=108 --var LINE_TARGET_HOST=2
```

The submit takes each job's page from the staging area (`handoff pull --scans`).

**Spool out** each job whose workunit is assimilated. This also copies `gold/trust.json` to the
hand-off container:

```sh
usnm-boinc-step --env prod --target bridge --step spool-out --wait-mins 30 \
  --var HANDOFF_URL=<HANDOFF_URL from handoff.env> \
  --var HANDOFF_SPOOLS=<id>=/project/usnmocr/results/1621,<id>=/project/usnmocr/results/1621
```

(or `JOB_ID` and `HANDOFF_SPOOL=/project/usnmocr/results/1621` for one job).

**Collect** through the hand-off step. It fetches each line job's `line-read/` sidecars
(`handoff get-line-read`), and `collect --trust` imports the result:

```sh
usnm-boinc-step --env prod --target handoff --step collect --wait-mins 60 \
  --var EXPECTED_HANDOFF_URL=<HANDOFF_URL from handoff.env> --var JOB_IDS=<id>,<id>,...
```

Import (`import` in `lib.rs`) merges the readings into LoC's page (`lines::merge_in`). It
writes the counts and rule `line-merge-v1`'s verdict to the job's `line-merge.json`
(`lines::admission`, `usnm_ocr_local::rule::line_merge`). The rule admits a page when every
line the job didn't read is LoC's text byte for byte, and at least half the lines it read took
the model's reading (`MIN_MODEL_SHARE`). An admitted page is published to `ocr-out` with
LoC's text kept as `text_loc`. Otherwise the result is kept under `accepted/`, the record is
marked `held` with `line-merge-v1: line_changed` or `line-merge-v1: model_share`, and
`collect` succeeds. A result from a host the line scope doesn't list goes to
`quarantine/<job>/`, and `collect` fails.

**Check** with the hand-off `line-report` step. It brings each job's record, accepted result and
`line-read/` down and runs `usnm-boinc line-report` on them. It only reads, and only as root on
the host:

```sh
usnm-boinc-step --env prod --target handoff --step line-report --wait-mins 30 \
  --var EXPECTED_HANDOFF_URL=<HANDOFF_URL from handoff.env> --var JOB_IDS=<id>,<id>,...
```

It prints one JSON line per collected line job: `stats` (lines read, model, fallbacks by
reason), `verdict` (rule v1, for comparison only), `line_merge` (`rule`, `verdict` `admit` /
`line_changed` / `model_share`, `cherokee`, `model`), and `ours`/`loc` language and damage. A
last line sums `pages`, `lines_read`, `lines_model`, `lines_fallback`, the `line-merge-v1`
verdicts (`line_merge_verdicts`) and the rule v1 `verdicts`. Record each batch's summary on
#1621 before the next export. Stop at any `line_changed`: it means a line the job didn't read
changed, which is a bug, not a reading. For comparison, the e2e run of 9 November read 734
lines on 3 test-set pages; 700 took the model's reading and all 3 pages were admitted.

**Per-word script detection (#1666).** `export --line-read chr --line-words` makes line
jobs with profile `chr_phoenix+eng` instead of `chr_phoenix`. The worker reads the line with
the syllabary model, reads the words that look Latin again with the English model
(`crates/usnm-boinc/src/lines/script.rs`) and puts those readings in place of the syllabary
ones. Everything else about the run is as above, with these differences:

- A worker built before this refuses the job (its route for `chr` is `chr_phoenix`), so the
  jobs need a `usnm_ocr` version built from this code, and a host that has the `eng` model
  beside `chr_phoenix` (the image has both; a native plan has to list `eng`). Publish the
  version through [app-release.md](app-release.md) as for any worker change.
- Its pages are decided by rule `line-merge-v2` (`line-merge.json`, `line_merge.rule`),
  which tests a page as v1 does but credits a line's Latin words in the half-as-many-letters
  test. `line-report` adds `latin_words` to each page's `stats` and to the summary.
- The line-job trust scope is keyed by profile, so `gold/trust.json` needs its own `chr`
  entry for `chr_phoenix+eng` (PSM 13, DPI 300) before a host's results are published.

### 6. Into the index

`ocr-sync` (its timer in the batch container) imports BOINC's `ocr-out` parts into `curated/ocr-local/`
([onprem-ocr.md](../../operations/onprem-ocr.md), "OCR pickup: ocr-sync (#296)"). A release with
`--ocr-local` admits a line job's page by `line-merge-v1` rather than rule v1
(`usnm_ocr_local::rule::judge_row`). The _Phoenix_ batches are already published, and the weekly
delta applies `ocr-local` only to the batches it indexes. So the pages reach search at a
[full rebuild](../../operations/rebuild-and-index-storage.md#full-rebuild-on-prem)
(`scripts/onprem/release.sh`).

Open, and not needed for the run: whether these pages wait for the next planned full rebuild
or get one of their own. The proposal is to wait.

After the rebuild, open the results as a draft PR: step 4 of
`docs/reports/2026-11-cherokee/report.md` (#1622).

**Rollback.** Hold the 108 versions with `app-version-hold.php` (above), once nothing pinned to
them is unfinished. To drop the line scope, remove only the `chr/chr_phoenix` entry from the current
`gold/trust.json`: write the edited list to a new file beside it with `jq`, check that every
other entry equals the current list's, then `mv` it over. Don't restore the
`trust.json.pre-chr-lines-*` snapshot as a whole; it would undo hosts admitted and holds set
since. Results already published stay published. A published page can be taken out of later releases
with a create-only `curated/ocr-local/revoked/<stamp>.json` naming its `engine` or `run`;
published text stays until a full rebuild ([onprem-ocr.md](../../operations/onprem-ocr.md),
"Our OCR in releases (#296)").

## Cherokee line jobs on GHN pages (#1622)

The 699 _Phoenix_ pages that only Georgia Historic Newspapers (GHN) holds have no LoC ALTO, so
their line boxes come from the line finder at staging instead. The design and its measurements
are in step 4 of [the report](../../reports/2026-11-cherokee/report.md). The finder is S1 and
the reader `chr_phoenix`, as [#2128](https://github.com/tgoodyear/usnewsmap.com/issues/2128)
adopted them. The run follows the section above, with these differences.

**Worker.** A GHN page's job has its page under its wire key (`ghn` before the LCCN) and its
scan URLs on GHN's IIIF service, and a worker built before this refuses it (`Job::validate`).
The jobs also use the word route (`--line-words`, profile `chr_phoenix+eng`, #1666). So they
need new `usnm_ocr` and `usnm_gold` versions under `docker_lines`, built from a main that has
both. Publish them held with a version number neither app has used: 1.9 (109) if it is still
free ([app-release.md](app-release.md), "A worker for line jobs only"). They are pinned and
targeted like the 1.8 (108) line jobs, in batch 1621 (`LINE_BATCH`).

**Server.** The server needs two changes before the run, as the 1.8 roll did (#1682):

- The server image's `gold-engine-platforms.json` must bind the new worker to its Tesseract
  engines. Without that, `gold` submit refuses the worker. The binding for worker `e23798d7`
  (main `3b1a9974`) is in #2135. Each platform maps to the `USNM_TESSERACT_IMAGE` in that
  architecture's published image config: amd64 `5647ac68`, arm64 `f28fc104`.
- `submit-remote` and `spool-out` run from the server image, and a server built before #1622
  rejects GHN jobs (`Job::validate`). Build the server and bridge images from a main that has
  both #1622 and the binding, switch `SERVER_IMAGE` on the BOINC host, and install main's
  `onprem-step.sh` there.

**Gold and trust.** As in steps 1 and 2 above, on the new worker's digest: one fresh gold
root per host, pinned with `GOLD_DOCKER_LINES_VERSION=109`, collected from `results/1621` in
the English page configuration. Then `gold-trust` writes a line scope of its own for the word
route, `GOLD_LINE_SCOPE=chr/chr_phoenix+eng`, with the approved English `GOLD_MAX_CER` and
`GOLD_MANIFEST_SHA256` of step 2 and evidence naming #2128 and #2094. The `chr/chr_phoenix`
entry of the 1621 run stays as it is. Check the diff as step 2 says, with
`select(.scope.profile == "chr_phoenix+eng")` in place of the language filter.

**Boxes.** On the machine that holds the GHN images, run the staging step
(`scripts/ocr-survey/chr_ghn_layout/ghn_boxes.py`; the report's "Reproducing" has the
commands). It writes `line-boxes/ghn/<local id>/boxes.jsonl` for each page and
`line-boxes/summary.jsonl`, and `ghn_boxes.py pilot` writes the pilot's 5 `ghn:` ids to
`pilot.txt`. Look at the pilot pages' boxes by eye before staging them.

**Stage.** `usnm-boinc line-stage-ghn` takes the place of `line-stage`. It checks each image
against [`ghn-pages.jsonl`](../../reports/2026-11-cherokee/ghn-pages.jsonl) and each
`boxes.jsonl` against its image. It refuses a page the merged-lines check held and a page with
no Cherokee line. Then it writes the scan under the page's wire key with a sidecar, the boxes,
and a prefetch manifest, and prints the four `HANDOFF_` values. For the pilot:

```sh
usnm-boinc line-stage-ghn --ghn-pages docs/reports/2026-11-cherokee/ghn-pages.jsonl \
  --select pilot.txt --images <the GHN fetcher's output directory> \
  --line-boxes line-boxes --manifest-name chr-ghn-1622-pilot --out <new dir>
tar -C <new dir> -c keep line-boxes manifests |
  <to the BOINC server container> usnm-boinc-step --env prod --target scans --step receive --wait-mins 10
```

**Export** with `HANDOFF_LINE_WORDS=1`, the new worker and a plan of its own:

```sh
usnm-boinc-step --env prod --target handoff --step export --wait-mins 30 \
  --var HANDOFF_LINE_READ=chr --var HANDOFF_LINE_WORDS=1 --var HANDOFF_PLAN=chr-ghn-1622 \
  --var ENGINE_IMAGE=<the 1.9 worker's digest> \
  --var HANDOFF_BATCH=<from line-stage-ghn> --var HANDOFF_MANIFEST=<from line-stage-ghn> \
  --var HANDOFF_PAGES=<from line-stage-ghn> --var HANDOFF_SCANS=<from line-stage-ghn> \
  --var EXPECTED_HANDOFF_URL=<HANDOFF_URL from handoff.env>
```

`handoff-job.sh` sees the wire keys and runs `usnm-boinc export --line-read chr --line-boxes
... --line-words`. One export is all GHN pages or none. It reserves no native ledger row: the
pages are not in the search pipeline, and a ledger row would give them a bare id there.

**Submit, collect and check** as in step 5, with `LINE_APP_VERSION=109`, to hosts the
`chr/chr_phoenix+eng` entry lists. `import` assembles each page from its readings
(`lines::boxes::assemble`) and judges it with `line-assemble-v1`. It writes the counts, the
verdict and the page's `ghn:` id to `line-merge.json`, and the assembled text and ALTO to
`line-assemble/`. Then it marks the record held, `line-assemble-v1: <verdict>; ghn:<...> is not
ingested yet (#1622)`, whatever the verdict, and publishes nothing to `ocr-out`. `line-report`
gives such a page `doc_id`, `verdict` `no_loc_text`, and `line_merge.rule` `line-assemble-v1`.
A failed GHN job isn't retried through `retry`, because it has no ledger row. Export the page
again in a new plan (`HANDOFF_PLAN=chr-ghn-1622-r<n>`) with another page deadline
(`--var HANDOFF_TIMEOUT_SECS=<seconds>`, which the hand-off passes as `export --timeout-secs`;
1800 by default). The deadline is part of the job's
identity, so the new job and its workunit differ from the failed one's; the same deadline would
build the same job id, which the journal already holds under the old plan.

**Pilot stop rule.** Stop at any collect failure, or if fewer than 4 of the 5 pilot pages are
admitted by `line-assemble-v1`. Record the pilot's `line-report` summary on #1622 before any
other export.

**Into the index.** Not yet. The held pages wait for the ingest of `ghn:` pages, which is
separate work: a `ghn:` page has no LoC row to compare with, and `ocr-sync` and the release take
bare ids today.

## Rotating a plan onto a new worker version

A plan pins its bundles to `bundle_app_version`. Publishing a newer `usnm_ocr` version makes
the feeder stop loading the pinned one, so the plan's unsent bundles stop going out. Host
trust is keyed by worker digest, so it starts over on a new image. On 9 November both
happened during one roll (#1687, #529). Since then a new `usnm_ocr` or `usnm_gold` version is
published held, and released in the rotation step below
([app-release.md](app-release.md#held-versions)). Each production step needs the
maintainer's approval and runs through the session that owns production. Steps in this order:

1. **Publish held.** Release the new `usnm_ocr` and `usnm_gold` versions for every platform
   the current ones have, with `--hold` (`--what-if` first). Hosts see no change: the
   versions are deprecated and the live plan keeps its pin.
2. **Server.** Switch the BOINC server container to a server image built from a commit that has this change and
   binds the new worker in `gold-engine-platforms.json`. A gold release refuses without the
   binding. An image without this change has no `ocr_app_versions` in its inventory (the
   controller only warns) and no `app-version-hold.php` (copy it in with `podman cp`).
   The commit must also list the new worker in `boinc/project/served-ocr-workers.json`. That list
   is built into the image, and with `USNM_REFUSE_UNTESTED_KINDS=1` the server refuses every job
   of a worker that isn't in it ([job-gate.md](../server/job-gate.md)). Open the pairings of this
   build for the new worker before step 5.
3. **Rotation window.** On the feed monitor host, defer the alerts that a rotation trips:

   ```sh
   python3 /opt/usnm-feed-monitor/feed_status.py --rotation-start \
     --state-dir /var/lib/usnm-boinc-feed-health --minutes 180 --reason "<approved rotation>"
   ```

4. **Gold first.** Release the new `usnm_gold` versions with
   `app-version-hold.php --action release`. In the same step, point the live plan's
   `gold_onboarding` entry at the new worker:
   its `campaign` prepared for the new image, `engine_base` its amd64 engine, and `image` the
   new worker digest (`sha256:...`). Without `image` the scope onboards onto the plan's own
   `image`, the old worker. `gold_onboarding` is outside the allocation digest, so this isn't a
   new plan, and the plan's `image` stays the old one:

   ```json
   "gold_onboarding": [
     {"campaign": "current8404-amd64-calibration-20261109", "language": "eng", "profile": "eng",
      "engine_base": "sha256:942f5e02…", "image": "sha256:840487b2…"}
   ]
   ```

   Calibrate arm64 hosts by hand, as before. Wait until `gold-promote` has added the project's
   hosts on the new digest in `gold/trust.json`. Meanwhile the live plan keeps feeding OCR on
   the old version, and every collected result comes from a host trusted on the old image.
   Gold units already out for the old image are refused from the release on; let them expire.

5. **Rotate OCR.** Stop the scan-fetch container's controller timer between ticks, then, together:
   1. `app-version-hold.php --action min-version --min-version <oldest pin still needed>`: the
      oldest version that an unfinished workunit is pinned to, or that a `prepared` or `reserved`
      journal of the plan has as its worker. After one rotation that is usually the old pin, but
      it can be an older one. The feeder then keeps that version loaded beside the new one, so
      the jobs made for it still go out.
   2. `app-version-hold.php --action release` for each new `usnm_ocr` app version. It refuses
      while a change would strand unfinished units pinned to a version.
   3. Change the live plan's worker, as below.
   4. Run one `--apply` tick by hand, check that it submits bundles and that a host takes one,
      then turn the timer back on.
6. **Close the window** once ticks are clean and `cpu_shortage` is healthy:
   `feed_status.py --rotation-end --state-dir /var/lib/usnm-boinc-feed-health`.
7. **Later.** Raise `min_version` to the new pin, or leave it. Raise it only once every workunit
   pinned to the old version has finished and no `prepared` or `reserved` journal of the plan has
   the old worker's image. The hold tool refuses a raise that strands workunits, but it doesn't
   see the journals: check those yourself.

**Changing the worker in the plan.** Set `image` and `bundle_app_version` to the new worker's, and
list the worker the plan had until now in `earlier_workers`. `gold_onboarding` stays as step 4 set
it. The digests are shortened here:

```json
"image": "sha256:6fd0b83b…", "bundle_app_version": 114,
"earlier_workers": [{"image": "sha256:dac9c123…", "bundle_app_version": 106}]
```

- Only a plan that sends bundles can have the list, and each image needs its own version.
- The list and the present worker are at most 8 workers together, and the one the plan began with
  comes first. At the next rotation, add the outgoing worker to the end of the list, unless it is
  there already. Never reorder or shorten it.
  The plan's hash is taken with that first worker, so the plan keeps its name, state, journals and
  archive batches.
- Jobs already made for an earlier worker stay the plan's. They are submitted pinned to that
  worker's version, so keep `min_version` at the oldest version that still has unsent jobs. A page
  whose export was interrupted is exported again with the worker it had.
- The export takes a job's other engine values (Tesseract version, model digest, profile) from
  the exporter, not from the plan. If the server image of step 2 changes one of them, let the
  ticks finish every `prepared` page before that switch: exported again after it, such a page
  would get another job id, and the plan would refuse it.
- An export of Penn State pages that stopped half way can leave a page's job id under
  `psu-pages/<plan>/<page>` without a journal. The plan can't see it, and exports the page with the
  new worker, which that file refuses. Before the change, run such an export again until each of
  those ids has its journal ([Penn State pages](penn-state-pages.md)).
- A checkout or controller from before this field refuses a config that has it. Install both first,
  on every program that reads the config.

**Rollback.** Once the plan has submitted bundles pinned to the new version, holding that
version would strand them, and `app-version-hold.php` refuses. So, in this order:

1. With the controller timer stopped, set `image` and `bundle_app_version` back to the old
   worker's. Keep the whole `earlier_workers` list in its order, and add the worker you are leaving
   to its end if it isn't listed. The old version is still loaded, because `min_version` is still
   the one from step 5.1: leave it there.
2. Leave the new `usnm_ocr` versions released, so the outstanding bundles pinned to them go out and
   drain. Turn the timer back on.
3. Once every workunit pinned to the new version has finished, and no `prepared` or `reserved`
   journal of the plan has its image, hold the new versions. The hold tool doesn't see journals.
   Finished means no unsent or in-progress result, nothing awaiting validation or a retry, and
   assimilated; a bundle still in progress can fail and need a replacement on the new version.
   The hold tool's stranding check counts all of these, so preview first, then apply, with the
   check on (no `--accept-stranded`):

   ```sh
   podman exec usnm-boinc-server php /usr/local/lib/usnm-boinc/app-version-hold.php \
     --project /project/usnmocr --journal-dir /project/usnmocr/ops-app-versions \
     --app-version ID --action hold
   podman exec usnm-boinc-server php /usr/local/lib/usnm-boinc/app-version-hold.php \
     --project /project/usnmocr --journal-dir /project/usnmocr/ops-app-versions \
     --app-version ID --action hold --apply
   ```

   If it still refuses, its preview names the version, the platforms and the count of
   unfinished workunits (`stranded_workunits`): wait and run it again. A held version stays
   published.

### What fires during a rotation

| Check              | Fires when                                                                       | During a rotation                                                                                                   | With the window                                                               |
| ------------------ | -------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------- |
| `collection`       | a source is unknown for 3 minutes                                                | the controller's timer stopped, or a tick by hand, for more than 15 minutes ("no recent completed controller tick") | a missing controller tick doesn't count; any other unknown source still fires |
| `cpu_shortage`     | own clients have more idle CPU slots than eligible unsent results for 30 minutes | no refill while the timer is stopped, or while ticks fail                                                           | held until the window ends, then fires if still true                          |
| `usnm_ocr_no_work` | OCR has a backlog and no new workunit for an hour                                | the same                                                                                                            | held until the window ends                                                    |
| `controller_tick`  | two failed ticks in a row                                                        | collect stops each tick on a result from a host not yet trusted on the new image                                    | not covered: step 4 is what prevents it                                       |

The window lasts at most 240 minutes, and every other check fires as usual inside it. A host
with only an older version installed no longer makes the eligibility check unavailable
(`collection` fired on 9 November for that): the collector counts it for the version the
scheduler would send it.

## Not changed

Claims, the export, the ledger, the hand-off record and its publication, trust and gold checks,
the validators and assimilators, the plan class, and every other app. Priority pages still go
one per unit unless `ocr-priority` is set above 1.
