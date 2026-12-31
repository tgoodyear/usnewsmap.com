// Walks the whole site against a running local Worker: invites, sign-in with a stand-in GitHub, run.py with a stand-in model, scores and refusals.
//   node dev/flow.mjs --base http://127.0.0.1:PORT   (ADMIN_TOKEN and GITHUB_PORT in the environment)
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { createServer } from "node:http";
import { spawn } from "node:child_process";
const arg = (n) => process.argv[process.argv.indexOf("--" + n) + 1];
const BASE = arg("base"), PY = process.env.PYTHON ?? "python3", ADMIN = process.env.ADMIN_TOKEN;
const call = async (path, body, token, raw) => {
  const r = await fetch(BASE + path, { method: body === undefined ? "GET" : "POST", headers: token ? { authorization: "Bearer " + token } : {}, body: raw ? body : body === undefined ? undefined : JSON.stringify(body) });
  return { status: r.status, body: await r.json().catch(() => null) };
};
const settle = async () => {   // as admin.sh does after approve and disable, and load.mjs after our readings
  let added = 0, steps = 0;
  for (let after = 0; after !== null; steps++) { const { status, body } = await call("/admin/pairs", { after }, ADMIN); assert.equal(status, 200); added += body.added; after = body.next; }
  return { added, steps };
};
const jl = (rows) => rows.map((r) => JSON.stringify(r)).join("\n");
const IMG = "0".repeat(32) + ".jpg";
const N = 24;
const tasks = Array.from({ length: N }, (_, i) => ({ id: "t" + i, ord: i, lang: i % 3 ? "eng" : "ger", year: 1900, page: "p" + (i >> 1), image: IMG, width: 10, height: 10, ...(i < 6 ? { word: "house", word_at: 0.5 } : {}) }));
assert.equal((await call("/admin/tasks", jl(tasks), "wrong", true)).status, 401);
assert.equal((await call("/admin/image/" + IMG, "picture", ADMIN, true)).status, 200);
assert.equal((await call("/admin/image/x.jpg", "picture", ADMIN, true)).status, 400);
assert.equal((await call("/admin/tasks", jl(tasks), ADMIN, true)).body.rows, N);
const tess = { name: "Tesseract", provider: "ours", settings: {} }, qwen = { name: "Qwen", provider: "ours", settings: {} };
assert.equal((await call("/admin/readings", jl(tasks.map((t) => ({ reader: tess, task: t.id, text: "the white house here", boxes: { unit: "word", source: "native", items: [["the", 0, 0, 0.2, 0.5, 0], ["house", 0.3, 0, 1, 0.5, 0]] } }))), ADMIN, true)).body.skipped, 0);

assert.equal((await call("/api/me")).status, 401);
const join = async (name) => {
  const { invite } = (await call("/admin/invites", {}, ADMIN)).body;
  const tries = await Promise.all([1, 2].map(() => call("/api/signin", { invite, name })));
  assert.deepEqual(tries.map((t) => t.status).sort(), [200, 403], "an invite works once");
  return tries.find((t) => t.status === 200).body.token;
};
const ann = await join("Ann"), ben = await join("Ben");

