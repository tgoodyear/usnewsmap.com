// How two readings of the same picture are compared. No reading here is treated as the truth except the settled word of a
// check line (wordAt).

// Things that differ between readers without anyone being wrong: line breaks, a word split at a line end, the long s. A hyphen before
// a small letter is taken for a split word and goes; before a capital or a figure it stays (Mason-Dixon).
export function normalise(text) {
  return String(text)
    .normalize("NFC")
    .replaceAll("\r", "")
    .replace(/(\p{L})[-­¬⸗]\s*\n\s*(?=\p{Ll})/gu, "$1")
    .replace(/([\p{L}\p{N}]-)\s*\n\s*(?=[\p{L}\p{N}])/gu, "$1")
    .replaceAll("ſ", "s")
    .replace(/\s+/gu, " ")
    .trim();
}

// Letters to insert, delete or change to turn a into b (Levenshtein, by code point).
export function distance(a, b) {
  let x = Array.from(a), y = Array.from(b);
  if (x.length < y.length) [x, y] = [y, x];
  let s = 0;
  while (s < y.length && x[s] === y[s]) s++;
  let ex = x.length, ey = y.length;
  while (ey > s && x[ex - 1] === y[ey - 1]) { ex--; ey--; }
  x = x.slice(s, ex); y = y.slice(s, ey);
  if (!y.length) return x.length;
  const row = new Uint32Array(y.length + 1);
  for (let j = 0; j <= y.length; j++) row[j] = j;
  for (let i = 1; i <= x.length; i++) {
    let diag = row[0];
    row[0] = i;
    for (let j = 1; j <= y.length; j++) {
      const up = row[j];
      row[j] = Math.min(up + 1, row[j - 1] + 1, diag + (x[i - 1] === y[j - 1] ? 0 : 1));
      diag = up;
    }
  }
  return row[y.length];
}

// d: letters that differ. m: length of the longer reading, so the figure is the same whichever reading comes first.
export function compare(a, b) {
  const x = normalise(a), y = normalise(b);
  return { d: distance(x, y), m: Math.max(Array.from(x).length, Array.from(y).length) };
}

// A box is [text, x0, y0, x1, y1, line], corners as fractions of the picture.
const area = (r) => (r[3] - r[1]) * (r[4] - r[2]);
function overlap(p, q) {
  const w = Math.min(p[3], q[3]) - Math.max(p[1], q[1]), h = Math.min(p[4], q[4]) - Math.max(p[2], q[2]);
  return w <= 0 || h <= 0 ? 0 : (w * h) / (area(p) + area(q) - w * h);
}
// How many ways two boxes of one list could be taken for each other. A normal page has almost none.
export function piled(items, least = 0.5) {
  let n = 0;
  for (let i = 0; i < items.length; i++) for (let j = i + 1; j < items.length; j++) if (overlap(items[i], items[j]) >= least) n++;
  return n;
}
// Pairs two lists of boxes one to one, best overlap first.
export function pairs(a, b, least = 0.5) {
  const all = [];
  a.forEach((p, i) => b.forEach((q, j) => {
    const over = overlap(p, q);
    if (over >= least) all.push([over, i, j]);
  }));
  all.sort((x, y) => y[0] - x[0] || x[1] - y[1] || x[2] - y[2]);
  const left = new Set(), right = new Set(), out = [];
  for (const [, i, j] of all) if (!left.has(i) && !right.has(j)) { left.add(i); right.add(j); out.push([i, j]); }
  return out;
}

// Words of one line become one box, so a reader that gives words can be compared with one that gives lines.
export function toLines({ unit, items }) {
  if (unit === "line") return items;
  const by = new Map();
  for (const [t, x0, y0, x1, y1, n] of items) {
    const l = by.get(n);
    by.set(n, l ? [l[0] + " " + t, Math.min(l[1], x0), Math.min(l[2], y0), Math.max(l[3], x1), Math.max(l[4], y1), n] : [t, x0, y0, x1, y1, n]);
  }
  return [...by.values()];
}

// Boxes found and boxes in both readings: twice found over the total is 1 when every box has its pair.
export function place(a, b) {
  const la = toLines(a), lb = toLines(b), out = { lines: 2 * pairs(la, lb).length, lines_of: la.length + lb.length, words: null, words_same: null, words_of: null };
  if (a.unit === "word" && b.unit === "word") {
    const p = pairs(a.items, b.items);
    out.words = 2 * p.length;
    out.words_same = 2 * p.filter(([i, j]) => normalise(a.items[i][0]) === normalise(b.items[j][0])).length;
    out.words_of = a.items.length + b.items.length;
  }
  return out;
}

// The check site's rule for a word: only letters and digits count, capitals are the same as small letters, ½ is the same as 1/2,
// and joined letters are the same as separate ones.
const bare = (w) => normalise(w).replace(/[¼-¾⅐-⅟↉ﬀ-ﬆ]/gu, (c) => c.normalize("NFKC")).toLowerCase().replace(/[^\p{L}\p{M}\p{N}]+/gu, "");

// Does the reading of a line have the settled word near where it is printed? at: the word's middle, 0 to 1 across the picture.
// A reading has no places, so how far along the text a word comes stands in for it. That is approximate, hence the wide reach. It
// keeps most of the same common word elsewhere in the line from counting.
const FRACTION = /^[^\p{L}\p{N}]*(?:\d+[\/⁄]\d+|[¼-¾⅐-⅞])[^\p{L}\p{N}]*$/u;
export function wordAt(text, word, at, reach = 0.2) {
  const want = bare(word), line = normalise(text);
  if (!want || !line) return false;
  const near = (from, to) => bare(line.slice(from, to)) === want && Math.abs((from + to) / 2 / line.length - at) <= reach;
  const words = [...line.matchAll(/\S+/gu)].map((m) => [m.index, m.index + m[0].length, m[0]]);
  return words.some(([from, to, w], i) => near(from, to)
    || (i + 1 < words.length && /\d$/.test(w) && FRACTION.test(words[i + 1][2]) && near(from, words[i + 1][1])));   // 103 1/2 is one word
}

// Share of letters that agree with a 95% range. Pages are the sample, because regions of one page share its print and damage.
// s: sums over pages of d, m, d*d, d*m, m*m, and the page count. Pages that all give the same share say nothing about the spread, so
// there is no range then.
export function share({ pages, d, m, dd, dm, mm }) {
  if (!pages || !m) return null;
  const r = d / m;
  if (pages < 2) return { value: 1 - r, low: null, high: null };
  const v = Math.max(0, dd - 2 * r * dm + r * r * mm) * pages / (pages - 1) / (m * m);
  if (v < 1e-12) return { value: 1 - r, low: null, high: null };
  const e = 1.96 * Math.sqrt(v);
  return { value: 1 - r, low: Math.max(0, 1 - r - e), high: Math.min(1, 1 - r + e) };
}
