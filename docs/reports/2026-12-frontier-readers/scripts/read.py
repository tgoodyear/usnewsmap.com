"""Read crops with Claude models through the Message Batches API.
  python read.py submit  --refs dev/refs.jsonl --images dev --run dev --model M --effort E
  python read.py collect --run dev            # fetch every ended batch of the run
  python read.py cost    --run dev
Each request is one crop and one fixed instruction. A crop taller than the API's 2,576 px limit goes as
consecutive strips in one request, cut at the row with the least ink, so that it isn't scaled down. Results: runs/<run>/<model>.<effort>.jsonl"""
import argparse, base64, collections, hashlib, io, json, os, sys
import anthropic
import numpy as np
from PIL import Image

PROMPT = ("Transcribe exactly the printed text in the image. Keep the original spelling, punctuation, line breaks and "
    "hyphenation. Do not correct or modernise anything, and do not add anything that is not printed. If a word is "
    "unreadable, write [?] for it. Output only the transcription.")
PARTS = " The images are consecutive parts of one column, from top to bottom. Transcribe them as one text."
MAX_TOKENS = 16000
LONG_EDGE = 2576  # rows of a strip; pages/whole.py lowers it for wide images
MAX_SIDE = 2576   # the size the API scales a larger picture down to; never changed
PRICE = {"claude-haiku-5-5": (.10, .50), "claude-sonnet-5-6": (2, 10), "claude-opus-5-6": (4, 20), "claude-fable-5-2": (8, 40)}
MAX_BYTES = 200 * 2**20

