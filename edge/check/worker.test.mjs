// node --test edge/check/*.test.mjs
import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { BOXES_MAX, cleanBoxes, consensus, iou, settleBoxes } from "./boxes.mjs";
import { GOLD_TABLE_SQL, choiceOf, wilson } from "./gold.mjs";
import { drawSource } from "./page-source.mjs";
import { pieces, tighten } from "./public/tighten.js";
import worker, { DISPLAY_REVISION, NOTES_TABLE_SQL, NOTE_MAX, SUGGEST_MAX, cleanNote, cleanSuggestion, settle, signSession, verifySession } from "./worker.mjs";

test("a word settles at three answers with two thirds agreeing", () => {
  assert.deepEqual(settle({ a: 2, b: 0, neither: 0, unsure: 0 }), { n: 2, settled: 0, outcome: null });
  assert.deepEqual(settle({ a: 3, b: 0, neither: 0, unsure: 0 }), { n: 3, settled: 1, outcome: "a" });
  assert.deepEqual(settle({ a: 2, b: 1, neither: 0, unsure: 0 }), { n: 3, settled: 1, outcome: "a" });
  assert.deepEqual(settle({ a: 2, b: 1, neither: 1, unsure: 0 }), { n: 4, settled: 0, outcome: null });
  assert.deepEqual(settle({ a: 4, b: 2, neither: 0, unsure: 0 }), { n: 6, settled: 1, outcome: "a" });
});

test("not text settles like any answer, and ties go to the earlier choice", () => {
  assert.deepEqual(settle({ a: 1, b: 0, neither: 0, unsure: 0, notext: 2 }), { n: 3, settled: 1, outcome: "notext" });
  assert.deepEqual(settle({ a: 0, b: 0, neither: 0, unsure: 3, notext: 3 }), { n: 6, settled: 0, outcome: null });
});

test("bad crop settles as bad_crop like any answer, counts in n, and never makes a reading win", () => {
  assert.deepEqual(settle({ a: 1, b: 0, neither: 0, unsure: 0, notext: 0, badcrop: 2 }), { n: 3, settled: 1, outcome: "bad_crop" });
  assert.deepEqual(settle({ a: 0, b: 0, neither: 0, unsure: 0, notext: 0, badcrop: 3 }), { n: 3, settled: 1, outcome: "bad_crop" });
  // two bad crops keep two readers from settling a word they would have settled without them
  assert.deepEqual(settle({ a: 2, b: 0, neither: 0, unsure: 0, notext: 0, badcrop: 2 }), { n: 4, settled: 0, outcome: null });
  assert.deepEqual(settle({ a: 2, b: 0, neither: 0, unsure: 0, notext: 0, badcrop: 1 }), { n: 3, settled: 1, outcome: "a" });
  // a tie never goes to bad crop
  assert.deepEqual(settle({ a: 0, b: 0, neither: 0, unsure: 0, notext: 3, badcrop: 3 }), { n: 6, settled: 0, outcome: null });
  assert.deepEqual(settle({ a: 3, b: 0, neither: 0, unsure: 0, notext: 0, badcrop: 4 }), { n: 7, settled: 1, outcome: "disputed" });
});

test("a word that never agrees closes as disputed", () => {
  assert.deepEqual(settle({ a: 3, b: 3, neither: 1, unsure: 0 }), { n: 7, settled: 1, outcome: "disputed" });
});

test("a session round-trips and rejects tampering, other keys and expiry", async () => {
  const tok = await signSession("k1", "abc", 1000);
  assert.equal(await verifySession("k1", tok, 2000), "abc");
  assert.equal(await verifySession("k2", tok, 2000), null);
  assert.equal(await verifySession("k1", tok, 1000 + 31 * 86400e3), null);
  const [p, s] = tok.split(".");
  const forged = Buffer.from(JSON.stringify({ c: "other", e: 9e15 })).toString("base64url");
  assert.equal(await verifySession("k1", forged + "." + s, 2000), null);
  assert.equal(await verifySession("k1", p, 2000), null);
  assert.equal(await verifySession("k1", "x".repeat(500), 2000), null);
});

const env = { ADMIN_TOKEN: "secret-admin", SESSION_KEY: "sk", ASSETS: { fetch: () => new Response("page") } };
const call = (path, init = {}) => worker.fetch(new Request("https://check.usnewsmap.com" + path, init), env, {});

test("admin paths need the admin token", async () => {
  assert.equal((await call("/admin/tasks", { method: "POST", body: "" })).status, 401);
  assert.equal((await call("/admin/tasks", { method: "POST", body: "", headers: { authorization: "Bearer wrong" } })).status, 401);
  assert.equal((await call("/admin/tasks", { method: "POST", body: "", headers: { authorization: "Bearer secret-admin-x" } })).status, 401);
  assert.equal((await call("/admin/dump")).status, 401);
});

test("answers and next need a session", async () => {
  assert.equal((await call("/api/next?lang=chr")).status, 401);
  assert.equal((await call("/api/answers", { method: "POST", body: "{}" })).status, 401);
  const forged = await signSession("not-the-key", "abc");
  assert.equal((await call("/api/next?lang=chr", { headers: { authorization: "Bearer " + forged } })).status, 401);
});

test("clip keys can't escape the bucket", async () => {
  const seen = [];
  const e2 = { ...env, CLIPS: { get: async (k) => (seen.push(k), null) } };
  for (const p of ["/clips/a%2F..%2Fb", "/clips/" + "a".repeat(301), "/clips/a b"]) {
    const r = await worker.fetch(new Request("https://check.usnewsmap.com" + p), e2, {});
    assert.equal(r.status, 404, p);
  }
  assert.deepEqual(seen, []);
});

test("other paths are the page", async () => {
  assert.equal(await (await call("/chr")).text(), "page");
});

test("the SQL settling rule matches settle()", async () => {
  const { DatabaseSync } = await import("node:sqlite");
  const { SETTLE_SQL } = await import("./worker.mjs");
  const { readFileSync } = await import("node:fs");
  const db = new DatabaseSync(":memory:");
  db.exec(readFileSync(new URL("./schema.sql", import.meta.url), "utf8"));
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('t', 'chr', 's', '{}')").run();
  const add = db.prepare("INSERT INTO answers (task_id, contributor, choice, at) VALUES ('t', ?, ?, 0)");
  const upd = db.prepare(SETTLE_SQL);
  const get = db.prepare("SELECT n, settled, outcome FROM tasks WHERE id = 't'");
  const kinds = ["a", "b", "neither", "unsure", "notext", "badcrop"];
  const most = 5; // 0 to 4 of each kind
  for (let code = 0; code < most ** kinds.length; code++) {
    const counts = {};
    let rest = code;
    for (const k of kinds) { counts[k] = rest % most; rest = Math.floor(rest / most); }
    db.exec("DELETE FROM answers");
    let i = 0;
    for (const k of kinds) for (let j = 0; j < counts[k]; j++) add.run("c" + i++, k);
    db.exec("UPDATE tasks SET held = 0, hold_reason = NULL");
    upd.run("t");
    const want = settle(counts);
    assert.deepEqual({ ...get.get() }, want, JSON.stringify(counts));
    const bad = want.outcome === "bad_crop";
    assert.deepEqual({ ...db.prepare("SELECT held, hold_reason FROM tasks WHERE id = 't'").get() }, { held: bad ? 1 : 0, hold_reason: bad ? "bad_crop" : null }, JSON.stringify(counts));
  }
});

test("/admin/tasks replaces a task's body and leaves its answers, counts, outcome, settled, confusable_display, held and set-aside answers alone", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  const old = { page: "p", a: "ᏒᎯ", b: "ᎡᎯ", a_is: "reference", b_is: "loc", lookalikes: [{ a: 0, a_label: "sv", b: 0, b_label: "e" }] };
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('chr/s/1', 'chr', 's', ?), ('chr/s/2', 'chr', 's', ?)").run(JSON.stringify(old), JSON.stringify(old));
  const post = async (path, token, body) => worker.fetch(new Request("https://check.usnewsmap.com" + path, { method: "POST", headers: { authorization: "Bearer " + token }, body: JSON.stringify(body) }), E, {});
  for (const c of ["c1", "c2", "c3"]) assert.equal((await post("/api/answers", await signSession(env.SESSION_KEY, c), { task: "chr/s/1", choice: c === "c3" ? "b" : "a" })).status, 200);
  await post("/api/answers", await signSession(env.SESSION_KEY, "c1"), { task: "chr/s/2", choice: "a" });
  // task 2 is marked, so it has set-aside answers and is held
  assert.equal((await adminCall(DB, "/admin/confusable", { action: "mark", tasks: ["chr/s/2"] })).status, 200);
  db.prepare("UPDATE tasks SET held = 1 WHERE id = 'chr/s/2'").run();
  const state = () => ({
    tasks: db.prepare("SELECT id, lang, set_name, n, outcome, settled, confusable_display, held FROM tasks ORDER BY id").all().map((r) => ({ ...r })),
    answers: db.prepare("SELECT * FROM answers ORDER BY task_id, contributor").all().map((r) => ({ ...r })),
    excluded: db.prepare("SELECT * FROM answers_excluded ORDER BY task_id, contributor").all().map((r) => ({ ...r })),
  });
  const before = state();
  assert.deepEqual([before.tasks[0].n, before.tasks[0].settled, before.tasks[0].outcome], [3, 1, "a"]);
  assert.deepEqual([before.tasks[1].confusable_display, before.tasks[1].held, before.excluded.length], [1, 1, 1]);
  // the new bodies differ in lookalikes and mark_only only; the line carries id, lang and set as load.sh sends them
  const fresh = { ...old, mark_only: [{ a: 1, a_marks: "\u05b7", b: 1, b_marks: "", base: "\u05d0", differ: "\u05b7" }] };
  delete fresh.lookalikes;
  const lines = ["chr/s/1", "chr/s/2"].map((id) => JSON.stringify({ id, lang: "chr", set: "s", ...fresh })).join("\n");
  const r = await adminCall(DB, "/admin/tasks", null, lines);
  assert.deepEqual(await r.json(), { ok: true, tasks: 2 });
  for (const id of ["chr/s/1", "chr/s/2"]) assert.deepEqual(JSON.parse(db.prepare("SELECT body FROM tasks WHERE id = ?").get(id).body), fresh, "the body is replaced");
  assert.deepEqual(state(), before, "everything but the body is as it was");
});

test("/admin/tasks with if_body replaces a body only while it is still the one the sender read", async () => {
  const { db, DB } = await sqliteD1();
  const text = JSON.stringify({ page: "p", a: "x", b: "y" });
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('yi/s/1', 'yi', 's', ?), ('yi/s/2', 'yi', 's', ?)").run(text, text);
  const line = (id, body, if_body, extra = {}) => JSON.stringify({ id, lang: "yi", set: "s", ...body, ...(if_body === undefined ? {} : { if_body }), ...extra });
  // task 2 was edited by another loader after the sender read it
  db.prepare("UPDATE tasks SET body = ? WHERE id = 'yi/s/2'").run(JSON.stringify({ page: "p", a: "x", b: "edited" }));
  const next = { page: "p", a: "x", b: "y", mark_only: [] };
  const r = await adminCall(DB, "/admin/tasks", null, [line("yi/s/1", next, text), line("yi/s/2", next, text), line("yi/s/missing", next, text)].join("\n"));
  assert.deepEqual(await r.json(), { ok: true, tasks: 1, stale: ["yi/s/2", "yi/s/missing"] });
  assert.deepEqual(JSON.parse(db.prepare("SELECT body FROM tasks WHERE id = 'yi/s/1'").get().body), next);
  assert.equal(JSON.parse(db.prepare("SELECT body FROM tasks WHERE id = 'yi/s/2'").get().body).b, "edited", "the other loader's edit is kept");
  assert.equal(db.prepare("SELECT COUNT(*) AS n FROM tasks").get().n, 2, "a conditional line never inserts");
  // a wrong lang or set is stale too, and a line without if_body behaves as before
  const r2 = await adminCall(DB, "/admin/tasks", null, line("yi/s/1", next, JSON.stringify(next), { lang: "sr" }));
  assert.deepEqual(await r2.json(), { ok: true, tasks: 0, stale: ["yi/s/1"] });
  assert.deepEqual(await (await adminCall(DB, "/admin/tasks", null, line("yi/s/3", next))).json(), { ok: true, tasks: 1 });
  assert.equal((await adminCall(DB, "/admin/tasks", null, line("yi/s/1", next, 5))).status, 400);
  // more than one batch of 50: the stale ids are still found
  const many = Array.from({ length: 120 }, (_, i) => line(`yi/s/m${i}`, next, "no such body")).join("\n");
  assert.equal((await (await adminCall(DB, "/admin/tasks", null, many)).json()).stale.length, 120);
});

test("the dump has every table's rows", async () => {
  const data = { languages: [{ code: "chr", config: "{}" }], tasks: [{ id: "t1" }, { id: "t2" }], answers: [{ task_id: "t1", contributor: "c", choice: "a", at: 1 }],
    answers_excluded: [{ task_id: "t2", contributor: "d", choice: "b", at: 2 }], suggestions: [{ task_id: "t1", contributor: "c", text: "x", at: 3 }],
    notes: [{ task_id: "t1", contributor: "c", text: "J not I", at: 4 }], box_answers: [{ task_id: "t2", contributor: "e", boxes: "[]", at: 5 }], gold: [{ task_id: "t1", choice: null, seen: "[]", reviewer: "r", at: 6 }] };
  let batches = 0;
  const DB = {
    prepare: (sql) => ({ sql, run: async () => {} }),
    batch: async (stmts) => { batches++; return stmts.map((st) => ({ results: data[st.sql.match(/FROM (\w+)/)[1]] })); },
  };
  const r = await worker.fetch(new Request("https://check.usnewsmap.com/admin/dump", { headers: { authorization: "Bearer secret-admin" } }), { ...env, DB }, {});
  assert.equal(r.status, 200);
  const lines = (await r.text()).trim().split("\n").map((l) => JSON.parse(l));
  assert.deepEqual(lines.map((l) => l.table), ["languages", "tasks", "tasks", "answers", "answers_excluded", "suggestions", "notes", "box_answers", "gold"]);
  assert.equal(lines[3].row.choice, "a");
  assert.equal(lines[4].row.choice, "b");
  assert.equal(batches, 1, "one batch, so one snapshot");
});

test("migration 0001 keeps every answer and allows notext", async () => {
  const { DatabaseSync } = await import("node:sqlite");
  const { readFileSync } = await import("node:fs");
  const db = new DatabaseSync(":memory:");
  db.exec("CREATE TABLE answers (task_id TEXT NOT NULL, contributor TEXT NOT NULL, choice TEXT NOT NULL CHECK (choice IN ('a', 'b', 'neither', 'unsure')), at INTEGER NOT NULL, PRIMARY KEY (task_id, contributor)); CREATE INDEX answers_by_contributor ON answers (contributor);");
  const add = db.prepare("INSERT INTO answers (task_id, contributor, choice, at) VALUES (?, ?, ?, ?)");
  assert.throws(() => add.run("t", "x", "notext", 0));
  ["a", "b", "neither", "unsure"].forEach((c, i) => add.run("t" + i, "c" + i, c, i));
  db.exec(readFileSync(new URL("./migrations/0001-answers-notext.sql", import.meta.url), "utf8"));
  assert.equal(db.prepare("SELECT COUNT(*) AS n FROM answers").get().n, 4);
  add.run("t9", "c9", "notext", 9);
  assert.throws(() => add.run("t9", "c9", "a", 9)); // the primary key survived
  assert.equal(db.prepare("SELECT COUNT(*) AS n FROM sqlite_master WHERE name = 'answers_by_contributor'").get().n, 1);
});

test("migration 0006 keeps every answer and set-aside answer, with their font and names, and allows badcrop", async () => {
  const { DatabaseSync } = await import("node:sqlite");
  const db = new DatabaseSync(":memory:");
  // the two answer tables as migrations 0001 to 0005 left them
  const old = (t) => `CREATE TABLE ${t} (task_id TEXT NOT NULL, contributor TEXT NOT NULL, choice TEXT NOT NULL CHECK (choice IN ('a', 'b', 'neither', 'unsure', 'notext')), at INTEGER NOT NULL,
    font TEXT NOT NULL DEFAULT 'unknown' CHECK (font IN ('loaded', 'not_loaded', 'none', 'unknown')), names_shown TEXT NOT NULL DEFAULT 'unknown' CHECK (names_shown IN ('shown', 'not_shown', 'unknown')), PRIMARY KEY (task_id, contributor));`;
  db.exec(old("answers") + old("answers_excluded") + "CREATE INDEX answers_by_contributor ON answers (contributor);");
  const add = (t) => db.prepare(`INSERT INTO ${t} (task_id, contributor, choice, at, font, names_shown) VALUES (?, ?, ?, ?, ?, ?)`);
  for (const t of ["answers", "answers_excluded"]) {
    assert.throws(() => add(t).run("t", "x", "badcrop", 0, "unknown", "unknown"));
    ["a", "b", "neither", "unsure", "notext"].forEach((c, i) => add(t).run("t" + i, "c" + i, c, i, "loaded", "shown"));
  }
  const rows = (t) => db.prepare(`SELECT * FROM ${t} ORDER BY task_id, contributor`).all().map((r) => ({ ...r }));
  const before = [rows("answers"), rows("answers_excluded")];
  db.exec(readFileSync(new URL("./migrations/0006-answer-badcrop.sql", import.meta.url), "utf8"));
  assert.deepEqual([rows("answers"), rows("answers_excluded")], before);
  for (const t of ["answers", "answers_excluded"]) {
    add(t).run("t9", "c9", "badcrop", 9, "none", "not_shown");
    assert.throws(() => add(t).run("t9", "c9", "a", 9, "none", "not_shown")); // the primary key survived
    assert.throws(() => add(t).run("t8", "c8", "other", 9, "none", "not_shown"));
  }
  assert.equal(db.prepare("SELECT COUNT(*) AS n FROM sqlite_master WHERE name = 'answers_by_contributor'").get().n, 1);
  // the migrated tables have the shape schema.sql gives a new database
  const fresh = new DatabaseSync(":memory:");
  fresh.exec(readFileSync(new URL("./schema.sql", import.meta.url), "utf8"));
  const shape = (d) => ["answers", "answers_excluded"].map((t) => d.prepare(`SELECT name, type, "notnull", dflt_value, pk FROM pragma_table_info('${t}') ORDER BY cid`).all().map((r) => ({ ...r })));
  assert.deepEqual(shape(db), shape(fresh));
});

test("an oversized body is refused while streaming, before it is buffered", async () => {
  const { readLimited } = await import("./worker.mjs");
  let pulled = 0;
  const stream = new ReadableStream({
    pull(c) { pulled++; c.enqueue(new Uint8Array(1024)); if (pulled > 100) c.close(); },
  });
  const req = new Request("https://check.usnewsmap.com/api/session", { method: "POST", body: stream, duplex: "half" });
  await assert.rejects(readLimited(req, 4096), (e) => e.status === 413);
  assert.ok(pulled <= 6, `read ${pulled} chunks`);
  const declared = new Request("https://check.usnewsmap.com/api/session", { method: "POST", body: "x", headers: { "content-length": "999999" } });
  await assert.rejects(readLimited(declared, 4096), (e) => e.status === 413);
  assert.equal(await readLimited(new Request("https://x/", { method: "POST", body: '{"a":1}' }), 4096), '{"a":1}');
  const r = await call("/api/session", { method: "POST", body: "x".repeat(5000) });
  assert.equal(r.status, 413);
});

test("a language update that keeps examples keeps the stored ones, read in the same statement", async () => {
  const { DatabaseSync } = await import("node:sqlite");
  const { KEEP_EXAMPLES_SQL } = await import("./worker.mjs");
  const { readFileSync } = await import("node:fs");
  const db = new DatabaseSync(":memory:");
  db.exec(readFileSync(new URL("./schema.sql", import.meta.url), "utf8"));
  const put = db.prepare("INSERT INTO languages (code, config) VALUES (?, ?)");
  put.run("chr", JSON.stringify({ examples: { "Ꭰ": ["chr/new.png"] }, intro: "old", name: "Cherokee" }));
  put.run("sr", JSON.stringify({ intro: "old", name: "Serbian" }));
  const upd = db.prepare(KEEP_EXAMPLES_SQL);
  // The body carries an older copy of the examples: the stored ones win.
  assert.equal(upd.run(JSON.stringify({ examples: { "Ꭰ": ["chr/old.png"] }, intro: "new", name: "Cherokee" }), "chr").changes, 1);
  assert.equal(upd.run(JSON.stringify({ intro: "new", name: "Serbian" }), "sr").changes, 1);
  assert.equal(upd.run(JSON.stringify({ name: "Yiddish" }), "yi").changes, 0);
  const get = (code) => JSON.parse(db.prepare("SELECT config FROM languages WHERE code = ?").get(code).config);
  assert.deepEqual(get("chr"), { examples: { "Ꭰ": ["chr/new.png"] }, intro: "new", name: "Cherokee" });
  assert.deepEqual(get("sr"), { intro: "new", name: "Serbian" });
});

test("a blind task's private fields stay off /api/next, and off /api/export until it settles", async () => {
  const open = { page: "p", a: "tbe", b: "the", line: "l", word: "w", private: { a_is: "loc", b_is: "xiaomi", truth: "b", strata: { decade: 1890 } } };
  const plain = { page: "p", a: "x", b: "y", a_is: "loc", b_is: "ours" };
  const rows = [
    { id: "en/s/1", set_name: "s", body: JSON.stringify(open), outcome: null, settled: 0, a: 0, b: 1 },
    { id: "en/s/2", set_name: "s", body: JSON.stringify(open), outcome: "b", settled: 1, a: 0, b: 3 },
    { id: "chr/s/3", set_name: "s", body: JSON.stringify(plain), outcome: null, settled: 0, a: 1, b: 0 },
  ];
  const DB = { prepare: (sql) => ({ bind: () => ({ first: async () => (sql.includes("FROM tasks t WHERE lang") ? { id: "en/s/1", body: rows[0].body, n: 1 } : { k: 0 }), all: async () => ({ results: sql.includes("answers_excluded") || sql.includes("FROM notes") || sql.includes("FROM box_answers") ? [] : rows }) }), all: async () => ({ results: rows }), run: async () => ({}) }) };
  const token = await signSession(env.SESSION_KEY, "c1");
  const next = await worker.fetch(new Request("https://check.usnewsmap.com/api/next?lang=en", { headers: { authorization: "Bearer " + token } }), { ...env, DB }, {});
  const task = (await next.json()).task;
  assert.equal(task.a, "tbe");
  assert.equal(JSON.stringify(task).includes("xiaomi"), false);
  assert.equal("private" in task, false);
  const exp = await worker.fetch(new Request("https://check.usnewsmap.com/api/export?lang=en"), { ...env, DB }, {});
  const lines = (await exp.text()).trim().split("\n").map((l) => JSON.parse(l));
  assert.equal(lines[0].a_is, undefined);
  assert.equal(lines[0].truth, undefined);
  assert.deepEqual(lines[0].strata, { decade: 1890 });
  assert.equal(lines[1].b_is, "xiaomi");
  assert.equal(lines[1].truth, "b");
  // a task with no `private` exports as before
  assert.equal(lines[2].a_is, "loc");
  assert.equal("strata" in lines[2], false);
});

