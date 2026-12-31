# The collect worker

`usnm-controller collect` publishes the finished pages of a container plan beside the plan's tick. It is the Collect worker of [the controller's design](controller-workers-design.md#the-workers), and is off until a plan is handed to it.

A plan's tick does everything in turn: refill, collect, archive, reports. While it does one of the others, finished pages wait. When many wait, the tick collects for as long as its budget allows, and everything else waits. On the main plan, collecting took about 22% of the 24 hours to 26 December 2026, in 29 phases for 31,905 pages. One of them stopped at its budget of 1,800 seconds with about 12,800 finished pages still waiting.

## How it works

The worker looks for finished pages every 30 seconds (`--poll-secs`), and goes on after five seconds while more are waiting. Each look reads the inventory and every plan's journals. When a look leaves nothing to go on with, the worker therefore rests for at least ten times what the reading took, up to 15 minutes. Several plans are collected side by side and do not wait for each other. The worker works in _holds_:

1. It takes the tick lock (shared) and its own lock record on the BOINC host, `<plan>-collect`, and one more for each further [lane](#lanes).
2. It reads the inventory, the journals and the tick's state, and lists the plan's pages that have a result and no published journal. Pages kept back by a held scope, passed over by the plan or already archived are left out, as in the tick. A page kept because its host had no gold report is [taken again](#results-kept-for-a-gold-report) once the host has one. So is a page whose journal does not match the allocation in the tick's state, or whose jobs are not one chain of retries, until the tick or an operator has dealt with it. A reservation of another plan that the tick passed over counts again as soon as that plan holds the message again.
3. For one group of up to 100 pages after another, it brings the results to the hand-off store and publishes them, with the tick's own two steps (`spool-out` and `collect`). It publishes a group only when `spool-out` sent the trust list after the group's results. If not, the next hold tries the group again.
4. After `hold_groups` groups, or after 20 minutes with at least one group done, it begins no other group and gives the locks back.

- **Beside the tick.** The tick has a lock record of its own, so it can refill while the worker collects. On the BOINC host, the steps of both share the hand-off lock, and each has a lock for its own scope, so they overlap. Only the few steps that take the hand-off lock alone, such as renewing claims, wait for the worker's running step.
- **The archive.** A dispatch archive takes the tick lock alone, so it never runs beside the worker. Before a hold, between groups and between a group's two steps, the worker looks at the lock that the archive holds while it waits or works. It begins nothing while that lock is taken, so several plans' holds cannot keep the archive waiting. It looks for the pause file in the same places.
- **No state, no database.** The journals say what is published. A hold that was cut off leaves the rest of its pages as they were, and the next hold finds them. The worker reads the tick's state file and never writes it.
- **Whose turn it is.** The tick notes in its state that it leaves the results to the worker. Without that note the worker does nothing, so the two do not both collect.

## Lanes

With `lanes` above 1, a hold works on that many groups at once. Each lane takes the next group that no other lane has, and runs that group's two steps one after the other. A page is in one group only, and both steps work page by page, so lanes do not touch the same files.

- The second lane's lock record is `<plan>-collect-2`, up to `<plan>-collect-4`. The lanes' steps share the hand-off lock on the BOINC host, as they do with the tick's.
- The first hold after a start takes all four lanes' records, whatever `lanes` says. A worker that was cut off may have had more lanes, and taking a record over waits for the step its last holder left.
- If the BOINC host refuses one lane's step because its lock record is gone, no lane starts another step in that hold.
- More than one lane needs `--step-lock-wait-secs` above 0 in the plan's flags. Without a wait, steps that start together refuse each other.
- A pause, a stop or a waiting archive ends every lane after its running step.
- Uploads of the trust list wait for each other on the BOINC host, so an older list never replaces a newer one.
- The next hold begins after the groups that ended without a gap.

Every lane is a container of its own on the BOINC host, which publishes up to `--collect-parallel` pages at once. Raise `lanes` one at a time and look at that computer's load and memory. Each container also gets its own access token when a store needs one. If the identity endpoint answers HTTP 429, that group fails and is tried again; lower `lanes` when this happens often.

## Results kept for a gold report

`collect` keeps a finished page unpublished when the computer that read it has no gold report for the job's engine image and scope yet ([gold check](gold-check.md)). The tick never collects such a page again. The worker does, as soon as the computer is trusted:

- When a journal says that its result waits for a gold report, the worker reads the hand-off store's copy of the trust list (`gold/trust.json`). It takes the page again when the list has that computer for that image and scope, and neither the scope nor the computer is held.
- The `collect` step checks the result against the list once more, so the worker's choice alone publishes nothing.
- A page kept for another reason stays with the operator: a held scope, a held computer, or a different engine image by now.
- `spool-out` brings the list to the hand-off store with each group. While no page of any plan finishes, the copy there does not change, and a newly trusted computer's pages wait.
- When the list can't be read, the worker logs a warning and collects the other pages.

A page that the held archive has already packed has no journal, so the worker does not see it. `restore-held` brings such pages back ([batch scheduler](batch-scheduler.md#archive-held-pages-835)).

## Settings

In `/etc/usnm/boinc-controller.json`, for the plan:

```json
{
  "plan": "<the main plan's name>",
  "app": "usnm_ocr",
  "low_unsent": 3000,
  "collect": {
    "live": false,
    "controller_config": "/etc/usnm/boinc-priority-controller.json",
    "flags": "/etc/usnm/boinc-priority-controller.flags",
    "state_dir": "/var/lib/usnm-priority-controller"
  }
}
```

| Setting             | Default | Meaning                                                       |
| ------------------- | ------- | ------------------------------------------------------------- |
| `live`              | `false` | Collect the plan. Otherwise the worker leaves it alone.       |
| `controller_config` |         | The configuration that the plan's tick reads.                 |
| `flags`             |         | The plan's flags file.                                        |
| `state_dir`         |         | The tick's state directory.                                   |
| `hold_groups`       | 10      | Groups of pages before the locks are given back, at most 200. |
| `lanes`             | 1       | Groups worked on at once, at most 4.                          |

`repo`, `tick_lock`, `side_by_side`, `paused` and `archive_lock` have the paths of the installed units as defaults. The tick refuses shortened flag names together with `--collect-worker`, because the worker knows only the full ones. The size of a group and the pages published at once come from the plan's own flags, `--collect-group-jobs` and `--collect-parallel`.

The worker is for container plans fed from the queue. It refuses a plan with `spot_check`, because the spot check draws from the pages the tick collected, and one with `native_hosts`, a cohort or a re-read list. The tick refuses `--collect-worker` for the same plans. The worker also refuses a flag that it does not know.

The plan's name can have at most 55 characters, because the worker adds `-collect` to it for its lock, and at most 53 with more than one lane. A raised journal cap must be in the plan's flags as `--max-journals`: the worker does not see the tick's `USNM_MAX_JOURNALS`, and the tick refuses `--collect-worker` with only that.

The worker reads its configuration once, when it starts. After every change to it, run `systemctl restart usnm-controller-collect.service`, which waits for the running step.

## Taking a plan over

The ticks must run side by side already.

1. Install the new binary, move the checkout, and run `install.sh`. It places `usnm-controller-collect.service` and does not enable it. The binary comes first: an older one refuses the settings of this page, and its refill worker refuses the new flag.
2. Add the `collect` settings with `live` set to `true`.
3. Add `--collect-worker` to the plan's flags file. From its next tick on, the tick collects nothing for the plan. Wait for that tick to end well.
4. Run `systemctl enable --now usnm-controller-collect.service`, or restart the service if it already collects another plan. Look at its journal for `collected`.

Nobody collects between steps 3 and 4, so keep that time short.

## Handing it back

1. Set the plan's `live` to `false`.
2. Run `systemctl restart usnm-controller-collect.service` if the worker still has another plan. For the last one, run `systemctl disable --now usnm-controller-collect.service`. Both wait for the running step.
3. Remove `--collect-worker` from the plan's flags file. The next tick collects again.

Nothing needs to be settled, since the journals hold everything.

## Pausing for maintenance

`pause-timers.sh` stops the timers and waits for running archives and ticks. The worker begins no other group while its pause file is there, but `pause-timers.sh` does not wait for the group that is already running. For maintenance that needs the hand-off store or the BOINC host quiet:

1. After the pause, run `systemctl stop usnm-controller-collect.service`. It returns when the running step has ended, which can take up to an hour.
2. After the resume, run `systemctl start usnm-controller-collect.service`.

## What stays with the tick

- Dead-lettering a page whose BOINC workunit failed for good. The worker's collect step marks the journal `failed`, and the next tick sends the page to the dead-letter queue (`--dead-letter-failed`).
- Claims, native pages, gold units, reports and the archive.
- Counting the waiting results. They still hold the refill back as `--backlog-refill-under` says, so a worker that is stopped or behind does not let the queue grow without limit. A queue below `--refill-first-under` is refilled all the same.

The tick's `boinc_batch_collected` event does not come from the worker. The next tick counts the newly published pages.

## Failures

A failed step is logged with the end of its error output, and its pages are tried again. The next group goes on. Each hold begins after the last page tried, so pages that fail every time do not keep others waiting.

- A group that contains a workunit that failed for good is counted as `failed` too. That is normal: its other pages are published, and the tick settles that one.
- After a hold in which every group failed, or in which one failed and nothing else waits, the worker leaves that plan alone for five minutes. Its other plans go on.
- If the worker is killed, its running step goes on to its end and keeps the tick lock.

## Measuring it

Compare a day before with a day after:

- how long finished pages wait, from the plan's `collection_backlog`,
- the unsent work, and how long a refill takes while the worker collects,
- the `secs`, `tried`, `failed` and `left` of the worker's `collected` lines.

The worker takes the collecting out of the tick. It does not make a group faster, but `lanes` lets several run at once.
