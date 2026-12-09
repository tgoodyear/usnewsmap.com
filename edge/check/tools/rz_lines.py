"""Lines for a check-site control set from Reichsanzeiger-GT: its reference text against frak2021 (de/rz-controls).

Pages: the Reichsanzeiger GT-PAGE pages in --years that are not GPU-study pages (--gpu-study-pages), ordered by
md5(seed||stem). frak2021 reads the whole page once (PSM 3, 300 DPI, the deployed image, ALTO output; --engine-cmd), and
its page ALTO is kept in OUT/alto/<stem>.xml, so a second build reads the same words.

Which GT line a frak2021 word belongs to (assign_words): the GT TextLines whose box holds the word's horizontal centre
are its candidates, and the word goes to the one candidate whose box covers the most of the word's height, when that is
at least MIN_OVERLAP of it. A word goes to one line only. Every TextLine of the page takes part, so a word of a line the
build cannot use is not given to the line beside it. The first build of the set (v1) gave a line every word whose centre
was in its box. GT line boxes are loose, so a line also got words of the printed lines above and below, and those words
became tasks whose crop showed another line.

A page's usable lines are its TextLines with at least --min-words words, at least 90% Latin-script letters, not merged
(merged_lines.py rule on the GT line boxes), with frak2021 words, with no two of those words overlapping sideways
by more than OVERLAP_TOL of the narrower one (crowded: such a line still holds words of two printed lines), and with
words whose median height is at least MIN_WORD_HEIGHT of the GT line box's height (unread otherwise: frak2021 boxed
specks there, not the line's words, and a speck's text would be paired with a reference word). A crowded or unread line
is not used at all. Usable lines are ordered by md5(seed||stem||line id). Lines are taken in rounds until --lines: round k
takes every page's k-th usable line, pages in their md5 order (so round 1 is one line per page). With --picks (an earlier
build's picks.tsv) the lines are that build's lines in its order instead, and a pick that is no longer usable is left
out and written to OUT/dropped-picks.tsv with the reason. A pick whose page this build did not read (no page image and
no kept ALTO, a failed engine run, or a page outside the selection) stops the build: its line would be missing from the
set without the rules having left it out.

Reading a is frak2021 (it has the word boxes build_tasks.py needs), reading b is the GT line (`a_is` tesseract, `b_is`
reference per line). A line image is the GT line box with LINE_PAD of its height on every side; the row's `line_box` is
the GT line box in that image, for build_tasks.py --clip-gap. Writes OUT/lines.jsonl, OUT/lines/<id>.png,
OUT/merged-lines.jsonl, OUT/picks.tsv and OUT/alto/<stem>.xml. Needs Pillow.

Reichsanzeiger-GT (UB Mannheim) is CC0 1.0. Its page images are fetched by a person: the image host's robots.txt asks
automated clients not to. A rebuild from an earlier build's picks needs no page image when that build's output is kept:
with --line-images (the earlier build's output folder) a page with no image under --images is read from its ALTO in
OUT/alto, and each picked line's image is the earlier build's file, copied byte for byte. The rebuild stops when that file
is missing or is not the size this build would crop (a page's size is not known without its image, so a line whose box
and pad reach past the page's right or bottom edge stops it).

  python3 rz_lines.py --gt-dir DIR [--images DIR] --gpu-study-pages FILE --out DIR \
    --engine-cmd 'podman run ... {imgdir} ... {imgname}' [--lines 20] [--seed 20261121] [--years 1850-1920]
    [--picks picks.tsv [--line-images EARLIER_OUT]]
"""
import argparse
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import statistics
import subprocess
import sys
import unicodedata
import xml.etree.ElementTree as ET

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # `python3 -I` leaves the script directory off the path
import merged_lines  # noqa: E402

MIN_OVERLAP = 0.5  # a word goes to a GT line only when the line's box covers at least this much of the word's height
OVERLAP_TOL = 0.2  # a line is not used when two of its words overlap sideways by more than this much of the narrower one
MIN_WORD_HEIGHT = 0.25  # a line is not used when its words' median height is under this much of the GT line box's height
BAND = 100  # assign_words looks up lines by rows of this many pixels
LINE_PAD = 0.15  # a line image is the GT line box and this much of its height on every side


def md5(s: str) -> str:
    return hashlib.md5(s.encode()).hexdigest()


def latin_share(text: str) -> float:
    letters = [c for c in text if c.isalpha()]
    return sum(unicodedata.name(c, "").startswith("LATIN") for c in letters) / len(letters) if letters else 0.0


