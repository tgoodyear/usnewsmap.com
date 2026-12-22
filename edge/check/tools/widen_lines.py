"""Cut wider line pictures for loaded tasks whose line picture shows little more than the word.

An OCR line that holds one or two words gave a line picture that is the word crop again. New builds cut those wider
(line_clip.context_window); this tool does the same for tasks that are already loaded. It changes a task's `line` (a new
clip key: clips are cached for good) and `box` (the word's place in the new picture), and nothing else. The word crop,
the readings, the answers and the side key are not touched, and `cut` never reads a task's readings.

cut, where the page scans are (needs Pillow and numpy):
  --rows FILE   JSON lines of {"id", "line", "box", "scans": [page scan, ...]}: the loaded clip key and box, and where
                that page's scan may be. A task whose word fills no more than line_clip.CONTEXT_SHARE of its picture is skipped.
  --clips DIR   the loaded line pictures, DIR/<clip key>
  --out-dir DIR writes patches.jsonl ({"id", "old_line", "old_box", "line", "box"}), clips/ and report.json

The task bodies hold no page coordinates, so the picture is found on its scan by matching the pixels. A match counts only
at a correlation of MIN_SCORE or more, and only when no other place on the page reaches it too; the rest are listed in
report.json with the reason and keep their picture.

load, from the operator's machine (standard library only): checks every patch against the site's current bodies, sends the
clips, then sends each new body with `if_body`, the stored text it read, so a body changed meanwhile is left alone and
reported. Then it reads the bodies back. A task that already has its new picture and box is skipped, so a load that stopped
part way can be run again. Without --yes it stops after the checks and changes nothing.

  python3 widen_lines.py cut --rows rows.jsonl --clips CLIPS --out-dir OUT
  python3 widen_lines.py load --vault NAME --out-dir OUT [--yes]
"""
import argparse
import collections
import contextlib
import hashlib
import io
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import line_clip  # noqa: E402
import recompute_marks as rm  # noqa: E402

MIN_SCORE = 0.95  # correlation of the loaded picture with the scan under it
SMALLEST = 16  # a picture with a side shorter than this is not searched for
APART = 12  # a match this many pixels away from the best one, across or down, is another place
BAND = 1024  # rows of the page searched at a time, to bound the memory
MAX_WIDTH = 1600  # a stored picture is at most this wide (en_pick.MAX_LINE_WIDTH), so one this wide may have been scaled
FIELDS = ("line", "box")


# ---------------------------------------------------------------- finding a picture on its page

def smooth(n: int) -> int:
    """The smallest number of at least n with no prime factor above 5: a fast transform size."""
    while True:
        m = n
        for f in (2, 3, 5):
            while m % f == 0:
                m //= f
        if m == 1:
            return n
        n += 1


def correlations(page, clip):
    """The correlation of the array `clip` with the array `page` at every place it fits, 0 where either is flat. Both hold
    whole numbers, so the running sums are exact and a flat place is known for certain."""
    import numpy as np
    h, w = clip.shape
    rows, cols = page.shape[0] - h + 1, page.shape[1] - w + 1
    t = clip - clip.mean()
    norm = float((t * t).sum())
    if clip.min() == clip.max():
        return np.zeros((rows, cols))
    shape = [smooth(n) for n in page.shape]
    num = np.fft.irfft2(np.fft.rfft2(page, shape) * np.conj(np.fft.rfft2(t, shape)), shape)[:rows, :cols]

    def window(a):
        s = np.pad(a.cumsum(0).cumsum(1), ((1, 0), (1, 0)))
        return s[h:, w:] - s[:-h, w:] - s[h:, :-w] + s[:-h, :-w]
    var = window(page * page) - window(page) ** 2 / clip.size
    flat = var < 0.25  # whole numbers that are not all the same have at least (n - 1) / n
    return np.where(flat, 0.0, num / np.sqrt(np.where(flat, 1.0, var) * norm))


class Page:
    """A page scan and its pixels."""

    def __init__(self, img):
        import numpy as np
        self.img = img
        self.full = np.asarray(img, dtype=np.uint8)

    def find(self, clip):
        """((x, y), score, next score) of the best place of the array `clip` on the page, and the best score anywhere else on
        it; scores are 0 when it doesn't fit or is one flat colour. Every place is scored at full size."""
        import numpy as np
        h, w = clip.shape
        H, W = self.full.shape
        if h > H or w > W or min(h, w) < SMALLEST or clip.min() == clip.max():
            return (0, 0), 0.0, 0.0
        clip = clip.astype(np.float64) - 128
        scores = np.concatenate([correlations(self.full[y:y + BAND + h - 1].astype(np.float64) - 128, clip).astype(np.float32)
                                 for y in range(0, H - h + 1, BAND)])
        y, x = (int(n) for n in np.unravel_index(scores.argmax(), scores.shape))
        best = float(scores[y, x])
        scores[max(0, y - APART + 1):y + APART, max(0, x - APART + 1):x + APART] = 0
        return (x, y), best, max(0.0, float(scores.max()))


