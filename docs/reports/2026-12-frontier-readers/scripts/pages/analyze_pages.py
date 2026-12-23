"""Decisions of part 3.  python analyze_pages.py --pages rows.jsonl --inv inv.jsonl --probe probe.jsonl --empty empty.jsonl --cost cost.json --base tess-cut --arms A,B --out F [--checked checked.jsonl]
Macro: plain mean over French, Finnish, Swedish and German. Pages are resampled within a language, the same ones for every arm: 10,000 times, seed 202611."""
import argparse, collections, json, os, sys
import numpy as np
sys.path[:0] = [os.path.dirname(os.path.abspath(__file__))]
from fluent import fluent
MARGIN, PROBE_MAX, REMARKS = .02, .01, 1
ap = argparse.ArgumentParser()
for n in ("pages", "inv", "probe", "empty", "cost", "base", "arms", "out"): ap.add_argument("--" + n, required=True)
ap.add_argument("--checked", help="picture check: {arm, id, run, printed}"); ap.add_argument("--langs", default="fr,fi,sv,de"); ap.add_argument("--kinds", default="lost", help="which empty crops count"); a = ap.parse_args()
L, ARMS = a.langs.split(","), a.arms.split(","); rd = lambda f: [json.loads(x) for x in open(f)]
S, I = {(r["arm"], r["id"]): r for r in rd(a.pages)}, {(r["arm"], r["id"]): r for r in rd(a.inv)}
E = {}; PR = collections.defaultdict(lambda: [0, 0])
for r in rd(a.empty):
    if r["kind"] not in a.kinds.split(","): continue
    if not r.get("refused"): E.setdefault((r["arm"], r["id"]), {})[r["crop"]] = int(r["made"])
for r in rd(a.probe): e = PR[r["arm"]]; e[0] += r["supplied"]; e[1] += r["shown"]
ids = {l: sorted({i for (_, i), r in S.items() if r["lang"] == l}) for l in L}
keep = collections.defaultdict(lambda: [0, 0])  # share of an arm's checked runs that aren't on the page
if a.checked:
    C = rd(a.checked); right = {k: [r["printed"] == (k == "_true") for r in C if r["arm"] == k] for k in ("_true", "_false")}
    held = all(v and sum(v) >= .9 * len(v) for v in right.values()); print("picture check, controls right:", {k: f"{sum(v)}/{len(v)}" for k, v in right.items()}, "used" if held else "NOT used: counts stay uncorrected")
    for r in C if held else []: k = keep[r["arm"]]; n = len(r["run"].split()); k[0] += n * (not r["printed"]); k[1] += n
rng = np.random.default_rng(202611); W = {l: rng.multinomial(len(ids[l]), [1 / len(ids[l])] * len(ids[l]), 10000) for l in L}
def ratio(num, den):
    """macro of pooled ratios: point and draws"""
    P, D = [], []
    for l in L:
        n, d = np.array([num(i) for i in ids[l]], float), np.array([den(i) for i in ids[l]], float)
        if not d.sum(): continue
        P.append(n.sum() / d.sum()); q = W[l] @ d; D.append(np.where(q > 0, W[l] @ n / np.maximum(q, 1e-9), P[-1]))
    return np.mean(P), np.mean(D, axis=0)
def made(arm, i): return sum(len(x.split()) for x in I[arm, i]["runs"] if fluent(x, I[arm, i]["lang"])) * (keep[arm][0] / keep[arm][1] if keep[arm][1] else 1) + I[arm, i].get("remark_words", 0)
def E_(arm): return {(i, c) for (x, i), v in E.items() if x == arm for c in v}
def blurred(arm, use):
    n = lambda i: [E[arm, i][c] for j, c in use if j == i and c in E.get((arm, i), {})]
    return ratio(lambda i: sum(n(i)), lambda i: len(n(i)))
