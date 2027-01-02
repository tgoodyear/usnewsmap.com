# Why BOINC paused our tasks for CPU time they had used themselves

**Status:** fixed in the Linux wrapper's source, not yet in a released app version · **Date:** January 2027 · **Measured on:** the wrapper of `usnm_ocr` 1.16 and the same wrapper with this change, with Podman 3.4.4 (Ubuntu 22.04) and 4.9.3 (Ubuntu 24.04), and five days of results in the BOINC project database · **Code:** `boinc/scripts/patch-wrapper-usage.py`, `boinc/scripts/check_wrapper_suspend.py`, [what the wrapper reports](../boinc/apps/images.md#what-the-wrapper-reports-to-the-client) · **Issues:** follow-up to #2796

## The question

Host 220, a test computer of the project, reported about 45 seconds of CPU time for a task that computed for half an hour. Other computers reported 1,327 to 1,796 seconds for the same work. Is that only a wrong number, or does it cost volunteers computing time?

## What we did

`docker_wrapper` asks `podman stats` for the container's CPU use and memory, and passes them to the BOINC client. In the packaged Linux BOINC service there is no systemd user session, so Podman gives the container no cgroup of its own. It then reads the cgroup of the whole service: all tasks together, since the client started.

What comes out depends on the Podman version:

- **3.4.4** divides that total by the time since 1970. A container that kept one CPU busy showed 1 to 6%.
- **4.9.3** divides it by the age of the container. A new task on a client that has run for days shows far more than all CPUs. The wrapper takes that for an error and makes up one busy CPU and 100 MB. When the figure has fallen far enough, it believes it.
- Both drop the exponent of a very small or very large percentage, so 1.8e-06 is read as 1.8%.

The client acts on these figures. CPU time that no task reports is taken for other programs' use, and above the volunteer's limit the client suspends computing. So our own work made BOINC pause our work. Every task also seemed to use the memory of all tasks together, and the client held one back because it wouldn't fit.

On Linux the wrapper now adds up the CPU time and memory of the container's own processes in `/proc`. Our first version reported every 10 seconds, as before. The client looks every 10 seconds too, and a report that came just after a look showed up as other programs' use: on four CPUs, 25% for one task, which is the client's default limit. So the wrapper now reports every second.

## What we measured

On host 220, with the real BOINC client, four CPUs and OCR test tasks:

| What                                  | Before                    | After                                | How                                                   |
| ------------------------------------- | ------------------------- | ------------------------------------ | ----------------------------------------------------- |
| Tasks running                         | 4                         | 3                                    | `boinccmd --get_tasks`                                |
| Time measured                         | 13 minutes                | 38 minutes                           | the client's log                                      |
| The client's limit for other programs | 50%                       | 25% (the default)                    | `global_prefs_override.xml`                           |
| Suspended with "CPU is busy"          | 25 times, 63% of the time | never                                | `Suspending computation` and `Resuming` in the log    |
| Highest use by "other programs"       | 90.6%                     | 7.6%, on average 0.5%                | `non-BOINC CPU usage` in the log                      |
| Tasks held back for memory            | yes                       | no                                   | `exceeds RAM left` in the log                         |
| Memory reported for a task            | 1.6 to 1.88 GB            | 0.21 GB                              | `boinccmd --get_tasks`                                |
| CPU time of the wrapper itself        | not measured              | 1 second in 274                      | `ps -eo etimes,time,args`                             |
| CPU time reported for a finished task | about 45 s in 30 minutes  | 3,349 to 3,392 s in 3,526 to 3,719 s | `cpu_time` and `elapsed_time` in the project database |

The log lines need `<mem_usage_debug>1</mem_usage_debug>` in `cc_config.xml`:

```sh
journalctl -u boinc-client -o cat --since "15 min ago" |
  grep -E "Suspending computation|Resuming|non-BOINC CPU usage|exceeds RAM left"
```

The two runs differ in the number of tasks and in the limit. The lower limit makes the second run the harder one.

On Ubuntu 24.04 the scenario `usage` compares the reported CPU time with what the container's shell counted, while another process of the same user is busy:

```sh
python3 -I boinc/scripts/check_wrapper_suspend.py --expect frozen --runtime crun \
  --wrapper ./docker_wrapper --work ./work --only usage
```

**How many volunteers.** In the five days to 2 January, 7,270 `usnm_ocr` results from 8 volunteers' Linux computers reported CPU time below a tenth of their run time. That is 24% of the 29,937 results over 300 seconds from 33 such computers:

```sql
select sum(r.cpu_time < 0.1 * r.elapsed_time) low, count(*) n,
  count(distinct if(r.cpu_time < 0.1 * r.elapsed_time, r.hostid, null)) low_hosts, count(distinct r.hostid) hosts
from result r join host h on h.id = r.hostid
where r.appid = 1 and r.outcome = 1 and r.elapsed_time > 300 and h.userid <> 2 and h.os_name like 'Linux%'
  and r.received_time between unix_timestamp('2026-12-28 05:00:00') and unix_timestamp('2027-01-02 05:00:00');
```

User 2 owns the project's own computers. One volunteer's Mac reported low CPU times too. That has another cause, which we haven't found yet.

On three computers that we followed from 23 December to 2 January, the missing CPU time per task grew with the time the client had been running, as the cause above predicts. We can't see from the results how often a volunteer's client paused. That depends on the computer's limit and on the number of its CPUs.

## What is left

- New versions of the apps that run in a container have to carry this wrapper. The release check refuses a Linux wrapper without it.
- On Windows and on a Mac the containers run in a virtual machine, and BOINC's client counts their CPU time itself. Nothing changes there.
