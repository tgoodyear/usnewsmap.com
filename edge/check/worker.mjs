// check.usnewsmap.com: people compare a printed word with two OCR readings and say which
// matches (#1620). The page is static (public/); this Worker answers /api/*, /clips/* and
// /admin/*. README.md describes the data, the settling rule and how tasks are loaded.

import { cleanBoxes, consensus, focusError, settleBoxes, BOXES_MAX } from "./boxes.mjs";
import { cleanMark, goldReport, markGold, sampleGold, GOLD_TABLE_SQL, REVIEWER_MAX, SAMPLE_MAX } from "./gold.mjs";

// `badcrop` (README.md, "Bad crop") says the box itself is wrong: it shows more than one line, cuts off the word or marks the wrong
// thing. Every task kind takes it. It never makes a reading win: a task where it wins settles as `bad_crop` and is held.
export const CHOICES = new Set(["a", "b", "neither", "unsure", "notext", "badcrop"]);
// A column gutter task (kind "gutter", README.md "Column gutter judgments") asks yes / no / can't tell: a = yes, b = no, unsure,
// and takes badcrop like every task. Neither and notext have no meaning for it and are refused.
export const GUTTER_REVEALED = ["method", "role", "segment_id", "page_id"];
export const GUTTER_REFUSED = new Set(["neither", "notext"]);
// A cover task (kind "cover", README.md "Cover tasks") asks whether one reading holds all of a block's print: a = yes, b = no,
// notext = the block holds no text, unsure, and badcrop. Neither has no meaning for it and is refused. What the build measured
// (`private.measure`) would hint at the answer, so it is never served or exported.
export const COVER_REFUSED = new Set(["neither"]);
// A word box task (kind "boxes", README.md "Word boxes") asks for a box round each word in a marked strip: a = boxes drawn (they come
// with the answer and go to box_answers), notext, unsure and badcrop. There is no second reading, so b and neither are refused.
export const BOXES_REFUSED = new Set(["b", "neither"]);
// A gutter task's `line` as fractions of the crop: x at y0, y0..y1 down the crop, and optionally x1, its x at y1, for a line
// that leans to follow a tilted page (absent: a vertical line, x1 = x), with y0 < y1. /admin/tasks refuses a gutter task with
// any other line.
const fraction = (v) => typeof v === "number" && Number.isFinite(v) && v >= 0 && v <= 1;
export function gutterLineError(line) {
  if (!line || typeof line !== "object" || Array.isArray(line)) return "a gutter task needs line {x, y0, y1, x1?}";
  for (const k of ["x", "y0", "y1"]) if (!fraction(line[k])) return `line.${k} must be a number from 0 to 1`;
  if (!(line.y0 < line.y1)) return "line.y0 must be above line.y1 (y0 < y1)";
  if (line.x1 !== undefined && !fraction(line.x1)) return "line.x1 must be a number from 0 to 1";
  return null;
}
// What the page reports about the bundled font when an answer was given (public/app.js, fontState): `loaded` and
// `not_loaded` for the font the page declares for the word's script, `none` when no bundled font applies to the word,
// `unknown` when the page couldn't tell (the browser has no font loading API) or is from before the value existed.
// Anything else a request sends is stored as `unknown`. migrations/0003-answer-font.sql has the same list.
export const FONT_STATES = ["loaded", "not_loaded", "none", "unknown"];
const fontOf = (v) => (FONT_STATES.includes(v) ? v : "unknown");
// Whether the page was showing letter names under the letters when an answer was given (public/app.js, namesState): `shown`,
// `not_shown` (the option was off, or the language has no letter names to show), `unknown` for a page from before the value
// existed. Anything else a request sends is stored as `unknown`. migrations/0004-answer-names.sql has the same list.
export const NAMES_STATES = ["shown", "not_shown", "unknown"];
const namesOf = (v) => (NAMES_STATES.includes(v) ? v : "unknown");
// A suggestion (README.md, "Suggestions"): what a volunteer types for a word whose two readings are both wrong. It is extra
// evidence only. Nothing about it reads or writes answers, counts, settled or outcome. Trimmed and NFC-normalised, 1 to
// SUGGEST_MAX characters (code points), with no control characters and no line or paragraph separators; null when refused.
export const SUGGEST_MAX = 200;
export function cleanSuggestion(v) {
  if (typeof v !== "string") return null;
  const text = v.normalize("NFC").trim();
  const n = Array.from(text).length;
  if (n < 1 || n > SUGGEST_MAX) return null;
  if (/[\p{Cc}\p{Zl}\p{Zp}]/u.test(text)) return null;
  return text;
}
// One suggestion per volunteer per word; a second one replaces the first.
export const SUGGEST_SQL = `INSERT INTO suggestions (task_id, contributor, text, at) VALUES (?1, ?2, ?3, ?4)
ON CONFLICT (task_id, contributor) DO UPDATE SET text = excluded.text, at = excluded.at`;
// A note (README.md, "Notes"): free text a volunteer leaves on a word, apart from the answer and from a suggestion ("this is J
// not I, they were one letter in Fraktur", "the k serif is faint", "show more of the line"). Like a suggestion it is evidence
// only: nothing about it reads or writes answers, counts, settled or outcome, and a held or settled word takes notes too.
// Trimmed and NFC-normalised, 1 to NOTE_MAX characters (code points). Line breaks are kept (\r\n and \r become \n, a run of three
// or more becomes two); any other control character and the line and paragraph separators are refused. null when refused.
export const NOTE_MAX = 1000;
export function cleanNote(v) {
  if (typeof v !== "string") return null;
  const text = v.normalize("NFC").replace(/\r\n?/g, "\n").replace(/\n{3,}/g, "\n\n").trim();
  const n = Array.from(text).length;
  if (n < 1 || n > NOTE_MAX) return null;
  if (/[\p{Zl}\p{Zp}]|[^\P{Cc}\n]/u.test(text)) return null;
  return text;
}
// The table, as in schema.sql and migrations/0008-notes.sql. D1 migrations are applied by hand and the deploy can come first,
// so the Worker runs this (IF NOT EXISTS: a no-op once the table is there) before it writes or reads notes, and the feature
// works whichever of the two happens first. It is one cheap statement on a request that is rare next to answers.
export const NOTES_TABLE_SQL = `CREATE TABLE IF NOT EXISTS notes (
  task_id TEXT NOT NULL,
  contributor TEXT NOT NULL,
  text TEXT NOT NULL,
  at INTEGER NOT NULL,
  PRIMARY KEY (task_id, contributor)
)`;
// The table of word boxes, as in schema.sql and migrations/0009-box-answers.sql, run first for the same reason as the notes table.
export const BOX_TABLE_SQL = `CREATE TABLE IF NOT EXISTS box_answers (
  task_id TEXT NOT NULL,
  contributor TEXT NOT NULL,
  boxes TEXT NOT NULL,
  at INTEGER NOT NULL,
  PRIMARY KEY (task_id, contributor)
)`;
// One note per volunteer per word; a second one replaces the first.
export const NOTE_SQL = `INSERT INTO notes (task_id, contributor, text, at) VALUES (?1, ?2, ?3, ?4)
ON CONFLICT (task_id, contributor) DO UPDATE SET text = excluded.text, at = excluded.at`;
const SESSION_DAYS = 30;
const SETTLE_MIN = 3; // answers before a word can settle
const DISPUTE_AT = 7; // answers after which a word that never agreed is closed as disputed
// The page's display revision (public/app.js, DISPLAY). An answer to a word marked confusable_display must come from a page
// at this revision or later: an open tab from before the served font keeps drawing the letters alike, and its answer would
// otherwise count as a new one once the word is reopened. An answer to a gutter task whose line leans (line.x1) must come
// from revision 2 or later too: an older page ignores x1 and draws a vertical line, so its answer judges a different line.
// Revision 3 adds the English rule that joined letters (ct, fi, fl, ff, ſt) are typed as their separate letters.
// Revision 4 shows an included reading pick's own question and rules in place of the page's: an older /en page would show a
// whole-line check (en-lines, where capitals and punctuation count) under rules that say they don't, so it is neither served
// one nor allowed to answer one.
// Raise both together when a display change needs the same.
export const DISPLAY_REVISION = 4;
// SQL for "this task needs an up-to-date page" (the conditions above), on a row of `tasks`.
const NEEDS_CURRENT_PAGE = `(confusable_display = 1 OR lang = 'en-lines' OR (json_extract(body, '$.kind') = 'gutter' AND json_type(body, '$.line.x1') IS NOT NULL))`;
const enc = new TextEncoder();

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    try {
      if (url.pathname.startsWith("/api/")) return await api(request, env, url);
      if (url.pathname.startsWith("/clips/")) return await clip(request, env, url, ctx);
      if (url.pathname.startsWith("/admin/")) return await admin(request, env, url);
      return env.ASSETS.fetch(request);
    } catch (e) {
      if (e instanceof HttpError) return json({ error: e.message }, e.status);
      console.error("unhandled", e && e.stack ? e.stack : String(e));
      return json({ error: "internal error" }, 500);
    }
  },
};

