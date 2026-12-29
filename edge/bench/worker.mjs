// The open reading test (README.md). People bring their own model; this Worker never sees a provider's key.
import { compare, piled, place, share, wordAt } from "./score.mjs";

export const INSTRUCTION =
  "Transcribe exactly the printed text in the image. Keep the original spelling, punctuation, line breaks and hyphenation. " +
  "Do not correct or modernise anything, and do not add anything that is not printed. If a word is unreadable, write [?] for it. " +
  "Output only the transcription.";
// For models that can say where the text is. Asking changes how a model reads, so runs with boxes count as another model.
export const BOX_INSTRUCTION = INSTRUCTION.replace("Output only the transcription.",
  "Give one entry for each printed line, from top to bottom, with a box drawn closely round that line. Output only a JSON array of " +
  '{"text": "...", "box": [left, top, right, bottom]}, where the numbers run from 0 to 1000 across the width and down the height of the image.');
export const RANK_PAGES = 300;    // pages with a settled answer before a model gets a place
const SHOW_PAGES = 100;   // a share of fewer pages than this is not shown, only how many there are
export const RANK_ACCOUNTS = 3;   // people who ran it
export const RANK_REPEAT = 0.95;  // how closely their runs must agree
const TEXT_MAX = 8000, BOXES_MAX = 1000;
// Anyone can sign in with GitHub, so until an admin approves the account it can send only this much.
const TRIAL_MODELS = 3, TRIAL_BOXES = 65536, trialReadings = (env) => Number(env.TRIAL_READINGS) || 3000;
// Pictures at a time for such an account. One batch per model may be out when the allowance runs out, and those readings are still taken.
const trialBatch = (env) => Number(env.TRIAL_BATCH) || 20;
const GITHUB_DAYS = 30;   // how old a GitHub account must be
const COMPARED = 10;      // a contributor's reading is compared with about this many others
const RUNS = 4;           // however many readers of ours there are, it is compared with this many other people's runs
const PAIR_WORK = 1e8;    // comparisons are saved each time the lengths compared multiply up to this; two full texts make 64 million
const BOX_WORK = 10;      // what pairing two boxes counts for, against two letters
const PAIR_LOOK = 2000;   // readings one /admin/pairs request looks through
const enc = new TextEncoder();

export class HttpError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}
const json = (body, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { "content-type": "application/json; charset=utf-8", "cache-control": "no-store" },
});
const hex = (bytes) => Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
const random = (n) => hex(crypto.getRandomValues(new Uint8Array(n)));
export const sha256 = async (s) => hex(new Uint8Array(await crypto.subtle.digest("SHA-256", enc.encode(s))));

export default {
  async fetch(request, env) {
    const url = new URL(request.url), path = url.pathname;
    try {
      if (path.startsWith("/api/")) return await api(request, env, url);
      if (path.startsWith("/img/")) return await image(request, env, path.slice(5));
      if (path.startsWith("/admin/")) return await admin(request, env, path);
      return env.ASSETS.fetch(request);
    } catch (e) {
      if (e instanceof HttpError) return json({ error: e.message }, e.status);
      console.error("unhandled", e?.stack ?? String(e));
      return json({ error: "internal error" }, 500);
    }
  },
};

async function readText(request, max) {
  if (Number(request.headers.get("content-length")) > max) throw new HttpError(413, "body too large");
  const chunks = [];
  let size = 0;
  if (request.body) for await (const c of request.body) {
    if ((size += c.byteLength) > max) throw new HttpError(413, "body too large");
    chunks.push(c);
  }
  return new TextDecoder().decode(await new Blob(chunks).arrayBuffer());
}
async function readJson(request, max = 65536) {
  let v;
  try { v = JSON.parse(await readText(request, max)); } catch (e) {
    if (e instanceof HttpError) throw e;
    throw new HttpError(400, "body must be JSON");
  }
  if (!v || typeof v !== "object" || Array.isArray(v)) throw new HttpError(400, "body must be a JSON object");
  return v;
}
function str(v, name, max, min = 1) {
  if (typeof v !== "string") throw new HttpError(400, `${name} must be text`);
  const s = v.trim();
  if (s.length < min || s.length > max || /[\u0000-\u0008\u000b\u000c\u000e-\u001f]/.test(s)) throw new HttpError(400, `${name} must be ${min} to ${max} characters`);
  return s;
}
const count = (v) => (Number.isSafeInteger(v) && v >= 0 ? v : null);
const bearer = (request) => {
  const a = request.headers.get("authorization") ?? "";
  return a.startsWith("Bearer ") && a.length < 200 ? a.slice(7) : "";
};

async function accountOf(request, env, limited = false) {
  const token = bearer(request);
  const row = token && await env.DB.prepare("SELECT id, name, approved FROM accounts WHERE token_hash = ?1 AND disabled = 0").bind(await sha256(token)).first();
  if (!row) throw new HttpError(401, "sign in first");
  if (limited && env.SEND_LIMIT && !(await env.SEND_LIMIT.limit({ key: row.id })).success) throw new HttpError(429, "too fast, wait a few seconds");
  return row;
}

