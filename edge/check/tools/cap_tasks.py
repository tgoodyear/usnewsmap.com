"""Cap one title's share of a language's tasks (newlang tess-loc-v1 plan).

After tess_pick.py builds a language's tasks, the title with the most tasks keeps at most as many
tasks as all the other titles together. Its surplus is dropped in sha256("cap:" + task id) order,
lowest hash first, so the cut is fixed by the task ids alone. A task's title is the LCCN, the first part of its
`page` ("lccn/date/ed/seq"). Kept lines are written byte for byte (line endings included) and in
input order; blank lines are dropped. Nothing changes
when no title holds more than half the tasks.

  python3 -I cap_tasks.py --tasks out/tasks.jsonl --out out/tasks-capped.jsonl --report out/cap.json
"""
import argparse
import collections
import hashlib
import json


def title_of(row):
    return row["page"].split("/")[0]


def cap(rows):
    """Return (kept rows, report)."""
    counts = collections.Counter(title_of(r) for r in rows)
    report = {"tasks_in": len(rows), "titles": len(counts), "before": dict(sorted(counts.items()))}
    drop = set()
    if counts:
        top, n = max(sorted(counts.items()), key=lambda kv: kv[1])
        others = len(rows) - n
        if n > others:
            ids = sorted((r["id"] for r in rows if title_of(r) == top),
                         key=lambda i: hashlib.sha256(f"cap:{i}".encode()).hexdigest())
            drop = set(ids[:n - others])
            report["capped_title"] = top
    kept = [r for r in rows if r["id"] not in drop]
    after = collections.Counter(title_of(r) for r in kept)
    report.update(dropped=len(drop), tasks_out=len(kept), after=dict(sorted(after.items())))
    return kept, report


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--tasks", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--report", required=True)
    args = ap.parse_args()
    lines = [l for l in open(args.tasks, "rb").read().splitlines(keepends=True) if l.strip()]
    rows = [json.loads(l) for l in lines]
    if len({r["id"] for r in rows}) != len(rows):
        raise SystemExit(f"{args.tasks}: duplicate task ids")
    kept, report = cap(rows)
    keep = {r["id"] for r in kept}
    body = b"".join(l for l, r in zip(lines, rows) if r["id"] in keep)  # input bytes, unchanged
    with open(args.out, "wb") as f:
        f.write(body)
    report["sha256_out"] = hashlib.sha256(body).hexdigest()
    with open(args.report, "w", encoding="utf-8") as f:
        json.dump(report, f, indent=1)
    print(json.dumps(report))


if __name__ == "__main__":
    main()
