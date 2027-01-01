#!/usr/bin/env python3
"""Reads the frozen Fraktur pilot pages (#325): paired Tesseract runs and two image-only typeface signals.

    read_pages.py --pages ocr/fraktur-pilot/pages.jsonl --scans DIR --tessdata DIR \\
        --typegroups typegroups.pt --out DIR --what verify|ocr|image|sheets [--procs 20]

--what verify checks each scan's size and sha256 against pages.jsonl and stops on a difference.

--what ocr reads each page with its language's roman model and with Fraktur models (READERS),
`--psm 3 --dpi 300` as plan.py does, and keeps the text, the words with their confidence and
boxes (TSV), the exit status and the seconds. --tessdata is a directory laid out like Tesseract's
tessdata_best, with `script/Fraktur.traineddata` in its subdirectory. The command stops before the
first page if a model is missing. A reading that fails is listed with Tesseract's last message, makes
the command exit with 1 and is tried again by the next run. Its exit status stays in --out, and
score.py counts it as a reading without a vote. A page past --timeout is tried again only with a
longer one.

--what image cuts the same windows from each page (score.windows) and asks two questions of each
that use no reading: Tesseract's script detector (`--psm 0`, which names Fraktur or Latin), and
the DenseNet-121 of ocrd_typegroups_classifier 0.5.0 (Apache-2.0), trained on pages of early printed
books. --typegroups is that package's model as a plain PyTorch state dict.

--what sheets cuts the windows score.py drew (--look) onto numbered contact sheets, with nothing on
them but the number, for the machine-assisted look.

Work already in --out is skipped, so a stopped run can go on. It makes no network request.
Needs Tesseract 5.5 and Pillow with JPEG 2000, and for the image signals numpy, torch and torchvision.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import score

# Each sample's roman model first, then its Fraktur reader, then any second Fraktur reader.
READERS = score.READERS
# The text and TSV outputs, set by name. The short forms `txt` and `tsv` are config files that Tesseract
# looks for in --tessdata, and without them it writes no TSV and still exits with 0.
OUTPUTS = ("-c", "tessedit_create_txt=1", "-c", "tessedit_create_tsv=1")
# DenseNet input: 224-pixel patches, a 3 x 3 grid over each window.
PATCH, PATCHES = 224, 3
# Where tessdata_best keeps a model that isn't at its root.
MODEL_PATHS = {"Fraktur": "script/Fraktur"}


def model_path(model):
    return MODEL_PATHS.get(model, model)


def missing_models(tessdata, models):
    """The model files that --tessdata lacks. Without osd.traineddata the script detector would fail on
    every window, which looks the same as a window with too little text."""
    files = [f"{model_path(m)}.traineddata" for m in sorted(set(models))]
    return [f for f in files if not (Path(tessdata) / f).is_file()]


def verify(page, scans):
    data = (Path(scans) / page["scan_path"]).read_bytes()
    return len(data) == page["scan_bytes"] and hashlib.sha256(data).hexdigest() == page["scan_sha256"]


def decode(path):
    """The scan in grey. Tesseract never opens a scan itself, because its JPEG 2000 reader stops with a
    floating-point error on some of LoC's files (#455)."""
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = None
    return Image.open(path).convert("L")


def run_ocr(job):
    page, model, a = job
    d = Path(a.out) / "ocr" / page["doc_id"]
    d.mkdir(parents=True, exist_ok=True)
    meta = d / f"{model}.json"
    if meta.exists():
        before = json.loads(meta.read_text())
        if before["status"] == 0:
            return 0
        if before["status"] == "timeout" and before["seconds"] >= a.timeout:
            raise RuntimeError(f"{page['doc_id']} {model}: passed {a.timeout} s in an earlier run")
    error = ""
    with tempfile.NamedTemporaryFile(suffix=".png", dir="/dev/shm") as f:
        decode(Path(a.scans) / page["scan_path"]).save(f.name, compress_level=1)
        t = time.time()
        try:
            p = subprocess.run(
                ["tesseract", f.name, str(d / model), "-l", model_path(model), "--psm", "3", "--dpi", "300",
                 "--tessdata-dir", a.tessdata, *OUTPUTS],
                env={**os.environ, "OMP_THREAD_LIMIT": "1"}, stdin=subprocess.DEVNULL, capture_output=True,
                text=True, errors="replace", timeout=a.timeout)
            status, error = p.returncode, p.stderr.strip()[-500:]
        except subprocess.TimeoutExpired:
            status = "timeout"
    meta.write_text(json.dumps({"doc_id": page["doc_id"], "model": model, "status": status,
                                "seconds": round(time.time() - t, 1),
                                **({"stderr": error} if status else {})}))
    if status:
        raise RuntimeError(f"{page['doc_id']} {model}: {status} {error[-100:]}")
    return 1


def osd(image, tessdata):
    """(script, confidence) from Tesseract's script detector, or (None, None)."""
    with tempfile.NamedTemporaryFile(suffix=".png", dir="/dev/shm") as f:
        image.save(f.name, compress_level=1)
        p = subprocess.run(["tesseract", f.name, "-", "--psm", "0", "-l", "osd", "--dpi", "300",
                            "--tessdata-dir", tessdata], env={**os.environ, "OMP_THREAD_LIMIT": "1"},
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=120)
    script = re.search(r"^Script: (\S+)", p.stdout, re.M)
    conf = re.search(r"^Script confidence: (\S+)", p.stdout, re.M)
    return (script.group(1), float(conf.group(1))) if script and conf else (None, None)


