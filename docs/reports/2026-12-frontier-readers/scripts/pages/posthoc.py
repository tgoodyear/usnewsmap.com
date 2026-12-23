"""Three measures the protocol leaves as descriptions. All were computed after the scores were known.
  python posthoc.py share --inv inv.jsonl
  python posthoc.py crops --refs refs.jsonl --hyp NAME=FAMILY:FILE ... --out rows.jsonl
  python posthoc.py cascade --split scored --refs AS-REFS --low F --medium F --high PAGES --crops-medium F --crops-high F
share: of the wrong words, how many are real words or numbers. crops: the same counts and unsupported runs on line and block crops.
cascade: an estimate for reading each block twice with the small model and again with a larger one where the two readings differ."""
import argparse, collections, json, os, re, sys
sys.path[:0] = [os.path.dirname(os.path.abspath(__file__))]
import edlib
from score_pages import inter, area, infix, words
from invented import silent, passages
from fluent import fluent
rows = lambda f: [json.loads(l) for l in open(f)]
lang = lambda g: g["source"][:2]
clean = lambda t: t.replace("[blank]", "")
def share(a):
    A = collections.defaultdict(lambda: collections.defaultdict(collections.Counter))
    for r in rows(a.inv): A[r["arm"]][r["lang"][:2]].update({k: r.get(k, 0) for k in ("silent", "visible", "number", "words")})
    print("| Arm | silent share of wrong words, fr / fi / sv / de | wrong words per 1,000 | of the silent ones, numbers |\n|---|---|---|---|")
    for k, L in A.items():
        L = [L[l] for l in ("fr", "fi", "sv", "de")]; w = lambda f: sum(map(f, L)) / 4
        print(f"| {k} | {100*w(lambda o: o['silent']/(o['silent']+o['visible'])):.0f}% ({' / '.join('%.0f' % (100*o['silent']/(o['silent']+o['visible'])) for o in L)}) | {w(lambda o: 1000*(o['silent']+o['visible'])/o['words']):.1f} | {100*w(lambda o: o['number']/o['silent']):.0f}% |")
def crops(a):
    R = rows(a.refs); H, F = {}, {}
    for s in a.hyp: n, v = s.split("=", 1); F[n], f = v.split(":", 1); H[n] = {g["id"]: clean(g["text"]) for g in rows(f)}
    LEX = {l: set(json.load(open(f"lex/{l}.json"))) for l in ("fr", "fi", "sv", "de", "en")}
    with open(a.out, "w") as f:
        for n in H:
            A = collections.defaultdict(collections.Counter)
            for r in R:
                if r["id"] not in H[n]: continue
                t = H[n][r["id"]]; l = lang(r); o = silent(r["ref"].split("\n"), t, LEX[l]); m, v, runs = passages(t, r["ref"], "\n\n".join(H[k].get(r["id"], "") for k in H if F[k] != F[n]))
                o.update(truth=len(words(r["ref"])), shared=m, made=v, fluent=sum(len(x.split()) for x in runs if fluent(x, l)), crops=1, hit=v > 0); A[r["source"]].update(o)
                f.write(json.dumps(dict(reader=n, id=r["id"], source=r["source"], **o, runs=runs), ensure_ascii=False) + "\n")
            for s, o in A.items(): print(f"{n:12}{s:8} crops {o['crops']:4} silent {1000*o['silent']/max(1,o['words']):6.1f} visible {1000*o['visible']/max(1,o['words']):6.1f} unread {100*o['unread']/max(1,o['lines']):5.1f}% | shared {1000*o['shared']/o['truth']:6.1f} made {1000*o['made']/o['truth']:6.1f} fluent {1000*o['fluent']/o['truth']:6.1f} per 1000, {o['hit']} crops", flush=True)
def cascade(a):
    import whole
    D = collections.defaultdict(list); [D[c["id"].split("#")[0]].append(c) for c in rows(a.refs)]
    X = {k: {g["id"]: g for g in rows(getattr(a, k))} for k in ("low", "medium", "high")}; T = lambda k, i: clean(X[k][i]["text"])
    M, G = ({g["id"]: g for g in rows(f)} for f in (a.crops_medium, a.crops_high)); I = M.keys() & G.keys(); q = lambda k: sum(G[i][k] for i in I) / sum(M[i][k] for i in I)
    fi, fo = q("tin"), q("tout"); print(f"larger model against the small one on the same crops: input tokens x{fi:.2f}, output tokens x{fo:.2f}")
    def differ(i):
        u, v = (" ".join(words(T(k, i))) for k in ("low", "medium")); return 0. if u == v else edlib.align(u, v, task="distance")["editDistance"] / max(len(u), len(v))
    d = {c["id"]: differ(c["id"]) for v in D.values() for c in v}
    P = [r for r in whole.pages(a.split) if r["lang"] != "en"]; N = sum(map(len, D.values())); npages = len(D)
    print("| Second reading when the two differ by more than | blocks sent on | line CER, macro (fr / fi / sv / de) | added $ per 1,000 pages |\n|---|---|---|---|")
    line = []
    for r in P:
        C = D[r["id"]]; whole_low = "\n\n".join(T("low", c["id"]) for c in C); hi = T("high", r["id"])
        for g in r["regions"]:
            for l in g["lines"]:
                low, n = infix([l["text"]], whole_low)
                if not n: continue
                o = [(inter(l["box"], c["box"]), c["id"]) for c in C]; m = max(o, default=(0, None)); b = m[1] if area(l["box"]) and m[0] >= .5 * area(l["box"]) else None
                line.append((r["lang"][:2], b, n, low, infix([l["text"]], hi)[0]))
    for t in (1.01, .2, .1, .05, .02, 0., -1.):
        s = {i for i in d if d[i] > t}; cost = sum(X["medium"][i]["tin"] * fi * 1 + X["medium"][i]["tout"] * fo * 5 for i in s) / 1e6 / npages * 1000
        E = {g: [sum(z[2] for z in line if z[0] == g), sum((z[4] if z[1] in s else z[3]) for z in line if z[0] == g)] for g in ("fr", "fi", "sv", "de")}; c = [100 * e / n for n, e in E.values()]
        print(f"| {'never' if t > 1 else 'always' if t < 0 else f'{100*t:.0f}%'} | {100*len(s)/N:.0f}% | {sum(c)/4:.2f} ({' / '.join('%.2f' % x for x in c)}) | {cost:.2f} |")
    print("lines outside every block", f"{100*sum(z[1] is None for z in line)/len(line):.1f}%")
ap = argparse.ArgumentParser(); sp = ap.add_subparsers(dest="cmd", required=True)
p = sp.add_parser("share"); p.add_argument("--inv", required=True)
p = sp.add_parser("crops"); p.add_argument("--refs", required=True); p.add_argument("--hyp", action="append", required=True); p.add_argument("--out", required=True)
p = sp.add_parser("cascade"); [p.add_argument("--" + n, required=True) for n in ("split", "refs", "low", "medium", "high", "crops-medium", "crops-high")]
a = ap.parse_args(); globals()[a.cmd](a)
