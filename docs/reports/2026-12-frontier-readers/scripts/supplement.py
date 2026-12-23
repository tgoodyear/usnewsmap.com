"""Two descriptions for the frontier-reader report: shared edits between the two best readers, and an infix score.
  python supplement.py --gold scripts/ocr-survey --refs refs.jsonl --hyp NAME=FILE ... --family NAME=FAMILY ... --out F
Shared edits (protocol): on each primary set, the best reader and the best one of another family; an edit is shared when
both make the same operation at the same place of the truth with the same character. Infix (post hoc): the edits of the truth
against the best-matching stretch of the reading, so text before and after that stretch is free. Folded text, as in the tool."""
import argparse, collections, json, sys
import numpy as np
from rapidfuzz.distance import Levenshtein
PRIMARY = ["fr-new", "fi-new", "sv-new", "de-rz81", "en-as"]
FOLD = str.maketrans({"ſ": "s", "⸗": "-", "⸗": "-", "ͤ": "̈", "ʒ": "z", "¬": "-"})

ap = argparse.ArgumentParser()
for n in ("gold", "refs", "out"): ap.add_argument("--" + n, required=True)
ap.add_argument("--hyp", action="append", required=True); ap.add_argument("--family", action="append", required=True)
a = ap.parse_args(); sys.path.insert(0, a.gold)
from gold import normalize  # noqa: E402
fam = dict(x.split("=", 1) for x in a.family)
refs = [json.loads(l) for l in open(a.refs)]
truth = {r["id"]: normalize(r["ref"].translate(FOLD), truth=True) for r in refs}; src = {r["id"]: r["source"] for r in refs}
hyp = {}
for h in a.hyp:
    n, f = h.split("=", 1); hyp[n] = {r["id"]: normalize((r.get("text") or "").translate(FOLD)) for r in map(json.loads, open(f)) if r["id"] in truth}

def infix(t, h):
    if not h: return len(t)
    H = np.array([ord(c) for c in h]); d = np.zeros(len(H) + 1, int); k = np.arange(len(H) + 1)
    for i, c in enumerate(t, 1):
        n = np.empty_like(d); n[0] = i
        n[1:] = np.minimum(d[:-1] + (H != ord(c)), d[1:] + 1)
        d = np.minimum.accumulate(n - k) + k
    return int(d.min())

def edits(t, h):
    return collections.Counter((o.tag, o.src_pos, h[o.dest_pos] if o.tag != "delete" else "") for o in Levenshtein.editops(t, h))

out = {"infix_cer": collections.defaultdict(dict), "cer": collections.defaultdict(dict), "shared": {}}
for n, H in hyp.items():
    for s in sorted(set(src.values())):
        ids = [i for i in truth if src[i] == s]
        if not any(i in H for i in ids): continue
        N = sum(len(truth[i]) for i in ids)
        out["cer"][s][n] = sum(Levenshtein.distance(truth[i], H.get(i, "")) for i in ids) / N
        out["infix_cer"][s][n] = sum(infix(truth[i], H.get(i, "")) for i in ids) / N
for s in PRIMARY:
    c = out["cer"][s]; x = min(c, key=c.get); y = min((r for r in c if fam[r] != fam[x]), key=c.get); A = B = S = 0
    for i in (i for i in truth if src[i] == s):
        p, q = edits(truth[i], hyp[x].get(i, "")), edits(truth[i], hyp[y].get(i, "")); A += p.total(); B += q.total(); S += (p & q).total()
    N = sum(len(truth[i]) for i in truth if src[i] == s)
    out["shared"][s] = {"best": x, "other": y, "edits_best": A, "edits_other": B, "shared": S, "share_of_best": S / A, "shared_cer": S / N}
json.dump(out, open(a.out, "w"), indent=1)
for s, c in out["infix_cer"].items(): print(s, {n: f"{100*out['cer'][s][n]:.2f}/{100*v:.2f}" for n, v in c.items()})
print(json.dumps(out["shared"], indent=1))
