"""American Stories layout boxes (upstream defaults, through scripts/ocr-survey/layout_columns/asmodel.py), text classes only, in column order.
  python as_boxes.py --tools scripts/ocr-survey --model layout_model_new.onnx --split dev"""
import argparse, json, os, sys
import numpy as np
from PIL import Image
ap = argparse.ArgumentParser(); [ap.add_argument("--" + n, required=True) for n in ("tools", "model", "split")]; a = ap.parse_args()
sys.path[:0] = [a.tools, a.tools + "/layout_columns", os.path.dirname(os.path.abspath(__file__))]
import asmodel, colcut, whole
Image.MAX_IMAGE_PIXELS = None
D = asmodel.Detector(a.model, 8); out = {}
for r in whole.pages(a.split):
    im = Image.open(r["image"]).convert("L"); B = [b for b in D.boxes(np.asarray(im)) if asmodel.NAMES[b[5]] != "photograph"]
    out[r["id"]] = whole.as_order([dict(kind=asmodel.NAMES[b[5]], box=list(b[:4]), conf=b[4]) for b in B], colcut.strips(im)); print(r["id"], len(out[r["id"]]), flush=True)
json.dump(out, open(f"pages/{a.split}/as-boxes.json", "w"))
