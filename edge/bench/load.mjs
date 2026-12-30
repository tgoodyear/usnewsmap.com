// Loads a set made by pack.py: pictures, tasks, then our own readings, then what those are compared with. Safe to run again.
//   ADMIN_TOKEN=... node load.mjs --base URL --dir DIR [--images DIR] [--readings-from N]
//   --images: where the pictures are, as <key>.  --readings-from: skip pictures, tasks and the first N readings (to go on after a stop)
import { readFile } from "node:fs/promises";
const arg = (n) => { const i = process.argv.indexOf("--" + n); return i < 0 ? null : process.argv[i + 1]; };
const base = arg("base"), dir = arg("dir"), pics = arg("images"), head = { authorization: "Bearer " + process.env.ADMIN_TOKEN };
if (!base || !dir || !process.env.ADMIN_TOKEN) { console.error("need --base, --dir and ADMIN_TOKEN"); process.exit(2); }
// Every route here can be sent twice, so a dropped connection or a server error is tried again.
const post = async (path, body, tries = 5) => {
  let problem;
  for (let n = 0; n < tries; n++) {
    if (n) await new Promise((r) => setTimeout(r, 2000 * 2 ** n));
    try {
      const r = await fetch(base + path, { method: "POST", headers: head, body, signal: AbortSignal.timeout(120000) });
      if (r.ok) return await r.json();
      problem = `${r.status} ${(await r.text()).slice(0, 200)}`;
      if (r.status < 500 && r.status !== 429) break;
    } catch (e) { problem = e.cause?.code ?? e.message; }
  }
  throw new Error(`${path}: ${problem}`);
};
const lines = async (f) => (await readFile(`${dir}/${f}.jsonl`, "utf8")).split("\n").filter(Boolean);
const from = Number(arg("readings-from") ?? 0);
const images = from ? [] : (await lines("images")).map((l) => JSON.parse(l));
let next = 0;
await Promise.all(Array.from({ length: 8 }, async () => {
  while (next < images.length) { const i = images[next++]; await post("/admin/image/" + i.key, await readFile(pics ? `${pics}/${i.key}` : i.path)); }
}));
console.log("pictures", images.length);
for (const [f, size] of [["tasks", 500], ["readings", 100]]) {
  if (from && f === "tasks") continue;
  const rows = (await lines(f)).slice(f === "readings" ? from : 0); let skipped = 0;
  for (let i = 0; i < rows.length; i += size) {
    skipped += (await post("/admin/" + f, rows.slice(i, i + size).join("\n"))).skipped ?? 0;
    if (i % 1000 === 0) console.log(f, (f === "readings" ? from : 0) + i + size);
  }
  console.log(f, rows.length, "skipped", skipped);
}
let added = 0;
for (let after = 0, n = 0; after !== null; n++) {
  const r = await post("/admin/pairs", JSON.stringify({ after }));
  added += r.added; after = r.next;
  if (n % 100 === 99) console.log("comparisons", added);
}
console.log("comparisons", added);