const sorted = (v) => (Array.isArray(v) ? v.map(sorted) : v && typeof v === "object" ? Object.fromEntries(Object.keys(v).sort().map((k) => [k, sorted(v[k])])) : v);
// A provider's key must not end up in the settings, which everyone can see: neither under a telling name nor as a value that looks like one.
const KEY_NAME = /apikey|(?:access|auth|api|bearer|session|refresh|security)token|authorization|secret|passw(?:or)?d|passphrase|credential|signature|cookie|(?<!^promptcache)key(?:id)?$|^(?:token|auth|bearer|pwd|pat|sas)$/;
const KEY_VALUE = /\b(?:sk|pk|rk)[-_][\w-]{16,}|\bgh[a-z]_\w{20,}|\bgithub_pat_\w{20,}|\bhf_\w{20,}|\bAKIA[A-Z0-9]{12,}|\bAIza[\w-]{30,}|\b(?:bearer|basic)\s+[\w.~+/=-]{8,}|\beyJ[\w-]{10,}\.[\w-]{10,}/i;
// Many providers' keys are plain hex or a UUID. So are the digests that pin a model, which belong in the settings under a name that says so.
const OPAQUE = /^\s*(?:[0-9a-f]{32,}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})\s*$/i;
const DIGEST_NAME = /revision|commit|sha|hash|digest|checksum|version|fingerprint/;
function holdsKey(v) {
  if (typeof v === "string") return KEY_VALUE.test(v);
  return !!v && typeof v === "object" && Object.entries(v).some(([k, x]) => {
    const name = Array.isArray(v) ? "" : k.toLowerCase().replace(/[^a-z0-9]/g, "");
    return KEY_NAME.test(name) || KEY_VALUE.test(k) || (typeof x === "string" && OPAQUE.test(x) && !DIGEST_NAME.test(name)) || holdsKey(x);
  });
}
export async function modelRow({ name, provider, settings = {} }) {
  const n = str(name, "name", 120), p = str(provider, "provider", 60);
  if (!settings || typeof settings !== "object" || Array.isArray(settings)) throw new HttpError(400, "settings must be a JSON object");
  const s = JSON.stringify(sorted(settings));
  if (s.length > 2000) throw new HttpError(400, "settings are too long");
  if (holdsKey(settings) || holdsKey([n, p]) || /api[_-]?key|authorization|secret|password/i.test(s)) throw new HttpError(400, "the name and settings must not hold a key or password");
  return { id: "m_" + (await sha256(JSON.stringify([n.toLowerCase(), p.toLowerCase(), s]))).slice(0, 20), name: n, provider: p, settings: s };
}

// Checks the boxes sent with a reading. Coordinates are fractions of the picture; anything past its edge is cut back to it.
export function boxesOf(v) {
  if (v === undefined || v === null) return null;
  const bad = (why) => { throw new HttpError(400, "boxes: " + why); };
  if (typeof v !== "object" || !["line", "word"].includes(v.unit) || !["native", "aligned"].includes(v.source) || !Array.isArray(v.items)) bad("send unit, source and items");
  if (v.items.length > BOXES_MAX) bad(`at most ${BOXES_MAX}`);
  const items = v.items.map((b, i) => {
    if (!Array.isArray(b) || typeof b[0] !== "string" || b[0].length > TEXT_MAX || !b.slice(1, 5).every(Number.isFinite) || b.length < 5) bad("each is [text, left, top, right, bottom, line]");
    if (v.unit === "word" && !Number.isSafeInteger(b[5])) bad("a word needs its line number");
    const [x0, y0, x1, y1] = b.slice(1, 5).map((n) => Math.round(Math.min(1, Math.max(0, n)) * 1e5) / 1e5);
    return x1 > x0 && y1 > y0 ? [b[0].replace(/[\u0000-\u001f]/g, " "), x0, y0, x1, y1, v.unit === "word" ? b[5] : i] : bad("right must be past left and bottom past top");
  });
  // Boxes piled on each other pair up in too many ways to work through.
  if (piled(items) > 5 * items.length) throw new HttpError(422, "boxes: too many lie on top of each other");
  return { unit: v.unit, source: v.source, items };
}

const boxText = (boxes) => (boxes?.items ?? []).map((x) => x[0]).join("\n");

// What must never be stored: an e-mail address, or the tool's own instructions in place of the page.
const plain = (s) => s.toLowerCase().replace(/\s+/g, " ");
const OURS = [INSTRUCTION, BOX_INSTRUCTION].flatMap((s) => plain(s).split(/(?<=\.) /)).filter((s) => s.length >= 40);
// Market reports quote prices as 18@20c.doz. or 1.10@1.15.per bu.: figures on both sides, then a unit that ends there and isn't part of a longer address.
const PRICE = /[\d.,¼-¾⅐-⅞-]+@\d+(?:\.\d+)?[¼-¾⅐-⅞]?(?:c|cts?|cp|s|d)?\.(?:per|for|doz(?:en)?|lbs?|bu(?:sh|š)?|bbls?|cwt|tons?|yds?|pfund|dle)(?![\p{L}\p{N}]|[.-][\p{L}\p{N}])/iuy;
const HOST = String.raw`@[\p{L}\p{N}-]{1,63}(?:\.[\p{L}\p{N}-]{1,63}){0,8}\.\p{L}{2}`;
const EMAIL = new RegExp(String.raw`[\p{L}\p{N}._%+-]{1,64}` + HOST, "gu"), QUOTED = new RegExp(String.raw`["“”][^"“”\n]{1,64}["“”]` + HOST, "u");
const isPrice = (text, at) => { PRICE.lastIndex = at; return PRICE.test(text); };
export function unfit(text) {
  if (QUOTED.test(text) || [...text.matchAll(EMAIL)].some((m) => !isPrice(text, m.index))) return "the text holds an e-mail address";
  if (/<\/?(?:system|function_calls|tool_use|antml|invoke)|system-reminder|<\|im_(?:start|end)\|>/i.test(text) || OURS.some((s) => plain(text).includes(s)))
    return "the text holds instructions given to the model";
  return null;
}

