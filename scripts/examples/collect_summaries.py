#!/usr/bin/env python3
"""Check the examples' written summaries and store them for the site.

Reads one JSON file per example from --summaries (`id`, `summary`, which is
null when the pages don't support one, and `pages_used`), checks each against
the rules in SUMMARIES.md that a script can check, and writes
crates/usnm-api/src/site/example_summaries.json. Each entry keeps the
example's `aggregate` query, so the site stops showing a summary once the
example searches for something else. Any failed check writes nothing.

    python3 scripts/examples/collect_summaries.py --samples DIR --summaries DIR
"""

import argparse
import json
import pathlib
import re
import sys
import urllib.parse

REPO = pathlib.Path(__file__).resolve().parents[2]
OUT = REPO / "crates/usnm-api/src/site/example_summaries.json"
WORDS = range(40, 121)


def problems(text):
    """What is wrong with a summary's form."""
    found = []
    words = len(text.split())
    if words not in WORDS:
        found.append(f"{words} words")
    if re.search("[–—]", text):
        found.append("a dash used as punctuation")
    if re.search(r"\bOCR\b|\bsampl(?:e|ed|ing)\b|[<>\n]", text):
        found.append("mentions the sampling, or has markup")
    return found


def collect(examples, samples, summaries):
    """The entries to store, and every problem found."""
    entries, bad = {}, []
    by_id = {e["id"]: e for e in examples}
    for path in sorted(summaries.glob("*.json")):
        written = json.loads(path.read_text())
        name = path.stem
        if written.get("id") != name or name not in by_id:
            bad.append(f"{name}: not an example, or the file holds another id")
            continue
        if written["summary"] is None:
            continue
        sample = json.loads((samples / path.name).read_text())
        aggregate = by_id[name]["aggregate"]
        if sample["query"] != dict(urllib.parse.parse_qsl(aggregate)):
            bad.append(f"{name}: the example's query changed after its pages were sampled")
        bad += [f"{name}: {p}" for p in problems(written["summary"])]
        entries[name] = {
            "aggregate": aggregate,
            "pages": len(sample["pages"]),
            "summary": written["summary"],
        }
    return entries, bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", required=True, type=pathlib.Path)
    ap.add_argument("--summaries", required=True, type=pathlib.Path)
    args = ap.parse_args()
    examples = json.loads((REPO / "web/src/examples.json").read_text())
    entries, bad = collect(examples, args.samples, args.summaries)
    if bad or not entries:
        sys.exit("\n".join(bad) or "no summaries found")
    OUT.write_text(json.dumps(entries, ensure_ascii=False, indent=1, sort_keys=True) + "\n")
    print(f"{len(entries)} summaries")


if __name__ == "__main__":
    main()