test("a settled blind task takes no more answers, and other tasks still take revisions", async () => {
  const { DatabaseSync } = await import("node:sqlite");
  const { ANSWER_SQL, SETTLE_SQL } = await import("./worker.mjs");
  const { readFileSync } = await import("node:fs");
  const db = new DatabaseSync(":memory:");
  db.exec(readFileSync(new URL("./schema.sql", import.meta.url), "utf8"));
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('blind', 'en', 's', ?), ('plain', 'chr', 's', '{}')").run(JSON.stringify({ private: { a_is: "loc" } }));
  const answer = (task, who, choice) => { db.prepare(ANSWER_SQL).run(task, who, choice, 0, 0, "unknown", "unknown"); db.prepare(SETTLE_SQL).run(task); };
  const row = (id) => ({ ...db.prepare("SELECT n, settled, outcome FROM tasks WHERE id = ?").get(id) });
  for (const id of ["blind", "plain"]) { answer(id, "c1", "a"); answer(id, "c2", "a"); answer(id, "c3", "b"); }
  assert.deepEqual(row("blind"), { n: 3, settled: 1, outcome: "a" });
  for (const id of ["blind", "plain"]) answer(id, "c1", "unsure");
  assert.deepEqual(row("blind"), { n: 3, settled: 1, outcome: "a" }, "the blind task stays settled");
  assert.equal(db.prepare("SELECT choice FROM answers WHERE task_id = 'blind' AND contributor = 'c1'").get().choice, "a");
  assert.deepEqual(row("plain"), { n: 3, settled: 0, outcome: null }, "other tasks reopen as before");
});

test("answers records nothing and answers 409 when the conditional write saves no row", async () => {
  const DB = {
    prepare: (sql) => ({ sql, bind() { return this; }, first: async () => ({ id: "t", settled: 0, blind: "object" }) }),
    batch: async () => [{ meta: { changes: 0 } }, { meta: { changes: 1 } }],
  };
  const token = await signSession(env.SESSION_KEY, "c1");
  const r = await worker.fetch(new Request("https://check.usnewsmap.com/api/answers", { method: "POST", headers: { authorization: "Bearer " + token }, body: JSON.stringify({ task: "t", choice: "a" }) }), { ...env, DB }, {});
  assert.equal(r.status, 409);
});

// ---------- words whose readings look alike (#1939) ----------

// D1's calls on node:sqlite, with the real schema, so the Worker's own SQL runs end to end.
async function sqliteD1() {
  const { DatabaseSync } = await import("node:sqlite");
  const { readFileSync } = await import("node:fs");
  const db = new DatabaseSync(":memory:");
  db.exec(readFileSync(new URL("./schema.sql", import.meta.url), "utf8"));
  const isRead = (sql) => /^\s*(SELECT|WITH)/i.test(sql) && !/^\s*WITH[\s\S]*\bUPDATE\b/i.test(sql);
  const make = (sql, args = []) => ({
    sql,
    bind: (...a) => make(sql, a),
    first: async () => { const r = db.prepare(sql).get(...args); return r ? { ...r } : null; },
    all: async () => ({ results: db.prepare(sql).all(...args).map((r) => ({ ...r })) }),
    run: async () => ({ meta: { changes: Number(db.prepare(sql).run(...args).changes) } }),
  });
  const DB = {
    prepare: (sql) => make(sql),
    batch: async (stmts) => {
      db.exec("BEGIN");
      try {
        const out = [];
        for (const st of stmts) out.push(isRead(st.sql) ? await st.all() : await st.run());
        db.exec("COMMIT");
        return out;
      } catch (e) { db.exec("ROLLBACK"); throw e; }
    },
  };
  return { db, DB };
}

const adminCall = (DB, path, body, raw) => worker.fetch(new Request("https://check.usnewsmap.com" + path, { method: "POST", headers: { authorization: "Bearer secret-admin" }, body: raw ?? JSON.stringify(body) }), { ...env, DB }, {});

test("marking a task confusable_display sets its answers aside, keeps them, and holds it until reopened", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  const get = async (path, token) => worker.fetch(new Request("https://check.usnewsmap.com" + path, { headers: token ? { authorization: "Bearer " + token } : {} }), E, {});
  const post = async (path, token, body) => worker.fetch(new Request("https://check.usnewsmap.com" + path, { method: "POST", headers: { authorization: "Bearer " + token }, body: JSON.stringify(body) }), E, {});
  const body = JSON.stringify({ page: "p", a: "ᏒᎯ", b: "ᎡᎯ", a_is: "reference", b_is: "loc", lookalikes: [{ a: 0, a_label: "sv", b: 0, b_label: "e" }], mark_only: [{ a: 1, a_marks: "\u05b7", b: 1, b_marks: "", base: "\u05d0" }] });
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('chr/s/1', 'chr', 's', ?), ('chr/s/2', 'chr', 's', ?)").run(body, body);
  const t1 = await signSession(env.SESSION_KEY, "c1"), t2 = await signSession(env.SESSION_KEY, "c2"), t3 = await signSession(env.SESSION_KEY, "c3");
  for (const [tok, choice] of [[t1, "a"], [t2, "a"], [t3, "b"]]) assert.equal((await post("/api/answers", tok, { task: "chr/s/1", choice })).status, 200);
  await post("/api/answers", t1, { task: "chr/s/2", choice: "b" });
  const row = (id) => ({ ...db.prepare("SELECT n, settled, outcome, confusable_display, held FROM tasks WHERE id = ?").get(id) });
  assert.deepEqual(row("chr/s/1"), { n: 3, settled: 1, outcome: "a", confusable_display: 0, held: 0 });

  // the two operations need the admin token and a well-formed body
  assert.equal((await post("/admin/confusable", "wrong", { action: "mark", tasks: ["chr/s/1"] })).status, 401);
  for (const bad of [{}, { action: "mark" }, { action: "mark", tasks: [] }, { action: "delete", tasks: ["x"] }, { action: "mark", tasks: [1] }]) {
    assert.equal((await adminCall(DB, "/admin/confusable", bad)).status, 400, JSON.stringify(bad));
  }

  const marked = await (await adminCall(DB, "/admin/confusable", { action: "mark", tasks: ["chr/s/1", "chr/s/1", "chr/s/missing"] })).json();
  assert.deepEqual(marked, { action: "mark", reason: "confusable_display", requested: 2, changed: ["chr/s/1"], unchanged: [], missing: ["chr/s/missing"] });
  // set aside, not deleted; unsettled; out of the queue; the other task untouched
  assert.deepEqual(row("chr/s/1"), { n: 0, settled: 0, outcome: null, confusable_display: 1, held: 1 });
  assert.equal(db.prepare("SELECT COUNT(*) AS n FROM answers WHERE task_id = 'chr/s/1'").get().n, 0);
  assert.deepEqual(db.prepare("SELECT contributor, choice FROM answers_excluded WHERE task_id = 'chr/s/1' ORDER BY contributor").all().map((r) => ({ ...r })),
    [{ contributor: "c1", choice: "a" }, { contributor: "c2", choice: "a" }, { contributor: "c3", choice: "b" }]);
  assert.deepEqual(row("chr/s/2"), { n: 1, settled: 0, outcome: null, confusable_display: 0, held: 0 });
  // marking again changes nothing (it would otherwise set aside answers given after the fix)
  assert.deepEqual((await (await adminCall(DB, "/admin/confusable", { action: "mark", tasks: ["chr/s/1"] })).json()).unchanged, ["chr/s/1"]);

  // held: not served, not answerable
  const fresh = await signSession(env.SESSION_KEY, "c9");
  assert.equal((await (await get("/api/next?lang=chr", fresh)).json()).task.id, "chr/s/2");
  assert.equal((await post("/api/answers", fresh, { task: "chr/s/1", choice: "a" })).status, 409);
  // the export marks it, counts nothing in `counts`, and keeps the set-aside answers apart
  const exported = async () => (await (await get("/api/export?lang=chr")).text()).trim().split("\n").map((l) => JSON.parse(l));
  const [x1, x2] = await exported();
  assert.deepEqual(x1.counts, { a: 0, b: 0, neither: 0, unsure: 0, notext: 0, badcrop: 0 });
  assert.deepEqual([x1.confusable_display, x1.held, x1.excluded_counts, x1.settled, x1.outcome], [true, true, { a: 2, b: 1, neither: 0, unsure: 0, notext: 0, badcrop: 0 }, false, null]);
  assert.deepEqual(x1.lookalikes, [{ a: 0, a_label: "sv", b: 0, b_label: "e" }]);
  assert.deepEqual(x1.mark_only, [{ a: 1, a_marks: "\u05b7", b: 1, b_marks: "", base: "\u05d0" }], "mark_only is exported as stored");
  assert.equal("confusable_display" in x2, false);
  const stats = await (await get("/api/stats?lang=chr")).json();
  assert.deepEqual([stats.answers, stats.people], [1, 1], "the set-aside answers are in no figure");

  // reopened: served again, including to the people who answered before, whose old answers stay excluded
  assert.deepEqual((await (await adminCall(DB, "/admin/confusable", { action: "reopen", tasks: ["chr/s/1", "chr/s/2"] })).json()).changed, ["chr/s/1"]);
  assert.equal(row("chr/s/1").held, 0);
  const next = await (await get("/api/next?lang=chr&skip=chr/s/2", t1)).json();
  assert.equal(next.task.id, "chr/s/1", "a person who answered before is asked again");
  // a page from before the fix (no display revision) can't answer a marked word; a current one can
  const stale = await post("/api/answers", t1, { task: "chr/s/1", choice: "a" });
  assert.equal(stale.status, 426);
  assert.equal((await post("/api/answers", t1, { task: "chr/s/1", choice: "a", display: DISPLAY_REVISION - 1 })).status, 426);
  assert.equal(db.prepare("SELECT COUNT(*) AS n FROM answers WHERE task_id = 'chr/s/1'").get().n, 0, "a refused answer is not stored");
  for (const [tok, choice] of [[t1, "b"], [t2, "b"], [t3, "b"]]) assert.equal((await post("/api/answers", tok, { task: "chr/s/1", choice, display: DISPLAY_REVISION })).status, 200);
  // tasks never marked take answers from any page, as before
  assert.equal((await post("/api/answers", t2, { task: "chr/s/2", choice: "a" })).status, 200);
  assert.deepEqual(row("chr/s/1"), { n: 3, settled: 1, outcome: "b", confusable_display: 1, held: 0 }, "only the new answers settle it");
  assert.equal(db.prepare("SELECT COUNT(*) AS n FROM answers_excluded WHERE task_id = 'chr/s/1'").get().n, 3, "the old answers stay set aside");
  const [y1] = await exported();
  assert.deepEqual([y1.counts.b, y1.counts.a, y1.excluded_counts.a, y1.outcome], [3, 0, 2, "b"]);
  // a mark request that read the task before it was marked (a racing one) runs its statements now: they change nothing
  const { markStatements } = await import("./worker.mjs");
  const res = await DB.batch(markStatements("chr/s/1", "confusable_display", 1).map(([sql, args]) => DB.prepare(sql).bind(...args)));
  assert.equal(res[res.length - 1].meta.changes, 0);
  assert.equal(db.prepare("SELECT COUNT(*) AS n FROM answers WHERE task_id = 'chr/s/1'").get().n, 3, "the new answers are still active");
  assert.equal(db.prepare("SELECT COUNT(*) AS n FROM answers_excluded WHERE task_id = 'chr/s/1'").get().n, 3);
  assert.deepEqual(row("chr/s/1"), { n: 3, settled: 1, outcome: "b", confusable_display: 1, held: 0 });
  // reopening again, or marking again, does not disturb it
  assert.deepEqual((await (await adminCall(DB, "/admin/confusable", { action: "reopen", tasks: ["chr/s/1"] })).json()).unchanged, ["chr/s/1"]);
  assert.deepEqual((await (await adminCall(DB, "/admin/confusable", { action: "mark", tasks: ["chr/s/1"] })).json()).unchanged, ["chr/s/1"]);
  assert.equal(row("chr/s/1").outcome, "b");
  // an answer request from a page without the display revision that read the task before it was marked, reopened: refused
  const { ANSWER_SQL } = await import("./worker.mjs");
  db.prepare("DELETE FROM answers WHERE task_id = 'chr/s/1' AND contributor = 'c3'").run();
  assert.equal(db.prepare(ANSWER_SQL).run("chr/s/1", "c3", "a", 0, DISPLAY_REVISION - 1, "unknown", "unknown").changes, 0);
  assert.equal(db.prepare(ANSWER_SQL).run("chr/s/2", "c3", "a", 0, 0, "unknown", "unknown").changes, 1, "a task never marked takes it");
  assert.equal(db.prepare(ANSWER_SQL).run("chr/s/1", "c3", "b", 0, DISPLAY_REVISION, "unknown", "unknown").changes, 1);
  // loading a seed file again doesn't bring a set-aside seed answer back, and a new one still counts
  const seedPost = async (rows) => (await adminCall(DB, "/admin/answers", null, rows.map((r) => JSON.stringify(r)).join("\n"))).json();
  db.prepare("INSERT INTO answers_excluded (task_id, contributor, choice, at) VALUES ('chr/s/1', 'seed:old', 'a', 111)").run();
  const seeded = await seedPost([{ task: "chr/s/1", contributor: "seed:old", choice: "a", at: 111 }, { task: "chr/s/1", contributor: "seed:new", choice: "b", at: 222 }]);
  assert.deepEqual([seeded.answers, seeded.skipped], [1, 1]);
  assert.equal(db.prepare("SELECT COUNT(*) AS n FROM answers WHERE contributor = 'seed:old'").get().n, 0);
  assert.equal(db.prepare("SELECT COUNT(*) AS n FROM answers WHERE contributor = 'seed:new'").get().n, 1);
});

test("the page and the Worker agree on the display revision", () => {
  const app = readFileSync(new URL("./public/app.js", import.meta.url), "utf8");
  assert.equal(Number(app.match(/const DISPLAY = (\d+);/)[1]), DISPLAY_REVISION);
  assert.match(app, /JSON\.stringify\(\{ task: task\.id, choice, display: DISPLAY, font: fontState\(task\), names_shown: namesState\(task\), \.\.\.\(isBoxes\(task\) && choice === "a" \? \{ boxes: drawings\.get\(task\.id\) \} : \{\}\) \}\)/);
});

test("marking is atomic: a copy that misses a row fails the batch and leaves the answers where they were", async () => {
  const { db, DB } = await sqliteD1();
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('chr/s/1', 'chr', 's', '{}')").run();
  db.prepare("INSERT INTO answers (task_id, contributor, choice, at) VALUES ('chr/s/1', 'c1', 'a', 0), ('chr/s/1', 'c2', 'b', 0)").run();
  // a trigger that drops one copied row stands in for a lost write
  db.exec("CREATE TRIGGER lose AFTER INSERT ON answers_excluded WHEN NEW.contributor = 'c2' BEGIN DELETE FROM answers_excluded WHERE contributor = 'c2'; END");
  assert.equal((await adminCall(DB, "/admin/confusable", { action: "mark", tasks: ["chr/s/1"] })).status, 500);
  assert.equal(db.prepare("SELECT COUNT(*) AS n FROM answers WHERE task_id = 'chr/s/1'").get().n, 2);
  assert.equal(db.prepare("SELECT COUNT(*) AS n FROM answers_excluded").get().n, 0);
  assert.equal(db.prepare("SELECT confusable_display FROM tasks WHERE id = 'chr/s/1'").get().confusable_display, 0);
});

// SETTLE_SQL as the Worker ran it before bad crop: it reads only answers and writes n, settled and outcome, so it runs
// on a database from before migration 0005, which the current statement (it also writes hold_reason) does not.
const SETTLE_SQL_BEFORE_0005 = `
WITH c AS (
  SELECT COUNT(*) AS n,
    COALESCE(SUM(choice = 'a'), 0) AS a, COALESCE(SUM(choice = 'b'), 0) AS b,
    COALESCE(SUM(choice = 'neither'), 0) AS ne, COALESCE(SUM(choice = 'unsure'), 0) AS u,
    COALESCE(SUM(choice = 'notext'), 0) AS nt
  FROM answers WHERE task_id = ?1
), t AS (
  SELECT n, MAX(a, b, ne, u, nt) AS top,
    CASE WHEN a >= b AND a >= ne AND a >= u AND a >= nt THEN 'a' WHEN b >= ne AND b >= u AND b >= nt THEN 'b'
      WHEN ne >= u AND ne >= nt THEN 'neither' WHEN u >= nt THEN 'unsure' ELSE 'notext' END AS pick
  FROM c
)
UPDATE tasks SET
  n = (SELECT n FROM t),
  settled = (SELECT CASE WHEN (n >= 3 AND top * 3 >= n * 2) OR n >= 7 THEN 1 ELSE 0 END FROM t),
  outcome = (SELECT CASE WHEN n >= 3 AND top * 3 >= n * 2 THEN pick WHEN n >= 7 THEN 'disputed' END FROM t)
WHERE id = ?1`;

test("migration 0002 only adds, so the Worker from before it still runs on the migrated database", async () => {
  const { DatabaseSync } = await import("node:sqlite");
  const { readFileSync } = await import("node:fs");
  const db = new DatabaseSync(":memory:");
  // the schema as it was before this change
  db.exec(`CREATE TABLE tasks (id TEXT PRIMARY KEY, lang TEXT NOT NULL, set_name TEXT NOT NULL, body TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0, outcome TEXT, settled INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE answers (task_id TEXT NOT NULL, contributor TEXT NOT NULL, choice TEXT NOT NULL CHECK (choice IN ('a', 'b', 'neither', 'unsure', 'notext')), at INTEGER NOT NULL, PRIMARY KEY (task_id, contributor));`);
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('t', 'chr', 's', '{}')").run();
  db.prepare("INSERT INTO answers VALUES ('t', 'c1', 'a', 0)").run();
  db.exec(readFileSync(new URL("./migrations/0002-confusable-display.sql", import.meta.url), "utf8"));
  assert.deepEqual({ ...db.prepare("SELECT n, settled, confusable_display, held FROM tasks").get() }, { n: 0, settled: 0, confusable_display: 0, held: 0 });
  assert.equal(db.prepare("SELECT COUNT(*) AS n FROM answers").get().n, 1);
  // the statements the old Worker ran (its settling statement, from before bad crop held a task through hold_reason)
  db.prepare("INSERT INTO answers (task_id, contributor, choice, at) VALUES ('t', 'c2', 'a', 0) ON CONFLICT (task_id, contributor) DO UPDATE SET choice = excluded.choice").run();
  db.prepare(SETTLE_SQL_BEFORE_0005).run("t");
  assert.equal(db.prepare("SELECT n FROM tasks").get().n, 2);
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('u', 'chr', 's', '{}') ON CONFLICT (id) DO UPDATE SET body = excluded.body").run();
  // and the schema.sql a new database gets has the same tables and columns as the migrated one
  const fresh = new DatabaseSync(":memory:");
  fresh.exec(readFileSync(new URL("./schema.sql", import.meta.url), "utf8"));
  // (without the font, names_shown and mark columns, which migrations 0003, 0004 and 0005 add)
  const shape = (d) => ["tasks", "answers_excluded"].map((t) => d.prepare(`SELECT name, type, "notnull", dflt_value FROM pragma_table_info('${t}') WHERE name NOT IN ('font', 'names_shown', 'mark_reason', 'outcome_withdrawn', 'withdrawn_reason', 'withdrawn_at', 'hold_reason') ORDER BY name`).all().map((r) => ({ ...r })));
  assert.deepEqual(shape(db), shape(fresh));
});

// ---------- the font each answer was given with (#1939) ----------

test("an answer stores the font state the page reported, and an old page's answer is unknown", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('chr/s/1', 'chr', 's', '{\"a\":\"x\",\"b\":\"y\"}'), ('chr/s/2', 'chr', 's', '{}')").run();
  const post = async (name, body) => worker.fetch(new Request("https://check.usnewsmap.com/api/answers", { method: "POST", headers: { authorization: "Bearer " + (await signSession(env.SESSION_KEY, name)) }, body: JSON.stringify(body) }), E, {});
  const fontOfAnswer = (c) => db.prepare("SELECT font FROM answers WHERE task_id = 'chr/s/1' AND contributor = ?").get(c)?.font;
  for (const [c, font] of [["c1", "loaded"], ["c2", "not_loaded"], ["c3", "none"], ["c4", "unknown"]]) assert.equal((await post(c, { task: "chr/s/1", choice: "a", font })).status, 200);
  // a cached page from before the value existed sends none; so does a value the Worker doesn't know
  assert.equal((await post("c5", { task: "chr/s/1", choice: "a" })).status, 200);
  assert.equal((await post("c6", { task: "chr/s/1", choice: "a", font: "Arial, Times New Roman" })).status, 200);
  assert.equal((await post("c7", { task: "chr/s/1", choice: "a", font: ["loaded"] })).status, 200);
  assert.deepEqual(["c1", "c2", "c3", "c4", "c5", "c6", "c7"].map(fontOfAnswer), ["loaded", "not_loaded", "none", "unknown", "unknown", "unknown", "unknown"]);
  // changing an answer takes the new answer's state
  await post("c1", { task: "chr/s/1", choice: "b", font: "none" });
  assert.deepEqual([db.prepare("SELECT choice, font FROM answers WHERE contributor = 'c1'").get()].map((r) => ({ ...r })), [{ choice: "b", font: "none" }]);
  // seed answers are unknown
  const seeded = await (await adminCall(DB, "/admin/answers", null, JSON.stringify({ task: "chr/s/2", contributor: "seed:x", choice: "a", at: 5 }))).json();
  assert.equal(seeded.answers, 1);
  assert.equal(db.prepare("SELECT font FROM answers WHERE contributor = 'seed:x'").get().font, "unknown");
  // the database itself refuses a value outside the list
  assert.throws(() => db.prepare("UPDATE answers SET font = 'Arial' WHERE contributor = 'c1'").run());
  // the export has the counts by state per task, adding up to the answers; nothing about a contributor
  const lines = (await (await worker.fetch(new Request("https://check.usnewsmap.com/api/export?lang=chr"), E, {})).text()).trim().split("\n").map((l) => JSON.parse(l));
  assert.deepEqual(lines[0].font_counts, { loaded: 0, not_loaded: 1, none: 2, unknown: 4 });
  assert.equal(Object.values(lines[0].font_counts).reduce((x, y) => x + y, 0), Object.values(lines[0].counts).reduce((x, y) => x + y, 0));
  assert.deepEqual(lines[1].font_counts, { loaded: 0, not_loaded: 0, none: 0, unknown: 1 });
  assert.equal("excluded_font_counts" in lines[0], false);
  // an answer set aside later keeps its state, and the export counts it apart
  await adminCall(DB, "/admin/confusable", { action: "mark", tasks: ["chr/s/1"] });
  assert.deepEqual(db.prepare("SELECT contributor, font FROM answers_excluded ORDER BY contributor").all().map((r) => ({ ...r })).slice(0, 3),
    [{ contributor: "c1", font: "none" }, { contributor: "c2", font: "not_loaded" }, { contributor: "c3", font: "none" }]);
  const [marked] = (await (await worker.fetch(new Request("https://check.usnewsmap.com/api/export?lang=chr"), E, {})).text()).trim().split("\n").map((l) => JSON.parse(l));
  assert.deepEqual(marked.font_counts, { loaded: 0, not_loaded: 0, none: 0, unknown: 0 });
  assert.deepEqual(marked.excluded_font_counts, { loaded: 0, not_loaded: 1, none: 2, unknown: 4 });
  // and the keys the older readers use are unchanged
  assert.deepEqual(Object.keys(marked.counts), ["a", "b", "neither", "unsure", "notext", "badcrop"]);
  assert.deepEqual(Object.keys(marked.excluded_counts), ["a", "b", "neither", "unsure", "notext", "badcrop"]);
});

