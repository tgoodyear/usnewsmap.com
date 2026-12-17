"""Xiaomi's win rate against LoC from check.usnewsmap.com's settled picks (#1867).

  curl -s 'https://check.usnewsmap.com/api/export?lang=en' > check-en.jsonl
  python3 en_pick_analysis.py --export check-en.jsonl [--set xiaomi-loc-v1] [--calibration-set cal-v1] [--reps 2000] [--seed 1]
      [--truth-corrections ../gold-corrections/a4-2509.jsonl]

The reading compared with LoC is whichever the rows name in a_is and b_is: `xiaomi` (#1867) or `tesseract` (en-read,
#2122); keys in the report use that name. Reads /api/export rows (a_is, b_is and truth are there once a task settles). A settled task whose outcome is `a` or `b`
is a win for the reading that side is, unless a reading has an @ touching a letter (plainly wrong: the other wins); `neither`, `unsure`, `notext` and `disputed` are counted and left out of the win rate.
A task settled as `bad_crop` (its box was a build defect) is no evidence about either reading: it is in no figure but
`left_out_build_defect`, and should be rebuilt (bad_crops.py lists them).
The win rate is Xiaomi wins / (Xiaomi wins + LoC wins), with a page-clustered bootstrap interval (pages are
resampled with replacement, --reps times), overall and by decade and by damage band. With --calibration-set, the
tasks of that set carry a human truth (`xiaomi` or `tesseract`, `loc`, or `neither`) and the report gives how often the verdict
matches it, overall and by truth, and the win rate the truth gives on the same tasks.

With --truth-corrections (JSON lines: `id`, `action` `change` with `truth`, or `drop`), the calibration report is
given twice: under the exported truth (`calibration`) and with the corrections applied (`calibration_corrected`,
dropped tasks left out). The export is never changed; corrections that name no exported row are counted.
"""
import argparse
import importlib.util
import json
import os
import random
from collections import Counter, defaultdict

_spec = importlib.util.spec_from_file_location("build_tasks", os.path.join(os.path.dirname(os.path.abspath(__file__)), "build_tasks.py"))
bt = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bt)


def verdict(row: dict):
    """'xiaomi', 'loc', or another outcome word, for a settled row; None for an unsettled one.

    A reading with an @ touching a letter (build_tasks.stray_at) is plainly wrong whatever was picked: the other
    reading wins, and `neither` if both have one. New builds never offer such a word; this covers words already loaded."""
    if not row.get("settled"):
        return None
    sa, sb = bt.stray_at(row.get("a") or ""), bt.stray_at(row.get("b") or "")
    if sa or sb:
        return "neither" if sa and sb else row.get("b_is") if sa else row.get("a_is")
    out = row.get("outcome")
    if out in ("a", "b"):
        return row.get("a_is") if out == "a" else row.get("b_is")
    return out


def win_rate(rows: list, key=verdict, reader="xiaomi"):
    x = sum(1 for r in rows if key(r) == reader)
    l = sum(1 for r in rows if key(r) == "loc")
    return (x / (x + l) if x + l else None), x, l


def bootstrap(rows: list, reps: int, seed, key=verdict, reader="xiaomi"):
    """95% interval of the win rate, resampling whole pages."""
    pages = defaultdict(list)
    for r in rows:
        pages[r["page"]].append(r)
    keys = sorted(pages)
    if len(keys) < 2:
        return None
    rng = random.Random(seed)
    rates = []
    for _ in range(reps):
        pick = [rng.choice(keys) for _ in keys]
        x = sum(1 for p in pick for r in pages[p] if key(r) == reader)
        l = sum(1 for p in pick for r in pages[p] if key(r) == "loc")
        if x + l:
            rates.append(x / (x + l))
    if not rates:
        return None
    rates.sort()
    return [round(rates[int(0.025 * len(rates))], 4), round(rates[min(len(rates) - 1, int(0.975 * len(rates)))], 4)]


def summary(rows: list, reps: int, seed, key=verdict, reader="xiaomi") -> dict:
    rate, x, l = win_rate(rows, key, reader)
    return {"tasks": len(rows), reader: x, "loc": l, f"{reader}_win_rate": None if rate is None else round(rate, 4),
            "ci95_page_bootstrap": bootstrap(rows, reps, seed, key, reader), "pages": len({r["page"] for r in rows}),
            "other": dict(sorted(Counter(key(r) for r in rows if key(r) not in (reader, "loc")).items(), key=str))}


