#!/usr/bin/env python3
"""Compare what a new `usnm_ocr` version wrote for a bundle with what a released version wrote.

    compare_ocr_version.py --baseline OLD_RESULTS_JSON OLD_TEXTS OLD_LAYOUTS --new NEW_RESULTS_JSON NEW_TEXTS NEW_LAYOUTS

It belongs in boinc/scripts, beside the modules it imports. Exit status: 0 PASS, 1 FAIL,
2 REVIEW (someone reads the listed pages). The rules:

FAIL
- A text or layout doesn't match the sha256 in results.json, or the pages overlap or run past the file.
- The bundle id, the set of pages, a page's scan or a page's outcome differs from the baseline.
- The engine differs in anything but the image digest: Tesseract version, profile, models, psm, dpi.
- With --image, a page was read by another worker image than the one given.
- The mean text difference over the bundle is above MEAN_CER.
REVIEW
- One page's text differs by more than PAGE_CER.
- On one page, more than WORDS of the words are missing or added, or more than BOXES of the words
  both have moved by over PIXELS.
PASS otherwise. Output needn't be byte-identical: the same Tesseract can read a noisy line
differently on another CPU type (docs/boinc/apps/native-ocr.md), so the identical pages are only counted.

Text difference is the edit distance over the baseline's length, both in the form the import stores.
"""
import argparse
from difflib import SequenceMatcher
import hashlib
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from native_ocr_parity import distance  # noqa: E402
from ocr_stored_form import comparable  # noqa: E402

MEAN_CER, PAGE_CER, WORDS, BOXES, PIXELS = 0.005, 0.02, 0.02, 0.02, 3
ENGINE = ("version", "profile", "models", "psm", "dpi")
STRING = re.compile(rb"<String\b[^>]*>")


def load(results, texts, layouts):
    """Each page by job id, with its text and layout bytes, and what is wrong with the files."""
    doc, blobs, wrong = json.loads(Path(results).read_text()), {}, []
    blobs["text"], blobs["alto"] = Path(texts).read_bytes(), Path(layouts).read_bytes()
    pages, ends = {}, {"text": 0, "alto": 0}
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
        pages[p["job_id"]] = page
    return doc["bundle_id"], pages, wrong


def words(alto):
    out = []
    for tag in STRING.findall(alto):
        a = dict(re.findall(rb'(\w+)="([^"]*)"', tag))
        out.append((a[b"CONTENT"], tuple(float(a[k]) for k in (b"HPOS", b"VPOS", b"WIDTH", b"HEIGHT"))))
    return out


def compare(baseline, new, image=None):
    fail, review, rows = [], [], []
    (old_id, old, old_wrong), (new_id, now, new_wrong) = load(*baseline), load(*new)
    fail += [f"baseline {w}" for w in old_wrong] + [f"new {w}" for w in new_wrong]
    if old_id != new_id:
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
        if image and b["outcome"] == "ok" and eb.get("image") != image:
            fail.append(f"{name}: read by {eb.get('image')}")
        if not all(k in p for p in (a, b) for k in ("text", "alto")):
            continue
        # The language isn't in the results, and the profile decides the same thing for eng.
        ta, tb = comparable(a["text"].decode(), b["text"].decode(), ea.get("profile", ""), "")
        cer = 0.0 if ta == tb else distance(tb, ta) / max(len(ta), 1)
        wa, wb = words(a["alto"]), words(b["alto"])
        same = moved = 0
        for x, y, n in SequenceMatcher(None, [w for w, _ in wa], [w for w, _ in wb], False).get_matching_blocks():
            for (_, p), (_, q) in zip(wa[x:x + n], wb[y:y + n]):
                same += 1
                moved += any(abs(i - j) > PIXELS for i, j in zip(p, q))
        lost = 1 - same / max(len(wa), len(wb), 1)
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
    parser.add_argument("--new", nargs=3, metavar=files, required=True)
    parser.add_argument("--image", help="sha256:... of the worker image the new version must have used")
    a = parser.parse_args()
    out = compare(a.baseline, a.new, a.image)
    print(json.dumps(out, indent=1))
    return {"PASS": 0, "FAIL": 1, "REVIEW": 2}[out["verdict"]]


if __name__ == "__main__":
    sys.exit(main())