test("migration 0003 only adds, so the Worker from before it still runs on the migrated database", async () => {
  const { DatabaseSync } = await import("node:sqlite");
  const db = new DatabaseSync(":memory:");
  // the schema and the statements as they were after migration 0002
  db.exec(`CREATE TABLE tasks (id TEXT PRIMARY KEY, lang TEXT NOT NULL, set_name TEXT NOT NULL, body TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0, outcome TEXT, settled INTEGER NOT NULL DEFAULT 0, confusable_display INTEGER NOT NULL DEFAULT 0, held INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE answers (task_id TEXT NOT NULL, contributor TEXT NOT NULL, choice TEXT NOT NULL CHECK (choice IN ('a', 'b', 'neither', 'unsure', 'notext')), at INTEGER NOT NULL, PRIMARY KEY (task_id, contributor));
    CREATE TABLE answers_excluded (task_id TEXT NOT NULL, contributor TEXT NOT NULL, choice TEXT NOT NULL CHECK (choice IN ('a', 'b', 'neither', 'unsure', 'notext')), at INTEGER NOT NULL, PRIMARY KEY (task_id, contributor));`);
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('t', 'chr', 's', '{}')").run();
  db.prepare("INSERT INTO answers VALUES ('t', 'c1', 'a', 0)").run();
  db.prepare("INSERT INTO answers_excluded VALUES ('t', 'c0', 'b', 0)").run();
  db.exec(readFileSync(new URL("./migrations/0003-answer-font.sql", import.meta.url), "utf8"));
  assert.deepEqual({ ...db.prepare("SELECT contributor, choice, font FROM answers").get() }, { contributor: "c1", choice: "a", font: "unknown" });
  assert.equal(db.prepare("SELECT font FROM answers_excluded").get().font, "unknown", "existing answers are unknown");
  // the statements the Worker of the 0002 revision ran
  db.prepare(`INSERT INTO answers (task_id, contributor, choice, at)
    SELECT ?1, ?2, ?3, ?4 WHERE NOT EXISTS (SELECT 1 FROM tasks WHERE id = ?1 AND (held = 1 OR (confusable_display = 1 AND ?5 < 1)))
    ON CONFLICT (task_id, contributor) DO UPDATE SET choice = excluded.choice, at = excluded.at`).run("t", "c2", "b", 1, 1);
  db.prepare("INSERT INTO answers_excluded (task_id, contributor, choice, at) SELECT task_id, contributor, choice, at FROM answers WHERE task_id = 't'").run();
  assert.deepEqual(db.prepare("SELECT font FROM answers ORDER BY contributor").all().map((r) => r.font), ["unknown", "unknown"]);
  // the schema.sql a new database gets has the same columns as the migrated one
  const fresh = new DatabaseSync(":memory:");
  fresh.exec(readFileSync(new URL("./schema.sql", import.meta.url), "utf8"));
  const shape = (d) => ["tasks", "answers", "answers_excluded"].map((t) => d.prepare(`SELECT name, type, "notnull", dflt_value FROM pragma_table_info('${t}') WHERE name NOT IN ('names_shown', 'mark_reason', 'outcome_withdrawn', 'withdrawn_reason', 'withdrawn_at', 'hold_reason') ORDER BY name`).all().map((r) => ({ ...r })));
  assert.deepEqual(shape(db), shape(fresh));
  // and the new Worker's statements run on the migrated database once migration 0004 has added its column
  db.exec(readFileSync(new URL("./migrations/0004-answer-names.sql", import.meta.url), "utf8"));
  const { ANSWER_SQL } = await import("./worker.mjs");
  assert.equal(db.prepare(ANSWER_SQL).run("t", "c3", "a", 2, 1, "loaded", "unknown").changes, 1);
  assert.equal(db.prepare("SELECT font FROM answers WHERE contributor = 'c3'").get().font, "loaded");
});

// ---------- whether letter names were showing when each answer was given ----------

test("an answer stores whether letter names were showing, and an old page's answer is unknown", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('chr/s/1', 'chr', 's', '{\"a\":\"x\",\"b\":\"y\"}'), ('chr/s/2', 'chr', 's', '{}')").run();
  const post = async (name, body) => worker.fetch(new Request("https://check.usnewsmap.com/api/answers", { method: "POST", headers: { authorization: "Bearer " + (await signSession(env.SESSION_KEY, name)) }, body: JSON.stringify(body) }), E, {});
  const namesOfAnswer = (c) => db.prepare("SELECT names_shown FROM answers WHERE task_id = 'chr/s/1' AND contributor = ?").get(c)?.names_shown;
  for (const [c, names_shown] of [["c1", "shown"], ["c2", "not_shown"], ["c3", "unknown"]]) assert.equal((await post(c, { task: "chr/s/1", choice: "a", font: "loaded", names_shown })).status, 200);
  // a cached page from before the value existed sends none; so does a value the Worker doesn't know
  assert.equal((await post("c4", { task: "chr/s/1", choice: "a" })).status, 200);
  assert.equal((await post("c5", { task: "chr/s/1", choice: "a", names_shown: "yes" })).status, 200);
  assert.equal((await post("c6", { task: "chr/s/1", choice: "a", names_shown: ["shown"] })).status, 200);
  assert.equal((await post("c7", { task: "chr/s/1", choice: "a", names_shown: true })).status, 200);
  assert.deepEqual(["c1", "c2", "c3", "c4", "c5", "c6", "c7"].map(namesOfAnswer), ["shown", "not_shown", "unknown", "unknown", "unknown", "unknown", "unknown"]);
  // changing an answer takes the new answer's value, and the font value is stored independently
  await post("c1", { task: "chr/s/1", choice: "b", names_shown: "not_shown" });
  assert.deepEqual([db.prepare("SELECT choice, font, names_shown FROM answers WHERE contributor = 'c1'").get()].map((r) => ({ ...r })), [{ choice: "b", font: "unknown", names_shown: "not_shown" }]);
  // seed answers are unknown, and the database itself refuses a value outside the list
  const seeded = await (await adminCall(DB, "/admin/answers", null, JSON.stringify({ task: "chr/s/2", contributor: "seed:x", choice: "a", at: 5 }))).json();
  assert.equal(seeded.answers, 1);
  assert.equal(db.prepare("SELECT names_shown FROM answers WHERE contributor = 'seed:x'").get().names_shown, "unknown");
  assert.throws(() => db.prepare("UPDATE answers SET names_shown = 'Arial' WHERE contributor = 'c1'").run());
  // the export has the counts per task, adding up to the answers; the other counts are as before
  await post("c8", { task: "chr/s/1", choice: "a", names_shown: "shown" });
  const read = async () => (await (await worker.fetch(new Request("https://check.usnewsmap.com/api/export?lang=chr"), E, {})).text()).trim().split("\n").map((l) => JSON.parse(l));
  const lines = await read();
  assert.deepEqual(lines[0].names_counts, { shown: 1, not_shown: 2, unknown: 5 });
  assert.equal(Object.values(lines[0].names_counts).reduce((x, y) => x + y, 0), Object.values(lines[0].counts).reduce((x, y) => x + y, 0));
  assert.deepEqual(lines[1].names_counts, { shown: 0, not_shown: 0, unknown: 1 });
  assert.equal("excluded_names_counts" in lines[0], false);
  assert.deepEqual(Object.keys(lines[0].counts), ["a", "b", "neither", "unsure", "notext", "badcrop"]);
  assert.deepEqual(lines[0].font_counts, { loaded: 2, not_loaded: 0, none: 0, unknown: 6 });
  // an answer set aside later keeps its value, and the export counts it apart
  await adminCall(DB, "/admin/confusable", { action: "mark", tasks: ["chr/s/1"] });
  assert.deepEqual(db.prepare("SELECT contributor, names_shown FROM answers_excluded ORDER BY contributor").all().map((r) => ({ ...r })).slice(0, 3),
    [{ contributor: "c1", names_shown: "not_shown" }, { contributor: "c2", names_shown: "not_shown" }, { contributor: "c3", names_shown: "unknown" }]);
  const [marked] = await read();
  assert.deepEqual(marked.names_counts, { shown: 0, not_shown: 0, unknown: 0 });
  assert.deepEqual(marked.excluded_names_counts, { shown: 1, not_shown: 2, unknown: 5 });
  assert.deepEqual(Object.keys(marked.excluded_counts), ["a", "b", "neither", "unsure", "notext", "badcrop"]);
});

test("migration 0004 only adds, so the Worker from before it still runs on the migrated database", async () => {
  const { DatabaseSync } = await import("node:sqlite");
  const db = new DatabaseSync(":memory:");
  // the schema and the statements as they were after migration 0003
  db.exec(`CREATE TABLE tasks (id TEXT PRIMARY KEY, lang TEXT NOT NULL, set_name TEXT NOT NULL, body TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0, outcome TEXT, settled INTEGER NOT NULL DEFAULT 0, confusable_display INTEGER NOT NULL DEFAULT 0, held INTEGER NOT NULL DEFAULT 0);
    CREATE TABLE answers (task_id TEXT NOT NULL, contributor TEXT NOT NULL, choice TEXT NOT NULL CHECK (choice IN ('a', 'b', 'neither', 'unsure', 'notext')), at INTEGER NOT NULL, font TEXT NOT NULL DEFAULT 'unknown' CHECK (font IN ('loaded', 'not_loaded', 'none', 'unknown')), PRIMARY KEY (task_id, contributor));
    CREATE TABLE answers_excluded (task_id TEXT NOT NULL, contributor TEXT NOT NULL, choice TEXT NOT NULL CHECK (choice IN ('a', 'b', 'neither', 'unsure', 'notext')), at INTEGER NOT NULL, font TEXT NOT NULL DEFAULT 'unknown' CHECK (font IN ('loaded', 'not_loaded', 'none', 'unknown')), PRIMARY KEY (task_id, contributor));`);
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('t', 'chr', 's', '{}')").run();
  db.prepare("INSERT INTO answers VALUES ('t', 'c1', 'a', 0, 'loaded')").run();
  db.prepare("INSERT INTO answers_excluded VALUES ('t', 'c0', 'b', 0, 'none')").run();
  db.exec(readFileSync(new URL("./migrations/0004-answer-names.sql", import.meta.url), "utf8"));
  assert.deepEqual({ ...db.prepare("SELECT contributor, font, names_shown FROM answers").get() }, { contributor: "c1", font: "loaded", names_shown: "unknown" });
  assert.equal(db.prepare("SELECT names_shown FROM answers_excluded").get().names_shown, "unknown", "existing answers are unknown");
  // the statements the Worker of the 0003 revision ran
  db.prepare(`INSERT INTO answers (task_id, contributor, choice, at, font)
    SELECT ?1, ?2, ?3, ?4, ?6 WHERE NOT EXISTS (SELECT 1 FROM tasks WHERE id = ?1 AND (held = 1 OR (confusable_display = 1 AND ?5 < 1)))
    ON CONFLICT (task_id, contributor) DO UPDATE SET choice = excluded.choice, at = excluded.at, font = excluded.font`).run("t", "c2", "b", 1, 1, "none");
  db.prepare("INSERT INTO answers_excluded (task_id, contributor, choice, at, font) SELECT task_id, contributor, choice, at, font FROM answers WHERE task_id = 't'").run();
  assert.deepEqual(db.prepare("SELECT names_shown FROM answers ORDER BY contributor").all().map((r) => r.names_shown), ["unknown", "unknown"]);
  // the schema.sql a new database gets has the same columns as the migrated one
  const fresh = new DatabaseSync(":memory:");
  fresh.exec(readFileSync(new URL("./schema.sql", import.meta.url), "utf8"));
  const shape = (d) => ["tasks", "answers", "answers_excluded"].map((t) => d.prepare(`SELECT name, type, "notnull", dflt_value FROM pragma_table_info('${t}') WHERE name NOT IN ('mark_reason', 'outcome_withdrawn', 'withdrawn_reason', 'withdrawn_at', 'hold_reason') ORDER BY name`).all().map((r) => ({ ...r })));
  assert.deepEqual(shape(db), shape(fresh));
  // and the new Worker's statements run on the migrated database
  const { ANSWER_SQL } = await import("./worker.mjs");
  assert.equal(db.prepare(ANSWER_SQL).run("t", "c3", "a", 2, 1, "loaded", "shown").changes, 1);
  assert.equal(db.prepare("SELECT names_shown FROM answers WHERE contributor = 'c3'").get().names_shown, "shown");
});

test("the page sends a value the Worker stores, and a language with no letter names always says not_shown", async () => {
  const app = readFileSync(new URL("./public/app.js", import.meta.url), "utf8");
  const { NAMES_STATES } = await import("./worker.mjs");
  const sent = ["shown", "not_shown"];
  for (const v of sent) assert.ok(NAMES_STATES.includes(v), v);
  for (const v of sent) assert.match(app, new RegExp(`"${v}"`));
  assert.match(app, /if \(!namesOn\(\) \|\| !t\) return "not_shown";/);
  assert.match(readFileSync(new URL("./migrations/0004-answer-names.sql", import.meta.url), "utf8"), /IN \('shown', 'not_shown', 'unknown'\)/);
});

test("namesState looks at each reading on its own, so a leading combining mark in one cannot hide the other's names", () => {
  const app = readFileSync(new URL("./public/app.js", import.meta.url), "utf8");
  const start = app.indexOf("const { letters"), end = app.indexOf("// Letter names are showing");
  const make = (cfg, on) => new Function(`const cfg = ${JSON.stringify(cfg)}, showNames = ${on};\n${drawSource}${app.slice(start, end)}\nconst namesOn = () => showNames && hasNames();\n${app.slice(app.indexOf("function namesState"), app.indexOf("// What the page reports with an answer about the bundled font"))}\nreturn namesState;`)();
  const labels = { labels: { "Ꭰ": "a" } };
  assert.equal(make(labels, true)({ a: "Ꭰ", b: "\u0301x" }), "shown", "b starts with a combining mark");
  assert.equal(make(labels, true)({ a: "\u0301x", b: "Ꭰ" }), "shown");
  assert.equal(make(labels, true)({ a: "x", b: "y" }), "not_shown", "no named letter");
  assert.equal(make(labels, false)({ a: "Ꭰ", b: "Ꭰ" }), "not_shown", "option off");
  assert.equal(make({}, true)({ a: "Ꭰ", b: "Ꭰ" }), "not_shown", "a language with no letter names");
});

// ---------- words cut from a merged line (#1978) ----------

test("marking a task merged_line sets its answers aside, withdraws a settled outcome, holds it and never reopens it", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  const get = async (path, token) => worker.fetch(new Request("https://check.usnewsmap.com" + path, { headers: token ? { authorization: "Bearer " + token } : {} }), E, {});
  const post = async (path, token, body) => worker.fetch(new Request("https://check.usnewsmap.com" + path, { method: "POST", headers: { authorization: "Bearer " + token }, body: JSON.stringify(body) }), E, {});
  const body = JSON.stringify({ page: "p", a: "ᏒᎯ", b: "ᎡᎯ", a_is: "reference", b_is: "loc" });
  for (const id of ["chr/s/1", "chr/s/2", "chr/s/3", "chr/s/4", "chr/s/5"]) db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES (?, 'chr', 's', ?)").run(id, body);
  const [t1, t2, t3] = await Promise.all(["c1", "c2", "c3"].map((c) => signSession(env.SESSION_KEY, c)));
  for (const [tok, choice] of [[t1, "a"], [t2, "a"], [t3, "b"]]) assert.equal((await post("/api/answers", tok, { task: "chr/s/1", choice })).status, 200); // settles: a
  await post("/api/answers", t1, { task: "chr/s/2", choice: "b" }); // one answer, unsettled
  for (const c of ["x1", "x2", "x3"]) await post("/api/answers", await signSession(env.SESSION_KEY, c), { task: "chr/s/3", choice: "neither" }); // settles: neither
  for (let i = 0; i < 7; i++) await post("/api/answers", await signSession(env.SESSION_KEY, "d" + i), { task: "chr/s/4", choice: ["a", "b", "neither"][i % 3] }); // disputed
  const row = (id) => ({ ...db.prepare("SELECT n, settled, outcome, confusable_display, held, mark_reason, outcome_withdrawn, withdrawn_reason, withdrawn_at FROM tasks WHERE id = ?").get(id) });
  assert.deepEqual([row("chr/s/1").settled, row("chr/s/1").outcome, row("chr/s/4").outcome], [1, "a", "disputed"]);

  // the reason is checked; without one the request means confusable_display, as before
  for (const reason of ["other", 1, null]) assert.equal((await adminCall(DB, "/admin/confusable", { action: "mark", tasks: ["chr/s/5"], reason })).status, 400, String(reason));
  const before = Date.now();
  const r = await (await adminCall(DB, "/admin/confusable", { action: "mark", reason: "merged_line", tasks: ["chr/s/1", "chr/s/2", "chr/s/3", "chr/s/4", "chr/s/missing"] })).json();
  assert.deepEqual([r.reason, r.changed, r.missing], ["merged_line", ["chr/s/1", "chr/s/2", "chr/s/3", "chr/s/4"], ["chr/s/missing"]]);

  // a settled task: its outcome is withdrawn and kept; it counts as nothing
  const one = row("chr/s/1");
  assert.deepEqual({ ...one, withdrawn_at: typeof one.withdrawn_at }, { n: 0, settled: 0, outcome: null, confusable_display: 0, held: 1, mark_reason: "merged_line", outcome_withdrawn: "a", withdrawn_reason: "merged_line", withdrawn_at: "number" });
  assert.ok(one.withdrawn_at >= before);
  assert.equal(row("chr/s/3").outcome_withdrawn, "neither");
  assert.equal(row("chr/s/4").outcome_withdrawn, "disputed");
  // an unsettled one withdraws nothing
  assert.deepEqual(row("chr/s/2"), { n: 0, settled: 0, outcome: null, confusable_display: 0, held: 1, mark_reason: "merged_line", outcome_withdrawn: null, withdrawn_reason: null, withdrawn_at: null });
  // nothing is deleted: the answers are in answers_excluded
  assert.equal(db.prepare("SELECT COUNT(*) AS n FROM answers WHERE task_id IN ('chr/s/1','chr/s/2','chr/s/3','chr/s/4')").get().n, 0);
  assert.deepEqual(db.prepare("SELECT choice FROM answers_excluded WHERE task_id = 'chr/s/1' ORDER BY contributor").all().map((x) => x.choice), ["a", "a", "b"]);
  assert.equal(db.prepare("SELECT COUNT(*) AS n FROM answers_excluded WHERE task_id = 'chr/s/4'").get().n, 7);
  // a task never marked is as it was
  assert.deepEqual(row("chr/s/5"), { n: 0, settled: 0, outcome: null, confusable_display: 0, held: 0, mark_reason: null, outcome_withdrawn: null, withdrawn_reason: null, withdrawn_at: null });

  // held: not served, not answerable, not reopened by "reopen", not marked again
  const fresh = await signSession(env.SESSION_KEY, "c9");
  assert.equal((await (await get("/api/next?lang=chr", fresh)).json()).task.id, "chr/s/5");
  assert.equal((await post("/api/answers", fresh, { task: "chr/s/1", choice: "a", display: DISPLAY_REVISION })).status, 409);
  const re = await (await adminCall(DB, "/admin/confusable", { action: "reopen", tasks: ["chr/s/1", "chr/s/2"] })).json();
  assert.deepEqual([re.changed, re.unchanged], [[], ["chr/s/1", "chr/s/2"]]);
  assert.equal(row("chr/s/1").held, 1);
  assert.deepEqual((await (await adminCall(DB, "/admin/confusable", { action: "mark", reason: "merged_line", tasks: ["chr/s/1"] })).json()).unchanged, ["chr/s/1"]);
  assert.equal(row("chr/s/1").withdrawn_at, one.withdrawn_at, "a second mark does not rewrite the record");
  assert.deepEqual((await (await adminCall(DB, "/admin/confusable", { action: "mark", reason: "confusable_display", tasks: ["chr/s/1"] })).json()).unchanged, ["chr/s/1"], "a marked task keeps its first reason");

  // the export: unsettled, the reason, the withdrawn outcome, the excluded counts; not a confusable_display word
  const rows = (await (await get("/api/export?lang=chr")).text()).trim().split("\n").map((l) => JSON.parse(l));
  const x1 = rows.find((x) => x.id === "chr/s/1");
  assert.deepEqual([x1.settled, x1.outcome, x1.held, x1.mark_reason, x1.outcome_withdrawn, x1.withdrawn_reason, typeof x1.withdrawn_at], [false, null, true, "merged_line", "a", "merged_line", "number"]);
  assert.deepEqual([x1.counts, x1.excluded_counts], [{ a: 0, b: 0, neither: 0, unsure: 0, notext: 0, badcrop: 0 }, { a: 2, b: 1, neither: 0, unsure: 0, notext: 0, badcrop: 0 }]);
  assert.equal("confusable_display" in x1, false);
  const x2 = rows.find((x) => x.id === "chr/s/2");
  assert.equal("outcome_withdrawn" in x2, false);
  const x5 = rows.find((x) => x.id === "chr/s/5");
  assert.deepEqual(["mark_reason" in x5, "held" in x5, "outcome_withdrawn" in x5, "excluded_counts" in x5], [false, false, false, false]);
  // settled totals and the answers figure leave the marked tasks out
  const stats = await (await get("/api/stats?lang=chr")).json();
  assert.deepEqual([stats.tasks, stats.settled, stats.answers, stats.people], [5, 0, 0, 0]);
  const langs = await (await get("/api/languages")).json().catch(() => null);
  if (langs) assert.equal(langs.find((l) => l.code === "chr")?.settled ?? 0, 0);
  // the dump (the nightly backup) carries the columns
  const dumped = (await (await worker.fetch(new Request("https://check.usnewsmap.com/admin/dump", { headers: { authorization: "Bearer secret-admin" } }), E, {})).text()).trim().split("\n").map((l) => JSON.parse(l)).find((l) => l.table === "tasks" && l.row.id === "chr/s/1");
  assert.deepEqual([dumped.row.mark_reason, dumped.row.outcome_withdrawn], ["merged_line", "a"]);
});

test("a confusable_display mark also keeps a settled outcome, and a task marked before reasons existed still reads as confusable_display", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  db.prepare("INSERT INTO tasks (id, lang, set_name, body, n, settled, outcome) VALUES ('chr/s/1', 'chr', 's', '{\"a\":\"x\"}', 3, 1, 'b')").run();
  db.prepare("INSERT INTO answers (task_id, contributor, choice, at) VALUES ('chr/s/1', 'c1', 'b', 1), ('chr/s/1', 'c2', 'b', 2), ('chr/s/1', 'c3', 'b', 3)").run();
  // marked by the Worker before reasons existed: confusable_display = 1, held, no reason
  db.prepare("INSERT INTO tasks (id, lang, set_name, body, confusable_display, held) VALUES ('chr/s/old', 'chr', 's', '{\"a\":\"x\"}', 1, 1)").run();
  const done = await (await adminCall(DB, "/admin/confusable", { action: "mark", tasks: ["chr/s/1", "chr/s/old"] })).json();
  assert.deepEqual([done.reason, done.changed, done.unchanged], ["confusable_display", ["chr/s/1"], ["chr/s/old"]], "marking the old one again does nothing");
  assert.deepEqual({ ...db.prepare("SELECT mark_reason, confusable_display, outcome_withdrawn, withdrawn_reason FROM tasks WHERE id = 'chr/s/1'").get() }, { mark_reason: "confusable_display", confusable_display: 1, outcome_withdrawn: "b", withdrawn_reason: "confusable_display" });
  const rows = (await (await worker.fetch(new Request("https://check.usnewsmap.com/api/export?lang=chr"), E, {})).text()).trim().split("\n").map((l) => JSON.parse(l));
  const old = rows.find((x) => x.id === "chr/s/old");
  assert.deepEqual([old.mark_reason, old.confusable_display, old.held, old.settled], ["confusable_display", true, true, false]);
  assert.equal("outcome_withdrawn" in old, false);
  // reopen still works for a confusable_display word, with or without a stored reason
  assert.deepEqual((await (await adminCall(DB, "/admin/confusable", { action: "reopen", tasks: ["chr/s/1", "chr/s/old"] })).json()).changed, ["chr/s/1", "chr/s/old"]);
});

