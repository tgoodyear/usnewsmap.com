"""Pages and OCR reads per language, for the OCR dashboard's language table (ocr.usnewsmap.com).

A page counts under each of its languages: the languages the release detected on it (`page_language_baselines.json`,
and `page_languages.json` for the pages whose languages differ from their title's), so a bilingual page counts under
both and the rows add up to more than the release's pages. A release built without page languages has neither file;
its pages then take their title's catalog languages (`language_baselines.json`). The JSON's `counted_by` says which.

Reads of a page: LoC's OCR (one read where LoC has text), plus each distinct reading of ours in the files the release
itself read: `ocr_local.json`'s `inputs` (curated/ocr-local/pages: Tesseract and the other local and BOINC engines)
and `ocr_ja.json`'s `parts` (curated/ocr-ja/pages), rows from the release's batches only (manifest.json
`built_from.batches`), one per distinct (engine, text sha256) with text_status "ok". Pages and reads thus describe
the same release: a reading imported after it counts from the next release. Readings held from publication (a
revoked engine, a gate) still count, as readings we have. LoC has no text for a Japanese part row with `loc_text`
"missing", unless another batch of the release has the page with text; the receipt doesn't name those, so the table
reports how many there can be (`loc_text_uncertain`: marked pages less the release's `added_to_baselines`). A
release that carried pages of ours forward from an earlier one is refused, since its `inputs` list only what it read.

Line readings: pages with at least one check.usnewsmap.com task whose readings include one of ours (a reader in
OUR_READERS; for a blind set's unsettled task, its set's settled readers), from the site's public CC0 export
(`--check-site`). Those are readings of single lines or
words, made to build volunteer tasks (the Yiddish `yidj2` lines, for one), not whole-page readings, so they are a
separate column and add nothing to the read counts. Without `--check-site` the column is left empty.

  python3 language_reads.py --release /data/lake/reference/pages-v20261120-1 --lake /data/lake/curated \
    --out language-reads.json [--markdown language-reads.md] [--check-site https://check.usnewsmap.com]

The JSON is what the OCR dashboard reads (its --languages setting) and serves at /api/languages.json. Needs pyarrow.
"""
import argparse
import collections
import datetime
import json
import http.client
import os
import sys
import urllib.request

SCHEMA = 1
EPOCH = datetime.date(1700, 1, 1)  # usnm_core::time::epoch: baselines count by day number from it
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


def page_key(doc_id):
    """`lccn_date_ed-N_seq-N` -> (lccn, date, edition, seq)."""
    lccn, date, ed, seq = doc_id.split("_")
    return lccn, date, int(ed.split("-")[1]), int(seq.split("-")[1])


def moved_sets(page_languages):
    """(lccn, date, edition, seq) -> its language set, for pages whose set differs from their title's."""
    out = {}
    for titles in ((page_languages or {}).get("batches") or {}).values():
        for lccn, sets in titles.items():
            for key, dates in sets.items():
                langs = tuple(key.split("_"))
                for date, pages in dates.items():
                    for ed, seq in pages:
                        out[(lccn, date, ed, seq)] = langs
    return out


