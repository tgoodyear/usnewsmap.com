# The collect worker

`usnm-controller collect` publishes the finished pages of a container plan beside the plan's tick. It is the Collect worker of [the controller's design](controller-workers-design.md#the-workers), and is off until a plan is handed to it.

A plan's tick does everything in turn: refill, collect, archive, reports. While it does one of the others, finished pages wait. When many wait, the tick collects for as long as its budget allows, and everything else waits. On the main plan, collecting took about 22% of the 24 hours to 26 December 2026, in 29 phases for 31,905 pages. One of them stopped at its budget of 1,800 seconds with about 12,800 finished pages still waiting.

## How it works

The worker looks for finished pages every 30 seconds (`--poll-secs`), and goes on without a pause while more are waiting. It works in _holds_:

1. It takes the tick lock (shared) and its own lock record on the BOINC host, `<plan>-collect`.
2. It reads the inventory, the journals and the tick's state, and lists the plan's pages that have a result and no published journal. Pages kept back by a held scope, passed over by the plan or already archived are left out, as in the tick.
3. For one group of up to 100 pages after another, it brings the results to the hand-off store and publishes them, with the tick's own two steps (`spool-out` and `collect`).
4. After `hold_groups` groups, or 20 minutes, it begins no other group and gives the locks back.

- **Beside the tick.** The tick has a lock record of its own, so it can refill while the worker collects. The hand-off steps still take turns, because they use one lock on the BOINC host. A refill therefore waits for the running group, not for the whole phase.
- **The archive.** A dispatch archive takes the tick lock alone, so it never runs beside the worker. The worker looks for the pause file between groups, and gives the locks back when it finds it.
- **No state, no database.** The journals say what is published. A hold that was cut off leaves the rest of its pages as they were, and the next hold finds them. The worker reads the tick's state file and never writes it.
- **Whose turn it is.** The tick notes in its state that it leaves the results to the worker. Without that note the worker does nothing, so the two do not both collect.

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

| Setting             | Default | Meaning                                                      |
| ------------------- | ------- | ------------------------------------------------------------ |
| `live`              | `false` | Collect the plan. Otherwise the worker leaves it alone.      |
| `controller_config` |         | The configuration that the plan's tick reads.                |
| `flags`             |         | The plan's flags file.                                       |
| `state_dir`         |         | The tick's state directory.                                  |
| `hold_groups`       | 10      | Groups of pages before the locks are given back, at most 50. |

`repo`, `tick_lock`, `side_by_side` and `paused` have the paths of the installed units as defaults. The size of a group and the pages published at once come from the plan's own flags, `--collect-group-jobs` and `--collect-parallel`.

The worker is for container plans fed from the queue. It refuses a plan with `spot_check`, because the spot check draws from the pages the tick collected. It also refuses a flag that it does not know.

## Taking a plan over

The ticks must run side by side already.

1. Install the new binary, move the checkout, and run `install.sh`. It places `usnm-controller-collect.service` and does not enable it. The binary comes first: an older one refuses the settings of this page, and its refill worker refuses the new flag.
2. Add the `collect` settings with `live` set to `true`.
3. Add `--collect-worker` to the plan's flags file. From its next tick on, the tick collects nothing for the plan. Wait for that tick to end well.
4. Run `systemctl enable --now usnm-controller-collect.service`, and look at its journal for `collected`.

Nobody collects between steps 3 and 4, so keep that time short.

## Handing it back

1. `systemctl disable --now usnm-controller-collect.service`. It ends after its running step.
2. Remove `--collect-worker` from the plan's flags file. The next tick collects again.
3. Set `live` to `false`.

Nothing needs to be settled, since the journals hold everything.

## What stays with the tick

- Dead-lettering a page whose BOINC workunit failed for good. The worker's collect step marks the journal `failed`, and the next tick sends the page to the dead-letter queue (`--dead-letter-failed`).
- Claims, held scopes, native pages, gold units, reports and the archive.
- Counting the waiting results. They still hold the refill back as `--backlog-refill-under` says, so a worker that is stopped or behind does not let the queue grow without limit.

The tick's `boinc_batch_collected` event does not come from the worker. The next tick counts the newly published pages.

## Failures

A failed step is logged with the end of its error output, and its pages are tried again. The next group goes on. Each hold begins after the last page tried, so pages that fail every time do not keep others waiting.

- A group that contains a workunit that failed for good is counted as `failed` too. That is normal: its other pages are published, and the tick settles that one.
- After a hold in which every group failed, or in which one failed and nothing else waits, the worker waits five minutes.
- If the worker is killed, its running step goes on to its end and keeps the tick lock.

## Measuring it

Compare a day before with a day after:

- how long finished pages wait, from the plan's `collection_backlog`,
- the unsent work, and how long a refill waits for the hand-off lock,
- the `secs`, `tried`, `failed` and `left` of the worker's `collected` lines.

The worker takes the collecting out of the tick. It does not make a group faster.
