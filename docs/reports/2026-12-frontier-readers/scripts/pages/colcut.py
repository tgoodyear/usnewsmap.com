"""The production column cut (crates/usnm-ocr-worker/src/engine/column_cut.rs) in numpy: page image -> [(x0, x1), ...]."""
import numpy as np
from PIL import Image
Image.MAX_IMAGE_PIXELS = None
def otsu(g):
    p = np.bincount(g.ravel(), minlength=256) / g.size; w = np.cumsum(p); mu = np.cumsum(p * np.arange(256))
    return int(np.argmax((mu[255] * w - mu) ** 2 / (w * (1 - w) + 1e-12)))
def strips(im):
    g = np.asarray(im.convert("L")); h, w = g.shape; r0, r1, run = int(.1 * h), int(.9 * h), int(.03 * h); ink = g < otsu(g)
    c = np.cumsum(np.pad(ink, ((0, 0), (4, 3))), axis=1, dtype=np.int32); dil = (c[:, 7:] - c[:, :-7]) > 0
    keep = ink.copy(); start = np.zeros(w, int); on = np.zeros(w, bool)
    for y in range(h + 1):
        d = dil[y] if y < h else np.zeros(w, bool)
        for x in np.flatnonzero(on & ~d):
            if y - start[x] >= run: keep[start[x]:y, x] = False
        start[d & ~on] = y; on = d
    p = keep[r0:r1].mean(axis=0); k = np.pad(p, (4, 4)); p = np.convolve(k, np.ones(9) / 9, "valid"); low = p < .5 * np.median(p)
    edges, i = [0], 0
    while i < w:
        if not low[i]: i += 1; continue
        j = i
        while j < w and low[j]: j += 1
        if j - i >= .004 * w and i > 0 and j < w: edges.append((i + j) // 2)
        i = j
    S = [[a, b] for a, b in zip(edges, edges[1:] + [w])]; W = lambda s: s[1] - s[0]
    while len(S) > 1:
        k = next((k for k, s in enumerate(S) if W(s) < .05 * w), None)
        if k is None: break
        n = k - 1 if k > 0 and (k == len(S) - 1 or W(S[k - 1]) < W(S[k + 1])) else k + 1
        a, b = min(k, n), max(k, n); S[a][1] = S[b][1]; S.pop(b)
    return S