test("migration 0005 only adds, so the Worker from before it still runs on the migrated database", async () => {
  const { DatabaseSync } = await import("node:sqlite");
  const db = new DatabaseSync(":memory:");
  // the tasks table as it was after migration 0004; the answers tables are not touched by 0005
  db.exec(`CREATE TABLE tasks (id TEXT PRIMARY KEY, lang TEXT NOT NULL, set_name TEXT NOT NULL, body TEXT NOT NULL, n INTEGER NOT NULL DEFAULT 0, outcome TEXT, settled INTEGER NOT NULL DEFAULT 0, confusable_display INTEGER NOT NULL DEFAULT 0, held INTEGER NOT NULL DEFAULT 0);`);
  db.prepare("INSERT INTO tasks (id, lang, set_name, body, n, outcome, settled, confusable_display, held) VALUES ('t', 'chr', 's', '{}', 3, 'a', 1, 0, 0), ('m', 'chr', 's', '{}', 0, NULL, 0, 1, 1)").run();
  db.exec(readFileSync(new URL("./migrations/0005-mark-reason.sql", import.meta.url), "utf8"));
  assert.deepEqual(db.prepare("SELECT id, n, outcome, settled, confusable_display, held, mark_reason, outcome_withdrawn, withdrawn_reason, withdrawn_at FROM tasks ORDER BY id").all().map((r) => ({ ...r })), [
    { id: "m", n: 0, outcome: null, settled: 0, confusable_display: 1, held: 1, mark_reason: null, outcome_withdrawn: null, withdrawn_reason: null, withdrawn_at: null },
    { id: "t", n: 3, outcome: "a", settled: 1, confusable_display: 0, held: 0, mark_reason: null, outcome_withdrawn: null, withdrawn_reason: null, withdrawn_at: null },
  ], "every existing task keeps its values; the new columns are empty");
  // the statements the Worker of the 0004 revision ran on tasks still work
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('u', 'chr', 's', '{}') ON CONFLICT (id) DO UPDATE SET body = excluded.body").run();
  db.prepare("UPDATE tasks SET confusable_display = 1, held = 1, n = 0, settled = 0, outcome = NULL WHERE id = 't' AND confusable_display = 0").run();
  db.prepare("UPDATE tasks SET held = 0 WHERE id = 'm' AND confusable_display = 1 AND held = 1").run();
  assert.equal(db.prepare("SELECT held FROM tasks WHERE id = 'm'").get().held, 0);
  // a reason outside the two is refused by the column
  assert.throws(() => db.prepare("UPDATE tasks SET mark_reason = 'other' WHERE id = 'u'").run());
  // the schema.sql a new database gets has the same tasks columns as the migrated one
  const fresh = new DatabaseSync(":memory:");
  fresh.exec(readFileSync(new URL("./schema.sql", import.meta.url), "utf8"));
  const shape = (d) => d.prepare(`SELECT name, type, "notnull", dflt_value FROM pragma_table_info('tasks') ORDER BY name`).all().map((r) => ({ ...r }));
  assert.deepEqual(shape(db), shape(fresh));
});

test("a confusable_display task can move to merged_line: held ones just change reason, reopened ones keep every answer and withdraw the current outcome", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  const post = async (path, token, body) => worker.fetch(new Request("https://check.usnewsmap.com" + path, { method: "POST", headers: { authorization: "Bearer " + token }, body: JSON.stringify(body) }), E, {});
  const mark = async (reason, ...tasks) => (await adminCall(DB, "/admin/confusable", { action: "mark", reason, tasks })).json();
  const row = (id) => ({ ...db.prepare("SELECT n, settled, outcome, confusable_display, held, mark_reason, outcome_withdrawn, withdrawn_reason FROM tasks WHERE id = ?").get(id) });
  const ids = ["chr/s/held", "chr/s/again", "chr/s/clash", "chr/s/twice"];
  for (const id of ids) db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES (?, 'chr', 's', '{}')").run(id);
  const tok = {};
  for (const c of ["c1", "c2", "c3"]) tok[c] = await signSession(env.SESSION_KEY, c);
  const answer = async (id, c, choice) => assert.equal((await post("/api/answers", tok[c], { task: id, choice, display: DISPLAY_REVISION })).status, 200);
  for (const id of ids) for (const [c, choice] of [["c1", "a"], ["c2", "a"], ["c3", "b"]]) await answer(id, c, choice); // each settles on a
  assert.deepEqual((await mark("confusable_display", ...ids)).changed, ids);
  assert.deepEqual(row("chr/s/held").outcome_withdrawn, "a");
  // held and never reopened: only the reason changes (the older withdrawn outcome stays)
  assert.deepEqual((await mark("merged_line", "chr/s/held")).changed, ["chr/s/held"]);
  assert.deepEqual(row("chr/s/held"), { n: 0, settled: 0, outcome: null, confusable_display: 0, held: 1, mark_reason: "merged_line", outcome_withdrawn: "a", withdrawn_reason: "confusable_display" });
  assert.deepEqual((await mark("merged_line", "chr/s/held")).unchanged, ["chr/s/held"], "a second request changes nothing");
  assert.deepEqual((await adminCall(DB, "/admin/confusable", { action: "reopen", tasks: ["chr/s/held"] }).then((r) => r.json())).changed, [], "and it can't be reopened now");
  assert.deepEqual((await mark("confusable_display", "chr/s/held")).unchanged, ["chr/s/held"], "merged_line does not go back");

  // reopened, answered by new people in a different way, settled on b: the move keeps the new answers and withdraws "b"
  await adminCall(DB, "/admin/confusable", { action: "reopen", tasks: ["chr/s/again"] });
  db.prepare("INSERT INTO answers (task_id, contributor, choice, at) VALUES ('chr/s/again', 'n1', 'b', 5), ('chr/s/again', 'n2', 'b', 6), ('chr/s/again', 'n3', 'b', 7)").run();
  db.prepare("UPDATE tasks SET n = 3, settled = 1, outcome = 'b', outcome_withdrawn = NULL, withdrawn_reason = NULL, withdrawn_at = NULL WHERE id = 'chr/s/again'").run();
  assert.deepEqual((await mark("merged_line", "chr/s/again")).changed, ["chr/s/again"]);
  assert.deepEqual(row("chr/s/again"), { n: 0, settled: 0, outcome: null, confusable_display: 0, held: 1, mark_reason: "merged_line", outcome_withdrawn: "b", withdrawn_reason: "merged_line" });
  assert.equal(db.prepare("SELECT COUNT(*) AS n FROM answers WHERE task_id = 'chr/s/again'").get().n, 0);
  assert.equal(db.prepare("SELECT COUNT(*) AS n FROM answers_excluded WHERE task_id = 'chr/s/again'").get().n, 6, "the old and the new answers are all kept");

  // a person who answered before and again after the reopening has two different answers and one place for them: refused, nothing changes
  await adminCall(DB, "/admin/confusable", { action: "reopen", tasks: ["chr/s/clash"] });
  db.prepare("INSERT INTO answers (task_id, contributor, choice, at) VALUES ('chr/s/clash', 'c1', 'neither', 9)").run();
  db.prepare("UPDATE tasks SET n = 1 WHERE id = 'chr/s/clash'").run();
  assert.deepEqual((await mark("merged_line", "chr/s/clash")).unchanged, ["chr/s/clash"]);
  assert.deepEqual([row("chr/s/clash").mark_reason, row("chr/s/clash").held, db.prepare("SELECT COUNT(*) AS n FROM answers WHERE task_id = 'chr/s/clash'").get().n, db.prepare("SELECT COUNT(*) AS n FROM answers_excluded WHERE task_id = 'chr/s/clash'").get().n], ["confusable_display", 0, 1, 3]);

  // settled again after already holding a withdrawn outcome: the second would overwrite the first, so it is refused too
  await adminCall(DB, "/admin/confusable", { action: "reopen", tasks: ["chr/s/twice"] });
  db.prepare("INSERT INTO answers (task_id, contributor, choice, at) VALUES ('chr/s/twice', 'n1', 'b', 5)").run();
  db.prepare("UPDATE tasks SET n = 3, settled = 1, outcome = 'b' WHERE id = 'chr/s/twice'").run();
  assert.deepEqual((await mark("merged_line", "chr/s/twice")).unchanged, ["chr/s/twice"]);
  assert.deepEqual([row("chr/s/twice").outcome, row("chr/s/twice").outcome_withdrawn, row("chr/s/twice").mark_reason], ["b", "a", "confusable_display"]);
});

// ---------- words held without a mark ----------

test("holding a task keeps its answers, counts and outcome, takes it out of the queue, and release undoes only the hold", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  const get = async (path, token) => worker.fetch(new Request("https://check.usnewsmap.com" + path, { headers: token ? { authorization: "Bearer " + token } : {} }), E, {});
  const post = async (path, token, body) => worker.fetch(new Request("https://check.usnewsmap.com" + path, { method: "POST", headers: { authorization: "Bearer " + token }, body: JSON.stringify(body) }), E, {});
  const body = JSON.stringify({ page: "p", a: "ᏒᎯ", b: "ᎡᎯ", a_is: "reference", b_is: "loc" });
  for (const id of ["chr/s/1", "chr/s/2", "chr/s/3", "chr/s/4", "chr/s/5"]) db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES (?, 'chr', 's', ?)").run(id, body);
  const [t1, t2, t3] = await Promise.all(["c1", "c2", "c3"].map((c) => signSession(env.SESSION_KEY, c)));
  for (const [tok, choice] of [[t1, "a"], [t2, "a"], [t3, "b"]]) await post("/api/answers", tok, { task: "chr/s/1", choice }); // settles: a
  await post("/api/answers", t1, { task: "chr/s/2", choice: "b" }); // unsettled
  const full = (id) => ({ ...db.prepare("SELECT * FROM tasks WHERE id = ?").get(id) });
  const answers = () => db.prepare("SELECT task_id, contributor, choice, at FROM answers ORDER BY task_id, contributor").all().map((r) => ({ ...r }));
  const stats = async () => JSON.stringify(await (await get("/api/stats?lang=chr")).json());
  const exported = async () => (await (await get("/api/export?lang=chr")).text()).trim().split("\n").map((l) => JSON.parse(l));
  const beforeRows = await exported();
  const beforeStats = await stats();
  const beforeAnswers = answers();
  const beforeTask = { 1: full("chr/s/1"), 2: full("chr/s/2") };
  // a task marked merged_line, and one marked confusable_display, for the refusals
  await adminCall(DB, "/admin/confusable", { action: "mark", reason: "merged_line", tasks: ["chr/s/3"] });
  await adminCall(DB, "/admin/confusable", { action: "mark", tasks: ["chr/s/4"] });

  const excludedBefore = db.prepare("SELECT * FROM answers_excluded ORDER BY task_id, contributor").all().map((r) => ({ ...r }));
  // the reason is required and checked
  for (const reason of [undefined, "", "Bad", "has space", "x".repeat(41), 1, null, "merged_line_"]) {
    assert.equal((await adminCall(DB, "/admin/confusable", { action: "hold", tasks: ["chr/s/1"], reason })).status, 400, String(reason));
  }
  assert.equal((await adminCall(DB, "/admin/confusable", { action: "hold", tasks: ["chr/s/1"], reason: "x".repeat(40) })).status, 200);
  assert.equal((await adminCall(DB, "/admin/confusable", { action: "release", tasks: ["chr/s/1"] })).status, 200);
  assert.deepEqual(full("chr/s/1"), beforeTask[1], "a 40-character slug is accepted, and release restores the row exactly");

  const held = await (await adminCall(DB, "/admin/confusable", { action: "hold", reason: "reference-mismatch-v1", tasks: ["chr/s/1", "chr/s/2", "chr/s/1", "chr/s/3", "chr/s/4", "chr/s/missing"] })).json();
  assert.deepEqual(held, { action: "hold", reason: "reference-mismatch-v1", requested: 5, changed: ["chr/s/1", "chr/s/2"], unchanged: ["chr/s/3", "chr/s/4"], missing: ["chr/s/missing"] });
  // the language list leaves held words out of both figures (chr/s/1 was settled and is held; 3 and 4 are marked and held)
  db.prepare("INSERT OR IGNORE INTO languages (code, config) VALUES ('chr', ?)").run(JSON.stringify({ name: "Cherokee" }));
  const card = (await (await get("/api/languages")).json()).find((l) => l.code === "chr");
  assert.deepEqual([card.tasks, card.settled, card.held], [1, 0, 4]);
  // only held and the reason changed; answers, counts, outcome, settled and everything else did not
  for (const [k, id] of [[1, "chr/s/1"], [2, "chr/s/2"]]) {
    assert.deepEqual({ ...full(id), held: 0, hold_reason: null }, beforeTask[k]);
    assert.deepEqual([full(id).held, full(id).hold_reason, full(id).withdrawn_reason], [1, "reference-mismatch-v1", null]);
  }
  assert.deepEqual(answers(), beforeAnswers);
  assert.deepEqual(db.prepare("SELECT * FROM answers_excluded ORDER BY task_id, contributor").all().map((r) => ({ ...r })), excludedBefore);
  // a second hold, even with another reason, changes nothing
  const again = await (await adminCall(DB, "/admin/confusable", { action: "hold", reason: "other-reason", tasks: ["chr/s/1"] })).json();
  assert.deepEqual([again.changed, again.unchanged], [[], ["chr/s/1"]]);
  assert.equal(full("chr/s/1").hold_reason, "reference-mismatch-v1");

  // the queue skips it; an answer gets the 409; the totals are unchanged
  const fresh = await signSession(env.SESSION_KEY, "fresh");
  const seen = new Set();
  for (let i = 0; i < 6; i++) { const r = await (await get("/api/next?lang=chr", fresh)).json(); if (r.task) seen.add(r.task.id); }
  assert.equal(seen.has("chr/s/1") || seen.has("chr/s/2"), false);
  assert.equal((await post("/api/answers", fresh, { task: "chr/s/1", choice: "a" })).status, 409);
  assert.equal((await post("/api/answers", fresh, { task: "chr/s/2", choice: "a" })).status, 409);
  assert.equal(await stats(), beforeStats);
  assert.deepEqual(answers(), beforeAnswers);

  // the export: the same fields plus held and hold_reason on the two held-only tasks; others unchanged
  const rows = await exported();
  const byId = (rs, id) => rs.find((x) => x.id === id);
  for (const id of ["chr/s/1", "chr/s/2"]) {
    const { held: h, hold_reason: why, ...rest } = byId(rows, id);
    assert.deepEqual([h, why], [true, "reference-mismatch-v1"]);
    assert.deepEqual(rest, byId(beforeRows, id));
  }
  const x1 = byId(rows, "chr/s/1");
  assert.deepEqual([x1.settled, x1.outcome, x1.counts.a, x1.counts.b], [true, "a", 2, 1]);
  assert.equal("mark_reason" in x1 || "excluded_counts" in x1, false);
  assert.equal("hold_reason" in byId(rows, "chr/s/3") || "hold_reason" in byId(rows, "chr/s/5"), false);
  assert.equal("held" in byId(rows, "chr/s/5"), false);
  assert.deepEqual(byId(rows, "chr/s/3").mark_reason, "merged_line");

  // release: undoes a hold only; a marked task is refused and left as it is
  const marked3 = full("chr/s/3"), marked4 = full("chr/s/4");
  const rel = await (await adminCall(DB, "/admin/confusable", { action: "release", tasks: ["chr/s/1", "chr/s/3", "chr/s/4", "chr/s/5", "chr/s/missing"] })).json();
  assert.deepEqual(rel, { action: "release", requested: 5, changed: ["chr/s/1"], unchanged: ["chr/s/3", "chr/s/4", "chr/s/5"], missing: ["chr/s/missing"] });
  assert.deepEqual([full("chr/s/3"), full("chr/s/4")], [marked3, marked4]);
  assert.deepEqual(full("chr/s/1"), beforeTask[1]);
  assert.equal((await post("/api/answers", fresh, { task: "chr/s/1", choice: "a" })).status, 200, "released: takes answers again");
  // a held word that was held for another cause (no hold reason) is not released
  db.prepare("UPDATE tasks SET held = 1 WHERE id = 'chr/s/5'").run();
  assert.deepEqual((await (await adminCall(DB, "/admin/confusable", { action: "release", tasks: ["chr/s/5"] })).json()).unchanged, ["chr/s/5"]);
  assert.deepEqual((await (await adminCall(DB, "/admin/confusable", { action: "hold", reason: "x", tasks: ["chr/s/5"] })).json()).unchanged, ["chr/s/5"]);
  // reopen does not release a hold
  assert.deepEqual((await (await adminCall(DB, "/admin/confusable", { action: "reopen", tasks: ["chr/s/2"] })).json()).unchanged, ["chr/s/2"]);
  assert.equal(full("chr/s/2").held, 1);
});

// ---------- column gutter judgments (#2107) ----------

const gutterBody = (extra = {}) => ({ kind: "gutter", crop: "en-gutter/g1/crops/p_s1.jpg", line: { x: 0.5, y0: 0.1, y1: 0.9 }, source: "https://example.test/p",
  private: { role: "pilot", segment_id: "s1", page_id: "p", method: "projection", truth: "yes", ...extra } });

test("a gutter task takes yes, no and can't tell, and refuses neither and not text; other tasks still take all five", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('en-gutter/g1/p~s1', 'en-gutter', 'g1', ?), ('en/s/1', 'en', 's', '{\"a\":\"x\",\"b\":\"y\"}')").run(JSON.stringify(gutterBody()));
  const post = async (who, body) => worker.fetch(new Request("https://check.usnewsmap.com/api/answers", { method: "POST", headers: { authorization: "Bearer " + (await signSession(env.SESSION_KEY, who)) }, body: JSON.stringify(body) }), E, {});
  for (const choice of ["neither", "notext"]) {
    const r = await post("c1", { task: "en-gutter/g1/p~s1", choice });
    assert.equal(r.status, 400, choice);
    assert.match((await r.json()).error, /yes, no or can't tell/);
  }
  assert.equal(db.prepare("SELECT COUNT(*) AS k FROM answers").get().k, 0, "a refused answer is not stored");
  for (const [who, choice] of [["c1", "a"], ["c2", "b"], ["c3", "unsure"]]) assert.equal((await post(who, { task: "en-gutter/g1/p~s1", choice })).status, 200, choice);
  assert.equal((await post("c4", { task: "en/s/1", choice: "neither" })).status, 200);
  assert.equal((await post("c5", { task: "en/s/1", choice: "notext" })).status, 200);
});

test("a gutter task's private fields stay off /api/next and the export until it settles, then the export adds kind, line, source and what was private", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  const load = await adminCall(DB, "/admin/tasks", null, [
    { id: "en-gutter/g1/p~s1", lang: "en-gutter", set: "g1", ...gutterBody() },
    { id: "en-gutter/g1/p~s2", lang: "en-gutter", set: "g1", ...gutterBody({ segment_id: "s2", method: "valley" }) },
  ].map((t) => JSON.stringify(t)).join("\n"));
  assert.equal(load.status, 200);
  const token = await signSession(env.SESSION_KEY, "viewer");
  const next = (await (await worker.fetch(new Request("https://check.usnewsmap.com/api/next?lang=en-gutter", { headers: { authorization: "Bearer " + token } }), E, {})).json()).task;
  assert.equal(next.kind, "gutter");
  assert.deepEqual(next.line, { x: 0.5, y0: 0.1, y1: 0.9 });
  assert.equal(next.crop, "en-gutter/g1/crops/p_s1.jpg");
  for (const secret of ["projection", "valley", "pilot", "truth", "private", "segment_id", "method"]) assert.equal(JSON.stringify(next).includes(secret), false, secret);
  const post = async (who, task, choice) => worker.fetch(new Request("https://check.usnewsmap.com/api/answers", { method: "POST", headers: { authorization: "Bearer " + (await signSession(env.SESSION_KEY, who)) }, body: JSON.stringify({ task, choice }) }), E, {});
  const exported = async () => (await (await worker.fetch(new Request("https://check.usnewsmap.com/api/export?lang=en-gutter"), E, {})).text()).trim().split("\n").map((l) => JSON.parse(l));
  await post("c1", "en-gutter/g1/p~s1", "a");
  await post("c2", "en-gutter/g1/p~s1", "a");
  let [open] = await exported();
  assert.deepEqual([open.kind, open.line, open.source, open.settled], ["gutter", { x: 0.5, y0: 0.1, y1: 0.9 }, "https://example.test/p", false]);
  for (const k of ["method", "role", "segment_id", "page_id", "truth", "private"]) assert.equal(k in open, false, `${k} is hidden while open`);
  assert.deepEqual(open.counts, { a: 2, b: 0, neither: 0, unsure: 0, notext: 0, badcrop: 0 });
  await post("c3", "en-gutter/g1/p~s1", "unsure");
  const [done, other] = await exported();
  assert.deepEqual([done.settled, done.outcome], [true, "a"]);
  assert.deepEqual([done.method, done.role, done.segment_id, done.page_id, done.truth], ["projection", "pilot", "s1", "p", "yes"]);
  assert.equal(other.settled, false);
  assert.equal("method" in other, false, "another open task stays hidden");
  // a settled task takes no more answers
  assert.equal((await post("c4", "en-gutter/g1/p~s1", "b")).status, 409);
  assert.equal(db.prepare("SELECT n FROM tasks WHERE id = 'en-gutter/g1/p~s1'").get().n, 3);
});

