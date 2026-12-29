// Word box tasks (README.md, "Word boxes"): people draw a box round every word in a marked strip of print, starting from nothing.
// This file holds the check on what a page sends and the rule for when people agree. worker.mjs stores and serves.

export const BOXES_MAX = 60;       // boxes one answer may hold
export const BOXES_MIN = 3;        // drawings before a strip can settle
export const BOXES_CLOSE = 7;      // answers after which a strip that never agreed closes as disputed
export const BOXES_IOU = 0.5;      // two boxes mark the same word at this overlap or more
export const BOXES_AGREE = 0.8;    // the least `share` (consensus) at which drawings agree

const frac = (v) => typeof v === "number" && Number.isFinite(v) && v >= 0 && v <= 1;
const round = (v) => Math.round(v * 1e5) / 1e5;

// A drawing: 1 to BOXES_MAX boxes [x0, y0, x1, y1] as fractions of the picture. A box the page shrank to its ink has four more numbers,
// its edges as drawn; only the first four are compared. Returned rounded, in reading order; null when refused.
export function cleanBoxes(v) {
  if (!Array.isArray(v) || v.length < 1 || v.length > BOXES_MAX) return null;
  const out = [];
  for (const b of v) {
    if (!Array.isArray(b) || ![4, 8].includes(b.length) || !b.every(frac)) return null;
    const r = b.map(round);
    if (!(r[0] < r[2] && r[1] < r[3]) || (r.length === 8 && !(r[4] < r[6] && r[5] < r[7]))) return null;
    out.push(r);
  }
  return out.sort((p, q) => p[0] - q[0] || p[1] - q[1]);
}

// The strip to mark, as fractions of the picture: [x0, y0, x1, y1]. null when it is right, else what is wrong.
export const focusError = (v) => (Array.isArray(v) && v.length === 4 && v.every(frac) && v[0] < v[2] && v[1] < v[3] ? null : "a boxes task needs focus [x0, y0, x1, y1], fractions of the picture");

export function iou(p, q) {
  const w = Math.min(p[2], q[2]) - Math.max(p[0], q[0]), h = Math.min(p[3], q[3]) - Math.max(p[1], q[1]);
  if (w <= 0 || h <= 0) return 0;
  const i = w * h;
  return i / ((p[2] - p[0]) * (p[3] - p[1]) + (q[2] - q[0]) * (q[3] - q[1]) - i);
}

const median = (a) => { const s = [...a].sort((x, y) => x - y), m = s.length >> 1; return s.length % 2 ? s[m] : (s[m - 1] + s[m]) / 2; };

// What several drawings of one strip have in common. Boxes of different people are joined best overlap first; a group holds at most
// one box from each person, and every pair in it overlaps by BOXES_IOU or more. A group more than half of the people drew is an
// agreed word, whose box is the median of each edge. `share` is 1 when everyone drew the same words: the boxes that belong to agreed
// words, over all boxes drawn plus every agreed word someone left out. A missed word counts against it like a box nobody else drew.
// Two agreed words can't mark the same print: when several people box a word twice, the group with most people stands, and the boxes
// of the other count as boxes that match nothing. The order of the people changes nothing: ties are broken by the boxes themselves.
export function consensus(drawings) {
  const all = drawings.flatMap((d, who) => d.map((b) => ({ who, box: b.slice(0, 4) }))); // the edges as drawn play no part
  const key = (b) => b.box.join();
  const pairs = [];
  for (let i = 0; i < all.length; i++) for (let j = i + 1; j < all.length; j++) {
    if (all[i].who === all[j].who) continue;
    const v = iou(all[i].box, all[j].box);
    if (v >= BOXES_IOU) pairs.push([v, all[i], all[j], [key(all[i]), key(all[j])].sort().join("|")]);
  }
  pairs.sort((p, q) => q[0] - p[0] || (p[3] < q[3] ? -1 : p[3] > q[3] ? 1 : 0));
  const group = new Map(all.map((b) => [b, [b]]));
  for (const [, a, b] of pairs) {
    const g = group.get(a), h = group.get(b);
    if (g === h) continue;
    if (!g.every((x) => h.every((y) => x.who !== y.who && iou(x.box, y.box) >= BOXES_IOU))) continue;
    const joined = [...g, ...h];
    for (const x of joined) group.set(x, joined);
  }
  const agreed = [...new Set(group.values())].filter((g) => g.length * 2 > drawings.length)
    .map((g) => ({ box: [0, 1, 2, 3].map((k) => round(median(g.map((x) => x.box[k])))), people: g.length }))
    .sort((p, q) => q.people - p.people || p.box[0] - q.box[0] || p.box[1] - q.box[1] || p.box[2] - q.box[2] || p.box[3] - q.box[3]);
  const words = [];
  for (const w of agreed) if (words.every((v) => iou(v.box, w.box) < BOXES_IOU)) words.push(w);
  words.sort((p, q) => p.box[0] - q.box[0] || p.box[1] - q.box[1]);
  const missed = words.reduce((n, w) => n + drawings.length - w.people, 0);
  const share = all.length ? words.reduce((n, w) => n + w.people, 0) / (all.length + missed) : 0;
  return { words, share };
}

// The settling rule. counts as in settle(); drawings are the boxes of the `a` answers. Two thirds must give the same kind of answer,
// as everywhere on the site; when that is a drawing, the drawings must agree too. Without either after BOXES_CLOSE answers: disputed.
export function settleBoxes(counts, drawings) {
  const n = Object.values(counts).reduce((s, v) => s + v, 0);
  const [top, k] = Object.entries(counts).reduce((m, e) => (e[1] > m[1] ? e : m), [null, 0]);
  if (n >= BOXES_MIN && k * 3 >= n * 2) {
    if (top !== "a") return { n, settled: 1, outcome: top === "badcrop" ? "bad_crop" : top };
    if (drawings.length >= BOXES_MIN && consensus(drawings).share >= BOXES_AGREE) return { n, settled: 1, outcome: "a" };
  }
  return n >= BOXES_CLOSE ? { n, settled: 1, outcome: "disputed" } : { n, settled: 0, outcome: null };
}
