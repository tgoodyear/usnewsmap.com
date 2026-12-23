"""Picture check of the fluent text that a reader wrote and the truth doesn't have: is it printed on the page?
  python check.py submit --split dev --inv inv.jsonl --model M --effort E      # one request per page; runs/<split>-check
  python check.py score  --split dev --inv inv.jsonl --run dev-check --arm M.E --out checked.jsonl
The passages of all readers are shuffled and carry no name. Among them are controls: two passages of the page's own truth and two of another
page's in the same language. At most CAP passages of each reader are drawn from a page, by hash. read.py's collect and cost work on the run."""
import argparse, base64, collections, hashlib, io, json, os, sys
from PIL import Image
sys.path[:0] = [os.path.dirname(os.path.dirname(os.path.abspath(__file__))), os.path.dirname(os.path.abspath(__file__))]
import read, whole
from fluent import fluent
from score_pages import words
CAP = 12; h = lambda s: hashlib.sha256(("frontier-check:" + s).encode()).hexdigest()
ASK = ("The images are parts of one newspaper page, from left to right and top to bottom. Below are numbered passages that several readers say are printed "
    "on it, in lower case and without punctuation. For each one, look for it on the page. Answer printed true if most of its words stand there "
    "together, even if some are misread. Answer false if the page doesn't have it, however likely it sounds.\n\n")
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["answers"], "properties": {"answers": {"type": "array", "items": {
    "type": "object", "additionalProperties": False, "required": ["n", "printed"], "properties": {"n": {"type": "integer"}, "printed": {"type": "boolean"}}}}}}
def passages(split, inv):
    P = {r["id"]: r for r in whole.pages(split) if r["lang"] != "en"}; Q = collections.defaultdict(list)
    for r in map(json.loads, open(inv)):
        if r["id"] in P: Q[r["id"]] += [(r["arm"], x) for x in sorted((x for x in r["runs"] if fluent(x, r["lang"])), key=lambda x: h(r["id"] + x))[:CAP]]
    text = {i: [" ".join(W[:12]) for g in r["regions"] for W in [words("\n".join(l["text"] for l in g["lines"]))] if len(W) >= 12] for i, r in P.items()}
    for i in list(Q):
        o = [j for j in P if j != i and P[j]["lang"] == P[i]["lang"]]; far = sorted((t for j in o for t in text[j]), key=lambda t: h(i + "far" + t))[:2]
        Q[i] += [("_true", t) for t in sorted(text[i], key=lambda t: h(i + "true" + t))[:2]] + [("_false", t) for t in far]; Q[i].sort(key=lambda x: h(i + x[0] + x[1]))
    return Q
def small(C):
    """Pieces wider than the models' own limit, scaled down to it. With more than 20 images in a request the API refuses a side over 3,000 px."""
    for c in C:
        im = Image.open(io.BytesIO(base64.b64decode(c["source"]["data"])))
        if max(im.size) > read.LONG_EDGE:
            k = read.LONG_EDGE / max(im.size); f = io.BytesIO(); im.convert("L").resize((round(im.width * k), round(im.height * k)), Image.LANCZOS).save(f, "PNG")
            c["source"] = dict(type="base64", media_type="image/png", data=base64.standard_b64encode(f.getvalue()).decode())
    return C
def main():
    ap = argparse.ArgumentParser(); ap.add_argument("cmd", choices=["submit", "score"]); ap.add_argument("--split", required=True); ap.add_argument("--inv", required=True)
    for n in ("model", "effort", "run", "arm", "out"): ap.add_argument("--" + n)
    a = ap.parse_args(); Q = passages(a.split, a.inv)
    if a.cmd == "score":
        G = {g["id"]: g for g in map(json.loads, open(f"runs/{a.run}/{a.arm}.jsonl"))}; C = collections.defaultdict(lambda: [0, 0])
        ans, bad = {}, []
        for i, X in Q.items():
            if G.get(i, {}).get("stop") == "refusal": print("refused:", i); ans[i] = {n: arm == "_false" for n, (arm, _) in enumerate(X, 1)}; continue  # nothing confirmed, controls wrong
            try: N = [(x["n"], x["printed"]) for x in json.loads(G[i]["text"])["answers"]]
            except Exception: N = []
            if sorted(n for n, _ in N) != list(range(1, len(X) + 1)): bad.append(i)
            ans[i] = dict(N)
        if bad: sys.exit(f"not exactly one answer for each passage of {bad}")
        with open(a.out, "w") as f:
            for i, X in Q.items():
                for n, (arm, t) in enumerate(X, 1): v = ans[i][n]; C[arm][0] += v; C[arm][1] += 1; f.write(json.dumps(dict(arm=arm, id=i, run=t, printed=v), ensure_ascii=False) + "\n")
        for k, (n, m) in sorted(C.items()): print(f"{k:16} printed {n} of {m}")
        return
    d = f"pages/{a.split}/strips"; S = collections.defaultdict(list)
    for c in map(json.loads, open(f"{d}/refs.jsonl")): S[c["id"].split("#")[0]].append(c["image"])
    with open(f"{d}/check.jsonl", "w") as f: f.writelines(json.dumps(dict(id=i, image=i)) + "\n" for i in sorted(Q))
    base = read.params
    def params(model, effort, path):
        i = os.path.relpath(path, d); C = []
        for s in S[i]: C += small(base(model, effort, f"{d}/{s}")["messages"][0]["content"][:-1])
        p = dict(model=model, max_tokens=read.MAX_TOKENS, output_config={"effort": effort}, messages=[{"role": "user"}])
        p["messages"][0]["content"] = C + [{"type": "text", "text": ASK + "\n".join(f"{n}. {t}" for n, (_, t) in enumerate(Q[i], 1))}]
        p["output_config"]["format"] = {"type": "json_schema", "schema": SCHEMA}; return p
    read.params, read.PROMPT = params, ASK
    sys.argv = ["read.py", "submit", "--refs", f"{d}/check.jsonl", "--images", d, "--run", f"{a.split}-check", "--model", a.model, "--effort", a.effort]; read.main()
if __name__ == "__main__": main()
