import test from "node:test";
import assert from "node:assert/strict";
import { compare, distance, normalise, share, wordAt } from "./score.mjs";
import { modelRow, unfit } from "./worker.mjs";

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
