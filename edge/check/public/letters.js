// How a reading is drawn: its letters, their spacing, highlights, names and notes, and whether the font for them has loaded. The word
// page (app.js) and the review page (review.js) both use it, so a reviewer sees a reading as volunteers saw it. `cfg` is the
// configuration of the word's language and `lang` its code.

// Letters as the tasks count them (a_diff, b_diff): a base character with its marks, e.g. פּ or אַ.
const segmenter = typeof Intl !== "undefined" && Intl.Segmenter ? new Intl.Segmenter(undefined, { granularity: "grapheme" }) : null;
export function letters(text) {
  if (segmenter) return Array.from(segmenter.segment(text), (s) => s.segment);
  const out = []; // without Intl.Segmenter: marks (dagesh, patah…) stay with the letter before them
  for (const ch of text) { if (out.length && /\p{M}/u.test(ch)) out[out.length - 1] += ch; else out.push(ch); }
  return out;
}

// Indexes of letters followed by no space. Where a language counts spellings as the same letter (װ and וו),
// a run of the letters those spellings use (ו, י, װ, ױ, ײ…) is set with no gaps inside it, so equal spellings
// look alike however their letters pair up (יײ and ייי). Highlights keep the original letter indexes.
// One-for-one equivalents (Serbian's Latin look-alikes, C and С) never pair up differently, so they stay spaced.
function tightAfter(cfg, ls) {
  const set = new Set();
  for (const [k, v] of Object.entries(cfg.equivalents || {})) {
    if (letters(k).length === letters(v).length) continue;
    for (const ch of letters(k).concat(letters(v))) set.add(ch);
  }
  const out = new Set();
  for (let i = 0; i + 1 < ls.length; i++) if (set.has(ls[i]) && set.has(ls[i + 1])) out.add(i);
  return out;
}

export const nameOf = (cfg, ch) => (cfg.labels || {})[ch];

// With `named`, a letter that has a name is set in a cell: the letter, and the name centred under it in small type. The cell
// is as wide as the wider of the two, so no name can touch the next one, and the cells are spaced evenly; the letters
// do not keep the advances they have without names. A letter with no name (a space, a digit, a bracket) stays plain text.
// The highlight is still the letter's own box, with no padding, so it sits on the letter alone.
export function scriptText(cfg, lang, text, diff, named = false) {
  const span = document.createElement("span"); span.className = "script"; span.lang = lang;
  if (cfg.unit === "lines") span.classList.add("spaces"); // a whole line is judged on its spaces too
  if (cfg.dir) span.dir = cfg.dir;
  const marked = new Set(diff), ls = letters(text), tight = tightAfter(cfg, ls);
  if (!ls.length) { const g = document.createElement("span"); g.className = "gap"; g.title = "nothing printed here"; span.appendChild(g); return span; }
  if (named) span.classList.add("named");
  ls.forEach((ch, i) => {
    const name = named ? nameOf(cfg, ch) : undefined;
    if (name !== undefined) {
      const cell = document.createElement("span"); cell.className = "cell";
      const g = document.createElement(marked.has(i) ? "mark" : "span"); g.className = "glyph"; g.textContent = ch;
      const n = document.createElement("span"); n.className = "n"; n.dir = "ltr"; n.textContent = name;
      cell.append(g, n); span.appendChild(cell); return;
    }
    let el;
    if (marked.has(i)) { el = document.createElement("mark"); el.textContent = ch; }
    else if (tight.has(i)) { el = document.createElement("span"); el.textContent = ch; }
    else { span.appendChild(document.createTextNode(ch)); return; }
    if (tight.has(i)) el.classList.add("tight");
    if (marked.has(i) && i > 0 && tight.has(i - 1)) el.classList.add("tight-before");
    span.appendChild(el);
  });
  return span;
}

// The names shown under a reading for pairs the task build flagged as look-alikes in the page's font (lookalikes:
// [{a, a_label, b, b_label}], letter indexes as a_diff and b_diff). A Map from letter index to name. A flagged letter
// is shown even where the highlight doesn't mark it (a transposition). The name is, in order:
//  - the letter's entry in the language's `labels`, e.g. the Latin equivalent of a Serbian Cyrillic letter;
//  - "Latin <letter>" for a Latin letter in a language that has `labels` (a Latin look-alike in a Cyrillic reading);
//  - the name the task stored: the syllable for Cherokee, else the Unicode character name.
// When one reading of the pair is a Latin letter and the other is Cyrillic, the labelled letter also says its script
// ("Cyrillic ć" against "Latin h"); a Cherokee letter keeps its plain name, so two labels never read as the same letter.
const LATIN = /^\p{Script=Latin}/u;
const CYRILLIC = /^\p{Script=Cyrillic}/u;
export function lookalikeLabels(cfg, t, side) {
  const labels = new Map(), mine = letters(t[side] || ""), other = side === "a" ? "b" : "a", theirs = letters(t[other] || ""), names = cfg.labels;
  for (const p of t.lookalikes || []) {
    if (typeof p[side + "_label"] !== "string" || !(p[side] < mine.length)) continue;
    let label = p[side + "_label"];
    if (names) {
      const ch = mine[p[side]], named = names[ch], their = theirs[p[other]];
      if (named !== undefined) label = (their !== undefined && LATIN.test(their) && CYRILLIC.test(ch) ? "Cyrillic " : "") + named;
      else if (LATIN.test(ch)) label = "Latin " + ch;
    }
    labels.set(p[side], label);
  }
  return labels;
}

