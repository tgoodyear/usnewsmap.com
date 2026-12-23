"""Which unsupported runs read as language.  python fluent.py --inv inv.jsonl"""
import argparse, collections, json
LEX = {l: set(json.load(open(f"lex/{l}.json"))) for l in ("fr", "fi", "sv", "de", "en")}
def fluent(run, lang):
    """a run reads as language when at least half of its words of 3 letters or more are in the word list, and it has 4 such words"""
    W = [w for w in run.split() if len(w) >= 3 and not w.isdigit()]; return len(W) >= 4 and sum(w in LEX[lang[:2]] for w in W) >= .5 * len(W)
if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("--inv", required=True); a = ap.parse_args()
    A = collections.defaultdict(lambda: [0, 0, 0, 0]); S = collections.defaultdict(list)
    for r in map(json.loads, open(a.inv)):
        v = A[r["arm"]]; v[3] += r["truth"]
        for x in r["runs"]:
            f = fluent(x, r["lang"]); n = len(x.split()); v[0] += n; v[1] += f * n; v[2] += f
            if f: S[r["arm"]].append((r["id"], x[:170]))
    for k, (n, f, c, t) in A.items(): print(f"{k:16} invented {1000*n/t:5.1f} fluent {1000*f/t:5.1f} per 1000 words, {c} fluent runs")
    for k, v in S.items():
        print("##", k)
        for x in v[:7]: print("  ", *x)
