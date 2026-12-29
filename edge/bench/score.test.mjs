import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { DatabaseSync } from "node:sqlite";
import { compare, distance, normalise, pairs, piled, place, share, wordAt } from "./score.mjs";
import { BOX_INSTRUCTION, INSTRUCTION, boxesOf, held, modelRow, ranks, results, unfit } from "./worker.mjs";

test("line breaks, split words and the long s don't count as differences", () => {
  assert.equal(normalise("The news-\npaper  of\r\nBoſton "), "The newspaper of Boston");
  assert.equal(normalise("Mason-\nDixon, 1915-\n16"), "Mason-Dixon, 1915-16");
  assert.deepEqual(compare("The news-\npaper", "The newspaper"), { d: 0, m: 13 });
});
test("distance matches a plain table on random strings", () => {
  const slow = (a, b) => {
    const t = Array.from({ length: a.length + 1 }, (_, i) => Array.from({ length: b.length + 1 }, (_, j) => (i && j ? 0 : i + j)));
    for (let i = 1; i <= a.length; i++) for (let j = 1; j <= b.length; j++) t[i][j] = Math.min(t[i - 1][j] + 1, t[i][j - 1] + 1, t[i - 1][j - 1] + (a[i - 1] !== b[j - 1]));
    return t[a.length][b.length];
  };
  let seed = 7;
  const rnd = (n) => (seed = (seed * 48271) % 2147483647) % n;
  for (let k = 0; k < 500; k++) {
    const mk = () => Array.from({ length: rnd(12) }, () => "abc"[rnd(3)]).join("");
    const a = mk(), b = mk();
    assert.equal(distance(a, b), slow(a, b), `${a} ${b}`);
  }
  assert.equal(distance("\u{10480}a", "a"), 1);
});
test("comparison is the same both ways, and nothing against something is all different", () => {
  assert.deepEqual(compare("abc", "abcd"), compare("abcd", "abc"));
  assert.deepEqual(compare("", "abcd"), { d: 4, m: 4 });
});
test("the settled word counts only near its place in the line", () => {
  const line = "in the year of our Lord one thousand he rode in";
  assert.equal(wordAt(line, "in", 0.02), true);
  assert.equal(wordAt(line, "in", 0.5), false);
  assert.equal(wordAt("the “year,” of", "year", 0.5), true);
  assert.equal(wordAt("", "year", 0.5), false);
  for (const [read, word] of [["YEAR", "year"], ["103 1/2", "x"], ["1031/2", "103½"], ["don’t", "Dont"], ["ﬁne", "fine"], ["to-day", "today"]])
    assert.equal(wordAt(read, word, 0.5), word !== "x", `${read} ${word}`);
  assert.equal(wordAt("yean", "year", 0.5), false);
  assert.equal(wordAt("lot 103 1/2 sold", "103½", 0.5), true);
  assert.equal(wordAt("lot 103½ sold", "103 1/2", 0.5), true);
  assert.equal(wordAt("lot 10 3 sold", "103", 0.5), false, "only a fraction joins the number before it");
});
test("boxes pair one to one, and missing or made-up boxes count", () => {
  const w = (t, x0, x1, n = 0) => [t, x0, n / 10, x1, n / 10 + 0.05, n];
  const a = { unit: "word", items: [w("the", 0, 0.1), w("cat", 0.2, 0.3), w("sat", 0.4, 0.5, 1)] };
  assert.deepEqual(place(a, a), { lines: 4, lines_of: 4, words: 6, words_same: 6, words_of: 6 });
  const b = { unit: "word", items: [w("the", 0, 0.1), w("oat", 0.21, 0.31), w("sat", 0.7, 0.8, 1), w("x", 0.9, 1, 1)] };
  assert.deepEqual(place(a, b), { lines: 2, lines_of: 4, words: 4, words_same: 2, words_of: 7 });
  assert.deepEqual(place(b, a), place(a, b));
  const l = { unit: "line", items: [["the cat", 0, 0, 0.3, 0.05, 0]] };
  assert.deepEqual(place(a, l), { lines: 2, lines_of: 3, words: null, words_same: null, words_of: null });
  assert.equal(pairs([w("a", 0, 0.1), w("b", 0, 0.1)], [w("a", 0, 0.1)]).length, 1, "a box is used once");
  assert.equal(place(a, { unit: "line", items: [] }).lines, 0);
});
test("boxes are checked", () => {
  assert.equal(boxesOf(undefined), null);
  assert.deepEqual(boxesOf({ unit: "line", source: "native", items: [["a", -1, 0, 2, 0.5]] }).items, [["a", 0, 0, 1, 0.5, 0]]);
  for (const items of [[["a", 0.5, 0, 0.5, 1]], [["a", 0, 0, NaN, 1]], [[1, 0, 0, 1, 1]], "x"]) assert.throws(() => boxesOf({ unit: "line", source: "native", items }));
  assert.throws(() => boxesOf({ unit: "word", source: "native", items: [["a", 0, 0, 1, 1]] }), /line number/);
  const pile = Array.from({ length: 1000 }, () => ["a", 0, 0, 1, 1]);
  assert.equal(piled(pile), 499500);
  assert.throws(() => boxesOf({ unit: "line", source: "native", items: pile }), /on top of each other/);
});
test("the range comes from pages", () => {
  const s = share({ pages: 3, d: 6, m: 60, dd: 4 + 0 + 16, dm: 40 + 80, mm: 1200 });
  assert.ok(Math.abs(s.value - 0.9) < 1e-9 && s.low < 0.9 && s.high > 0.9);
  assert.deepEqual(share({ pages: 1, d: 1, m: 10, dd: 1, dm: 10, mm: 100 }), { value: 0.9, low: null, high: null });
  assert.equal(share({ pages: 0, d: null, m: null }), null);
  assert.deepEqual(share({ pages: 9, d: 0, m: 90, dd: 0, dm: 0, mm: 900 }), { value: 1, low: null, high: null }, "no spread, no range");
});
test("personal data and prompts are refused, newspaper text is not", () => {
  assert.ok(unfit("write to someone@example.com today"));
  assert.ok(unfit("<system-reminder>x"));
  assert.ok(unfit("a.b+c@mail.example.co.uk"));
  const at = Date.now();
  for (const c of ["a", "a@", "a.", "@a."]) unfit(c.repeat(8000 / c.length));
  assert.ok(Date.now() - at < 1000, "a long run of letters is checked quickly");
  for (const s of [INSTRUCTION, BOX_INSTRUCTION]) for (const part of s.split(". ").filter((x) => x.length > 45)) assert.ok(unfit("x " + part.toUpperCase().replaceAll(" ", "\n") + ". y"), part);
  for (const s of ["Eggs 18@20c.doz.", "Wheat 95@96c.per bu", "oats 1.10@1.15.per bu", "corn 40½@41½c.per bu", "99½@99ct.lb\nComestible"]) assert.equal(unfit(s), null, s);
  for (const s of ["12345@163.com", "18@20c.doz. or a@b.com", "joe18@20c.com", "18@3dprint.com", "18@20c.com", "18@20c.per.com", "18@20c.perl", '"jane doe"@example.com', "“jane doe”@example.com"]) assert.ok(unfit(s), s);
  assert.equal(unfit("Wheat @ 95c. per bu. <A. B. Smith & Co.>"), null);
});
test("a model is its name, place and settings, whatever order the settings come in", async () => {
  const a = await modelRow({ name: "M", provider: "p", settings: { a: 1, b: { d: 1, c: 2 } } });
  assert.equal(a.id, (await modelRow({ name: "m", provider: "P", settings: { b: { c: 2, d: 1 }, a: 1 } })).id);
  assert.notEqual(a.id, (await modelRow({ name: "M", provider: "p", settings: { a: 2 } })).id);
  const list = (o) => modelRow({ name: "M", provider: "p", settings: { tools: [o, 1] } });
  assert.equal((await list({ a: 1, b: 2 })).id, (await list({ b: 2, a: 1 })).id);
});
test("a key is refused in a model's settings, other settings with token in the name are not", async () => {
  const put = (settings, name = "M") => modelRow({ name, provider: "p", settings });
  for (const s of [{ api_key: "x" }, { token: "x" }, { "Access-Token": "x" }, { a: [{ bearer: "x" }] }, { headers: { Authorization: "x" } }, { client_secret: "x" }, { note: "sk-" + "a1".repeat(12) }, { h: "Bearer abcdefgh1234" },
    { subscription_key: "x" }, { client_key: "x" }, { "Ocp-Apim-Subscription-Key": "x" }, { extra: "0f".repeat(16) }, { list: ["0F".repeat(32)] }, { id: "0f1e2d3c-0f1e-0f1e-0f1e-0f1e2d3c4b5a" }])
    await assert.rejects(put(s), /must not hold a key/, JSON.stringify(s));
  await assert.rejects(put({}, "gh" + "p_" + "a1".repeat(18)), /must not hold a key/);
  await put({ max_tokens: 1, max_completion_tokens: 2, stop_token_ids: [3], prompt_cache_key: "a", keywords: ["b"], revision: "0f".repeat(20), weights_sha256: "0f".repeat(32) });
});
test("a share of too few pages is held back, and a place needs three people who each agree with the others", () => {
  assert.deepEqual(held({ value: 0.9, low: 0.8, high: 1, pages: 99, words: 5 }, 100), { pages: 99 });
  assert.deepEqual(held({ value: 0.98765, low: null, high: 0.99999, pages: 100 }, 100), { value: 0.988, low: null, high: 1, pages: 100 });
  assert.equal(held({ value: 0.987, pages: 100 }, 100, 2).value, 0.99);
  assert.equal(held(null, 100), null);
  const word = { pages: 300, value: 0.9 }, repeat = { value: 0.97 }, one = { pages: 100, d: 5, m: 100 };
  assert.equal(ranks(word, repeat, [one, one, one]), true);
  for (const bad of [[word, repeat, [one, one, { ...one, pages: 99 }]], [word, repeat, [one, one, { ...one, d: 6 }]], [word, { value: 0.94 }, [one, one, one]], [{ ...word, pages: 299 }, repeat, [one, one, one]], [null, repeat, [one, one, one]], [word, null, []]])
    assert.ok(!ranks(...bad));
});

