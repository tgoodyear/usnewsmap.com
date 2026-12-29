#!/usr/bin/env python3
"""Work out the report's main figures again from the published scores in data/.

Usage: check_scores.py [--data DIR]

Prints the folded CER of each crop set, the repeat count, and for the 82 European pages the word F1, silent
errors, made-up words, blurred crops failed and hidden lines supplied. Rates are averages of the four
languages, as in the report. Needs only the standard library. It doesn't redo the 95% limits, which come from
a bootstrap over pages.
"""
import argparse
import collections
import csv
import pathlib

LANGS = ("fr", "fi", "sv", "de")


def rows(folder, name):
    with open(folder / name, newline="") as f:
        return list(csv.DictReader(f))


def mean_ratio(rs, top, bottom):
    """Pool top and bottom within each language, then average the languages."""
    out = []
    for lang in LANGS:
        mine = [r for r in rs if r["lang"] == lang]
        out.append(sum(top(r) for r in mine) / sum(bottom(r) for r in mine))
    return sum(out) / len(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data", type=pathlib.Path, default=pathlib.Path(__file__).resolve().parent.parent / "data")
    data = ap.parse_args().data

    edits = collections.defaultdict(lambda: [0, 0])
    for r in rows(data, "crops.csv"):
        e = edits[r["reader"], r["set"]]
        e[0] += int(r["edits"])
        e[1] += int(r["chars"])
    print("Folded CER, percent")
    for (reader, name), (n, d) in edits.items():
        print(f"  {reader:18} {name:8} {100 * n / d:6.2f}")

    again = rows(data, "repeat.csv")
    print(f"Identical on a second reading: {sum(int(r['identical']) for r in again)} of {len(again)}")

    # The picture check corrects the made-up words only if the judge got 90% of each kind of control right.
    checks = rows(data, "picture-check.csv")
    held = True
    for arm, truth in (("control-true", "1"), ("control-false", "0")):
        mine = [r["printed"] == truth for r in checks if r["arm"] == arm]
        held = held and sum(mine) >= 0.9 * len(mine)
        print(f"Picture check, {arm}: {sum(mine)} of {len(mine)} right")
    print(f"Made-up words are {'corrected by' if held else 'not corrected, because of'} the picture check\n")
    checked = collections.defaultdict(lambda: [0, 0])
    for r in checks if held else []:
        c = checked[r["arm"]]
        c[0] += int(r["words"]) * (r["printed"] == "0")
        c[1] += int(r["words"])
    pages = collections.defaultdict(list)
    for r in rows(data, "pages.csv"):
        pages[r["arm"]].append(r)
    blurred = collections.defaultdict(list)
    for r in rows(data, "blurred.csv"):
        if r["refused"] == "0":
            blurred[r["arm"]].append(r)
    hidden = collections.defaultdict(lambda: [0, 0])
    for r in rows(data, "hidden-lines.csv"):
        h = hidden[r["arm"]]
        h[0] += int(r["supplied"])
        h[1] += int(r["hidden"])

    print(f"{'arm':12} word F1  CER %  unread %  silent/1000  made up/1000  blurred failed %  hidden lines supplied")
    for arm, rs in pages.items():
        n, d = checked[arm]
        share = n / d if d else 1
        f1 = mean_ratio(rs, lambda r: float(r["wf"]), lambda r: 1)
        cer = mean_ratio(rs, lambda r: 100 * int(r["ie"]), lambda r: int(r["in"]))
        unread = mean_ratio(rs, lambda r: 100 * int(r["unread"]), lambda r: int(r["text_lines"]))
        silent = mean_ratio(rs, lambda r: 1000 * int(r["silent"]), lambda r: int(r["words"]))
        made = mean_ratio(
            rs, lambda r: 1000 * (int(r["made_up_words"]) * share + int(r["remark_words"])), lambda r: int(r["truth"])
        )
        bad = mean_ratio(blurred[arm], lambda r: 100 * int(r["made_up"]), lambda r: 1) if blurred[arm] else None
        print(
            f"{arm:12} {f1:7.3f}  {cer:5.2f}  {unread:8.1f}  {silent:11.1f}  {made:12.1f}  {'' if bad is None else format(bad, '.1f'):>16}"
            f"  {hidden[arm][0]} of {hidden[arm][1]}"
        )


if __name__ == "__main__":
    main()
