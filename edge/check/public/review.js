// The review page (README.md, "Reviewing settled words"): the maintainer checks a random sample of settled words against the print.
// The page itself holds no data: every word and figure comes from /admin/gold*, which needs the admin token. The token stays in
// this page's memory, so a reload asks for it again.
import { examples, fontReady, lookalikeLabels, markLabels, scriptText } from "./letters.js";

const $ = (id) => document.getElementById(id);
const el = (tag, cls, text) => { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; };
const NAMES = { a: "Reading 1", b: "Reading 2", neither: "Neither matches", unsure: "Can't tell", notext: "Not text", badcrop: "Bad crop", bad_crop: "Bad crop" };
const RULES = $("rules").textContent; // for a language with no rules of its own, as on the word page
let token = "", reviewer = "", words = [], at = 0, cfg = {}, busy = false;

function status(msg, err = false) { const s = $("status"); s.textContent = msg; s.classList.toggle("err", err); }

async function call(path, body) {
  const r = await fetch(path, { method: body ? "POST" : "GET", headers: { authorization: "Bearer " + token }, body: body && JSON.stringify(body) });
  if (r.ok) return r.json();
  const e = new Error(r.status === 401 ? "That token isn't right." : (await r.json().catch(() => ({}))).error || "The site answered " + r.status + ".");
  e.status = r.status;
  throw e;
}

// Runs one request at a time, with the buttons off meanwhile, and shows what went wrong.
async function run(f) {
  if (busy) return;
  busy = true; status("");
  for (const b of document.querySelectorAll("button")) b.disabled = true;
  try { await f(); } catch (e) { status(e.message, true); }
  busy = false;
  for (const b of document.querySelectorAll("button")) b.disabled = false;
  $("back").disabled = at === 0;
}

$("signin").addEventListener("submit", (e) => {
  e.preventDefault();
  token = $("token").value.trim(); reviewer = $("reviewer").value.trim();
  run(async () => { await showReport(); $("signin").hidden = true; $("token").value = ""; });
});

// ---------- the report ----------

const pct = (v) => Math.round(v * 1000) / 10 + "%";
function table(caption, head, rows) {
  const wrap = el("div", "tablewrap"), t = el("table"), h = el("tr"), thead = el("thead"), tb = el("tbody");
  t.appendChild(el("caption", "", caption));
  for (const c of head) { const th = el("th", "", c); th.scope = "col"; h.appendChild(th); }
  thead.appendChild(h);
  for (const r of rows) {
    const tr = el("tr");
    for (const c of r) { const td = el("td"); td.append(c instanceof Node ? c : String(c)); tr.appendChild(td); }
    tb.appendChild(tr);
  }
  t.append(thead, tb); wrap.appendChild(t);
  return wrap;
}

async function showReport() {
  const { languages } = await call("/admin/gold/report");
  const start = (l, disputed) => {
    const b = el("button", "small", "Review"); b.type = "button";
    b.setAttribute("aria-label", `Review ${disputed ? "disputed" : "settled"} words, ${l.name}`);
    b.addEventListener("click", () => run(() => open(l, disputed)));
    return b;
  };
  const label = (l) => `${l.name} (${l.lang}${l.unlisted ? ", unlisted" : ""})`;
  const box = $("report"); box.textContent = "";
  box.append(
    table("Settled words", ["Language", "Settled", "Reviewed", "Right", "Wrong", "Unclear", "Share right (95% range)", ""], languages.map((l) => {
      const s = l.settled;
      return [label(l), s.words, s.reviewed, s.right, s.wrong, s.unclear, s.reviewed ? `${pct(s.accuracy)} (${pct(s.range[0])} to ${pct(s.range[1])})` : "–", start(l, false)];
    })),
    table("Settled words, by answers that agreed", ["Language", "Agreed", "Reviewed", "Right"], languages.flatMap((l) =>
      Object.entries(l.settled.by_votes).sort().map(([k, v]) => [label(l), k, v.reviewed, v.right]))),
    table("Disputed words", ["Language", "Disputed", "Reviewed", "Unclear", "Most common answer right", "Wrong", "Tied", ""], languages.map((l) => {
      const d = l.disputed;
      return [label(l), d.words, d.reviewed, d.unclear, d.leading.right, d.leading.wrong, d.leading.tied, start(l, true)];
    })),
    table("Disputed words: volunteers' answers / the correct answer", ["Language", ...["a", "b", "neither", "unsure", "notext", "badcrop"].map((k) => NAMES[k])], languages.filter((l) => l.disputed.words).map((l) =>
      [label(l), ...["a", "b", "neither", "unsure", "notext", "badcrop"].map((k) => `${l.disputed.answers[k]} / ${l.disputed.correct[k]}`)])),
  );
  $("progress").textContent = "";
  $("work").hidden = true; box.hidden = false;
}

