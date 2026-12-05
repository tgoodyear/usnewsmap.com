"""Watch a set built with --ours-readings (#2309): how its words settle, and the words where volunteers took our
reading although it is far from both other readings, which is where an invented word would show.

  curl -s 'https://check.usnewsmap.com/api/export?lang=it' > check-it.jsonl
  python3 ours_watch.py --export check-it.jsonl --tasks it/qwen/tasks.jsonl --set qwen-loc-v1 [--far 3] [--out watch.json]

--tasks is the build's tasks.jsonl, which stays on the build host: the export does not carry Tesseract's reading of a
word (`private.tess_word_text`) or the normalised readings, so they are joined in by task id. A settled task is read
as en_pick_analysis.verdict reads it: `a` or `b` is a win for that side's reader, and the other outcomes are counted.
A task settled as `bad_crop` (a build defect) is counted as such before anything else and is never a win.

A settled win for our reading is flagged when our normalised reading differs from both LoC's and Tesseract's by at
least --far edits (case ignored). Such a word was read by no other reader, so a person should look at its crop
(`word`, the clip key, under the build's clips/) and say whether it is printed there. In the canary, Qwen made 4 such
readings in 608 English words (3 invented real words and 1 misread, Miss as M1) and none in 83 Italian ones.
"""
import argparse
import json
import os
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import en_pick  # noqa: E402
import en_pick_analysis as an  # noqa: E402


def far(a: str, b: str) -> int:
    return en_pick.levenshtein(a.lower(), b.lower())


def watch(export: list, tasks: dict, set_name: str, far_at: int = 3) -> dict:
    rows = [r for r in export if r.get("set") == set_name]
    out, flagged, missing, matched_wins = Counter(), [], 0, 0
    reader = None
    for r in rows:
        if not r.get("settled"):
            out["unsettled"] += 1
            continue
        if r.get("outcome") == "bad_crop":  # checked first: verdict's stray-@ rule must not make a defect a win
            out["bad_crop"] += 1
            continue
        v = an.verdict(r)
        out[v] += 1
        t = tasks.get(r["id"])
        if t is None:
            missing += 1
            continue
        p = t["private"]
        reader = p["ours"]["reader"]
        if v != reader:
            continue
        matched_wins += 1
        n = p["normalised"]
        dl, dt = far(n[reader], n["loc"]), far(n[reader], n["tesseract"])
        if dl >= far_at and dt >= far_at:
            flagged.append({"id": r["id"], "word": t["word"], "ours": n[reader], "loc": n["loc"],
                            "tesseract": n["tesseract"], "edits_from_loc": dl, "edits_from_tesseract": dt})
    settled = sum(v for k, v in out.items() if k != "unsettled")
    return {"set": set_name, "reader": reader, "tasks": len(rows), "settled": settled,
            "outcomes": dict(sorted(out.items())), "tasks_missing_from_build": missing,
            "far": far_at, "ours_wins": out[reader] if reader else 0, "ours_wins_in_build": matched_wins,
            "ours_wins_far_from_both": len(flagged),
            # over the wins whose build row was found, the only ones that could be flagged
            "ours_wins_far_from_both_share": round(len(flagged) / matched_wins, 4) if matched_wins else None,
            "to_check": sorted(flagged, key=lambda f: f["id"])}


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--export", required=True, help="/api/export rows for the language")
    ap.add_argument("--tasks", required=True, help="the build's tasks.jsonl")
    ap.add_argument("--set", required=True)
    ap.add_argument("--far", type=int, default=3, help="edits from both other readings that flag a win (default 3)")
    ap.add_argument("--out", help="also write the report here")
    args = ap.parse_args(argv)
    export = list(en_pick.read_jsonl(args.export))
    tasks = {t["id"]: t for t in en_pick.read_jsonl(args.tasks)}
    if not all("ours" in t.get("private", {}) for t in tasks.values()):
        raise SystemExit(f"--tasks {args.tasks}: not a set built with --ours-readings")
    rep = watch(export, tasks, args.set, args.far)
    if rep["tasks_missing_from_build"]:
        print(f"warning: {rep['tasks_missing_from_build']} settled tasks are not in {args.tasks}; is it this set's "
              "build?", file=sys.stderr)
    text = json.dumps(rep, ensure_ascii=False, indent=1)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