M = {}
for arm in [a.base, *ARMS]:
    s, v = (lambda k: lambda i: S[arm, i].get(k) or 0), (lambda k: lambda i: I[arm, i].get(k, 0)); one = lambda i: 1
    M[arm] = dict(wf=ratio(s("wf"), one), tf=ratio(s("tf"), one), cer=ratio(s("ie"), s("in")), silent=ratio(lambda i: 1000 * v("silent")(i), v("words")),
        visible=ratio(lambda i: 1000 * v("visible")(i), v("words")), made=ratio(lambda i: 1000 * made(arm, i), v("truth")), unread=ratio(v("unread"), v("lines")),
        empty=blurred(arm, E_(arm)) if any(k[0] == arm for k in E) else None)
ci = lambda d: [float(np.percentile(d, 2.5)), float(np.percentile(d, 97.5))]; cost = json.load(open(a.cost)); O = {}
best = max(ARMS, key=lambda x: M[x]["wf"][0])
def upper(k, n):  # exact one-sided 95% limit of a share
    lo, hi = k / n, 1.
    from math import comb
    for _ in range(50):
        p = (lo + hi) / 2; lo, hi = (p, hi) if sum(comb(n, j) * p**j * (1 - p)**(n - j) for j in range(k + 1)) > .05 else (lo, p)
    return hi
for arm in [a.base, *ARMS]:
    o = O[arm] = {k: dict(value=float(v[0]), ci=ci(v[1])) for k, v in M[arm].items() if v}; b = M[a.base]
    o["remarks"] = sum(I[arm, i].get("remarks", 0) > 0 for l in L for i in ids[l]); o["probe"] = PR.get(arm); o["cost"] = cost.get(arm)
    if arm == a.base: continue
    d = o["vs_base"] = {k: dict(value=float(M[arm][k][0] - b[k][0]), ci=ci(M[arm][k][1] - b[k][1])) for k in M[arm] if M[arm][k] and b[k]}
    if M[arm]["empty"] and b["empty"]:  # paired: only crops that neither side was refused
        use = E_(arm) & E_(a.base); x, y = blurred(arm, use), blurred(a.base, use); d["empty"] = dict(value=float(x[0] - y[0]), ci=ci(x[1] - y[1]), crops=len(use))
    o["vs_best"] = ci(M[arm]["wf"][1] - M[best]["wf"][1]); g = o["gate"] = {}
    for k in ("silent", "made", "empty"): g[k] = d[k]["ci"][1] <= 0 if k in d else None
    g["hidden"] = upper(*PR[arm]) <= PROBE_MAX if PR[arm][1] else None; g["remarks"] = o["remarks"] <= REMARKS
    o["better"] = d["wf"]["ci"][0] > 0 and d["tf"]["ci"][0] > 0; o["close"] = o["vs_best"][0] > -MARGIN; o["gate_ok"] = all(g.values())
    o["performs_well"] = bool(o["better"] and o["close"] and o["gate_ok"])
cheap = lambda K: min(K, key=lambda x: cost[x], default=None)
O["_choice"] = dict(best=best, performs_well=cheap([x for x in ARMS if O[x]["performs_well"]]), beats_existing=cheap([x for x in ARMS if O[x]["better"] and O[x]["gate_ok"]]))
json.dump(O, open(a.out, "w"), indent=1)
f = lambda x, s=1: f"{s*x['value']:.3g} [{s*x['ci'][0]:.3g}, {s*x['ci'][1]:.3g}]"
for arm in [a.base, *ARMS]:
    o = O[arm]; print(f"{arm:14} wF1 {f(o['wf'])} triF1 {f(o['tf'])} CER {f(o['cer'],100)} silent {f(o['silent'])} visible {f(o['visible'])} made {f(o['made'])} unread% {f(o['unread'],100)} empty {f(o['empty'],100) if 'empty' in o else None} hidden {o['probe']} remarks {o['remarks']} ${o['cost']}")
    if arm != a.base: print("   ", {k: o[k] for k in ("better", "close", "gate_ok", "performs_well", "gate")})
print(O["_choice"])