// The marks each reading has on a letter where the two readings are the same base letter and differ only in marks
// (mark_only: [{a, a_marks, b, b_marks, base}], the mark characters as strings, "" for none). A Map from letter index to
// the text shown: the names of the marks (the language's `marks`; a mark with no name is "another mark", never the Unicode
// name), or "no mark". Tasks built before the field existed have none, and show nothing here.
export function markLabels(cfg, t, side) {
  const labels = new Map(), n = letters(t[side]).length, names = cfg.marks || {};
  for (const p of t.mark_only || []) {
    const marks = p[side + "_marks"];
    if (typeof marks !== "string" || !(p[side] < n)) continue;
    const shown = [...new Set([...marks].map((m) => names[m] || "another mark"))];
    labels.set(p[side], shown.length ? shown.join(" + ") : "no mark");
  }
  return labels;
}

// With `named` (the letter names are showing), a look-alike label that is the same text as the name under the letter is not
// printed again; the picture row for the letter stays.
export function examples(cfg, lang, text, diff, labels = new Map(), marks = new Map(), named = false) {
  const box = document.createElement("div"); box.className = "examples";
  if (cfg.dir) box.dir = cfg.dir;
  const seen = new Set();
  letters(text).forEach((ch, i) => {
    const name = labels.get(i), mark = marks.get(i), key = ch + "|" + (name || "") + "|" + (mark || "");
    if ((!diff.includes(i) && name === undefined && mark === undefined) || seen.has(key)) return; seen.add(key);
    const ex = document.createElement("span"); ex.className = "ex";
    const l = document.createElement("span"); l.className = "letter"; l.lang = lang; l.textContent = ch; ex.appendChild(l);
    if (name !== undefined && !(named && nameOf(cfg, ch) === name)) {
      const n = document.createElement("span"); n.className = "name"; n.dir = "ltr"; n.textContent = name; ex.appendChild(n);
    }
    if (mark !== undefined) {
      // The marks this reading has on the letter, as text, and the letter at about twice the chip's size so a small mark shows.
      // The inset is a picture of the letter the page already names, so screen readers skip it.
      const n = document.createElement("span"); n.className = "name"; n.dir = "ltr"; n.textContent = mark; ex.appendChild(n);
      const big = document.createElement("span"); big.className = "inset"; big.lang = lang; big.setAttribute("aria-hidden", "true");
      if (cfg.dir) big.dir = cfg.dir;
      big.textContent = ch; ex.appendChild(big);
    }
    const note = (cfg.notes || {})[ch];
    if (note) { const n = document.createElement("span"); n.className = "note"; n.dir = "auto"; n.textContent = note; ex.appendChild(n); }
    for (const key of ((cfg.examples || {})[ch] || []).slice(0, 3)) {
      const im = new Image(); im.src = "/clips/" + key; im.alt = "printed " + ch; im.loading = "lazy"; ex.appendChild(im);
    }
    box.appendChild(ex);
  });
  if (letters(text).length === 0) {
    const n = document.createElement("span"); n.className = "note"; n.dir = "ltr"; n.textContent = "Pick this if nothing is printed in the box."; box.appendChild(n);
  }
  return box;
}

// A Cherokee reading is only answerable once the served font has loaded: otherwise a visitor's installed font may draw
// letters alike (#1939). Resolves false when the font failed to load; true when it has, or the task has no Cherokee letters.
const CHEROKEE = /[\u13A0-\u13FF\uAB70-\uABBF]/;
// The fonts the page serves, by the letters they cover (style.css, @font-face). The family is the one the page declares.
const BUNDLED = [[CHEROKEE, "Noto Sans Cherokee"]];
export const bundledFamily = (t) => { const hit = t && BUNDLED.find(([re]) => re.test(t.a + t.b)); return hit ? hit[1] : null; };
export async function fontReady(t) {
  const family = bundledFamily(t);
  if (!family || !document.fonts || !document.fonts.load) return true;
  try {
    const faces = await document.fonts.load(`32px "${family}"`, t.a + t.b);
    return faces.length > 0 && faces.every((f) => f.status === "loaded");
  } catch { return false; }
}