def local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def gt_lines(path: str) -> list:
    """The page's TextLines with coordinates and text, in file order: {"id", "text", "box": [x, y, w, h]}."""
    out = []
    for el in ET.parse(path).getroot().iter():
        if local(el.tag) != "TextLine":
            continue
        pts = None
        text = None
        for ch in el:
            if local(ch.tag) == "Coords":
                pts = [tuple(map(int, p.split(","))) for p in ch.get("points").split()]
            elif local(ch.tag) == "TextEquiv":
                for u in ch:
                    if local(u.tag) == "Unicode":
                        text = u.text or ""
        if pts and text is not None:
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            out.append({"id": el.get("id"), "text": " ".join(text.split()),
                        "box": [min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)]})
    return out


def alto_words(xml: bytes) -> list:
    """The ALTO's words in file order: {"text", "box": [x, y, w, h]}."""
    return [{"text": el.get("CONTENT", ""), "box": [float(el.get(k, 0)) for k in ("HPOS", "VPOS", "WIDTH", "HEIGHT")]}
            for el in ET.fromstring(xml).iter() if local(el.tag) == "String"]


def assign_words(lines: list, words: list, min_overlap: float = MIN_OVERLAP) -> dict:
    """{line id: its words, left to right}. A word goes to one line: of the lines whose box holds the word's horizontal
    centre, the one whose box covers the most of the word's height, when that is at least `min_overlap` of the height.
    Equal cover goes to the line whose middle is nearer the word's, then to the earlier line. A word with no height, or
    with no such line, goes to none."""
    out = {ln["id"]: [] for ln in lines}
    rows = {}  # a page has thousands of words and lines: look only at the lines in the word's BAND-pixel rows
    for i, ln in enumerate(lines):
        for r in range(int(ln["box"][1] // BAND), int((ln["box"][1] + ln["box"][3]) // BAND) + 1):
            rows.setdefault(r, []).append(i)
    for wd in words:
        x, y, w, h = wd["box"]
        if h <= 0:
            continue
        best = None
        for i in sorted({i for r in range(int(y // BAND), int((y + h) // BAND) + 1) for i in rows.get(r, ())}):
            lx, ly, lw, lh = lines[i]["box"]
            cover = min(y + h, ly + lh) - max(y, ly)
            if lx <= x + w / 2 <= lx + lw and cover >= min_overlap * h and cover > 0:
                key = (-cover, abs((ly + lh / 2) - (y + h / 2)), i)
                if best is None or key < best[0]:
                    best = (key, lines[i]["id"])
        if best:
            out[best[1]].append(wd)
    for ws in out.values():
        ws.sort(key=lambda wd: wd["box"][0])
    return out


def crowded(words: list, tol: float = OVERLAP_TOL) -> bool:
    """True when two of the words overlap sideways by more than `tol` of the narrower one's width."""
    boxes = sorted((wd["box"] for wd in words), key=lambda b: b[0])
    for i, a in enumerate(boxes):
        for b in boxes[i + 1:]:
            if b[0] >= a[0] + a[2]:
                break
            if min(a[0] + a[2], b[0] + b[2]) - b[0] > tol * min(a[2], b[2]):
                return True
    return False


def unread(line_height: float, words: list, min_height: float = MIN_WORD_HEIGHT) -> bool:
    """True when the median height of the words is under `min_height` of the GT line box's height: the engine boxed
    specks on the line, not its words."""
    return statistics.median(wd["box"][3] for wd in words) < min_height * line_height


def page_lines(lines: list, words: list, seed: str, stem: str, min_words: int = 3) -> tuple:
    """(usable, merged, unused) for one page. usable: [(GT line, its frak2021 words)] in md5(seed||stem||line id) order.
    merged: the lines the merged-line rule leaves out. unused: {line id: "no words", "crowded" or "unread"} for the
    other lines that pass the text rules (a line that is crowded and unread is "crowded")."""
    median = merged_lines.page_median([ln["box"][3] for ln in lines])
    assigned = assign_words(lines, words)
    usable, merged, unused = [], [], {}
    for ln in lines:
        if merged_lines.is_merged(ln["box"][3], median):
            merged.append({"line": ln["id"], "box": ln["box"], "median": median, "text": ln["text"]})
        elif len(ln["text"].split()) >= min_words and latin_share(ln["text"]) >= 0.9:
            ws = assigned[ln["id"]]
            if not ws:
                unused[ln["id"]] = "no words"
            elif crowded(ws):
                unused[ln["id"]] = "crowded"
            elif unread(ln["box"][3], ws):
                unused[ln["id"]] = "unread"
            else:
                usable.append((ln, ws))
    usable.sort(key=lambda u: md5(seed + stem + u[0]["id"]))
    return usable, merged, unused


def rounds(stems: list, usable: dict, n: int) -> list:
    """[(stem, k)]: round k takes each page's k-th usable line, pages in the order of `stems`, until `n` lines."""
    order = []
    for k in range(max((len(v) for v in usable.values()), default=0)):
        for stem in stems:
            if stem in usable and k < len(usable[stem]) and len(order) < n:
                order.append((stem, k))
    return order


def fit(box: list, width: int, height: int) -> list:
    """`box` [x, y, w, h] cut to an image of `width` x `height`. A frak2021 box can be taller than the GT line or run
    past its end; the line image is the GT line's, so the part of the box outside it is not in any clip."""
    x0, y0 = max(0, box[0]), max(0, box[1])
    return [x0, y0, min(width, box[0] + box[2]) - x0, min(height, box[1] + box[3]) - y0]


def line_row(stem: str, ln: dict, words: list, size: tuple) -> tuple:
    """(row for lines.jsonl, crop box in the page image) for one GT line and its words; `size` is the page image's.
    A word's box is cut to the line image (`fit`)."""
    x, y, w, h = ln["box"]
    pad = round(LINE_PAD * h)
    cx0, cy0 = max(0, x - pad), max(0, y - pad)
    cx1, cy1 = min(size[0], x + w + pad), min(size[1], y + h + pad)
    lid = f"{stem}_{ln['id']}"
    a_words = [{"text": wd["text"], "box": fit([round(wd["box"][0] - cx0), round(wd["box"][1] - cy0),
                                                round(wd["box"][2]), round(wd["box"][3])], cx1 - cx0, cy1 - cy0)}
               for wd in words]
    year, issue, page = stem.split("_")
    return {"id": lid, "image": f"lines/{lid}.png", "page": f"reichsanzeiger/{stem}",
            "source": f"https://github.com/UB-Mannheim/reichsanzeiger-gt/blob/main/data/reichsanzeiger-1820-1939/GT-PAGE/{stem}.xml",
            "label": f"Deutscher Reichsanzeiger, {year}, issue {int(issue)}, page {int(page)}",
            "a": " ".join(wd["text"] for wd in a_words), "a_words": a_words, "b": ln["text"],
            "a_is": "tesseract", "b_is": "reference", "line_box": [x - cx0, y - cy0, w, h]}, (cx0, cy0, cx1, cy1)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    for name in ("gt-dir", "gpu-study-pages", "out", "engine-cmd"):
        ap.add_argument("--" + name, required=True)
    ap.add_argument("--images", help="folder of page images, <stem>.jpg; needed unless --line-images supplies every picked line")
    ap.add_argument("--lines", type=int, default=20)
    ap.add_argument("--seed", default="20261121")
    ap.add_argument("--years", default="1850-1920")
    ap.add_argument("--min-words", type=int, default=3)
    ap.add_argument("--picks", help="an earlier build's picks.tsv: take its lines, in its order, instead of the rounds")
    ap.add_argument("--line-images", help="with --picks: the earlier build's output folder. A page with no image is read from "
                    "its ALTO in OUT/alto, and a picked line's image is copied from here when it has the size this build crops")
    a = ap.parse_args()
    if a.line_images and not a.picks:
        ap.error("--line-images needs --picks")
    if not (a.images or a.line_images):
        ap.error("give --images, or --picks with --line-images")
    from PIL import Image

    y0, y1 = map(int, a.years.split("-"))
    gpu = set()
    for raw in open(a.gpu_study_pages, encoding="utf-8"):
        raw = raw.strip()
        if raw.startswith("reichsanzeiger/"):
            gpu.add(raw.split("/", 1)[1])
    stems = []
    for f in os.listdir(a.gt_dir):
        m = re.fullmatch(r"((\d{4})_\d+_\d+)\.xml", f)
        if m and y0 <= int(m.group(2)) <= y1 and m.group(1) not in gpu:
            stems.append(m.group(1))
    stems.sort(key=lambda s: md5(a.seed + s))
    print(f"{len(stems)} non-GPU-study pages in {a.years}", file=sys.stderr)
    os.makedirs(os.path.join(a.out, "lines"), exist_ok=True)
    os.makedirs(os.path.join(a.out, "alto"), exist_ok=True)
    usable, merged, unused, pages = {}, [], {}, {}
    for stem in stems:
        img_path = os.path.join(a.images or a.out, stem + ".jpg")
        alto_file = os.path.join(a.out, "alto", stem + ".xml")
        if not (a.images and os.path.exists(img_path)):
            if not (a.line_images and os.path.exists(alto_file)):
                print(f"{stem}: no image", file=sys.stderr)
                continue
            img_path = None
        pages[stem] = img_path
        if not os.path.exists(alto_file):
            cmd = a.engine_cmd.format(imgdir=shlex.quote(os.path.dirname(os.path.abspath(img_path))),
                                      imgname=shlex.quote(os.path.basename(img_path)))
            p = subprocess.run(shlex.split(cmd), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=1800)
            if p.returncode:
                print(f"{stem}: engine failed: {p.stderr.decode()[-300:]}", file=sys.stderr)
                continue
            with open(alto_file, "wb") as f:
                f.write(p.stdout)
        with open(alto_file, "rb") as f:
            words = alto_words(f.read())
        usable[stem], page_merged, unused[stem] = page_lines(gt_lines(os.path.join(a.gt_dir, stem + ".xml")), words,
                                                             a.seed, stem, a.min_words)
        merged += [{"page": stem, **m} for m in page_merged]
        if not usable[stem]:
            print(f"{stem}: no usable line", file=sys.stderr)
    dropped = []
    if a.picks:
        order = []
        with open(a.picks, encoding="utf-8") as f:
            next(f)
            for raw in f:
                stem, line_id = raw.rstrip("\n").split("\t")[:2]
                if stem not in usable:
                    sys.exit(f"{stem}: line {line_id} is picked, but this build did not read the page (no page image and no "
                             "kept ALTO, a failed engine run, or a page outside --years or in --gpu-study-pages)")
                k = next((k for k, u in enumerate(usable.get(stem, [])) if u[0]["id"] == line_id), None)
                if k is None:
                    dropped.append((stem, line_id, unused.get(stem, {}).get(line_id, "not a usable line")))
                else:
                    order.append((stem, k))
    else:
        order = rounds(stems, usable, a.lines)
    rows, picks, reused = [], [], 0
    for stem, k in order:
        ln, words = usable[stem][k]
        if pages[stem]:
            with Image.open(pages[stem]) as im:
                row, crop = line_row(stem, ln, words, im.size)
                im.crop(crop).convert("RGB").save(os.path.join(a.out, row["image"]))
        else:
            row, crop = line_row(stem, ln, words, (math.inf, math.inf))
            earlier, want = os.path.join(a.line_images, row["image"]), (crop[2] - crop[0], crop[3] - crop[1])
            if not os.path.exists(earlier):
                sys.exit(f"{row['id']}: no page image, and no line image in {a.line_images}")
            with Image.open(earlier) as im:
                if im.size != want:
                    sys.exit(f"{row['id']}: the earlier line image is {im.size[0]}x{im.size[1]}, this build crops {want[0]}x{want[1]}")
            shutil.copyfile(earlier, os.path.join(a.out, row["image"]))
            reused += 1
        rows.append(row)
        picks.append((stem, ln["id"], k + 1, len(words), len(ln["text"].split())))
    with open(os.path.join(a.out, "lines.jsonl"), "w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    with open(os.path.join(a.out, "merged-lines.jsonl"), "w", encoding="utf-8") as f:
        for r in merged:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    with open(os.path.join(a.out, "picks.tsv"), "w", encoding="utf-8") as f:
        f.write("page\tline\trank\tours_words\tgt_words\n")
        for p in picks:
            f.write("\t".join(map(str, p)) + "\n")
    if a.picks:
        with open(os.path.join(a.out, "dropped-picks.tsv"), "w", encoding="utf-8") as f:
            f.write("page\tline\treason\n")
            for d in dropped:
                f.write("\t".join(d) + "\n")
    crowded_lines, unread_lines = (sum(r == why for u in unused.values() for r in u.values()) for why in ("crowded", "unread"))
    print(f"{len(rows)} lines from {len({p[0] for p in picks})} pages ({sum(1 for v in usable.values() if v)} pages with a usable "
          f"line); {len(merged)} merged GT lines, {crowded_lines} crowded lines and {unread_lines} unread lines left out on {len(usable)} pages read"
          + (f"; {len(dropped)} earlier picks no longer usable" if a.picks else "")
          + (f"; {reused} line images taken from the earlier build" if a.line_images else ""), file=sys.stderr)


if __name__ == "__main__":
    main()
