"""Pick the whole pages and write pages/<split>/pages.jsonl plus truth.
Scored: every page behind the frozen crops of fr/fi/sv, a hash-drawn 20 of de-rz81's 81, the 10 en-as pages. Dev: ONB, and NewsEye and
Reichsanzeiger pages behind no frozen crop.
  python pages.py --sets-root DIR --as-gold DIR      # the folder with sets/ and data/, and American Stories' gold_data"""
import argparse, collections, glob, hashlib, json, os
import ptruth
SETS = {"fr": ("new-newseye-bnf", "newseye-bnf"), "fi": ("new-newseye-nlf-fi", "newseye-nlf-fi"), "sv": ("new-newseye-nlf-sv", "newseye-nlf-sv"), "de": ("de-rz81", "reichsanzeiger")}
h = lambda s: hashlib.sha256(("frontier-pages:" + s).encode()).hexdigest()
sha = lambda p: hashlib.sha256(open(p, "rb").read()).hexdigest()
def xmls(d):
    F = [f for f in glob.glob(f"{ROOT}/data/{d}/**/*.xml", recursive=True) if os.path.basename(f) not in ("mets.xml", "metadata.xml")]
    m = collections.defaultdict(list)
    for f in sorted(F): m[os.path.splitext(os.path.basename(f))[0]].append(f)
    return m
def image(d, stem, f):
    c = [p for e in ("jpg", "tif", "png", "jpeg") for p in (os.path.join(os.path.dirname(f), f"{stem}.{e}"), f"{ROOT}/data/{d}/images/{stem}.{e}") if os.path.exists(p)]
    return c[0] if c else None
def row(split, lang, d, stem, f, img):
    try: t = ptruth.page(f)
    except Exception as e: print("skip", stem, repr(e)[:80]); return None
    if not img: print("no image", stem); return None
    return dict(id=f"{lang}/{stem}", lang=lang, image=img, sha256=sha(img), w=t["w"], h=t["h"], regions=[{k: r[k] for k in ("id", "type", "box", "lines")} for r in t["regions"]], other=t["other"], xml=f)
if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("--sets-root", required=True); ap.add_argument("--as-gold", required=True); a = ap.parse_args(); ROOT, AS = a.sets_root, a.as_gold
    out = collections.defaultdict(list); used = collections.defaultdict(set)
    for s in os.listdir(f"{ROOT}/sets"):
        p = f"{ROOT}/sets/{s}/manifest.jsonl"
        if os.path.exists(p):
            for r in map(json.loads, open(p)): used["x"].add(os.path.splitext(r.get("source_image") or "")[0])
    for lang, (s, d) in SETS.items():
        X = xmls(d); R = {r["source_image"]: r for r in map(json.loads, open(f"{ROOT}/sets/{s}/manifest.jsonl"))}
        pick = sorted(R, key=h)[:20] if lang == "de" else sorted(R)
        for i in pick:
            stem = os.path.splitext(i)[0]; F = X[stem]; f = next((x for x in F if "with-TableRegion" not in x), F[0]) if F else None
            if not f: print("no xml", stem); continue
            r = row("scored", lang, d, stem, f, image(d, stem, f))
            if r:
                assert r["sha256"] == R[i]["page_image_sha256"], i
                out["scored"].append(r)
        n = 0
        for stem in sorted((k for k in X if k not in used["x"]), key=h):
            if n == 4: break
            f = next((x for x in X[stem] if "with-TableRegion" not in x), X[stem][0]); r = row("dev", lang, d, stem, f, image(d, stem, f))
            if r: out["dev"].append(r); n += 1
    X = xmls("austrian"); n = 0
    for stem in sorted(X, key=h):
        if n == 4: break
        r = row("dev", "de-onb", "austrian", stem, X[stem][0], image("austrian", stem, X[stem][0]))
        if r: out["dev"].append(r); n += 1
    g = json.load(open(f"{AS}/gold_hand_transcription.json")); cat = {c["id"]: c["name"] for c in g["categories"]}
    for i in g["images"]:
        p = f"{AS}/gold_images/{i['file_name']}"
        reg = [dict(id=str(a["id"]), type=cat[a["category_id"]], box=[a["bbox"][0], a["bbox"][1], a["bbox"][0] + a["bbox"][2], a["bbox"][1] + a["bbox"][3]], text=a["text"], lines=[]) for a in g["annotations"] if a["image_id"] == i["id"]]
        out["scored"].append(dict(id="en/" + i["file_name"][:-4], lang="en", image=p, sha256=sha(p), w=i["width"], h=i["height"], regions=reg, other={}))
    for s, R in out.items():
        os.makedirs(f"pages/{s}", exist_ok=True)
        with open(f"pages/{s}/pages.jsonl", "w") as f: f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in R)
        for l in sorted({r["lang"] for r in R}):
            Q = [r for r in R if r["lang"] == l]; L = [x for r in Q for g in r["regions"] for x in g["lines"]]
            print(s, l, len(Q), "lines", len(L), "empty", sum(not x["text"] for x in L), "chars", sum(len(x["text"]) for x in L), "med size", sorted((r["w"], r["h"]) for r in Q)[len(Q) // 2])
