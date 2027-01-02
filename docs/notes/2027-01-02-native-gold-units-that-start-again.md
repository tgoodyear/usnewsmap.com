# Native gold units that start again at every suspension

2 January 2027. Measured on the BOINC project database, read-only, for version 1.01 of `usnm_gold_native` on Linux.

A gold unit takes minutes. The version returned 80 results from 78 computers, and 8 of those results, from 6 computers, had run for 3 hours to 4 days.

## What we found

The native worker stopped a gold unit when BOINC suspended the task, and started it again from its first crop after the resume. A unit therefore ended only if it ran from start to end without a suspension.

BOINC also suspends tasks to keep to its CPU time limit ("use at most N% of CPU time"). At 99% it suspends every task for one second in every 100. A unit that needs more than about 100 seconds then starts again for ever, until BOINC's own time limit ends it.

| Computer's web setting for CPU time | Results over 3,000 s | Computers among them |
| ----------------------------------- | -------------------- | -------------------- |
| 99%                                 | 5 of 8               | 77, 150, 151         |
| Not set                             | 3 of 8               | 69, 135, 136         |

The other 72 results ended in under 50 minutes. None of them came from a computer with a limit below 100%: 33 had 100% and 39 had no web setting. (The query below prints 60% for five of the 33. That is the value for another location in the same account's settings, and those computers use the default location, which has 100%.) The three long-running computers without a web setting may have a local one, which the database doesn't show. We haven't confirmed it for them.

The 8 long results took about 270 hours in all. Four reached BOINC's time limit (`exit_status` 197), the longest after 371,586 s. Two were aborted (203) and two finished. That limit was 200 times the estimate.

The code came from a worry about time checks: a gold unit reported each crop's time by the clock, and the validator refuses a crop that took longer than the engine's limit. The container worker doesn't start again, but it had the same time check.

## What changed

- A suspended gold unit goes on where it stopped, as pages do.
- Crop times and the limit on a crop leave suspensions out, in both workers, also the one-second ones of a CPU time limit. Each counts as a tenth of a second.
- A gold workunit's `rsc_fpops_bound` is 20 times its estimate, not 200 times.

The test `a_unit_longer_than_the_gap_between_suspensions_ends` suspends a unit of 3 seconds every half second. With the old code the unit hadn't ended after 20 seconds. The test `suspensions_count_neither_for_the_limit_nor_in_the_report` gives a crop 250 seconds of running and suspends it for a second after each, under a limit of 300 seconds. We haven't run the new worker under a real BOINC client yet.

Computers that already have version 1.01 keep the fault until a new native build is released.

## How to measure it again

On the read-only replica of the project database:

```sql
select if(r.elapsed_time>3000,'long','short') k,
  if(u.global_prefs like '%<cpu_usage_limit>%', round(substring_index(substring_index(
    u.global_prefs,'<cpu_usage_limit>',-1),'</cpu_usage_limit>',1)),'unset') lim,
  count(*) results, count(distinct h.id) computers
from result r join host h on h.id=r.hostid join user u on u.id=h.userid
where r.appid=10 and r.app_version_id=105 and r.server_state=5 and r.elapsed_time>0
group by 1,2;

select hostid, round(elapsed_time), outcome, exit_status from result
where appid=10 and app_version_id=105 and elapsed_time>3000 order by 2 desc;
```
