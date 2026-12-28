# Penn State pages as OCR jobs

The scans of the Pennsylvania Newspaper Archive that `usnm-ingest` keeps (#1592) can be read by
the same `usnm_ocr` jobs as LoC's pages. Three things differ:

- The job's scan URL names a JP2 on Penn State's site, which only a worker built from #2708 or
  later accepts. Submission needs that version's number.
- The pages are not in the search pipeline. Export writes no ledger row and needs no published
  title, and `import` holds every result.
- A page's `doc_id` looks like a LoC page's, so the batch name (`psu_...`) is what tells them
  apart. Keep it with every job and result.

The credit for these scans is in `catalog/sources.toml`.

## Stage

`usnm-boinc psu-stage` takes up to 100 pages of one batch, which is what one export takes. It
reads one scan catalog file, picks the highest batch version of each page in it, and checks the
stored scan's size, MD5 and SHA-256 against the catalog. It fetches nothing. It writes the scans
with their sidecars, and a prefetch manifest that gives the pages' language (`--language`,
default `eng`), and prints the four `HANDOFF_` values:

```sh
usnm-boinc psu-stage --catalog <scan store>/catalog/<psu_batch>_ver<NN>.jsonl \
  --select <file of doc_ids> --scans <scan store> --manifest-name <name> --out <new dir>
tar -C <new dir> -c keep manifests |
  <to the BOINC server container> usnm-boinc-step --env prod --target scans --step receive --wait-mins 10
```

`usnm-ingest` writes one catalog file for each version of a batch, and `psu-stage` doesn't look
at the others. Give it the newest version's file that lists the pages.

## Export and submit

Export reads the scans and the manifest from the staging area, on the BOINC host only.

A scan has the same staged path in every version of its batch. The receive step refuses to
replace a staged Penn State scan with a different one, because a job may still need it. Stage
the newer version four days after the old copy was last received.
A job also keeps its own copy of the scan from the export on, so a pruned or replaced staged
scan never leaves a waiting job without its page.

A plan has one job for each page. The export writes that job's id under
`psu-pages/<plan>/<page>` in the hand-off, and refuses the same page again with other settings
(another page deadline or engine image). Run it again with the first settings, or use a new plan.

Export under a plan of the pages' own, with the new worker's digest:

```sh
usnm-boinc-step --env prod --target handoff --step export --wait-mins 30 \
  --var HANDOFF_PLAN=<plan> --var ENGINE_IMAGE=<the worker's digest> \
  --var HANDOFF_BATCH=<from psu-stage> --var HANDOFF_MANIFEST=<from psu-stage> \
  --var HANDOFF_PAGES=<from psu-stage> --var HANDOFF_SCANS=<from psu-stage> \
  --var EXPECTED_HANDOFF_URL=<HANDOFF_URL from handoff.env>
```

An export run again in the same plan stops before it writes anything, and names the jobs that
are there already. Add them as `HANDOFF_JOBS=<ids>` to keep their records and go on.

Submit each job on its own with `LINE_APP_VERSION=<the worker's version_num>`: submission
refuses a Penn State job without it. Run that step as root on the BOINC host: the SSH command
does not accept `LINE_APP_VERSION`. The version must be released (not on hold), or the
scheduler sends the job to nobody. The jobs' kind in the [job gate](../server/job-gate.md) is
`page-psu`.

Export refuses claims, deadline retries, line reads and the column cut for these batches. The
bundler, `usnm_ocr_native` and the retry command refuse the pages too. To try a page again,
export it in a new plan with another `--timeout-secs`.

## Results

`import` checks a result like any other page's, then writes it to the job's `accepted/`
directory (`text.txt`, `layout.xml`, `result.json`) and marks the record held:
`Penn State page <doc_id> of <batch> is not ingested yet (#1592)`. Nothing reaches the curated
pages or the ALTO store.

Keep these plans small for now. `archive_history.py` archives a published page, or a held one
that has a queue claim, and a Penn State record is neither. Its records stay in the hand-off
directory and count toward the limit on job records that every plan shares.
