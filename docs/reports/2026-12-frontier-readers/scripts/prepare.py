"""Join the frozen sets: refs.jsonl (truth and image path) and one readings file per existing reader, with the short set names.
  python prepare.py --sets-root DIR --en-as DIR --out DIR [--en-as-xiaomi FILE --en-as-qwen8b FILE]
Checks every set against the SHA-256 of its freeze record before writing anything."""
import argparse, hashlib, json, os
ap = argparse.ArgumentParser()
for n in ("sets-root", "en-as", "out"): ap.add_argument("--" + n, required=True)
ap.add_argument("--en-as-xiaomi"); ap.add_argument("--en-as-qwen8b"); a = ap.parse_args(); R = a.sets_root
NAME = {"new-newseye-bnf": "fr-new", "new-newseye-nlf-fi": "fi-new", "new-newseye-nlf-sv": "sv-new"}
FROZEN = {  # manifest.jsonl, crops.jsonl: docs/reports/2026-11-reader-comparison/protocol.md and 2026-12-alto-position
    "en-op": "249dc92e 58840d33", "fr-52": "5676554f fe4db972", "fi-52": "2efcd634 ccf867f7", "sv-52": "b478110f 876f3767",
    "new-newseye-bnf": "35b28f76 48be1ee6", "new-newseye-nlf-fi": "147a5a6e 9acd2413", "new-newseye-nlf-sv": "14cdd584 5bba97e0",
    "de-rz81": "3424d29a 1b832551", "de-nzz": "0a3ebeb3 b36c876b", "en-as": "eafddeb4 37f188de"}
rows = lambda p: [json.loads(l) for l in open(p)]
image, truth = {}, {}
for s, want in FROZEN.items():
    d = a.en_as if s == "en-as" else f"{R}/sets/{s}"
    got = " ".join(hashlib.sha256(open(f"{d}/{f}.jsonl", "rb").read()).hexdigest()[:8] for f in ("manifest", "crops"))
    if got != want: raise SystemExit(f"{s}: {got}, frozen as {want}")
    text = {r["crop_id"]: r["transcription"] for r in rows(f"{d}/crops.jsonl")}
    for r in rows(f"{d}/manifest.jsonl"):
        i, p = f"{s}/{r['crop_id']}", f"{d}/{r['image']}"
        if hashlib.sha256(open(p, "rb").read()).hexdigest() != r["crop_sha256"]: raise SystemExit(f"{i}: the picture isn't the frozen one")
        image[i], truth[i] = p, (r["page_id"], text[r["crop_id"]])
def check(i, page, r):
    """The joined refs.jsonl files have no freeze record of their own, so page and truth must equal the frozen manifest and crops."""
    if (page, r["ref"]) != truth[i]: raise SystemExit(f"{i}: page or truth differs from the frozen set")
    return r
def short(i, en_as=False):
    s, c = ("en-as", i) if en_as else i.split("/", 1)
    return f"{NAME.get(s, s)}/{c}"
refs = []
for r in rows(f"{R}/refs.jsonl"): refs.append(check(r["id"], r["page"].split("/", 1)[1], r) | {"id": short(r["id"]), "source": NAME.get(r["source"], r["source"]), "image": image[r["id"]]})
for r in rows(f"{a.en_as}/results/refs.jsonl"): refs.append(check("en-as/" + r["id"], r["page"], r) | {"id": short(r["id"], True), "source": "en-as", "image": image["en-as/" + r["id"]]})
os.makedirs(a.out, exist_ok=True); ids = {r["id"] for r in refs}; assert len(ids) == len(refs) == 1766, len(ids)
def write(name, out):
    with open(f"{a.out}/{name}.jsonl", "w") as f: f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in out)
write("refs", refs)
gemma = f"{R}/ab-gemma-20261201/score/hyps-g-"
for name, main, extra in [("tess6", f"{R}/hyps/tess6.jsonl", f"{a.en_as}/results/tess-psm6/outputs.jsonl"),
        ("tess3", f"{R}/hyps/tess3.jsonl", f"{a.en_as}/results/tess-psm3/outputs.jsonl"),
        ("loc", f"{R}/hyps/loc.jsonl", f"{a.en_as}/results/loc/outputs.jsonl"),
        ("xiaomi", gemma + "x08-base.jsonl", a.en_as_xiaomi), ("qwen8b", gemma + "q8b-base.jsonl", a.en_as_qwen8b)]:
    out = [{"id": short(r["id"]), "text": r.get("text") or ""} for r in rows(main)]
    if extra: out += [{"id": short(r.get("id") or r["crop_id"], True), "text": r.get("text") or ""} for r in rows(extra)]
    out = [r for r in out if r["id"] in ids]; write(name, out); print(name, len(out), sum(not r["text"].strip() for r in out), "empty")
