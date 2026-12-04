# The fetch queue's state in PostgreSQL

The fetcher for outside content (#1413, `usnm_ocr_worker::fetcher`) can keep
its jobs, request budgets and daily byte counts in PostgreSQL instead of files
beside one run. Every fetcher that leaves by one egress address then shares
one budget per host policy, wherever it runs, and a file is asked for once.

## Schema and roles

`setup.sql` creates the `usnm_fetch` schema and three roles. Run it as the
database owner in the database the fetch service uses. It's safe to run again.

```sh
psql -v ON_ERROR_STOP=1 -d <database> -f setup.sql
```

| Role             | May                                                                           |
| ---------------- | ----------------------------------------------------------------------------- |
| `fetch_service`  | Claim and settle jobs; keep budgets, byte counts, held-back files, run status |
| `fetch_producer` | Add jobs, read their state, put an exhausted job back with `requeue`          |
| `dash_reader`    | Read everything                                                               |

Each role logs in only with a client certificate whose CN is the role, as the
[queue database's](../queue/README.md) roles do, and none has a password.
`test_roles.sql` checks each role's privileges; the queue fixture
(`../queue/ci-fixture.sh`) applies both files in CI.

## Tables

| Table               | Holds                                                                         |
| ------------------- | ----------------------------------------------------------------------------- |
| `jobs`              | One row per wanted file: sources, size, SHA-256, destination, priority, state |
| `budgets`           | Per egress address and host policy: the pacer's next slot, hold and slow-down |
| `budget_stamps`     | When each user of a budget last sent                                          |
| `daily_bytes`       | Bytes taken under a host policy by UTC day, for its `daily_byte_budget`       |
| `checksum_failures` | Downloads whose size or SHA-256 was wrong, until an operator clears them      |
| `held_back`         | Files a preferred source can't be used for                                    |
| `runs`              | Each queue's latest run status                                                |

A job is `queued`, `claimed`, `done` or `exhausted`. A claim is a lease: it
lasts until its `claim_expires`, which its fetcher moves on by its own lease
each time it renews, so the lease of a fetcher that asks later doesn't decide
when another's claim ends. A claim whose fetcher died is taken by the next one
once it has expired, and the renewal tells a fetcher which of its claims it no
longer has. Each claim of a job has the next `claim_no`, and a pass renews and
settles only the claims whose numbers it was given, so a fetcher started again
under an earlier one's name can't be taken for it. A pass renews every third of
its lease (`PgJobs::keep_claims`), trying again sooner after a failure, and
stops its transfers when another fetcher has taken one of its claims, or when
its claims were last confirmed two thirds of a lease ago, which is before any
of them can run out. It waits for a renewal no longer than that, and a stop
from outside ends the wait at once. A failed try puts the job back with a wait;
after `max_attempts` tries it is `exhausted` and stays so until a producer
queues it again. A run that stops at its limit of verification failures settles
the failed job the same way first.

A producer names each job's destination, so the two roles are kept apart in
three places:

- `fetch_producer` may insert only the columns a job asks with (queue, name,
  size, SHA-256, destination, sources, priority, who asked, batch, tries). It
  can't write a job's state, claim or result, and can't update or delete a row.
- Its one change to a job is `usnm_fetch.requeue(queue, name)`, which puts an
  `exhausted` job back with its tries to spend again and touches no other job.
- A destination is an absolute path with no `.`, `..`, doubled `/` or closing
  `/` in it, so a file has one text and the queue's one job per destination
  holds. A fetcher writes only under the destination roots it was started with
  (`QueueOptions::dest_roots`), and checks that again with the links in the
  destination's directory followed, when it claims the job. A job for anywhere
  else is left `exhausted` with the reason, unfetched. A fetcher with no roots
  fetches nothing. A directory replaced by a link after the claim is not
  caught: the roots have to be directories only the fetcher writes.

A budget row is the state the pacer's file held, as JSON, changed only where
its `version` is the one the change was computed from. A state that can't be
read counts as slowed until an operator resets it, as with the file.

## Tests

`cargo test -p usnm-ocr-worker pg_fetch` runs the live tests when
`USNM_TEST_FETCH_DB` and `USNM_TEST_FETCH_PRODUCER` hold locations for
`fetch_service` and `fetch_producer`
(`postgres://host:port/db?user=<role>&sslcert=..&sslkey=..&sslrootcert=..`),
and skips them otherwise. Downloads in them come from a stand-in server in the
test process; nothing outside is fetched.