test("a gutter line may lean: x1 (its x at y1) is kept on /api/next and the export, and a line outside the crop is refused", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  const lean = { x: 0.5, y0: 0.1, y1: 0.9, x1: 0.47 };
  const load = await adminCall(DB, "/admin/tasks", null, JSON.stringify({ id: "en-gutter/g1/p~s1", lang: "en-gutter", set: "g1", ...gutterBody(), line: lean }));
  assert.equal(load.status, 200);
  const token = await signSession(env.SESSION_KEY, "viewer");
  const next = (await (await worker.fetch(new Request("https://check.usnewsmap.com/api/next?lang=en-gutter", { headers: { authorization: "Bearer " + token } }), E, {})).json()).task;
  assert.deepEqual(next.line, lean);
  const [row] = (await (await worker.fetch(new Request("https://check.usnewsmap.com/api/export?lang=en-gutter"), E, {})).text()).trim().split("\n").map((l) => JSON.parse(l));
  assert.deepEqual(row.line, lean);
  for (const line of [{ ...lean, x1: 1.2 }, { ...lean, x1: -0.1 }, { ...lean, x1: "0.4" }, { ...lean, x1: null }, { ...lean, x: 2 }, { x: 0.5, y0: 0.1 }, { x: 0.5, y0: 0.9, y1: 0.1 }, { x: 0.5, y0: 0.4, y1: 0.4 }, { ...lean, y0: 0.9, y1: 0.1 }, undefined, [0.5, 0.1, 0.9]]) {
    const r = await adminCall(DB, "/admin/tasks", null, JSON.stringify({ id: "en-gutter/g1/p~s2", lang: "en-gutter", set: "g1", ...gutterBody({ segment_id: "s2" }), line }));
    assert.equal(r.status, 400, JSON.stringify(line));
    assert.match((await r.json()).error, /^en-gutter\/g1\/p~s2: .*line/);
  }
  const r = await adminCall(DB, "/admin/tasks", null, JSON.stringify({ id: "en-gutter/g1/p~s1", lang: "en-gutter", set: "g1", if_body: "x", ...gutterBody(), line: { ...lean, x1: 3 } }));
  assert.equal(r.status, 400, "a conditional replacement is checked too");
  assert.equal(db.prepare("SELECT COUNT(*) AS k FROM tasks").get().k, 1, "a refused line stores nothing");
  assert.deepEqual(JSON.parse(db.prepare("SELECT body FROM tasks").get().body).line, lean);
});

test("a leaning gutter line refuses answers from a page that draws it vertical; a vertical one takes them from any page", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  const load = await adminCall(DB, "/admin/tasks", null, [
    { id: "en-gutter/g1/p~s1", lang: "en-gutter", set: "g1", ...gutterBody(), line: { x: 0.5, y0: 0.1, y1: 0.9, x1: 0.47 } },
    { id: "en-gutter/g1/p~s2", lang: "en-gutter", set: "g1", ...gutterBody({ segment_id: "s2" }) },
  ].map((t) => JSON.stringify(t)).join("\n"));
  assert.equal(load.status, 200);
  const post = async (who, body) => worker.fetch(new Request("https://check.usnewsmap.com/api/answers", { method: "POST", headers: { authorization: "Bearer " + (await signSession(env.SESSION_KEY, who)) }, body: JSON.stringify(body) }), E, {});
  assert.ok(DISPLAY_REVISION >= 2, "the revision that draws x1");
  for (const display of [undefined, 1, DISPLAY_REVISION - 1]) assert.equal((await post("c1", { task: "en-gutter/g1/p~s1", choice: "a", display })).status, 426, String(display));
  assert.equal(db.prepare("SELECT COUNT(*) AS k FROM answers").get().k, 0, "a stale page's answer is not stored");
  assert.equal((await post("c1", { task: "en-gutter/g1/p~s1", choice: "a", display: DISPLAY_REVISION })).status, 200);
  assert.equal((await post("c1", { task: "en-gutter/g1/p~s2", choice: "a", display: 1 })).status, 200, "a vertical line is drawn the same by every page");
  // the statement itself refuses a stale page too, against a request that read the task before its line was made to lean
  const { ANSWER_SQL } = await import("./worker.mjs");
  assert.equal(db.prepare(ANSWER_SQL).run("en-gutter/g1/p~s1", "c2", "a", 0, 1, "unknown", "unknown").changes, 0);
  assert.equal(db.prepare(ANSWER_SQL).run("en-gutter/g1/p~s2", "c2", "a", 0, 1, "unknown", "unknown").changes, 1);
  assert.equal(db.prepare(ANSWER_SQL).run("en-gutter/g1/p~s1", "c2", "a", 0, DISPLAY_REVISION, "unknown", "unknown").changes, 1);
});

test("/admin/clips stores pictures and a letter key's JSON map, and nothing else", async () => {
  const put = [];
  const e2 = { ...env, CLIPS: { put: async (k, _b, o) => put.push([k, o.httpMetadata.contentType]) } };
  const send = (key, type) => worker.fetch(new Request("https://check.usnewsmap.com/admin/clips/" + key, { method: "PUT", body: "x", headers: { authorization: "Bearer secret-admin", "content-type": type } }), e2, {});
  assert.equal((await send("de-read/s/key-v1/p.json", "application/json")).status, 200);
  assert.equal((await send("de-read/s/key-v1/p.jpg", "image/jpeg")).status, 200);
  assert.equal((await send("de-read/s/x.html", "text/html")).status, 400);
  assert.equal((await send("de-read/s/x.svg", "image/svg+xml")).status, 400);
  assert.deepEqual(put, [["de-read/s/key-v1/p.json", "application/json"], ["de-read/s/key-v1/p.jpg", "image/jpeg"]]);
});

// ---------- bad crop ----------

test("every task kind takes bad crop; a word where it has two thirds settles as bad_crop, is held and keeps its answers", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('en-gutter/g1/p~s1', 'en-gutter', 'g1', ?), ('chr/s/1', 'chr', 's', ?), ('chr/s/2', 'chr', 's', ?), ('de/s/1', 'de', 's', ?)")
    .run(JSON.stringify(gutterBody()), JSON.stringify({ page: "p1", a: "x", b: "y", line: "chr/s/lines/p1.jpg", word: "chr/s/words/p1~1.jpg" }), JSON.stringify({ page: "p1", a: "x", b: "y" }),
      JSON.stringify({ page: "p2", a: "x", b: "y", private: { a_is: "loc", b_is: "xiaomi" } }));
  const post = async (who, task, choice) => worker.fetch(new Request("https://check.usnewsmap.com/api/answers", { method: "POST", headers: { authorization: "Bearer " + (await signSession(env.SESSION_KEY, who)) }, body: JSON.stringify({ task, choice, display: DISPLAY_REVISION }) }), E, {});
  const row = (id) => ({ ...db.prepare("SELECT n, settled, outcome, held, hold_reason FROM tasks WHERE id = ?").get(id) });
  for (const id of ["en-gutter/g1/p~s1", "chr/s/1", "de/s/1"]) {
    assert.equal((await post("c1", id, "badcrop")).status, 200, id);
    assert.equal((await post("c2", id, "a")).status, 200, id);
    assert.deepEqual(row(id), { n: 2, settled: 0, outcome: null, held: 0, hold_reason: null }, "one bad crop settles nothing");
    assert.equal((await post("c3", id, "badcrop")).status, 200, id);
    assert.deepEqual(row(id), { n: 3, settled: 1, outcome: "bad_crop", held: 1, hold_reason: "bad_crop" }, id);
    assert.equal(db.prepare("SELECT COUNT(*) AS k FROM answers WHERE task_id = ?").get(id).k, 3, "the answers stay");
    assert.equal((await post("c4", id, "a")).status, 409, "a bad crop takes no more answers");
  }
  // bad crop never makes a reading win: two readers and one bad crop settle on the reading, and the task is not held
  for (const [who, choice] of [["c1", "a"], ["c2", "badcrop"], ["c3", "a"]]) assert.equal((await post(who, "chr/s/2", choice)).status, 200);
  assert.deepEqual(row("chr/s/2"), { n: 3, settled: 1, outcome: "a", held: 0, hold_reason: null });
  // a held bad crop is not served
  const tok = await signSession(env.SESSION_KEY, "fresh");
  const next = async (l) => (await (await worker.fetch(new Request(`https://check.usnewsmap.com/api/next?lang=${l}`, { headers: { authorization: "Bearer " + tok } }), E, {})).json()).task;
  assert.equal(await next("en-gutter"), null);
  assert.equal(await next("de"), null);
  // an unknown choice is still refused
  assert.equal((await post("c9", "chr/s/2", "bad_crop")).status, 400);
});

test("the export counts bad crop answers and names a bad_crop task's held reason and clips", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('chr/s/1', 'chr', 's', ?), ('chr/s/2', 'chr', 's', ?)")
    .run(JSON.stringify({ page: "p1", a: "x", b: "y", line: "chr/s/lines/p1.jpg", word: "chr/s/words/p1~1.jpg" }), JSON.stringify({ page: "p1", a: "x", b: "y", line: "chr/s/lines/p1.jpg", word: "chr/s/words/p1~2.jpg" }));
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('en-gutter/g1/p~s1', 'en-gutter', 'g1', ?)").run(JSON.stringify(gutterBody()));
  const post = async (who, task, choice) => worker.fetch(new Request("https://check.usnewsmap.com/api/answers", { method: "POST", headers: { authorization: "Bearer " + (await signSession(env.SESSION_KEY, who)) }, body: JSON.stringify({ task, choice }) }), E, {});
  for (const [who, choice] of [["c1", "badcrop"], ["c2", "badcrop"], ["c3", "b"]]) { await post(who, "chr/s/1", choice); await post(who, "en-gutter/g1/p~s1", choice); }
  for (const [who, choice] of [["c1", "a"], ["c2", "badcrop"]]) await post(who, "chr/s/2", choice);
  const exported = async (l) => (await (await worker.fetch(new Request(`https://check.usnewsmap.com/api/export?lang=${l}`), E, {})).text()).trim().split("\n").map((x) => JSON.parse(x));
  const [bad, open] = await exported("chr");
  assert.deepEqual(bad.counts, { a: 0, b: 1, neither: 0, unsure: 0, notext: 0, badcrop: 2 });
  assert.deepEqual([bad.settled, bad.outcome, bad.held, bad.hold_reason], [true, "bad_crop", true, "bad_crop"]);
  assert.deepEqual(bad.clips, { line: "chr/s/lines/p1.jpg", word: "chr/s/words/p1~1.jpg" });
  assert.equal(Object.values(bad.font_counts).reduce((x, y) => x + y, 0), 3, "font_counts add up to the counts' total");
  assert.deepEqual([open.counts.badcrop, open.settled, "clips" in open, "held" in open], [1, false, false, false]);
  const [g] = await exported("en-gutter");
  assert.deepEqual([g.outcome, g.hold_reason, g.clips, g.counts.badcrop], ["bad_crop", "bad_crop", { crop: "en-gutter/g1/crops/p_s1.jpg" }, 2]);
  assert.deepEqual(g.line, { x: 0.5, y0: 0.1, y1: 0.9 }, "a gutter task's line is still its geometry");
  // a bad_crop hold is released like any hold; marking it sets its answers aside and withdraws the outcome as for any settled word
  assert.deepEqual((await (await adminCall(DB, "/admin/confusable", { action: "mark", reason: "merged_line", tasks: ["chr/s/1"] })).json()).changed, ["chr/s/1"]);
  const [marked] = await exported("chr");
  assert.deepEqual([marked.outcome_withdrawn, marked.excluded_counts.badcrop, marked.counts.badcrop, "hold_reason" in marked], ["bad_crop", 2, 0, false]);
  // the dump carries the badcrop answers as they are
  const DBdump = { prepare: (sql) => DB.prepare(sql), batch: (st) => DB.batch(st) };
  const dump = (await (await worker.fetch(new Request("https://check.usnewsmap.com/admin/dump", { headers: { authorization: "Bearer secret-admin" } }), { ...env, DB: DBdump }, {})).text()).trim().split("\n").map((x) => JSON.parse(x));
  assert.equal(dump.filter((d) => d.row.choice === "badcrop").length, 5);
  assert.equal(dump.find((d) => d.table === "tasks" && d.row.id === "en-gutter/g1/p~s1").row.outcome, "bad_crop");
});

test("a reopened confusable_display word that settles as bad_crop is held as a marked word, with no hold_reason", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  db.prepare("INSERT INTO tasks (id, lang, set_name, body, confusable_display, held) VALUES ('chr/s/1', 'chr', 's', '{}', 1, 0)").run();
  const post = async (who, choice) => worker.fetch(new Request("https://check.usnewsmap.com/api/answers", { method: "POST", headers: { authorization: "Bearer " + (await signSession(env.SESSION_KEY, who)) }, body: JSON.stringify({ task: "chr/s/1", choice, display: DISPLAY_REVISION }) }), E, {});
  for (const c of ["c1", "c2", "c3"]) assert.equal((await post(c, "badcrop")).status, 200);
  assert.deepEqual({ ...db.prepare("SELECT settled, outcome, held, hold_reason FROM tasks").get() }, { settled: 1, outcome: "bad_crop", held: 1, hold_reason: null });
});

test("the page offers Bad crop on every task kind, on key 6, with a line of help", () => {
  const app = readFileSync(new URL("./public/app.js", import.meta.url), "utf8");
  const html = readFileSync(new URL("./public/index.html", import.meta.url), "utf8");
  assert.match(html, /<button class="small" id="badcrop" type="button" disabled>Bad crop \(6\)<\/button>/);
  const pickHelp = "Pick Bad crop if the box shows more than one line, cuts off the word, or marks the wrong thing.";
  assert.ok(html.includes(`<p class="how hint" id="badcrop-help">${pickHelp}</p>`));
  assert.ok(app.includes(`const BADCROP_HELP = "${pickHelp}";`), "the page's help and the script's agree");
  // a gutter task gets its own help: its crop holds many lines, and a line across print is a No
  assert.match(app, /if \(task\) \$\("badcrop-help"\)\.textContent = isGutter\(task\) \? GUTTER_BADCROP_HELP : isCover\(task\) \? COVER_BADCROP_HELP : isBoxes\(task\) \? BOXES_BADCROP_HELP : BADCROP_HELP;/);
  assert.match(app, /const GUTTER_BADCROP_HELP = "[^"]*A line that crosses print is a No, not a bad crop\.";/);
  assert.match(app, /\$\("badcrop"\)\.addEventListener\("click", \(\) => choose\("badcrop"\)\);/);
  assert.match(app, /else if \(e\.key === "6"\) choose\("badcrop"\);/);
  assert.match(app, /\$\("badcrop"\)\.disabled = /);
  // only neither and not text are hidden on a gutter task, and choose() refuses only those there
  assert.match(app, /\$\("neither"\)\.hidden = !!task && !isPick\(task\);\n  \$\("notext"\)\.hidden = isGutter\(task\);/);
  assert.match(app, /if \(isGutter\(task\) && \(choice === "neither" \|\| choice === "notext"\)\) return;/);
});

// ---------- suggestions (README.md, "Suggestions") ----------

test("a suggestion is trimmed and NFC-normalised, and refused when empty, too long, or with a control character or line break", () => {
  assert.equal(cleanSuggestion("  ש\u05B8\u05C1  "), "ש\u05B8\u05C1");
  assert.equal(cleanSuggestion("e\u0301"), "\u00e9", "decomposed input is composed");
  assert.equal(cleanSuggestion("x".repeat(SUGGEST_MAX)).length, SUGGEST_MAX);
  assert.equal(cleanSuggestion("x".repeat(SUGGEST_MAX + 1)), null);
  // code points, not UTF-16 units: 200 astral letters are allowed, 201 are not
  assert.equal(cleanSuggestion("\u{1F600}".repeat(SUGGEST_MAX)).length, SUGGEST_MAX * 2);
  assert.equal(cleanSuggestion("\u{1F600}".repeat(SUGGEST_MAX + 1)), null);
  for (const bad of ["", "   ", "a\nb", "a\tb", "a\u0000", "a\u2028b", "a\u2029b", 5, null, undefined]) assert.equal(cleanSuggestion(bad), null, JSON.stringify(bad));
  // a right-to-left mark is a format character, not a control: Yiddish and Hebrew keep it
  assert.equal(cleanSuggestion("\u200Fשלום"), "\u200Fשלום");
});

test("POST /api/suggestions needs a session, a task that exists and a valid text, and an upsert keeps one row per volunteer", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('yi/s/1', 'yi', 's', ?)").run(JSON.stringify({ page: "p", a: "x", b: "y" }));
  const post = async (who, body, auth) => worker.fetch(new Request("https://check.usnewsmap.com/api/suggestions", {
    method: "POST", headers: { authorization: auth ?? "Bearer " + (await signSession(env.SESSION_KEY, who)) }, body: typeof body === "string" ? body : JSON.stringify(body),
  }), E, {});
  assert.equal((await post(null, { task: "yi/s/1", text: "שלום" }, "")).status, 401, "no session");
  assert.equal((await post("v1", { task: "yi/s/1", text: "שלום" }, "Bearer forged")).status, 401, "a bad session");
  assert.equal((await post("v1", "not json")).status, 400);
  assert.equal((await post("v1", "null")).status, 400, "a JSON null is a bad request, not a crash");
  assert.equal((await post("v1", { task: "yi/s/1" })).status, 400, "no text");
  assert.equal((await post("v1", { task: "yi/s/1", text: "a\nb" })).status, 400, "a line break");
  assert.equal((await post("v1", { task: "yi/s/1", text: "x".repeat(SUGGEST_MAX + 1) })).status, 400, "too long");
  assert.equal((await post("v1", { task: "yi/s/9", text: "שלום" })).status, 404, "no such task");
  assert.equal((await post("v1", { task: 7, text: "שלום" })).status, 400);
  assert.equal(db.prepare("SELECT COUNT(*) AS k FROM suggestions").get().k, 0, "refused texts store nothing");
  assert.equal((await post("v1", { task: "yi/s/1", text: " שלום " })).status, 200);
  assert.equal((await post("v1", { task: "yi/s/1", text: "שלום עליכם" })).status, 200, "a second one replaces the first");
  assert.equal((await post("v2", { task: "yi/s/1", text: "שלום" })).status, 200, "another volunteer adds a row");
  const rows = db.prepare("SELECT task_id, contributor, text FROM suggestions ORDER BY contributor").all().map((r) => ({ ...r }));
  assert.equal(rows.length, 2);
  assert.equal(rows[0].text, "שלום עליכם");
  assert.equal(rows[1].text, "שלום");
  // 200 supplementary letters written with JSON escapes (12 bytes each) are within the body limit
  const escaped = JSON.stringify({ task: "yi/s/1", text: "\u{1F600}".repeat(SUGGEST_MAX) }).replace(/[\u{10000}-\u{10FFFF}]/gu, (c) => c.split("").map((u) => "\\u" + u.charCodeAt(0).toString(16)).join(""));
  assert.ok(escaped.length > 2048);
  assert.equal((await post("v1", escaped)).status, 200, "a 200-character text escaped as JSON is accepted");
});

test("suggestions are rate limited like answers", async () => {
  const { DB } = await sqliteD1();
  const E = { ...env, DB, ANSWER_LIMIT: { limit: async () => ({ success: false }) } };
  const r = await worker.fetch(new Request("https://check.usnewsmap.com/api/suggestions", {
    method: "POST", headers: { authorization: "Bearer " + (await signSession(env.SESSION_KEY, "v1")) }, body: JSON.stringify({ task: "yi/s/1", text: "שלום" }),
  }), E, {});
  assert.equal(r.status, 429);
});

test("suggestions never settle a word, change its counts or answers, and never make it held or marked", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('yi/s/1', 'yi', 's', ?)").run(JSON.stringify({ page: "p", a: "x", b: "y" }));
  const post = async (path, who, body) => worker.fetch(new Request("https://check.usnewsmap.com" + path, { method: "POST", headers: { authorization: "Bearer " + (await signSession(env.SESSION_KEY, who)) }, body: JSON.stringify(body) }), E, {});
  const row = () => ({ ...db.prepare("SELECT n, settled, outcome, held, hold_reason, confusable_display, mark_reason FROM tasks WHERE id = 'yi/s/1'").get() });
  for (let i = 0; i < 9; i++) assert.equal((await post("/api/suggestions", "s" + i, { task: "yi/s/1", text: "שלום" })).status, 200);
  assert.deepEqual(row(), { n: 0, settled: 0, outcome: null, held: 0, hold_reason: null, confusable_display: 0, mark_reason: null }, "nine suggestions and no answer");
  // two answers and nine suggestions: still two answers, so no settle
  assert.equal((await post("/api/answers", "c1", { task: "yi/s/1", choice: "neither", display: DISPLAY_REVISION })).status, 200);
  assert.equal((await post("/api/answers", "c2", { task: "yi/s/1", choice: "neither", display: DISPLAY_REVISION })).status, 200);
  assert.deepEqual(row(), { n: 2, settled: 0, outcome: null, held: 0, hold_reason: null, confusable_display: 0, mark_reason: null });
  // the third answer settles it on the answers alone (neither: three of three), however many suggestions there are
  assert.equal((await post("/api/answers", "c3", { task: "yi/s/1", choice: "neither", display: DISPLAY_REVISION })).status, 200);
  assert.deepEqual(row(), { n: 3, settled: 1, outcome: "neither", held: 0, hold_reason: null, confusable_display: 0, mark_reason: null });
  assert.equal(db.prepare("SELECT COUNT(*) AS k FROM answers WHERE task_id = 'yi/s/1'").get().k, 3, "the suggestions are not answers");
  // a suggestion on a settled word is kept too, and changes nothing
  assert.equal((await post("/api/suggestions", "s0", { task: "yi/s/1", text: "שלום עליכם" })).status, 200);
  assert.deepEqual(row(), { n: 3, settled: 1, outcome: "neither", held: 0, hold_reason: null, confusable_display: 0, mark_reason: null });
  // and a suggestion never takes an answer's place for the three-of-three rule: a word with two neither answers and suggestions
  // from everyone else is not settled
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('yi/s/2', 'yi', 's', ?)").run(JSON.stringify({ page: "p", a: "x", b: "y" }));
  for (let i = 0; i < 5; i++) await post("/api/suggestions", "t" + i, { task: "yi/s/2", text: "שלום" });
  await post("/api/answers", "c1", { task: "yi/s/2", choice: "a", display: DISPLAY_REVISION });
  await post("/api/answers", "c2", { task: "yi/s/2", choice: "a", display: DISPLAY_REVISION });
  assert.deepEqual({ ...db.prepare("SELECT n, settled FROM tasks WHERE id = 'yi/s/2'").get() }, { n: 2, settled: 0 });
});

test("the export lists each word's suggestions as text only, and the admin dump keeps the table", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('yi/s/1', 'yi', 's', ?), ('yi/s/2', 'yi', 's', ?), ('chr/s/1', 'chr', 's', ?)").run(
    JSON.stringify({ page: "p", a: "x", b: "y" }), JSON.stringify({ page: "p", a: "x", b: "y" }), JSON.stringify({ page: "p", a: "x", b: "y" }));
  const put = async (who, task, text) => worker.fetch(new Request("https://check.usnewsmap.com/api/suggestions", { method: "POST", headers: { authorization: "Bearer " + (await signSession(env.SESSION_KEY, who)) }, body: JSON.stringify({ task, text }) }), E, {});
  await put("v1", "yi/s/1", "שלום");
  await put("v2", "yi/s/1", "שלום עליכם");
  await put("v1", "yi/s/1", "שלום עליכם!");
  await put("v3", "chr/s/1", "ᏣᎳ");
  const exp = (await (await worker.fetch(new Request("https://check.usnewsmap.com/api/export?lang=yi"), E, {})).text());
  const lines = exp.trim().split("\n").map((l) => JSON.parse(l));
  const byId = Object.fromEntries(lines.map((r) => [r.id, r]));
  assert.equal(byId["yi/s/1"].suggestions.length, 2);
  assert.ok(byId["yi/s/1"].suggestions.includes("שלום עליכם!"));
  assert.ok(byId["yi/s/1"].suggestions.includes("שלום עליכם"));
  assert.deepEqual(byId["yi/s/2"].suggestions, [], "a word with none has an empty list");
  assert.ok(!exp.includes("v1") && !exp.includes("v2"), "no contributor ids in the export");
  assert.equal(byId["yi/s/1"].counts.a + byId["yi/s/1"].counts.neither, 0, "suggestions are not counted");
  assert.equal(byId["yi/s/1"].settled, false);
  // the chr export never shows yi's suggestions
  const chr = (await (await worker.fetch(new Request("https://check.usnewsmap.com/api/export?lang=chr"), E, {})).text()).trim().split("\n").map((l) => JSON.parse(l));
  assert.deepEqual(chr[0].suggestions, ["ᏣᎳ"]);
  // the admin dump has every suggestion row, with its contributor, like the answers tables
  const dump = (await (await worker.fetch(new Request("https://check.usnewsmap.com/admin/dump", { headers: { authorization: "Bearer secret-admin" } }), E, {})).text()).trim().split("\n").map((x) => JSON.parse(x));
  assert.equal(dump.filter((d) => d.table === "suggestions").length, 3, "two rows for yi/s/1 (one replaced) and one for chr");
  assert.equal(dump.filter((d) => d.table === "suggestions" && d.row.contributor === "v1").length, 1);
});