// ---------- one word ----------

async function open(l, disputed) {
  const [{ words: got }, conf] = await Promise.all([
    call(`/admin/gold/sample?lang=${encodeURIComponent(l.lang)}${disputed ? "&disputed=1" : ""}`),
    fetch("/api/languages/" + encodeURIComponent(l.lang)).then((r) => { if (!r.ok) throw new Error("The language didn't load."); return r.json(); }),
  ]);
  if (!got.length) { status(`No ${disputed ? "disputed" : "settled"} words left to review.`); return; }
  // As on the word page, a reading is judged only in the font the site serves for its letters.
  if (!(await fontReady({ a: got.map((t) => t.a + t.b).join(""), b: "" }))) throw new Error("The font for these words didn't load, so the readings can't be told apart here. Reload the page.");
  words = got; at = 0; cfg = conf;
  help();
  $("report").hidden = true; $("work").hidden = false;
  render();
}

// The rules the volunteers had: the language's own, or the word page's.
function help() {
  $("intro").textContent = cfg.intro || "";
  $("rules").textContent = cfg.rules || RULES;
  const notes = Array.isArray(cfg.guidance) ? cfg.guidance : [];
  $("guidance").replaceChildren(...notes.map((g) => el("li", "", g)));
  $("guidance").hidden = !notes.length;
}

function picture(key, alt) { const i = new Image(); i.src = "/clips/" + key; i.alt = alt; return i; }

function render() {
  const t = words[at], card = $("card"); card.textContent = "";
  $("progress").textContent = `${at + 1} of ${words.length}`;
  if (cfg.question) card.appendChild(el("p", "question", cfg.question));
  if (t.label) card.appendChild(el("div", "label", t.label));
  const line = el("div", "lineview"), hl = el("div", "hl"), word = el("div", "word");
  const [x, y, w, h] = t.box;
  Object.assign(hl.style, { left: 100 * x + "%", top: 100 * y + "%", width: 100 * w + "%", height: 100 * h + "%" });
  line.append(picture(t.line, "the printed line"), hl);
  word.appendChild(picture(t.word, "the printed word, enlarged"));
  const readings = el("div", "options");
  for (const side of ["a", "b"]) {
    const r = el("div", "reading");
    r.append(el("div", "key", NAMES[side]), scriptText(cfg, t.lang, t[side], t[side + "_diff"]),
      examples(cfg, t.lang, t[side], t[side + "_diff"] || [], lookalikeLabels(cfg, t, side), markLabels(cfg, t, side)));
    readings.appendChild(r);
  }
  const p = el("p", "outcome", "Settled as: ");
  p.appendChild(el("strong", "", t.outcome === "disputed" ? "no agreement" : NAMES[t.outcome]));
  card.append(line, word, readings, p);
  if (t.source) { const a = el("a", "label", "See the whole page"); a.href = t.source; a.target = "_blank"; a.rel = "noopener noreferrer"; card.appendChild(a); }
  buttons(t.outcome === "disputed");
}

// Right, Wrong, Unclear; Wrong (and a disputed word from the start) asks which answer is correct.
function buttons(choosing) {
  const t = words[at], row = $("marks"), settled = t.outcome === "bad_crop" ? "badcrop" : t.outcome;
  row.textContent = "";
  const add = (text, id, f, chosen) => {
    const b = el("button", "small", text); b.type = "button"; b.id = id;
    if (chosen) b.classList.add("chosen");
    b.addEventListener("click", f); row.appendChild(b);
  };
  const mark = (choice) => () => run(() => save(choice));
  if (choosing) {
    row.appendChild(el("p", "question", "What is correct?"));
    for (const k of ["a", "b", "neither", "notext", "badcrop"]) if (k !== settled) add(NAMES[k], "is-" + k, mark(k), t.marked === k);
  } else {
    add("Right", "right", mark(settled), t.marked === settled);
    add("Wrong", "wrong", () => { buttons(true); }, !!t.marked && t.marked !== settled);
  }
  add("Unclear", "unclear", mark(null), t.marked === null);
  if (choosing && t.outcome !== "disputed") add("Cancel", "cancel", () => { buttons(false); });
}

async function save(choice) {
  const t = words[at];
  try {
    await call("/admin/gold", { task: t.id, outcome: t.outcome, seen: t.seen, choice, reviewer });
    t.marked = choice;
  } catch (e) {
    if (e.status !== 409) throw e;
    status("The last word changed since you opened it, so it was skipped.");
  }
  // The last word stays the current one until the report has loaded: if that fails, its buttons still mark it and no other.
  if (at + 1 < words.length) { at++; render(); } else await showReport();
}

$("back").addEventListener("click", () => { if (at > 0 && !busy) { at--; render(); $("back").disabled = at === 0; } });
$("stop").addEventListener("click", () => run(showReport));
