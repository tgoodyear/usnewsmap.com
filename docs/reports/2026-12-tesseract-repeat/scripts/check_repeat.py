#!/usr/bin/env python3
"""Count how many of the 900 regions came out the same in both runs, from data/regions.csv.

Usage: check_repeat.py [--data DIR]

Prints the count for the text, the word boxes and the confidences, for all regions and for each language. Needs
only the standard library.
"""
import argparse
import collections
import csv
import pathlib

PARTS = ("text", "boxes", "confidences")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", type=pathlib.Path, default=pathlib.Path(__file__).resolve().parent.parent / "data")
    path = ap.parse_args().data / "regions.csv"

    total = collections.defaultdict(collections.Counter)
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            for key in ("all", r["language"]):
                t = total[key]
                t["regions"] += 1
                t["characters"] += int(r["characters_1"])
                t["words"] += int(r["words_1"])
                for p in PARTS:
                    t[p] += r[f"{p}_1"] == r[f"{p}_2"]

    print(f"{'language':9} {'regions':>7} {'characters':>10} {'words':>7}   same: {'text':>4} {'boxes':>6} {'confidences':>12}")
    for key, t in sorted(total.items(), key=lambda kv: -kv[1]["regions"]):
        print(f"{key:9} {t['regions']:7} {t['characters']:10} {t['words']:7}   {t['text']:10} {t['boxes']:6} {t['confidences']:12}")


if __name__ == "__main__":
    main()