async function api(request, env, url) {
  const route = `${request.method} ${url.pathname.slice(5)}`;
  if (route === "POST signin") return signin(request, env);
  if (route === "GET signin") return json({ github: githubOn(env) });
  if (route === "GET github") return githubStart(request, env, url);
  if (route === "GET github/callback") return githubBack(request, env, url);
  if (route === "POST github/token") return githubToken(request);
  const me = await accountOf(request, env, route === "POST readings");
  switch (route) {
    case "GET me": {
      const { results } = await env.DB.prepare(`SELECT m.id, m.name, m.provider, m.settings,
        (SELECT COUNT(*) FROM readings r WHERE r.model = m.id AND r.account = ?1) AS done
        FROM members b JOIN models m ON m.id = b.model WHERE b.account = ?1 ORDER BY b.terms_at DESC`).bind(me.id).all();
      return json({ name: me.name, approved: !!me.approved, trial: { models: TRIAL_MODELS, readings: trialReadings(env), sent: await sentBy(env, me.id) }, models: results, langs: await langs(env) });
    }
    case "POST token": {
      const token = random(32);
      await env.DB.prepare("UPDATE accounts SET token_hash = ?1 WHERE id = ?2").bind(await sha256(token), me.id).run();
      return json({ token });
    }
    case "POST models": {
      const b = await readJson(request);
      if (b.terms !== true) throw new HttpError(400, "confirm that your account's terms let you share the model's output");
      const m = await modelRow(b), now = Date.now();
      // The limit is part of the statements, so requests at the same time can't pass it together.
      const room = `EXISTS (SELECT 1 FROM accounts WHERE id = ?2 AND approved = 1) OR (SELECT COUNT(*) FROM members WHERE account = ?2) < ${TRIAL_MODELS}`;
      await env.DB.batch([
        env.DB.prepare(`INSERT INTO models (id, name, provider, settings, created) SELECT ?1, ?3, ?4, ?5, ?6 WHERE ${room} ON CONFLICT DO NOTHING`).bind(m.id, me.id, m.name, m.provider, m.settings, now),
        env.DB.prepare(`INSERT INTO members (model, account, terms_at) SELECT ?1, ?2, ?3 WHERE EXISTS (SELECT 1 FROM models WHERE id = ?1 AND own = 0) AND (${room}) ON CONFLICT DO NOTHING`).bind(m.id, me.id, now),
      ]);
      if ((await env.DB.prepare("SELECT own FROM models WHERE id = ?1").bind(m.id).first())?.own) throw new HttpError(409, "this project already runs that model; change the name or settings");
      if (!await env.DB.prepare("SELECT 1 FROM members WHERE model = ?1 AND account = ?2").bind(m.id, me.id).first()) throw new HttpError(403, `an account that isn't confirmed yet can run ${TRIAL_MODELS} models`);
      return json({ model: m.id });
    }
    case "GET batch": {
      const model = await memberOf(env, url.searchParams.get("model"), me.id);
      // Never more than we'd take, so nobody pays for a reading we'd refuse.
      const left = me.approved ? Infinity : trialReadings(env) - await sentBy(env, me.id);
      if (left <= 0) throw spent(env);
      const size = Math.min(me.approved ? 50 : trialBatch(env), left, Math.max(1, Math.floor(Number(url.searchParams.get("size"))) || 10));
      const lang = url.searchParams.get("lang") || null;
      const { results } = await env.DB.prepare(`SELECT id AS task, image, width, height FROM tasks t WHERE (?3 IS NULL OR lang = ?3)
        AND NOT EXISTS (SELECT 1 FROM readings r WHERE r.task = t.id AND r.model = ?1 AND r.account = ?2) ORDER BY ord LIMIT ?4`).bind(model, me.id, lang, size).all();
      return json({ instruction: INSTRUCTION, box_instruction: BOX_INSTRUCTION, items: results.map((r) => ({ ...r, image: "/img/" + r.image })) });
    }
    case "POST readings": return send(request, env, me);
    case "GET results": {
      // An unconfirmed run is listed once it has enough pages to show a share. Before that, only the one person whose readings are all of it sees it.
      const r = await recent(env, url.searchParams.get("lang") || null);
      return json({ ...r, rows: r.rows.filter((m) => !m.unconfirmed || m.pages >= SHOW_PAGES || (m.accounts === 1 && m.only === me.id)).map(({ only, ...m }) => m) });
    }
    default: throw new HttpError(404, "no such page");
  }
}

const SENT = (n) => `(SELECT COUNT(*) FROM readings WHERE account = ?${n} AND model IN (SELECT model FROM members WHERE account = ?${n}))`;
const sentBy = async (env, id) => (await env.DB.prepare(`SELECT ${SENT(1)} AS n`).bind(id).first()).n;
const spent = (env) => new HttpError(403, `an account that isn't confirmed yet can send ${trialReadings(env)} readings`);
const slow = async (request, env) => env.SIGNIN_LIMIT && !(await env.SIGNIN_LIMIT.limit({ key: request.headers.get("cf-connecting-ip") ?? "local" })).success;