test("migration 0007 only adds a table: the answers and set-aside answers it finds are untouched", async () => {
  const { DatabaseSync } = await import("node:sqlite");
  const db = new DatabaseSync(":memory:");
  // the schema as it was before this migration: schema.sql without its suggestions block (the last thing in the file)
  const before = readFileSync(new URL("./schema.sql", import.meta.url), "utf8");
  db.exec(before.slice(0, before.indexOf("-- What volunteers")));
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('t', 'yi', 's', '{}')").run();
  db.prepare("INSERT INTO answers (task_id, contributor, choice, at) VALUES ('t', 'c', 'a', 1)").run();
  db.exec(readFileSync(new URL("./migrations/0007-suggestions.sql", import.meta.url), "utf8"));
  db.exec(readFileSync(new URL("./migrations/0007-suggestions.sql", import.meta.url), "utf8"));
  assert.deepEqual({ ...db.prepare("SELECT task_id, contributor, choice, at FROM answers").get() }, { task_id: "t", contributor: "c", choice: "a", at: 1 });
  db.prepare("INSERT INTO suggestions (task_id, contributor, text, at) VALUES ('t', 'c', 'שלום', 1)").run();
  assert.throws(() => db.prepare("INSERT INTO suggestions (task_id, contributor, text, at) VALUES ('t', 'c', 'b', 2)").run(), /UNIQUE|constraint/i, "one row per volunteer and word");
});

test("the page sends a suggestion only after Neither, in a box that keeps the answer line, and its keys don't fire in the box", () => {
  const app = readFileSync(new URL("./public/app.js", import.meta.url), "utf8");
  assert.equal(Number(app.match(/const SUGGEST_MAX = (\d+);/)[1]), SUGGEST_MAX);
  assert.match(app, /"What does it say\? \(optional\)"/);
  assert.match(app, /input\.dir|dir: "auto"/);
  assert.match(app, /lang, autocomplete: "off"/, "the box takes the language's code");
  assert.match(app, /if \(e\.target && e\.target\.id === "suggest-text"\) return;/);
  assert.match(app, /authed\("\/api\/suggestions"/);
  assert.match(app, /const holds = choice === "neither" && isPick\(task\);/);
  assert.match(app, /if \(holds\) \{ suggestFor = id; suggestOpening = \{\}; suggestDraft = ""; render\(\); const box = \$\("suggest-text"\); if \(box\) box\.focus\(\); return; \}/);
  assert.match(app, /if \(suggestOpening === opening\) moveOnFromSuggestion\(id\);/, "a save finishing after its box closed moves on nothing");
  assert.match(app, /if \(!holds\) \{ history\.push\(\{ task, choice \}\);/, "history gets the word once, not while the box is open");
  assert.doesNotMatch(app, /maxLength: SUGGEST_MAX/, "no native cap: it counts UTF-16 units");
  assert.match(app, /if \(e\.key === "Enter" && !e\.isComposing\)/);
  // the answer body is unchanged (see the test above)
  assert.match(app, /JSON\.stringify\(\{ task: task\.id, choice, display: DISPLAY, font: fontState\(task\), names_shown: namesState\(task\), \.\.\.\(isBoxes\(task\) && choice === "a" \? \{ boxes: drawings\.get\(task\.id\) \} : \{\}\) \}\)/);
});

// ---------- cover tasks: is any of a block missing from our reading? ----------

const coverBody = (extra = {}) => ({ kind: "cover", page: "sn1/1876-10-08/ed-1/seq-7", source: "https://example.test/p", pageview: "en-cover/c1/pages/p.jpg",
  block: "en-cover/c1/blocks/p_b1c0.jpg", box: [0.2, 0.3, 0.2, 0.2], block_box: [1000, 2000, 2000, 3500], text: "the quick\nbrown fox",
  private: { strata: { decade: 1870 }, measure: { ratio: 0.12, ratio_band: "low", seed: "known-miss", loc_words: 40, ours_words: 4 }, ...extra } });

test("a cover task takes yes, no, not text and can't tell, refuses neither, and never serves or exports what the build measured", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  const load = await adminCall(DB, "/admin/tasks", null, [{ id: "en-cover/c1/p~b1c0", lang: "en-cover", set: "c1", ...coverBody() }].map((t) => JSON.stringify(t)).join("\n"));
  assert.equal(load.status, 200);
  const token = await signSession(env.SESSION_KEY, "viewer");
  const next = (await (await worker.fetch(new Request("https://check.usnewsmap.com/api/next?lang=en-cover", { headers: { authorization: "Bearer " + token } }), E, {})).json()).task;
  assert.deepEqual([next.kind, next.text, next.block, next.pageview], ["cover", "the quick\nbrown fox", "en-cover/c1/blocks/p_b1c0.jpg", "en-cover/c1/pages/p.jpg"]);
  for (const secret of ["private", "measure", "known-miss", "ratio"]) assert.equal(JSON.stringify(next).includes(secret), false, secret);
  const post = async (who, choice) => worker.fetch(new Request("https://check.usnewsmap.com/api/answers", { method: "POST", headers: { authorization: "Bearer " + (await signSession(env.SESSION_KEY, who)) }, body: JSON.stringify({ task: "en-cover/c1/p~b1c0", choice }) }), E, {});
  const r = await post("c0", "neither");
  assert.equal(r.status, 400);
  assert.match((await r.json()).error, /yes, no, not text or can't tell/);
  assert.equal(db.prepare("SELECT COUNT(*) AS k FROM answers").get().k, 0, "a refused answer is not stored");
  const exported = async () => (await (await worker.fetch(new Request("https://check.usnewsmap.com/api/export?lang=en-cover"), E, {})).text()).trim().split("\n").map((l) => JSON.parse(l));
  for (const [who, choice] of [["c1", "b"], ["c2", "notext"]]) assert.equal((await post(who, choice)).status, 200, choice);
  let [row] = await exported();
  assert.deepEqual([row.kind, row.text, row.block_box, row.strata, row.settled], ["cover", "the quick\nbrown fox", [1000, 2000, 2000, 3500], { decade: 1870 }, false]);
  assert.equal((await post("c3", "b")).status, 200);
  [row] = await exported();
  assert.deepEqual([row.settled, row.outcome], [true, "b"]);
  assert.equal(JSON.stringify(row).includes("known-miss"), false, "the build's measure stays out once settled too");
  assert.equal(JSON.stringify(row).includes("ratio"), false);
  assert.equal((await post("c4", "a")).status, 409, "a settled blind task takes no more answers");
});

// A D1 stand-in over node:sqlite, for routes that only read and write with prepare().bind().first() / all() / run().
function d1(db) {
  const st = (sql, args = []) => ({
    bind: (...a) => st(sql, a),
    first: async () => db.prepare(sql).get(...args) ?? null,
    all: async () => ({ results: db.prepare(sql).all(...args) }),
    run: async () => ({ meta: { changes: Number(db.prepare(sql).run(...args).changes) } }),
  });
  return { prepare: (sql) => st(sql) };
}

test("/api/papers lists a language's newspapers, most open words first, named from a label, with their letter-key maps", async () => {
  const { DatabaseSync } = await import("node:sqlite");
  const db = new DatabaseSync(":memory:");
  db.exec(readFileSync(new URL("./schema.sql", import.meta.url), "utf8"));
  const add = (id, page, label, extra = {}, cols = "") => db.prepare(`INSERT INTO tasks (id, lang, set_name, body${cols ? ", " + cols : ""}) VALUES (?, 'de', 's', ?${cols ? ", 1" : ""})`).run(id, JSON.stringify({ page, label, ...extra }));
  add("de/s/1", "sn84027101/1881-01-25/ed-1/seq-7", "Luxemburger Gazette, 25 January 1881, page 7", { key: "de/s/k/a.json" });
  add("de/s/2", "sn84027101/1894-03-06/ed-1/seq-8", "Luxemburger Gazette, 6 March 1894, page 8", { key: "de/s/k/b.json" });
  add("de/s/3", "sn84027101/1894-03-06/ed-1/seq-8", "Luxemburger Gazette, 6 March 1894, page 8", { key: "de/s/k/b.json" });
  add("de/s/4", "sn86064439/1914-02-06/ed-1/seq-1", "Süd California Deutsche Zeitung, 6 February 1914, page 1");
  add("de/s/5", "sn86064439/1914-02-06/ed-1/seq-1", "Süd California Deutsche Zeitung, 6 February 1914, page 1", {}, "settled");
  add("de/s/6", "reichsanzeiger", "Deutscher Reichsanzeiger");
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('en/s/1', 'en', 's', ?)").run(JSON.stringify({ page: "sn1/2/ed-1/seq-1", label: "X, 1 May 1900, page 1" }));
  const res = await worker.fetch(new Request("https://check.usnewsmap.com/api/papers?lang=de"), { ...env, DB: d1(db) }, {});
  assert.equal(res.status, 200);
  assert.deepEqual(await res.json(), [
    { paper: "sn84027101", name: "Luxemburger Gazette", open: 3, tasks: 3, keys: ["de/s/k/a.json", "de/s/k/b.json"] },
    { paper: "reichsanzeiger", name: "Deutscher Reichsanzeiger", open: 1, tasks: 1, keys: [] },
    { paper: "sn86064439", name: "Süd California Deutsche Zeitung", open: 1, tasks: 2, keys: [] },
  ]);
});

test("/api/next with paper serves only that newspaper's words, and refuses a paper that isn't a title id", async () => {
  const { DatabaseSync } = await import("node:sqlite");
  const db = new DatabaseSync(":memory:");
  db.exec(readFileSync(new URL("./schema.sql", import.meta.url), "utf8"));
  for (const [id, page] of [["de/s/1", "sn1/1900-01-01/ed-1/seq-1"], ["de/s/2", "sn2/1900-01-01/ed-1/seq-1"], ["de/s/3", "sn22/1900-01-01/ed-1/seq-1"]]) {
    db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES (?, 'de', 's', ?)").run(id, JSON.stringify({ page }));
  }
  const token = await signSession(env.SESSION_KEY, "c1");
  const next = async (q) => worker.fetch(new Request("https://check.usnewsmap.com/api/next?lang=de" + q, { headers: { authorization: "Bearer " + token } }), { ...env, DB: d1(db) }, {});
  for (let i = 0; i < 5; i++) assert.equal((await (await next("&paper=sn2")).json()).task.id, "de/s/2", "sn2 is not sn22");
  assert.equal((await (await next("&paper=sn2&skip=de/s/2")).json()).task, null);
  assert.ok(["de/s/1", "de/s/2", "de/s/3"].includes((await (await next("")).json()).task.id));
  assert.equal((await next("&paper=sn2'--")).status, 400);
});

test("a paper's name is its label without the date and page", async () => {
  const { paperName } = await import("./worker.mjs");
  assert.equal(paperName("Süd California Deutsche Zeitung, 23 October 1908, page 3", "sn86064439"), "Süd California Deutsche Zeitung");
  assert.equal(paperName("Der Morgen Zshurnal, 1 May 1920, page 12", "x"), "Der Morgen Zshurnal");
  assert.equal(paperName(null, "sn1"), "sn1");
  assert.equal(paperName("Plain name", "sn1"), "Plain name");
});

// ---------- notes (README.md, "Notes") ----------

test("a note keeps line breaks, normalises them, and refuses control characters, empty and too long text", () => {
  assert.equal(cleanNote("  one\ntwo  "), "one\ntwo");
  assert.equal(cleanNote("a\r\nb\rc"), "a\nb\nc", "CRLF and CR become LF");
  assert.equal(cleanNote("a\n\n\n\n\nb"), "a\n\nb", "three or more line breaks become two");
  assert.equal(cleanNote("e\u0301"), "\u00e9", "decomposed input is composed");
  assert.equal(cleanNote("\u200Fשלום"), "\u200Fשלום", "a right-to-left mark is kept");
  assert.equal(cleanNote("x".repeat(NOTE_MAX)).length, NOTE_MAX);
  assert.equal(cleanNote("x".repeat(NOTE_MAX + 1)), null);
  assert.equal(cleanNote("\u{1F600}".repeat(NOTE_MAX)).length, NOTE_MAX * 2, "code points, not UTF-16 units");
  assert.equal(cleanNote("\u{1F600}".repeat(NOTE_MAX + 1)), null);
  for (const bad of ["", "   ", "\n\n", "a\tb", "a\u0000", "a\u001Fb", "a\u007Fb", "a\u2028b", "a\u2029b", 5, null, undefined]) assert.equal(cleanNote(bad), null, JSON.stringify(bad));
});

test("POST /api/notes needs a session, a task that exists and a valid text, and an upsert keeps one row per volunteer", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('yi/s/1', 'yi', 's', ?)").run(JSON.stringify({ page: "p", a: "x", b: "y" }));
  const post = async (who, body, auth) => worker.fetch(new Request("https://check.usnewsmap.com/api/notes", {
    method: "POST", headers: { authorization: auth ?? "Bearer " + (await signSession(env.SESSION_KEY, who)) }, body: typeof body === "string" ? body : JSON.stringify(body),
  }), E, {});
  assert.equal((await post(null, { task: "yi/s/1", text: "x" }, "")).status, 401, "no session");
  assert.equal((await post("v1", "not json")).status, 400);
  assert.equal((await post("v1", "null")).status, 400);
  assert.equal((await post("v1", { task: "yi/s/1" })).status, 400, "no text");
  assert.equal((await post("v1", { task: "yi/s/1", text: "a\u0000b" })).status, 400, "a control character");
  assert.equal((await post("v1", { task: "yi/s/1", text: "x".repeat(NOTE_MAX + 1) })).status, 400, "too long");
  assert.equal((await post("v1", { task: "yi/s/9", text: "hello" })).status, 404, "no such task");
  assert.equal((await post("v1", { task: 7, text: "hello" })).status, 400);
  assert.equal(db.prepare("SELECT COUNT(*) AS k FROM notes").get().k, 0, "refused texts store nothing");
  assert.equal((await post("v1", { task: "yi/s/1", text: " first\r\nline two " })).status, 200);
  assert.equal((await post("v1", { task: "yi/s/1", text: "I or J?\nOne letter in Fraktur." })).status, 200, "a second one replaces the first");
  assert.equal((await post("v2", { task: "yi/s/1", text: "the serif is faint" })).status, 200, "another volunteer adds a row");
  const rows = db.prepare("SELECT contributor, text FROM notes ORDER BY contributor").all().map((r) => ({ ...r }));
  assert.equal(rows.length, 2);
  assert.equal(rows[0].text, "I or J?\nOne letter in Fraktur.");
  assert.equal(rows[1].text, "the serif is faint");
  // 1000 supplementary letters written with JSON escapes (12 bytes each) are within the body limit
  const escaped = JSON.stringify({ task: "yi/s/1", text: "\u{1F600}".repeat(NOTE_MAX) }).replace(/[\u{10000}-\u{10FFFF}]/gu, (c) => c.split("").map((u) => "\\u" + u.charCodeAt(0).toString(16)).join(""));
  assert.ok(escaped.length > 4096);
  assert.equal((await post("v1", escaped)).status, 200, "a 1000-character text escaped as JSON is accepted");
  // rate limited like answers
  const limited = await worker.fetch(new Request("https://check.usnewsmap.com/api/notes", {
    method: "POST", headers: { authorization: "Bearer " + (await signSession(env.SESSION_KEY, "v1")) }, body: JSON.stringify({ task: "yi/s/1", text: "x" }),
  }), { ...E, ANSWER_LIMIT: { limit: async () => ({ success: false }) } }, {});
  assert.equal(limited.status, 429);
});

test("notes never settle a word or touch its answers, and a settled or held word takes them", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('yi/s/1', 'yi', 's', ?)").run(JSON.stringify({ page: "p", a: "x", b: "y" }));
  const note = async (who, text) => worker.fetch(new Request("https://check.usnewsmap.com/api/notes", { method: "POST", headers: { authorization: "Bearer " + (await signSession(env.SESSION_KEY, who)) }, body: JSON.stringify({ task: "yi/s/1", text }) }), E, {});
  for (let i = 0; i < 9; i++) assert.equal((await note("n" + i, "note " + i)).status, 200);
  const row = () => ({ ...db.prepare("SELECT n, settled, outcome, held FROM tasks WHERE id = 'yi/s/1'").get() });
  assert.deepEqual(row(), { n: 0, settled: 0, outcome: null, held: 0 }, "nine notes and no answer");
  assert.equal(db.prepare("SELECT COUNT(*) AS k FROM answers").get().k, 0);
  db.prepare("UPDATE tasks SET held = 1 WHERE id = 'yi/s/1'").run();
  assert.equal((await note("n0", "still fine")).status, 200, "a held word takes a note");
  db.prepare("UPDATE tasks SET held = 0, settled = 1, outcome = 'a' WHERE id = 'yi/s/1'").run();
  assert.equal((await note("n1", "settled too")).status, 200, "a settled word takes a note");
  assert.deepEqual(row(), { n: 0, settled: 1, outcome: "a", held: 0 }, "nothing but the notes table changed");
});

test("the export lists each word's notes as text only, oldest first, and the admin dump keeps the table", async () => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  const body = JSON.stringify({ page: "p", a: "x", b: "y" });
  db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('yi/s/1', 'yi', 's', ?), ('yi/s/2', 'yi', 's', ?), ('chr/s/1', 'chr', 's', ?)").run(body, body, body);
  const put = async (who, task, text) => worker.fetch(new Request("https://check.usnewsmap.com/api/notes", { method: "POST", headers: { authorization: "Bearer " + (await signSession(env.SESSION_KEY, who)) }, body: JSON.stringify({ task, text }) }), E, {});
  await put("v1", "yi/s/1", "first");
  await new Promise((ok) => setTimeout(ok, 5));
  await put("v2", "yi/s/1", "second\nline");
  await put("v3", "chr/s/1", "ᏣᎳ");
  const exp = await (await worker.fetch(new Request("https://check.usnewsmap.com/api/export?lang=yi"), E, {})).text();
  const byId = Object.fromEntries(exp.trim().split("\n").map((l) => JSON.parse(l)).map((r) => [r.id, r]));
  assert.deepEqual(byId["yi/s/1"].notes, ["first", "second\nline"], "oldest first");
  assert.deepEqual(byId["yi/s/2"].notes, [], "a word with none has an empty list");
  assert.ok(!exp.includes("v1") && !exp.includes("v2"), "no contributor ids in the export");
  assert.equal(byId["yi/s/1"].settled, false);
  const chr = (await (await worker.fetch(new Request("https://check.usnewsmap.com/api/export?lang=chr"), E, {})).text()).trim().split("\n").map((l) => JSON.parse(l));
  assert.deepEqual(chr[0].notes, ["ᏣᎳ"]);
  const dump = (await (await worker.fetch(new Request("https://check.usnewsmap.com/admin/dump", { headers: { authorization: "Bearer secret-admin" } }), E, {})).text()).trim().split("\n").map((x) => JSON.parse(x));
  assert.equal(dump.filter((d) => d.table === "notes").length, 3);
  assert.equal(dump.filter((d) => d.table === "notes" && d.row.contributor === "v1").length, 1);
});

test("a database without the notes table gets it on the first note, the export and the dump", async () => {
  const body = JSON.stringify({ page: "p", a: "x", b: "y" });
  const fresh = async () => {
    const s = await sqliteD1();
    s.db.exec("DROP TABLE notes");
    s.db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES ('yi/s/1', 'yi', 's', ?)").run(body);
    return s;
  };
  const has = (db) => db.prepare("SELECT 1 AS x FROM sqlite_master WHERE type = 'table' AND name = 'notes'").get();
  // the first note on a database from before the migration
  let { db, DB } = await fresh();
  let E = { ...env, DB };
  assert.ok(!has(db));
  const r = await worker.fetch(new Request("https://check.usnewsmap.com/api/notes", { method: "POST", headers: { authorization: "Bearer " + (await signSession(env.SESSION_KEY, "v1")) }, body: JSON.stringify({ task: "yi/s/1", text: "hello" }) }), E, {});
  assert.equal(r.status, 200);
  assert.equal(db.prepare("SELECT text FROM notes").get().text, "hello");
  // the export and the dump, before any note was written
  for (const [path, headers] of [["/api/export?lang=yi", {}], ["/admin/dump", { authorization: "Bearer secret-admin" }]]) {
    ({ db, DB } = await fresh()); E = { ...env, DB };
    const res = await worker.fetch(new Request("https://check.usnewsmap.com" + path, { headers }), E, {});
    assert.equal(res.status, 200, path);
    assert.ok(has(db), path);
  }
  // the migration file is the same table, and running it on a database that has the table changes nothing
  const { readFileSync } = await import("node:fs");
  ({ db } = await fresh());
  db.exec(readFileSync(new URL("./migrations/0008-notes.sql", import.meta.url), "utf8"));
  db.exec(NOTES_TABLE_SQL);
  db.exec(readFileSync(new URL("./migrations/0008-notes.sql", import.meta.url), "utf8"));
  assert.ok(has(db));
});

