# Checks before a job is sent

Stage 0 of the [controller design](controller-workers-design.md) (its sections 4 and 6): what keeps a job that a released worker would refuse from reaching volunteers, and how to find and cancel such jobs if they got out. The code is `gate.rs`, `gate/pairings.rs` and `recall.rs` in `crates/usnm-boinc/src`.

Everything here is off until its setting is there. With no setting, submits do what they did before.

| Setting                              | Where                       | What it does                                                                      |
| ------------------------------------ | --------------------------- | --------------------------------------------------------------------------------- |
| `USNM_RECORD_EXPORTER_BUILD=1`       | `handoff.env`, `bridge.env` | `export` and the retries write the commit they were built from on each new record |
| `USNM_REFUSE_UNTESTED_KINDS=preview` | `bridge.env`                | A submit says in its log which jobs the next setting would refuse, and sends them |
| `USNM_REFUSE_UNTESTED_KINDS=1`       | `bridge.env`                | A submit makes no workunit for a job of a kind CI does not cover for its worker   |
| `USNM_PAIRING_GATE=preview`          | `bridge.env`                | A submit says in its log which jobs the next setting would refuse, and sends them |
| `USNM_PAIRING_GATE=1`                | `bridge.env`                | A new pairing sends a first batch only, and one the worker refuses is stopped     |

The scheduler logs what a submit said as a `boinc_batch_job_gate` event, with the number of jobs for each reason. It logs nothing when the checks refused no job, or would refuse none.

The inventory reports both checks' settings as `job_gates`. The refill worker of `usnm-controller` sends nothing unless both are `1`; the Python tick does not look at them.