export class HttpError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

export function json(body, status = 200, headers = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store", ...headers },
  });
}

// ---------- the settling rule ----------

// counts: {a, b, neither, unsure, notext, badcrop}, in that order: a tie goes to the first. A word settles once at least SETTLE_MIN people
// answered and one answer has two thirds of them. After DISPUTE_AT answers without that, it closes as disputed. Bad crop answers
// count in n like any other; when badcrop is the answer with two thirds, the outcome is `bad_crop` (SETTLE_SQL also holds the task).
export const BAD_CROP = "bad_crop";
export function settle(counts) {
  const n = Object.values(counts).reduce((s, v) => s + v, 0);
  let top = null;
  for (const [k, v] of Object.entries(counts)) if (top === null || v > counts[top]) top = k;
  if (n >= SETTLE_MIN && top !== null && counts[top] * 3 >= n * 2) return { n, settled: 1, outcome: top === "badcrop" ? BAD_CROP : top };
  if (n >= DISPUTE_AT) return { n, settled: 1, outcome: "disputed" };
  return { n, settled: 0, outcome: null };
}

// ---------- sessions ----------

function b64url(bytes) {
  let s = "";
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "");
}

function unb64url(s) {
  const bin = atob(s.replaceAll("-", "+").replaceAll("_", "/"));
  return Uint8Array.from(bin, (c) => c.charCodeAt(0));
}

async function hmacKey(secret) {
  return crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign", "verify"]);
}

export async function signSession(secret, contributor, now = Date.now()) {
  const payload = b64url(enc.encode(JSON.stringify({ c: contributor, e: now + SESSION_DAYS * 86400e3 })));
  const sig = new Uint8Array(await crypto.subtle.sign("HMAC", await hmacKey(secret), enc.encode(payload)));
  return payload + "." + b64url(sig);
}

export async function verifySession(secret, token, now = Date.now()) {
  if (typeof token !== "string" || token.length > 400) return null;
  const [payload, sig] = token.split(".");
  if (!payload || !sig) return null;
  let ok = false;
  try {
    ok = await crypto.subtle.verify("HMAC", await hmacKey(secret), unb64url(sig), enc.encode(payload));
  } catch {
    return null;
  }
  if (!ok) return null;
  let body;
  try {
    body = JSON.parse(new TextDecoder().decode(unb64url(payload)));
  } catch {
    return null;
  }
  if (typeof body.c !== "string" || typeof body.e !== "number" || body.e < now) return null;
  return body.c;
}

async function contributorOf(request, env, { limited = false } = {}) {
  const auth = request.headers.get("authorization") || "";
  const c = auth.startsWith("Bearer ") ? await verifySession(env.SESSION_KEY, auth.slice(7)) : null;
  if (!c) throw new HttpError(401, "session required");
  if (limited && env.ANSWER_LIMIT) {
    const { success } = await env.ANSWER_LIMIT.limit({ key: c });
    if (!success) throw new HttpError(429, "too many answers; slow down");
  }
  return c;
}

async function turnstileOk(env, token, ip) {
  if (typeof token !== "string" || !token || token.length > 4096) return false;
  const form = new FormData();
  form.append("secret", env.TURNSTILE_SECRET);
  form.append("response", token);
  if (ip) form.append("remoteip", ip);
  const r = await fetch("https://challenges.cloudflare.com/turnstile/v0/siteverify", { method: "POST", body: form });
  const out = await r.json();
  return out.success === true;
}

// ---------- public API ----------

// Reads at most `max` bytes: a declared or streamed body past that is refused before it is
// buffered, so an anonymous request can't make the Worker hold a large body in memory.
export async function readLimited(request, max) {
  const declared = Number(request.headers.get("content-length"));
  if (declared > max) throw new HttpError(413, "body too large");
  if (!request.body) return "";
  const reader = request.body.getReader();
  const chunks = [];
  let size = 0;
  for (;;) {
    const { done, value } = await reader.read();
    if (done) break;
    size += value.byteLength;
    if (size > max) {
      await reader.cancel();
      throw new HttpError(413, "body too large");
    }
    chunks.push(value);
  }
  const all = new Uint8Array(size);
  let at = 0;
  for (const c of chunks) { all.set(c, at); at += c.byteLength; }
  return new TextDecoder().decode(all);
}

async function body(request, max = 4096) {
  const text = await readLimited(request, max);
  try {
    return JSON.parse(text);
  } catch {
    throw new HttpError(400, "body must be JSON");
  }
}

function lang(url) {
  const l = url.searchParams.get("lang") || "";
  if (!/^[a-z]{2,3}(-[A-Za-z0-9]{2,8})*$/.test(l)) throw new HttpError(400, "lang required");
  return l;
}

// A task's body as the page gets it. `private` (blind tasks: which reading is which, the truth for a
// calibration item, the sampling strata) stays on the server until the task has settled and been exported.
export function shownBody(text) {
  const { private: _hidden, ...shown } = JSON.parse(text);
  return shown;
}

