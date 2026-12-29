#!/usr/bin/env python3
"""Word box tasks (README.md, "Word boxes"): half a printed line for people to draw a box round each word.

Input, --regions: JSON lines {"region_id", "page_id", "image_path", "source"?, "label"?}, one picture of a block of print each,
image_path relative to --root. A region_id names one picture in the whole file: a repeated one is refused, because task and clip
names come from it. Output, the layout load.sh takes: clips/<lang>/<set>/*.jpg, tasks.jsonl, language.json, report.json.

Lines are found from ink alone. No reader's lines or boxes are used, so the strips favour none of the readers they will test.
Everything random comes from sha256 of --seed and the ids, so the same input gives the same tasks. Needs numpy and Pillow.
"""
import argparse
import hashlib
import json
import os
import re

SHORT, TALL = 0.5, 1.6   # a line's height over the region's median line height, to be used
MIN_H = 8                # pixels: a shorter run of ink rows is not a line
ON = 0.18                # a row belongs to a line when its ink is at least this share of a full row (the 95th percentile)
PAD = 0.2                # the strip reaches this many line heights past the line's ink above and below
ABOVE, SIDE = 1.4, 1.0   # line heights of print shown around the strip
MIDDLE = 0.4             # the line is split at the widest gap within this share of its width, around the centre
GAP = 0.3                # and only at a gap at least this many line heights wide, wider than most gaps between letters
RULE = 4.0               # line heights: an unbroken row of ink this long is a printed rule, not letters
EDGE = 0.12              # a column rule is looked for in this share of the picture's width at each side
MIN_W = 3.0              # line heights: a narrower strip is not used
BUILD_ONLY = {"clean", "equivalents", "glyphs", "glyph_font", "glyph_ligatures"}


def order(seed, *ids):
    return hashlib.sha256(":".join((seed,) + ids).encode()).hexdigest()


def runs(on):
    """[(start, end)] of the true stretches of a sequence, end not included."""
    out, start = [], None
    for i, v in enumerate(list(on) + [False]):
        if v and start is None:
            start = i
        elif not v and start is not None:
            out.append((start, i))
            start = None
    return out


def ink(grey):
    """Which pixels are ink: darker than Otsu's threshold."""
    import numpy as np
    hist = np.bincount(grey.ravel(), minlength=256).astype(float)
    w = np.cumsum(hist)
    m = np.cumsum(hist * np.arange(256))
    back = w[-1] - w
    ok = (w > 0) & (back > 0)
    score = np.zeros(256)
    score[ok] = (m[-1] * w[ok] / w[-1] - m[ok]) ** 2 / (w[ok] * back[ok])
    return grey <= int(score.argmax())


def text_lines(mask):
    """[(y0, y1)] of the printed lines in a half region, those of an ordinary height only."""
    import numpy as np
    # a column rule or a scan edge is ink in nearly every row: leave such pixel columns out
    keep = mask.mean(axis=0) < 0.7
    rows = mask[:, keep].sum(axis=1).astype(float)
    if not rows.any():
        return []
    full = np.percentile(rows, 95)
    found = [(a, b) for a, b in runs(rows >= ON * full) if b - a >= MIN_H]
    if not found:
        return []
    med = float(np.median([b - a for a, b in found]))
    return [(a, b) for a, b in found if SHORT * med <= b - a <= TALL * med]


def strip(mask, y0, y1, right):
    """(x0, x1, least, most) of half of a line: from its ink's end to the middle of the widest gap near the line's centre, and how far
    the strip may reach without touching the word across that gap. None when there is no such gap."""
    h = y1 - y0
    # a column with next to no ink is blank: specks don't close a gap
    cols = mask[y0:y1].sum(axis=0) > max(1, 0.05 * h)
    if any(b - a >= RULE * h for row in mask[y0:y1] for a, b in runs(row)):
        return None
    # a column rule goes on above and below the line, a letter doesn't: the line ends there, not in the next column
    W = mask.shape[1]
    tall = mask[max(0, y0 - int(0.7 * h)):y1 + int(0.7 * h)].mean(axis=0) > 0.8
    left, right_ = [b for _, b in runs(tall[:int(EDGE * W)])], [a for a, _ in runs(tall[W - int(EDGE * W):])]
    if left:
        cols[:left[-1] + 2] = False
    if right_:
        cols[max(0, W - int(EDGE * W) + right_[0] - 2):] = False
    spans = runs(cols)
    if not spans:
        return None
    x0, x1 = spans[0][0], spans[-1][1]
    lo, hi = x0 + (x1 - x0) * (0.5 - MIDDLE / 2), x0 + (x1 - x0) * (0.5 + MIDDLE / 2)
    gaps = [(b[0] - a[1], a[1], b[0]) for a, b in zip(spans, spans[1:]) if lo <= (a[1] + b[0]) / 2 <= hi]
    if not gaps:
        return None
    wide, a, b = max(gaps)
    mid = (a + b) // 2
    got = (mid, x1, a, W) if right else (x0, mid, 0, b)
    return got if wide >= GAP * h and got[1] - got[0] >= MIN_W * h else None


