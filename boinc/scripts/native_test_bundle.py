#!/usr/bin/env python3
"""Make a container bundle's manifest into one that a native `usnm_ocr` build accepts.

    native_test_bundle.py --bundle ocr_bundle.json --build usnm_native_build.json --out NEW_OCR_BUNDLE_JSON

A native build reads only jobs whose `engine.image` is its own digest, the sha256 of its manifest
(docs/boinc/apps/native-ocr.md). The image is part of every job id, and the job ids make the bundle
id, so all of them change; the scans, the order and the rest of the engine don't. The `pages` file
is used as it is. For a run by hand in a version test: nothing is submitted, and the ids are in no
journal. compare_ocr_version.py --by-scan compares the output with the container's.

It first recomputes the ids the bundle came with, and refuses if they don't match: then this script
no longer hashes a job the way `Job::identity` in crates/usnm-ocr-contract/src/boinc.rs does.
"""
import argparse
import hashlib
import json
from pathlib import Path


def digest(value):
    return hashlib.sha256(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def job_id(job):
    m = job["message"]
    return digest([job["v"], m["page"], m["batch"], m["language"], m["reason"], m.get("score"),
                   job["batch_version"], job["scan"], job["engine"]])


def bundle_id(bundle):
    return digest([bundle["v"], [p["job"]["id"] for p in bundle["pages"]]])


def convert(bundle, image):
    if any(job_id(p["job"]) != p["job"]["id"] for p in bundle["pages"]) or bundle_id(bundle) != bundle["id"]:
        raise SystemExit("the bundle's own ids can't be recomputed; nothing written")
    for page in bundle["pages"]:
        page["job"]["engine"]["image"] = image
        page["job"]["id"] = job_id(page["job"])
    bundle["id"] = bundle_id(bundle)
    return bundle


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("bundle", "build", "out"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    a = parser.parse_args()
    image = "sha256:" + hashlib.sha256(a.build.read_bytes()).hexdigest()
    out = convert(json.loads(a.bundle.read_text()), image)
    a.out.write_text(json.dumps(out, separators=(",", ":"), ensure_ascii=False))
    print(json.dumps({"engine_image": image, "bundle_id": out["id"], "pages": len(out["pages"])}))


if __name__ == "__main__":
    main()