async function api(request, env, url) {
  const p = url.pathname;
  if (p === "/api/config" && request.method === "GET") {
    return json({ turnstile_site_key: env.TURNSTILE_SITE_KEY || "" }, 200, { "cache-control": "public, max-age=300" });
  }
  if (p === "/api/languages" && request.method === "GET") {
    const rows = await env.DB.prepare(
      // The language list counts the words a visitor can still be given or that were checked: a held word (marked, or held
      // with a reason) is in neither figure, whatever it had settled as. `held` says how many were left out.
      `SELECT l.code, l.config, COUNT(CASE WHEN t.held = 0 THEN 1 END) AS tasks, SUM(CASE WHEN t.held = 0 THEN t.settled ELSE 0 END) AS settled,
              COUNT(CASE WHEN t.held = 1 THEN 1 END) AS held
       FROM languages l LEFT JOIN tasks t ON t.lang = l.code GROUP BY l.code ORDER BY l.code`,
    ).all();
    return json(languageList(rows.results), 200, {
      "cache-control": "public, max-age=60",
    });
  }
  const m = p.match(/^\/api\/languages\/([a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*)$/);
  if (m && request.method === "GET") {
    const row = await env.DB.prepare("SELECT config FROM languages WHERE code = ?").bind(m[1]).first();
    if (!row) throw new HttpError(404, "no such language");
    return new Response(row.config, { headers: { "content-type": "application/json; charset=utf-8", "cache-control": "public, max-age=300" } });
  }
  if (p === "/api/session" && request.method === "POST") {
    const b = await body(request);
    if (!(await turnstileOk(env, b.turnstile, request.headers.get("cf-connecting-ip")))) throw new HttpError(403, "the browser check failed; reload and try again");
    const c = b64url(crypto.getRandomValues(new Uint8Array(16)));
    return json({ session: await signSession(env.SESSION_KEY, c) });
  }
  if (p === "/api/papers" && request.method === "GET") {
    // The newspapers a language's words come from (README.md, "One newspaper at a time"), most open words first.
    const langs = JSON.stringify(await queueOf(env, lang(url), mixes(url)));
    const rows = await env.DB.prepare(PAPERS_SQL).bind(langs).all();
    const keys = await env.DB.prepare(PAPER_KEYS_SQL).bind(langs).all();
    return json(papersOf(rows.results, keys.results), 200, { "cache-control": "public, max-age=60" });
  }
  if (p === "/api/next" && request.method === "GET") {
    const c = await contributorOf(request, env);
    const l = lang(url);
    const skip = (url.searchParams.get("skip") || "").split(",").filter(Boolean).slice(0, 50);
    const holes = skip.map(() => "?").join(",");
    // ?paper=<lccn>: only words from that newspaper's pages (README.md, "One newspaper at a time").
    const paper = url.searchParams.get("paper") || "";
    if (paper && !PAPER.test(paper)) throw new HttpError(400, "paper must be a title id such as sn84027101");
    // A language's queue also serves the languages its configuration `includes` (README.md, "One entry per language"), but only
    // to a page that says it draws each word with its own language's configuration (?mix=1). A tab opened before that would
    // show an included blind word with the page's own letter guide, so it keeps getting only its own language until reloaded.
    const langs = await queueOf(env, l, mixes(url));
    // Included languages named in `serve_last` come only after every other open word this visitor could get (README.md, "One
    // entry per language"), so a set that builds truth never takes answers from a test sharing its volunteers.
    const last = langs.length > 1 ? await serveLastOf(env, l, langs) : [];
    // An included task that needs an up-to-date page is not offered to an older one, which would send an answer only to have it
    // refused. On the task's own page it still is, so that visitor is told to reload.
    const current = Number(url.searchParams.get("display")) >= DISPLAY_REVISION;
    const row = await env.DB.prepare(
      `SELECT id, lang, body, n FROM tasks t WHERE lang IN (SELECT value FROM json_each(?)) AND settled = 0 AND held = 0
         AND NOT EXISTS (SELECT 1 FROM answers a WHERE a.task_id = t.id AND a.contributor = ?)
         ${current ? "" : `AND (lang = ? OR NOT ${NEEDS_CURRENT_PAGE})`}
         ${paper ? `AND ${PAPER_OF} = ?` : ""}
         ${skip.length ? `AND id NOT IN (${holes})` : ""}
       ORDER BY lang IN (SELECT value FROM json_each(?)), n DESC, random() LIMIT 1`,
    )
      .bind(JSON.stringify(langs), c, ...(current ? [] : [l]), ...(paper ? [paper] : []), ...skip, JSON.stringify(last))
      .first();
    const mine = await env.DB.prepare("SELECT COUNT(*) AS k FROM answers WHERE contributor = ?").bind(c).first();
    // `lang` says which language's configuration draws the word: one of an including language's own sets may differ.
    return json({ task: row ? { id: row.id, lang: row.lang, ...shownBody(row.body) } : null, answered: mine.k });
  }
  if (p === "/api/answers" && request.method === "POST") {
    const c = await contributorOf(request, env, { limited: true });
    const b = await body(request, 16384); // room for BOXES_MAX boxes, as shrunk and as drawn
    if (typeof b.task !== "string" || b.task.length > 300 || !CHOICES.has(b.choice)) throw new HttpError(400, "task and choice required");
    const t = await env.DB.prepare(`SELECT id, settled, held, confusable_display, json_type(body, '$.private') AS blind, json_extract(body, '$.kind') AS kind, ${NEEDS_CURRENT_PAGE} AS current_page FROM tasks WHERE id = ?`).bind(b.task).first();
    if (!t) throw new HttpError(404, "no such task");
    if (t.kind === "gutter" && GUTTER_REFUSED.has(b.choice)) throw new HttpError(400, "this question takes yes, no or can't tell (or bad crop)");
    if (t.kind === "cover" && COVER_REFUSED.has(b.choice)) throw new HttpError(400, "this question takes yes, no, not text or can't tell (or bad crop)");
    if (t.kind === "boxes" && BOXES_REFUSED.has(b.choice)) throw new HttpError(400, "this question takes boxes, not text or can't tell (or bad crop)");
    const boxes = t.kind === "boxes" && b.choice === "a" ? cleanBoxes(b.boxes) : null;
    if (t.kind === "boxes" && b.choice === "a" && !boxes) throw new HttpError(400, `boxes must be 1 to ${BOXES_MAX} boxes of four fractions of the picture, or eight with the edges as drawn`);
    if (t.settled && t.blind) throw new HttpError(409, "this word is already checked");
    if (t.held) throw new HttpError(409, "this word is not open for answers");
    if (t.current_page && !(Number(b.display) >= DISPLAY_REVISION)) throw new HttpError(426, "this page is out of date: reload it, then answer again");
    if (t.kind === "boxes") await recordBoxes(env, b.task, c, b.choice, boxes);
    else await record(env, b.task, c, b.choice, Date.now(), Number(b.display) || 0, fontOf(b.font), namesOf(b.names_shown));
    return json({ ok: true });
  }
  if (p === "/api/suggestions" && request.method === "POST") {
    const c = await contributorOf(request, env, { limited: true });
    // 4096 bytes: a text of 200 characters written with JSON escapes (a supplementary letter is 12 bytes) still fits.
    const b = await body(request, 4096);
    if (!b || typeof b.task !== "string" || b.task.length > 300) throw new HttpError(400, "task and text required");
    const text = cleanSuggestion(b.text);
    if (text === null) throw new HttpError(400, `text must be 1 to ${SUGGEST_MAX} characters, with no line breaks or control characters`);
    const t = await env.DB.prepare("SELECT id FROM tasks WHERE id = ?").bind(b.task).first();
    if (!t) throw new HttpError(404, "no such task");
    await env.DB.prepare(SUGGEST_SQL).bind(b.task, c, text, Date.now()).run();
    return json({ ok: true });
  }
  if (p === "/api/notes" && request.method === "POST") {
    const c = await contributorOf(request, env, { limited: true });
    // 16384 bytes: a note of 1000 characters written with JSON escapes (a supplementary letter is 12 bytes) still fits.
    const b = await body(request, 16384);
    if (!b || typeof b.task !== "string" || b.task.length > 300) throw new HttpError(400, "task and text required");
    const text = cleanNote(b.text);
    if (text === null) throw new HttpError(400, `text must be 1 to ${NOTE_MAX} characters, with no control characters`);
    const t = await env.DB.prepare("SELECT id FROM tasks WHERE id = ?").bind(b.task).first();
    if (!t) throw new HttpError(404, "no such task");
    await env.DB.prepare(NOTES_TABLE_SQL).run();
    await env.DB.prepare(NOTE_SQL).bind(b.task, c, text, Date.now()).run();
    return json({ ok: true });
  }
  if (p === "/api/stats" && request.method === "GET") {
    const l = lang(url);
    const r = await env.DB.prepare(
      "SELECT COUNT(*) AS tasks, SUM(settled) AS settled, SUM(n) AS answers FROM tasks WHERE lang = ?",
    )
      .bind(l)
      .first();
    const people = await env.DB.prepare(
      "SELECT COUNT(DISTINCT a.contributor) AS k FROM answers a JOIN tasks t ON t.id = a.task_id WHERE t.lang = ?",
    )
      .bind(l)
      .first();
    return json({ tasks: r.tasks, settled: r.settled || 0, answers: r.answers || 0, people: people.k }, 200, { "cache-control": "public, max-age=60" });
  }
  if (p === "/api/export" && request.method === "GET") {
    const l = lang(url);
    const rows = await env.DB.prepare(
      `SELECT t.id, t.set_name, t.body, t.outcome, t.settled, t.confusable_display, t.held, t.mark_reason, t.outcome_withdrawn, t.withdrawn_reason, t.withdrawn_at, t.hold_reason,
         SUM(a.choice = 'a') AS a, SUM(a.choice = 'b') AS b, SUM(a.choice = 'neither') AS neither, SUM(a.choice = 'unsure') AS unsure,
         SUM(a.choice = 'notext') AS notext, SUM(a.choice = 'badcrop') AS badcrop,
         SUM(a.font = 'loaded') AS f_loaded, SUM(a.font = 'not_loaded') AS f_not_loaded, SUM(a.font = 'none') AS f_none, SUM(a.font = 'unknown') AS f_unknown,
         SUM(a.names_shown = 'shown') AS n_shown, SUM(a.names_shown = 'not_shown') AS n_not_shown, SUM(a.names_shown = 'unknown') AS n_unknown
       FROM tasks t LEFT JOIN answers a ON a.task_id = t.id WHERE t.lang = ? GROUP BY t.id ORDER BY t.id`,
    )
      .bind(l)
      .all();
    // Answers set aside for a task marked confusable_display (README.md, "Words whose readings look alike"): counted apart.
    const set = await env.DB.prepare(
      `SELECT e.task_id, COUNT(*) AS n, SUM(e.choice = 'a') AS a, SUM(e.choice = 'b') AS b, SUM(e.choice = 'neither') AS neither,
         SUM(e.choice = 'unsure') AS unsure, SUM(e.choice = 'notext') AS notext, SUM(e.choice = 'badcrop') AS badcrop,
         SUM(e.font = 'loaded') AS f_loaded, SUM(e.font = 'not_loaded') AS f_not_loaded, SUM(e.font = 'none') AS f_none, SUM(e.font = 'unknown') AS f_unknown,
         SUM(e.names_shown = 'shown') AS n_shown, SUM(e.names_shown = 'not_shown') AS n_not_shown, SUM(e.names_shown = 'unknown') AS n_unknown
       FROM answers_excluded e JOIN tasks t ON t.id = e.task_id WHERE t.lang = ? GROUP BY e.task_id`,
    )
      .bind(l)
      .all();
    // What volunteers typed for each word (text only, in the order given): extra evidence, never part of counts or outcomes.
    const sug = await env.DB.prepare("SELECT s.task_id, s.text FROM suggestions s JOIN tasks t ON t.id = s.task_id WHERE t.lang = ? ORDER BY s.at, s.contributor")
      .bind(l)
      .all();
    const suggestions = new Map();
    for (const s of sug.results) suggestions.set(s.task_id, [...(suggestions.get(s.task_id) || []), s.text]);
    // Notes the same way (README.md, "Notes"); the table is made first in case the migration has not been run yet.
    await env.DB.prepare(NOTES_TABLE_SQL).run();
    const nt = await env.DB.prepare("SELECT n.task_id, n.text FROM notes n JOIN tasks t ON t.id = n.task_id WHERE t.lang = ? ORDER BY n.at, n.contributor")
      .bind(l)
      .all();
    const notes = new Map();
    for (const s of nt.results) notes.set(s.task_id, [...(notes.get(s.task_id) || []), s.text]);
    // Word box tasks (README.md, "Word boxes"): the drawings, without contributor.
    await env.DB.prepare(BOX_TABLE_SQL).run();
    const bx = await env.DB.prepare(`${DRAWINGS_SQL} JOIN tasks t ON t.id = d.task_id WHERE t.lang = ? AND t.settled = 1 ORDER BY d.at, d.contributor`).bind(l).all();
    const drawn = new Map();
    for (const d of bx.results) drawn.set(d.task_id, [...(drawn.get(d.task_id) || []), JSON.parse(d.boxes)]);
    const fontCounts = (r) => ({ loaded: r.f_loaded || 0, not_loaded: r.f_not_loaded || 0, none: r.f_none || 0, unknown: r.f_unknown || 0 });
    const namesCounts = (r) => ({ shown: r.n_shown || 0, not_shown: r.n_not_shown || 0, unknown: r.n_unknown || 0 });
    const choiceCounts = (r) => ({ a: r.a || 0, b: r.b || 0, neither: r.neither || 0, unsure: r.unsure || 0, notext: r.notext || 0, badcrop: r.badcrop || 0 });
    const excluded = new Map(set.results.map((e) => [e.task_id, choiceCounts(e)]));
    const excludedFonts = new Map(set.results.map((e) => [e.task_id, fontCounts(e)]));
    const excludedNames = new Map(set.results.map((e) => [e.task_id, namesCounts(e)]));
    const lines = rows.results.map((r) => {
      const t = JSON.parse(r.body);
      // A blind task keeps what each reading is, and the truth for a calibration item, in `private`: they are
      // exported once the task has settled, never before.
      const reveal = t.private && r.settled ? t.private : {};
      return JSON.stringify({
        id: r.id, set: r.set_name, page: t.page, source: t.source, a: t.a, b: t.b,
        a_is: t.private ? reveal.a_is : t.a_is, b_is: t.private ? reveal.b_is : t.b_is,
        ...(t.private ? { strata: t.private.strata, truth: reveal.truth } : {}),
        ...(t.lookalikes ? { lookalikes: t.lookalikes } : {}),
        // A column gutter task: the line as drawn and, once settled, what `private` held (which method drew it, its role, the
        // segment and page it is from, and the truth for a calibration item). Unsettled, none of the private fields are here.
        ...(t.kind === "gutter" ? { kind: "gutter", line: t.line, ...Object.fromEntries(GUTTER_REVEALED.filter((k) => reveal[k] !== undefined).map((k) => [k, reveal[k]])) } : {}),
        // A cover task: its one reading and the block in page pixels. `private.measure` is never exported.
        ...(t.kind === "cover" ? { kind: "cover", text: t.text, block_box: t.block_box } : {}),
        // A word box task: the strip, and once settled, every drawing, the words most people marked and what `private` held.
        ...(t.kind === "boxes" ? { kind: "boxes", crop: t.crop, focus: t.focus, crop_box: t.crop_box, ...(r.settled ? { drawings: drawn.get(r.id) || [], agreed: consensus(drawn.get(r.id) || []), ...reveal } : {}) } : {}),
        // Pairs of one base letter that differ only in combining marks (lookalike.py): {a, a_marks, b, b_marks, base}.
        ...(t.mark_only ? { mark_only: t.mark_only } : {}),
        counts: choiceCounts(r),
        // The same answers by what the visitor's page reported about the bundled font (FONT_STATES). Answers given before
        // the page reported it are `unknown`. The values add up to the counts' total.
        font_counts: fontCounts(r),
        // The same answers by whether the page was showing letter names (NAMES_STATES). Answers given before the page reported it
        // are `unknown`. The values add up to the counts' total.
        names_counts: namesCounts(r),
        // A marked task (README.md, "Words whose readings look alike" and "Words cut from a merged line"): the answers given before
        // are in excluded_counts, never in counts, and they don't settle the word or count in any score. `mark_reason` says why
        // (a task marked before reasons existed is confusable_display). `held` is true until the word is reopened for new answers,
        // which only a confusable_display word can be.
        ...(reasonOf(r) ? { mark_reason: reasonOf(r), ...(reasonOf(r) === "confusable_display" ? { confusable_display: true } : {}), held: !!r.held, excluded_counts: excluded.get(r.id) || choiceCounts({}), excluded_font_counts: excludedFonts.get(r.id) || fontCounts({}), excluded_names_counts: excludedNames.get(r.id) || namesCounts({}) } : {}),
        // A word held without a mark (README.md, "Taking words out of the queue without a mark"): its answers, counts and outcome
        // are as before, in `counts` and `settled`; it only takes no new answers. `hold_reason` is the slug.
        ...(!reasonOf(r) && holdOf(r) ? { held: true, hold_reason: holdOf(r) } : {}),
        // The outcome a settled word had when it was marked: it no longer counts as checked text, and `settled` above is false.
        ...(r.outcome_withdrawn ? { outcome_withdrawn: r.outcome_withdrawn, withdrawn_reason: r.withdrawn_reason, withdrawn_at: r.withdrawn_at } : {}),
        // A word that settled as bad_crop (README.md, "Bad crop"): the box is a build defect, to be rebuilt, not reader evidence.
        // `clips` names its pictures (a pick task's line and word, a gutter task's crop) so the rebuild can find them.
        ...(r.outcome === BAD_CROP ? { clips: t.kind === "gutter" || t.kind === "boxes" ? { crop: t.crop } : t.kind === "cover" ? { pageview: t.pageview, block: t.block } : { line: t.line, word: t.word } } : {}),
        // What volunteers typed for a word they judged neither reading right (README.md, "Suggestions"): text only, no contributor.
        suggestions: suggestions.get(r.id) || [],
        // What volunteers wrote about a word, apart from their answer (README.md, "Notes"): text only, oldest first, no contributor.
        notes: notes.get(r.id) || [],
        settled: !!r.settled, outcome: r.outcome,
      });
    });
    return new Response(lines.join("\n") + "\n", {
      headers: {
        "content-type": "application/x-ndjson; charset=utf-8",
        "content-disposition": `attachment; filename="check-${l}.jsonl"`,
        "cache-control": "public, max-age=300",
        "x-license": "CC0-1.0",
      },
    });
  }
  throw new HttpError(404, "not found");
}

// ---------- one entry per language (README.md, "One entry per language") ----------

// A language's configuration may name other languages in `includes`: its page then serves their open words too, mixed into its
// own queue, while each word keeps its own language, set, answers, export and settling. The included languages keep their own
// pages (old links work) and are left off the home list, whose row for the including language counts all of them.
export const LANG = /^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$/;
export const includesOf = (config) => {
  let cfg;
  try { cfg = typeof config === "string" ? JSON.parse(config) : config; } catch { return []; }
  return Array.isArray(cfg && cfg.includes) ? [...new Set(cfg.includes.filter((c) => typeof c === "string" && LANG.test(c)))].slice(0, 10) : [];
};
// `serve_last` names included languages whose words a page serves only once a visitor has no other open word in its queue: a
// set that builds truth from the same volunteers as an open test waits behind it. A name not in `includes` is ignored.
export const serveLastOf = async (env, l, langs) => {
  const row = await env.DB.prepare("SELECT config FROM languages WHERE code = ?").bind(l).first();
  return row ? lastOf(row.config).filter((c) => c !== l && langs.includes(c)) : [];
};
export const lastOf = (config) => {
  let cfg;
  try { cfg = typeof config === "string" ? JSON.parse(config) : config; } catch { return []; }
  return Array.isArray(cfg && cfg.serve_last) ? [...new Set(cfg.serve_last.filter((c) => typeof c === "string" && LANG.test(c)))].slice(0, 10) : [];
};
// The languages a page's queue draws from: the language itself, then those it includes when the page can draw them (`mix`).
export const mixes = (url) => url.searchParams.get("mix") === "1";
export async function queueOf(env, l, mix = true) {
  if (!mix) return [l];
  const row = await env.DB.prepare("SELECT config FROM languages WHERE code = ?").bind(l).first();
  return [l, ...(row ? includesOf(row.config) : []).filter((c) => c !== l)];
}
// The home list: rows of {code, config, tasks, settled, held}. An included language is listed with `part_of`, and its figures are
// added to the row of the language that includes it.
// A language marked `unlisted` is left out (README.md, "Link-only languages").
export function languageList(all) {
  const rows = all.filter((r) => JSON.parse(r.config).unlisted !== true);
  const parent = new Map();
  for (const r of rows) for (const c of includesOf(r.config)) if (c !== r.code && !parent.has(c)) parent.set(c, r.code);
  const out = rows.map((r) => {
    const c = JSON.parse(r.config);
    return { code: r.code, name: c.name, ...(typeof c.unit === "string" && /^[a-z ]{1,20}$/.test(c.unit) ? { unit: c.unit } : {}), tasks: r.tasks || 0, settled: r.settled || 0, held: r.held || 0 };
  });
  const by = new Map(out.map((r) => [r.code, r]));
  for (const r of out) {
    const p = parent.get(r.code);
    if (!p || !by.has(p) || parent.has(p)) continue;
    r.part_of = p;
    const q = by.get(p); q.tasks += r.tasks; q.settled += r.settled; q.held += r.held;
  }
  return out;
}

// ---------- one newspaper at a time (README.md, "One newspaper at a time") ----------

// A newspaper is the title id a task's page starts with: `sn84027101` in "sn84027101/1881-01-25/ed-1/seq-7" (a LoC LCCN, or a
// set's own name for a page from elsewhere). PAPER_OF is that, in SQL, on a row of `tasks`.
export const PAPER = /^[A-Za-z0-9_-]{1,40}$/;
export const PAPER_OF = `CASE WHEN instr(json_extract(body, '$.page'), '/') > 0
  THEN substr(json_extract(body, '$.page'), 1, instr(json_extract(body, '$.page'), '/') - 1) ELSE json_extract(body, '$.page') END`;
// Per newspaper: its words still open to anyone (not settled, not held), all its words, and one of its labels, which name the
// paper ("Luxemburger Gazette, 25 January 1881, page 7"). Ordered most open words first, so the page starts with that paper.
export const PAPERS_SQL = `SELECT ${PAPER_OF} AS paper, SUM(settled = 0 AND held = 0) AS open, COUNT(*) AS tasks, MIN(json_extract(body, '$.label')) AS label
  FROM tasks WHERE lang IN (SELECT value FROM json_each(?1)) AND json_extract(body, '$.page') IS NOT NULL GROUP BY paper ORDER BY open DESC, paper`;
// The letter-key maps (README.md, "Letter key") of each newspaper's pages, from which the page draws the paper's letter guide.
export const PAPER_KEYS_SQL = `SELECT DISTINCT ${PAPER_OF} AS paper, json_extract(body, '$.key') AS key
  FROM tasks WHERE lang IN (SELECT value FROM json_each(?1)) AND json_extract(body, '$.key') IS NOT NULL ORDER BY paper, key`;
// The paper's name is its label without the date and page.
export const paperName = (label, paper) => (typeof label === "string" && label ? label.replace(/,\s*\d{1,2} \p{L}+ \d{4}, page \d+$/u, "").trim() || paper : paper);
export function papersOf(rows, keyRows = []) {
  const keys = new Map();
  for (const r of keyRows) if (r.paper && typeof r.key === "string") keys.set(r.paper, [...(keys.get(r.paper) || []), r.key]);
  return rows.filter((r) => r.paper && PAPER.test(r.paper)).map((r) => ({
    paper: r.paper, name: paperName(r.label, r.paper), open: r.open || 0, tasks: r.tasks || 0, keys: (keys.get(r.paper) || []).slice(0, 12),
  }));
}

// The language's new configuration (?1) with the stored examples, if it has any, put back in.
export const KEEP_EXAMPLES_SQL = `
UPDATE languages SET config = CASE
  WHEN json_type(config, '$.examples') IS NULL THEN json(?1)
  ELSE json_set(json(?1), '$.examples', json(json_extract(config, '$.examples')))
END
WHERE code = ?2`;

// Recounts a word's answers and applies settle()'s rule in SQL, so the upsert and the recount run
// in one D1 batch (one transaction) and a slower request can't write back stale counts.
// worker.test.mjs checks it against settle() on SQLite. A word that settles as bad_crop is also held, in the same statement, so it
// leaves the queue and takes no more answers; its answers stay. An unmarked word is held with hold_reason `bad_crop` (as action
// "hold" would, and "release" undoes it); a reopened confusable_display word is held as a marked one is, with no hold_reason.
export const SETTLE_SQL = `
WITH c AS (
  SELECT COUNT(*) AS n,
    COALESCE(SUM(choice = 'a'), 0) AS a, COALESCE(SUM(choice = 'b'), 0) AS b,
    COALESCE(SUM(choice = 'neither'), 0) AS ne, COALESCE(SUM(choice = 'unsure'), 0) AS u,
    COALESCE(SUM(choice = 'notext'), 0) AS nt, COALESCE(SUM(choice = 'badcrop'), 0) AS bc
  FROM answers WHERE task_id = ?1
), t AS (
  SELECT n, MAX(a, b, ne, u, nt, bc) AS top,
    CASE WHEN a >= b AND a >= ne AND a >= u AND a >= nt AND a >= bc THEN 'a' WHEN b >= ne AND b >= u AND b >= nt AND b >= bc THEN 'b'
      WHEN ne >= u AND ne >= nt AND ne >= bc THEN 'neither' WHEN u >= nt AND u >= bc THEN 'unsure' WHEN nt >= bc THEN 'notext'
      ELSE '${BAD_CROP}' END AS pick
  FROM c
), o AS (
  SELECT n, CASE WHEN (n >= ${SETTLE_MIN} AND top * 3 >= n * 2) OR n >= ${DISPUTE_AT} THEN 1 ELSE 0 END AS settled,
    CASE WHEN n >= ${SETTLE_MIN} AND top * 3 >= n * 2 THEN pick WHEN n >= ${DISPUTE_AT} THEN 'disputed' END AS outcome
  FROM t
)
UPDATE tasks SET
  n = (SELECT n FROM o),
  settled = (SELECT settled FROM o),
  outcome = (SELECT outcome FROM o),
  held = CASE WHEN (SELECT outcome FROM o) = '${BAD_CROP}' THEN 1 ELSE held END,
  hold_reason = CASE WHEN (SELECT outcome FROM o) = '${BAD_CROP}' AND confusable_display = 0 AND mark_reason IS NULL THEN '${BAD_CROP}' ELSE hold_reason END
WHERE id = ?1`;

// A settled blind task (its body has `private`) takes no more answers, so a revision can't reopen it after its
// readings were exported, and a held task (marked confusable_display, not yet reopened) takes none either. The
// conditions are in the statement, so they hold against a racing request too. ?5 is the display revision the answer came
// from: a marked task, and a gutter task whose line leans, refuses an older one (a marked task even if it was reopened after the
// request read the task; NEEDS_CURRENT_PAGE). ?6 is the font state
// (FONT_STATES) and ?7 whether letter names were showing (NAMES_STATES); a replaced answer takes the new answer's states.
const answerSql = (also = "") => `
INSERT INTO answers (task_id, contributor, choice, at, font, names_shown)
SELECT ?1, ?2, ?3, ?4, ?6, ?7
WHERE NOT EXISTS (SELECT 1 FROM tasks WHERE id = ?1 AND ((settled = 1 AND json_type(body, '$.private') IS NOT NULL) OR held = 1
  OR (${NEEDS_CURRENT_PAGE} AND ?5 < ${DISPLAY_REVISION})))${also}
ON CONFLICT (task_id, contributor) DO UPDATE SET choice = excluded.choice, at = excluded.at, font = excluded.font, names_shown = excluded.names_shown`;
export const ANSWER_SQL = answerSql();

export async function record(env, task, contributor, choice, at = Date.now(), display = DISPLAY_REVISION, font = "unknown", names = "unknown") {
  const res = await env.DB.batch([
    env.DB.prepare(ANSWER_SQL).bind(task, contributor, choice, at, display, fontOf(font), namesOf(names)),
    env.DB.prepare(SETTLE_SQL).bind(task),
  ]);
  // Zero rows written: the task settled (blind), was held, or was marked and the page is out of date, between the check in
  // /api/answers and this statement.
  if (res && res[0] && res[0].meta && res[0].meta.changes === 0) throw new HttpError(409, "this word can't take that answer now; reload the page");
}

// ---------- word boxes (README.md, "Word boxes") ----------

// The drawings that belong to a standing answer: a drawing whose answer was changed to another choice, or set aside, is left out.
export const DRAWINGS_SQL = `SELECT d.task_id, d.boxes FROM box_answers d JOIN answers a ON a.task_id = d.task_id AND a.contributor = d.contributor AND a.choice = 'a' AND a.at = d.at`;
// Everyone else's standing answers and drawings on strip ?1, as one text: what an outcome is worked out from. `me` is the parameter
// that names the contributor left out. A contributor's `at` rises with each answer to a strip (recordBoxes), so two states never look alike.
const othersSql = (me) => `(SELECT json_group_array(json_array(o.contributor, o.choice, o.at, o.boxes)) FROM (SELECT a.contributor, a.choice, a.at, d.boxes
  FROM answers a LEFT JOIN box_answers d ON d.task_id = a.task_id AND d.contributor = a.contributor AND d.at = a.at AND a.choice = 'a'
  WHERE a.task_id = ?1 AND a.contributor <> ${me} ORDER BY a.contributor) o)`;
export const BOX_STATE_SQL = `SELECT ${othersSql("?2")} AS others, (SELECT at FROM answers WHERE task_id = ?1 AND contributor = ?2) AS mine,
  (SELECT settled = 1 OR held = 1 FROM tasks WHERE id = ?1) AS closed`;
// The answer is taken only while the strip is as it was read: ?8 is the others' state, ?9 the time of this contributor's answer.
export const BOX_ANSWER_SQL = answerSql(` AND ${othersSql("?2")} = ?8 AND (SELECT at FROM answers WHERE task_id = ?1 AND contributor = ?2) IS ?9`);
// Only beside the answer just written: a refused answer leaves no drawing behind, and never replaces one saved in the same millisecond.
export const BOX_SAVE_SQL = `INSERT INTO box_answers (task_id, contributor, boxes, at)
  SELECT ?1, ?2, ?3, ?4 WHERE EXISTS (SELECT 1 FROM answers WHERE task_id = ?1 AND contributor = ?2 AND at = ?4 AND choice = 'a')
  ON CONFLICT (task_id, contributor) DO UPDATE SET boxes = excluded.boxes, at = excluded.at WHERE box_answers.at <> excluded.at`;
// Written only if the answers are the ones the outcome was worked out from: the others as read (?6), and this one (?5, ?7, ?8, ?9).
export const BOX_SETTLE_SQL = `UPDATE tasks SET n = ?2, settled = ?3, outcome = ?4,
  held = CASE WHEN ?4 = '${BAD_CROP}' THEN 1 ELSE held END,
  hold_reason = CASE WHEN ?4 = '${BAD_CROP}' THEN '${BAD_CROP}' ELSE hold_reason END
WHERE id = ?1 AND ${othersSql("?5")} = ?6
  AND EXISTS (SELECT 1 FROM answers WHERE task_id = ?1 AND contributor = ?5 AND choice = ?7 AND at = ?8)
  AND (?9 IS NULL OR EXISTS (SELECT 1 FROM box_answers WHERE task_id = ?1 AND contributor = ?5 AND at = ?8 AND boxes = ?9))`;
const BOX_TRIES = 8;

// Saves a word box answer and settles the strip. Whether drawings agree can't be said in SQL, so the outcome is worked out here from
// what was read, and the answer and the outcome are written in one batch (one transaction) that does nothing if another answer came
// in between. Then it reads again. So answers are taken one at a time, and none is accepted after the one that settles the strip.
export async function recordBoxes(env, task, contributor, choice, boxes, now = Date.now()) {
  await env.DB.prepare(BOX_TABLE_SQL).run();
  const drawn = boxes ? JSON.stringify(boxes) : null;
  for (let i = 0; i < BOX_TRIES; i++) {
    const { others, mine, closed } = await env.DB.prepare(BOX_STATE_SQL).bind(task, contributor).first();
    if (closed !== 0) break;
    const at = mine === null ? now : Math.max(now, mine + 1);
    const counts = { a: 0, unsure: 0, notext: 0, badcrop: 0 }, drawings = boxes ? [boxes] : [];
    counts[choice]++;
    for (const [, c, , d] of JSON.parse(others)) { counts[c]++; if (d) drawings.push(JSON.parse(d)); }
    const s = settleBoxes(counts, drawings);
    const saved = await env.DB.batch([
      env.DB.prepare(BOX_ANSWER_SQL).bind(task, contributor, choice, at, DISPLAY_REVISION, "none", "unknown", others, mine),
      ...(drawn ? [env.DB.prepare(BOX_SAVE_SQL).bind(task, contributor, drawn, at)] : []),
      env.DB.prepare(BOX_SETTLE_SQL).bind(task, s.n, s.settled, s.outcome, contributor, others, choice, at, drawn),
    ]);
    if (saved[0].meta.changes > 0) return;
    if (i === BOX_TRIES - 1) throw new HttpError(503, "this strip is busy; try again"); // the page sends it again by itself
  }
  throw new HttpError(409, "this strip can't take that answer now; reload the page");
}

// ---------- words whose readings look alike (README.md, "Words whose readings look alike") ----------

// Marking a task sets its existing answers aside, in one batch (one transaction) per task: they are copied to
// answers_excluded, the copy is checked against the original, the originals leave `answers` (so they settle nothing and count
// in no figure, and their authors may answer again) and the task is held out of the queue, unsettled, with its count at zero.
// Nothing is deleted without a copy; the statement that checks the copy fails the batch if a row is missing. A settled task
// keeps the outcome it had in outcome_withdrawn, with the reason and the time, so it can be told from one never settled.
// Every statement is guarded by the task still being unmarked, inside the transaction, so a request that read the task before
// another marked it (and the task was reopened and took new answers) changes nothing. The reason is `confusable_display`
// (readings that look alike in the visitor's font; the word can be reopened) or `merged_line` (the clip covers two printed
// lines; the word stays held and is never reopened). A task marked before reasons existed has confusable_display = 1 and no
// mark_reason, and reads as confusable_display.
export const MARK_REASONS = ["confusable_display", "merged_line"];
// A task can be marked when it is unmarked, or (for merged_line only) when it is marked confusable_display, as the four
// marked before reasons existed are: a clip that covers two printed lines outranks look-alike letters, and such a task may have
// been reopened, answered and settled again. That move copies its current answers to answers_excluded and withdraws its current
// outcome. It is refused (the task stays as it was and is listed under `unchanged`) when it could not keep everything: a current
// answer whose contributor already has a different set-aside answer, or a settled outcome on a task that already holds a
// withdrawn one. A task marked merged_line is never marked again.
const MARKABLE = `((confusable_display = 0 AND mark_reason IS NULL)
  OR (?2 = 'merged_line' AND confusable_display = 1 AND mark_reason IS NOT 'merged_line'
      AND NOT (settled = 1 AND outcome_withdrawn IS NOT NULL)
      AND NOT EXISTS (SELECT 1 FROM answers a JOIN answers_excluded x ON x.task_id = a.task_id AND x.contributor = a.contributor
                       WHERE a.task_id = ?1 AND (x.choice <> a.choice OR x.at <> a.at))))`;
// A held-only word (action "hold") has held = 1, no mark (confusable_display = 0, mark_reason NULL) and hold_reason set to the
// slug. holdOf gives the slug or null.
export const HOLD_REASON = /^[a-z0-9-]{1,40}$/;
export const holdOf = (r) => (r.held && !r.confusable_display && !r.mark_reason && r.hold_reason ? r.hold_reason : null);
export const HOLD_SQL = `UPDATE tasks SET held = 1, hold_reason = ?2
  WHERE id = ?1 AND held = 0 AND confusable_display = 0 AND mark_reason IS NULL`;
export const RELEASE_HOLD_SQL = `UPDATE tasks SET held = 0, hold_reason = NULL
  WHERE id = ?1 AND held = 1 AND confusable_display = 0 AND mark_reason IS NULL AND hold_reason IS NOT NULL`;
export const reasonOf = (r) => r.mark_reason || (r.confusable_display ? "confusable_display" : null);
// [sql, which of (id, reason, at) it binds, in the order of its ?1, ?2, ?3]
export const MARK_SQL = [
  [`INSERT INTO answers_excluded (task_id, contributor, choice, at, font, names_shown) SELECT task_id, contributor, choice, at, font, names_shown FROM answers a
     WHERE task_id = ?1 AND EXISTS (SELECT 1 FROM tasks WHERE id = ?1 AND ${MARKABLE})
       AND NOT EXISTS (SELECT 1 FROM answers_excluded x WHERE x.task_id = a.task_id AND x.contributor = a.contributor)`, ["id", "reason"]],
  [`SELECT CASE WHEN EXISTS (SELECT 1 FROM tasks WHERE id = ?1 AND ${MARKABLE})
     AND EXISTS (SELECT 1 FROM answers a WHERE a.task_id = ?1 AND NOT EXISTS
       (SELECT 1 FROM answers_excluded x WHERE x.task_id = a.task_id AND x.contributor = a.contributor AND x.choice = a.choice AND x.at = a.at))
     THEN json_extract('answers were not all copied', '$') END`, ["id", "reason"]],
  [`DELETE FROM answers WHERE task_id = ?1 AND EXISTS (SELECT 1 FROM tasks WHERE id = ?1 AND ${MARKABLE})`, ["id", "reason"]],
  [`UPDATE tasks SET mark_reason = ?2, confusable_display = CASE WHEN ?2 = 'confusable_display' THEN 1 ELSE 0 END, held = 1,
       outcome_withdrawn = CASE WHEN settled = 1 THEN outcome ELSE outcome_withdrawn END, withdrawn_reason = CASE WHEN settled = 1 THEN ?2 ELSE withdrawn_reason END,
       withdrawn_at = CASE WHEN settled = 1 THEN ?3 ELSE withdrawn_at END,
       hold_reason = NULL, n = 0, settled = 0, outcome = NULL
     WHERE id = ?1 AND ${MARKABLE}`, ["id", "reason", "at"]],
];
export const markStatements = (id, reason = "confusable_display", at = Date.now()) => MARK_SQL.map(([sql, uses]) => [sql, uses.map((u) => ({ id, reason, at })[u])]);
// Reopening lets a task marked confusable_display take new answers again. Its excluded answers stay excluded. A merged_line task is never reopened.
export const REOPEN_CONFUSABLE_SQL = `UPDATE tasks SET held = 0 WHERE id = ?1 AND confusable_display = 1 AND held = 1`;

// Applies "mark" (with a reason) or "reopen" to task ids. Marking a task that is already marked, for any reason, does nothing
// (so a second run can't set aside the new answers); reopening a task that isn't held, or isn't confusable_display, does
// nothing. `found` only tells which ids are tasks.
export async function confusable(env, action, ids, reason = "confusable_display", at = Date.now()) {
  const found = new Map();
  for (let i = 0; i < ids.length; i += 50) {
    const part = ids.slice(i, i + 50);
    const rows = await env.DB.prepare(`SELECT id, confusable_display, held FROM tasks WHERE id IN (${part.map(() => "?").join(",")})`).bind(...part).all();
    for (const r of rows.results) found.set(r.id, r);
  }
  const out = { action, ...(action === "mark" || action === "hold" ? { reason } : {}), requested: ids.length, changed: [], unchanged: [], missing: ids.filter((i) => !found.has(i)) };
  for (const id of ids) {
    if (!found.has(id)) continue;
    // changed or not is what the guarded UPDATE did, not what was read above
    let changes;
    if (action === "mark") {
      const res = await env.DB.batch(markStatements(id, reason, at).map(([sql, args]) => env.DB.prepare(sql).bind(...args)));
      changes = res[res.length - 1].meta.changes;
    } else if (action === "hold") {
      changes = (await env.DB.prepare(HOLD_SQL).bind(id, reason).run()).meta.changes;
    } else if (action === "release") {
      changes = (await env.DB.prepare(RELEASE_HOLD_SQL).bind(id).run()).meta.changes;
    } else {
      changes = (await env.DB.prepare(REOPEN_CONFUSABLE_SQL).bind(id).run()).meta.changes;
    }
    (changes ? out.changed : out.unchanged).push(id);
  }
  return out;
}

// ---------- clips ----------

// Clips never change once loaded (a new set gets new keys), so each one is kept in Cloudflare's edge cache
// for a year: a Worker's response isn't cached on its own, so without this every view is an R2 read.
async function clip(request, env, url, ctx) {
  if (request.method !== "GET" && request.method !== "HEAD") throw new HttpError(405, "method not allowed");
  const key = decodeURIComponent(url.pathname.slice("/clips/".length));
  if (!/^[A-Za-z0-9._\-/]{1,300}$/.test(key) || key.includes("..")) throw new HttpError(404, "not found");
  const cache = typeof caches !== "undefined" ? caches.default : null;
  const cacheKey = new Request(url.origin + url.pathname, { method: "GET" });
  let res = cache ? await cache.match(cacheKey) : undefined;
  if (!res) {
    const obj = await env.CLIPS.get(key);
    if (!obj) throw new HttpError(404, "not found");
    res = new Response(obj.body, {
      headers: {
        "content-type": obj.httpMetadata?.contentType || "image/jpeg",
        "cache-control": "public, max-age=31536000, immutable",
        etag: obj.httpEtag,
      },
    });
    if (cache && ctx) ctx.waitUntil(cache.put(cacheKey, res.clone()));
  }
  return request.method === "HEAD" ? new Response(null, { status: res.status, headers: res.headers }) : res;
}

// ---------- loading tasks (README.md, "Loading a language") ----------

function timingSafeEqual(a, b) {
  const x = enc.encode(a), y = enc.encode(b);
  let d = x.length ^ y.length;
  for (let i = 0; i < Math.max(x.length, y.length); i++) d |= (x[i] || 0) ^ (y[i] || 0);
  return d === 0;
}

async function admin(request, env, url) {
  const auth = request.headers.get("authorization") || "";
  if (!env.ADMIN_TOKEN || !auth.startsWith("Bearer ") || !timingSafeEqual(auth.slice(7), env.ADMIN_TOKEN)) throw new HttpError(401, "unauthorized");
  const p = url.pathname;
  let m;
  if ((m = p.match(/^\/admin\/clips\/(.+)$/)) && request.method === "PUT") {
    const key = decodeURIComponent(m[1]);
    if (!/^[A-Za-z0-9._\-/]{1,300}$/.test(key) || key.includes("..")) throw new HttpError(400, "bad key");
    // Pictures, and a letter key's map (README.md, "Letter key"), a JSON clip the page reads; nothing else.
    const type = request.headers.get("content-type") || "image/jpeg";
    if (!/^(image\/(jpeg|png|webp)|application\/json)$/.test(type)) throw new HttpError(400, "images and JSON maps only");
    await env.CLIPS.put(key, request.body, { httpMetadata: { contentType: type } });
    return json({ ok: true, key });
  }
  if ((m = p.match(/^\/admin\/languages\/([a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*)$/)) && request.method === "PUT") {
    const cfg = await body(request, 200000);
    if (typeof cfg.name !== "string") throw new HttpError(400, "name required");
    // ?keep=examples (sync-languages.mjs): replace the rest but keep the stored examples, in one
    // statement, so pictures load.sh sends meanwhile aren't overwritten with an older copy.
    if (url.searchParams.get("keep") === "examples") {
      const r = await env.DB.prepare(KEEP_EXAMPLES_SQL).bind(JSON.stringify(cfg), m[1]).run();
      if (!r.meta?.changes) throw new HttpError(404, "no such language");
      return json({ ok: true });
    }
    // ?create=only (sync-languages.mjs, a language that includes others): insert only if the row is still absent, so a row load.sh
    // made meanwhile, with its examples, is never replaced; `created` says which happened.
    if (url.searchParams.get("create") === "only") {
      const r = await env.DB.prepare("INSERT INTO languages (code, config) VALUES (?, ?) ON CONFLICT (code) DO NOTHING").bind(m[1], JSON.stringify(cfg)).run();
      return json({ ok: true, created: !!r.meta?.changes });
    }
    await env.DB.prepare("INSERT INTO languages (code, config) VALUES (?, ?) ON CONFLICT (code) DO UPDATE SET config = excluded.config")
      .bind(m[1], JSON.stringify(cfg))
      .run();
    return json({ ok: true });
  }
  if (p === "/admin/tasks" && request.method === "POST") {
    // JSON lines: {id, lang, set, ...shown fields}. Existing tasks keep their answers; their body is replaced.
    // A line with `if_body` (the body text the sender read, as stored) is a conditional replacement: it updates an
    // existing task only while its stored body is still exactly that text, never inserts, and is listed in `stale`
    // when the body had changed (tools/recompute_marks.py, so a load can't overwrite another loader's edit).
    const text = await request.text();
    const stmts = [], conditional = [];
    for (const line of text.split("\n")) {
      if (!line.trim()) continue;
      const t = JSON.parse(line);
      if (typeof t.id !== "string" || typeof t.lang !== "string" || typeof t.set !== "string") throw new HttpError(400, "id, lang and set required");
      const { id, lang: l, set, if_body: expected, ...shown } = t;
      if (shown.kind === "gutter") {
        const bad = gutterLineError(shown.line);
        if (bad) throw new HttpError(400, `${id}: ${bad}`);
      }
      if (shown.kind === "boxes") {
        // Always blind: a settled strip takes no more answers, so its drawings can be exported.
        const bad = focusError(shown.focus) || (typeof shown.crop === "string" && shown.crop ? null : "a boxes task needs crop") || (shown.private && typeof shown.private === "object" ? null : "a boxes task needs private");
        if (bad) throw new HttpError(400, `${id}: ${bad}`);
      }
      if (expected !== undefined) {
        if (typeof expected !== "string") throw new HttpError(400, "if_body must be the stored body text");
        stmts.push(env.DB.prepare("UPDATE tasks SET body = ? WHERE id = ? AND lang = ? AND set_name = ? AND body = ?").bind(JSON.stringify(shown), id, l, set, expected));
        conditional.push([stmts.length - 1, id]);
        continue;
      }
      stmts.push(
        env.DB.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES (?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET body = excluded.body")
          .bind(id, l, set, JSON.stringify(shown)),
      );
    }
    const stale = [];
    for (let i = 0; i < stmts.length; i += 50) {
      const res = await env.DB.batch(stmts.slice(i, i + 50));
      for (const [k, id] of conditional) if (k >= i && k < i + 50 && !res[k - i].meta?.changes) stale.push(id);
    }
    return json({ ok: true, tasks: stmts.length - stale.length, ...(conditional.length ? { stale } : {}) });
  }
  if (p === "/admin/confusable" && request.method === "POST") {
    const b = await body(request, 200000);
    const ids = Array.isArray(b.tasks) ? [...new Set(b.tasks)] : [];
    if (!["mark", "reopen", "hold", "release"].includes(b.action) || !ids.length || ids.length > 500 || ids.some((i) => typeof i !== "string" || !i || i.length > 300)) {
      throw new HttpError(400, 'body wants {"action": "mark", "reopen", "hold" or "release", "tasks": [1 to 500 task ids], "reason": optional "confusable_display" or "merged_line" for mark, a required slug for hold}');
    }
    if (b.action === "hold") {
      if (typeof b.reason !== "string" || !HOLD_REASON.test(b.reason)) throw new HttpError(400, "hold wants a reason: lower-case letters, digits and hyphens, at most 40 characters");
      return json(await confusable(env, "hold", ids, b.reason));
    }
    const reason = b.reason === undefined ? "confusable_display" : b.reason;
    if (!MARK_REASONS.includes(reason)) throw new HttpError(400, `reason is one of ${MARK_REASONS.join(", ")}`);
    return json(await confusable(env, b.action, ids, reason));
  }
  // The review page's calls (public/review.html; README.md, "Reviewing settled words").
  if (p === "/admin/gold/report" && request.method === "GET") return json({ languages: await goldReport(env) });
  if (p === "/admin/gold/sample" && request.method === "GET") {
    const limit = Number(url.searchParams.get("limit") || SAMPLE_MAX);
    if (!Number.isInteger(limit) || limit < 1 || limit > SAMPLE_MAX) throw new HttpError(400, `limit must be 1 to ${SAMPLE_MAX}`);
    const rows = await sampleGold(env, lang(url), url.searchParams.get("disputed") === "1", limit);
    // As on the word page, a blind word's `private` (which reading is which) is not sent: the reviewer judges the print.
    return json({ words: rows.map((r) => ({ id: r.id, lang: r.lang, outcome: r.outcome, ...shownBody(r.body), seen: r.seen })) });
  }
  if (p === "/admin/gold" && request.method === "POST") {
    const mark = cleanMark(await body(request, 20000));
    if (!mark) throw new HttpError(400, `body wants {"task", "outcome" and "seen": as the sample gave them, "choice": the correct answer, or null if unclear, "reviewer": 1 to ${REVIEWER_MAX} characters}`);
    if (!(await markGold(env, mark))) throw new HttpError(409, "this word has changed since the sample was loaded");
    return json({ ok: true });
  }
  if (p === "/admin/dump" && request.method === "GET") {
    // Everything in D1 as JSON lines, one {"table", "row"} per line, for the nightly backup
    // (backup/README.md). The reads run as one batch, which D1 runs as one transaction,
    // so tasks' counts and the answers come from the same moment and no row is read twice.
    const tables = [["languages", "code"], ["tasks", "id"], ["answers", "task_id, contributor"], ["answers_excluded", "task_id, contributor"], ["suggestions", "task_id, contributor"], ["notes", "task_id, contributor"], ["box_answers", "task_id, contributor"], ["gold", "task_id"]];
    await env.DB.prepare(BOX_TABLE_SQL).run();
    await env.DB.prepare(NOTES_TABLE_SQL).run(); // the notes table may not exist yet (see NOTES_TABLE_SQL)
    await env.DB.prepare(GOLD_TABLE_SQL).run();
    const results = await env.DB.batch(tables.map(([table, order]) => env.DB.prepare(`SELECT * FROM ${table} ORDER BY ${order}`)));
    const out = [];
    tables.forEach(([table], k) => { for (const row of results[k].results) out.push(JSON.stringify({ table, row })); });
    return new Response(out.join("\n") + "\n", { headers: { "content-type": "application/x-ndjson; charset=utf-8", "cache-control": "no-store" } });
  }
  if (p === "/admin/answers" && request.method === "POST") {
    // JSON lines: {task, contributor ("seed:<name>"), choice, at}. Imported answers count like any other.
    const text = await request.text();
    let k = 0, skipped = 0;
    for (const line of text.split("\n")) {
      if (!line.trim()) continue;
      const a = JSON.parse(line);
      if (typeof a.contributor !== "string" || !a.contributor.startsWith("seed:") || !CHOICES.has(a.choice)) throw new HttpError(400, "seed answers only");
      const at = Number(a.at) || Date.parse(a.at) || 0;
      // An answer set aside for a marked task stays set aside when its file is loaded again (same contributor and time).
      const old = await env.DB.prepare("SELECT 1 AS x FROM answers_excluded WHERE task_id = ? AND contributor = ? AND (at = ? OR ? = 0)").bind(a.task, a.contributor, at, at).first();
      if (old) { skipped++; continue; }
      const box = await env.DB.prepare("SELECT 1 AS x FROM tasks WHERE id = ? AND json_extract(body, '$.kind') = 'boxes'").bind(a.task).first();
      if (box) throw new HttpError(400, "a word box task takes no seed answers");
      await record(env, a.task, a.contributor, a.choice, at || Date.now());
      k++;
    }
    return json({ ok: true, answers: k, skipped });
  }
  throw new HttpError(404, "not found");
}
