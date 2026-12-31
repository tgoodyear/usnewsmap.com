# The fetch queue's state in PostgreSQL

The fetcher for outside content (#1413, `usnm_ocr_worker::fetcher`) can keep
its jobs, request budgets and daily byte counts in PostgreSQL instead of files
beside one run. Every fetcher that leaves by one egress address then shares
one budget per host policy, wherever it runs, and a file is asked for once.

## Schema and roles

`setup.sql` creates the `usnm_fetch` schema and four roles. Run it as the
database owner in the database the fetch service uses. It's safe to run again.

```sh
psql -v ON_ERROR_STOP=1 -d <database> -f setup.sql
```

| Role              | May                                                                                                  |
| ----------------- | ---------------------------------------------------------------------------------------------------- |
| `fetch_service`   | Claim and settle jobs; keep budgets, byte counts, held-back files, run status                        |
| `fetch_producer`  | Add jobs, read their state, put an exhausted job back with `requeue`                                 |
| `dash_reader`     | Read everything                                                                                      |
| `fetch_publisher` | Read `scans` and nothing else, for `usnm-ocr-worker publish-fetched --scans-db` and `check-scans-db` |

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

## The `fetch` command

`usnm-ocr-worker fetch` works on a queue here. No other command reads or
writes it yet: `bulk-ocr`, `ghn-fetch` and the rest keep their state in files,
and `prefetch` can write a file of jobs for `add` (below). Every
subcommand takes `--db` (`USNM_FETCH_DB`, a location as under [Tests](#tests))
and `--queue` (`USNM_FETCH_QUEUE`).

```sh
# Add what a file lists; jobs the queue already has are left as they are.
usnm-ocr-worker fetch add --urls-file jobs.txt --dest-dir /data/in \
  --max-bytes 5000000000 --requested-by <who> --batch <name>

# One pass: claim jobs in priority order until the queue is empty or a limit ends it.
usnm-ocr-worker fetch run --egress <name> --owner <name> \
  --part-dir /data/in/.part --out /data/in --dest-root /data/in

usnm-ocr-worker fetch status
usnm-ocr-worker fetch alerts
```

`add` reads one job a line and needs the `fetch_producer` role. A line is a
URL, or a JSON object:

```text
# The file's name is the URL's last segment; it may be up to --max-bytes.
https://example.org/files/one.tar.bz2
{"sources": ["https://mirror.example.org/two.tar", "https://example.org/two.tar"], "size": 1048576, "sha256": "<64 hex digits>", "priority": 5}
```

`sources` are URLs for the same bytes, in preference order. `name`, `size`,
`sha256`, `dest` and `priority` are optional: a job with no `dest` goes to
`--dest-dir/<name>`, and one with no `size` and no `sha256` is capped at
`--max-bytes`. `--dry-run` prints the jobs without touching the database.
`add` asks no outside host anything.

`usnm-ocr-worker prefetch --queue-stage-dir <dir> --queue-jobs-file <file>`
writes such lines for page scans only LoC has, with `dest` under `<dir>`, and
takes each staged file on a later run
([design](../../../docs/design/12-onprem-ocr-pipeline.md), "Scans through the
queue"). Give the file to `add`, and make `<dir>` one of `run`'s
`--dest-root`s. Both options are off by default.

`run` needs the `fetch_service` role. It asks a host only through its policy
(the built-in ones, or `--policies <dir>` / `USNM_FETCH_POLICIES`), so a URL no
policy covers is refused, and each policy's rate and `daily_byte_budget` are
what its file says. `--egress` names the address requests leave from: fetchers
that share an address share its budgets by using one name. `--owner` names this
fetcher for its claims, and two running fetchers must not share one.
`--dest-root` (give it once for each directory, or set `USNM_FETCH_DEST_ROOTS`
to a comma-separated list) is required: a job whose destination is under none
of them is left `exhausted` and is not fetched. A root and `--part-dir` must be
absolute paths: `run` refuses a relative one before it claims anything. `run`
creates `--part-dir` and `--out` when they are missing, and keeps each queue's
partial downloads in a directory of their own under `--part-dir`
(`queue-<name>`), so queues can share it. `--part-dir` may be under a root, as
above, but no job may write in it: one whose destination is there is left
`exhausted` like one outside every root. When a job is claimed, `run` creates
the directory its destination is in if it is missing; a job whose directory
can't be created is left `exhausted` with the reason in `last_error`.
Every `fetch` command prints one JSON value on stdout and writes its log to
stderr. A pass renews the claims it made itself while it
works, and a fetcher started again under the same name does not renew an
earlier pass's claims. When a claim has gone to another fetcher, or the claims
could not be renewed before the lease would run out, the pass stops its
transfers and `run` exits with an error that names the reason. `--workers`, `--max-hours`, `--min-free-gb`,
`--limit`, `--max-checksum-failures`, `--lease-mins` (15) and `--retry-mins`
(60) set its limits. It prints the same status JSON the file-based runs write,
and keeps it in `runs`.

`status` prints jobs by state and by batch, the bytes left and fetched, how
many jobs a pass could claim now, and the latest pass. `alerts` prints a JSON
array and exits 2 when it isn't empty (1 if the check itself failed), so a
timer or a monitor can run it. Both only read, so `dash_reader` is enough.

| Alert               | When                                                                                                                        |
| ------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| `slowed`            | A budget is at its slow rate after a host pushed back (every egress, or only `--egress`)                                    |
| `exhausted`         | Jobs used up their tries; the newest five are named with their last error                                                   |
| `checksum_failures` | Downloads with the wrong size or SHA-256 haven't been cleared                                                               |
| `stalled`           | A job has been there for the taking for `--stalled-mins` (360) and no pass has written its status in that time, or ever has |

## The service

The fetcher runs on its own host as `usnm-ocr-worker fetch run`, started by a
systemd timer. There is no separate build: the binary is the one CI builds on
`main` and publishes, with a build attestation, in each `ocr-worker-*` release
([the on-premises OCR runbook](../../../docs/operations/onprem-ocr.md)).

| File                         | Does                                                                 |
| ---------------------------- | -------------------------------------------------------------------- |
| `usnm-fetch@.service`        | One pass over the queue the instance names, as the `usnm-fetch` user |
| `usnm-fetch@.timer`          | Starts a pass every ten minutes; never a second beside a running one |
| `usnm-fetch-alerts@.service` | `fetch alerts` for the queue; the unit fails when there is an alert  |
| `usnm-fetch-alerts@.timer`   | Runs the check every fifteen minutes                                 |
| `install.sh`                 | Installs the binary and the units from a staging directory           |

A pass exits when the queue is empty, so the timer is what keeps the queue
served. A pass that fails is not restarted: the next timer start is the retry,
and the jobs it held can be claimed again when their claims expire. The alert
check sends nothing anywhere. Whatever watches failed units on the host is the
alert, and `journalctl -u 'usnm-fetch-alerts@*'` has the JSON it printed.

To install, on the fetch host as root:

```sh
# 1. Download the release's binary and check its attestation.
gh release download <release> --repo tgoodyear/usnewsmap.com \
  --pattern usnm-ocr-worker --dir stage
gh attestation verify stage/usnm-ocr-worker --repo tgoodyear/usnewsmap.com \
  --signer-workflow tgoodyear/usnewsmap.com/.github/workflows/ci.yml \
  --source-ref refs/heads/main
sha256sum stage/usnm-ocr-worker

# 2. Put the four units beside it, from the commit the release names.
cp usnm-fetch@.service usnm-fetch@.timer usnm-fetch-alerts@.service \
  usnm-fetch-alerts@.timer stage/

# 3. Check, then install. One root, with the part directory inside it.
bash install.sh --dir stage --release <release> --binary-sha256 <digest> \
  --dest-root /data/in --part-dir /data/in/.part --dry-run
bash install.sh --dir stage --release <release> --binary-sha256 <digest> \
  --dest-root /data/in --part-dir /data/in/.part
```

`install.sh` creates the `usnm-fetch` system user, keeps each release in a
directory of its own under `/usr/local/lib/usnm-ocr-worker/` with
`/usr/local/bin/usnm-ocr-worker` linked to the one just installed, and writes
a drop-in that lets a pass write the destination root and nowhere else. A
pass gives a finished download its name by hard link, and systemd mounts each
writable path apart, so the installer takes one root and refuses a part
directory outside it or on another filesystem. Jobs for different places go
in directories under the root. It refuses while a pass is running, refuses a
root the service user can't write or one under `/home`, `/root` or `/run/user`,
which `ProtectHome=yes` hides from the service, and starts and enables nothing. It writes
`/etc/usnm/fetch.env` and `/etc/usnm/fetch-alerts.env` once, with the
directories filled in and the rest as comments, and never overwrites them. The
operator then:

1. Puts the client certificates and keys for `fetch_service` and `dash_reader`
   in `/etc/usnm/fetch/`, readable by the `usnm-fetch` group only.
2. Sets `USNM_FETCH_DB`, `USNM_FETCH_EGRESS` and `USNM_FETCH_OWNER` in
   `fetch.env`, and `USNM_FETCH_DB` in `fetch-alerts.env`. Settings for one
   queue only go in `/etc/usnm/fetch-queue-<queue>.env`.
3. Starts one pass by hand and reads its log:
   `systemctl start usnm-fetch@<queue>.service`, then
   `journalctl -u usnm-fetch@<queue>.service`.
4. Enables the timers:
   `systemctl enable --now usnm-fetch@<queue>.timer usnm-fetch-alerts@<queue>.timer`.

To update or roll back, stop the timer, wait for the pass to end, and run
`install.sh` again with the other release and the same directories. To change
the directories, edit `fetch.env` to match first: the installer refuses when
the file names others.

`python3 -m unittest scripts/onprem/fetch/test_units.py
scripts/onprem/fetch/test_install.py` checks the units against the command's
flags and runs the installer in a private directory with stand-in system
tools.

## Scan inventory and page requests

The same schema records which page scans we hold and which pages we have asked
an outside source for (#2351). A page is asked for once and stored once; a
second copy exists only while a BOINC job uses it.

| Table            | Holds                                                                          |
| ---------------- | ------------------------------------------------------------------------------ |
| `scan_stores`    | The stores scans live in; a path is a store's name and a path under it         |
| `scans`          | One row per page: its one scan (store, path, size, SHA-256, source), or `lost` |
| `scan_copies`    | Every other copy: `boinc_job` (named for its job) or `duplicate` (to compare)  |
| `page_requests`  | One row per page asked of any source; a retry is the same row                  |
| `scan_files`     | Every live file once, scan or copy; kept by triggers, so no file is both       |
| `refetch_grants` | An operator's leave to ask again for a lost page, kept after it is used        |

No role writes these tables directly. `fetch_service` uses four functions:

- `begin_request(doc, batch, source, asker[, lease, max_attempts])` before
  sending anything. It returns `(status, attempt)`: `go` with an attempt id
  when the caller has taken the page's request, or why not: `held`,
  `in_flight`, `fetched`, `lost` or `exhausted`.
- `record_scan(...)` after a verified write. A page with a scan elsewhere is
  refused: the second file is a copy, not a scan.
- `move_scan(doc, store, from, to, size, sha256, old_copy_size, who)` when a scan
  gets another path in its store, as one promoted from `buffer/` to `keep/`
  does. It moves only a scan held at `from` with that size and SHA-256. A
  `duplicate` recorded at `to` with that size and SHA-256 is closed. With
  `old_copy_size`, the file still at `from` is recorded as a `duplicate`. A hard
  link to the same file isn't one.
- `finish_request(doc, attempt, ok[, error])` to settle. Only the latest
  attempt can: one whose lease ran out and was taken over gets `false`.
  Settling `ok` needs the scan recorded first.

`prefetch` calls them when it is given `--inventory-db <location>`
(`USNM_PREFETCH_INVENTORY_DB`, a location for `fetch_service`, off when empty)
and `--inventory-store <name>` (`USNM_PREFETCH_INVENTORY_STORE`, by default
`ocr-scans`), the store whose root is its output directory. One request, under
the source `loc`, covers the bucket, the mirrors and LoC. It can't be used with
the fetch queue options yet. It sets no limit on attempts: a page only LoC has
fails in every no-LoC run. A page the inventory holds in another store isn't
fetched. A scan already in the output directory is recorded if the inventory has
none for its page, and one held at its `buffer/` path is moved to its `keep/`
path once it is there.

`allow_refetch(doc, operator, reason)` is the owner's alone: it grants one more
request for a page recorded as `lost`. The next `begin_request` spends the grant
and starts a new run of attempts; that request's retries run under it until a
scan is recorded, which closes the grant and retires any grant given meanwhile. The grant row keeps who gave it and
why.

The first rows come from an inventory of the stores. `scan_backfill.py` reads a
list of `doc_id`, batch and path plus each file's sidecar, picks one scan per
page (the scan pool's `keep/`, then its `buffer/`, then the other stores) and
writes the rest as `duplicate` copies. A hard link to the page's scan, which
prefetch leaves in `buffer/` when it promotes a scan, is the same file and not a
copy: it is counted as `hard_link` and left out. The script changes nothing on disk.

```sh
scan_backfill.py --list local-scans.tsv --out /tmp/backfill
psql -v ON_ERROR_STOP=1 -v dir=/tmp/backfill -d <database> -f backfill-load.sql
```

The load is safe to run again and keeps any scan already recorded.

`usnm-ocr-worker check-scans-db` tells whether the inventory has fallen behind.
It reads the scan server's index (`USNM_OCR_SCAN_CACHE_URL`), leaves out scans
no longer under `USNM_OCR_SCANS_ROOT`, and counts the pages the inventory can't
list (`USNM_OCR_CHECK_SCANS_DB`, a location for `fetch_publisher`). It prints
one JSON object and exits 2 when more than `--max-behind` (100) are missing, so
a timer's unit fails. It exits 1 if the check itself failed. Run it before
`publish-fetched` is switched to `--scans-db`, and on a timer afterwards: a list
read from an inventory that nobody adds to stops growing without an error.

## Tests

`cargo test -p usnm-ocr-worker pg_fetch` runs the live tests when
`USNM_TEST_FETCH_DB` and `USNM_TEST_FETCH_PRODUCER` hold locations for
`fetch_service` and `fetch_producer`
(`postgres://host:port/db?user=<role>&sslcert=..&sslkey=..&sslrootcert=..`),
and skips them otherwise. The publisher's test also needs
`USNM_TEST_FETCH_PUBLISHER`, a location for `fetch_publisher`. Downloads in them come from a stand-in server in the
test process; nothing outside is fetched.

`test_inventory.sql` checks the inventory's rules (asked once, a retry is the
same request, only the latest attempt settles, one scan per page, a lost page
only under a grant, a file recorded once) and rolls back
what it writes; the queue fixture runs it after `test_roles.sql`.
`python3 -m unittest -v scripts/onprem/fetch/test_scan_backfill.py` checks the
backfill.
