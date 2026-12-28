#!/usr/bin/env python3
"""Compare what a new `usnm_ocr` version wrote for a bundle with what a released version wrote.

    compare_ocr_version.py --baseline OLD_RESULTS_JSON OLD_TEXTS OLD_LAYOUTS --new NEW_RESULTS_JSON NEW_TEXTS NEW_LAYOUTS
    compare_ocr_version.py --baseline ... --by-scan --new ...
    compare_ocr_version.py --baseline ... --new-page RESULT_JSON TEXT LAYOUT [--new-page ...]

A native build's jobs name the build, so their ids differ from the container's for the same pages.
--by-scan matches the pages by their scan's sha256 and doesn't compare the bundle ids. --new-page
does the same for single-page jobs, one option for each page of the baseline.

It belongs in boinc/scripts, beside the modules it imports. Exit status: 0 PASS, 1 FAIL,
2 REVIEW (someone reads the listed pages). The rules:

FAIL
- A text or layout doesn't match the sha256 in results.json, or the pages overlap or run past the file.
- A page is in the results twice, or a layout can't be read.
- The bundle id, the set of pages, a page's scan or a page's outcome differs from the baseline.
- The engine differs in anything but the image digest: Tesseract version, profile, models, psm, dpi.
- The mean text difference over the bundle is above MEAN_CER.
REVIEW
- One page's text differs by more than PAGE_CER.
- On one page, more than WORDS of the words are missing or added, or more than BOXES of the words
  both have moved by over PIXELS.
PASS otherwise. Output needn't be byte-identical: the same Tesseract can read a noisy line
differently on another CPU type (docs/boinc/apps/native-ocr.md), so the identical pages are only counted.

The image digest in results.json is the one the job names, not evidence of the worker that ran: a
test job made from an old bundle names the old worker. The result's app version shows which one ran.

Text difference is the edit distance over the baseline's length, both in the form the import stores.
"""
import argparse
from difflib import SequenceMatcher
import hashlib
import json
from pathlib import Path
import sys
import xml.etree.ElementTree as ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parent))
from native_ocr_parity import distance  # noqa: E402
from ocr_stored_form import comparable  # noqa: E402

MEAN_CER, PAGE_CER, WORDS, BOXES, PIXELS = 0.005, 0.02, 0.02, 0.02, 3
ENGINE = ("version", "profile", "models", "psm", "dpi")


def load(results, texts, layouts, by_scan):
    """Each page by job id or scan, with its text and layout bytes, and what is wrong with the files."""
    doc, blobs, wrong = json.loads(Path(results).read_text()), {}, []
    blobs["text"], blobs["alto"] = Path(texts).read_bytes(), Path(layouts).read_bytes()
    pages, ends = {}, {"text": 0, "alto": 0}
    if by_scan:
        for p in doc["pages"]:
            p["key"] = (p.get("result") or {}).get("scan_sha256") or p["job_id"]
    for p in doc["pages"]:
        page = {"outcome": p["outcome"], "result": p.get("result") or {}}
        for kind in ("text", "alto"):
            if not p.get(kind):
                continue
            start, size = p[kind]["offset"], p[kind]["bytes"]
            data = blobs[kind][start:start + size]
            if start < ends[kind] or len(data) != size:
                wrong.append(f"{p['job_id'][:12]}: {kind} is outside its place in the file")
            if hashlib.sha256(data).hexdigest() != page["result"].get(f"{kind}_sha256"):
                wrong.append(f"{p['job_id'][:12]}: {kind} doesn't match its sha256")
            ends[kind], page[kind] = start + size, data
        if p["outcome"] == "ok" and not ("text" in page and "alto" in page):
            wrong.append(f"{p['job_id'][:12]}: ok without a text and a layout")
        add(pages, p.get("key", p["job_id"]), page, wrong)
    return doc["bundle_id"], pages, wrong


def add(pages, key, page, wrong):
    if key in pages:
        wrong.append(f"{key[:12]}: the page is there twice")
    pages[key] = page


def load_pages(files):
    """What `load` gives, from the three files of each single-page job. Such a job has no output unless it succeeded."""
    pages, wrong = {}, []
    for result, text, layout in files:
        page = {"outcome": "ok", "result": json.loads(Path(result).read_text()),
                "text": Path(text).read_bytes(), "alto": Path(layout).read_bytes()}
        key = page["result"]["scan_sha256"]
        for kind in ("text", "alto"):
            if hashlib.sha256(page[kind]).hexdigest() != page["result"].get(f"{kind}_sha256"):
                wrong.append(f"{key[:12]}: {kind} doesn't match its sha256")
        add(pages, key, page, wrong)
    return None, pages, wrong