# ---------------------------------------------------------------- cut

def new_key(row: dict, data: bytes) -> str:
    """The clip key of the widened picture `data`. It is named after the task, since several words can share one line picture,
    and after its content, so another cut never overwrites a picture that is already in use."""
    folder = row["line"].rpartition("/")[0]
    stem = row["id"].split("/", 2)[2].replace("~", "_w")
    return line_clip.context_key(f"{folder}/{stem}_{hashlib.sha256(data).hexdigest()[:12]}.jpg")


def widen(page: Page, clip_img, row: dict):
    """(new picture, new box, score), or (None, reason, score)."""
    import numpy as np
    if clip_img.size[0] >= MAX_WIDTH:
        return None, "the loaded picture may have been scaled", 0.0
    (ox, oy), score, other = page.find(np.asarray(clip_img))
    if score < MIN_SCORE:
        return None, "not found on the scan", score
    if other >= MIN_SCORE:
        return None, "found in more than one place", score
    cw, ch = clip_img.size
    bx, by, bw, bh = row["box"]
    word = [ox + bx * cw, oy + by * ch, bw * cw, bh * ch]
    window = line_clip.context_window((ox, oy, ox + cw, oy + ch), word, page.img.size)
    if not window:
        return None, "no wider picture on this page", score
    x0, y0, x1, y1 = window
    img = page.img.crop(window)
    if img.size[0] > MAX_WIDTH:
        img = img.resize((MAX_WIDTH, max(1, round(img.size[1] * MAX_WIDTH / img.size[0]))))
    w, h = x1 - x0, y1 - y0
    return img, [round((word[0] - x0) / w, 4), round((word[1] - y0) / h, 4), round(word[2] / w, 4), round(word[3] / h, 4)], score


def cut(a) -> int:
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None
    for name in ("patches.jsonl", "report.json"):  # a cut that fails must not leave an earlier run's patches to load
        with contextlib.suppress(FileNotFoundError):
            os.remove(os.path.join(a.out_dir, name))
    rows = [json.loads(l) for l in rm.read_text(a.rows).splitlines() if l.strip()]
    if len({r["id"] for r in rows}) != len(rows):
        raise rm.Refused("a task is listed twice")
    left, patches = {}, []
    by_page = collections.defaultdict(list)
    for r in rows:
        if r["box"][2] <= line_clip.CONTEXT_SHARE:
            left[r["id"]] = {"reason": "shows enough already"}
        elif not r.get("scans"):
            left[r["id"]] = {"reason": "no page scan"}
        else:
            by_page[tuple(r["scans"])].append(r)
    for scans, group in sorted(by_page.items()):
        for scan in scans:  # the same page may be kept more than once, at different sizes: the first that matches is used
            todo = [r for r in group if left.get(r["id"], {}).get("retry", True)]
            if not todo:
                break
            try:
                page = Page(Image.open(scan).convert("L"))
            except OSError as e:
                for r in todo:
                    left.setdefault(r["id"], {"reason": f"scan can't be read ({type(e).__name__})", "retry": True})
                continue
            for r in todo:
                try:
                    old = Image.open(os.path.join(a.clips, r["line"])).convert("L")
                except OSError as e:
                    left[r["id"]] = {"reason": f"line picture can't be read ({type(e).__name__})", "retry": False}
                    continue
                img, box, score = widen(page, old, r)
                if img is None:
                    left[r["id"]] = {"reason": box, "score": round(score, 4), "retry": box == "not found on the scan"}
                    continue
                left[r["id"]] = {"reason": "cut", "retry": False}
                jpeg = io.BytesIO()
                img.save(jpeg, "JPEG", quality=a.quality)
                key = new_key(r, jpeg.getvalue())
                path = os.path.join(a.out_dir, "clips", key)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as f:
                    f.write(jpeg.getvalue())
                patches.append({"id": r["id"], "old_line": r["line"], "old_box": r["box"], "line": key, "box": box,
                                "sha256": hashlib.sha256(jpeg.getvalue()).hexdigest(), "score": round(score, 4)})
    left = {i: {k: x for k, x in v.items() if k != "retry"} for i, v in left.items() if v["reason"] != "cut"}
    patches.sort(key=lambda p: p["id"])
    os.makedirs(a.out_dir, exist_ok=True)
    with open(os.path.join(a.out_dir, "patches.jsonl"), "w", encoding="utf-8") as f:
        f.writelines(json.dumps(p, ensure_ascii=False) + "\n" for p in patches)
    report = {"read": len(rows), "cut": len(patches), "left": collections.Counter(v["reason"] for v in left.values()),
              "cut_by_set": collections.Counter("/".join(p["id"].split("/")[:2]) for p in patches), "left_tasks": left}
    rm.write_json(os.path.join(a.out_dir, "report.json"), report)
    print(json.dumps({k: v for k, v in report.items() if k != "left_tasks"}, ensure_ascii=False, indent=1))
    return 0


