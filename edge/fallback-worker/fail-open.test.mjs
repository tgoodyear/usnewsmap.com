import assert from "node:assert/strict";
import { test } from "node:test";
import { failOpen } from "./fail-open.mjs";

/** A fake routes API holding `routes`; `stick: false` ignores the failure-mode update.
 * The first `replacedReads` reads show the routes from before the deploy, which
 * can't be updated and fail open unless `replacedOpen` is false. */
function api(t, routes, { stick = true, staleReads = 0, replacedReads = 0, replacedOpen = true } = {}) {
  let stale = staleReads;
  let replaced = replacedReads;
  const pending = [];
  const calls = [];
  t.mock.method(globalThis, "fetch", async (url, init = {}) => {
    const path = new URL(url).pathname.replace("/client/v4", "");
    const method = init.method ?? "GET";
    calls.push(`${method} ${path}`);
    const ok = (result) => new Response(JSON.stringify({ success: true, result }));
    if (path === "/zones") return ok([{ id: "z1" }]);
    if (method === "GET" && path === "/zones/z1/workers/routes") {
      if (replaced > 0) {
        replaced--;
        return ok(routes.map((r) => ({ ...r, id: `old-${r.id}`, request_limit_fail_open: replacedOpen })));
      }
      if (stale > 0 && pending.length) {
        stale--;
        return ok(structuredClone(routes).map((r) => (pending.includes(r.id) ? { ...r, request_limit_fail_open: false } : r)));
      }
      return ok(structuredClone(routes));
    }
    const route = routes.find((r) => path === `/zones/z1/workers/routes/${r.id}`);
    if (method === "PUT" && route) {
      const body = JSON.parse(init.body);
      assert.equal(body.pattern, route.pattern);
      assert.equal(body.script, route.script);
      pending.push(route.id);
      if (stick) route.request_limit_fail_open = body.request_limit_fail_open;
      return ok(route);
    }
    return new Response(JSON.stringify({ success: false, errors: [{ message: "not found" }] }), { status: 404 });
  });
  return calls;
}

const fast = { delayMs: 0, sleep: async () => {} };
const routes = () => [
  { id: "a", pattern: "usnewsmap.com/*", script: "usnm-fallback", request_limit_fail_open: false },
  { id: "b", pattern: "www.usnewsmap.com/*", script: "usnm-fallback", request_limit_fail_open: true },
  { id: "c", pattern: "drill.usnewsmap.com/*", script: "usnm-fallback-drill", request_limit_fail_open: false },
];
const allClosed = () => routes().map((r) => ({ ...r, request_limit_fail_open: false }));
/** A fake routes API whose n-th list is `lists[n]` (the last one repeats); any update is accepted. */
function scripted(t, lists) {
  const puts = [];
  let n = 0;
  t.mock.method(globalThis, "fetch", async (url, init = {}) => {
    const ok = (result) => new Response(JSON.stringify({ success: true, result }));
    if (init.method === "PUT") {
      puts.push(url.split("/").at(-1));
      return ok({});
    }
    if (!url.includes("/routes")) return ok([{ id: "z1" }]);
    return ok(lists[Math.min(n++, lists.length - 1)]);
  });
  return puts;
}
const route = (id, open) => ({ id, pattern: `${id}/*`, script: "usnm-fallback", request_limit_fail_open: open });

test("sets only the Worker's fail-closed routes to fail open", async (t) => {
  const calls = api(t, routes());
  assert.deepEqual(await failOpen("token", "usnewsmap.com", "usnm-fallback", fast), ["usnewsmap.com/*", "www.usnewsmap.com/*"]);
  assert.deepEqual(calls.filter((c) => c.startsWith("PUT")), ["PUT /zones/z1/workers/routes/a"]);
});

test("an update that doesn't stick fails", async (t) => {
  api(t, routes(), { stick: false });
  await assert.rejects(failOpen("token", "usnewsmap.com", "usnm-fallback", fast), /still fail closed after the update and 6 read-backs: usnewsmap\.com\/\* \(request_limit_fail_open=false\)/);
});

test("a Worker with no routes fails", async (t) => {
  api(t, routes());
  await assert.rejects(failOpen("token", "usnewsmap.com", "other", fast), /no routes for other/);
});

test("a stale read-back is retried until it shows fail open", async (t) => {
  const calls = api(t, allClosed(), { staleReads: 3 });
  const waits = [];
  const patterns = await failOpen("token", "usnewsmap.com", "usnm-fallback", { delayMs: 10, sleep: async (ms) => waits.push(ms) });
  assert.deepEqual(patterns, ["usnewsmap.com/*", "www.usnewsmap.com/*"]);
  assert.deepEqual(waits, [10, 20, 40]);
  assert.equal(calls.filter((c) => c.startsWith("PUT")).length, 2);
});