def build(titles, baselines, reads, missing, release, now, loc_added=None, moves=None, line_pages=None,
          counted_by="page_language", title_dates=None):
    """`baselines` is page_language_baselines.json (or language_baselines.json): pages by language set, place and day.
    `line_pages` is the set of page keys with a check-site line reading of ours, or None when not looked up."""
    title_set = {t["lccn"]: tuple(sorted(set(t["languages"]))) for t in titles}
    moves = moves or {}

    def langs_of(key):
        return moves.get(key) or title_set.get(key[0]) or ()

    rows = {}

    def row(code):
        return rows.setdefault(code, {"code": code, "language": NAMES.get(code, code), "pages": 0, "loc_reads": 0,
                                      "our_reads": 0, "pages_multi": 0, "line_pages": 0 if line_pages is not None else None,
                                      "first_day": None, "last_day": None})

    for st in baselines["sets"]:
        n, first, last = 0, None, None
        for days in st["baselines"].values():
            for day, c in days:
                if c > 0:
                    n += c
                    first = day if first is None else min(first, day)
                    last = day if last is None else max(last, day)
        for code in sorted(set(st["languages"])):
            r = row(code)
            r["pages"] += n
            r["loc_reads"] += n
            if first is not None:
                r["first_day"] = first if r["first_day"] is None else min(r["first_day"], first)
                r["last_day"] = last if r["last_day"] is None else max(r["last_day"], last)
    for doc in missing:
        for code in langs_of(page_key(doc)):
            if code in rows:
                rows[code]["loc_reads"] -= 1
    for doc, rs in reads.items():
        multi = len(rs) + (0 if doc in missing else 1) > 1
        for code in langs_of(page_key(doc)):
            if code in rows:
                rows[code]["our_reads"] += len(rs)
                rows[code]["pages_multi"] += multi
    # The release lists no pages one by one; a check-site page counts only if its title is in the release and
    # its date is within the title's first and last page there (title_dates.json).
    def in_release(key):
        d = (title_dates or {}).get(key[0])
        return key[0] in title_set and (title_dates is None or (d and d["first"] <= key[1] <= d["last"]))

    for key in filter(in_release, line_pages or ()):
        for code in langs_of(key):
            if code in rows:
                rows[code]["line_pages"] += 1
    for r in rows.values():
        if r["loc_reads"] < 0 or r["pages_multi"] > r["pages"] or (r["line_pages"] or 0) > r["pages"]:
            raise ValueError(f"{r['code']}: readings of pages the release doesn't count (loc_reads {r['loc_reads']}, "
                             f"pages_multi {r['pages_multi']}, line_pages {r['line_pages']} of {r['pages']})")

    def year(day):
        return (EPOCH + datetime.timedelta(days=day)).year if day is not None else None

    titles_with = collections.Counter(c for langs in title_set.values() for c in langs)
    out = []
    for r in sorted(rows.values(), key=lambda r: (-r["pages"], r["code"])):
        if not r["pages"]:
            continue
        reads_total = r["loc_reads"] + r["our_reads"]
        out.append({k: v for k, v in r.items() if k not in ("first_day", "last_day")} | {"titles": titles_with[r["code"]],
            "reads_per_page": round(reads_total / r["pages"], 4),
            "first_year": year(r["first_day"]), "last_year": year(r["last_day"])})
    # A page marked missing can have LoC text from another batch of the release, which then counts it
    # with that text: the release adds only the rest (`added_to_baselines`). The receipt doesn't say which
    # pages those are, so the difference is reported, not resolved.
    uncertain = max(0, len(missing) - loc_added) if loc_added is not None else None
    return {"schema": SCHEMA, "generated_at": now, "release": release, "counted_by": counted_by,
            "loc_text_uncertain": uncertain, "languages": out}


# Check-site reader names that are OCR of ours. Others are LoC (`loc`) or not OCR at all: Cherokee's New Testament
# text (`reference`), spelling and letter variants made for a task (`word_list`, `confusion`, `na`, `nah`), and
# chr-rare's `ocr`, which doesn't say whose OCR it is. A new engine's name goes here when its tasks are loaded.
OUR_READERS = {"tesseract", "yidj2", "chr_phoenix", "xiaomi", "qwen"}


def line_pages_from_exports(exports):
    """Page keys with a task that shows a reading of ours. `exports` yields the export rows of every language.
    A blind set hides `a_is` and `b_is` until a task settles; such a task counts when its set's settled tasks
    show a reader of ours (a blind set pairs the same two readers throughout). A page id that isn't a
    Chronicling America page (`lccn/date/ed-N/seq-N`), or a task without both readings, is left out."""
    rows = [t for t in exports if t.get("a") and t.get("b")]
    revealed = collections.defaultdict(set)
    for t in rows:
        revealed[(t.get("lang"), t.get("set"))] |= {t.get("a_is"), t.get("b_is")} - {None}
    pages = set()
    for t in rows:
        readers = {t.get("a_is"), t.get("b_is")} - {None}
        if not readers:
            readers = revealed[(t.get("lang"), t.get("set"))]
        parts = (t.get("page") or "").split("/")
        if not readers & OUR_READERS or len(parts) != 4 or not parts[2].startswith("ed-") or not parts[3].startswith("seq-"):
            continue
        try:
            pages.add((parts[0], parts[1], int(parts[2][3:]), int(parts[3][4:])))
        except ValueError:
            continue
    return pages


