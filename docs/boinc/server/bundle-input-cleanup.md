# Bundle input cleanup

An OCR bundle workunit (`usnm_ocrb_<id>`) has two files in the project's `download/`
hierarchy: `<id>_ocr_bundle_json`, its manifest, and `<id>_pages`, a copy of its 2 to 32
scans joined end to end. BOINC never deletes either one, because `file_deleter` runs with
`--preserve_wu_files` ([Scans are never deleted](server-and-apps.md#scans-are-never-deleted)).
That flag stays as it is.

`boinc/scripts/onprem/handoff-retention/bundle_input_cleanup.py` finds the `<id>_pages`
files that nothing needs any more. With `--apply` and a reviewed plan it deletes them. It
deletes nothing else: not the manifest, a single scan (`<id>_page`), another app's input, or
a kept original. No timer runs it, and `install.sh` does not install it.

## When a bundle can go

All of these must hold. If one does not, or cannot be read, the file stays and the summary
counts it under the reason.

1. **It is a bundle input.** The name is 64 hex digits and `_pages`, the file is a regular
   file with one link, it is in the directory BOINC's hash gives the name, and it is at
   least `--min-age-days` old (default 7). The manifest names this bundle, its id is the
   digest of the member job ids, and its scans fill the file with no gap.
2. **The workunit is finished.** There is one row of that name. It is assimilated, it has a
   canonical result or an error mask, input deletion is marked done, and no transition is
   scheduled. Every result is over and its report deadline has passed. The last result came
   in at least `--min-finished-days` ago (default 7). For a result that never came back, its
   deadline counts instead, and a result that was never sent does not count. If no time is
   recorded, the file stays.
3. **No other workunit names the file** in its `xml_doc`.
4. **Every page is settled.** Each member's dispatch record is `published` or `failed` and
   not held. No live bridge journal has the page at a stage before `submitted`, or names a later
   dispatch than that record. A page that was put back and is on its way through another workunit keeps
   the bundle until that work ends.
5. **Every scan has a kept original on another storage pool.** The tool reads each scan's
   slice of the bundle and the kept file, and both must have the manifest's size and sha256.
   A kept file that is a link counts only when it leads to a file inside a `--kept-root` and
   outside the download tree, the hand-off root, the dispatch records and the archives.

The archive's database step deletes finished rows after it exports them. When the database
has no row, the tool reads that export instead, and only accepts a row that the step's
record lists as deleted and whose export files still have their recorded digests. A bundle
with no row in either place stays, because nothing shows how its workunit ended. When the
step exported a row more than once, every export must pass.

The manifest gives each scan's offset and length, so a bundle that mixes JPEG and JP2 scans
is read correctly. The tool never looks for image signatures.

### Why the confirmation list is not enough

`scan_confirm.py` writes `confirmed-sha256.txt`. A digest on that list means that a kept
file is there with the size the index gives and that its sidecar names the digest. The scan
itself is not read, so the list does not show that the kept bytes are intact, or which pool
they are on. This tool does not use the list. It reads the kept file, once for the plan and
again just before the unlink.

### Storage pools

For a ZFS mount the pool is read from the mount table, by the device of the file that was
hashed. Other mounts, NFS for example, do not say which pool they are on, so name them with
`--download-pool NAME` and `--kept-pool DIR=NAME`. The tool cannot check a name given for a
mount that is not ZFS: the operator answers for it. A kept copy on an unnamed mount, or on
the same pool as the bundle's file, does not count.

## What reads the files

Each reader of `download/` or of bundle inputs, and whether it needs `<id>_pages` after the
workunit has finished:

| Reader                                                                           | Reads `<id>_pages` afterwards?                                                                                                                                 |
| -------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Volunteers' clients, through the web server                                      | No, once every result is over and past its deadline (condition 2). A client that asks later gets a 404 for a result the server no longer accepts.              |
| Transitioner, validator, assimilator, scheduler                                  | No. They use the database and `upload/`. A new result for the workunit would need the file, so a scheduled transition or an unfinished result keeps it.        |
| Bundle submission (`bundle/submit.rs`)                                           | It packs the file from the job's own page copy, and `create_work` reads it once. A member before `submitted` keeps it (condition 4).                           |
| Bundle collection, split and requeue (`bundle/spool.rs`, `handoff.rs`)           | No. They read the hand-off copy of the manifest and the result spool. A requeued page is sent again from the job's page copy, in a new bundle with another id. |
| Exact-identity, slow-class and crash retries (`controller_retry.rs`, `retry.rs`) | No. They retry single pages, and read the job's page copy, the dispatch copy or the kept store (`kept.rs`).                                                    |
| Native spot-check replay (`host_trust/spot.rs`)                                  | No. It reads the job's page copy or the kept store, and writes its own input.                                                                                  |
| Held archive and batch archive (`held-archive.sh`, `archive_history.py`)         | No. They move journals, spools and rows. They do remove the rows condition 2 needs, so the tool reads their export.                                            |
| `handoff_retention.py`                                                           | No. `prune-bundles` and `prune-job-pages` work on the hand-off copies.                                                                                         |
| `quality_retention.py`                                                           | No. It handles only `_page_jpg` files.                                                                                                                         |
| Provenance export (`provenance-export.py`)                                       | It reads `<id>_ocr_bundle_json` in `download/`, and not `<id>_pages`. This is why the tool keeps the manifest.                                                 |
| Submission of other apps, acceptance fixtures, model and app-version files       | No. They use other names.                                                                                                                                      |
| Off-site copy (`r2-relay-job.sh`)                                                | It copies the whole of `download/`. A bundle deleted before a copy never reaches the destination, and one already there stays. No step reads it back.          |
| Storage snapshots                                                                | They are set up outside this repository. A snapshot that holds a deleted file also holds its space until the snapshot expires.                                 |

After `prune-bundles`, `prune-job-pages` and this tool have all run, the kept original is the
only copy of a scan that these steps know of. A retry or a replay then depends on the kept
store (`USNM_KEPT_SCANS`), and the bundle is no longer there as a spare if that store is lost.

## Dry run

The tool needs `handoff_retention.py` beside it, Python 3 and a `mysql` client. Run it as a
user that can read `download/`, the hand-off root's journals, the dispatch records, the
archive and the kept store. All of them can be read-only mounts. The database account needs
only `SELECT`, and its host, user, password and TLS settings go in a client option file with
mode 0600. A replica will do for a dry run.

Start with a sample:

```sh
python3 -I bundle_input_cleanup.py --download <project>/download \
  --root <hand-off root> --dispatch-jobs <dispatch root>/jobs \
  --archive <archive directory> --kept-root <kept store> \
  --mysql-defaults-file <option file> --database <project database> \
  --sample 50 --plan-out <new plan file>
```

Repeat `--archive` and `--kept-root` for each directory. The run prints one JSON line:

- `bundles` and `bytes`: what every condition allows.
- `kept`: bundles and bytes for each reason a file stays.
- `examined`, `checked` and `read_bytes`: how many bundles were looked at, how many had
  their scans read, and how much was read.
- `stopped`: `bound reached`, `kept store did not answer` (exit status 1) or `null`.
- `plan_sha256`: the digest of the plan, when `--plan-out` is given.

To go through the whole tree, use `--cursor FILE` in place of `--sample`. Each run looks at up
to `--max-examined` bundles (default 5000), reads up to `--max-checks` of them (default 100)
and writes where it ended. Run the same command, with a new plan file, until `complete` is
true. `--no-hash` stops before condition 5. It is much cheaper and counts the bundles that
pass the other conditions, but it proves nothing about the originals and writes no plan.

Reads are held to `--max-read-mib-per-sec` (default 20), which counts the bundle, the kept
copies and the archive's row exports. Each scan is read twice in all, so a plan for 100 GB of
bundles reads about 200 GB, and applying it reads that again. Every run also makes one pass
over the `workunit` table for condition 3 and lists the archived dispatch records.

## Delete

Read the plan first. It has one header line and one line for each bundle. Then give the same
paths with the plan and its digest:

```sh
python3 -I bundle_input_cleanup.py <the same paths and database options> \
  --apply --plan <plan file> --plan-sha256 <digest> \
  --journal <journal file> --commit <commit>
```

This also needs write access to the directories under `download/`, and the primary database:
the tool tests on every query that the server is not read-only, because a replica can be
behind. One run deletes
at most `--max-bundles` (default 25) and `--max-bytes` (default 10 GB). Run it again with the
same plan to go on. It refuses a plan whose digest differs, a plan for another tree, and a
plan older than `--max-plan-age-hours` (default 72).

For each bundle it checks every condition again, reads every scan again, and then repeats
conditions 1 to 4 right before the unlink. That last check goes through the whole `workunit`
table again, so a run makes one pass over it for each bundle it is about to delete. The file must have the inode, size and times the
plan gives. Directories are opened without following links. The journal gets a line before
and a line after each unlink, both written to disk before the run goes on. The run stops with
exit status 1 if an unlink fails or the kept store stops answering, and a watchdog kills a run
that makes no progress for `--stall-secs` (default 300).

A workunit that another process creates between the last check and the unlink is not seen. No
step in this repository creates a workunit that names an existing bundle's file. Stop any
manual resubmission before you use `--apply`.
