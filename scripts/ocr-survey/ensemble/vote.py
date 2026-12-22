#!/usr/bin/env python3
"""Word-level ensemble on disputed words (#2595): Qwen casts the deciding vote between our reading and LoC's.

    python3 vote.py --truth truth.jsonl --qwen readings.jsonl --out result.json \
        [--lang en-read] [--set tess-loc-v1 ...] [--exclude ids.txt] [--seed 2611] [--draws 2000]

--truth rows are #2309's `vtruth.py` output: {"id", "lang", "set", "page", "truth", "ours", "other", ...}.
"ours" is T (our Tesseract reading) and "other" is L (LoC's). --qwen rows are Qwen readings
{"id", "kind", "text", "status"}; only kind "word" is used. A missing, failed or empty Q reading counts as no Q.

Rules (the plan freezes S3 as primary):
  S0  always T              S1  always L              S2  always Q (no Q: wrong)
  S3  majority: if Q equals T or L, that reading; otherwise T
  S4  nearest: whichever of T and L has the smaller edit distance to Q; a tie, or no Q, gives T
  S5  as S3, but when all three differ, Q
Comparison fold, as #2309: NFC, leading and trailing punctuation and symbols stripped, case and inner
punctuation kept. A Q reading is first split on whitespace, each token folded, and rejoined with one space.
"""
import argparse
import hashlib
import json
import random
import sys
import unicodedata

RULES = ("S0", "S1", "S2", "S3", "S4", "S5")


def fold(s):
    s = unicodedata.normalize("NFC", s or "").strip()
    i, j = 0, len(s)
    while i < j and unicodedata.category(s[i])[0] in "PS":
        i += 1
    while j > i and unicodedata.category(s[j - 1])[0] in "PS":
        j -= 1
    return s[i:j]


def fold_reading(s):
    """A reader's text for one word crop, as #2309's score.py compares it."""
    toks = unicodedata.normalize("NFC", s or "").replace("-\n", "").split()
    return " ".join(t for t in (fold(x) for x in toks) if t)


def lev(a, b):
    p = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        c = [i]
        for j, y in enumerate(b, 1):
            c.append(min(p[j] + 1, c[j - 1] + 1, p[j - 1] + (x != y)))
        p = c
    return p[-1]


def choose(rule, t, l, q):
    """Folded readings in, the rule's output out. q is None when there is no Q reading."""
    if rule == "S0":
        return t
    if rule == "S1":
        return l
    if rule == "S2":
        return q
    if rule in ("S3", "S5"):
        if q is None:
            return t
        if q == t:
            return t
        if q == l:
            return l
        if rule == "S3" or t == l:
            return t
        return q
    if rule == "S4":
        if q is None:
            return t
        return l if lev(l, q) < lev(t, q) else t
    raise ValueError(rule)


def load_qwen(path):
    out = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("kind") != "word":
                continue
            ok = r.get("status", "ok") == "ok"
            q = fold_reading(r.get("text")) if ok else ""
            out[r["id"]] = q or None
    return out


def words(truth_rows, qwen):
    """One record per truth word: page, folded truth, and each rule's correctness."""
    recs = []
    for r in truth_rows:
        t, l, tr = fold(r["ours"]), fold(r["other"]), fold(r["truth"])
        q = qwen.get(r["id"])
        rec = {"id": r["id"], "page": r["page"], "has_q": q is not None,
               "q_neither": q is not None and q != t and q != l}
        for rule in RULES:
            rec[rule] = choose(rule, t, l, q) == tr
        recs.append(rec)
    return recs


def acc(recs, rule):
    return sum(r[rule] for r in recs) / len(recs) if recs else None


def gain(recs, a, b):
    """acc(a) - acc(b) from the integer difference in correct words, so an exact gain stays exact."""
    if not recs:
        return None
    return sum(r[a] - r[b] for r in recs) / len(recs)


def boot_diff(recs, a, b, seed, draws):
    """Page bootstrap of acc(a) - acc(b), words pooled. Returns [lo, hi] or None."""
    pages = {}
    for r in recs:
        pages.setdefault(r["page"], []).append(r)
    keys = sorted(pages)
    if not keys:
        return None
    rng = random.Random(seed)
    vals = []
    for _ in range(draws):
        n = d = 0
        for k in (rng.choice(keys) for _ in keys):
            for r in pages[k]:
                n += 1
                d += r[a] - r[b]
        vals.append(d / n)
    vals.sort()
    lo = vals[int(draws * 0.025)]
    hi = vals[max(int(draws * 0.975) - 1, int(draws * 0.025))]
    return [lo, hi]


def summary(recs, seed, draws):
    out = {"words": len(recs), "pages": len({r["page"] for r in recs}),
           "no_q": sum(not r["has_q"] for r in recs),
           "q_matched_neither": sum(r["q_neither"] for r in recs)}
    out["accuracy"] = {rule: acc(recs, rule) for rule in RULES}
    out["primary"] = {
        "S3_minus_S0": gain(recs, "S3", "S0"),
        "ci95": boot_diff(recs, "S3", "S0", seed, draws),
        "fixed": sum(r["S3"] and not r["S0"] for r in recs),
        "broken": sum(r["S0"] and not r["S3"] for r in recs),
    }
    out["S3_minus_S1"] = gain(recs, "S3", "S1")
    out["S3_minus_S2"] = gain(recs, "S3", "S2")
    return out


def decision(primary):
    d, ci = primary["S3_minus_S0"], primary["ci95"]
    if d is None or ci is None:
        return "no data"
    return "S3 goes to a canary plan" if d >= 0.02 and ci[0] > 0 else "no change"


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--truth", required=True)
    ap.add_argument("--qwen", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--lang", action="append", help="keep only these languages (repeatable)")
    ap.add_argument("--set", dest="sets", action="append", help="keep only these sets (repeatable)")
    ap.add_argument("--exclude", help="file of word ids to leave out (sensitivity run)")
    ap.add_argument("--seed", type=int, default=2611)
    ap.add_argument("--draws", type=int, default=2000)
    a = ap.parse_args(argv)
    if a.draws < 1:
        ap.error("--draws must be at least 1")
    excl = set()
    if a.exclude:
        with open(a.exclude, encoding="utf-8") as f:
            excl = {x.strip() for x in f if x.strip()}
    rows = []
    with open(a.truth, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            r = json.loads(line)
            if a.lang and r.get("lang") not in a.lang:
                continue
            if a.sets and r.get("set") not in a.sets:
                continue
            if r["id"] in excl or not fold(r.get("truth")):
                continue
            rows.append(r)
    recs = words(rows, load_qwen(a.qwen))
    s = summary(recs, a.seed, a.draws)
    s["decision"] = decision(s["primary"])
    s["inputs"] = {"truth_sha256": sha256(a.truth), "qwen_sha256": sha256(a.qwen),
                   "exclude_sha256": sha256(a.exclude) if a.exclude else None,
                   "lang": a.lang, "set": a.sets, "seed": a.seed, "draws": a.draws}
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(s, f, indent=1, ensure_ascii=False)
    json.dump({k: s[k] for k in ("words", "pages", "accuracy", "primary", "decision")}, sys.stdout, indent=1)
    print()


if __name__ == "__main__":
    main()
