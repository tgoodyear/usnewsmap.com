// A pretend model for trying the site with real pictures: it looks the picture up and returns the known text with letters dropped.
//   node dev/standin.mjs --dir DIR --drop 0.03 --port 8796
import { createHash } from "node:crypto";
import { createServer } from "node:http";
import { readFileSync } from "node:fs";
const arg = (n) => process.argv[process.argv.indexOf("--" + n) + 1];
const rows = (f) => readFileSync(`${arg("dir")}/${f}.jsonl`, "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l));
const sha = (b) => createHash("sha256").update(b).digest("hex");
const text = new Map(rows("readings").map((r) => [r.task, r.text])), task = new Map(rows("tasks").map((t) => [t.image, t]));
const known = new Map(rows("images").map((i) => { const t = task.get(i.key); return [sha(readFileSync(i.path)), text.get(t.id) ?? "x ".repeat(Math.round(20 * t.word_at)) + t.word + " x".repeat(Math.round(20 * (1 - t.word_at)))]; }));
createServer((q, s) => {
  let b = ""; q.on("data", (c) => (b += c)).on("end", () => {
    const url = JSON.stringify(JSON.parse(b)).match(/base64,([A-Za-z0-9+/=]+)/)[1], t = known.get(sha(Buffer.from(url, "base64"))) ?? "";
    s.end(JSON.stringify({ choices: [{ finish_reason: "stop", message: { content: [...t].filter(() => Math.random() >= +arg("drop")).join("") } }], usage: { prompt_tokens: 800, completion_tokens: t.length >> 2 } }));
  });
}).listen(+arg("port"), "127.0.0.1");