def words(alto):
    """Each word of a layout with its box. Raises ValueError for a layout that can't be read."""
    out = []
    try:
        for e in ElementTree.fromstring(alto).iter():
            if e.tag.rsplit("}", 1)[-1] == "String":
                out.append((e.attrib["CONTENT"], tuple(float(e.attrib[k]) for k in ("HPOS", "VPOS", "WIDTH", "HEIGHT"))))
    except (ElementTree.ParseError, KeyError) as error:
        raise ValueError(f"layout can't be read: {error!r}") from error
    return out


def compare(baseline, new=None, by_scan=False, new_pages=None):
    """`new` is a bundle's three files; or `new_pages` the three files of each single-page job."""
    fail, review, rows = [], [], []
    by_scan = by_scan or bool(new_pages)
    old_id, old, old_wrong = load(*baseline, by_scan)
    new_id, now, new_wrong = load_pages(new_pages) if new_pages else load(*new, by_scan)
    fail += [f"baseline {w}" for w in old_wrong] + [f"new {w}" for w in new_wrong]
    if not by_scan and old_id != new_id:
        fail.append("not the same bundle")
    if set(old) != set(now):
        fail.append(f"pages missing: {len(set(old) - set(now))}, added: {len(set(now) - set(old))}")
    for job in [j for j in old if j in now]:
        a, b, name = old[job], now[job], job[:12]
        if a["outcome"] != b["outcome"]:
            fail.append(f"{name}: outcome {a['outcome']} became {b['outcome']}")
            continue
        if a["result"].get("scan_sha256") != b["result"].get("scan_sha256"):
            fail.append(f"{name}: another scan")
        ea, eb = a["result"].get("engine", {}), b["result"].get("engine", {})
        changed = [k for k in ENGINE if ea.get(k) != eb.get(k)]
        if changed:
            fail.append(f"{name}: engine changed in {', '.join(changed)}")
        if not all(k in p for p in (a, b) for k in ("text", "alto")):
            continue
        # The language isn't in the results, and the profile decides the same thing for eng.
        ta, tb = comparable(a["text"].decode(), b["text"].decode(), ea.get("profile", ""), "")
        cer = 0.0 if ta == tb else distance(tb, ta) / max(len(ta), 1)
        try:
            wa, wb = words(a["alto"]), words(b["alto"])
        except ValueError as error:
            fail.append(f"{name}: {error}")
            continue
        same = moved = 0
        for x, y, n in SequenceMatcher(None, [w for w, _ in wa], [w for w, _ in wb], False).get_matching_blocks():
            for (_, p), (_, q) in zip(wa[x:x + n], wb[y:y + n]):
                same += 1
                moved += any(abs(i - j) > PIXELS for i, j in zip(p, q))
        lost = 1 - same / max(len(wa), len(wb)) if wa or wb else 0.0
        shifted = moved / max(same, 1)
        rows.append({"page": name, "identical": a["text"] == b["text"], "cer": round(cer, 5),
                     "words": [len(wa), len(wb)], "words_changed": round(lost, 5),
                     "boxes_moved": round(shifted, 5), "seconds": [r["result"].get("elapsed_ms", 0) / 1000 for r in (a, b)]})
        if cer > PAGE_CER or lost > WORDS or shifted > BOXES:
            review.append(f"{name}: text {cer:.2%}, words {lost:.2%}, boxes {shifted:.2%}")
    mean = sum(r["cer"] for r in rows) / len(rows) if rows else 0.0
    if not rows:
        fail.append("no page to compare")
    if mean > MEAN_CER:
        fail.append(f"mean text difference {mean:.2%}")
    return {"verdict": "FAIL" if fail else "REVIEW" if review else "PASS", "pages": len(rows),
            "identical_text": sum(r["identical"] for r in rows), "mean_cer": round(mean, 5),
            "fail": fail, "review": review, "rows": rows}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    files = ("RESULTS", "TEXTS", "LAYOUTS")
    parser.add_argument("--baseline", nargs=3, metavar=files, required=True)
    new = parser.add_mutually_exclusive_group(required=True)
    new.add_argument("--new", nargs=3, metavar=files)
    new.add_argument("--new-page", nargs=3, metavar=("RESULT", "TEXT", "LAYOUT"), action="append")
    parser.add_argument("--by-scan", action="store_true")
    a = parser.parse_args()
    out = compare(a.baseline, a.new, a.by_scan, a.new_page)
    print(json.dumps(out, indent=1))
    return {"PASS": 0, "FAIL": 1, "REVIEW": 2}[out["verdict"]]


if __name__ == "__main__":
    sys.exit(main())
