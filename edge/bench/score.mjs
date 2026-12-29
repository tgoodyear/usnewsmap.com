// How two readings of the same picture are compared. No reading here is treated as the truth except the settled word of a
// check line (wordAt).

// Things that differ between readers without anyone being wrong: line breaks, a word split at a line end, the long s.
export function normalise(text) {
  return String(text)
    .normalize("NFC")
    .replaceAll("\r", "")
    .replace(/(\p{L})[-­¬⸗]\s*\n\s*(?=\p{Ll})/gu, "$1")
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

const bare = (w) => normalise(w).replace(/^[^\p{L}\p{N}]+|[^\p{L}\p{N}]+$/gu, "");

// Does the reading of a line have the settled word near where it is printed? at: the word's middle, 0 to 1 across the line.
// Looking only near it keeps a common word elsewhere in the line from counting.
export function wordAt(text, word, at, reach = 0.2) {
  const want = bare(word), line = normalise(text);
  if (!want || !line) return false;
  for (const m of line.matchAll(/\S+/gu)) {
    if (bare(m[0]) === want && Math.abs((m.index + m[0].length / 2) / line.length - at) <= reach) return true;
  }
  return false;
}

// Share of letters that agree with a 95% range. Pages are the sample, because regions of one page share its print and damage.
// s: sums over pages of d, m, d*d, d*m, m*m, and the page count.
export function share({ pages, d, m, dd, dm, mm }) {
  if (!pages || !m) return null;
  const r = d / m;
  if (pages < 2) return { value: 1 - r, low: null, high: null };
  const v = Math.max(0, dd - 2 * r * dm + r * r * mm) * pages / (pages - 1) / (m * m);
  const e = 1.96 * Math.sqrt(v);
  return { value: 1 - r, low: Math.max(0, 1 - r - e), high: Math.min(1, 1 - r + e) };
}
