"""Pages and OCR reads per language, for the OCR dashboard's language table (ocr.usnewsmap.com).

A page's language is its title's first-listed catalog language (titles.json of the release), so every page
counts once and the rows add up to the release's pages. A bilingual title counts under its first language only.

Reads of a page: LoC's OCR (one read, except a Japanese-OCR target LoC has no text for, `loc_text` "missing"),
plus each distinct reading of ours imported to the lake: curated/ocr-local/pages (Tesseract and the other local and
BOINC engines) and curated/ocr-ja/pages, one per distinct (engine, text sha256) with text_status "ok". Readings
not imported to the lake (BOINC VLM results still in hand-off, study runs) are not counted.

  python3 language_reads.py --release /data/lake/reference/pages-v20261120-1 --lake /data/lake/curated \
    --out language-reads.json [--markdown language-reads.md]

The JSON is what the OCR dashboard reads (its --languages setting) and serves at /api/languages.json. Needs pyarrow.
"""
import argparse
import collections
import datetime
import glob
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
COLUMNS = ["doc_id", "lccn", "ocr_engine", "text_sha256", "text_status"]


def _read_one(f):
    import pyarrow.parquet as pq

    t = pq.read_table(f, columns=COLUMNS).to_pydict()
    return [(doc, (eng or "", bytes(sha) if sha is not None else b""))
            for doc, eng, sha, st in zip(t["doc_id"], t["ocr_engine"], t["text_sha256"], t["text_status"])
            if st == "ok"]


def our_reads(dirs, jobs=16):
    """doc_id -> set of (engine, sha256) over every parquet file under dirs, read `jobs` files at a time
    (over NFS the time is in opening files, not in reading them)."""
    from concurrent.futures import ThreadPoolExecutor

    files = [f for d in dirs for f in glob.glob(os.path.join(d, "**", "*.parquet"), recursive=True)]
    reads = collections.defaultdict(set)
    with ThreadPoolExecutor(max_workers=jobs) as ex:
        for rows in ex.map(_read_one, files, chunksize=1):
            for doc, key in rows:
                reads[doc].add(key)
    return reads


def loc_missing(ja_dir):
    """doc ids of the Japanese-OCR targets LoC has no text for."""
    out = set()
    for f in glob.glob(os.path.join(ja_dir, "targets*.jsonl")):
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                r = json.loads(line)
                if r.get("loc_text") == "missing":
                    out.add(r["doc_id"])
    return out


def build(titles, title_pages, title_dates, reads, missing, release, now):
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
    for r in sorted(rows.values(), key=lambda r: -r["pages"]):
        reads_total = r["loc_reads"] + r["our_reads"]
        out.append({**r, "reads_per_page": round(reads_total / r["pages"], 4) if r["pages"] else None,
                    "first_year": int(r["first"][:4]) if r["first"] else None,
                    "last_year": int(r["last"][:4]) if r["last"] else None})
    return {"schema": SCHEMA, "generated_at": now, "release": release, "languages": out}


def markdown(doc) -> str:
    lines = [f"Release `{doc['release']}`, generated {doc['generated_at']}.", "",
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

    reads = our_reads([os.path.join(a.lake, "ocr-local", "pages"), os.path.join(a.lake, "ocr-ja", "pages")], a.jobs)
    missing = loc_missing(os.path.join(a.lake, "ocr-ja"))
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    doc = build(load("titles.json"), load("title_pages.json"), load("title_dates.json"), reads, missing,
                os.path.basename(os.path.normpath(a.release)), now)
    tmp = a.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1)
    os.replace(tmp, a.out)
    if a.markdown:
        with open(a.markdown, "w", encoding="utf-8") as fh:
            fh.write(markdown(doc))


if __name__ == "__main__":
    main()
