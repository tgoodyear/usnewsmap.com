// Shrinks a box drawn round a word to the ink inside it (README.md, "Word boxes"). The page uses it when a drawn box is let go, and
// scoring uses this same file on readers' boxes, so nobody gains from it. A box never grows, and no word is looked for: a box holds
// what the person put in it. Pixels only, no page: node can load this file.
const SPECK = 0.0006;   // ink joined together covering less than this share of a square as high as the box is dirt, not a full stop
const STRAY = 0.1;      // ink that lies mostly outside the box is a neighbour's, when it is at most this share of the ink inside
const LOW = 1 / 3;      // ink cut by the box's top or bottom edge that reaches in less than this share of its height is from the next line,
const WHOLE = 0.75;     // unless this much of it is in the box (a full stop or a dot the edge just touches)

// Otsu's threshold: the grey level that best parts ink from paper, as in tools/box_tasks.py.
export function threshold(grey) {
  const hist = new Array(256).fill(0);
  for (const g of grey) hist[g]++;
  let sum = 0; for (let i = 0; i < 256; i++) sum += i * hist[i];
  let n = 0, s = 0, best = 0, at = 0;
  for (let i = 0; i < 256; i++) {
    n += hist[i]; s += i * hist[i];
    if (!n || n === grey.length) continue;
    const m0 = s / n, m1 = (sum - s) / (grey.length - n), v = n * (grey.length - n) * (m0 - m1) ** 2;
    if (v > best) { best = v; at = i; }
  }
  return at;
}

// Every pixel's piece of joined ink (0: paper), pixels touching at a corner included, and how many pixels each piece has.
export function pieces(grey, w, h) {
  const t = threshold(grey), of = new Int32Array(w * h), size = [0], todo = [];
  for (let p = 0; p < of.length; p++) {
    if (of[p] || grey[p] > t) continue;
    const k = size.length; size.push(0); of[p] = k; todo.push(p);
    while (todo.length) {
      const q = todo.pop(), x = q % w, y = (q - x) / w; size[k]++;
      for (let v = Math.max(0, y - 1); v <= Math.min(h - 1, y + 1); v++) for (let u = Math.max(0, x - 1); u <= Math.min(w - 1, x + 1); u++) {
        const r = v * w + u;
        if (!of[r] && grey[r] <= t) { of[r] = k; todo.push(r); }
      }
    }
  }
  return { w, h, of, size };
}

// box: [x0, y0, x1, y1], fractions of the picture. The box round the ink in it, or the box itself when there is none.
export function tighten({ w, h, of, size }, box) {
  const x0 = Math.floor(box[0] * w), y0 = Math.floor(box[1] * h), x1 = Math.min(w, Math.ceil(box[2] * w)), y1 = Math.min(h, Math.ceil(box[3] * h));
  const inside = new Map(); // piece -> [pixels, left, top, right, bottom] of its part in the box
  let ink = 0;
  for (let y = y0; y < y1; y++) for (let x = x0; x < x1; x++) {
    const k = of[y * w + x];
    if (!k) continue;
    ink++;
    const e = inside.get(k);
    if (!e) inside.set(k, [1, x, y, x + 1, y + 1]);
    else { e[0]++; e[1] = Math.min(e[1], x); e[3] = Math.max(e[3], x + 1); e[4] = y + 1; }
  }
  const least = SPECK * (y1 - y0) ** 2, tall = y1 - y0;
  // Cut by the top or bottom edge of the box. At the picture's own edge nobody can say how much was cut off.
  const cut = ([n, , t, , b], k) => b - t < LOW * tall && ((t === 0 || b === h) || ((t === y0 || b === y1) && n < WHOLE * size[k]));
  const around = (keep) => {
    const r = [w, h, 0, 0];
    for (const [k, e] of inside) if (keep(e, k)) { r[0] = Math.min(r[0], e[1]); r[1] = Math.min(r[1], e[2]); r[2] = Math.max(r[2], e[3]); r[3] = Math.max(r[3], e[4]); }
    return r;
  };
  const r = around((e, k) => size[k] >= least && !(e[0] * 2 < size[k] && e[0] <= STRAY * ink) && !cut(e, k));
  if (r[2] <= r[0]) return box;
  return [Math.max(box[0], r[0] / w), Math.max(box[1], r[1] / h), Math.min(box[2], r[2] / w), Math.min(box[3], r[3] / h)];
}