def strips(grey, seed, region, most):
    """Up to `most` strips of one region picture: [(focus px box, crop px box)]."""
    H, W = grey.shape
    mask = ink(grey)
    out, used = [], []
    # each line is judged on the half it will be cut from, where a tilted column blurs the rows least
    found = {side: text_lines(mask[:, W // 2:] if side else mask[:, :W // 2]) for side in (False, True)}
    todo = [(order(seed, region, str(int(side)), str(y0)), side, y0, y1) for side, ls in found.items() for y0, y1 in ls]
    for _, side, y0, y1 in sorted(todo):
        if len(out) == most:
            break
        if any(y0 < b and a < y1 for a, b in used):  # one strip a line
            continue
        x = strip(mask, y0, y1, side)
        if not x:
            continue
        h = y1 - y0
        focus = (max(x[2], int(x[0] - 0.15 * h)), max(0, int(y0 - PAD * h)), min(x[3], int(x[1] + 0.15 * h) + 1), min(H, int(y1 + PAD * h) + 1))
        crop = (max(0, int(focus[0] - SIDE * h)), max(0, int(focus[1] - ABOVE * h)), min(W, int(focus[2] + SIDE * h)), min(H, int(focus[3] + ABOVE * h)))
        used.append((y0, y1))
        out.append((focus, crop))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--regions", required=True)
    ap.add_argument("--root", required=True, help="folder image_path is relative to")
    ap.add_argument("--lang", default="en-boxes")
    ap.add_argument("--set", required=True)
    ap.add_argument("--seed", required=True)
    ap.add_argument("--pages", type=int, required=True, help="stop once this many pages gave a strip")
    ap.add_argument("--per-page", type=int, default=2)
    ap.add_argument("--language-config", required=True)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--max-width", type=int, default=1600)
    a = ap.parse_args(argv)
    if not re.match(r"^[A-Za-z0-9._-]{1,60}$", a.set):
        raise SystemExit(f"--set {a.set}: letters, digits, . _ - only")
    import numpy as np
    from PIL import Image
    by_page, seen = {}, set()
    with open(a.regions, encoding="utf-8") as f:
        for row in map(json.loads, f):
            if row["region_id"] in seen:
                raise SystemExit(f"region_id {row['region_id']} is there twice")
            seen.add(row["region_id"])
            by_page.setdefault(row["page_id"], []).append(row)
    report = {"pages_tried": 0, "pages": 0, "tasks": 0, "no_picture": [], "no_strip": []}
    clips = os.path.join(a.out_dir, "clips")
    os.makedirs(os.path.join(clips, a.lang, a.set), exist_ok=True)
    with open(os.path.join(a.out_dir, "tasks.jsonl"), "w", encoding="utf-8") as out:
        for page in sorted(by_page, key=lambda p: order(a.seed, p)):
            if report["pages"] == a.pages:
                break
            row = min(by_page[page], key=lambda r: order(a.seed, r["region_id"]))
            report["pages_tried"] += 1
            path = os.path.join(a.root, row["image_path"])
            if not os.path.isfile(path):
                report["no_picture"].append(row["region_id"])
                continue
            with Image.open(path) as im:
                grey = im.convert("L")
            got = strips(np.asarray(grey), a.seed, row["region_id"], a.per_page)
            if not got:
                report["no_strip"].append(row["region_id"])
                continue
            report["pages"] += 1
            for k, (fo, cr) in enumerate(got, 1):
                key = f"{a.lang}/{a.set}/{order(a.seed, row['region_id'], str(k))[:20]}"
                pic = grey.crop(cr)
                if pic.width > a.max_width:
                    pic = pic.resize((a.max_width, round(pic.height * a.max_width / pic.width)), Image.LANCZOS)
                pic.save(os.path.join(clips, key + ".jpg"), quality=88)
                w, h = cr[2] - cr[0], cr[3] - cr[1]
                focus = [round(v, 5) for v in ((fo[0] - cr[0]) / w, (fo[1] - cr[1]) / h, (fo[2] - cr[0]) / w, (fo[3] - cr[1]) / h)]
                task = {"id": f"{a.lang}/{a.set}/{key.rsplit('/', 1)[1]}~s", "lang": a.lang, "set": a.set, "kind": "boxes", "crop": key + ".jpg", "focus": focus}
                task.update({f: row[f] for f in ("source", "label") if row.get(f)})
                # crop_px is the picture's place in the region picture, to carry the drawn boxes back to it
                task["private"] = {"page_id": page, "region_id": row["region_id"], "crop_px": list(cr), "region_px": list(grey.size)}
                out.write(json.dumps(task, ensure_ascii=False) + "\n")
                report["tasks"] += 1
    with open(a.language_config, encoding="utf-8") as f:
        cfg = {k: v for k, v in json.load(f).items() if k not in BUILD_ONLY}
    for name, value in (("language.json", {**cfg, "examples": {}}), ("report.json", report)):
        with open(os.path.join(a.out_dir, name), "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=1)
    if report["pages"] < a.pages:
        print(f"only {report['pages']} of {a.pages} pages gave a strip")
    print(json.dumps({k: len(v) if isinstance(v, list) else v for k, v in report.items()}))


if __name__ == "__main__":
    main()
