# Plan: newspaper pages from outside the Library of Congress, and the next full rebuild

**Status:** plan, nothing shipped · **Date:** December 2026 · **Measured on:** `pages-v20261120-1` via `/v1/status`, the release container's run directories, pve-big's pools and units, and the BOINC dashboard, all read-only on 14 December 2026 · **Code:** `crates/usnm-ocr-worker/src/ghn`, `crates/usnm-ingest` (`oni`, release), `crates/usnm-ocr-local`, `crates/usnm-api`, `web/` · **Issues:** #1193, #1592, #283, #983

Plan only: nothing was fetched, rebuilt or changed in production to write it.

## Summary

- The serving index, `pages-v20261120-1`, holds 23,766,187 pages from 3,010 batches. All 3,010
  batch names carry a Library of Congress awardee prefix; none is a `psu_` or GHN batch. No page
  from another institution's site is in search today.
- Two outside sources are prepared. Penn State (#1592) is much further along than
  GHN: its pages come with the site's own text, keep LoC-style ids, and its fetch has been
  running since 6 November. GHN (#1193) has a fetcher and a policy, and nothing after that.
- A full rebuild was started on 13 December and failed at 00:03 ET on 14 December (#2502). It has to be understood before any rebuild date means anything.
- GHN is slow by design. At the policy's 6 requests a minute, the first scope (about 1.66
  million pages, an estimate) takes about nine months to fetch, needs about 14 TB that the pools
  don't have free, and needs code that doesn't exist yet at every step after the download.
- Recommended order: fix the rebuild and publish it; bring Penn State's pre-1931 pages into the
  rebuild after that; run a small GHN pilot while the GHN code path is built; then let GHN arrive
  over 2027 in batches.

## Current state (read-only checks, 14 December)

### The index

| Fact                   | Value                                                                                      | Source                                                |
| ---------------------- | ------------------------------------------------------------------------------------------ | ----------------------------------------------------- |
| Serving version        | `pages-v20261120-1`, published 22 Nov, full build took 40.0 h                              | `/v1/status`                                          |
| Pages, batches, titles | 23,766,187 / 3,010 / 4,691                                                                 | `/v1/status`                                          |
| Batch-name prefixes    | 53, all LoC awardees; 0 `psu_`, 0 GHN                                                      | the version's `batches.json` on the release container |
| Georgia                | 65 titles, 447,484 pages, all from LoC                                                     | `/v1/status`                                          |
| Other text sources     | American Stories (15.2M pages), our OCR (7,351 pages), Japanese re-reads: all on LoC scans | `/v1/status`                                          |

This confirms the 13 December reading at batch level. It isn't a scan of every page id, but the
release builds only from the batches in that list, so a page from another site has no way in.

### The failed rebuild of 13 December

- Run directory `full-20261213` on the release container, target version `pages-v20261213-1`.
- `curate` brought in 10 batches LoC published since November (8 `kyu_*_ver02`, `rp_digester_ver01`,
  `txdn_ace_ver02`), all curated.
- `release` ended 14 Dec 00:03 ET with `indexing from Kafka stalled: partitions [1] haven't moved
for 906 s with 246729 records waiting (writer restarts: 2)`.
- The run directory, WAL and Kafka data are on `flash8`, which had 812 GB free at the end, so a full disk isn't the cause. The run indexed at about 60% of November's rate before it stalled.
- Diagnosis and next steps are in #2502. The likely cause, not proven, is contention on the one SSD under the build, with a `tank` scrub running throughout and `split_docs` doubled to 120,000.

### Georgia Historic Newspapers

| Step                         | State                                                                                                                                                                                                                 |
| ---------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Pages fetched by `ghn-fetch` | 0. No GHN directory on `tank`, `cold` or `flash8`; no unit, timer or workflow runs `ghn-catalog` or `ghn-fetch`                                                                                                       |
| Catalogue (`ghn-catalog`)    | Never run against GHN. The 1 November counts are the latest                                                                                                                                                           |
| Pages OCR'd                  | 0 from the general path. Separately, 699 GHN-only _Cherokee Phoenix_ pages were fetched in November by the older Python fetcher for the Cherokee line-reading study (#1622); their results are held and not published |
| Pages staged or indexed      | 0                                                                                                                                                                                                                     |
| Rights list from DLG         | Not exported                                                                                                                                                                                                          |
| Page-level duplicate check   | Not written                                                                                                                                                                                                           |

What the fetch policy allows (`policies/ghn.toml`): 6 requests a minute, 10 s apart, one transfer
at a time, 2 MB/s, 2 a minute for 24 h after any push-back. `robots.txt` rules (`/data/`, PDF,
text, XML) are enforced on every redirect, and only the title list, manifests and full-size
JPEGs are ever asked for. `ghn-fetch` stops itself after 20 hours a run by default.

- 6 a minute is 8,640 requests a day running all day, 7,200 at 20 hours.
- Each issue costs one manifest request on top of its pages. With 4 to 8 pages an issue (an
  estimate), about 85% of requests are pages, which is 6,000 to 7,400 pages a day.
- Average image 8.4 MB (from 1 November's 14.0 TB for 1.66M pages), so about 50 to 62 GB a day.
  The 2 MB/s cap isn't the limit; the request rate is.

### Penn State (Pennsylvania Newspaper Archive, #1592)

- 1.24M pages in 266 batches on the site; about 857,000 aren't in our corpus, about 295,000 of
  them from before 1931 (figures from #1592).
- `usnm-psu-backfill.service` on pve-big has been fetching the pre-1931 pages since 6 November
  at one request a second, text and ALTO included. It is still going: 62 batch directories are
  present, no completion marker, and the unit has been started 302 times since 6 November. I
  didn't count pages or find out why it restarts.
- It runs on the bare pve-big host, which predates the project rule against running work on bare hosts.
- Curation and release are the open part of #1592. The code path exists: `psu_` batch names,
  `enqueue --list` and `curate` read the fetched archives, the viewer link goes to Penn State,
  and the web app already allows that host.

### OCR and storage

| Fact                                 | Value                                                                 |
| ------------------------------------ | --------------------------------------------------------------------- |
| `usnm_ocr` valid results             | 1,764 in the last day, 11,487 in the last week (about 1,640 a day)    |
| `usnm_ocr` waiting                   | 7,266 unsent, 305 in progress (all re-reads of LoC pages)             |
| `cold` (long-term scans)             | 18.2 T, 9.88 T free; `cold/ocr-scans` holds 5.52 T                    |
| `tank`                               | 20.0 T, 3.07 T free                                                   |
| `flash8`                             | 4.98 T, 916 G free                                                    |
| Release runs (`flash8/usnm-release`) | 916 G free; November's run directory is 1.1 T, the failed run's 607 G |

## What still assumes a LoC page

Found by reading the code on `origin/main`. Penn State pages avoid nearly all of this because
they are NDNP pages with LoC LCCNs, bare ids and their own text. GHN pages hit every row.

| Area                        | What assumes LoC                                                                                                                                                                           | Where                                                                                   |
| --------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------- |
| OCR job                     | A GHN page is accepted only as a Cherokee line job; a whole-page GHN job is refused                                                                                                        | `Job::validate` in `usnm-ocr-contract`                                                  |
| OCR job ids                 | `check_doc_id` allows `[A-Za-z0-9_-]`, so `ghn:` is refused. The wire spelling needs 1-3 letters then digits, so LCCNs such as `2004233851` and `00211074` have none                       | `usnm-ocr-contract`, `ghn_wire_lccn` in `usnm-core`, `handoff-job.sh`, `onprem-step.sh` |
| Fetch to OCR                | Nothing reads `ghn-fetch`'s `pages/<lccn>/<year>/<doc_id>.jpg` and sidecars                                                                                                                | no consumer                                                                             |
| Result import               | `ocr-sync` needs a ledger row, a published LoC batch, a catalogued title and an image URL on `tile.loc.gov`                                                                                | `check_part` in `usnm-ocr-local`                                                        |
| Our text in a release       | `ocr-local` replaces LoC's text on a page curation already has. A page with no LoC row has no place to land                                                                                | `replace.rs`, `OverlayRow`                                                              |
| Curated rows                | Keyed by `PageKey` with a bare `doc_id`; no source column; made from a batch archive of `ocr.txt` files                                                                                    | `CuratedRow` in `usnm-overlay`, `usnm-ingest` curation                                  |
| Titles and places           | `titles-sync` reads only `loc.gov/item/<lccn>`; a batch waits until every title is catalogued. GHN ids such as `gua1179162` have no LoC record, and `ghn-catalog` keeps only a title label | `titles/sync.rs`, `release.rs` `catalogued`                                             |
| Title overrides             | `lccn_form` wants up to 3 letters and 8 or 10 digits                                                                                                                                       | `titles/languages.rs`                                                                   |
| Index documents             | `main_doc`/`page_doc` write the bare id; the mapping has no source field (strict mode)                                                                                                     | `release/document.rs`, `infra/quickwit/pages-index.yaml`                                |
| LCCN from an id             | Several places split a `doc_id` at `_`, so `ghn:sn…` gives LCCN `ghn:sn…` and quietly matches nothing                                                                                      | `release.rs` `curated_keys`, `replace.rs`, `sync.rs`, `seed.rs`                         |
| Duplicates                  | Only LoC batch against LoC batch, by `PageKey`. Between sources the only rule is title-level: `ghn-catalog` skips any title we hold                                                        | `dedup.rs`, `ghn/catalog.rs`                                                            |
| Viewer link                 | `PageKey::from_doc_id` fails on `ghn:`, so a GHN hit gets no link                                                                                                                          | `routes/hits.rs`, `site.rs`                                                             |
| Page view                   | Layout, ALTO and words return nothing for a non-`loc` source; scan images are accepted only from `tile.loc.gov`                                                                            | `routes/layout.rs`, `page_text.rs`, `scan_image.rs`                                     |
| Word feedback, OCR requests | Refuse or drop non-LoC ids                                                                                                                                                                 | `word_feedback.rs`, `ocr_requests.rs`                                                   |
| Title endpoint              | `links.loc` is always built, a dead link for a GHN-only title                                                                                                                              | `routes/titles.rs`                                                                      |
| Status and datasets         | No per-source counts; totals would absorb GHN pages unlabelled                                                                                                                             | `status/assemble/published.rs`, `DatasetSections.tsx`                                   |
| Web app                     | Link text "View page at the Library of Congress", `VIEWER_HOSTS` allow-list, `locTitleUrl`, About, credits, privacy, `llms.txt`, page metadata                                             | `PlacePanel.tsx`, `pageview/placement.ts`, `NewspaperFilter.tsx`, others                |
| Sitemap                     | Search and example URLs only, no per-page entries: nothing to change                                                                                                                       | `site/sitemap.rs`                                                                       |
| Data catalog                | Adapters hard-code `loc:`                                                                                                                                                                  | `scripts/corpus/data_catalog.py`                                                        |

## Phases

Times for code work are rough guesses, not measurements.

### Phase 0: get the rebuild working (now)

- **Needs:** the steps in #2502: a quiet host for the build (the `tank` scrub finished or paused), a `split_docs` choice, and enough logging to explain a stall if one recurs.
- **Blocks everything else:** no source reaches search without a full rebuild or a delta.
- **Carries:** the 10 new LoC batches, re-reads imported since 20 November, and the corrections
  waiting on a rebuild (#2443 among them).
- **Time:** the build itself was 29 to 40 hours on the last three runs. The `tank` scrub had about three days left on 14 December.
- **Decisions:** whether the failed run's 607 GB of staged files may be removed. `flash8` has 916 GB free and November's finished run directory is 1.1 T, so a rerun doesn't fit beside them. It is a delete outside the standing #283 approval, so it needs a yes.

### Phase 1: Penn State pre-1931 into search

- **Needs:** the backfill to finish (find out why it restarts; move it off the bare host or
  accept it where it is); `enqueue --list` and `curate` on the `psu_` batches; a `titles-sync`
  pass and a count of titles LoC has no record for; a check that the release's duplicate rule
  does the right thing where a Penn State page shares an id with a LoC page; dataset text and a
  credit for Penn State on the site.
- **Blocked by:** Phase 0 for publication. The fetch and curation can go on meanwhile.
- **Size:** about 295,000 pages (from #1592), about 1.2% more pages. Storage is already being
  used as it fetches.
- **Time:** unknown until the backfill's remaining batches are counted; curation and checks are
  days, not weeks.
- **Why first:** it puts the first pages from another institution's site in the index, using code that is already merged, and it exercises the non-LoC batch path before GHN depends on it.

### Phase 2: GHN preparation and a pilot (can start alongside Phase 1)

- **Fresh catalogue.** `ghn-catalog --fetch-metadata` over about 1,172 titles is about 1,200
  requests, under four hours at policy rate. It replaces the 1 November counts and gives the
  real issue count.
- **Rights list.** Export DLG's per-issue rights statements; only NoC-US issues are selected.
  On 1 November that covered 97.9% of matched records to 1930, with up to 24% of issues having
  no DLG record. What to do with unmatched issues is a decision.
- **Re-read `robots.txt`** and the API page before any run; the policy records 5 November.
- **Pilot:** about 1,000 pages across 10 to 20 titles, one or two days of fetching and about
  8 GB. It measures real pacing and push-back, image sizes, OCR seconds per page on GHN scans,
  and how our text compares.
- **Blocked by:** the pacing, rights and scope decisions below. The comparison with GHN's own
  OCR can't use GHN's text files, which `robots.txt` disallows, so it has to be a comparison
  against hand-checked crops or against LoC text on titles both hold.

### Phase 3: the GHN code path (three to six weeks of work, a guess)

In dependency order:

1. **Batches for GHN pages.** Group fetched issues into named batches (for example by title and
   year range) so the batch-driven release, counts and `batches.json` work unchanged, as `psu_`
   does. Proposal, not yet a decision.
2. **Whole-page OCR through BOINC.** Allow a GHN whole-page job in `Job::validate`, give every
   LCCN shape a wire spelling, and stage from `ghn-fetch`'s sidecars. Compute decides which
   hosts and how it shares the queue with re-reads.
3. **Import.** `ocr-sync` accepts a GHN result: its own ledger, GHN batch, GHN image host.
4. **Curated rows from our OCR.** A writer that makes curated rows for pages with no LoC text,
   with the source recorded.
5. **Titles and places.** A title source for GHN (GHN's title metadata plus overrides in git)
   for ids LoC has no record of; loosen `lccn_form`.
6. **Index and ids.** Write `ghn:` ids, add a source to documents (a mapping change, so it lands
   at a full rebuild), and fix the places that take an LCCN by splitting the id.
7. **Duplicates.** A page-level check for titles both hold, before the 286,864 "shared titles,
   dates we lack" pages are touched. The first scope (titles we lack entirely) doesn't need it.
8. **API and web.** GHN viewer link, scan image from GHN's IIIF host or our copy, page view,
   title links, per-source counts on `/v1/status`, a GHN section on the datasets page, and
   source-neutral wording across the site.

### Phase 4: GHN bulk fetch and OCR

- **Scope 1** (decided 1 November): public-domain pages to 1930 on titles we lack, about
  1.66 million pages after the rights filter. That figure is 1 November's estimate; Phase 2's
  catalogue replaces it.
- **Fetch time:** at 6,000 to 7,400 pages a day, about 225 to 280 days. Only a change to the
  pacing numbers shortens it.
- **Storage:** about 14 TB of JPEGs, kept for good under the no-deletion rule. The
  1 November note assumed fetch, use and delete; that no longer holds. `cold` has 9.88 T free
  and `tank` 3.07 T, and other scans are still arriving, so this needs roughly 6 TB or more of
  new disk before the halfway point. Text and ALTO are small beside that.
- **OCR:** 225 CPU seconds a page is about 103,800 CPU hours. Keeping up with the fetch takes
  about 19 cores all day. Today's whole `usnm_ocr` output is about 1,640 pages a day, a quarter
  of the fetch rate, and all of it is re-reads. Without more OCR capacity GHN would take about
  2.8 years and stop the re-reads. Where that capacity comes from is Compute's call.
- **Publishing as it goes:** GHN batches can enter by the weekly delta once the source field is
  in the mapping, with a full rebuild each time the delta limit (8) is reached.

### Phase 5: later scopes

Shared titles' missing dates (286,864 pages, needs the duplicate check), 1931 onward as years
enter the public domain, Penn State after 1930, the Wiregrass pages (#1419), and other
institutions' Open ONI sites, which the Penn State path already fits.

## Full rebuilds: what each carries and when

| Rebuild     | Carries                                                                          | Earliest                                                                          |
| ----------- | -------------------------------------------------------------------------------- | --------------------------------------------------------------------------------- |
| A (Phase 0) | 10 new LoC batches, re-reads since 20 Nov, waiting corrections                   | After #2502's steps; about 30 to 40 h to build                                    |
| B           | A's content plus Penn State pre-1931                                             | When the backfill and curation are done; early January is plausible, not promised |
| C           | The source field in the mapping, `ghn:` ids, the GHN pilot's pages               | After Phase 3, so February at the earliest (a guess)                              |
| Later       | GHN batches by delta, a full rebuild every 8 deltas or when the analyzer changes | Through 2027                                                                      |

Every rebuild keeps the runbook's checks (exact count, unique ids, known hits, decade pruning,
latency, rollback kept), runs outside other publish windows, and holds main merges that redeploy
the API while it publishes. A and B could be one rebuild if Penn State is ready when A is.

## Decisions for the maintainer

1. **Order.** Penn State before GHN, as recommended here, or GHN first.
2. **The rerun (#2502).** Pause the `tank` scrub and BOINC work on the host for the build or wait, which `split_docs` to use, and whether the failed run's staged files may be removed.
3. **GHN pacing.** Keep 6 a minute (about nine months) or set another number. The policy file
   says this is the maintainer's to change.
4. **GHN scans and storage.** Keep all 14 TB and buy disk, or a different rule for GHN scans.
5. **GHN cut-off year.** `ghn::latest()` is fixed at 1930. Works published in 1931 enter the
   public domain on 1 January 2027.
6. **GHN rights.** Whether NoC-US alone is enough to show the text and link the image, and what
   happens to issues with no DLG record. Whether "personal and educational use" covers a public
   search is still open from 1 November.
7. **OCR capacity.** Whether GHN pages may displace re-reads on BOINC, and how much. Compute
   places the work; the priority between new pages and re-reads is the maintainer's.
8. **Images in the page view.** Serve GHN scans from GHN's IIIF host, or from our copy.
9. **The Penn State backfill** running on the bare pve-big host: move it or leave it.

## Not established

- The proven cause of the 13 December stall (#2502 has the likely one), and why the Penn State unit has started 302 times.
- How many Penn State pages are fetched so far.
- GHN issue counts to 1930 and the true page count after the rights filter.
- Whether GHN tolerates 6 requests a minute for months. Nothing has been tested at volume.
- OCR seconds per page on GHN's JPEGs; 225 s comes from LoC scans.