// Signing in with GitHub. It asks for no permissions, so GitHub gives only the public profile; its token is used once and dropped.
const githubOn = (env) => !!(env.GITHUB_CLIENT_ID && env.GITHUB_CLIENT_SECRET);
const cookie = (name, value, age) => `__Host-${name}=${value}; Path=/; Max-Age=${age}; Secure; HttpOnly; SameSite=Lax`;
const cookieOf = (request, name) => (request.headers.get("cookie") ?? "").split(/;\s*/).find((c) => c.startsWith(`__Host-${name}=`))?.slice(name.length + 8) ?? "";
function away(to, ...cookies) {
  const h = new Headers({ location: to, "cache-control": "no-store" });
  for (const c of cookies) h.append("set-cookie", c);
  return new Response(null, { status: 302, headers: h });
}
const challenge = async (s) => btoa(String.fromCharCode(...new Uint8Array(await crypto.subtle.digest("SHA-256", enc.encode(s))))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=/g, "");

async function githubStart(request, env, url) {
  if (!githubOn(env)) throw new HttpError(404, "no such page");
  // Signing in replaces the account's token, so another site's link only leads to our front page.
  if (request.headers.get("sec-fetch-site") === "cross-site") return away("/");
  const state = random(32), verifier = random(32);
  const to = new URL("/login/oauth/authorize", env.GITHUB_WEB ?? "https://github.com");
  to.search = new URLSearchParams({ client_id: env.GITHUB_CLIENT_ID, redirect_uri: url.origin + "/api/github/callback", state, code_challenge: await challenge(verifier), code_challenge_method: "S256" });
  return away(to.href, cookie("github", `${state}.${verifier}`, 600));
}

async function githubBack(request, env, url) {
  if (!githubOn(env)) throw new HttpError(404, "no such page");
  const done = (why, ...more) => away(`/?github=${why}`, cookie("github", "", 0), ...more);
  const [state, verifier] = cookieOf(request, "github").split("."), code = url.searchParams.get("code");
  if (!state || !verifier || url.searchParams.get("state") !== state) return done("failed");
  if (!code) return done(url.searchParams.get("error") === "access_denied" ? "cancelled" : "failed");
  if (await slow(request, env)) return done("slow");
  let user;
  try {
    const got = await (await fetch(new URL("/login/oauth/access_token", env.GITHUB_WEB ?? "https://github.com"), {
      method: "POST", headers: { accept: "application/json", "content-type": "application/json", "user-agent": "usnm-bench" }, signal: AbortSignal.timeout(10000),
      body: JSON.stringify({ client_id: env.GITHUB_CLIENT_ID, client_secret: env.GITHUB_CLIENT_SECRET, code, redirect_uri: url.origin + "/api/github/callback", code_verifier: verifier }),
    })).json();
    if (typeof got.access_token !== "string") throw new Error(`no token: ${/^[a-z_]{1,60}$/.test(got.error) ? got.error : "unknown"}`);
    const r = await fetch(new URL("/user", env.GITHUB_API ?? "https://api.github.com"), {
      headers: { authorization: "Bearer " + got.access_token, accept: "application/vnd.github+json", "user-agent": "usnm-bench" }, signal: AbortSignal.timeout(10000),
    });
    if (!r.ok) throw new Error(`user: ${r.status}`);
    user = await r.json();
    if (!Number.isSafeInteger(user.id) || !/^[\w-]{1,60}$/.test(user.login) || !Date.parse(user.created_at)) throw new Error("user: unexpected answer");
  } catch (e) {
    console.error("github sign-in", e.message);
    return done("failed");
  }
  const now = Date.now(), token = random(32);
  // One statement, so two first sign-ins at once can't make two accounts. A stopped account matches nothing. The age counts only for a new one.
  const old = now - Date.parse(user.created_at) >= GITHUB_DAYS * 864e5;
  if (!old && !await env.DB.prepare("SELECT 1 FROM accounts WHERE github = ?1").bind(user.id).first()) return done("new");
  const row = await env.DB.prepare(`INSERT INTO accounts (id, name, token_hash, created, github, approved) VALUES (?1, ?2, ?3, ?4, ?5, 0)
    ON CONFLICT (github) DO UPDATE SET token_hash = excluded.token_hash, name = excluded.name WHERE disabled = 0 RETURNING id`).bind("a_" + random(8), user.login, await sha256(token), now, user.id).first();
  // The token waits a minute in a cookie the page's script can't read, so it is never part of an address.
  return row ? done("ok", cookie("token", token, 60)) : done("stopped");
}

function githubToken(request) {
  const token = cookieOf(request, "token");
  if (!/^[a-f0-9]{64}$/.test(token)) throw new HttpError(401, "sign in again");
  const r = json({ token });
  r.headers.append("set-cookie", cookie("token", "", 0));
  return r;
}

async function signin(request, env) {
  if (await slow(request, env)) throw new HttpError(429, "too many tries, wait a minute");
  const b = await readJson(request);
  const code = await sha256(str(b.invite, "invite code", 100)), name = str(b.name, "name", 60), now = Date.now();
  const token = random(32), hash = await sha256(token);
  // One transaction: two tries at once can't both use the code, and a failure leaves it unspent.
  const [, , spent] = await env.DB.batch([
    env.DB.prepare("INSERT INTO accounts (id, name, token_hash, created) SELECT ?2, ?3, ?4, ?5 FROM invites WHERE code_hash = ?1 AND used IS NULL AND account IS NULL").bind(code, "a_" + random(8), name, hash, now),
    env.DB.prepare("UPDATE accounts SET token_hash = ?2 WHERE id = (SELECT account FROM invites WHERE code_hash = ?1 AND used IS NULL)").bind(code, hash),
    env.DB.prepare("UPDATE invites SET used = ?2 WHERE code_hash = ?1 AND used IS NULL RETURNING code_hash").bind(code, now),
  ]);
  if (!spent.results.length) throw new HttpError(403, "that invite code isn't valid or was already used");
  return json({ token });
}

