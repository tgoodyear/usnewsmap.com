# Tasks sent to computers that cannot start our program

**Status:** measured. The rule it led to is in [batch-scheduler.md](../boinc/server/batch-scheduler.md#a-computer-that-cannot-start-an-app-version-2891) and has to be switched on · **Date:** 1 January 2027, 04:00 UTC · **Measured on:** recent results in the BOINC project database, not the whole history · **Code:** `crates/usnm-boinc/src/start_failures.rs`

## The question

Some Windows computers refuse to start our programs, or have lost the program file ([#2891](https://github.com/tgoodyear/usnewsmap.com/issues/2891)). How many tasks does such a computer get after its first failure, and does BOINC's own daily quota stop them?

## What we measured

App version 117 is `usnm_qwen` 1.20 `nvidia_vulkan_x08`, 143 is `usnm_qwen` 1.22 `nvidia_vulkan_8b` and 131 is `usnm_quality` 1.05. The quota starts at 50,000.

| Host | App version | Cause   | Start failures | Sent after the first failure was reported | Quota left |
| ---: | ----------: | ------- | -------------: | ----------------------------------------: | ---------: |
|  266 |         117 | blocked |             66 |                                        54 |     49,934 |
|  266 |         131 | blocked |              9 |                                         8 |     49,991 |
|  198 |         117 | blocked |             30 |                                        54 |     49,946 |
|  198 |         131 | blocked |              3 |                                         2 |     49,997 |
|  204 |         131 | blocked |              1 |                                         0 |     49,999 |
|  156 |         143 | missing |              6 |                                         0 |     49,994 |
|  243 |         117 | missing |              6 |                                         0 |     49,994 |
|  253 |         117 | missing |              6 |                                         0 |     49,994 |
|  270 |         117 | missing |              6 |                                         0 |     49,994 |
|  104 |         143 | missing |              1 |                                         0 |     49,995 |

- Host 266 got 62 tasks it could not start within about 7 hours of its first failure, 6 at a time and about every 30 minutes for `usnm_qwen`.
- Of the 54 later tasks on host 198, 24 were blocked, 24 started and ended `no_gpu`, and 6 were still out. That app version doesn't say how the GPU listing ended, so those 24 can't be told from a missing GPU.
- On the four hosts with six missing-file failures, all six tasks were sent before the first failure was reported and came back in the same second. They got no more afterwards, and we don't know why.
- Hosts 156, 243, 253 and 270 finished `usnm_quality` tasks normally, so the limit has to be per app version and not per computer.

## What decides

BOINC keeps `max_jobs_per_day` for each pair of computer and app version. A failure takes off 1 and a success doubles it, up to the quota. From 50,000 the failures never reach a number that matters. Lowering the quota for everyone would limit healthy computers and still leave a blocked one with many tasks.

The number 1 is special in BOINC's scheduler: it isn't multiplied by the number of CPUs or GPUs, so it means one task a day. BOINC's own validator library uses it when a failure is expected to last on that computer. Setting it after three start failures in a row therefore needs no new table and no change to the scheduler.

With three failures as the limit, host 266 would have had at most 12 `usnm_qwen` tasks instead of 66 if the step had run before its next request, and then one a day. On the day of the measurement the rule matches seven pairs: all of the table except host 104, host 204 and version 117 on host 198.

## What we don't know

- Whether Smart App Control or an organization's policy blocked the programs. The error number is the same.
- What removed the missing files.
- Whether one of these computers will start a later version. The daily trial task shows it.
