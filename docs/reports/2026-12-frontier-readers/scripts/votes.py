"""Votes on check.usnewsmap.com word tasks through the Message Batches API. Votes go to files here and nowhere else.
  python votes.py submit  --run gold --tasks tasks.jsonl --clips DIR --rules DIR --model M --effort E
  python votes.py collect --run gold
  python votes.py cost    --run gold
Each request is one task: the line picture with the word outlined, the word's own picture, and two readings. Which reading is
called a is set per task by sha256("frontier-votes:"+id); collect turns the answer back. Only the word schema has a text field, and
the yes/no request for a column line is never swapped, so its answer is kept as given. The side key and every other private field stay out of the request."""
import argparse, base64, collections, hashlib, io, json, os, sys
import anthropic
from PIL import Image, ImageDraw

INTRO = ("The first picture shows a line of old newspaper print with one word outlined in red. The second is the same word cropped "
    "on its own. The message gives two readings of the word, a and b. Decide what the print says.")
SCHEMA = {"type": "object", "additionalProperties": False, "required": ["choice", "text"], "properties": {
    "choice": {"type": "string", "enum": ["a", "b", "neither", "unsure", "notext", "badcrop"]},
    "text": {"type": "string", "description": "What the print says, only when choice is neither. Otherwise empty."}}}
PRICE = {"claude-haiku-5-5": (.10, .50), "claude-sonnet-5-6": (2, 10), "claude-opus-5-6": (4, 20), "claude-fable-5-2": (8, 40)}

def swapped(i): return hashlib.sha256(("frontier-votes:" + i).encode()).digest()[0] & 1

def system(rules_dir, lang):
    s = open(f"{rules_dir}/{lang}.md").read()
    return INTRO + "\n\n" + s[s.index("Rules:"):s.index("\nAnswer format:")].strip()

def pic(im):
    f = io.BytesIO(); im.save(f, "PNG")
    return {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.standard_b64encode(f.getvalue()).decode()}}

def params(t, a):
    b = t["body"]; line = Image.open(f"{a.clips}/{b['line']}").convert("RGB"); W, H = line.size; x, y, w, h = b["box"]
    ImageDraw.Draw(line).rectangle([max(0, x * W - 3), max(0, y * H - 3), min(W - 1, (x + w) * W + 3), min(H - 1, (y + h) * H + 3)], outline=(220, 0, 0), width=2)
    ra, rb = (b["b"], b["a"]) if swapped(t["id"]) else (b["a"], b["b"])
    return dict(model=a.model, max_tokens=16000, system=system(a.rules, t["lang"].split("-")[0]),
        output_config={"effort": a.effort, "format": {"type": "json_schema", "schema": SCHEMA}},
        messages=[{"role": "user", "content": [pic(line), pic(Image.open(f"{a.clips}/{b['word']}").convert("RGB")),
            {"type": "text", "text": f"Reading a: {ra}\nReading b: {rb}"}]}])

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("cmd", choices=["submit", "collect", "cost"]); ap.add_argument("--run", required=True)
    for n in ("tasks", "clips", "rules", "effort"): ap.add_argument("--" + n)
    ap.add_argument("--model", choices=list(PRICE)); a = ap.parse_args()
    d = f"votes/{a.run}"; os.makedirs(d, exist_ok=True); log = f"{d}/batches.jsonl"
    metas = [json.loads(l) for l in open(log)] if os.path.exists(log) else []
    have = lambda p: {json.loads(l)["task"] for l in open(p)} if os.path.exists(p) else set()
    if a.cmd == "submit":
        client = anthropic.Anthropic(); arm = f"{a.model}.{a.effort}"
        done = have(f"{d}/{arm}.jsonl") | {i for m in metas if m["arm"] == arm and not m.get("collected") for i in m["ids"].values()}
        todo = [t for t in map(json.loads, open(a.tasks)) if t["id"] not in done]
        for k in range(0, len(todo), 1000):
            c = todo[k:k + 1000]
            b = client.messages.batches.create(requests=[{"custom_id": f"t{n}", "params": params(t, a)} for n, t in enumerate(c)])
            with open(log, "a") as f: f.write(json.dumps({"batch": b.id, "arm": arm, "ids": {f"t{n}": t["id"] for n, t in enumerate(c)}}) + "\n")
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
                    if r.result.type != "succeeded": bad[r.result.type] += 1; continue
                    g = r.result.message; raw = "".join(b.text for b in g.content if b.type == "text")
                    try: v = json.loads(raw) if g.stop_reason == "end_turn" else None
                    except json.JSONDecodeError: v = None
                    choice, text = (v["choice"], v.get("text", "")) if v else ("unsure", "")
                    if v and "text" in v and choice in "ab" and swapped(i): choice = "ba"["ab".index(choice)]
                    f.write(json.dumps(dict(task=i, choice=choice, text=text, parsed=bool(v), stop=g.stop_reason, served=g.model,
                        tin=g.usage.input_tokens, tout=g.usage.output_tokens, batch=m["batch"]), ensure_ascii=False) + "\n")
            m["collected"] = True
            if bad: print(m["arm"], dict(bad), "not recorded: run submit again")
        with open(log, "w") as f: f.writelines(json.dumps(m) + "\n" for m in metas)
        print("still running:", left); sys.exit(3 if left else 0)
    else:  # tokens and money only, never the choices
        for arm in sorted({m["arm"] for m in metas}):
            if not os.path.exists(f"{d}/{arm}.jsonl"): continue
            R = [json.loads(l) for l in open(f"{d}/{arm}.jsonl")]
            if not R: continue
            pi, po = PRICE[arm.rsplit(".", 1)[0]]
            usd = sum(r["tin"] * pi + r["tout"] * po for r in R) / 2e6
            print(f"{arm:26} n={len(R)} in={sum(r['tin'] for r in R)/len(R):.0f} out={sum(r['tout'] for r in R)/len(R):.0f} "
                  f"${usd:.3f} ${usd/len(R)*1000:.3f}/1000 unparsed={sum(not r['parsed'] for r in R)} {dict(collections.Counter(r['stop'] for r in R))}")
if __name__ == "__main__": main()