async function memberOf(env, model, account) {
  if (typeof model !== "string" || !await env.DB.prepare("SELECT 1 FROM members b JOIN models m ON m.id = b.model WHERE b.model = ?1 AND b.account = ?2 AND m.own = 0").bind(model, account).first())
    throw new HttpError(404, "name this model first");
  return model;
}
const langs = async (env) => (await env.DB.prepare("SELECT lang, COUNT(*) AS tasks, COUNT(DISTINCT page) AS pages FROM tasks GROUP BY lang ORDER BY tasks DESC").all()).results;

async function send(request, env, me) {
  const b = await readJson(request, 262144);
  const model = await memberOf(env, b.model, me.id);
  if (typeof b.text !== "string" || b.text.length > TEXT_MAX) throw new HttpError(400, `text must be at most ${TEXT_MAX} characters`);
  const status = b.status ?? "ok";
  if (!["ok", "cut_off", "refused"].includes(status)) throw new HttpError(400, "status must be ok, cut_off or refused");
  const text = b.text.replace(/[\u0000-\u0008\u000b\u000c\u000e-\u001f]/g, "");
  const boxes = boxesOf(b.boxes);
  if (!me.approved && boxes && JSON.stringify(boxes).length > TRIAL_BOXES) throw new HttpError(422, "boxes: too much text in them for an account that isn't confirmed yet");
  const why = unfit(text) ?? unfit(boxText(boxes));
  if (why) throw new HttpError(422, why);
  const task = await env.DB.prepare("SELECT id, word, word_at FROM tasks WHERE id = ?1").bind(String(b.task)).first();
  if (!task) throw new HttpError(404, "no such task");
  // The first reading stays, so sending one again changes nothing and doesn't use up the allowance. It does finish the comparisons if
  // they were cut short.
  await save(env, task, { model, account: me.id, text, boxes, status, tokens_in: count(b.tokens_in), tokens_out: count(b.tokens_out) });
  while ((await pair(env, { task: task.id, model, account: me.id }, PAIR_WORK)).more);
  return json({ ok: true });   // no score, so nobody tunes to one picture
}

// Saves a reading. The first one of a task by an account and model stays. An account that isn't approved has an allowance; the check is
// part of the statement, so requests at the same time can't pass it together.
async function save(env, task, r) {
  const most = trialReadings(env) + trialBatch(env) * TRIAL_MODELS;
  const ok = task.word ? Number(wordAt(r.text, task.word, task.word_at)) : null;
  const [put, [there], [me]] = await env.DB.batch([
    env.DB.prepare(`INSERT INTO readings (task, model, account, text, status, word_ok, tokens_in, tokens_out, at, boxes)
      SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10 WHERE ?3 = 'own' OR EXISTS (SELECT 1 FROM accounts WHERE id = ?3 AND disabled = 0 AND (approved = 1 OR ${SENT(3)} < ?11))
      ON CONFLICT DO NOTHING`).bind(task.id, r.model, r.account, r.text, r.status, ok, r.tokens_in, r.tokens_out, Date.now(), r.boxes ? JSON.stringify(r.boxes) : null, most),
    env.DB.prepare("SELECT 1 FROM readings WHERE task = ?1 AND model = ?2 AND account = ?3").bind(task.id, r.model, r.account),
    env.DB.prepare("SELECT 1 FROM accounts WHERE id = ?1 AND disabled = 0").bind(r.account),
  ]).then((x) => x.map((y, i) => i ? y.results : y));
  if (put.meta.changes || there) return;
  throw me ? spent(env) : new HttpError(401, "sign in first");   // stopped a moment ago
}

// What a reading is compared with: every one of our readers and, if its account is approved, the earliest runs of the same model by
// other approved accounts, COMPARED in all but never fewer than RUNS of those. So what unconfirmed accounts send makes no work for anyone else.
const APPROVED = "(SELECT id FROM accounts WHERE approved = 1)";
const DUE_OURS = (r) => `(SELECT COUNT(*) FROM readings w WHERE w.task = ${r}.task AND w.account = 'own' AND NOT (${r}.account = 'own' AND w.model = ${r}.model))`;

