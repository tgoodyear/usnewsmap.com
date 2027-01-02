# A task that waits for a dead container after the BOINC service stops

**Status:** fixed in the wrapper's source, not yet in a released app version · **Date:** January 2027 · **Measured on:** the wrapper of `usnm_ocr` 1.16 and the same wrapper with this change, with Podman 3.4.4 (Ubuntu 22.04) and 4.9.3 (Ubuntu 24.04) · **Code:** `boinc/scripts/patch-wrapper-suspend.py`, `boinc/scripts/check_wrapper_suspend.py`, [stopping work](../boinc/apps/images.md#stopping-work-when-boinc-is-suspended-or-quits) · **Issues:** #2796

## The question

On host 220, a test computer of the project, four tasks stood still after the BOINC service was restarted. BOINC showed them as running and counted their time. Why did nothing run, and can it happen on a volunteer's computer?

## What we did

We looked at the processes on host 220. Podman said that the containers were up, but the process IDs it gave no longer existed, and neither did `conmon`, the monitor that Podman leaves beside each container.

This is what happens in the packaged Linux BOINC service:

1. The service is stopped. The wrapper freezes the container with `SIGSTOP`, so that a later wrapper can carry on, and exits.
2. The container and its monitor are still in the service. After 90 seconds systemd kills them with `SIGKILL`.
3. Nobody is left to record the end, so Podman's state stays "running".
4. The next wrapper finds a running container. `podman kill` fails, because there is no such process. `podman start` does nothing, because the container is already running. The wrapper waits.

The wrappers since `usnm_ocr` 1.14 do this, because they freeze the container: a process that isn't frozen can still end when systemd first asks it to. A restart of the computer shouldn't cause it, because Podman then discards its records of running containers. An update of the BOINC package or `systemctl restart boinc-client` can.

When the kill fails, the wrapper now removes the container with `podman rm --force` and makes a new one from the same image. The work is in the task's slot folder, not in the container, so the worker goes on from its checkpoint.

**A paused container.** Where BOINC runs as a user with a systemd user session, the wrapper pauses the container with `podman pause` instead. If its processes are killed in that state, Podman 4.9.3 can't get rid of it: `rm --force`, `kill`, `stop`, `unpause` and `container cleanup` all fail, with `crun` and with `runc`. The old wrapper tried for about five minutes, and then the task failed. Podman does still rename such a container. So the wrapper checks that the container's process is gone, renames the container to `boinc__dead_<number>__<rest of the name>`, and makes a new one under the old name. If the process is still there, or Podman doesn't answer, the wrapper does what it did before.

The renamed container uses no CPU. BOINC's client removes containers with a BOINC name that belong to no task when it starts (`client/cs_apps.cpp`), so it goes as soon as Podman can remove it. That is after the computer restarts: in a test with Podman 4.9.3, all 12 such containers could then be removed.

The scenario `service_stops` does the same to a container with a real Podman: it kills the monitor and then the container's processes, once after an orderly quit and once without one. The release checks for Linux, Mac and Windows refuse a wrapper without this change.

## What we measured

| What                                                            | Before                | After                                                       | How                                                                                      |
| --------------------------------------------------------------- | --------------------- | ----------------------------------------------------------- | ---------------------------------------------------------------------------------------- |
| The container works after the service was stopped, Podman 4.9.3 | no                    | yes, with `crun` and with `runc`, frozen, killed and paused | `check_wrapper_suspend.py --only service_stops`, see below                               |
| Tasks that went on with the real BOINC client, Podman 3.4.4     | 0 of 4 in ten minutes | 3 of 3 within 35 seconds, and 3 of 3 after a second stop    | `ps -eo pid,ppid,etimes,time,args` on host 220: `conmon` and `tesseract` run and use CPU |

The fourth task on host 220 had ended with an error before the second count, after we had stopped its container by hand.

```sh
python3 -I boinc/scripts/check_wrapper_suspend.py --expect frozen --runtime crun \
  --wrapper ./docker_wrapper --work ./work --only service_stops
```

We don't know how often this has happened to volunteers. In 14 days of reported results, none from 1.14 or later holds the message that the wrapper prints on the way into this state. But a task that stands still reports nothing until it is aborted or passes its time limit, so the reported results can't rule it out.

On a Mac and on Windows the containers run in a virtual machine, and stopping BOINC doesn't kill them. The change is in those wrappers as well, and makes no difference there as long as `podman kill` works. We didn't test this case on either.

## What is left

A new version of each app has to carry the new wrapper. Until then, a restart of the computer should get such a task going again. We didn't test that.
