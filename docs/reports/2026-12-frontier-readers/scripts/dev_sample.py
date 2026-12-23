"""Draw the development crops: 10 per language, from source pages that are in none of the scored sets.
  python dev_sample.py --root /mnt/usnm-lake/968-dev2-20261112 --out dev"""
import argparse, glob, hashlib, json, os, xml.etree.ElementTree as ET
from PIL import Image
ap = argparse.ArgumentParser(); ap.add_argument("--root", required=True); ap.add_argument("--out", required=True)
a = ap.parse_args(); R = a.root; os.makedirs(f"{a.out}/images", exist_ok=True)
used = set()
for m in glob.glob(f"{R}/sets/*/manifest.jsonl"):
    if "/bln-all/" in m: continue
    for l in open(m):
        r = json.loads(l); used.add(os.path.splitext(os.path.basename(r["source_image"]))[0])
h = lambda s: hashlib.sha256(("frontier-dev:" + s).encode()).hexdigest()
out = []
NS = "{*}"
for lang, d in [("de", "austrian"), ("fr", "newseye-bnf"), ("fi", "newseye-nlf-fi"), ("sv", "newseye-nlf-sv")]:
    n = 0
    for x in sorted(glob.glob(f"{R}/data/{d}/**/*.xml", recursive=True), key=lambda p: h(os.path.basename(p))):
        stem = os.path.splitext(os.path.basename(x))[0]
        if stem in used or n == 10: continue
        try: page = ET.parse(x).getroot().find(NS + "Page")
        except ET.ParseError: continue
        if page is None: continue
        img = os.path.join(os.path.dirname(x), page.get("imageFilename"))
        if not os.path.exists(img): continue
        regs = []
        for reg in page.iter():
            if not reg.tag.endswith("}TextRegion"): continue
            lines = [t for tl in reg.findall(NS + "TextLine")
                     for t in [tl.findtext(f"{NS}TextEquiv/{NS}Unicode") or ""] if t.strip()]
            text = "\n".join(lines); c = reg.find(NS + "Coords")
            if c is None or not c.get("points") or not 200 <= len(text) <= 1500: continue
            pts = [tuple(map(int, p.split(","))) for p in c.get("points").split()]
            xs, ys = zip(*pts); regs.append((reg.get("id"), text, (max(0, min(xs)), max(0, min(ys)), max(xs), max(ys))))
        if not regs: continue
        rid, text, box = min(regs, key=lambda r: h(stem + r[0]))
        im = Image.open(img).convert("RGB").crop(box); n += 1
        p = f"images/{lang}-{n:02}.jpg"; im.save(f"{a.out}/{p}", quality=95)
        out.append(dict(id=f"dev-{lang}/{n:02}", page=stem, ref=text, source=f"dev-{lang}", lang=lang, image=p, size=im.size))
rows = [json.loads(l) for l in open(f"{R}/sets/bln-all/crops.jsonl")]
rows = sorted((r for r in rows if 200 <= len(r["transcription"]) <= 1500), key=lambda r: h(r["crop_id"]))[:10]
for n, r in enumerate(rows, 1):
    im = Image.open(f"{R}/sets/bln-all/{r['image']}").convert("L"); p = f"images/en-{n:02}.png"; im.save(f"{a.out}/{p}")
    out.append(dict(id=f"dev-en/{n:02}", page=r["crop_id"], ref=r["transcription"], source="dev-en", lang="en", image=p, size=im.size))
with open(f"{a.out}/refs.jsonl", "w") as f:
    for r in out: f.write(json.dumps(r, ensure_ascii=False) + "\n")
print(len(out), {l: sum(r["lang"] == l for r in out) for l in ("en", "de", "fr", "fi", "sv")})