def strips(data):
    """The image's bytes as they are, or PNG strips of at most LONG_EDGE rows when it is taller than that."""
    im = Image.open(io.BytesIO(data)); w, h = im.size
    if h <= LONG_EDGE: return [data]
    g = np.asarray(im.convert("L"), float); ink = (g < (g.min() + g.max()) / 2).mean(axis=1)
    ink = np.convolve(ink, np.ones(5) / 5, "same"); cuts = [0]
    while h - cuts[-1] > LONG_EDGE:
        lo, hi = cuts[-1] + LONG_EDGE - 500, cuts[-1] + LONG_EDGE
        w0 = ink[lo:hi]; low = np.flatnonzero(w0 <= w0.min() + 1e-9); cuts.append(lo + int(low[len(low) // 2]))
    out = []
    for y0, y1 in zip(cuts, cuts[1:] + [h]):
        f = io.BytesIO(); im.crop((0, y0, w, y1)).save(f, "PNG"); out.append(f.getvalue())
    return out

def fit(data):
    """The API refuses a side over 8,000 px and scales any other picture down to MAX_SIDE. A wider piece is scaled to that size here."""
    im = Image.open(io.BytesIO(data))
    if max(im.size) <= 8000: return data
    k = MAX_SIDE / max(im.size); f = io.BytesIO(); im.resize((round(im.width * k), round(im.height * k)), Image.LANCZOS).save(f, "PNG"); return f.getvalue()

def params(model, effort, path):
    parts = [fit(d) for d in strips(open(path, "rb").read())]
    content = [{"type": "image", "source": {"type": "base64", "media_type": "image/png" if d[:4] == b"\x89PNG" else "image/jpeg",
                "data": base64.standard_b64encode(d).decode()}} for d in parts]
    content.append({"type": "text", "text": PROMPT + (PARTS if len(parts) > 1 else "")})
    return dict(model=model, max_tokens=MAX_TOKENS, output_config={"effort": effort}, messages=[{"role": "user", "content": content}])

def have(path):
    return {json.loads(l)["id"] for l in open(path)} if os.path.exists(path) else set()

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("cmd", choices=["submit", "collect", "cost"])
    ap.add_argument("--run", required=True); ap.add_argument("--refs"); ap.add_argument("--images")
    ap.add_argument("--model", choices=list(PRICE)); ap.add_argument("--effort")
    a = ap.parse_args(); d = f"runs/{a.run}"; os.makedirs(d, exist_ok=True); log = f"{d}/batches.jsonl"
    metas = [json.loads(l) for l in open(log)] if os.path.exists(log) else []
    if a.cmd == "submit":
        client = anthropic.Anthropic(); arm = f"{a.model}.{a.effort}"
        done = have(f"{d}/{arm}.jsonl") | {i for m in metas if m["arm"] == arm and not m.get("collected") for i in m["ids"].values()}
        todo = [r for r in map(json.loads, open(a.refs)) if r["id"] not in done]
        def chunks():  # sized by the encoded request: a strip saved as PNG can be larger than the JPEG it came from
            c, size = [], 0
            for r in todo:
                q = params(a.model, a.effort, os.path.join(a.images, r["image"])); s = len(json.dumps(q)) + 100
                if c and size + s > MAX_BYTES: yield c; c, size = [], 0
                c.append((r["id"], q)); size += s
            if c: yield c
        for c in chunks():
            b = client.messages.batches.create(requests=[{"custom_id": f"c{n}", "params": q} for n, (_, q) in enumerate(c)])
            with open(log, "a") as f:
                f.write(json.dumps({"batch": b.id, "arm": arm, "prompt_sha256": hashlib.sha256(PROMPT.encode()).hexdigest(),
                                    "ids": {f"c{n}": i for n, (i, _) in enumerate(c)}}) + "\n")
            print(arm, b.id, len(c))
    elif a.cmd == "collect":
        client = anthropic.Anthropic(); left = 0
        for m in metas:
            if m.get("collected"): continue
            if client.messages.batches.retrieve(m["batch"]).processing_status != "ended": left += 1; continue
            path = f"{d}/{m['arm']}.jsonl"; seen = have(path); bad = collections.Counter()
            with open(path, "a") as f:
                for r in client.messages.batches.results(m["batch"]):
                    i = m["ids"][r.custom_id]
                    if i in seen: continue
                    if "content filtering policy" in str(getattr(r.result, "error", "")):  # the output filter: a refusal under another name
                        f.write(json.dumps(dict(id=i, text="", stop="refusal", why="output filter", served=m["arm"].rsplit(".", 1)[0], tin=0, tout=0, think=0, batch=m["batch"])) + "\n"); continue
                    if r.result.type != "succeeded":
                        bad[r.result.type + ":" + str(getattr(getattr(r.result, "error", None), "error", ""))[:160]] += 1; continue
                    g = r.result.message; u = g.usage
                    f.write(json.dumps(dict(id=i, text="".join(b.text for b in g.content if b.type == "text"), stop=g.stop_reason,
                        why=getattr(getattr(g, "stop_details", None), "category", None),
                        served=g.model, tin=u.input_tokens, tout=u.output_tokens,
                        think=getattr(getattr(u, "output_tokens_details", None), "thinking_tokens", None), batch=m["batch"]), ensure_ascii=False) + "\n")
            m["collected"] = True
            if bad: print(m["arm"], dict(bad))
        with open(log, "w") as f: f.writelines(json.dumps(m) + "\n" for m in metas)
        print("still running:", left); sys.exit(3 if left else 0)
    else:
        total = 0
        for arm in sorted({m["arm"] for m in metas}):
            p = f"{d}/{arm}.jsonl"
            if not os.path.exists(p): continue
            R = [json.loads(l) for l in open(p)]
            if not R: continue
            pi, po = PRICE[arm.rsplit(".", 1)[0]]
            i, o = sum(r["tin"] for r in R), sum(r["tout"] for r in R); usd = (i * pi + o * po) / 2e6; total += usd
            print(f"{arm:26} n={len(R):5} in={i/len(R):7.0f} out={o/len(R):7.0f} think={sum(r['think'] or 0 for r in R)/len(R):6.0f} "
                  f"${usd:.3f}  ${usd/len(R)*1000:.2f}/1000", dict(collections.Counter(r["stop"] for r in R)), {r["served"] for r in R})
        print(f"total ${total:.2f} at batch prices")
if __name__ == "__main__": main()