let calls = 0, reply = null, usage = { prompt_tokens: 1000, completion_tokens: 100 }, answer = "the white horse here";
const fake = createServer((q, s) => {
  let b = ""; q.on("data", (c) => (b += c)).on("end", () => {
    calls++;
    assert.equal(q.headers.authorization, "Bearer provider-key");
    if (reply) { s.writeHead(...reply.head); return s.end(reply.body); }
    if (calls === 2) { s.writeHead(429, { "retry-after": "0" }); return s.end("{}"); }
    s.end(JSON.stringify({ choices: [{ finish_reason: "stop", message: { content: calls === 3 ? "mail me@example.com" : answer } }], usage }));
  });
}).listen(0);
await new Promise((r) => fake.on("listening", r));
const run = (token, ...more) => new Promise((done) => {
  const p = spawn(PY, ["public/run.py", "--site", BASE, "--provider", "openai", "--endpoint", `http://127.0.0.1:${fake.address().port}/v1`, "--model", "stand-in", "--where", "test", "--accept-terms", ...more],
    { env: { ...process.env, USNM_BENCH_TOKEN: token, MODEL_API_KEY: "provider-key" } });
  let out = ""; p.stdout.on("data", (d) => (out += d)); p.stderr.on("data", (d) => (out += d)); p.on("close", (code) => done({ code, out }));
});
const a = await run(ann, "--count", "12", "--price-in", "1", "--price-out", "5", "--max-cost", "1");
assert.equal(a.code, 0, a.out);
const stop = await run(ann, "--count", "12", "--price-in", "1000", "--price-out", "10", "--max-cost", "2.5");
assert.match(stop.out, /stopped at \$2\.0020/, stop.out);   // a third picture is $1 more and could answer with 4,096 tokens, $0.04
usage = {};
assert.match((await run(ann, "--count", "12", "--price-in", "1", "--price-out", "1", "--max-cost", "5")).out, /stopped after 1: .* doesn't say how many tokens/);
usage = { prompt_tokens: 1000, completion_tokens: 100 };
// Ann and Ben run at the same time: every pair of their readings is still compared, once
const [rest, both] = await Promise.all([run(ann, "--count", "50"), run(ben, "--count", "50")]);
assert.match(rest.out, /nothing left to read/, rest.out);
assert.equal(both.code, 0, both.out);

const ours = (await call("/api/results", undefined, ann)).body.readers[0].id;
const meA = (await call("/api/me", undefined, ann)).body, model = meA.models[0].id;
assert.equal(meA.models[0].done, N);
assert.equal((await call("/api/readings", { model, task: "t1", text: "changed" }, ann)).status, 200);
assert.equal((await call("/api/readings", { model: "m_x", task: "t1", text: "x" }, ann)).status, 404);
assert.equal((await call("/api/readings", { model, task: "t1", text: "x".repeat(8001) }, ann)).status, 400);
assert.equal((await call("/api/readings", { model, task: "t1", text: "a@b.com" }, ann)).status, 422);
assert.equal((await call("/api/models", { ...tess, terms: true }, ann)).status, 409);
assert.equal((await call("/api/models", { name: "x", provider: "y" }, ann)).status, 400);
assert.equal((await call("/api/readings", { model: ours, task: "t1", text: "x" }, ann)).status, 404, "nobody can send readings for one of our readers");
assert.equal((await call("/admin/readings", jl([{ reader: { name: "stand-in", provider: "test", settings: { max_tokens: 4096 } }, task: "t1", text: "x" }]), ADMIN, true)).status, 409, "a contributor's model doesn't become ours");
assert.equal((await call("/admin/readings", jl([{ reader: tess, task: "t1", text: "x", boxes: { unit: "line", source: "native", items: [["a@b.com", 0, 0, 1, 1]] } }]), ADMIN, true)).body.skipped, 1);
// bad rows are counted and the good one after them still goes in
assert.deepEqual((await call("/admin/readings", jl([{ reader: tess, text: "x" }, { reader: tess, task: "t1", text: "x", boxes: { unit: "line", source: "native", items: [["a", 1, 0, 0, 1]] } }, { reader: tess, task: tasks[0].id, text: "the white house here", boxes: { unit: "word", source: "native", items: [["the", 0, 0, 0.2, 0.5, 0], ["house", 0.3, 0, 1, 0.5, 0]] } }]), ADMIN, true)).body, { rows: 3, skipped: 2 });
assert.equal((await call("/admin/accounts", {}, "")).status, 401);
// one of our readers that arrives late is compared with everything already there
assert.ok((await call("/admin/accounts", {}, ADMIN)).body.accounts.every((a) => a.id && !("token_hash" in a)));
await call("/admin/readings", jl(tasks.map((t) => ({ reader: qwen, task: t.id, text: "the white horse here" }))), ADMIN, true);
await settle(); assert.equal((await settle()).added, 0);
const batch = JSON.stringify((await call("/api/batch?size=5&model=" + (await call("/api/models", { name: "other", provider: "y", settings: {}, terms: true }, ann)).body.model, undefined, ann)).body.items);
assert.ok(batch.length > 100 && !/house|"page"|word|"p0"|lang/.test(batch), "a batch says nothing about the page or the answer");

const res = (await call("/api/results", undefined, ann)).body, me = res.rows.find((r) => r.id === model);
const by = Object.fromEntries(res.readers.map((r) => [r.name, r.id]));
const near = (x, y) => assert.ok(Math.abs(x - y) <= 5.001e-4, `${x} ${y}`);
// Ann has one refused reading (all 20 letters differ); every other reading is one letter from Tesseract and equal to Qwen.
// The two runs of a picture are averaged, so that picture counts as 10.5 letters from Tesseract and 10 from Qwen.
assert.equal(me.refused, 1); assert.equal(me.accounts, 2); assert.equal(me.tasks, N);
near(me.agreement[by.Tesseract].value, 1 - (23 + 10.5) / (20 * 24));
near(me.agreement[by.Qwen].value, 1 - 10 / (20 * 24));
near(me.repeat.value, 1 - 20 / (20 * 24));
assert.equal(me.agreement[by.Tesseract].pages, 12);
assert.equal(me.word.value, 0); assert.equal(me.word.words, 6); assert.equal(me.word.pages, 3); assert.equal(me.ranked, false);
assert.equal(res.rows.find((r) => r.name === "Tesseract").word, null);
near(res.rows.find((r) => r.name === "Qwen").agreement[by.Tesseract].value, 0.95);
const ger = (await call("/api/results?lang=ger", undefined, ann)).body.rows.find((r) => r.id === model);
assert.equal(ger.tasks, 8); assert.deepEqual(ger.word, { pages: 2 }, "a share of too few pages isn't sent");
const turned = await call("/api/token", {}, ann), ann2 = turned.body.token;
assert.equal(turned.status, 200);
assert.equal((await call("/api/me", undefined, ann)).status, 401, "the old token stops working");
assert.equal(me.placed, 0); assert.equal(me.position[by.Tesseract].lines, null);
answer = JSON.stringify([{ text: "the white house here", box: [0, 0, 1000, 500] }, { text: "made up", box: [0, 700, 1000, 900] }]);
assert.equal((await run(ben, "--count", "50", "--boxes")).code, 0);
const boxes = (await call("/api/results", undefined, ben)).body.rows.find((r) => r.placed === N && !r.own);
near(boxes.position[by.Tesseract].lines.value, 2 / 3); near(boxes.agreement[by.Tesseract].value, 20 / 28);
assert.equal(boxes.position[by.Tesseract].words, null); assert.equal(boxes.position[by.Qwen].lines, null);

// Signing in with GitHub. Codes name the person; the stand-in checks the app's secret and the PKCE pair.
const month = 31 * 864e5, people = { cat: { id: 7, login: "cat-gh", created_at: "2015-01-01T00:00:00Z" }, kid: { id: 8, login: "kid", created_at: new Date(Date.now() - month + 2 * 864e5).toISOString() } };
let pkce = "", bad = false;
const hub = createServer((q, s) => {
  let b = ""; q.on("data", (c) => (b += c)).on("end", () => {
    if (q.url === "/user") { assert.ok(q.headers["user-agent"]); return bad ? s.writeHead(502).end("oops") : s.end(JSON.stringify(people[q.headers.authorization.slice(10)])); }
    const { client_id, client_secret, code, code_verifier } = JSON.parse(b);
    const ok = client_id === "app" && client_secret === "app-secret" && people[code] && createHash("sha256").update(code_verifier).digest("base64url") === pkce;
    s.end(JSON.stringify(ok ? { access_token: "gh-" + code } : { error: "bad_verification_code" }));
  });
}).listen(Number(process.env.GITHUB_PORT));
let visit = 0;   // each from its own address, or the sign-in limit would stop the test
const go = (path, cookies = "") => fetch(BASE + path, { redirect: "manual", headers: { cookie: cookies, "cf-connecting-ip": "192.0.2." + ++visit } });
const jar = (r, name) => r.headers.getSetCookie().find((c) => c.startsWith(`__Host-${name}=`)) ?? "";
const github = async (code, change = {}) => {
  const start = await go("/api/github"), to = new URL(start.headers.get("location")), set = jar(start, "github");
  assert.match(set, /; Secure; HttpOnly; SameSite=Lax$/);
  assert.equal(to.searchParams.get("scope"), null); assert.match(to.searchParams.get("redirect_uri"), /\/api\/github\/callback$/);
  pkce = to.searchParams.get("code_challenge");
  const r = await go(`/api/github/callback?${change.query ?? "code=" + code}&state=${change.state ?? to.searchParams.get("state")}`, change.cookie ?? set.split(";")[0]);
  assert.equal(r.status, 302);
  const why = new URL(r.headers.get("location"), BASE), token = jar(r, "token").split(";")[0];
  assert.deepEqual([...why.searchParams.keys()], ["github"], "nothing private in the address");
  return { why: why.searchParams.get("github"), token };
};
const signedIn = async (code) => {
  const { why, token } = await github(code);
  assert.equal(why, "ok");
  const r = await fetch(BASE + "/api/github/token", { method: "POST", headers: { cookie: token } });
  assert.match(jar(r, "token"), /^__Host-token=; .*Max-Age=0/);
  return (await r.json()).token;
};
assert.equal((await call("/api/signin")).body.github, true);
const lured = await fetch(BASE + "/api/github", { redirect: "manual", headers: { "sec-fetch-site": "cross-site" } });
assert.equal(lured.headers.get("location"), "/", "another site's link doesn't start a sign-in"); assert.equal(lured.headers.get("set-cookie"), null);
assert.equal((await github("cat", { state: "0".repeat(64) })).why, "failed");
assert.equal((await github("cat", { cookie: "" })).why, "failed");
assert.equal((await github("nobody")).why, "failed");
assert.equal((await github("", { query: "error=access_denied" })).why, "cancelled");
assert.equal((await github("kid")).why, "new");
bad = true; assert.equal((await github("cat")).why, "failed"); bad = false;
assert.equal((await call("/api/github/token", {})).status, 401);
const first = await signedIn("cat"), cat = await signedIn("cat");
assert.equal((await call("/api/me", undefined, first)).status, 401, "signing in again replaces the token");
const accounts = async () => (await call("/admin/accounts", {}, ADMIN)).body.accounts;
const mine = (await accounts()).filter((x) => x.github === 7);
assert.equal(mine.length, 1); assert.equal(mine[0].approved, 0); assert.equal(mine[0].name, "cat-gh");
assert.equal((await call("/api/me", undefined, cat)).body.approved, false);

// What an unconfirmed account sends is counted apart and changes nothing for the others.
const table = async (token) => (await call("/api/results", undefined, token)).body.rows;
const annNow = (await call("/api/signin", { invite: (await call("/admin/invites", { account: (await accounts())[0].id }, ADMIN)).body.invite, name: "Ann" })).body.token;
const before = (await table(annNow)).find((r) => r.id === model);
answer = "nothing like it";
assert.equal((await run(cat, "--count", "50")).code, 0);
assert.deepEqual((await table(annNow)).find((r) => r.id === model), before);
const apart = (await table(cat)).find((r) => r.id === model + "~");
assert.equal(apart.unconfirmed, true); assert.equal(apart.ranked, false); assert.equal(apart.accounts, 1); assert.equal(apart.tasks, N); assert.equal(apart.repeat, null, "unconfirmed runs aren't compared with other people's");
assert.ok(!(await table(annNow)).some((r) => r.unconfirmed), "a short unconfirmed run is listed only for the person who sent it");
const more = [];
for (const name of ["one", "two", "three"]) more.push(await call("/api/models", { name, provider: "y", terms: true }, cat));
assert.deepEqual(more.map((r) => r.status), [200, 200, 403]);
assert.equal((await call("/api/models", { name: "one", provider: "y", terms: true }, cat)).status, 200, "a model it already runs is no new one");
const sends = [];
const left = async () => (await call("/api/batch?size=20&model=" + more[0].body.model, undefined, cat)).body.items.length;
assert.equal(await left(), 2, "a batch is no longer than the allowance");
const sendX = async (task) => (await call("/api/readings", { model: more[0].body.model, task, text: "x" }, cat)).status;
for (const task of ["t0", "t0", "t1"]) {
  if (sends.length === 2) assert.equal(await left(), 1, "sending a reading again uses up nothing");
  sends.push(await sendX(task));
}
assert.deepEqual(sends, [200, 200, 200]);
assert.equal((await call("/api/me", undefined, cat)).body.trial.sent, 26);
// what was handed out before the allowance ran out (2 pictures for each of 3 models) is still taken; copies of the last one all count as sent
for (const task of ["t2", "t3", "t4", "t5", "t6"]) assert.equal(await sendX(task), 200);
assert.deepEqual(await Promise.all(["t7", "t7", "t7", "t7"].map(sendX)), [200, 200, 200, 200]);
assert.equal(await sendX("t8"), 403); assert.equal(await sendX("t1"), 200);
assert.equal((await call("/api/batch?model=" + more[1].body.model, undefined, cat)).status, 403);
assert.equal((await call("/admin/approve", { account: "a_none" }, ADMIN)).status, 404);
assert.equal((await call("/admin/approve", { account: mine[0].id }, ADMIN)).status, 200);
assert.equal((await call("/api/batch?model=" + more[1].body.model, undefined, cat)).status, 200);
await settle();
const joined = (await table(annNow)).find((r) => r.id === model);
assert.equal(joined.accounts, 3); assert.ok(joined.repeat.value < before.repeat.value);
await call("/admin/disable", { account: mine[0].id }, ADMIN);
assert.equal((await github("cat")).why, "stopped");
assert.deepEqual((await table(annNow)).find((r) => r.id === model), before);

answer = "x".repeat(7998) + "😀y";   // 8,001 units: cut without splitting the last sign
assert.equal((await run(ben, "--count", "1", "--extra", '{"seed":1}')).code, 0);
assert.equal((await call("/api/results", undefined, ben)).body.rows.find((r) => r.settings.includes("seed")).cut_off, 1);
// a picture the provider's filter turns down is a refused reading; a redirect to another host gets no key; --extra can't swap the model
reply = { head: [400], body: '{"error":{"code":"content_filter","message":"blocked"}}' };
assert.equal((await run(ben, "--count", "2", "--extra", '{"seed":2}')).code, 0);
assert.equal((await call("/api/results", undefined, ben)).body.rows.find((r) => r.settings.includes('"seed":2')).refused, 2);
assert.match((await run(ben, "--count", "2", "--extra", '{"seed":2}', "--price-in", "1", "--price-out", "1", "--max-cost", "5")).out, /stopped after 1: .* doesn't say how many tokens/);
reply = { head: [307, { location: "http://localhost:9/v1/chat/completions" }], body: "" };
const sent = await run(ben, "--count", "1", "--extra", '{"seed":3}');
assert.ok(sent.code !== 0 && /sends requests on to http:\/\/localhost:9/.test(sent.out), sent.out);
reply = null;
assert.match((await run(ben, "--extra", '{"model":"x"}')).out, /can't set model/);
// boxes piled on each other are left out, the text stays
answer = JSON.stringify(Array.from({ length: 200 }, () => ({ text: "a", box: [0, 0, 1000, 1000] })));
assert.equal((await run(ben, "--count", "1", "--boxes", "--extra", '{"seed":4}')).code, 0);
const heap = (await call("/api/results", undefined, ben)).body.rows.find((r) => r.settings.includes('"seed":4'));
assert.equal(heap.placed, 1); assert.equal(heap.refused, 0);
assert.equal((await call("/api/results?lang=xx", undefined, ben)).status, 400);
// a stopped account can't send, and its readings leave every figure
const { id } = (await accounts()).find((a) => a.name === "Ben");
for (const x of ["own", "nobody"]) assert.equal((await call("/admin/disable", { account: x }, ADMIN)).status, 404, "our own readings can't be taken out this way");
assert.equal((await call("/api/results", undefined, ben)).body.rows.find((r) => r.name === "Tesseract").tasks, N);
assert.equal((await call("/admin/disable", { account: id }, ADMIN)).status, 200);
assert.equal((await call("/api/readings", { model, task: "t1", text: "x" }, ben)).status, 401);

// More unconfirmed accounts than a reading is compared with run one model. Three of the last are approved and still get compared.
const crowd = [], shared = { name: "crowded", provider: "y", terms: true };
for (let i = 0; i < 35; i++) {
  people["c" + i] = { id: 100 + i, login: "c" + i, created_at: "2015-01-01T00:00:00Z" };
  crowd.push(await signedIn("c" + i));
}
const many = (await call("/api/models", shared, crowd[0])).body.model;
const has = async (token, id) => (await table(token)).find((r) => r.id === id);
await call("/api/readings", { model: many, task: "t1", text: "the white house here" }, crowd[0]);
assert.equal((await has(crowd[0], many + "~")).tasks, 1); assert.ok(!("only" in (await has(crowd[0], many + "~"))));
await call("/api/models", shared, crowd[1]);
assert.equal(await has(crowd[1], many + "~"), undefined, "naming someone else's model doesn't show what they sent");
for (const token of crowd.slice(1)) {
  await call("/api/models", shared, token);
  assert.equal((await call("/api/readings", { model: many, task: "t1", text: "the white house here" }, token)).status, 200);
}
assert.equal(await has(crowd[0], many + "~"), undefined, "nor does running it too");
for (const x of (await accounts()).filter((x) => x.github >= 132)) assert.equal((await call("/admin/approve", { account: x.id }, ADMIN)).status, 200);
assert.equal((await has(crowd[34], many)).accounts, 3); assert.equal((await has(crowd[34], many)).repeat, null);
assert.deepEqual((await call("/admin/pairs", {}, ADMIN)).body, { added: 3, next: null });
assert.equal((await has(crowd[34], many)).repeat.pages, 1);
assert.deepEqual((await call("/admin/pairs", {}, ADMIN)).body, { added: 0, next: null });
// the limit on models holds for requests at the same time
const burst = await Promise.all([1, 2, 3, 4, 5, 6].map((i) => call("/api/models", { name: "b" + i, provider: "y", terms: true }, crowd[0])));
assert.deepEqual(burst.map((r) => r.status).sort(), [200, 200, 403, 403, 403, 403]);
// a full page of boxes passes from an unconfirmed account; boxes stuffed with text don't
const line = (text, i) => [text, 0.123456789012345, i / 1001, 0.923456789012345, (i + 1) / 1001], full = Array.from({ length: 1000 }, (_, i) => line("ab\"cdef", i));
const boxed = (task, items) => call("/api/readings", { model: many, task, text: items.map((x) => x[0]).join("\n").slice(0, 8000), boxes: { unit: "line", source: "native", items } }, crowd[0]);
assert.ok(JSON.stringify(full).length > 65536);
assert.equal((await boxed("t2", full)).status, 200);
assert.equal((await boxed("t3", Array.from({ length: 200 }, (_, i) => line("y".repeat(500), i)))).status, 422);
// long texts are compared a few at a time
const big = (await call("/api/models", { name: "long", provider: "y", terms: true }, crowd[1])).body.model;
for (const i of [1, 2, 3]) {
  await call("/api/models", { name: "long", provider: "y", terms: true }, crowd[i]);
  for (const task of ["t1", "t2"]) assert.equal((await call("/api/readings", { model: big, task, text: "abc"[i - 1].repeat(8000) }, crowd[i])).status, 200);
}
for (const x of (await accounts()).filter((x) => [101, 102, 103].includes(x.github))) await call("/admin/approve", { account: x.id }, ADMIN);
// one of our readers arrives late with a long text: one reading alone then needs more than one step
const late = { name: "Late", provider: "ours", settings: {} };
assert.equal((await call("/admin/readings", jl([{ reader: late, task: "t1", text: "d".repeat(8000) }]), ADMIN, true)).body.skipped, 0);
const places = [];
for (let after = 0; after !== null; ) { const { status, body } = await call("/admin/pairs", { after }, ADMIN); assert.equal(status, 200); places.push(after = body.next); }
assert.ok(places.length > 3, `${places}`);
const long = await has(crowd[1], big), lateId = (await call("/api/results", undefined, crowd[1])).body.readers.find((r) => r.name === "Late").id;
assert.equal(long.repeat.pages, 2); assert.equal(long.agreement[lateId].pages, 1); assert.equal((await has(crowd[34], many)).agreement[lateId].pages, 1);
assert.equal((await settle()).added, 0);
// with ten readers of ours on a picture, people's runs of one model are still compared with each other
const tens = Array.from({ length: 10 }, (_, i) => ({ reader: { name: "Ten " + i, provider: "ours", settings: {} }, task: "t9", text: "the white house here" }));
assert.equal((await call("/admin/readings", jl(tens), ADMIN, true)).body.skipped, 0);
await settle();
const ten = (await call("/api/models", { name: "after ten", provider: "y", terms: true }, crowd[32])).body.model;
for (const i of [32, 33, 34]) {
  await call("/api/models", { name: "after ten", provider: "y", terms: true }, crowd[i]);
  assert.equal((await call("/api/readings", { model: ten, task: "t9", text: "the white house here" }, crowd[i])).status, 200);
}
assert.equal((await has(crowd[32], ten)).repeat.pages, 1);
assert.equal((await settle()).added, 0);
hub.close(); fake.close();
console.log("flow ok");