// Adds comparisons a saved reading lacks and saves them. It starts no more of them once the work passes `most`, so there is always
// time to save, and the next call goes on from there. A reading is saved before this looks, so of two that arrive together the later
// one sees the other.
async function pair(env, { task, model, account }, most) {
  const [[mine], ours, runs] = (await env.DB.batch([
    env.DB.prepare("SELECT text, boxes FROM readings WHERE task = ?1 AND model = ?2 AND account = ?3").bind(task, model, account),
    env.DB.prepare(`SELECT o.model AS against, o.account, o.text, o.boxes FROM readings o WHERE o.task = ?1 AND o.account = 'own' AND NOT (?3 = 'own' AND o.model = ?2)
      AND NOT EXISTS (SELECT 1 FROM compared c WHERE c.task = ?1 AND c.model = ?2 AND c.account = ?3 AND c.against = o.model AND c.other = 'own')`).bind(task, model, account),
    env.DB.prepare(`SELECT 'self' AS against, o.account, o.text, o.boxes FROM (SELECT * FROM readings r WHERE r.task = ?1 AND r.model = ?2 AND r.account <> ?3
        AND ?3 IN ${APPROVED} AND r.account IN ${APPROVED} ORDER BY r.at, r.rowid LIMIT MAX(${RUNS}, ${COMPARED} - (SELECT COUNT(*) FROM readings WHERE task = ?1 AND account = 'own'))) o
      WHERE NOT EXISTS (SELECT 1 FROM compared c WHERE c.task = ?1 AND c.model = ?2 AND c.against = 'self' AND c.account = MIN(?3, o.account) AND c.other = MAX(?3, o.account))`).bind(task, model, account),
  ])).map((x) => x.results);
  const others = mine ? [...ours, ...runs] : [], boxes = mine?.boxes && JSON.parse(mine.boxes), sql = [];
  let work = 0;
  for (const o of others) {
    if (work > most) break;
    const theirs = boxes && o.boxes && JSON.parse(o.boxes), { d, m } = compare(mine.text, o.text), p = theirs ? place(boxes, theirs) : {};
    work += mine.text.length * o.text.length + (theirs ? BOX_WORK * boxes.items.length * theirs.items.length : 0);
    // Two runs of one model make one row, whichever came first.
    const [a, b] = o.against === "self" ? [account, o.account].sort() : [account, o.account];
    sql.push(env.DB.prepare(`INSERT INTO compared (task, model, account, against, other, d, m, lines, lines_of, words, words_same, words_of)
      SELECT ?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12 WHERE EXISTS (SELECT 1 FROM readings WHERE task = ?1 AND model = ?2 AND account = ?3)
      AND EXISTS (SELECT 1 FROM readings WHERE task = ?1 AND model = CASE ?4 WHEN 'self' THEN ?2 ELSE ?4 END AND account = ?5) ON CONFLICT DO NOTHING`)
      .bind(task, model, a, o.against, b, d, m, ...["lines", "lines_of", "words", "words_same", "words_of"].map((k) => p[k] ?? null)));
  }
  if (sql.length) await env.DB.batch(sql);
  return { work, added: sql.length, more: sql.length < others.length };
}

// Finds readings that lack comparisons they are due and adds them: after one of our readers is loaded, and after an account is approved
// or stopped. One request looks at PAIR_LOOK readings, works on `some` of them at most and stops early when the texts are long. `next`
// says where to go on, and is the same reading again if it isn't finished.
async function pairUp(env, after, some = 50) {
  const look = `(SELECT rowid AS row, task, model, account FROM readings WHERE rowid > ?1 ORDER BY rowid LIMIT ${PAIR_LOOK})`;
  const [due, [seen]] = (await env.DB.batch([
    env.DB.prepare(`SELECT r.* FROM ${look} r WHERE
      (SELECT COUNT(*) FROM compared c WHERE c.task = r.task AND c.model = r.model AND c.account = r.account AND c.against <> 'self') < ${DUE_OURS("r")}
      OR (r.account IN ${APPROVED} AND
        (SELECT COUNT(*) FROM compared c WHERE c.task = r.task AND c.model = r.model AND c.against = 'self' AND r.account IN (c.account, c.other)
          AND CASE c.account WHEN r.account THEN c.other ELSE c.account END IN ${APPROVED})
        < MIN(MAX(${RUNS}, ${COMPARED} - ${DUE_OURS("r")}), (SELECT COUNT(*) FROM readings w WHERE w.task = r.task AND w.model = r.model AND w.account <> r.account AND w.account IN ${APPROVED})))
      ORDER BY r.row LIMIT ?2`).bind(after, some),
    env.DB.prepare(`SELECT COUNT(*) AS n, MAX(row) AS last FROM ${look}`).bind(after),
  ])).map((x) => x.results);
  let added = 0, work = 0;
  for (const r of due) {
    const did = await pair(env, r, PAIR_WORK - work);
    added += did.added; work += did.work;
    if (did.more) return { added, next: r.row - 1 };
    if (work > PAIR_WORK) return { added, next: r.row };
  }
  return { added, next: due.length === some ? due.at(-1).row : seen.n < PAIR_LOOK ? null : seen.last };
}

// Working the figures out reads every row, so a copy is kept for RESULTS_SECONDS (0 or unset: none).
const kept = new Map();
async function recent(env, lang) {
  if (lang !== null && !kept.has(lang) && !await env.DB.prepare("SELECT 1 FROM tasks WHERE lang = ?1").bind(lang).first()) throw new HttpError(400, "there are no pictures in that language");
  const keep = 1000 * (Number(env.RESULTS_SECONDS) || 0), had = kept.get(lang);
  if (had && Date.now() - had.at < keep) return had.value;
  const value = await results(env, lang);
  if (keep) { if (kept.size > 60) kept.clear(); kept.set(lang, { at: Date.now(), value }); }
  return value;
}

// A share of too few pages leaves the server only as its page count. The others are rounded, so two runs that differ in one picture say
// little about that picture.
export const held = (f, least, digits = 3) => {
  if (!f || f.pages >= least) return f && { ...f, ...Object.fromEntries(["value", "low", "high"].filter((k) => f[k] != null).map((k) => [k, Number(f[k].toFixed(digits))])) };
  return { pages: f.pages };
};

// Readings from accounts that aren't approved are added up on their own, as if "~" were part of the model's id, and so is a repeat
// with such an account on either side. So they never touch an approved account's figures.
const MODEL = "r.model || CASE WHEN a.approved = 0 THEN '~' ELSE '' END";
const PAIR = "c.model || CASE WHEN a.approved = 0 OR o.approved = 0 THEN '~' ELSE '' END";
const PAIRS = "compared c JOIN tasks t ON t.id = c.task LEFT JOIN accounts a ON a.id = c.account LEFT JOIN accounts o ON o.id = c.other";