test("a read-back that stays stale past the limit fails", async (t) => {
  api(t, routes(), { staleReads: 99 });
  await assert.rejects(failOpen("token", "usnewsmap.com", "usnm-fallback", { ...fast, attempts: 3 }), /after the update and 3 read-backs/);
});

test("a list that still shows the routes from before the deploy is read again", async (t) => {
  const deployed = routes();
  const calls = api(t, deployed, { replacedReads: 6 });
  const waits = [];
  const lines = [];
  await failOpen("token", "usnewsmap.com", "usnm-fallback", { sleep: async (ms) => waits.push(ms), log: (line) => lines.push(line) });
  assert.equal(lines.length, 7);
  assert.equal(lines[5], "routes list, read 6: 0 of 2 fail closed, 0 no longer exist");
  assert.equal(lines[6], "routes list, read 7: 1 of 2 fail closed, 0 no longer exist");
  assert.deepEqual(calls.filter((c) => c.startsWith("PUT")), ["PUT /zones/z1/workers/routes/a"]);
  assert.equal(deployed[0].request_limit_fail_open, true);
  assert.deepEqual(waits, Array(6).fill(5000));
});

test("routes that fail open in every read for 30 s are left as they are", async (t) => {
  const calls = api(t, routes().map((r) => ({ ...r, request_limit_fail_open: true })));
  const waits = [];
  await failOpen("token", "usnewsmap.com", "usnm-fallback", { sleep: async (ms) => waits.push(ms) });
  assert.equal(calls.filter((c) => c.startsWith("PUT")).length, 0);
  assert.equal(waits.reduce((a, b) => a + b, 0), 30_000);
});

test("replaced routes that failed closed are gone, and the new ones are updated", async (t) => {
  const deployed = allClosed();
  const calls = api(t, deployed, { replacedReads: 2, replacedOpen: false });
  const lines = [];
  await failOpen("token", "usnewsmap.com", "usnm-fallback", { ...fast, log: (line) => lines.push(line) });
  assert.deepEqual(deployed.map((r) => r.request_limit_fail_open), [true, true, false]);
  assert.deepEqual(calls.filter((c) => c.startsWith("PUT")).slice(-2), ["PUT /zones/z1/workers/routes/a", "PUT /zones/z1/workers/routes/b"]);
  assert.equal(lines[1], "routes list, read 2: 2 of 2 fail closed, 2 no longer exist");
  assert.equal(lines.length, 3);
});

test("a list that never shows the new routes fails, if the old ones failed closed", async (t) => {
  api(t, routes(), { replacedReads: 99, replacedOpen: false });
  await assert.rejects(failOpen("token", "usnewsmap.com", "usnm-fallback", fast), /still fail closed/);
});

test("new routes that only the read-back shows are updated", async (t) => {
  const deployed = routes();
  api(t, deployed, { replacedReads: 7 });
  await failOpen("token", "usnewsmap.com", "usnm-fallback", fast);
  assert.equal(deployed[0].request_limit_fail_open, true);
});

test("an update refused for another reason than a missing route fails at once", async (t) => {
  const methods = [];
  t.mock.method(globalThis, "fetch", async (url, init = {}) => {
    methods.push(init.method);
    if (init.method === "PUT") return new Response(JSON.stringify({ success: false, errors: [{ message: "denied" }] }), { status: 403 });
    return new Response(JSON.stringify({ success: true, result: url.includes("/routes") ? routes() : [{ id: "z1" }] }));
  });
  await assert.rejects(failOpen("token", "usnewsmap.com", "usnm-fallback", fast), /403 denied/);
  assert.equal(methods.filter((m) => m === "PUT").length, 1);
});

test("a list with new and old routes is read again until all are new", async (t) => {
  const puts = scripted(t, [[route("new1", false), route("old2", true)], [route("new1", true), route("old2", true)], [route("new1", true), route("new2", false)], [route("new1", true), route("new2", true)]]);
  await failOpen("token", "usnewsmap.com", "usnm-fallback", fast);
  assert.deepEqual(puts, ["new1", "new2"]);
});

test("an empty list is read again", async (t) => {
  const puts = scripted(t, [[], [], [route("new1", false)], [route("new1", true)]]);
  assert.deepEqual(await failOpen("token", "usnewsmap.com", "usnm-fallback", fast), ["new1/*"]);
  assert.deepEqual(puts, ["new1"]);
});

test("an empty read-back does not count as fail open", async (t) => {
  scripted(t, [[route("new1", false)], []]);
  await assert.rejects(failOpen("token", "usnewsmap.com", "usnm-fallback", fast), /no routes for usnm-fallback/);
});

test("a route first updated in the last read-back is read once more", async (t) => {
  const old = [route("old1", true)];
  const puts = scripted(t, [[route("new1", false)], [], [], [route("new2", false)], [route("new2", true)], old]);
  await failOpen("token", "usnewsmap.com", "usnm-fallback", { ...fast, attempts: 3 });
  assert.deepEqual(puts, ["new1", "new2"]);
});
