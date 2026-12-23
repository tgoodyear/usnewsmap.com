"""Word lists per language: Tesseract's own list plus words seen twice or more in the truth of pages that are not scored. Written to lex/LANG.json.
  python lexicon.py --data DIR     # the folder with the truth; lex/fra.txt and so on are Tesseract's lists (combine_tessdata -u, dawg2wordlist)"""
import argparse, collections, glob, json, os, re, sys
sys.path[:0] = [os.path.dirname(os.path.abspath(__file__))]
import ptruth
from score_pages import words
ap = argparse.ArgumentParser(); ap.add_argument("--data", required=True); a = ap.parse_args()
SRC = {"fr": ("fra", ["newseye-bnf"]), "fi": ("fin", ["newseye-nlf-fi"]), "sv": ("swe", ["newseye-nlf-sv"]), "de": (None, ["reichsanzeiger", "austrian"]), "en": ("eng", [])}
scored = {os.path.basename(json.loads(l).get("xml") or "") for l in open("pages/scored/pages.jsonl")} | {os.path.basename(json.loads(l)["xml"]) for l in open("pages/dev/pages.jsonl")}
for l, (t, D) in SRC.items():
    C = collections.Counter(); n = 0
    for d in D:
        for f in glob.glob(f"{a.data}/{d}/**/*.xml", recursive=True):
            if os.path.basename(f) in scored or os.path.basename(f) in ("mets.xml", "metadata.xml"): continue
            try: p = ptruth.page(f)
            except Exception: continue
            n += 1
            for g in p["regions"]:
                for x in g["lines"]: C.update(words(x["text"])[1:-1])  # not the ends of a line, which can be parts of words
    W = {w for w, c in C.items() if c >= 2 and len(w) >= 3}; k = len(W)
    if t: W |= {w for x in open(f"lex/{t}.txt") for w in words(x) if len(w) >= 3}
    json.dump(sorted(W), open(f"lex/{l}.json", "w"), ensure_ascii=False); print(l, n, "pages", k, "from truth", len(W))