export async function results(env, lang) {
  const least = Number(env.SHOW_PAGES) || SHOW_PAGES;
  // Runs of one picture are averaged first, so a picture counts once however many people ran it. Pictures are then added up by page.
  // Two empty readings say nothing about agreement, so they count as no page (m is 0).
  const sums = "COUNT(*) AS pages, SUM(d) AS d, SUM(m) AS m, SUM(d*d) AS dd, SUM(d*m) AS dm, SUM(m*m) AS mm";
  const pairs = (d, m, where = "c.m > 0") => env.DB.prepare(`SELECT model, against, ${sums} FROM
    (SELECT model, against, page, SUM(d) AS d, SUM(m) AS m FROM
      (SELECT ${PAIR} AS model, c.against, t.page, AVG(${d}) AS d, AVG(${m}) AS m FROM ${PAIRS}
       WHERE ${where} AND (?1 IS NULL OR t.lang = ?1) GROUP BY 1, c.against, c.task)
     GROUP BY model, against, page) GROUP BY model, against`).bind(lang);
  const spot = (hit, of) => pairs(`c.${of} - c.${hit}`, `c.${of}`, `c.${of} > 0`);   // boxes without a partner over all boxes
  const run = (who) => `SELECT ${PAIR} AS model, c.${who} AS who, c.task, t.page, c.d, c.m FROM ${PAIRS} WHERE c.against = 'self' AND c.m > 0 AND (?1 IS NULL OR t.lang = ?1)`;
  const [models, agree, words, inLines, inWords, sameWords, runs] = (await env.DB.batch([
    env.DB.prepare(`SELECT ${MODEL} AS id, m.name, m.provider, m.settings, m.own, COUNT(DISTINCT r.task) AS tasks, COUNT(DISTINCT t.page) AS pages,
      COUNT(DISTINCT r.account) AS accounts, MIN(r.account) AS only, SUM(r.status = 'refused') AS refused, SUM(r.status = 'cut_off') AS cut_off,
      SUM(r.boxes IS NOT NULL) AS placed, SUM(COALESCE(json_extract(r.boxes, '$.source') = 'aligned', 0)) AS aligned
      FROM readings r JOIN models m ON m.id = r.model JOIN tasks t ON t.id = r.task LEFT JOIN accounts a ON a.id = r.account WHERE ?1 IS NULL OR t.lang = ?1 GROUP BY 1`).bind(lang),
    pairs("c.d", "c.m"),
    env.DB.prepare(`SELECT model, ${sums} FROM (SELECT model, page, SUM(d) AS d, COUNT(*) AS m FROM
      (SELECT ${MODEL} AS model, t.page, AVG(1 - r.word_ok) AS d FROM readings r JOIN tasks t ON t.id = r.task LEFT JOIN accounts a ON a.id = r.account
       WHERE r.word_ok IS NOT NULL AND (?1 IS NULL OR t.lang = ?1) GROUP BY 1, r.task)
      GROUP BY model, page) GROUP BY model`).bind(lang),
    spot("lines", "lines_of"), spot("words", "words_of"), spot("words_same", "words_of"),
    env.DB.prepare(`SELECT model, who, COUNT(DISTINCT page) AS pages, SUM(d) AS d, SUM(m) AS m FROM
      (SELECT model, who, page, AVG(d) AS d, AVG(m) AS m FROM (${run("account")} UNION ALL ${run("other")}) GROUP BY model, who, task) GROUP BY model, who`).bind(lang),
  ])).map((x) => x.results);
  const own = models.filter((m) => m.own).sort((a, b) => a.name.localeCompare(b.name));
  const rows = models.map((m) => {
    const raw = (against, from = agree) => { const s = from.find((a) => a.model === m.id && a.against === against), f = s && share(s); return f ? { ...f, pages: s.pages } : null; };
    const of = (...x) => held(raw(...x), least);
    const w = words.find((x) => x.model === m.id), repeat = raw("self");
    // The settled words come from places where Tesseract and the Library of Congress text differ and one of them is right, which
    // favours Tesseract, so it gets no word score.
    const word = w && !/tesseract/i.test(m.name) ? { ...share(w), pages: w.pages, words: w.m } : null;
    const unconfirmed = m.id.endsWith("~");
    return { ...m, own: !!m.own, unconfirmed, agreement: Object.fromEntries(own.filter((o) => o.id !== m.id).map((o) => [o.id, of(o.id)])), repeat: held(repeat, least), word: held(word, least, 2),
      position: Object.fromEntries(own.filter((o) => o.id !== m.id).map((o) => [o.id, { lines: of(o.id, inLines), words: of(o.id, inWords), same: of(o.id, sameWords) }])),
      ranked: !m.own && !unconfirmed && ranks(word, repeat, runs.filter((x) => x.model === m.id)) };
  });
  rows.sort((a, b) => b.ranked - a.ranked || (a.ranked ? b.word.value - a.word.value : a.own - b.own || a.unconfirmed - b.unconfirmed || a.name.localeCompare(b.name)));
  return { show_pages: least, rank_pages: RANK_PAGES, rank_accounts: RANK_ACCOUNTS, readers: own.map(({ id, name, placed }) => ({ id, name, placed: placed > 0 })), rows };
}

// A place needs enough settled words, and enough people whose own runs each agree with the others' on enough pages.
export const ranks = (word, repeat, runs) => word?.pages >= RANK_PAGES && repeat?.value >= RANK_REPEAT
  && runs.filter((x) => x.pages >= SHOW_PAGES && 1 - x.d / x.m >= RANK_REPEAT).length >= RANK_ACCOUNTS;

