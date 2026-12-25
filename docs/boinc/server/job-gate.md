# Checks before a job is sent

Stage 0 of the [controller design](controller-workers-design.md) (its sections 4 and 6): what keeps a job that a released worker would refuse from reaching volunteers, and how to find and cancel such jobs if they got out. The code is `gate.rs` and `recall.rs` in `crates/usnm-boinc/src`.

Everything here is off until its setting is there. With no setting, submits do what they did before.

| Setting                              | Where                       | What it does                                                                      |
| ------------------------------------ | --------------------------- | --------------------------------------------------------------------------------- |
| `USNM_RECORD_EXPORTER_BUILD=1`       | `handoff.env`, `bridge.env` | `export` and the retries write the commit they were built from on each new record |
| `USNM_REFUSE_UNTESTED_KINDS=preview` | `bridge.env`                | A submit says in its log which jobs the next setting would refuse, and sends them |
| `USNM_REFUSE_UNTESTED_KINDS=1`       | `bridge.env`                | A submit makes no workunit for a job of a kind CI does not cover for its worker   |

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

The kinds are `page`, `page-score` (a score whose exact and legacy readings give two ids), `retry`, `bundle`, `page-column-cut`, `retry-column-cut`, `bundle-column-cut`, `lines`, `lines-ghn`, `lines-words` and `lines-retry`. The language, model profile and time limit of a job are not part of its kind.

A refused job:

- has no workunit, and stays `reserved`, so nothing is lost and the page keeps its place;
- is written to `gate/refused/<job id>.json` under the hand-off root, with its build, worker version, kind and reason;
- is reported on the submit's stderr with the reason, and as `refused <job id>` on its stdout. The step still succeeds, so the rest of the plan's jobs go on;
- is tried again by a later submit of its plan: the inventory reports when it was refused (`refused_at`), and a tick takes such jobs after all others, the one refused longest ago first, so they do not hold up the rest. Once the list covers its kind, or the setting is off, it is sent and its file is removed.

A refused job still counts as pending for its plan, so many of them slow the plan's refill. List them with:

```sh
usnm-boinc-step --env prod --target bridge --step gate --wait-mins 15
```

**Before setting it to 1,** run with `preview` for a day and read the submit logs. Today's list has `page`, `page-score`, `retry` and `bundle` for version 106 and `lines` for 108. It has no column-cut kind, and no version released since. To send another kind, or use a new version, add it to the list with its job in `job_set.rs`, let CI pass, and deploy the server image: the image has its own copy of the list.

To roll back, remove the setting. No record changes.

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
- **The first batch of a new pairing** (check 3) and **the stop on a pattern** (check 4) follow in a separate change.
- Native units (`usnm_ocr_native`), the cloud submit path, and the gold and spot-check replays are not checked: the CI set does not cover their workers.
