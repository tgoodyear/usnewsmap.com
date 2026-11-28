"""Pages and OCR reads per language, for the OCR dashboard's language table (ocr.usnewsmap.com).

A page's language is its title's first-listed catalog language (titles.json of the release), so every page
counts once and the rows add up to the release's pages. A bilingual title counts under its first language only.

Reads of a page: LoC's OCR (one read where LoC has text),
plus each distinct reading of ours in the files the release itself read: `ocr_local.json`'s `inputs`
(curated/ocr-local/pages: Tesseract and the other local and BOINC engines) and `ocr_ja.json`'s `parts`
(curated/ocr-ja/pages), rows from the release's batches only (manifest.json `built_from.batches`), one per
distinct (engine, text sha256) with text_status "ok". Pages and reads thus describe
the same release: a reading imported after it counts from the next release. Readings held from publication (a
revoked engine, a gate) still count, as readings we have. Readings never imported to the lake (BOINC VLM results
still in hand-off, study runs) are not counted. LoC has no text for a Japanese part row with `loc_text` "missing",
unless another batch of the release has the page with text; the receipt doesn't name those, so the table reports
how many there can be (`loc_text_uncertain`: marked pages less the release's `added_to_baselines`). A release that
carried pages of ours forward from an earlier one is refused, since its `inputs` list only what it read itself.

  python3 language_reads.py --release /data/lake/reference/pages-v20261120-1 --lake /data/lake/curated \
    --out language-reads.json [--markdown language-reads.md]

The JSON is what the OCR dashboard reads (its --languages setting) and serves at /api/languages.json. Needs pyarrow.
"""
import argparse
import collections
import datetime
import json
import os

SCHEMA = 1
NAMES = {
    "cho": "Choctaw", "chr": "Cherokee", "cze": "Czech", "dak": "Dakota", "dan": "Danish", "eng": "English",
    "fin": "Finnish", "fre": "French", "ger": "German", "haw": "Hawaiian", "heb": "Hebrew", "hrv": "Croatian",
    "hun": "Hungarian", "ice": "Icelandic", "ita": "Italian", "jpn": "Japanese", "lit": "Lithuanian", "mus": "Creek",
    "nav": "Navajo", "nor": "Norwegian", "pol": "Polish", "rum": "Romanian", "rus": "Russian", "slo": "Slovak",
    "slv": "Slovenian", "spa": "Spanish", "srp": "Serbian", "swe": "Swedish", "yid": "Yiddish",
}
COLUMNS = ["doc_id", "batch", "ocr_engine", "text_sha256", "text_status", "loc_text"]


def _read_one(f, batches=None):
    """A file's ok readings and its rows marked without LoC text, from the release's batches only (the
    release skips a part's rows from other batches, `ocr_ja::load`)."""
    import pyarrow.parquet as pq

    cols = [c for c in COLUMNS if c in pq.read_schema(f).names]
    t = pq.read_table(f, columns=cols).to_pydict()
    n = len(t["doc_id"])
    loc = t.get("loc_text") or [None] * n
    keep = [batches is None or b in batches for b in (t.get("batch") or [None] * n)]
    rows = [(doc, (eng or "", bytes(sha) if sha is not None else b""))
            for doc, eng, sha, st, k in zip(t["doc_id"], t["ocr_engine"], t["text_sha256"], t["text_status"], keep)
            if st == "ok" and k]
    return rows, {doc for doc, lt, k in zip(t["doc_id"], loc, keep) if lt == "missing" and k}


def release_batches(release):
    """The batch names the release was built from (manifest.json), or None if it doesn't say."""
    path = os.path.join(release, "manifest.json")
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        got = (json.load(fh).get("built_from") or {}).get("batches")
    return {b["batch"] for b in got} if got else None


