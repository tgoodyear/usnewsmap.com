const $ = (id) => document.getElementById(id);
const KEY = "usnm-bench-token";
let token = localStorage.getItem(KEY);
const NAMES = new Intl.DisplayNames(["en"], { type: "language" });
const EXTRA = { nav: "Navajo", nv: "Navajo" };   // some browsers don't know it
const langName = (l) => { if (EXTRA[l]) return EXTRA[l]; try { return NAMES.of(l); } catch { return l; } };
const num = (n) => Number(n).toLocaleString("en-US");
const SAID = {
  failed: "Signing in with GitHub didn't work. Try again.",
  cancelled: "You cancelled signing in with GitHub.",
  slow: "Too many tries. Wait a minute.",
  new: "Your GitHub account must be at least 30 days old.",
  stopped: "This account has been stopped.",
};
const pct = (v) => (v * 100).toFixed(1) + "%";

async function call(path, init = {}) {
  const r = await fetch("/api/" + path, { ...init, headers: token ? { authorization: "Bearer " + token } : {} });
  const b = await r.json().catch(() => ({}));
  if (!r.ok) throw Object.assign(new Error(b.error ?? "something went wrong"), { status: r.status });
  return b;
}
const post = (path, body = {}) => call(path, { method: "POST", body: JSON.stringify(body) });
const fail = (e) => { $("error").textContent = e ? e.message : ""; $("error").hidden = !e; };

// Everything from the server is put in as text, never as HTML.
function cell(tag, text, small) {
  const c = document.createElement(tag);
  c.append(text);
  if (small) { const s = document.createElement("small"); s.append(small); c.append(s); }
  return c;
}
function table(el, heads, rows) {
  const tr = (cells) => { const r = document.createElement("tr"); r.append(...cells); return r; };
  const h = document.createElement("thead"), b = document.createElement("tbody");
  h.append(tr(heads.map((x) => cell("th", x))));
  b.append(...rows.map(tr));
  el.replaceChildren(h, b);
}
const settingsOf = (s) => Object.entries(JSON.parse(s)).map(([k, v]) => `${k} ${typeof v === "object" ? JSON.stringify(v) : v}`).join(", ");
let least = 0;   // pages a share needs before it is shown
const figure = (f, unit) => (f && f.value === undefined ? cell("td", "–", `${pages(f)} of the ${least} needed`) : f ? cell("td", pct(f.value), `${f.low == null ? "" : `${pct(f.low)} to ${pct(f.high)}, `}${unit(f)}`) : cell("td", "–"));
const pages = (f) => `${num(f.pages)} ${f.pages === 1 ? "page" : "pages"}`;

let asked = 0;
async function results() {
  const mine = ++asked;
  const r = await call("results?lang=" + encodeURIComponent($("lang").value));
  if (mine !== asked) return;   // another language was picked meanwhile
  const readers = r.readers.filter((o) => r.rows.find((m) => m.id === o.id).pages >= r.show_pages); // the others could never show a share
  const placed = readers.filter((o) => o.placed);
  least = r.show_pages;
  if (!r.rows.length) table($("results"), ["No readings yet"], []);
  else table($("results"), ["Place", "Model", "Read", ...readers.map((o) => "Same text as " + o.name), ...placed.map((o) => "Same places as " + o.name), "Settled words right", "Repeat runs agree"], r.rows.map((m) => [
    cell("td", m.ranked ? String(1 + r.rows.filter((o) => o.ranked && o.word.value > m.word.value).length) : "–"),   // equal shares share a place
    cell("td", m.name, [m.unconfirmed ? "unconfirmed" : "", m.own ? "ours" : m.provider, settingsOf(m.settings)].filter(Boolean).join(", ")),
    cell("td", num(m.tasks), `${pages(m)}${m.own ? "" : `, ${m.accounts} ${m.accounts === 1 ? "person" : "people"}`}${m.refused ? `, ${num(m.refused)} refused` : ""}${m.cut_off ? `, ${num(m.cut_off)} cut off` : ""}`),
    ...readers.map((o) => (o.id === m.id ? cell("td", "–") : figure(m.agreement[o.id], pages))),
    ...placed.map((o) => {
      const p = m.position[o.id];
      if (!p?.lines) return cell("td", "–", m.placed ? "" : "no positions");
      return figure(p.lines, (f) => `lines, ${pages(f)}${!p.words ? "" : p.words.value === undefined ? `; words: ${pages(p.words)} of the ${least} needed` : `; words ${pct(p.words.value)}, with the same text ${pct(p.same.value)}, ${pages(p.words)}`}${m.aligned ? "; boxes added afterwards" : ""}`);
    }),
    figure(m.word, (f) => `${num(f.words)} words, ${pages(f)}`),
    figure(m.repeat, pages),
  ]));
  $("rule").textContent = `Shares are shown from ${r.show_pages} pages. A model gets a place after ${r.rank_pages} pages with settled words, and at least ${r.rank_accounts} people whose runs each agree with the others' on ${r.show_pages} pages. Ranges are 95% confidence.`;
}

async function show() {
  $("signin").hidden = !!token; $("app").hidden = !token;
  if (!token) { $("github").hidden = !(await call("signin").catch(() => ({}))).github; return; }
  try {
    const me = await call("me"), t = me.trial;
    $("trial").hidden = me.approved;
    $("trial").textContent = `Your account isn't confirmed yet, so your results are marked unconfirmed and get no place. Until then you can run ${t.models} models and send ${num(t.readings)} readings; you've sent ${num(t.sent)}.`;
    $("who").textContent = me.name; $("site").textContent = location.origin;
    const at = $("lang").value;
    $("lang").replaceChildren(new Option("All", ""), ...me.langs.map((l) => new Option(`${langName(l.lang)} (${num(l.tasks)})`, l.lang)));
    $("lang").value = at;
    table($("mine"), me.models.length ? ["Model", "Pictures read"] : ["None yet"], me.models.map((m) => [cell("td", m.name, `${m.provider}, ${settingsOf(m.settings)}`), cell("td", num(m.done))]));
    await results();
  } catch (e) {
    if (e.status === 401) { token = null; localStorage.removeItem(KEY); return show(); }
    fail(e);
  }
}
$("invite").addEventListener("submit", async (ev) => {
  ev.preventDefault(); fail();
  try {
    token = (await post("signin", Object.fromEntries(new FormData(ev.target)))).token;
    localStorage.setItem(KEY, token); await show();
  } catch (e) { fail(e); }
});
$("token").addEventListener("click", async () => {
  fail(); $("token").disabled = true;   // a second click would go out with the old token
  try { token = (await post("token")).token; localStorage.setItem(KEY, token); $("shown").textContent = token; $("shown").hidden = false; } catch (e) { fail(e); } finally { $("token").disabled = false; }
});
$("lang").addEventListener("change", () => { fail(); results().catch(fail); });
const back = new URLSearchParams(location.search).get("github");
if (back) {
  history.replaceState(null, "", "/");
  if (back === "ok") try { token = (await post("github/token")).token; localStorage.setItem(KEY, token); } catch (e) { fail(e); }
  else fail(new Error(SAID[back] ?? SAID.failed));
}
show();