# ---------------------------------------------------------------- load

def patched(record: dict, patch: dict) -> dict:
    """The record with the patch's `line` and `box` in place of the old ones, every other key as it was."""
    if record.get("line") != patch["old_line"] or rm.js_numbers(record.get("box")) != rm.js_numbers(patch["old_box"]):
        raise rm.Refused(f"{patch['id']}: the site's line picture or box is not the one this patch was made from")
    return {k: patch[k] if k in FIELDS else v for k, v in record.items()}


def applied(record: dict, patch: dict) -> bool:
    """True when the record already has the patch's picture and box."""
    return record.get("line") == patch["line"] and rm.js_numbers(record.get("box")) == rm.js_numbers(patch["box"])


def load(a, site) -> int:
    patches = [json.loads(l) for l in rm.read_text(os.path.join(a.out_dir, "patches.jsonl")).splitlines() if l.strip()]
    clips = {}
    for p in patches:
        with open(os.path.join(a.out_dir, "clips", p["line"]), "rb") as f:
            clips[p["line"]] = f.read()
        if hashlib.sha256(clips[p["line"]]).hexdigest() != p["sha256"]:
            raise rm.Refused(f"{p['line']}: not the clip the patch was made with")
    if len(clips) != len(patches) or len({p["id"] for p in patches}) != len(patches):
        raise rm.Refused("a task or a clip key is listed twice")
    texts = {}
    old = {r["id"]: r for r in site.dump_records(texts)}
    missing = [p["id"] for p in patches if p["id"] not in old]
    if missing:
        raise rm.Refused(f"{len(missing)} tasks are not on the site: " + ", ".join(missing[:5]))
    todo = [p for p in patches if not applied(old[p["id"]], p)]
    new = {p["id"]: rm.js_numbers(patched(old[p["id"]], p)) for p in todo}
    print(f"{len(new)} tasks match the site's bodies; {len(patches) - len(todo)} already have their new picture; "
          f"{len(old) - len(patches)} others stay as they are")
    if not a.yes:
        print("nothing sent (no --yes)")
        return 0
    for p in todo:
        site.put_clip(p["line"], clips[p["line"]])
    print(f"{len(todo)} clips sent")
    stale, ids = [], list(new)
    for i in range(0, len(ids), rm.CHUNK):
        res = site.post_tasks([json.dumps({**new[t], "if_body": texts[t]}, ensure_ascii=False, separators=(",", ":")) for t in ids[i:i + rm.CHUNK]])
        stale += res.get("stale", [])
    after = {r["id"]: r for r in site.dump_records()}
    wrong = [t for t in ids if t not in stale and after.get(t) != new[t]]
    others = [t for t in old if t not in new and after.get(t) != old[t]]
    print(f"{len(ids) - len(stale) - len(wrong)} bodies read back as sent, {len(wrong)} not, {len(stale)} changed meanwhile and left alone; "
          f"{len(others)} other tasks changed")
    if stale or wrong or others:
        print("  check the site: " + ", ".join((wrong + stale + others)[:5]), file=sys.stderr)
        return 1
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], allow_abbrev=False)
    sub = ap.add_subparsers(dest="action", required=True)
    c = sub.add_parser("cut")
    c.add_argument("--rows", required=True)
    c.add_argument("--clips", required=True)
    c.add_argument("--quality", type=int, default=85)
    p = sub.add_parser("load")
    p.add_argument("--vault", required=True)
    p.add_argument("--site", default=rm.DEFAULT_SITE)
    p.add_argument("--yes", action="store_true", help="send the clips and bodies; without it, only the checks run")
    for s in (c, p):
        s.add_argument("--out-dir", required=True)
    a = ap.parse_args(argv)
    try:
        return cut(a) if a.action == "cut" else load(a, rm.Site(a.site, rm.vault_token(a.vault)))
    except rm.Refused as e:
        print(f"REFUSED {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
