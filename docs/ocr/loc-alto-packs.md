# LoC ALTO packs

`usnm-ocr-worker loc-alto-pack` repacks LoC's ALTO for every page from Chronicling America's bulk OCR archives so that one page can be read with one seek ([#1907](https://github.com/tgoodyear/usnewsmap.com/issues/1907)). The archives are `tar.bz2`: to read one page you decompress everything before it. A pack holds the same `ocr.xml` files, each compressed on its own, and an index says where each page is.

The packs are a second source of a page's layout. A page our own OCR has read has our stored ALTO; for every other page LoC's ALTO is the fallback, and it is always labelled as LoC's. Nothing here treats LoC's text as a reference.

## Running it

```sh
usnm-ocr-worker loc-alto-pack --archives DIR --out DIR [--label NAME] [--workers N]
    [--limit N] [--min-free-gib N] [--level N] [--expect FILE] [--allow-partial]
```

| Flag              | Environment                  | Meaning                                                                                     |
| ----------------- | ---------------------------- | ------------------------------------------------------------------------------------------- |
| `--archives`      | `USNM_LOC_PACK_ARCHIVES`     | Directory of `<batch>_verNN.tar.bz2`. Read only                                             |
| `--out`           | `USNM_LOC_PACK_OUT`          | Where `packs/` and `index/` go                                                              |
| `--label`         | none                         | Write `index/<label>.idx` and `index/<label>.json` once every archive has a pack            |
| `--workers`       | `USNM_LOC_PACK_WORKERS`      | Archives read at once, one thread each. Default 1                                           |
| `--limit`         | none                         | At most this many archives this run                                                         |
| `--min-free-gib`  | `USNM_LOC_PACK_MIN_FREE_GIB` | Starts no archive while the output's filesystem has less than this many GiB free. Default 0 |
| `--level`         | `USNM_LOC_PACK_LEVEL`        | zstd level, 1 to 19. Default 9                                                              |
| `--expect`        | none                         | A file of doc ids, one a line. Those the index lacks are counted and listed as absent       |
| `--allow-partial` | none                         | Write the label's index although some archives have no pack, for a trial on a few archives  |

The command prints one JSON line of counts. It exits non-zero if an archive failed or it stopped for lack of disk; the archives that succeeded keep their packs.

### What a run writes

```
<out>/packs/<batch>_verNN.pack     one per archive
<out>/index/<label>.idx            the index over every pack
<out>/index/<label>.json           the manifest: counts and sizes
<out>/index/<label>.absent.txt     with --expect: the listed pages the index lacks
```

- **Packs are written once.** A pack is written to a hidden `.part` file, synced and hard-linked to its name, so a pack that has its name is complete, and the link fails rather than replace a file. The directory is synced after each link, and a directory the run creates is synced with the one that holds it, so a name survives a crash of the host. The index is linked and synced before the manifest, so a manifest that survives has its index. Before a label is written or an existing one is reported, `packs/` and `index/` are synced again and a failure stops the label, so a pack whose own sync failed is not listed until its name is durable. A rerun skips every archive that has a pack. An interrupted run loses only the archives it was reading.
- **A pack records its archive's size.** If the archive's size is different on a later run, that archive is reported as failed (`changed` in the output) and its pack is left as it is. No label covers that pack: without `--allow-partial` the index isn't written, and with it the index leaves the pack out and the manifest's `complete` is `false`. A pack that can't be read is treated the same way. A new version of a batch has a new name (`_ver02`), so it gets its own pack.
- **A label is written once.** The index is written to a `.part` file and linked, and the manifest is written the same way, last, so a manifest that has its name is complete. A rerun with the same label over the same packs changes nothing (`"index":"already"`). Over a different set of packs it is refused: choose a new label. An index with no manifest was left by an interrupted run and is written again, as is a manifest `.part` file.
- **One run per directory.** `<out>/.pack.lock` refuses a second run.
- **The archive directory is listed in full or the run fails.** An entry of `--archives` that can't be read, or whose name isn't UTF-8, stops the run before any archive is read, and the error names the directory and, for a name, the entry. The run can't tell whether such an entry is an archive, and a label written without it would read as complete.

A label names one view of the packs, so an index for a later set of archives sits beside the earlier one and the reader chooses which to open.

### One label per release

The API serves each index version with the label named after that version (`USNM_LOC_ALTO_DIR` is `<out>`; 06 §6.3.14). It opens `index/<index_version>.idx` when the version loads and uses no other label for it, so what a release serves of LoC's ALTO is fixed by a file that names the release and doesn't change when a newer index is written beside it. A version with no label is served without LoC's ALTO.

Publishing a release therefore has one step here, before the release goes live or soon after:

```sh
usnm-ocr-worker loc-alto-pack --archives DIR --out DIR --label <index_version>
```

Archives that have a pack are skipped, so with no new archives this only merges the index again and writes it under the new name. The API finds a label written after its version went live at its next refresh. It refuses a label whose manifest names another label, one written with `--allow-partial`, and an index whose size isn't the manifest's `index_bytes`, so a label is written by the builder and not by copying another label's files. The release build runs where the packs can't be read, which is why it doesn't write the label itself.

A label of any other name, such as a date, is still useful for `loc-alto-get` and for a trial; the API doesn't open it.

### Pages that aren't packed

None of these fails a run. The manifest counts each.

| Case                                                                  | What happens                                                                                                                                              | Manifest field         |
| --------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------- |
| The ALTO has no `String` element (LoC's ALTO for Japanese pages)      | Packed, with kind 2, so a reader can say "LoC's ALTO has no words for this page" without parsing it                                                       | `no_words`             |
| No archive holds the page (the Georgia Historic Newspapers pages)     | Not in the index. Counted and listed only when `--expect` names the page                                                                                  | `absent`               |
| The XML breaks before its first `String`, or the file is empty        | Left out, logged                                                                                                                                          | `unreadable`           |
| The ALTO is over 64 MiB                                               | Left out, logged                                                                                                                                          | `too_large`            |
| The archive holds the page twice                                      | The first is kept, as in `loc-alto-stats`                                                                                                                 | `duplicate_in_archive` |
| Two archives hold the page                                            | The index points at the copy in the archive that sorts last by name, the rule `loc-alto-stats`' loader uses                                               | `superseded`           |
| Two pages have the same 64-bit hash (about 1 chance in 65,000 at 24M) | The index holds one. A reader asking for the other finds a different id in the frame and reports the page as absent. `--expect` counts it as `absent` too | `hash_collisions`      |

`--expect` takes any list of doc ids: the pages of an index release, to learn how many of them have no LoC ALTO. Without it `expected` and `absent` are `null`. A listed page is looked up by its hash. Where the run knows two pages share a hash, the frame's id is read to tell which of them the index holds. A listed page that is in no archive and shares its hash with a packed page would still be counted as there, which for 699 such pages against 24 million is about 1 chance in a billion.

### The manifest

```json
{
  "format": 1,
  "label": "2026-12",
  "complete": true,
  "archives": 3011,
  "packs": 3011,
  "pack_list_sha256": "…",
  "pages": 0,
  "with_words": 0,
  "no_words": 0,
  "expected": null,
  "absent": null,
  "superseded": 0,
  "hash_collisions": 0,
  "unreadable": 0,
  "too_large": 0,
  "duplicate_in_archive": 0,
  "raw_bytes": 0,
  "pack_bytes": 0,
  "index_bytes": 0
}
```

`pages` is the number of pages the index holds, `with_words + no_words`. `complete` is `false` only for an index written with `--allow-partial`. `pack_list_sha256` is the SHA-256 of the packs' `<name> <bytes>` lines in index order; it is how a rerun tells that a label was written over the same packs.

## Format

The format is in `usnm_store::pack` (`crates/usnm-store/src/pack.rs`), which also reads it. All integers are little-endian.

### Pack

| Part    | Bytes      | Content                                                                                   |
| ------- | ---------- | ----------------------------------------------------------------------------------------- |
| Magic   | 8          | `USNMPAK\x01`; the last byte is the format version                                        |
| Frames  | varies     | Per page: `u16` id length, the doc id (UTF-8), then the `ocr.xml` bytes as one zstd frame |
| Entries | 24 × count | The pack's own entries, sorted by hash, with `pack` 0                                     |
| Summary | varies     | JSON: the archive's name and size, the counts for this archive, the zstd level            |
| Tail    | 24         | `u64` offset of the entries, `u32` entry count, `u32` summary length, then `USNMPAK\xff`  |

The frame's body is the archive's `ocr.xml`, byte for byte. Nothing is parsed out or normalized, so whatever reads LoC's ALTO from an archive reads the same bytes from a pack.

### Index

| Part    | Bytes      | Content                                                                   |
| ------- | ---------- | ------------------------------------------------------------------------- |
| Magic   | 8          | `USNMPIX\x01`                                                             |
| Packs   | varies     | `u32` count, then per pack `u16` length and its file name                 |
| Count   | 4          | `u32` entry count                                                         |
| Fanout  | 4 × 65,537 | Entry `b` is the number of entries whose hash's top 16 bits are below `b` |
| Entries | 24 × count | Sorted by hash, no hash twice                                             |

### Entry

| Field    | Type  | Content                                                                                           |
| -------- | ----- | ------------------------------------------------------------------------------------------------- |
| `hash`   | `u64` | The first 8 bytes of the SHA-256 of the doc id, big-endian: `doc_hash` in `usnm-state::ocr_local` |
| `offset` | `u64` | Of the frame in its pack                                                                          |
| `length` | `u32` | Of the frame: the id header and the compressed body                                               |
| `pack`   | `u16` | Into the index's pack list                                                                        |
| `kind`   | `u8`  | 1: LoC's ALTO with at least one word. 2: LoC's ALTO with no word. 3 and up are unused             |
| (zero)   | `u8`  |                                                                                                   |

`kind` is the `source` of #1907's `doc_hash → (pack, offset, length, source)`. Our own ALTO and merged pages would take further values; this command writes only LoC's.

### Reading a page

1. Hash the doc id. The top 16 bits pick a bucket; the fanout, held in memory (256 KiB), gives the bucket's range in the index.
2. Read that bucket from the index, about entries / 65,536 entries (some 360 at 24 million pages, under 9 KiB), and search it for the hash.
3. Read `length` bytes at `offset` in the pack. If the id in the frame isn't the one asked for, the page is absent. Otherwise decompress the rest.

That is one read of the index and one of a pack per page. `PackIndex` in `usnm_store::pack` does it, with a cap on the decompressed size.

## The table

A PostgreSQL table can hold the same facts as the index, so that a page is found with one query and pages can be joined with other tables. It is in its own database, `usnm_page_text`, apart from the BOINC queue's: a load of 24 million rows would compete with the queue's writes, and a fault in one shouldn't stop the other. The packs stay files. The API doesn't read the table yet. It still opens the label's index, as above.

`scripts/onprem/page-text/setup.sql`, run as a PostgreSQL superuser, makes the tables and roles, and `test_roles.sql` beside it checks what each role may do. CI runs both against a real server. Roles log in with a client certificate and have no password (ADR-0025).

| Table            | One row per   | Holds                                                                                                         |
| ---------------- | ------------- | ------------------------------------------------------------------------------------------------------------- |
| `loc_alto.packs` | Pack          | Its file name, size and number of pages                                                                       |
| `loc_alto.pages` | Page and pack | The [entry](#entry)'s fields. `doc_hash` is the hash as a signed number, since PostgreSQL has no unsigned one |

| Role               | May                                                                      |
| ------------------ | ------------------------------------------------------------------------ |
| `page_text_loader` | Read, and add rows. It can't change or delete one. For the command below |
| `page_text_reader` | Read. For the API                                                        |

`loc_alto.doc_hash(doc_id)` gives a doc id's key. This finds a page:

```sql
SELECT k.name, p.frame_offset, p.frame_bytes, p.kind
FROM loc_alto.pages p JOIN loc_alto.packs k ON k.id = p.pack_id
WHERE p.doc_hash = loc_alto.doc_hash('sn84026366_1853-12-23_ed-1_seq-3')
ORDER BY k.name DESC;
```

The first row is the one to use: of two packs that hold a page, the one whose name sorts last wins, as in the index. Unlike the index, the table keeps every copy, and both pages when two share a hash. The frame starts with the doc id, so a reader checks it and goes on to the next row if it is another page's.

### Loading it

```sh
usnm-ocr-worker loc-alto-load --out DIR --db LOCATION [--limit N]
```

| Flag      | Environment         | Meaning                                                                                           |
| --------- | ------------------- | ------------------------------------------------------------------------------------------------- |
| `--out`   | `USNM_LOC_PACK_OUT` | `loc-alto-pack`'s `--out`. Read only                                                              |
| `--db`    | `USNM_PAGE_TEXT_DB` | `postgres://` for `page_text_loader`, with `sslcert`, `sslkey` and `sslrootcert`, and no password |
| `--limit` | none                | Add at most this many packs this run                                                              |

- **Only new packs are added.** A pack and its pages go in as one transaction, so a pack that is in the table has all its pages. An interrupted run loses the pack it was adding, and the next run goes on from there. New archives add their own rows and touch no others. The loader doesn't see the archives, so a pack that `loc-alto-pack` reports as `changed` is loaded like any other.
- **There is no list per release.** A release needs no step here. A pack never changes, so a row stays right. But when LoC delivers a page again and the new pack is loaded, the new copy is the one found for every release, older ones included. Its text can differ from the LoC text an older release was built with, until the next release is built. That is the price of one table. A label fixes the copy when it is written, though it doesn't record which delivery the release's text came from.
- **It reads each pack's entries, not its pages:** about 573 MB for all 3,011 packs, against the 3 TB they hold. A rerun reads them again, to check that each loaded pack can still be read.
- **It prints one JSON line of counts to stdout, and its log to stderr:** `packs`, `loaded`, `already`, `failed`, `missing` and `pages`. It exits non-zero if a pack can't be read, its size or number of pages isn't the one in the table, or the table refuses its name or an entry (`failed`), or if the table has a pack the directory lacks (`missing`). The other packs are still added. Any other error from the database stops the run.
- **One load at a time.** A second one stops at the start.

The table and its key should take about 2 GB for the 24 million pages. That is an estimate from the size of a row, not a measurement.

## Size and speed

These are from a trial on four archives on a busy shared host, not from a full run. The first full run's manifest replaces them.

| Measure                                 | Value                               |
| --------------------------------------- | ----------------------------------- |
| Archives                                | 4, 1,006,544,979 bytes of `tar.bz2` |
| Pages                                   | 17,281, one of them with no words   |
| ALTO, uncompressed                      | 8,319,716,864 bytes                 |
| Packs at level 9                        | 1,236,524,973 bytes                 |
| Packs over archives, all four           | 1.23                                |
| Packs over archives, lowest and highest | 1.18 and 1.30                       |
| Index                                   | 677,012 bytes                       |
| CPU time                                | 10 min 50 s                         |
| Wall time with 4 workers                | 4 min 10 s                          |

A pack is larger than its archive because bzip2 compresses the archive as one stream and a pack compresses each page alone, which is what makes one page readable.

One archive of 420 pages (780,136,097 bytes of ALTO, 96,913,320 bytes as `tar.bz2`) at four levels:

| Level | Pack bytes  | CPU seconds |
| ----- | ----------- | ----------- |
| 3     | 137,366,391 | 39          |
| 9     | 118,150,176 | 47          |
| 15    | 112,269,443 | 208         |
| 19    | 96,135,542  | 593         |

Most of the time at the low levels is reading bzip2, so level 9 costs little over level 3. Level 19 makes a pack about the size of its archive for about 12 times the CPU time.

### Estimate for every archive

The bulk set is 3,011 archives, 2.47 TB, 23,867,963 pages.

- **Packs: 2.9 to 3.2 TB** at level 9, the archives' size times 1.18 to 1.30. The trial's pages are smaller than average (58 KB a page in the archives against 103 KB over the whole set) and are 0.07% of the pages, so the ratio is the basis and the range may be too narrow.
- **Index: about 573 MB**, 24 bytes a page.
- **CPU: about 445 hours**, 10.8 minutes per GB of archive: about 28 hours with 16 workers, 19 with 24, if the disks keep up.
- **Memory: about 0.6 GB** when the index is written, for every entry at once. A worker holds one page at a time.

Give `--out` 3.5 TB or more and set `--min-free-gib` so that a wrong estimate stops the run rather than fills the disk. A stopped run keeps its packs and goes on from there when it is run again.

## Checking a page

```sh
usnm-ocr-worker loc-alto-get --index <out>/index/<label>.idx --doc-id sn84026366_1853-12-23_ed-1_seq-3 > page.xml
```

`loc-alto-get` writes one page's ALTO from the packs to standard output, and exits non-zero if the index doesn't hold the page. Nothing else goes to standard output: the command sets up no log and no telemetry, and reports an error on standard error. The packs are read from `<out>/packs`, so `--index` must be a `.idx` file in a directory named `index`. Another path is refused. The API's reader applies the same rule. The output is the same bytes as the page's `ocr.xml` in its archive, which `cmp` can check for a few pages after a run.

## Tests

`cargo test -p usnm-store pack` covers the format: round trips, the later pack winning, a frame with another id, truncated and out-of-order files. `cargo test -p usnm-ocr-worker loc_alto_pack` builds small archives and checks the packs, the index, the manifest's counts, the rerun, the label rules, a changed archive, an empty page, an interrupted manifest, and an archive directory with an entry that can't be read or a name that isn't UTF-8. `cargo test -p usnm-ocr-worker --test loc_alto_get` runs the binary and compares its standard output with the page. `cargo test -p usnm-ocr-worker pg_page_text` loads packs into a live database when `USNM_TEST_PAGE_TEXT_DB` names one, as it does in CI.