async function image(request, env, key) {
  await accountOf(request, env);
  if (!/^[a-f0-9]{32}\.jpg$/.test(key)) throw new HttpError(404, "no such picture");
  const o = await env.IMAGES.get(key);
  if (!o) throw new HttpError(404, "no such picture");
  return new Response(o.body, { headers: { "content-type": "image/jpeg", "cache-control": "private, max-age=86400", "x-content-type-options": "nosniff" } });
}

async function admin(request, env, path) {
  const given = bearer(request);
  if (!given || !env.ADMIN_TOKEN || await sha256(given) !== await sha256(env.ADMIN_TOKEN)) throw new HttpError(401, "admin only");
  const route = `${request.method} ${path.slice(7)}`;
  if (route === "POST invites") {
    const b = await readJson(request), code = random(12);
    if (b.account && !await env.DB.prepare("SELECT 1 FROM accounts WHERE id = ?1").bind(b.account).first()) throw new HttpError(404, "no such account");
    await env.DB.prepare("INSERT INTO invites (code_hash, account, created) VALUES (?1, ?2, ?3)").bind(await sha256(code), b.account ?? null, Date.now()).run();
    return json({ invite: code });
  }
  if (route === "POST accounts") {
    return json({ accounts: (await env.DB.prepare("SELECT a.id, a.name, a.created, a.disabled, a.github, a.approved, (SELECT COUNT(*) FROM readings r WHERE r.account = a.id) AS readings FROM accounts a ORDER BY a.created").all()).results });
  }
  if (route === "POST approve") {
    const id = str((await readJson(request)).account, "account", 40);
    if (!await env.DB.prepare("UPDATE accounts SET approved = 1 WHERE id = ?1 AND disabled = 0 RETURNING id").bind(id).first()) throw new HttpError(404, "no such account, or it is stopped");
    return json({ ok: true });
  }
  if (route === "POST disable") {   // stops the account and takes its readings out of every figure
    const id = str((await readJson(request)).account, "account", 40);
    if (!await env.DB.prepare("SELECT 1 FROM accounts WHERE id = ?1").bind(id).first()) throw new HttpError(404, "no such account");   // 'own' marks this project's readings
    await env.DB.batch(["UPDATE accounts SET disabled = 1 WHERE id = ?1", "DELETE FROM compared WHERE account = ?1 OR other = ?1", "DELETE FROM readings WHERE account = ?1"].map((q) => env.DB.prepare(q).bind(id)));
    return json({ ok: true });
  }
  if (route === "POST pairs") {   // after readings, approve and disable, until next is null
    const after = count((await readJson(request)).after ?? 0);
    if (after === null) throw new HttpError(400, "after must be a whole number");
    return json(await pairUp(env, after));
  }
  if (route.startsWith("POST image/")) {
    const key = route.slice(11);
    if (!/^[a-f0-9]{32}\.jpg$/.test(key)) throw new HttpError(400, "a picture's name is 32 hex digits and .jpg");
    await env.IMAGES.put(key, await request.arrayBuffer(), { httpMetadata: { contentType: "image/jpeg" } });
    return json({ ok: true });
  }
  const lines = async () => (await readText(request, 8 << 20)).split("\n").filter(Boolean).map((l) => JSON.parse(l));
  if (route === "POST tasks") {
    const rows = await lines();
    const q = env.DB.prepare("INSERT INTO tasks (id, ord, lang, year, page, image, width, height, word, word_at) VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10) ON CONFLICT (id) DO NOTHING");
    for (let i = 0; i < rows.length; i += 100) await env.DB.batch(rows.slice(i, i + 100).map((t) => q.bind(t.id, t.ord, t.lang, t.year ?? null, t.page, t.image, t.width, t.height, t.word ?? null, t.word_at ?? null)));
    return json({ rows: rows.length });
  }
  if (route === "POST readings") {   // this project's own readers: {reader: {name, provider, settings}, task, text, boxes}. Only saves; pairs compares them
    const rows = await lines(), seen = new Map();
    let skipped = 0;
    for (const r of rows) {
      const key = JSON.stringify(r.reader);
      if (!seen.has(key)) {
        const m = await modelRow(r.reader);
        await env.DB.prepare("INSERT INTO models (id, name, provider, settings, own, created) VALUES (?1, ?2, ?3, ?4, 1, ?5) ON CONFLICT (id) DO NOTHING").bind(m.id, m.name, m.provider, m.settings, Date.now()).run();
        if (!(await env.DB.prepare("SELECT own FROM models WHERE id = ?1").bind(m.id).first()).own) throw new HttpError(409, `a contributor already runs ${m.name} with these settings`);
        seen.set(key, m.id);
      }
      const task = typeof r.task === "string" && await env.DB.prepare("SELECT id, word, word_at FROM tasks WHERE id = ?1").bind(r.task).first();
      let boxes;
      try { boxes = boxesOf(r.boxes); } catch { skipped++; continue; }   // one bad row doesn't stop the rest
      if (!task || typeof r.text !== "string" || r.text.length > TEXT_MAX || unfit(r.text) || unfit(boxText(boxes))) { skipped++; continue; }
      await save(env, task, { model: seen.get(key), account: "own", text: r.text, boxes, status: "ok", tokens_in: null, tokens_out: null });
    }
    return json({ rows: rows.length, skipped });
  }
  throw new HttpError(404, "no such page");
}
