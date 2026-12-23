"""Decision table of the frontier-reader benchmark, from `gpu-study ops` rows ({id, reader, source, ref_chars, char_edits}).
  python analyze.py --ops ops.jsonl --refs refs.jsonl --existing tess6,tess3,xiaomi,qwen8b --frontier A,B --cost cost.json --out decisions.json
Resamples whole source pages within each set, the same draw for every reader, 10,000 times, seed 202611."""
import argparse, collections, json
import numpy as np
PRIMARY = ["fr-new", "fi-new", "sv-new", "de-rz81", "en-as"]
MARGIN = 0.005

ap = argparse.ArgumentParser()
for n in ("ops", "refs", "existing", "frontier", "cost", "out"): ap.add_argument("--" + n, required=True)
ap.add_argument("--resamples", type=int, default=10000); ap.add_argument("--seed", type=int, default=202611)
a = ap.parse_args(); old, new = a.existing.split(","), a.frontier.split(",")
page = {r["id"]: (r["source"], r["page"]) for r in map(json.loads, open(a.refs))}
edits, chars = collections.defaultdict(lambda: collections.defaultdict(float)), collections.defaultdict(dict)
rows = [json.loads(l) for l in open(a.ops)]
read = {(r["source"], r["reader"]) for r in rows if not r["missing"]}  # a reader that never ran on a set has no result there
for r in rows:
    if (r["source"], r["reader"]) not in read: continue
    s, p = page[r["id"]]
    edits[s, r["reader"]][p] += r["char_edits"]
    chars[s].setdefault(p, {})[r["id"]] = r["ref_chars"]
rng = np.random.default_rng(a.seed); sets = sorted(chars); cer, boot = {}, {}
for s in sets:
    P = sorted(chars[s]); n = np.array([sum(chars[s][p].values()) for p in P], float)
    draw = rng.integers(0, len(P), (a.resamples, len(P)))
    for r in old + new:
        if (s, r) not in edits: continue
        e = np.array([edits[s, r][p] for p in P])
        cer[s, r] = e.sum() / n.sum(); boot[s, r] = e[draw].sum(1) / n[draw].sum(1)

def lim(x, level): return [float(v) for v in np.quantile(x, [(1 - level) / 2, (1 + level) / 2])]
def missing(r): return [s for s in PRIMARY if (s, r) not in cer]
best = {s: min((r for r in old if (s, r) in cer), key=lambda r: cer[s, r]) for s in sets}
out = {"pages": {s: len(chars[s]) for s in sets}, "best_existing": best, "sets": {}, "macro": {}, "verdict": {}}
for s in sets:
    out["sets"][s] = {r: {"cer": cer[s, r], "limits95": lim(boot[s, r], .95), "diff_best_existing": cer[s, r] - cer[s, best[s]],
        "diff_limits95": lim(boot[s, r] - boot[s, best[s]], .95)} for r in old + new if (s, r) in cer}
for r in new:
    if missing(r): raise SystemExit(f"{r} has no output on {missing(r)}")
mc = {r: np.mean([cer[s, r] for s in PRIMARY]) for r in new}; mb = {r: np.mean([boot[s, r] for s in PRIMARY], 0) for r in new}
oc = np.mean([cer[s, best[s]] for s in PRIMARY]); ob = np.mean([boot[s, best[s]] for s in PRIMARY], 0)
top = min(new, key=mc.get); level = 1 - .05 / len(new); cost = json.load(open(a.cost)); ok = []
out["macro"]["best_existing"] = {"cer": float(oc), "limits95": lim(ob, .95)}
for r in new:
    d, t = lim(mb[r] - ob, level), lim(mb[r] - mb[top], .95)
    worse = [s for s in PRIMARY if out["sets"][s][r]["diff_limits95"][0] > 0]
    out["macro"][r] = {"cer": float(mc[r]), "limits95": lim(mb[r], .95), "diff_best_existing": float(mc[r] - oc),
        "diff_limits_adjusted": d, "level": level, "diff_top_frontier": float(mc[r] - mc[top]), "diff_top_limits95": t}
    v = {"better_than_existing": d[1] < 0, "close_to_top": t[1] < MARGIN, "worse_on": worse, "usd_per_1000": cost[r]}
    v["performs_well"] = v["better_than_existing"] and v["close_to_top"] and not worse; out["verdict"][r] = v
    if v["performs_well"]: ok.append(r)
out["top_frontier"] = top; out["choice"] = min(ok, key=cost.get) if ok else None
json.dump(out, open(a.out, "w"), indent=1)
for s in sets: print(s, out["pages"][s], "best existing", best[s], *[f"{r} {100 * cer[s, r]:.2f}" for r in old + new if (s, r) in cer])
for r, m in out["macro"].items(): print("macro", r, {k: [round(100 * x, 3) for x in v] if isinstance(v, list) else round(100 * v, 3) for k, v in m.items()})
print(json.dumps(out["verdict"], indent=1)); print("choice:", out["choice"])
