"""Two readings of the same crops, keeping only words both have in the same place.  python agree.py --a A.jsonl --b B.jsonl --out OUT.jsonl
Words are compared folded (score_pages.words). A run of agreeing words must be at least 2 long, or be the whole reading. Line breaks of A stay."""
import argparse, difflib, json, os, re, sys
sys.path[:0] = [os.path.dirname(os.path.abspath(__file__))]
from score_pages import words
def agree(a, b, least=2):
    T = [(li, w) for li, l in enumerate(re.sub(r"-[ \t]*\n\s*", "", a).split("\n")) for w in l.split()]; key = lambda w: " ".join(words(w))
    A, B = [key(w) for _, w in T], [key(w) for w in re.sub(r"-[ \t]*\n\s*", "", b).split()]; keep = []
    for m in difflib.SequenceMatcher(None, A, B, autojunk=False).get_matching_blocks():
        if m.size >= least or m.size and m.size == len(A) == len(B): keep += range(m.a, m.a + m.size)
    out, last = [], None
    for i in keep:
        li, w = T[i]
        if li != last: out.append([]); last = li
        out[-1].append(w)
    return "\n".join(" ".join(x) for x in out)
if __name__ == "__main__":
    ap = argparse.ArgumentParser(); [ap.add_argument("--" + n, required=True) for n in ("a", "b", "out")]; o = ap.parse_args()
    A, B = ({g["id"]: g for g in map(json.loads, open(f))} for f in (o.a, o.b)); text = lambda g: g["text"].replace("[blank]", "")
    if set(A) != set(B): sys.exit(f"{len(set(A) ^ set(B))} crops have only one reading: submit and collect the rest first")
    with open(o.out, "w") as f:
        for i in A: f.write(json.dumps(dict(id=i, text=agree(text(A[i]), text(B[i])), stop="refusal" if "refusal" in (A[i].get("stop"), B[i].get("stop")) else None), ensure_ascii=False) + "\n")  # refused if either was
