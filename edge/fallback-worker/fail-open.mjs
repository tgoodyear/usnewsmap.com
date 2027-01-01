// Sets every route of one Worker in one zone to fail open, then reads them back.
// `wrangler deploy` recreates the routes, and a new route fails closed: on Workers
// Free, once the day's requests are spent, it answers with error 1027 instead of
// skipping the Worker (README.md, Configuration). deploy.sh runs this after each deploy.
//
//   CLOUDFLARE_API_TOKEN=... node fail-open.mjs --zone usnewsmap.com --script usnm-fallback
//
// The token needs Workers Routes Write, which the deploy token has.
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";

const API = "https://api.cloudflare.com/client/v4";

async function call(token, method, path, body) {
  const response = await fetch(`${API}${path}`, {
    method,
    headers: { Authorization: `Bearer ${token}`, ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  const json = await response.json().catch(() => null);
  if (!response.ok || !json?.success) {
    const why = json?.errors?.map((e) => e.message).join("; ") || response.statusText;
    throw Object.assign(new Error(`${method} ${path}: ${response.status} ${why}`), { status: response.status });
  }
  return json.result;
}

/** Sets `script`'s routes in `zone` to fail open; returns their patterns, read back. */
export async function failOpen(token, zone, script, { attempts = 6, delayMs = 2000, settleReads = 7, settleMs = 5000, log = () => {}, sleep = (ms) => new Promise((r) => setTimeout(r, ms)) } = {}) {
  const zones = await call(token, "GET", `/zones?name=${encodeURIComponent(zone)}`);
  if (zones.length !== 1) throw new Error(`zone ${zone}: found ${zones.length}`);
  const routesPath = `/zones/${zones[0].id}/workers/routes`;
  const updated = new Set();
  /** Updates the routes in `closed` that this run has not updated yet; returns how many are gone. */
  const open = async (closed) => {
    let gone = 0;
    for (const r of closed.filter((r) => !updated.has(r.id))) {
      try {
        await call(token, "PUT", `${routesPath}/${r.id}`, {
          pattern: r.pattern, script: r.script, request_limit_fail_open: true,
        });
        updated.add(r.id);
      } catch (error) {
        if (error.status !== 404) throw error;
        gone++;
      }
    }
    return gone;
  };
  const list = async () => (await call(token, "GET", routesPath)).filter((r) => r.script === script);
  const failClosed = (r) => r.request_limit_fail_open !== true;
  // A deploy replaces the routes, and the new ones fail closed. Right after it the list can still
  // show the old ones, some or all, or none. So read on for 30 s, until this run has updated every
  // route in the list.
  for (let read = 1; read <= settleReads; read++) {
    const mine = await list();
    const closedNow = mine.filter(failClosed);
    const gone = await open(closedNow);
    log(`routes list, read ${read}: ${closedNow.length} of ${mine.length} fail closed, ${gone} no longer exist`);
    if (mine.length > 0 && mine.every((r) => updated.has(r.id))) break;
    if (read < settleReads) await sleep(settleMs);
  }
  // The routes list can lag behind a successful PUT, so read back a few times with a growing wait
  // before calling the update lost. A route first updated here starts the count again.
  let after = [];
  for (let attempt = 1; attempt <= attempts; attempt++) {
    after = await list();
    const closedNow = after.filter(failClosed);
    if (after.length > 0 && closedNow.length === 0) break;
    const before = updated.size;
    await open(closedNow);
    if (updated.size > before) attempt = 1;
    if (attempt < attempts) await sleep(delayMs * 2 ** (attempt - 1));
  }
  if (after.length === 0) throw new Error(`no routes for ${script} in ${zone}`);
  const closed = after.filter(failClosed);
  if (closed.length) {
    const seen = closed.map((r) => `${r.pattern} (request_limit_fail_open=${r.request_limit_fail_open})`);
    throw new Error(`still fail closed after the update and ${attempts} read-backs: ${seen.join(", ")}`);
  }
  return after.map((r) => r.pattern);
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const { values } = parseArgs({ options: { zone: { type: "string" }, script: { type: "string" } } });
  const token = process.env.CLOUDFLARE_API_TOKEN;
  if (!token || !values.zone || !values.script) {
    console.error("usage: CLOUDFLARE_API_TOKEN=... node fail-open.mjs --zone ZONE --script WORKER");
    process.exit(2);
  }
  try {
    const patterns = await failOpen(token, values.zone, values.script, { log: console.log });
    console.log(`fail open: ${patterns.join(", ")}`);
  } catch (error) {
    console.error(`error: ${error.message}`);
    process.exit(1);
  }
}
