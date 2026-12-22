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
COARSE = 4  # the first search is on pictures this many times smaller
COARSE_SCORE = 0.9  # every place that reaches this on the smaller pictures is checked at full size
PLACES = 100  # with more places than this, a match is never taken to be the only one
MAX_WIDTH = 1600  # a stored picture is at most this wide (en_pick.MAX_LINE_WIDTH), so one this wide may have been scaled
FIELDS = ("line", "box")


# ---------------------------------------------------------------- finding a picture on its page

def correlation(a, b) -> float:
    """The correlation of two equal-sized arrays; 0 when either is flat."""
    import numpy as np
    a, b = a - a.mean(), b - b.mean()
    d = float(np.sqrt((a * a).sum() * (b * b).sum()))
    return float((a * b).sum()) / d if d > 0 else 0.0


def shrink(a, by: int):
    h, w = a.shape[0] // by * by, a.shape[1] // by * by
    return a[:h, :w].reshape(h // by, by, w // by, by).mean(axis=(1, 3))


class Page:
    """A page scan prepared for searching: its pixels, and its smaller copy's transform and running sums."""

    def __init__(self, img):
        import numpy as np
        self.img = img
        self.full = np.asarray(img, dtype=np.float32)
        self.small = shrink(self.full, COARSE)
        self.small = self.small - self.small.mean()
        self.shape = [1 << (n - 1).bit_length() for n in self.small.shape]
        self.fft = np.fft.rfft2(self.small, self.shape)
        pad = lambda a: np.pad(a.astype(np.float64).cumsum(0).cumsum(1), ((1, 0), (1, 0)))  # noqa: E731
        self.sums, self.squares = pad(self.small), pad(self.small ** 2)

    def find(self, clip):
        """((x, y), score, next score) of the best place of the array `clip` on the page, and the best score anywhere else on
        it; scores are 0 when it doesn't fit."""
        import numpy as np
        h, w = clip.shape
        H, W = self.full.shape
        if h > H or w > W or h < COARSE * 4 or w < COARSE * 4:
            return (0, 0), 0.0, 0.0
        places = []  # (score on the small copies, x, y)
        for dy in range(COARSE):  # a copy can start anywhere in a block of the small page, so each start is searched for
            for dx in range(COARSE):
                score = self.coarse(shrink(clip[dy:, dx:], COARSE))
                rows, cols = np.nonzero(score >= min(COARSE_SCORE, float(score.max())))
                places += [(float(score[r, c]), int(c) * COARSE - dx, int(r) * COARSE - dy) for r, c in zip(rows, cols)]
        found = []  # (score, x, y) at full size, one for each place looked at
        looked = []
        for _, cx, cy in sorted(places, reverse=True):
            if any(abs(cx - u) <= COARSE and abs(cy - v) <= COARSE for u, v in looked):
                continue
            if len(looked) == PLACES:  # too many to tell that one of them is the only one
                return max(found)[1:], max(found)[0], 1.0
            looked.append((cx, cy))
            for y in range(max(0, cy - COARSE), min(H - h, cy + COARSE) + 1):
                for x in range(max(0, cx - COARSE), min(W - w, cx + COARSE) + 1):
                    found.append((correlation(self.full[y:y + h, x:x + w], clip), x, y))
        if not found:
            return (0, 0), 0.0, 0.0
        best, x, y = max(found)
        apart = [s for s, u, v in found if max(abs(u - x), abs(v - y)) >= COARSE * 3]
        return (x, y), best, max(apart, default=0.0)

    def coarse(self, t):
        """The correlation of the small array `t` with the small page at every place it fits."""
        import numpy as np
        t = t - t.mean()
        th, tw = t.shape
        rows, cols = self.small.shape[0] - th + 1, self.small.shape[1] - tw + 1
        num = np.fft.irfft2(self.fft * np.conj(np.fft.rfft2(t, self.shape)), self.shape)[:rows, :cols]
        window = lambda s: s[th:, tw:] - s[:-th, tw:] - s[th:, :-tw] + s[:-th, :-tw]  # noqa: E731
        var = window(self.squares) - window(self.sums) ** 2 / t.size
        return num / np.sqrt(np.maximum(var, 1e-3 * t.size) * max(float((t * t).sum()), 1e-9))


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
    (ox, oy), score, other = page.find(np.asarray(clip_img, dtype=np.float32))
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
