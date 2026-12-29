// Walks the whole site against a running local Worker: invites, sign-in, run.py with a stand-in model, scores and refusals.
//   node dev/flow.mjs --base http://127.0.0.1:8791   (ADMIN_TOKEN in the environment)
import assert from "node:assert/strict";
import { createServer } from "node:http";
import { spawn } from "node:child_process";
const arg = (n) => process.argv[process.argv.indexOf("--" + n) + 1];
const BASE = arg("base"), PY = process.env.PYTHON ?? "python3", ADMIN = process.env.ADMIN_TOKEN;
const call = async (path, body, token, raw) => {
  const r = await fetch(BASE + path, { method: body === undefined ? "GET" : "POST", headers: token ? { authorization: "Bearer " + token } : {}, body: raw ? body : body === undefined ? undefined : JSON.stringify(body) });
  return { status: r.status, body: await r.json().catch(() => null) };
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

let calls = 0, answer = "the white horse here";
const fake = createServer((q, s) => {
  let b = ""; q.on("data", (c) => (b += c)).on("end", () => {
    calls++;
    assert.equal(q.headers.authorization, "Bearer provider-key");
    if (calls === 2) { s.writeHead(429, { "retry-after": "0" }); return s.end("{}"); }
    s.end(JSON.stringify({ choices: [{ finish_reason: "stop", message: { content: calls === 3 ? "mail me@example.com" : answer } }], usage: { prompt_tokens: 1000, completion_tokens: 100 } }));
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
const stop = await run(ann, "--count", "12", "--price-in", "1000", "--price-out", "1000", "--max-cost", "2.5");
assert.match(stop.out, /stopped at \$2\.2/);
const rest = await run(ann, "--count", "50");
assert.match(rest.out, /nothing left to read/, rest.out);
assert.equal((await run(ben, "--count", "50")).code, 0);

const meA = (await call("/api/me", undefined, ann)).body, model = meA.models[0].id;
assert.equal(meA.models[0].done, N);
assert.equal((await call("/api/readings", { model, task: "t1", text: "changed" }, ann)).status, 200);
assert.equal((await call("/api/readings", { model: "m_x", task: "t1", text: "x" }, ann)).status, 404);
assert.equal((await call("/api/readings", { model, task: "t1", text: "x".repeat(8001) }, ann)).status, 400);
assert.equal((await call("/api/readings", { model, task: "t1", text: "a@b.com" }, ann)).status, 422);
assert.equal((await call("/api/models", { ...tess, terms: true }, ann)).status, 409);
assert.equal((await call("/api/models", { name: "x", provider: "y" }, ann)).status, 400);
// one of our readers that arrives late is compared with everything already there
assert.ok((await call("/admin/accounts", {}, ADMIN)).body.accounts.every((a) => a.id && !("token_hash" in a)));
await call("/admin/readings", jl(tasks.map((t) => ({ reader: qwen, task: t.id, text: "the white horse here" }))), ADMIN, true);
const batch = JSON.stringify((await call("/api/batch?size=5&model=" + (await call("/api/models", { name: "other", provider: "y", settings: {}, terms: true }, ann)).body.model, undefined, ann)).body.items);
assert.ok(batch.length > 100 && !/house|"page"|word|"p0"|lang/.test(batch), "a batch says nothing about the page or the answer");

const res = (await call("/api/results", undefined, ann)).body, me = res.rows.find((r) => r.id === model);
const by = Object.fromEntries(res.readers.map((r) => [r.name, r.id]));
const near = (x, y) => assert.ok(Math.abs(x - y) < 1e-9, `${x} ${y}`);
// Ann has one refused reading (all 20 letters differ); every other reading is one letter from Tesseract and equal to Qwen.
assert.equal(me.refused, 1); assert.equal(me.accounts, 2); assert.equal(me.tasks, N);
near(me.agreement[by.Tesseract].value, 1 - (1 * 47 + 20) / (20 * 48));
near(me.agreement[by.Qwen].value, 1 - 20 / (20 * 48));
near(me.repeat.value, 1 - 40 / (20 * 48));
assert.equal(me.agreement[by.Tesseract].pages, 12);
assert.equal(me.word.value, 0); assert.equal(me.word.words, 6); assert.equal(me.word.pages, 3); assert.equal(me.ranked, false);
assert.equal(res.rows.find((r) => r.name === "Tesseract").word, null);
near(res.rows.find((r) => r.name === "Qwen").agreement[by.Tesseract].value, 0.95);
assert.equal((await call("/api/results?lang=ger", undefined, ann)).body.rows.find((r) => r.id === model).tasks, 8);
assert.equal((await call("/api/token", {}, ann)).status, 200);
assert.equal((await call("/api/me", undefined, ann)).status, 401, "the old token stops working");
assert.equal(me.placed, 0); assert.equal(me.position[by.Tesseract].lines, null);
answer = JSON.stringify([{ text: "the white house here", box: [0, 0, 1000, 500] }, { text: "made up", box: [0, 700, 1000, 900] }]);
assert.equal((await run(ben, "--count", "50", "--boxes")).code, 0);
const boxes = (await call("/api/results", undefined, ben)).body.rows.find((r) => r.placed === N && !r.own);
near(boxes.position[by.Tesseract].lines.value, 2 / 3); near(boxes.agreement[by.Tesseract].value, 20 / 28);
assert.equal(boxes.position[by.Tesseract].words, null); assert.equal(boxes.position[by.Qwen].lines, null);
fake.close();
console.log("flow ok");