_net = None


def net(path):
    global _net
    if _net is None:
        import torch
        import torchvision
        torch.set_num_threads(1)
        _net = torchvision.models.densenet121(num_classes=12)
        _net.load_state_dict(torch.load(path, weights_only=True))
        _net.eval()
    return _net


def typegroup(image, path):
    """Mean class probabilities of the type-group network over a window's patches."""
    import numpy as np
    import torch
    a = np.asarray(image.convert("RGB"), dtype="float32") / 255
    h, w = a.shape[:2]
    if h < PATCH or w < PATCH:
        return None
    at = [(round(y * (h - PATCH) / (PATCHES - 1)), round(x * (w - PATCH) / (PATCHES - 1)))
          for y in range(PATCHES) for x in range(PATCHES)]
    batch = torch.from_numpy(np.stack([a[y:y + PATCH, x:x + PATCH].transpose(2, 0, 1) for y, x in at]))
    with torch.no_grad():
        p = torch.softmax(net(path)(batch), 1).mean(0)
    return [round(float(v), 4) for v in p]


def run_image(job):
    page, a = job
    out = Path(a.out) / "image" / f"{page['doc_id']}.json"
    if out.exists():
        return 0
    out.parent.mkdir(parents=True, exist_ok=True)
    im = decode(Path(a.scans) / page["scan_path"])
    rows = []
    for box in score.windows(*im.size):
        crop = im.crop(box)
        script, conf = osd(crop, a.tessdata)
        rows.append({"box": box, "osd": script, "osd_conf": conf, "typegroup": typegroup(crop, a.typegroups)})
    out.write_text(json.dumps({"doc_id": page["doc_id"], "size": im.size, "windows": rows}))
    return 1


def sheets(pages, a, per=6, side=900):
    """Six windows a sheet, each at native resolution and cropped to its middle 900 pixels."""
    from PIL import Image, ImageDraw
    look = json.loads(Path(a.look).read_text())
    by = {p["doc_id"]: p for p in pages}
    Path(a.out).mkdir(parents=True, exist_ok=True)
    for start in range(0, len(look), per):
        sheet = Image.new("L", (3 * (side + 20), 2 * (side + 60)), 255)
        for i, d in enumerate(look[start:start + per]):
            im = decode(Path(a.scans) / by[d["doc_id"]]["scan_path"])
            x0, y0, x1, y1 = score.windows(*im.size)[d["window"]]
            w, h = min(side, x1 - x0), min(side, y1 - y0)
            left, top = x0 + (x1 - x0 - w) // 2, y0 + (y1 - y0 - h) // 2
            at = (i % 3 * (side + 20), i // 3 * (side + 60))
            ImageDraw.Draw(sheet).text((at[0] + 10, at[1] + 5), str(start + i + 1), fill=0, font_size=42)
            sheet.paste(im.crop((left, top, left + w, top + h)), (at[0], at[1] + 55))
        sheet.save(Path(a.out) / f"sheet-{start // per + 1:02d}.png")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pages", required=True)
    ap.add_argument("--scans", required=True)
    ap.add_argument("--tessdata")
    ap.add_argument("--typegroups")
    ap.add_argument("--out", required=True)
    ap.add_argument("--what", required=True, choices=["verify", "ocr", "image", "sheets"])
    ap.add_argument("--look")
    ap.add_argument("--procs", type=int, default=20)
    ap.add_argument("--timeout", type=int, default=1800,
                    help="seconds for one reading; a longer one than before tries the timed-out pages again")
    ap.add_argument("--limit", type=int, help="the first N jobs only")
    a = ap.parse_args()
    if a.what in ("ocr", "image") and not a.tessdata:
        ap.error("--tessdata is needed")
    with open(a.pages, encoding="utf-8") as f:
        pages = [json.loads(line) for line in f]
    if a.what == "verify":
        bad = [p["doc_id"] for p in pages if not verify(p, a.scans)]
        print(f"{len(pages) - len(bad)} of {len(pages)} scans match; differing: {bad[:10]}")
        raise SystemExit(1 if bad else 0)
    if a.what == "sheets":
        return sheets(pages, a)
    models = [m for p in pages for m in READERS[p["sample"]]] if a.what == "ocr" else ["osd"]
    if lacking := missing_models(a.tessdata, models):
        raise SystemExit(f"--tessdata has no {', '.join(lacking)}")
    # Hash order, so a partial run is spread over samples and decades; a page's readers stay together.
    pages.sort(key=lambda p: p["selection_key"])
    fn, jobs = ((run_ocr, [(p, m, a) for p in pages for m in READERS[p["sample"]]]) if a.what == "ocr"
                else (run_image, [(p, a) for p in pages]))
    jobs = jobs[:a.limit]
    failed = 0
    with ProcessPoolExecutor(a.procs) as ex:
        futures = [ex.submit(fn, j) for j in jobs]
        for n, f in enumerate(as_completed(futures), 1):
            if f.exception():
                failed += 1
                print("failed:", repr(f.exception())[:200], flush=True)
            if n % 100 == 0 or n == len(jobs):
                print(f"{time.strftime('%H:%M:%S')} {n}/{len(jobs)}", flush=True)
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
