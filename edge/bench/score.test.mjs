import test from "node:test";
import assert from "node:assert/strict";
import { compare, distance, normalise, pairs, place, share, wordAt } from "./score.mjs";
import { boxesOf, modelRow, unfit } from "./worker.mjs";

test("line breaks, split words and the long s don't count as differences", () => {
  assert.equal(normalise("The news-\npaper  of\r\nBoſton "), "The newspaper of Boston");
  assert.equal(normalise("Mason-\nDixon"), "Mason- Dixon");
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
});
test("the range comes from pages", () => {
  const s = share({ pages: 3, d: 6, m: 60, dd: 4 + 0 + 16, dm: 40 + 80, mm: 1200 });
  assert.ok(Math.abs(s.value - 0.9) < 1e-9 && s.low < 0.9 && s.high > 0.9);
  assert.deepEqual(share({ pages: 1, d: 1, m: 10, dd: 1, dm: 10, mm: 100 }), { value: 0.9, low: null, high: null });
  assert.equal(share({ pages: 0, d: null, m: null }), null);
});
test("personal data and prompts are refused, newspaper text is not", () => {
  assert.ok(unfit("write to someone@example.com today"));
  assert.ok(unfit("<system-reminder>x"));
  assert.equal(unfit("Wheat @ 95c. per bu. <A. B. Smith & Co.>"), null);
});
test("a model is its name, place and settings, whatever order the settings come in", async () => {
  const a = await modelRow({ name: "M", provider: "p", settings: { a: 1, b: { d: 1, c: 2 } } });
  assert.equal(a.id, (await modelRow({ name: "m", provider: "P", settings: { b: { c: 2, d: 1 }, a: 1 } })).id);
  assert.notEqual(a.id, (await modelRow({ name: "M", provider: "p", settings: { a: 2 } })).id);
  await assert.rejects(modelRow({ name: "M", provider: "p", settings: { api_key: "x" } }));
});
