#!/usr/bin/env python3
"""Build the #2309 canary's crop dataset for `usnm-boinc qwen benchmark-stage --unscored`.

Reads a crop map (one JSON object a line: crop, key, w, h, sha256, uses, unit) and its crops
directory (<sha256(key)[:24]>.jpg), keeps the crops whose ids all start with one of the
--prefix languages, and writes to --out:

  manifest.jsonl  crop_id, crop_sha256, source_license NKC-1.0, source_url (the page on
                  Chronicling America), source_attribution, source_dataset, key, uses
  LICENSES/       the rightsstatements.org No Known Copyright statement
  crops.jsonl     crop_id, image, group, lang, for_scoring: true; no transcription
  crops/          each crop's JPEG, copied unchanged after its checksum is checked

The rows carry no reference text, so the root must be staged with --unscored (bridge step
qwen-benchmark-stage with QWEN_UNSCORED=1): collect then writes readings and coverage only.
Crops keep the crop map's order, so --bundle-size packs them as the map's units did.

  python3 scripts/ocr-bench/vt2309_canary_dataset.py --cropmap cropmap.jsonl \\
      --crops crops --out dataset --prefix en-read --prefix it
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import sys

# The language each id prefix reads in (ISO 639-3, as crops.jsonl's lang).
LANGS = {
    "chr": "chr",
    "de": "deu",
    "de-read": "deu",
    "en-read": "eng",
    "it": "ita",
    "pl": "pol",
    "sr": "srp",
    "yi": "yid",
}
LICENSE = "NKC-1.0"
ATTRIBUTION = "Library of Congress, Chronicling America"
NKC_TEXT = """No Known Copyright (NKC 1.0)
http://rightsstatements.org/vocab/NKC/1.0/

The organization that has made the Item available reasonably believes that the Item is not
restricted by copyright or related rights, but a conclusive determination could not be made.

The crops in this dataset are cut from newspaper page images published by the Library of
Congress on Chronicling America (https://chroniclingamerica.loc.gov/). They are redistributed
unchanged, without any reference transcription.
"""
CROP_ID = re.compile(r"^[a-z0-9-]{1,32}$")
PAGE = re.compile(r"([a-z]{0,3}\d{8,10})_(\d{4}-\d{2}-\d{2})_ed-(\d+)_seq-(\d+)")


def page_url(key):
    """The Chronicling America page a crop key names."""
    m = PAGE.search(key.rsplit("/", 1)[-1])
    if not m:
        raise ValueError(f"{key}: names no Chronicling America page")
    lccn, date, ed, seq = m.groups()
    return f"https://chroniclingamerica.loc.gov/lccn/{lccn}/{date}/ed-{ed}/seq-{seq}/"


def prefix_of(row):
    """The one language prefix of a crop map row's ids."""
    prefixes = {use[0].split("/", 1)[0] for use in row["uses"]}
    if len(prefixes) != 1:
        raise ValueError(f"{row['crop']}: ids of {len(prefixes)} languages: {sorted(prefixes)}")
    return prefixes.pop()


def build(cropmap, crops, out, prefixes, dataset):
    """Writes the dataset to `out` and returns the number of crops in it."""
    for p in prefixes:
        if p not in LANGS:
            raise ValueError(f"unknown language prefix {p!r}; known: {sorted(LANGS)}")
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", dataset):
        raise ValueError("--dataset must be 1-41 of [a-z0-9-]")
    if os.path.exists(out) and os.listdir(out):
        raise ValueError(f"{out} is not empty")
    os.makedirs(os.path.join(out, "crops"), exist_ok=True)
    os.makedirs(os.path.join(out, "LICENSES"), exist_ok=True)
    with open(os.path.join(out, "LICENSES", f"{LICENSE}.txt"), "w") as f:
        f.write(NKC_TEXT)
    manifest, rows, seen = [], [], set()
    with open(cropmap) as f:
        for line in f:
            if not line.strip():
                continue
            row = json.loads(line)
            prefix = prefix_of(row)
            if prefix not in prefixes:
                continue
            crop_id = row["crop"].split(":", 1)[0]
            if not CROP_ID.match(crop_id):
                raise ValueError(f"{row['crop']}: crop id must be 1-32 of [a-z0-9-]")
            if crop_id in seen:
                raise ValueError(f"{crop_id}: duplicate crop")
            seen.add(crop_id)
            name = hashlib.sha256(row["key"].encode()).hexdigest()[:24] + ".jpg"
            with open(os.path.join(crops, name), "rb") as img:
                data = img.read()
            if hashlib.sha256(data).hexdigest() != row["sha256"]:
                raise ValueError(f"{crop_id}: {name} differs from the crop map's checksum")
            with open(os.path.join(out, "crops", name), "wb") as dst:
                dst.write(data)
            manifest.append({
                "crop_id": crop_id,
                "crop_sha256": row["sha256"],
                "source_license": LICENSE,
                "source_url": page_url(row["key"]),
                "source_attribution": ATTRIBUTION,
                "source_dataset": dataset,
                "key": row["key"],
                "uses": row["uses"],
            })
            rows.append({
                "crop_id": crop_id,
                "image": f"crops/{name}",
                "group": prefix,
                "lang": LANGS[prefix],
                "for_scoring": True,
            })
    if not rows:
        raise ValueError(f"no crops with prefix {', '.join(prefixes)}")
    for path, items in (("manifest.jsonl", manifest), ("crops.jsonl", rows)):
        with open(os.path.join(out, path), "w") as f:
            for item in items:
                f.write(json.dumps(item, sort_keys=True) + "\n")
    return len(rows)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cropmap", required=True, help="crop map JSONL")
    ap.add_argument("--crops", required=True, help="directory of <sha256(key)[:24]>.jpg crops")
    ap.add_argument("--out", required=True, help="new or empty output directory")
    ap.add_argument("--prefix", action="append", required=True,
                    help="language prefix to keep (repeat), e.g. en-read, it")
    ap.add_argument("--dataset", default="vt2309-canary", help="source_dataset (default vt2309-canary)")
    args = ap.parse_args(argv)
    try:
        n = build(args.cropmap, args.crops, args.out, args.prefix, args.dataset)
    except (ValueError, OSError, KeyError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"{n} crops written to {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