def reader_of(rows: list) -> str:
    """The reading compared with LoC: the one non-`loc` value of a_is and b_is (`xiaomi` for #1867, `tesseract` for
    en-read). Defaults to `xiaomi` when no settled row shows one; refuses a mix."""
    seen = {r.get(k) for r in rows for k in ("a_is", "b_is")} - {None, "loc"}
    if len(seen) > 1:
        raise SystemExit(f"more than one reader against LoC in these rows: {sorted(seen)}; pick one with --set")
    return seen.pop() if seen else "xiaomi"


def truth_key(row: dict):
    return row.get("truth")


def calibration(cal: list, reps: int, seed, reader="xiaomi") -> dict:
    agree = Counter()
    for r in cal:
        agree[(r["truth"], verdict(r))] += 1
    match = sum(v for (t, o), v in agree.items() if t == o)
    by_truth = {}
    for t in sorted({t for t, _ in agree}):
        n = sum(v for (tt, _), v in agree.items() if tt == t)
        by_truth[t] = {"tasks": n, "verdict_matches_truth": round(agree[(t, t)] / n, 4)}
    return {
        "settled_with_truth": len(cal),
        "verdict_matches_truth": round(match / len(cal), 4) if cal else None,
        "verdict_matches_truth_by_truth": by_truth,
        "truth_by_verdict": {f"{t}->{o}": v for (t, o), v in sorted(agree.items(), key=str)},
        f"{reader}_win_rate_from_truth": summary(cal, reps, seed, truth_key, reader),
        f"{reader}_win_rate_from_picks": summary(cal, reps, seed, verdict, reader)}


def corrected(cal: list, corrections: list):
    """The calibration rows with corrections applied (a copy), and counts of what was applied."""
    by_id = {c["id"]: c for c in corrections}
    out, used = [], Counter()
    for r in cal:
        c = by_id.get(r.get("id"))
        if c is None:
            out.append(r)
        elif c["action"] == "drop":
            used["dropped"] += 1
        elif c["action"] == "change":
            used["changed"] += 1
            out.append({**r, "truth": c["truth"], "truth_word": c.get("truth_word")})
        else:
            raise SystemExit(f"unknown correction action {c['action']!r} for {c['id']}")
    used["not_in_calibration_rows"] = len(by_id) - used["dropped"] - used["changed"]
    return out, dict(used)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--export", required=True)
    ap.add_argument("--set", help="only this set's tasks (the pick set)")
    ap.add_argument("--calibration-set")
    ap.add_argument("--reps", type=int, default=2000)
    ap.add_argument("--seed", default="1")
    ap.add_argument("--truth-corrections", help="JSON lines of calibration truth corrections (gold-corrections/)")
    a = ap.parse_args()
    rows = [json.loads(l) for l in open(a.export, encoding="utf-8") if l.strip()]
    defects = [r for r in rows if r.get("outcome") == "bad_crop"]
    settled = [r for r in rows if r.get("settled") and r.get("outcome") != "bad_crop"]
    # A row with a truth is a calibration item (the export has `truth` for those only): never in the pilot figures.
    main_rows = [r for r in settled if (a.set is None or r["set"] == a.set) and r["set"] != a.calibration_set and not r.get("truth")]
    reader = reader_of(main_rows + [r for r in settled if r["set"] == a.calibration_set])
    report = {"exported": len(rows), "settled": len(settled), "left_out_build_defect": len(defects), "reader": reader,
              "overall": summary(main_rows, a.reps, a.seed, reader=reader)}
    for name, get in (("decade", lambda r: (r.get("strata") or {}).get("decade")),
                      ("damage_band", lambda r: (r.get("strata") or {}).get("damage_band"))):
        groups = defaultdict(list)
        for r in main_rows:
            groups[get(r)].append(r)
        report["by_" + name] = {str(k): summary(v, a.reps, a.seed, reader=reader) for k, v in sorted(groups.items(), key=lambda kv: str(kv[0]))}
    if a.calibration_set:
        cal = [r for r in settled if r["set"] == a.calibration_set and r.get("truth")]
        report["calibration"] = calibration(cal, a.reps, a.seed, reader)
        if a.truth_corrections:
            fixes = [json.loads(l) for l in open(a.truth_corrections, encoding="utf-8") if l.strip()]
            cal2, used = corrected(cal, fixes)
            report["calibration_corrected"] = {"corrections": used, **calibration(cal2, a.reps, a.seed, reader)}
    print(json.dumps(report, indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