// The figures on a real SQLite database: one model with settled words on 300 pages, and the given rows [page, account, other, d, m].
const figures = async (rows) => {
  const db = new DatabaseSync(":memory:", { enableForeignKeyConstraints: false });
  db.exec(readFileSync(new URL("schema.sql", import.meta.url), "utf8"));
  const task = db.prepare("INSERT INTO tasks (id, ord, lang, page, image, width, height) VALUES (?, ?, 'eng', ?, ?, 1, 1)");
  const reading = db.prepare("INSERT INTO readings (task, model, account, text, status, word_ok, at) VALUES (?, 'm', 'a', 'x', 'ok', 1, 1)");
  const row = db.prepare("INSERT INTO compared (task, model, account, against, other, d, m) VALUES (?, 'm', ?, 'self', ?, ?, ?)");
  db.exec("INSERT INTO models (id, name, provider, settings, own, created) VALUES ('m', 'one', 'x', '{}', 0, 1)");
  for (let i = 0; i < 300; i++) { task.run("t" + i, i, "p" + i, "i" + i); reading.run("t" + i); }
  for (const [page, ...r] of rows) row.run("t" + page, ...r);
  const prepare = (sql) => ({ bind: (...v) => ({ all: () => db.prepare(sql).all(...v) }) });
  const env = { DB: { prepare, batch: async (qs) => qs.map((q) => ({ results: q.all() })) } };
  return (await results(env, null)).rows[0];
};
const each = (n, f) => Array.from({ length: n }, (_, i) => f(i)).flat();
test("an account's repeat counts a picture once, however many others read it", async () => {
  // a differs from b and c by 7.2%. d agrees with everyone on 90 pages: counted by row, a would reach 95.03%. By picture it is 94.96%.
  const rows = (off) => each(100, (i) => [[i, "a", "b", off, 10000], [i, "a", "c", off, 10000], [i, "b", "c", 0, 10000], ...(i < 90 ? ["a", "b", "c"].map((x) => [i, x, "d", 0, 10000]) : [])]);
  assert.equal((await figures(rows(720))).ranked, false);
  assert.equal((await figures(rows(700))).ranked, true);
});
test("two empty readings of a picture don't count as a page", async () => {
  const m = await figures(each(100, (i) => [[i, "a", "b", 0, i ? 0 : 20]]));
  assert.deepEqual(m.repeat, { pages: 1 });
  const three = each(100, (i) => [["a", "b"], ["a", "c"], ["b", "c"]].map((x) => [i, ...x, 0, i ? 0 : 20]));
  assert.equal((await figures(three)).ranked, false);
});
