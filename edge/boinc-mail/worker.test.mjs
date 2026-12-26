import assert from "node:assert/strict";
import test from "node:test";
import worker, { FROM, allowed } from "./worker.mjs";

const TOKEN = "t".repeat(40);
const GOOD = { to: "reader@example.org", subject: "Hello", text: "One line\n" };

function setup({ list = "reader@example.org", token = TOKEN, fail } = {}) {
  const sent = [];
  const env = {
    RELAY_TOKEN: token,
    ALLOWED_TO: list,
    EMAIL: { async send(m) { if (fail) throw fail; sent.push(m); return { messageId: "<id-1>" }; } },
  };
  return { env, sent };
}

async function post(env, body, { auth = `Bearer ${TOKEN}`, path = "/send", method = "POST" } = {}) {
  const response = await worker.fetch(new Request(`https://mail.example${path}`, {
    method,
    headers: auth ? { authorization: auth } : {},
    body: method === "POST" ? (typeof body === "string" ? body : JSON.stringify(body)) : undefined,
  }), env);
  return [response.status, await response.json()];
}

test("sends one message from the fixed sender", async () => {
  const { env, sent } = setup();
  const body = { ...GOOD, from: "someone@else.example", headers: { "X-A": "b" }, cc: "x@example.org" };
  assert.deepEqual(await post(env, body), [200, { id: "<id-1>" }]);
  assert.deepEqual(sent, [{ ...GOOD, from: FROM, headers: { "Auto-Submitted": "auto-generated" } }]);
});

test("refuses a missing, wrong or unset token", async () => {
  const { env, sent } = setup();
  for (const auth of [null, "Bearer wrong", TOKEN, `Bearer ${TOKEN}x`]) {
    assert.equal((await post(env, GOOD, { auth }))[0], 401);
  }
  for (const token of [undefined, "", "short"]) {
    const other = setup();
    other.env.RELAY_TOKEN = token;
    assert.equal((await post(other.env, GOOD, { auth: `Bearer ${token ?? ""}` }))[0], 401);
  }
  assert.equal(sent.length, 0);
});

test("sends only to allowed recipients, and to nobody when the list is unset", async () => {
  const { env, sent } = setup();
  assert.deepEqual(await post(env, { ...GOOD, to: "other@example.org" }), [403, { error: "recipient_not_allowed" }]);
  assert.equal(sent.length, 0);
  assert.equal((await post(env, { ...GOOD, to: "reader@Example.ORG" }))[0], 200);
  assert.equal((await post(env, { ...GOOD, to: "Reader@example.org" }))[0], 403);
  for (const list of [undefined, "", " , "]) assert.equal(allowed("a@example.org", list), false);
  assert.equal(allowed("a@example.org", "*"), true);
});

test("counts a subject in characters, as sendmail.py does", async () => {
  const { env } = setup();
  assert.equal((await post(env, { ...GOOD, subject: "😀".repeat(300) }))[0], 200);
  assert.equal((await post(env, { ...GOOD, subject: "😀".repeat(301) }))[0], 400);
});

test("takes the largest message sendmail.py posts, at its longest in JSON", async () => {
  const { env, sent } = setup();
  assert.equal((await post(env, { ...GOOD, text: "\u0001".repeat(200 * 1024) }))[0], 200);
  assert.equal(sent[0].text.length, 200 * 1024);
});

test("refuses malformed messages", async () => {
  const { env, sent } = setup({ list: "*" });
  const bad = [
    ["to", { ...GOOD, to: "a@example.org, b@example.org" }], ["to", { ...GOOD, to: "A <a@example.org>" }],
    ["to", { ...GOOD, to: ["a@example.org"] }], ["to", { ...GOOD, to: "a@example.org\nBcc: b@example.org" }],
    ["to", { ...GOOD, to: "a@localhost" }], ["to", null],
    ["subject", { ...GOOD, subject: "a\r\nBcc: b@example.org" }], ["subject", { ...GOOD, subject: " " }],
    ["subject", { ...GOOD, subject: "x".repeat(301) }],
    ["body", { to: GOOD.to, subject: "x" }], ["body", { ...GOOD, html: 3 }], ["json", "{"],
  ];
  for (const [error, body] of bad) {
    assert.deepEqual(await post(env, body), [400, { error }], JSON.stringify(body));
  }
  assert.deepEqual(await post(env, { ...GOOD, text: "x".repeat(1300 * 1024) }), [413, { error: "too_large" }]);
  assert.equal((await post(env, GOOD, { path: "/" }))[0], 404);
  assert.equal((await post(env, null, { method: "GET" }))[0], 405);
  assert.equal(sent.length, 0);
});

test("a send failure answers with its code and no address", async () => {
  const known = Object.assign(new Error("reader@example.org is suppressed"), { code: "E_RECIPIENT_SUPPRESSED" });
  assert.deepEqual(await post(setup({ fail: known }).env, GOOD), [502, { error: "E_RECIPIENT_SUPPRESSED" }]);
  const other = Object.assign(new Error("x"), { code: "reader@example.org" });
  assert.deepEqual(await post(setup({ fail: other }).env, GOOD), [502, { error: "send_failed" }]);
});
