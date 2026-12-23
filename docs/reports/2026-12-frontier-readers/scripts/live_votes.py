"""The live check-site tasks through votes.py's Batches code: same request for words, a yes/no request for column lines.
  python live_votes.py submit  --run live --tasks live.jsonl --clips / --rules DIR --model M --effort E
  python live_votes.py collect --run live ; python live_votes.py cost --run live
A task's `rules` names its rule file. Column tasks carry `gutter`: the crop with the line drawn, and the strip with the line hidden."""
import json
from PIL import Image, ImageDraw
import votes
GUTTER = {"type": "object", "additionalProperties": False, "required": ["choice"], "properties": {
    "choice": {"type": "string", "enum": ["a", "b", "unsure", "badcrop"]}}}
INTRO = ("The first picture shows a crop of a newspaper page with a proposed line drawn on it in red. The second is a close-up of the same "
    "stretch with the line hidden: a red tick at the top and one at the bottom mark where the line starts and ends.")
word = votes.params
def params(t, a):
    s = open(f"{a.rules}/{t['rules']}.md").read()
    if "gutter" not in t:
        p = word(t, a); p["system"] = votes.INTRO + "\n\n" + s[s.index("Rules:"):s.index("\nAnswer format:")].strip(); return p
    l = t["gutter"]; im = Image.open(t["crop"]).convert("RGB"); W, H = im.size
    x0, x1, y0, y1 = l["x"] * W, l.get("x1", l["x"]) * W, l["y0"] * H, l["y1"] * H
    pad, need = 24, 160 + abs(x1 - x0); sx, ty = max(0, int((x0 + x1) / 2 - need / 2)), max(0, int(y0 - pad))
    strip = im.crop((sx, ty, min(W, int(sx + need)), min(H, int(y1 + pad))))
    d = ImageDraw.Draw(strip); d.line([x0 - sx, max(0, y0 - ty - 14), x0 - sx, y0 - ty], fill=(224, 0, 0), width=3)
    d.line([x1 - sx, y1 - ty, x1 - sx, y1 - ty + 14], fill=(224, 0, 0), width=3)
    ImageDraw.Draw(im).line([x0, y0, x1, y1], fill=(224, 0, 0), width=2)
    return dict(model=a.model, max_tokens=16000, system=INTRO + "\n\n" + s[s.index("Question:"):s.index("\nAnswer format:")].strip(),
        output_config={"effort": a.effort, "format": {"type": "json_schema", "schema": GUTTER}},
        messages=[{"role": "user", "content": [votes.pic(im), votes.pic(strip), {"type": "text", "text": "Answer a for Yes, b for No."}]}])
votes.params = params
if __name__ == "__main__":
    votes.main()
