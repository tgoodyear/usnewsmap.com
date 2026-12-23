"""Markdown tables of the frontier-reader report, from the scorer's and the analysis scripts' outputs.
  python tables.py --decisions F --ops F --score-fold F --score-raw F --invent F --supplement F --name READER=LABEL ... > tables.md"""
import argparse, collections, json
ap = argparse.ArgumentParser()
for n in ("decisions", "ops", "score-fold", "score-raw", "invent", "supplement"): ap.add_argument("--" + n, required=True)
ap.add_argument("--name", action="append", required=True)
a = ap.parse_args(); N = dict(x.split("=", 1) for x in a.name); D = json.load(open(a.decisions)); X = json.load(open(a.supplement))
SETS = ["fr-new", "fi-new", "sv-new", "de-rz81", "en-as", "en-op", "de-nzz", "fr-52", "fi-52", "sv-52"]
L = lambda f: [r for r in map(json.loads, open(f)) if r.get("group", "").startswith("source:") or r.get("group") == "all"]

def table(title, cell, rows=SETS, cols=N, head="Set"):
    print(f"\n### {title}\n\n| {head} | " + " | ".join(cols.values()) + " |\n| --- |" + " ---: |" * len(cols))
    for s in rows: print(f"| `{s}` | " + " | ".join(cell(s, r) for r in cols) + " |")
pct = lambda v: f"{100 * v:.2f}"
def cer(s, r):
    d = D["sets"][s].get(r)
    if not d: return "n/a"
    t = pct(d["cer"]); return f"**{t}**" if t == min((pct(v["cer"]) for v in D["sets"][s].values()), key=float) else t
table("Folded CER, percent", cer)
table("95% limits of the folded CER", lambda s, r: "n/a" if r not in D["sets"][s] else " to ".join(pct(v) for v in D["sets"][s][r]["limits95"]))
new = {r: n for r, n in N.items() if r in D["verdict"]}
table("Difference from the best existing reader, points, 95% limits", lambda s, r: (lambda d: f"{100*d['diff_best_existing']:+.2f} ({100*d['diff_limits95'][0]:+.2f} to {100*d['diff_limits95'][1]:+.2f})")(D["sets"][s][r]), cols=new)
print("\nBest existing: " + ", ".join(f"`{s}` {N[D['best_existing'][s]]}" for s in SETS))
print("\n### Macro\n\n| Reader | Macro CER | 95% limits | Against best existing (99% limits) | Against best frontier (95% limits) | $ per 1,000 | Performs well |\n| --- | ---: | --- | --- | --- | ---: | --- |")
m = D["macro"]["best_existing"]; print(f"| Best existing on each set | {pct(m['cer'])} | {' to '.join(map(pct, m['limits95']))} | | | | |")
for r, n in new.items():
    m, v = D["macro"][r], D["verdict"][r]
    q = lambda d, l: f"{100*m[d]:+.2f} ({100*m[l][0]:+.2f} to {100*m[l][1]:+.2f})"
    print(f"| {n} | {pct(m['cer'])} | {' to '.join(map(pct, m['limits95']))} | {q('diff_best_existing','diff_limits_adjusted')} | {q('diff_top_frontier','diff_top_limits95')} | {v['usd_per_1000']:.2f} | {'yes' if v['performs_well'] else 'no'}{'; worse on ' + ', '.join(v['worse_on']) if v['worse_on'] else ''} |")
S = {f: {(r["reader"], r["group"][7:]): r for r in L(getattr(a, f"score_{f}"))} for f in ("fold", "raw")}
ran = lambda s, r: r in D["sets"][s]
for t, f, k in (("Folded WER, percent", "fold", "wer"), ("Unfolded CER, percent", "raw", "cer"), ("Unfolded WER, percent", "raw", "wer")):
    table(t, lambda s, r: pct(S[f][r, s][k]) if ran(s, r) else "n/a")
O = collections.defaultdict(collections.Counter)
for r in map(json.loads, open(a.ops)): O[r["reader"], r["source"]].update({k: r[k] for k in ("ins", "sub", "del", "ref_chars")})
table("Insertions / substitutions / deletions, percent of the truth's characters", lambda s, r: " / ".join(pct(O[r, s][k] / O[r, s]["ref_chars"]) for k in ("ins", "sub", "del")) if ran(s, r) else "n/a")
I = {(r["reader"], r["group"][7:]): r for r in L(a.invent)}
table("Crops with an invented run", lambda s, r: f"{I[r, s]['invented_run']}/{I[r, s]['crops']}" if ran(s, r) else "n/a")
table("Post hoc: folded CER of the best-matching stretch, percent", lambda s, r: pct(X["infix_cer"][s][r]) if r in X["infix_cer"][s] else "n/a")
print("\n### Shared edits\n\n| Set | Best reader | Other family's best | Edits | Shared | Share | Shared, % of characters |\n| --- | --- | --- | ---: | ---: | ---: | ---: |")
for s, x in X["shared"].items(): print(f"| `{s}` | {N[x['best']]} | {N[x['other']]} | {x['edits_best']:,} | {x['shared']:,} | {100*x['share_of_best']:.0f}% | {pct(x['shared_cer'])} |")