def check_line_pages(base, timeout=120):
    """line_pages_from_exports over every language the check site lists."""
    def get(path):
        req = urllib.request.Request(base.rstrip("/") + path, headers={"user-agent": "usnm-language-reads"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.read().decode("utf-8")

    def exports():
        for lang in json.loads(get("/api/languages")):
            for line in get(f"/api/export?lang={lang['code']}").splitlines():
                if line.strip():
                    yield {**json.loads(line), "lang": lang["code"]}

    return line_pages_from_exports(exports())


def markdown(doc) -> str:
    note = (f" Up to {doc['loc_text_uncertain']:,} Japanese-OCR pages marked without LoC text may have it from another"
            " batch; their LoC read is not counted." if doc.get("loc_text_uncertain") else "")
    basis = ("Each page counts under each language detected on it, so the rows add up to more than the pages."
             if doc.get("counted_by") == "page_language" else "Each page counts under each of its title's catalog languages.")
    lines = [f"Release `{doc['release']}`, generated {doc['generated_at']}. {basis}{note}", "",
             "| Language | Pages | Pages with >1 OCR read | Avg OCR reads per page | Pages with check-site line readings | First year | Last year |",
             "|---|---:|---:|---:|---:|---:|---:|"]
    for r in doc["languages"]:
        rpp = f"{r['reads_per_page']:.3f}" if r["reads_per_page"] is not None else ""
        lp = f"{r['line_pages']:,}" if r.get("line_pages") is not None else ""
        lines.append(f"| {r['language']} | {r['pages']:,} | {r['pages_multi']:,} | {rpp} | {lp} | "
                     f"{r['first_year'] or ''} | {r['last_year'] or ''} |")
    return "\n".join(lines) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--release", required=True, help="the release's reference folder (titles.json, page_language_baselines.json, page_languages.json)")
    ap.add_argument("--lake", required=True, help="the lake's curated folder (ocr-local/pages, ocr-ja)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--markdown")
    ap.add_argument("--jobs", type=int, default=16, help="files read at once")
    ap.add_argument("--check-site", help="the check site to count line readings from, e.g. https://check.usnewsmap.com")
    a = ap.parse_args()

    def load(name):
        with open(os.path.join(a.release, name), encoding="utf-8") as fh:
            return json.load(fh)

    files, loc_added = release_files(a.release, a.lake)
    reads, missing = our_reads(files, a.jobs, release_batches(a.release))
    if os.path.exists(os.path.join(a.release, "page_language_baselines.json")):
        baselines, counted_by = load("page_language_baselines.json"), "page_language"
        moves = moved_sets(load("page_languages.json")) if os.path.exists(os.path.join(a.release, "page_languages.json")) else {}
    else:
        baselines, counted_by, moves = load("language_baselines.json"), "title_language", {}
    line_pages = None
    if a.check_site:
        try:
            line_pages = check_line_pages(a.check_site)
        except (OSError, ValueError, http.client.HTTPException) as e:  # unreachable, or an export cut short: column empty
            print(f"warning: no line readings from {a.check_site}: {e}", file=sys.stderr)
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    doc = build(load("titles.json"), baselines, reads, missing, os.path.basename(os.path.normpath(a.release)), now,
                loc_added, moves, line_pages, counted_by, load("title_dates.json"))
    tmp = a.out + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1)
    os.replace(tmp, a.out)
    if a.markdown:
        with open(a.markdown, "w", encoding="utf-8") as fh:
            fh.write(markdown(doc))


if __name__ == "__main__":
    main()