def release_files(release, lake):
    """(the curated files the release read: ocr-local inputs and Japanese parts, as absolute paths;
    the Japanese pages the release added for want of LoC text, or None). `inputs` lists only what the
    run read, so a release that carried pages forward from an earlier one is refused: its readings
    can't all be found from its own receipt."""
    files, added = [], None
    path = os.path.join(release, "ocr_local.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        carried = (d.get("version") or {}).get("carried", 0)
        if carried:
            raise ValueError(f"{release} carried {carried} pages of ours forward; count a release that read them all")
        files += [os.path.join(lake, e["path"]) for e in d.get("inputs", [])]
    path = os.path.join(release, "ocr_ja.json")
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        files += [os.path.join(lake, e["path"]) for e in d.get("parts", [])]
        added = d.get("added_to_baselines")
    return files, added


def our_reads(files, jobs=16, batches=None):
    """(doc_id -> set of (engine, sha256), doc ids LoC has no text for) over files, `jobs` at a time
    (over NFS the time is in opening files, not in reading them)."""
    from concurrent.futures import ThreadPoolExecutor

    reads = collections.defaultdict(set)
    missing = set()
    with ThreadPoolExecutor(max_workers=jobs) as ex:
        for rows, miss in ex.map(lambda f: _read_one(f, batches), files):
            for doc, key in rows:
                reads[doc].add(key)
            missing |= miss
    return reads, missing


def build(titles, title_pages, title_dates, reads, missing, release, now, loc_added=None):
    lang_of = {t["lccn"]: (t["languages"][0] if t["languages"] else "und") for t in titles}
    rows = {}
    for lccn, n in title_pages.items():
        code = lang_of.get(lccn, "und")
        r = rows.setdefault(code, {"code": code, "language": NAMES.get(code, "Unknown" if code == "und" else code),
                                   "titles": 0, "pages": 0, "loc_reads": 0, "our_reads": 0, "pages_multi": 0,
                                   "first": None, "last": None})
        r["titles"] += 1
        r["pages"] += n
        r["loc_reads"] += n
        d = title_dates.get(lccn) or {}
        if d.get("first") and (r["first"] is None or d["first"] < r["first"]):
            r["first"] = d["first"]
        if d.get("last") and (r["last"] is None or d["last"] > r["last"]):
            r["last"] = d["last"]
    for doc in missing:
        code = lang_of.get(doc.split("_")[0])
        if code in rows:
            rows[code]["loc_reads"] -= 1
    for doc, rs in reads.items():
        code = lang_of.get(doc.split("_")[0])
        if code not in rows:
            continue
        r = rows[code]
        r["our_reads"] += len(rs)
        if len(rs) + (0 if doc in missing else 1) > 1:
            r["pages_multi"] += 1
    out = []
    for r in rows.values():
        if r["loc_reads"] < 0 or r["pages_multi"] > r["pages"]:
            raise ValueError(f"{r['code']}: readings of pages the release doesn't count (loc_reads {r['loc_reads']}, "
                             f"pages_multi {r['pages_multi']} of {r['pages']})")
    for r in sorted(rows.values(), key=lambda r: -r["pages"]):
        reads_total = r["loc_reads"] + r["our_reads"]
        out.append({**r, "reads_per_page": round(reads_total / r["pages"], 4) if r["pages"] else None,
                    "first_year": int(r["first"][:4]) if r["first"] else None,
                    "last_year": int(r["last"][:4]) if r["last"] else None})
    # A page marked missing can have LoC text from another batch of the release, which then counts it
    # with that text: the release adds only the rest (`added_to_baselines`). The receipt doesn't say which
    # pages those are, so the difference is reported, not resolved: up to that many pages' LoC reads are
    # left out above.
    uncertain = max(0, len(missing) - loc_added) if loc_added is not None else None
    return {"schema": SCHEMA, "generated_at": now, "release": release, "loc_text_uncertain": uncertain,
            "languages": out}


def markdown(doc) -> str:
    note = (f" Up to {doc['loc_text_uncertain']:,} Japanese-OCR pages marked without LoC text may have it from another"
            " batch; their LoC read is not counted." if doc.get("loc_text_uncertain") else "")
    lines = [f"Release `{doc['release']}`, generated {doc['generated_at']}.{note}", "",
             "| Language | Pages | Pages with >1 OCR read | Avg OCR reads per page | First year | Last year |",
             "|---|---:|---:|---:|---:|---:|"]
    for r in doc["languages"]:
        rpp = f"{r['reads_per_page']:.3f}" if r["reads_per_page"] is not None else ""
        lines.append(f"| {r['language']} | {r['pages']:,} | {r['pages_multi']:,} | {rpp} | "
                     f"{r['first_year'] or ''} | {r['last_year'] or ''} |")
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--release", required=True, help="the release's reference folder (titles.json, title_pages.json, title_dates.json)")
    ap.add_argument("--lake", required=True, help="the lake's curated folder (ocr-local/pages, ocr-ja)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--markdown")
    ap.add_argument("--jobs", type=int, default=16, help="files read at once")
    a = ap.parse_args()

    def load(name):
        with open(os.path.join(a.release, name), encoding="utf-8") as fh:
            return json.load(fh)

    files, loc_added = release_files(a.release, a.lake)
    reads, missing = our_reads(files, a.jobs, release_batches(a.release))
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    doc = build(load("titles.json"), load("title_pages.json"), load("title_dates.json"), reads, missing,
                os.path.basename(os.path.normpath(a.release)), now, loc_added)
    tmp = a.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1)
    os.replace(tmp, a.out)
    if a.markdown:
        with open(a.markdown, "w", encoding="utf-8") as fh:
            fh.write(markdown(doc))


if __name__ == "__main__":
    main()