The refusal of exact-identity jobs ([onprem.md](onprem.md#exact-identity-retries-2600)) is separate and always on.

## The exporter build

`exporter_build` in a job's `record.json` is the commit, in full, from which the `usnm-boinc` that made the job was compiled. The image build passes it in (`USNM_GIT_SHA`); a binary built without it writes no field. It can be older than the commit of the server image: `build-boinc-images.sh` uses the last binary again when none of its inputs changed, and that binary still names its own commit. So take a build from the records, not from an image's tag. A record without the field loads as before, and is reported as made by build `unrecorded`. The build is not part of the job file, so job ids and what a worker reads do not change.

Every reader of a record refuses a field it does not know, so turn it on in this order:

1. Deploy `scripts/corpus/data_catalog.py`, `onprem-step.sh`, the server image and the hand-off image from a commit that has the field, and any other installed `usnm-boinc` that reads journals. None writes the field yet.
2. Add `USNM_RECORD_EXPORTER_BUILD=1` to `handoff.env` (exports, controller retries) and `bridge.env` (host retries). The next step reads it.

To turn it off, remove the lines. Records written in the meantime keep the field, on the BOINC host and in the controller's journals. To go back to an image older than the field:

1. Remove the setting from both files. An older `onprem-step.sh` also refuses a `handoff.env` that has it.
2. Stop the plans and list the server's records that have the field: `grep -l '"exporter_build"' <hand-off root>/jobs/*/record.json`. Do the same in the controller's journals.
3. Let the listed jobs drain, and move them out with `archive_history.py bridge`.
4. Install the older image when both lists are empty. If a job can't be drained, stay on an image that knows the field.

## Kinds CI does not cover

CI gives each released worker a new job of each kind it is sent ([New jobs in released workers](../apps/app-release.md#new-jobs-in-released-workers-2600)), from the list in `boinc/project/served-ocr-workers.json`. With `USNM_REFUSE_UNTESTED_KINDS=1` a submit works out the job's kind and refuses it when the list does not have that kind for the job's worker version. A job with no pinned version could go to any page worker, so every page worker listed must have its kind. The check knows only the list, not what is registered in BOINC: a version must be on the list before it is released, and stay on it until it can no longer be sent.

The kinds are `page`, `page-score` (a score whose exact and legacy readings give two ids), `page-psu` (a Penn State scan, #1592), `retry`, `bundle`, `page-column-cut`, `retry-column-cut`, `bundle-column-cut`, `lines`, `lines-ghn`, `lines-words` and `lines-retry`. The language, model profile and time limit of a job are not part of its kind.

A refused job:

- has no workunit, and stays `reserved`, so nothing is lost and the page keeps its place;
- is written to `gate/refused/<job id>.json` under the hand-off root, with its build, worker version, kind and reason, and the reservation it is of (the record's `stamp`);
- is reported on the submit's stderr with the reason, and as `refused <job id>` on its stdout. The step still succeeds, so the rest of the plan's jobs go on;
- is tried again by a later submit of its plan: the inventory reports when it was refused (`refused_at`), and a tick takes such jobs after all others, the one refused longest ago first, so they do not hold up the rest. Once the list covers its kind, or the setting is off, it is sent and its file is removed.

Some reasons last: trying again can't change them (`refused_lasting`, `refused_stamp` and `refused_reason` in the inventory, `refused-lasting <job id> <when> <stamp> <reason>` on the submit's stdout). A submit with `GIVE_UP_REFUSED=1` settles such a job as failed instead of leaving it `reserved`, and prints `given-up <job id>`. The job's record on the server stays `reserved`: the marker among its results and `given_up` in its refusal file say that it is settled. The next collect finds it as it finds any failed job. Only the refill worker sets that, on a job's last try; see [its design](controller-workers-design.md). The result it writes names the reservation it is of (the record's `stamp`). No submit takes a job that was given up, and that includes native and cloud submits. If the page is reserved again under the same job id, the new job is neither sent nor collected as the old one's failure: it stays `reserved` until the old result is moved away. The archive has no route for failed jobs yet (issue #2725), so that is done by hand.

Three kinds of job are never given up: a retry, a job that came off no work queue, and a job that was taken out of a bundle, because the bundle had a workunit.

A submit prints `taken <job id>` for each job that got its workunit. These lines and the refusals are in the order in which the host handled the jobs, so the refill worker can tell which refusals came after the last job taken.

The archive leaves `gate/refused/<job id>.json` where it is. It then counts for nothing: a page that is reserved again can get the same job id, but its record has another `stamp`. The next submit of the new job writes the file anew, or removes it when the job passes.

A refused job still counts as pending for its plan, so many of them slow the plan's refill. List them with:

```sh
usnm-boinc-step --env prod --target bridge --step gate --wait-mins 15
```

**Before setting it to 1,** run with `preview` for a day and read the submit logs. Versions 106, 111, 114, 115 and 116 take pages, version 108 takes `lines`, and only 114, 115 and 116 have the column-cut kinds. A column-cut job must be pinned to one of those three: an unpinned one is refused while an older page worker is on the list. To send another kind, or use a new version, add it to the list with its job in `job_set.rs`, let CI pass, and deploy the server image: the image has its own copy of the list.

To roll back, remove the setting. No record changes.

## New pairings start with a first batch

A pairing is one exporter build, one worker version and one kind of job. With `USNM_PAIRING_GATE=1` each has a state, kept in `gate/pairings.json` under the hand-off root:

| State     | What a submit does with its jobs                                             |
| --------- | ---------------------------------------------------------------------------- |
| `trial`   | Sends up to 6 workunits at once and 24 in all. Every new pairing starts here |
| `open`    | Sends them all                                                               |
| `stopped` | Sends none, until an operator sets the pairing again                         |

A trial pairing opens by itself when 3 of its first workunits have a valid result, from at least two computers. If 24 have gone out and it has not opened, it waits for an operator. A bundle counts as one workunit, and one in which any page failed does not count as a success: BOINC calls its result valid all the same. Nor does a workunit that BOINC failed or cancelled for good, even with a good result.

A job that is not sent is refused as an untested kind is: it stays `reserved`, its reason is in `gate/refused/`, and the plan's next submit tries it again. No page is lost when a pairing closes. With the setting on, a bundle holds pages of one build only. A job with no pinned version must pass for every page worker listed.

**A new exporter binary is a new build**, for exports and for retries, so after a deploy that recompiles one its pairings start as trials. (A server image that uses the last binary again keeps its build: [The exporter build](#the-exporter-build).) The jobs of the earlier build are still sent. To skip the first batch for a build that is known to be good, set its pairings open before the deploy.

## A stop on a pattern

The first thing a submit step does, with the setting at `1` or `preview`, is read the results that came back. When the worker refused three different workunits of one pairing on two or more computers, the pairing is stopped at once, whether it was open or a trial. The same step then sends no more of its jobs. The stop never cancels anything: the jobs already out are cancelled with a [recall](#recall).

BOINC stores a refusal as a client error (`outcome` 3) whose stderr ends with the worker's error, for example `Error: job identity mismatch`. Version 106 has no exit code of its own for it, so it is told apart by that text: the messages of the job file's own checks, listed as `REFUSALS` in `pairings.rs`. A crash, a timeout, a damaged download, a missing model file and an engine failure do not count. Nor do any number of refusals from one computer.

Version 106 checks every page of a bundle before it starts, so one page it refuses fails the whole bundle and counts. A page that fails later, in the run, is only an error inside a valid result. That keeps a trial from opening, but does not stop a pairing that is already open.

It reads every refused result of the last two days, 300 at a time, but for those of workunits made before all the pairings that are not stopped were set. If the database can't be read, the step logs that and submits with the pairings as they were. A stop shows in the submit log, in `GATE_ACTION=list` and as refused jobs; nothing sends an alert yet.

## Turning the pairing gate on

Without the seeding in step 4, every pairing would start as a trial and the queue would run low. Do these in order:

1. Turn on `USNM_RECORD_EXPORTER_BUILD` ([above](#the-exporter-build)). Without it every job is of build `unrecorded`, a new exporter looks the same as the old one, and the gate only guards new kinds and versions.
2. Add `USNM_PAIRING_GATE=preview` to `bridge.env`. A submit now says which jobs would be refused, and `observe` may already write a stop to `gate/pairings.json`, which preview does not enforce.
3. List the builds that have jobs on the host: `jq -r '.exporter_build // "unrecorded"' <hand-off root>/jobs/*/record.json | sort | uniq -c`. Do this once the running images have made jobs with step 1 on, for exports and for retries: a build can be older than its image's tag, so the records are the only list to go by.
4. Set the known good pairings open: each of those builds, with `page`, `page-score`, `retry` and `bundle` for version 106 and `lines` for 108.

   ```sh
   usnm-boinc-step --env prod --target bridge --step gate --wait-mins 15 \
     --var GATE_ACTION=set --var GATE_BUILD=unrecorded --var GATE_KIND=bundle \
     --var GATE_APP_VERSION=106 --var GATE_STATE=open
   usnm-boinc-step --env prod --target bridge --step gate --wait-mins 15 --var GATE_ACTION=list
   ```

   Do not open a build whose jobs were refused, such as those of 21 Dec: recall its jobs first.

5. When the submit logs of a day say nothing would be refused but what you expect, change the setting to `1`.

To reopen a stopped pairing, fix the cause, recall its open jobs and set it to `trial`, or to `open`. Setting a pairing forgets what was seen of it, so an earlier refusal does not stop it again. A later refusal counts only if its workunit was made after the pairing was set, so a job from before the fix that comes back late does not stop it. If the fault is not fixed, it takes new jobs, refused in their turn, to stop the pairing again.

To roll back, remove the setting. The next submit sends what was refused. `gate/pairings.json` is then ignored and may stay. An image older than the gate ignores it too.

## Recall

`usnm-boinc recall` lists the open `usnm_ocr` workunits made by jobs of one exporter build, kind and worker version. Open means not cancelled, not failed for good and with no accepted result. It reads the jobs from the hand-off root and the workunits from the BOINC database, and prints one JSON line for each and a summary last. It cancels nothing unless told to.

Run it as root on the BOINC host. The controller cannot: its key does not take these variables.

```sh
# What is open, for any mix of the three filters:
usnm-boinc-step --env prod --target bridge --step recall --wait-mins 15 \
  --var RECALL_BUILD=<commit> --var RECALL_KIND=page --var RECALL_APP_VERSION=106
# Cancel what no computer holds. All three filters are needed:
… --var RECALL_APPLY=1
# Cancel what computers hold as well:
… --var RECALL_APPLY=1 --var RECALL_IN_PROGRESS=1
```

`RECALL_BUILD=unrecorded` takes the jobs whose record has no build. A bundle is listed when any of its pages matches, and is cancelled whole. A unit that is not pinned to a version matches the version a computer holds it with. While none does it matches every version on the list that takes pages, since BOINC could send it to any of them.

With `RECALL_IN_PROGRESS=1` a computer that has the task may still finish it, and nothing uses the result: BOINC tells it to stop only with `send_result_abort` in the project's `config.xml`, which this project does not set. What the option saves is the further attempts on other computers.

A unit with a good result is always left, and so is one a computer took after the list was read, unless `RECALL_IN_PROGRESS=1`. The version, and that the unit is still open, are checked again as it is cancelled. These lines say `"action":"left"`. If the run stops part way, run it again: cancelled units are no longer open.

BOINC can send a unit assigned to one host at the moment it is cancelled. Five seconds after the last cancel the command looks at the cancelled units again, names any with a result made since its cancel, even one already back, under `sent_as_cancelled` in the summary, and fails. They stay cancelled.

Afterwards the collect step finds the cancelled units as it finds any other:

- A page sent alone is collected as failed with error mask 16 and its claim is dead-lettered. It needs a new job, made by an operator, as any failed page does.
- A bundle's pages go back to `reserved` and the plan submits them again. **Stop the plan or the kind first,** or the same jobs go straight back out.

## What is not here

- **The worker's own acceptance check** (the rest of check 2) and **ending a job on its second refusal** (check 5) both need a new worker release. Until version 106 is retired, the refusals above cover the known mismatch and untested kinds, and do not prove that a worker accepts a given job.
- **An alert** on the first refused job or a stopped pairing. With the tick, both are in the submit log and the `gate` step only. The refill worker logs `boinc_refill_refused` and `boinc_refill_paused`, and its report has the counts, but no alert reads them yet.
- Native units (`usnm_ocr_native`), the cloud submit path, and the gold and spot-check replays are not checked: the CI set does not cover their workers.