test("the page's note box is for every task kind, keeps the answer, and its keys don't fire in it", () => {
  const app = readFileSync(new URL("./public/app.js", import.meta.url), "utf8");
  const html = readFileSync(new URL("./public/index.html", import.meta.url), "utf8");
  assert.equal(Number(app.match(/const NOTE_MAX = (\d+);/)[1]), NOTE_MAX);
  assert.match(html, /<button class="small" id="note"[^>]*>Add a note \(N\)<\/button>/);
  assert.match(html, /Add a note to tell us anything else\./);
  assert.match(app, /"Your note on this word \(optional\)"/);
  assert.match(app, /id: "note-text", dir: "auto", lang,/);
  assert.match(app, /if \(e\.target && e\.target\.id === "note-text"\) return;/);
  assert.match(app, /e\.key === "Enter" && \(e\.ctrlKey \|\| e\.metaKey\)/, "Ctrl or Cmd+Enter saves; Enter is a newline");
  assert.match(app, /authed\("\/api\/notes"/);
  assert.match(app, /if \(noteOpening === opening && noteFor === id\)/, "a save finishing after the word changed leaves the new screen alone");
  // the box is drawn for gutter, cover and pick tasks
  assert.equal((app.match(/if \(noteFor === t\.id\) card\.appendChild\(noteBox\(t\)\);/g) || []).length, 2);
  assert.match(app, /if \(suggestFor === t\.id\) card\.appendChild\(suggestBox\(t\)\);\s*if \(noteFor === t\.id\)/, "after the suggest box");
  // saving a note sends no answer and moves nowhere
  const send = app.slice(app.indexOf("async function sendNote"), app.indexOf("// An empty box just moves on."));
  assert.doesNotMatch(send, /pending\.push|next\(|choose\(/);
});

test("a language that includes others serves their words too, says each word's language, and the home list folds them in", async () => {
  const { DatabaseSync } = await import("node:sqlite");
  const db = new DatabaseSync(":memory:");
  db.exec(readFileSync(new URL("./schema.sql", import.meta.url), "utf8"));
  const lang = (code, cfg) => db.prepare("INSERT INTO languages (code, config) VALUES (?, ?)").run(code, JSON.stringify({ name: code, ...cfg }));
  lang("de", { includes: ["de-read", "Bad code", "de"] });
  lang("de-read", {});
  lang("sr", {});
  const task = (id, l, extra = "") => db.prepare(`INSERT INTO tasks (id, lang, set_name, body${extra ? ", settled" : ""}) VALUES (?, ?, 's', ?${extra ? ", 1" : ""})`).run(id, l, JSON.stringify({ page: "sn1/1900-01-01/ed-1/seq-1", label: "P, 1 May 1900, page 1", private: { a_is: "x" } }));
  task("de-read/s/1", "de-read");
  task("de/s/1", "de", "settled");
  task("sr/s/1", "sr");
  const token = await signSession(env.SESSION_KEY, "c1");
  const get = (path, auth = true) => worker.fetch(new Request("https://check.usnewsmap.com" + path, auth ? { headers: { authorization: "Bearer " + token } } : {}), { ...env, DB: d1(db) }, {});
  assert.equal((await (await get("/api/next?lang=de")).json()).task, null, "a page from before mix gets only its own language");
  assert.deepEqual((await (await get("/api/papers?lang=de", false)).json()).map((p) => p.tasks), [1]);
  const t = (await (await get("/api/next?mix=1&lang=de")).json()).task;
  assert.equal(t.id, "de-read/s/1");
  assert.equal(t.lang, "de-read");
  assert.equal("private" in t, false, "an included blind task stays blind");
  assert.equal((await (await get("/api/next?lang=de-read")).json()).task.id, "de-read/s/1", "the included language keeps its own page");
  assert.equal((await (await get("/api/next?mix=1&lang=sr&skip=sr/s/1")).json()).task, null, "a language without includes serves only its own");
  const papers = await (await get("/api/papers?mix=1&lang=de", false)).json();
  assert.deepEqual(papers.map((p) => [p.paper, p.open, p.tasks]), [["sn1", 1, 2]]);
  const list = await (await get("/api/languages", false)).json();
  assert.deepEqual(list.map((r) => [r.code, r.tasks, r.settled, r.part_of]), [["de", 2, 1, undefined], ["de-read", 1, 0, "de"], ["sr", 1, 0, undefined]]);
});

test("a whole-line check is served through the English page, and takes answers, only from a page that shows its own rules", async () => {
  const { ANSWER_SQL } = await import("./worker.mjs");
  const { db, DB } = await sqliteD1();
  const lang = (code, cfg) => db.prepare("INSERT INTO languages (code, config) VALUES (?, ?)").run(code, JSON.stringify({ name: code, ...cfg }));
  lang("en", { includes: ["en-read", "en-lines"] });
  lang("en-read", {});
  lang("en-lines", { question: "Which reading matches the whole printed line?" });
  const task = (id, l, n) => db.prepare("INSERT INTO tasks (id, lang, set_name, body, n) VALUES (?, ?, 's', ?, ?)").run(id, l, JSON.stringify({ page: "sn1/1900-01-01/ed-1/seq-1", label: "P, 1 May 1900, page 1", private: { a_is: "x" } }), n);
  task("en-lines/s/1", "en-lines", 2); // nearest to settling, so first in line for a page that may have it
  task("en-read/s/1", "en-read", 0);
  const auth = { authorization: "Bearer " + (await signSession(env.SESSION_KEY, "c1")) };
  const E = { ...env, DB };
  const next = async (q) => (await (await worker.fetch(new Request("https://check.usnewsmap.com/api/next?" + q, { headers: auth }), E, {})).json()).task?.id;
  const answer = async (display) => (await worker.fetch(new Request("https://check.usnewsmap.com/api/answers", { method: "POST", headers: auth, body: JSON.stringify({ task: "en-lines/s/1", choice: "a", display }) }), E, {})).status;
  for (const old of ["", "&display=3", "&display=x"]) {
    assert.equal(await next("lang=en&mix=1" + old), "en-read/s/1", "an older page still gets the other words" + old);
    assert.equal(await next("lang=en&mix=1&paper=sn1&skip=en-read/s/1" + old), undefined);
  }
  assert.equal(await next(`lang=en&mix=1&display=${DISPLAY_REVISION}`), "en-lines/s/1");
  assert.equal(await next("lang=en-lines"), "en-lines/s/1", "its own page still gets it, and is told to reload when it answers");
  for (const display of [undefined, 3]) assert.equal(await answer(display), 426, String(display));
  assert.equal(db.prepare(ANSWER_SQL).run("en-lines/s/1", "c2", "a", 0, 3, "unknown", "unknown").changes, 0, "the statement refuses it too");
  assert.equal(await answer(DISPLAY_REVISION), 200);
  // the page sends its revision with every request for a task
  const app = readFileSync(new URL("./public/app.js", import.meta.url), "utf8");
  assert.match(app, /new URLSearchParams\(\{ lang, display: DISPLAY \}\)/);
});

test("serve_last words come only after every other open word of the page's queue", async () => {
  const { DatabaseSync } = await import("node:sqlite");
  const { lastOf } = await import("./worker.mjs");
  assert.deepEqual(lastOf('{"serve_last": ["it-truth", "x y", 3, "it-truth"]}'), ["it-truth"]);
  assert.deepEqual(lastOf("not json"), []);
  assert.deepEqual(lastOf({}), []);
  const db = new DatabaseSync(":memory:");
  db.exec(readFileSync(new URL("./schema.sql", import.meta.url), "utf8"));
  const lang = (code, cfg) => db.prepare("INSERT INTO languages (code, config) VALUES (?, ?)").run(code, JSON.stringify({ name: code, ...cfg }));
  lang("it", { includes: ["it-truth", "it-other"], serve_last: ["it-truth", "not-included"] });
  lang("it-truth", {});
  lang("it-other", {});
  const task = (id, l, n = 0) => db.prepare("INSERT INTO tasks (id, lang, set_name, body, n) VALUES (?, ?, 's', ?, ?)").run(id, l, JSON.stringify({ page: "sn1/1900-01-01/ed-1/seq-1", label: "P, 1 May 1900, page 1", private: { a_is: "x" } }), n);
  task("it-truth/s/1", "it-truth", 2); // nearer to settling than any other word, and still last
  task("it/s/1", "it");
  task("it-other/s/1", "it-other");
  const token = await signSession(env.SESSION_KEY, "c1");
  const get = (path) => worker.fetch(new Request("https://check.usnewsmap.com" + path, { headers: { authorization: "Bearer " + token } }), { ...env, DB: d1(db) }, {});
  const seen = [];
  for (const skip of ["", "it/s/1", "it/s/1,it-other/s/1"]) seen.push((await (await get(`/api/next?mix=1&lang=it${skip ? "&skip=" + skip : ""}`)).json()).task?.id);
  assert.equal(seen[0] === "it/s/1" || seen[0] === "it-other/s/1", true, "an ordinary word first");
  assert.equal(seen[1], "it-other/s/1");
  assert.equal(seen[2], "it-truth/s/1", "served once nothing else is open for this visitor");
  db.prepare("UPDATE tasks SET held = 1 WHERE id IN ('it/s/1', 'it-other/s/1')").run();
  assert.equal((await (await get("/api/next?mix=1&lang=it")).json()).task.id, "it-truth/s/1", "held words don't keep it back");
  assert.equal((await (await get("/api/next?lang=it-truth")).json()).task.id, "it-truth/s/1", "its own page serves it as usual");
});

test("includes are read safely, and a language is folded into one other only", async () => {
  const { includesOf, languageList } = await import("./worker.mjs");
  assert.deepEqual(includesOf('{"includes": ["ab-cd", "x y", 3, "ab-cd"]}'), ["ab-cd"]);
  assert.deepEqual(includesOf("not json"), []);
  assert.deepEqual(includesOf({}), []);
  const rows = [
    { code: "aa", config: '{"name":"A","includes":["bb"]}', tasks: 1, settled: 0, held: 0 },
    { code: "bb", config: '{"name":"B","includes":["cc"]}', tasks: 2, settled: 1, held: 0 },
    { code: "cc", config: '{"name":"C"}', tasks: 4, settled: 0, held: 1 },
  ];
  // bb is part of aa; cc's parent bb is itself included, so c stays on its own
  assert.deepEqual(languageList(rows).map((r) => [r.code, r.tasks, r.part_of]), [["aa", 3, undefined], ["bb", 2, "aa"], ["cc", 4, undefined]]);
  // `unit` names what a language's tasks are on the home list; anything but a few lowercase words is left out
  const units = languageList([{ code: "aa", config: '{"name":"A","unit":"lines"}' }, { code: "bb", config: '{"name":"B","unit":"<b>x</b>"}' }]);
  assert.deepEqual(units.map((r) => [r.code, r.unit, r.tasks]), [["aa", "lines", 0], ["bb", undefined, 0]]);
});

test("an unlisted language is off the home list, and its page still works", async () => {
  const { DatabaseSync } = await import("node:sqlite");
  const db = new DatabaseSync(":memory:");
  db.exec(readFileSync(new URL("./schema.sql", import.meta.url), "utf8"));
  const lang = (code, cfg) => db.prepare("INSERT INTO languages (code, config) VALUES (?, ?)").run(code, JSON.stringify({ name: code, ...cfg }));
  lang("yi", {});
  lang("yi-expert", { unlisted: true });
  lang("sr", { unlisted: "yes" }); // only true hides a language
  const task = (id, l) => db.prepare("INSERT INTO tasks (id, lang, set_name, body) VALUES (?, ?, 's', ?)").run(id, l, JSON.stringify({ page: "sn1/1900-01-01/ed-1/seq-1" }));
  task("yi/s/1", "yi");
  task("yi-expert/s/1", "yi-expert");
  const token = await signSession(env.SESSION_KEY, "c1");
  const get = (path) => worker.fetch(new Request("https://check.usnewsmap.com" + path, { headers: { authorization: "Bearer " + token } }), { ...env, DB: d1(db) }, {});
  assert.deepEqual((await (await get("/api/languages")).json()).map((r) => [r.code, r.tasks]), [["sr", 0], ["yi", 1]]);
  assert.equal((await (await get("/api/languages/yi-expert")).json()).unlisted, true);
  assert.equal((await (await get("/api/next?lang=yi-expert")).json()).task.id, "yi-expert/s/1");
  assert.equal((await (await get("/api/next?mix=1&lang=yi&skip=yi/s/1")).json()).task, null, "its words are never served on another language's page");
});

test("PUT /admin/languages with create=only inserts a missing language and never replaces one that exists", async () => {
  const { DatabaseSync } = await import("node:sqlite");
  const db = new DatabaseSync(":memory:");
  db.exec(readFileSync(new URL("./schema.sql", import.meta.url), "utf8"));
  const put = (cfg) => worker.fetch(new Request("https://check.usnewsmap.com/admin/languages/en?create=only", { method: "PUT", headers: { authorization: "Bearer secret-admin", "content-type": "application/json" }, body: JSON.stringify(cfg) }), { ...env, DB: d1(db) }, {});
  assert.equal((await (await put({ name: "E", includes: ["en-read"] })).json()).created, true);
  db.prepare("UPDATE languages SET config = ? WHERE code = 'en'").run(JSON.stringify({ name: "E", examples: { a: ["x"] } }));
  assert.equal((await (await put({ name: "E2" })).json()).created, false);
  assert.deepEqual(JSON.parse(db.prepare("SELECT config FROM languages WHERE code = 'en'").get().config), { name: "E", examples: { a: ["x"] } }, "load.sh's row and its examples are kept");
});

test("sync creates a language that includes others before it has tasks, and skips any other language the site lacks", async () => {
  const { umbrella } = await import("./sync-languages.mjs");
  assert.equal(umbrella({ name: "E", includes: ["en-read"] }), true);
  assert.equal(umbrella({ name: "E", includes: [] }), false);
  assert.equal(umbrella({ name: "E" }), false);
});

// ---------- word boxes ----------

const W = [[0.1, 0.4, 0.2, 0.6], [0.25, 0.4, 0.4, 0.6], [0.45, 0.4, 0.6, 0.6], [0.65, 0.4, 0.75, 0.6], [0.8, 0.4, 0.9, 0.6]];
const nudge = (boxes, d) => boxes.map(([x0, y0, x1, y1]) => [x0 + d, y0, x1 + d, y1]);

test("a drawing must be 1 to BOXES_MAX boxes with room inside the picture, and is stored in reading order", () => {
  assert.deepEqual(cleanBoxes([[0.5, 0, 0.6, 1], [0.1234567, 0, 0.2, 1]]), [[0.12346, 0, 0.2, 1], [0.5, 0, 0.6, 1]]);
  for (const bad of [undefined, null, "x", {}, [], [[0, 0, 1]], [[0, 0, 0, 1]], [[0.5, 0, 0.4, 1]], [[0, 0, 1.1, 1]], [[-0.1, 0, 1, 1]], [[0, 0, "1", 1]], [[0, 0, NaN, 1]], [[0.1, 0, 0.100001, 1]], Array(BOXES_MAX + 1).fill([0, 0, 1, 1])]) {
    assert.equal(cleanBoxes(bad), null, JSON.stringify(bad));
  }
  assert.equal(cleanBoxes(Array(BOXES_MAX).fill([0, 0, 1, 1])).length, BOXES_MAX);
});

test("a shrunk box keeps its edges as drawn, and only the shrunk ones are compared", () => {
  const drawn = [0.05, 0.2, 0.3, 0.9], shrunk = [...W[0], ...drawn];
  assert.deepEqual(cleanBoxes([W[1], shrunk]), [shrunk, W[1]]);
  for (const bad of [[...W[0], 0, 0], [...W[0], 0.3, 0.2, 0.05, 0.9], [...W[0], 0, 0, 2, 1]]) assert.equal(cleanBoxes([bad]), null, JSON.stringify(bad));
  const c = consensus([[shrunk], [W[0]], [[...W[0], 0, 0, 1, 1]]]);
  assert.deepEqual(c, { words: [{ box: W[0], people: 3 }], share: 1 });
  // Overlaps that tie: which is joined first must not depend on the edges as drawn.
  const seen = [[[0.2, 0.15, 0.8, 0.45], [0.2, 0.15, 0.8, 0.4]], [[0.3, 0.15, 0.9, 0.4]], [[0.3, 0.15, 0.9, 0.45]]], left = [[0.04, 0.05], [0.05], [0.06]];
  assert.deepEqual(consensus(seen.map((d, i) => d.map((b, j) => [...b, left[i][j], 0.05, 0.95, 0.9]))), consensus(seen));
});

// A picture of 100 by 40: paper 230, ink 20 in the rectangles [x0, y0, x1, y1] given in pixels.
const print = (...rects) => {
  const g = new Uint8Array(4000).fill(230);
  for (const [x0, y0, x1, y1] of rects) for (let y = y0; y < y1; y++) g.fill(20, y * 100 + x0, y * 100 + x1);
  return pieces(g, 100, 40);
};
const px = ([x0, y0, x1, y1]) => [x0 / 100, y0 / 40, x1 / 100, y1 / 40];
const near = (a, b, why) => a.forEach((v, i) => assert.ok(Math.abs(v - b[i]) < 1e-9, `${why || ""} ${a} is not ${b}`));

test("a box shrinks to the ink inside it, dots and full stops included, and never grows", () => {
  const word = [[20, 12, 24, 26], [28, 16, 34, 26], [30, 11, 32, 13], [37, 24, 39, 26]]; // a tall letter, a letter with a dot, a full stop
  near(tighten(print(...word), px([10, 5, 50, 33])), px([20, 11, 39, 26]));
  near(tighten(print(...word), px([22, 14, 33, 25])), px([22, 14, 33, 25]), "a box inside the ink stays");
  const p = print(...word);
  near(tighten(p, tighten(p, px([10, 5, 50, 33]))), px([20, 11, 39, 26]), "shrinking twice changes nothing");
  const empty = px([60, 5, 90, 33]);
  assert.equal(tighten(p, empty), empty, "a box without ink stays as drawn");
  assert.equal(tighten(print(), empty), empty, "a blank picture");
});

test("ink from the next word or the lines above and below, and specks, don't hold a box open", () => {
  const word = [20, 12, 34, 26];
  near(tighten(print(word, [47, 12, 60, 26]), px([10, 5, 48, 33])), px(word), "the next word's edge");
  near(tighten(print(word, [15, 0, 40, 7], [15, 31, 40, 40]), px([10, 5, 45, 33])), px(word), "the lines above and below");
  near(tighten(print(word, [15, 0, 40, 4]), px([10, 0, 45, 33])), px(word), "a line cut by the picture's edge");
  near(tighten(print(word, [42, 24, 45, 28]), px([10, 5, 50, 27])), px([20, 12, 45, 27]), "a full stop the edge just cuts is kept");
  const big = new Uint8Array(400 * 160).fill(230);
  for (let y = 40; y < 120; y++) big.fill(20, y * 400 + 100, y * 400 + 200);
  big[60 * 400 + 250] = 20;
  near(tighten(pieces(big, 400, 160), [0.1, 0.1, 0.9, 0.9]), [0.25, 0.25, 0.5, 0.75], "a speck");
});

test("consensus joins boxes on the same word, takes the median edge, and leaves out what most people didn't draw", () => {
  assert.equal(iou([0, 0, 1, 1], [0, 0, 1, 1]), 1);
  assert.equal(iou([0, 0, 0.5, 1], [0.5, 0, 1, 1]), 0);
  const three = [W, nudge(W, 0.002), nudge(W, 0.01)];
  const c = consensus(three);
  assert.equal(c.share, 1);
  assert.deepEqual(c.words.map((w) => w.people), [3, 3, 3, 3, 3]);
  assert.deepEqual(c.words[0].box, [0.102, 0.4, 0.202, 0.6]);
  assert.deepEqual(consensus([three[2], three[0], three[1]]), c, "the order of the people changes nothing");
  // one person joins two words in one box: the box matches neither word, and both words still have two people
  const joined = consensus([W, W, [[0.1, 0.4, 0.4, 0.6], ...W.slice(2)]]);
  assert.deepEqual(joined.words.map((w) => w.people), [2, 3, 3, 3, 3], "the wide box overlaps the longer word by half");
  assert.equal(joined.share, 14 / 15, "the shorter word is one box missing");
  assert.equal(consensus([W, W, [W[0]]]).share, 11 / 15, "words a person left out count against agreement");
  assert.deepEqual(consensus([]), { words: [], share: 0 });
  // the same word boxed twice by one person counts that person once
  assert.deepEqual(consensus([[W[0], W[0]], [W[0]], [W[0]]]).words.map((w) => w.people), [3]);
  // and one word boxed twice by two people is still one agreed word: the extra boxes match nothing
  const twice = consensus([[W[0], W[0]], [W[0], W[0]], [W[0]]]);
  assert.deepEqual([twice.words.map((w) => w.people), twice.share], [[3], 3 / 5]);
});

test("a strip settles when three people's boxes agree, stays open while they don't, and closes as disputed at seven", () => {
  const c = (a, o = {}) => ({ a, unsure: 0, notext: 0, badcrop: 0, ...o });
  assert.deepEqual(settleBoxes(c(2), [W, W]), { n: 2, settled: 0, outcome: null });
  assert.deepEqual(settleBoxes(c(3), [W, W, W]), { n: 3, settled: 1, outcome: "a" });
  const wild = nudge(W, 0.08);
  assert.equal(settleBoxes(c(3), [W, W, wild]).settled, 0, "a third drawing that marks other places keeps it open");
  assert.equal(settleBoxes(c(2, { unsure: 1 }), [W, W]).settled, 0, "two drawings are not enough");
  assert.equal(settleBoxes(c(3, { unsure: 1 }), [W, W, W]).outcome, "a");
  assert.equal(settleBoxes(c(0, { notext: 3 }), []).outcome, "notext");
  assert.equal(settleBoxes(c(1, { badcrop: 2 }), [W]).outcome, "bad_crop");
  assert.deepEqual(settleBoxes(c(7), [W, W, W, wild, wild, wild, wild]), { n: 7, settled: 1, outcome: "disputed" });
});

const boxTask = (word = "l1") => ({ id: `en-boxes/b1/p~${word}`, lang: "en-boxes", set: "b1", kind: "boxes", crop: "en-boxes/b1/p.jpg", focus: [0.05, 0.3, 0.95, 0.7], source: "https://example.test/p", private: { page_id: "secretpage" } });
const boxSetup = async (tasks) => {
  const { db, DB } = await sqliteD1();
  const E = { ...env, DB };
  const load = await adminCall(DB, "/admin/tasks", null, tasks.map((t) => JSON.stringify(t)).join("\n"));
  const post = async (who, choice, boxes, task = "en-boxes/b1/p~l1") => worker.fetch(new Request("https://check.usnewsmap.com/api/answers", { method: "POST", headers: { authorization: "Bearer " + (await signSession(env.SESSION_KEY, who)) }, body: JSON.stringify({ task, choice, boxes }) }), E, {});
  const exported = async () => (await (await worker.fetch(new Request("https://check.usnewsmap.com/api/export?lang=en-boxes"), E, {})).text()).trim().split("\n").map((l) => JSON.parse(l));
  return { db, DB, load, post, exported };
};

test("a word box answer needs boxes, other choices need none, and neither and b are refused", async () => {
  const { db, load, post } = await boxSetup([boxTask()]);
  assert.equal(load.status, 200);
  for (const [choice, boxes] of [["a", undefined], ["a", []], ["a", [[0, 0, 2, 1]]], ["b", W], ["neither", W]]) assert.equal((await post("c1", choice, boxes)).status, 400, choice);
  assert.equal(db.prepare("SELECT COUNT(*) AS k FROM answers").get().k, 0);
  assert.equal((await post("c1", "a", W)).status, 200);
  assert.equal(db.prepare("SELECT COUNT(*) AS k FROM box_answers").get().k, 1);
  assert.equal((await post("c1", "a", Array(BOXES_MAX).fill([0.1 + 0.2, 0.1 + 0.2, 0.7 + 0.1, 0.7 + 0.1, 0.1 + 0.2, 0.1 + 0.2, 0.7 + 0.1, 0.7 + 0.1]))).status, 200, "the largest drawing fits in a request");
  assert.equal(db.prepare("SELECT COUNT(*) AS k FROM box_answers").get().k, 1, "a changed drawing replaces the first");
});

test("a strip settles from its drawings; the export shows them, without who drew them, only once it has", async () => {
  const { db, DB, post, exported } = await boxSetup([boxTask()]);
  await post("person-one", "a", W); await post("person-two", "a", nudge(W, 0.002));
  let [row] = await exported();
  assert.deepEqual([row.kind, row.settled, "drawings" in row, "agreed" in row, "page_id" in row], ["boxes", false, false, false, false]);
  await post("person-three", "a", nudge(W, 0.004));
  [row] = await exported();
  assert.deepEqual([row.settled, row.outcome, row.drawings.length, row.agreed.words.length, row.agreed.share, row.page_id], [true, "a", 3, 5, 1, "secretpage"]);
  assert.deepEqual(row.focus, [0.05, 0.3, 0.95, 0.7]);
  assert.equal(JSON.stringify(row).includes("person-"), false);
  assert.equal((await post("person-four", "a", W)).status, 409, "a settled strip takes no more answers");
  assert.equal(db.prepare("SELECT COUNT(*) AS k FROM box_answers").get().k, 3);
  const dump = (await (await worker.fetch(new Request("https://check.usnewsmap.com/admin/dump", { headers: { authorization: "Bearer secret-admin" } }), { ...env, DB }, {})).text()).trim().split("\n").map((l) => JSON.parse(l));
  assert.equal(dump.filter((d) => d.table === "box_answers").length, 3, "the backup keeps the drawings");
});

test("a drawing changed to another choice no longer counts, and bad crop holds the strip", async () => {
  const { db, post } = await boxSetup([boxTask()]);
  await post("c1", "a", W); await post("c2", "a", W);
  await post("c2", "badcrop"); await post("c3", "badcrop");
  assert.deepEqual({ ...db.prepare("SELECT n, settled, outcome, held, hold_reason FROM tasks").get() }, { n: 3, settled: 1, outcome: "bad_crop", held: 1, hold_reason: "bad_crop" });
});

const strip1 = "en-boxes/b1/p~l1";
// Runs `between` once, just before the first batch after it is armed: another request that got in between the read and the write.
const interleave = (DB, between) => {
  let left = 1;
  return { ...DB, prepare: (q) => DB.prepare(q), batch: async (list) => { if (left-- > 0) await between(); return DB.batch(list); } };
};

test("two people who give the third answer at once: the first settles the strip, the second is refused and leaves no drawing", async () => {
  const { recordBoxes } = await import("./worker.mjs");
  const { db, DB, post } = await boxSetup([boxTask()]);
  await post("c1", "a", W); await post("c2", "a", W);
  const busy = { ...env, DB: interleave(DB, () => recordBoxes({ ...env, DB }, strip1, "c3", "a", W)) };
  await assert.rejects(recordBoxes(busy, strip1, "c4", "a", W), (e) => e.status === 409);
  assert.deepEqual({ ...db.prepare("SELECT n, settled, outcome FROM tasks").get() }, { n: 3, settled: 1, outcome: "a" });
  assert.deepEqual(db.prepare("SELECT contributor FROM box_answers ORDER BY 1").all().map((r) => r.contributor), ["c1", "c2", "c3"]);
});

test("an answer that another one overtook is worked out again from both", async () => {
  const { recordBoxes } = await import("./worker.mjs");
  const { db, DB, post } = await boxSetup([boxTask()]);
  await post("c1", "a", W);
  // c1 changes the drawing within the same millisecond as the first one, between c2's read and c2's write
  const { at } = db.prepare("SELECT at FROM answers").get();
  const busy = { ...env, DB: interleave(DB, () => recordBoxes({ ...env, DB }, strip1, "c1", "a", nudge(W, 0.08), at)) };
  await recordBoxes(busy, strip1, "c2", "a", W, at);
  assert.equal(db.prepare("SELECT at FROM answers WHERE contributor = 'c1'").get().at, at + 1, "each answer by one person has its own time");
  await post("c3", "a", W);
  assert.deepEqual({ ...db.prepare("SELECT n, settled FROM tasks").get() }, { n: 3, settled: 0 }, "c1's changed drawing is the one that counts");
});

test("a strip that never stops changing gives a 503, which the page sends again, and saves nothing", async () => {
  const { recordBoxes } = await import("./worker.mjs");
  const { db, DB } = await boxSetup([boxTask()]);
  let k = 0;
  const busy = { ...env, DB: { ...DB, prepare: (q) => DB.prepare(q), batch: async (list) => { await recordBoxes({ ...env, DB }, strip1, "c1", "unsure", null, ++k); return DB.batch(list); } } };
  await assert.rejects(recordBoxes(busy, strip1, "c2", "a", W), (e) => e.status === 503);
  assert.equal(db.prepare("SELECT COUNT(*) AS k FROM answers WHERE contributor = 'c2'").get().k, 0);
  assert.equal(db.prepare("SELECT COUNT(*) AS k FROM box_answers").get().k, 0);
});

test("a word box task without a strip, a picture or private fields is not loaded, and takes no seed answers", async () => {
  for (const over of [{ focus: undefined }, { focus: [0, 0, 1] }, { focus: [0.5, 0, 0.4, 1] }, { focus: [0, 0, 1.2, 1] }, { crop: undefined }, { private: undefined }]) {
    assert.equal((await boxSetup([{ ...boxTask(), ...over }])).load.status, 400, JSON.stringify(over));
  }
  const { db, DB } = await boxSetup([boxTask()]);
  const r = await adminCall(DB, "/admin/answers", null, JSON.stringify({ task: "en-boxes/b1/p~l1", choice: "a", contributor: "seed:x" }));
  assert.equal(r.status, 400);
  assert.equal(db.prepare("SELECT COUNT(*) AS k FROM answers").get().k, 0);
});

test("a box's far edge keeps the least size without leaving the picture", async () => {
  const { grow } = await import("./public/boxes.js");
  assert.equal(grow(0.5, 0.7, 0.01), 0.7);
  assert.equal(grow(0.5, 0.2, 0.25), 0.75, "no smaller than the least size");
  assert.equal(grow(0.999, 1.2, 0.01), 1);
  assert.equal(grow(0.999, 0.5, 0.01), 1);
});

test("the page and the Worker allow the same number of boxes", () => {
  const app = readFileSync(new URL("./public/app.js", import.meta.url), "utf8");
  assert.equal(Number(app.match(/^const BOXES_MAX = (\d+);/m)[1]), BOXES_MAX);
});

test("the word box table is the same in the Worker, the schema and the migration", async () => {
  const { BOX_TABLE_SQL } = await import("./worker.mjs");
  const plain = (s) => s.replace(/--.*$/gm, "").replace(/\s+/g, " ").trim();
  const table = plain(BOX_TABLE_SQL);
  for (const f of ["./schema.sql", "./migrations/0009-box-answers.sql"]) assert.ok(plain(readFileSync(new URL(f, import.meta.url), "utf8")).includes(table), f);
});

// ---------- the gold set (#1651) ----------

const adminGet = (DB, path, token = "secret-admin") => worker.fetch(new Request("https://check.usnewsmap.com" + path, { headers: token ? { authorization: "Bearer " + token } : {} }), { ...env, DB }, {});

// What a mark on goldSetup's words says it judged: the readings, no clips, no box.
const SEEN = '["x","y",null,null,null]';
// Two languages (one unlisted), and `words` as [id, outcome, answers, extra columns or body].
async function goldSetup(words) {
  const { db, DB } = await sqliteD1();
  db.prepare("INSERT INTO languages (code, config) VALUES ('yi', ?), ('en-xx', ?), ('de', ?)").run(JSON.stringify({ name: "Yiddish" }), JSON.stringify({ name: "Invited", unlisted: true }), JSON.stringify({ name: "German" }));
  for (const [id, outcome, answers = {}, { held = 0, body = {} } = {}] of words) {
    const n = Object.values(answers).reduce((x, y) => x + y, 0);
    db.prepare("INSERT INTO tasks (id, lang, set_name, body, n, settled, outcome, held) VALUES (?, ?, 's', ?, ?, ?, ?, ?)")
      .run(id, id.split("/")[0], JSON.stringify({ page: "p", a: "x", b: "y", ...body }), n, outcome ? 1 : 0, outcome, held);
    let k = 0;
    for (const [choice, count] of Object.entries(answers)) for (let i = 0; i < count; i++) db.prepare("INSERT INTO answers (task_id, contributor, choice, at) VALUES (?, ?, ?, 1)").run(id, "c" + k++, choice);
  }
  const mark = (task, outcome, choice, reviewer = "R", seen = SEEN) => adminCall(DB, "/admin/gold", { task, outcome, seen, choice, reviewer });
  const report = async () => Object.fromEntries((await (await adminGet(DB, "/admin/gold/report")).json()).languages.map((l) => [l.lang, l]));
  const sample = async (query) => (await (await adminGet(DB, "/admin/gold/sample?" + query)).json()).words;
  return { db, DB, mark, report, sample };
}

test("the review calls are refused without the admin token, and store nothing", async () => {
  const { db, DB } = await goldSetup([["yi/s/1", "a", { a: 3 }]]);
  const session = await signSession(env.SESSION_KEY, "v1");
  for (const token of [null, "wrong", session]) {
    for (const path of ["/admin/gold/report", "/admin/gold/sample?lang=yi"]) assert.equal((await adminGet(DB, path, token)).status, 401, path);
    const r = await worker.fetch(new Request("https://check.usnewsmap.com/admin/gold", { method: "POST", headers: token ? { authorization: "Bearer " + token } : {}, body: JSON.stringify({ task: "yi/s/1", outcome: "a", seen: SEEN, choice: "a", reviewer: "R" }) }), { ...env, DB }, {});
    assert.equal(r.status, 401);
  }
  assert.equal(db.prepare("SELECT COUNT(*) AS k FROM gold").get().k, 0);
});

test("the review sample is settled two-reading words of one language, not yet reviewed, without blind fields", async () => {
  const { mark, sample, DB } = await goldSetup([
    ["yi/s/1", "a", { a: 3 }, { body: { private: { a_is: "ours" } } }], ["yi/s/2", "bad_crop", { badcrop: 3 }, { held: 1 }], ["yi/s/3", "neither", { neither: 3 }],
    ["yi/s/open", null, { a: 1 }], ["yi/s/held", "a", { a: 3 }, { held: 1 }], ["yi/s/dis", "disputed", { a: 3, b: 3, neither: 1 }],
    ["yi/s/gutter", "a", { a: 3 }, { body: { kind: "gutter" } }], ["yi/s/cover", "a", { a: 3 }, { body: { kind: "cover" } }], ["yi/s/boxes", "a", { a: 3 }, { body: { kind: "boxes" } }],
    ["en-xx/s/1", "b", { b: 3 }],
  ]);
  const ids = (w) => w.map((t) => t.id).sort();
  const all = await sample("lang=yi");
  assert.deepEqual(ids(all), ["yi/s/1", "yi/s/2", "yi/s/3"]);
  assert.ok(all.every((t) => t.a === "x" && !("private" in t)));
  assert.equal(all.find((t) => t.id === "yi/s/2").outcome, "bad_crop");
  assert.deepEqual(ids(await sample("lang=yi&disputed=1")), ["yi/s/dis"]);
  assert.deepEqual(ids(await sample("lang=en-xx")), ["en-xx/s/1"]);
  assert.equal((await sample("lang=yi&limit=2")).length, 2);
  assert.equal((await mark("yi/s/1", "a", null)).status, 200);
  assert.deepEqual(ids(await sample("lang=yi")), ["yi/s/2", "yi/s/3"], "an unclear word isn't offered again");
  for (const q of ["lang=yi&limit=0", "lang=yi&limit=51", "lang=yi&limit=x", "lang=", ""]) assert.equal((await adminGet(DB, "/admin/gold/sample?" + q)).status, 400, q);
});

test("the review sample is random", async () => {
  const { sample } = await goldSetup(Array.from({ length: 40 }, (_, i) => [`yi/s/${i}`, "a", { a: 3 }]));
  const seen = new Set();
  for (let i = 0; i < 20; i++) seen.add((await sample("lang=yi&limit=1"))[0].id);
  assert.ok(seen.size > 1);
});

test("right, wrong and unclear are stored, a second mark replaces the first, and the task and its answers don't change", async () => {
  const { db, mark, report } = await goldSetup([["yi/s/1", "a", { a: 2, b: 1 }], ["yi/s/2", "bad_crop", { badcrop: 3 }, { held: 1 }], ["yi/s/3", "b", { b: 3 }]]);
  const state = () => JSON.stringify([db.prepare("SELECT * FROM tasks ORDER BY id").all(), db.prepare("SELECT * FROM answers ORDER BY task_id, contributor").all()]);
  const before = state();
  assert.equal((await mark("yi/s/1", "a", "a")).status, 200);
  assert.equal((await mark("yi/s/2", "bad_crop", "badcrop")).status, 200);
  assert.equal((await mark("yi/s/3", "b", null, "  Ann ")).status, 200);
  assert.deepEqual(db.prepare("SELECT task_id, choice, reviewer FROM gold ORDER BY task_id").all().map((r) => ({ ...r })), [
    { task_id: "yi/s/1", choice: "a", reviewer: "R" }, { task_id: "yi/s/2", choice: "badcrop", reviewer: "R" }, { task_id: "yi/s/3", choice: null, reviewer: "Ann" }]);
  let s = (await report()).yi.settled;
  assert.deepEqual([s.reviewed, s.right, s.wrong, s.unclear], [2, 2, 0, 1]);
  assert.equal((await mark("yi/s/1", "a", "neither", "Ann")).status, 200);
  assert.deepEqual({ ...db.prepare("SELECT choice, reviewer FROM gold WHERE task_id = 'yi/s/1'").get() }, { choice: "neither", reviewer: "Ann" });
  s = (await report()).yi.settled;
  assert.deepEqual([s.reviewed, s.right, s.wrong, s.unclear], [2, 1, 1, 1]);
  assert.equal(state(), before);
});

test("a mark needs a word still settled with the outcome shown, a known answer and a reviewer", async () => {
  const { db, DB, mark } = await goldSetup([["yi/s/1", "a", { a: 3 }], ["yi/s/2", null, { a: 1 }], ["yi/s/3", "unsure", { unsure: 3 }], ["yi/s/4", "a", { a: 3 }, { held: 1 }], ["yi/s/5", "a", { a: 3 }, { body: { kind: "cover" } }]]);
  for (const [task, outcome] of [["yi/s/1", "b"], ["yi/s/2", "a"], ["yi/s/none", "a"], ["yi/s/4", "a"], ["yi/s/5", "a"]]) assert.equal((await mark(task, outcome, "a")).status, 409, task);
  for (const b of [{ choice: "bad_crop" }, { choice: "x" }, { choice: undefined }, { choice: "unsure" }, { reviewer: " " }, { reviewer: "x".repeat(41) }, { reviewer: "a\nb" }, { reviewer: 1 }, { task: 1 }, { outcome: undefined }, { seen: undefined }, { seen: ["x", "y"] }]) {
    assert.equal((await adminCall(DB, "/admin/gold", { task: "yi/s/1", outcome: "a", seen: SEEN, choice: "a", reviewer: "R", ...b })).status, 400, JSON.stringify(b));
  }
  assert.equal((await adminCall(DB, "/admin/gold", null)).status, 400);
  assert.equal(db.prepare("SELECT COUNT(*) AS k FROM gold").get().k, 0);
  assert.equal((await mark("yi/s/3", "unsure", "unsure")).status, 200, "a word that settled as unsure can be right");
});

test("the report compares marks with outcomes per language, and splits disputed words", async () => {
  const { db, mark, report } = await goldSetup([
    ["yi/s/1", "a", { a: 3 }], ["yi/s/2", "a", { a: 2, b: 1 }], ["yi/s/3", "b", { b: 2, a: 1 }], ["yi/s/4", "neither", { neither: 3 }], ["yi/s/5", "a", { a: 3 }],
    ["yi/s/d1", "disputed", { a: 4, b: 3 }], ["yi/s/d2", "disputed", { a: 3, b: 3, unsure: 1 }], ["yi/s/d3", "disputed", { b: 4, neither: 3 }], ["yi/s/d4", "disputed", { a: 3, b: 4 }],
    ["yi/s/open", null, { a: 1 }], ["en-xx/s/1", "b", { b: 3 }],
  ]);
  for (const m of [["yi/s/1", "a", "a"], ["yi/s/2", "a", "b"], ["yi/s/3", "b", "b"], ["yi/s/4", "neither", null], ["yi/s/d1", "disputed", "a"], ["yi/s/d2", "disputed", "a"], ["yi/s/d3", "disputed", "neither"], ["yi/s/d4", "disputed", null]]) assert.equal((await mark(...m)).status, 200);
  const r = await report();
  assert.deepEqual(Object.keys(r), ["en-xx", "yi"], "a language with nothing settled is left out");
  assert.deepEqual(r.yi.settled, {
    words: 5, reviewed: 3, right: 2, wrong: 1, unclear: 1, accuracy: 0.667, range: [0.208, 0.939],
    by_outcome: { a: { reviewed: 2, right: 1 }, b: { reviewed: 1, right: 1 } }, by_votes: { "3 of 3": { reviewed: 1, right: 1 }, "2 of 3": { reviewed: 2, right: 1 } },
  });
  assert.deepEqual(r.yi.disputed, {
    words: 4, answers: { a: 7, b: 10, neither: 3, unsure: 1, notext: 0, badcrop: 0 }, reviewed: 3, unclear: 1,
    correct: { a: 2, b: 0, neither: 1, unsure: 0, notext: 0, badcrop: 0 }, leading: { right: 1, wrong: 1, tied: 1 },
  });
  assert.equal(r["en-xx"].unlisted, true);
  assert.deepEqual([r["en-xx"].settled.reviewed, r["en-xx"].settled.accuracy, r["en-xx"].settled.range], [0, null, null]);
  // the outcome is the one the word has now
  db.exec("UPDATE tasks SET outcome = 'b' WHERE id = 'yi/s/2'");
  assert.equal((await report()).yi.settled.right, 3);
  assert.deepEqual(wilson(50, 50), [0.929, 1]);
  assert.equal(wilson(0, 0), null);
  assert.equal(choiceOf("bad_crop"), "badcrop");
});

test("a mark stops counting, and the word is offered again, when its crop, box or readings change", async () => {
  const body = { line: "yi/s/l1.png", word: "yi/s/w1.png", box: [0.1, 0, 0.25, 1], label: "p. 1" };
  const { db, DB, mark, report, sample } = await goldSetup([["yi/s/1", "a", { a: 3 }, { body }], ["yi/s/d", "disputed", { a: 4, b: 3 }, { body }]]);
  const seen = (await sample("lang=yi"))[0].seen;
  assert.deepEqual(JSON.parse(seen), ["x", "y", "yi/s/l1.png", "yi/s/w1.png", [0.1, 0, 0.25, 1]]);
  const load = (id, change) => adminCall(DB, "/admin/tasks", null, JSON.stringify({ id, lang: "yi", set: "s", page: "p", a: "x", b: "y", ...body, ...change }));
  for (const change of [{ line: "yi/s/l2.png" }, { word: "yi/s/w2.png" }, { box: [0.1, 0, 0.3, 1] }, { a: "z" }, { b: "z" }]) {
    assert.equal((await mark("yi/s/1", "a", "a", "R", seen)).status, 200);
    assert.deepEqual([(await sample("lang=yi")).length, (await report()).yi.settled.reviewed], [0, 1]);
    assert.equal((await load("yi/s/1", change)).status, 200);
    assert.equal((await report()).yi.settled.reviewed, 0, JSON.stringify(change));
    const again = await sample("lang=yi");
    assert.equal(again.length, 1);
    assert.equal((await mark("yi/s/1", "a", "a", "R", seen)).status, 409, "a page that still shows the old word");
    assert.equal((await mark("yi/s/1", "a", "b", "R", again[0].seen)).status, 200);
    assert.equal((await report()).yi.settled.wrong, 1);
    await load("yi/s/1", {});
  }
  // a change the reviewer's judgment doesn't rest on keeps the mark
  await mark("yi/s/1", "a", "a", "R", seen);
  await load("yi/s/1", { label: "p. 2", private: { a_is: "loc" } });
  assert.equal((await report()).yi.settled.right, 1);
  // an unclear mark on an old crop no longer keeps a disputed word out of the split
  await mark("yi/s/d", "disputed", null, "R", seen);
  assert.deepEqual([(await report()).yi.disputed.unclear, (await report()).yi.disputed.answers.a], [1, 0]);
  await load("yi/s/d", { line: "yi/s/l2.png" });
  assert.deepEqual([(await report()).yi.disputed.unclear, (await report()).yi.disputed.answers.a], [0, 4]);
  assert.equal(db.prepare("SELECT COUNT(*) AS k FROM gold").get().k, 2, "the old marks are kept until a new one replaces them");
});

test("a mark of can't tell counts only while the word is settled that way, and the word is offered again after", async () => {
  const { db, mark, report, sample } = await goldSetup([["yi/s/1", "unsure", { unsure: 3 }]]);
  assert.equal((await mark("yi/s/1", "unsure", "unsure")).status, 200);
  const figures = async () => { const { settled: s, disputed: d } = (await report()).yi; return [s.reviewed, s.right, s.wrong, s.unclear, d.reviewed, d.correct.unsure, d.leading.wrong]; };
  assert.deepEqual(await figures(), [1, 1, 0, 0, 0, 0, 0]);
  for (const outcome of ["a", "disputed"]) {
    db.prepare("UPDATE tasks SET outcome = ?").run(outcome);
    assert.deepEqual(await figures(), [0, 0, 0, 0, 0, 0, 0], outcome);
    assert.equal((await sample("lang=yi" + (outcome === "disputed" ? "&disputed=1" : ""))).length, 1, outcome);
  }
  db.prepare("UPDATE tasks SET outcome = 'unsure'").run();
  assert.deepEqual(await figures(), [1, 1, 0, 0, 0, 0, 0]);
});

test("marks change nothing public, and unlisted languages stay unlisted", async () => {
  const { DB, mark } = await goldSetup([["yi/s/1", "a", { a: 3 }], ["en-xx/s/1", "b", { b: 3 }]]);
  const pub = async () => Promise.all(["/api/languages", "/api/stats?lang=yi", "/api/export?lang=yi", "/api/stats?lang=en-xx", "/api/export?lang=en-xx"].map(async (p) => (await adminGet(DB, p, null)).text()));
  const before = await pub();
  assert.ok(!before[0].includes("en-xx"));
  await mark("yi/s/1", "a", "b"); await mark("en-xx/s/1", "b", null);
  assert.deepEqual(await pub(), before);
  // the review page is public as a file, so it names no language
  for (const f of ["review.html", "review.js"]) assert.doesNotMatch(readFileSync(new URL("./public/" + f, import.meta.url), "utf8"), /en-boxes|en-xx/);
});

test("a database without the gold table gets it on the sample, the mark, the report and the dump", async () => {
  const has = (db) => db.prepare("SELECT 1 AS x FROM sqlite_master WHERE type = 'table' AND name = 'gold'").get();
  for (const f of [(s) => s.mark("yi/s/1", "a", "a"), (s) => adminGet(s.DB, "/admin/gold/sample?lang=yi"), (s) => adminGet(s.DB, "/admin/gold/report"), (s) => adminGet(s.DB, "/admin/dump")]) {
    const s = await goldSetup([["yi/s/1", "a", { a: 3 }]]);
    s.db.exec("DROP TABLE gold");
    assert.equal((await f(s)).status, 200);
    assert.ok(has(s.db));
  }
  // the same table everywhere, and the migration can run after the Worker made it
  const plain = (s) => s.replace(/--.*$/gm, "").replace(/\s+/g, " ").trim();
  const read = (f) => readFileSync(new URL(f, import.meta.url), "utf8");
  for (const f of ["./schema.sql", "./migrations/0010-gold.sql"]) assert.ok(plain(read(f)).includes(plain(GOLD_TABLE_SQL)), f);
  const { db, mark } = await goldSetup([["yi/s/1", "a", { a: 3 }]]);
  await mark("yi/s/1", "a", "a");
  db.exec(read("./migrations/0010-gold.sql"));
  assert.equal(db.prepare("SELECT COUNT(*) AS k FROM gold").get().k, 1);
});
