#!/usr/bin/env python3
"""Work out the report's error rates again from the published line scores in data/lines.csv.

Usage: check_scores.py [--data DIR]

Prints the pooled character error rate of the three models, all together and for each newspaper title. Needs
only the standard library. It doesn't redo the 95% intervals, which come from a bootstrap over titles.
"""
import argparse
import collections
import csv
import pathlib

MODELS = ("edits_stock", "edits_trained", "edits_trained_synthetic")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", type=pathlib.Path, default=pathlib.Path(__file__).resolve().parent.parent / "data")
    path = ap.parse_args().data / "lines.csv"

    total = collections.defaultdict(lambda: [0] * 4)
    pages, lines = set(), 0
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            for key in ("All titles", r["title"]):
                t = total[key]
                t[0] += int(r["chars"])
                for i, m in enumerate(MODELS, 1):
                    t[i] += int(r[m])
            pages.add(r["page"])
            lines += 1

    print(f"{len(pages)} pages, {len(total) - 1} titles, {lines:,} lines, {total['All titles'][0]:,} characters")
    print(f"{'':48} {'stock':>7} {'trained':>8} {'+ synthetic':>12}")
    for title, (chars, *edits) in total.items():
        a, b, c = (100 * e / chars for e in edits)
        print(f"{title:48} {a:6.2f}% {b:7.2f}% {c:11.2f}%")


if __name__ == "__main__":
    main()
