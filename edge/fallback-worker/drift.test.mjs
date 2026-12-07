import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { compare, read } from "./drift.mjs";

const expected = JSON.parse(readFileSync(new URL("./zone-expected.json", import.meta.url), "utf8"));

/** Live settings that match zone-expected.json, with `change` applied. */
function live(change = (s) => s) {
  return change({
    tracing: { enabled: false, sampling_ratio: 1 },
    observability: structuredClone(expected.worker_observability),
    routes: Object.entries(expected.routes).map(([pattern, r]) => ({ id: pattern, pattern, ...r })),
    domains: Object.entries(expected.custom_domains).map(([hostname, service]) => ({ hostname, service })),
    access_apps: expected.access_required.map((domain) => accessApp(domain)),
  });
}

/** A self-hosted Access app for `domain` with one allow policy, as `read` returns it. */
function accessApp(domain, policies = [{ decision: "allow" }]) {
  return { id: `app-${domain}`, name: domain, type: "self_hosted", domain, policies };
}

test("matching settings have no drift", () => {
  assert.deepEqual(compare(expected, live()), []);
});

test("zone tracing turned on is drift", () => {
  assert.deepEqual(
    compare(
      expected,
      live((s) => ({ ...s, tracing: { enabled: true } })),
    ),
    ["tracing.enabled: expected false, found true"],
  );
});

test("query strings no longer redacted is drift", () => {
  const s = live();
  s.observability.redact_query_string = false;
  assert.deepEqual(compare(expected, s), ["worker.observability.redact_query_string: expected true, found false"]);
});

test("null observability is drift, not a match", () => {
  const problems = compare(
    expected,
    live((s) => ({ ...s, observability: null })),
  );
  assert.equal(problems.length, 1);
  assert.match(problems[0], /^worker\.observability: expected .* found null$/);
});

test("a route that fails closed is drift", () => {
  const s = live();
  s.routes[0].request_limit_fail_open = false;
  assert.deepEqual(compare(expected, s), [
    `route ${s.routes[0].pattern}.request_limit_fail_open: expected true, found false`,
  ]);
});

test("a missing, a moved and an extra route are drift", () => {
  const s = live();
  const [first, second] = s.routes;
  s.routes = s.routes.filter((r) => r !== first);
  second.script = "other";
  s.routes.push({ pattern: "boinc.usnewsmap.com/*", script: "usnm-fallback" });
  assert.deepEqual(compare(expected, s), [
    `route ${first.pattern}: missing`,
    `route ${second.pattern}.script: expected "usnm-fallback", found "other"`,
    "route boinc.usnewsmap.com/*: not in zone-expected.json",
  ]);
});

test("routes on a foreign route host are not drift", () => {
  const s = live();
  s.routes.push(
    { pattern: "boinc-dev.usnewsmap.com/*", script: "cloud-boinc-web", request_limit_fail_open: false },
    { pattern: "boinc-dev.usnewsmap.com/sched*", script: "cloud-boinc-scheduler", request_limit_fail_open: false },
  );
  assert.deepEqual(compare(expected, s), []);
});

test("scheme-qualified routes on a foreign route host are not drift", () => {
  const s = live();
  s.routes.push(
    {
      pattern: "https://boinc-dev.usnewsmap.com/sched*",
      script: "cloud-boinc-scheduler",
      request_limit_fail_open: false,
    },
    { pattern: "http://BOINC-DEV.usnewsmap.com/*", script: "cloud-boinc-web", request_limit_fail_open: false },
  );
  assert.deepEqual(compare(expected, s), []);
});

test("an unknown route on the apex, www or api host is still drift", () => {
  const s = live();
  s.routes.push(
    { pattern: "usnewsmap.com/admin/*", script: "cloud-boinc-admin" },
    { pattern: "www.usnewsmap.com/upload*", script: "cloud-boinc-files" },
    { pattern: "api.usnewsmap.com/sched*", script: "cloud-boinc-scheduler" },
    { pattern: "https://api.usnewsmap.com/sched*", script: "cloud-boinc-scheduler" },
    { pattern: "boinc-dev.usnewsmap.com/*", script: "cloud-boinc-web" },
  );
  assert.deepEqual(compare(expected, s), [
    "route usnewsmap.com/admin/*: not in zone-expected.json",
    "route www.usnewsmap.com/upload*: not in zone-expected.json",
    "route api.usnewsmap.com/sched*: not in zone-expected.json",
    "route https://api.usnewsmap.com/sched*: not in zone-expected.json",
  ]);
});

test("a missing or extra custom domain is drift", () => {
  const s = live((x) => ({
    ...x,
    domains: [
      ...x.domains.filter((d) => d.hostname !== "healthcheck.usnewsmap.com"),
      { hostname: "drill.usnewsmap.com", service: "usnm-fallback" },
    ],
  }));
  assert.deepEqual(compare(expected, s), [
    "custom domain healthcheck.usnewsmap.com: expected usnm-fallback, found nothing",
    "custom domain drill.usnewsmap.com: not in zone-expected.json",
  ]);
});

test("zone-expected.json requires Access on the development site only", () => {
  assert.deepEqual(expected.access_required, ["phoenix.usnewsmap.com"]);
});

test("a wildcard app or a destination that covers the hostname is no drift", () => {
  const wildcard = live((s) => ({ ...s, access_apps: [accessApp("*.usnewsmap.com")] }));
  assert.deepEqual(compare(expected, wildcard), []);
  const destination = live((s) => ({
    ...s,
    access_apps: [
      {
        name: "phoenix",
        type: "self_hosted",
        destinations: [{ type: "public", uri: "https://Phoenix.usnewsmap.com" }],
        policies: [{ decision: "non_identity" }, { decision: "allow" }],
      },
    ],
  }));
  assert.deepEqual(compare(expected, destination), []);
});

test("a required hostname with no Access app is drift", () => {
  const s = live((x) => ({ ...x, access_apps: [accessApp("southernblackout.usnewsmap.com")] }));
  assert.deepEqual(compare(expected, s), ["access phoenix.usnewsmap.com: no self-hosted Access app covers it"]);
});

test("an app of another type, on a path or on a deeper wildcard does not cover the hostname", () => {
  const s = live((x) => ({
    ...x,
    access_apps: [
      { ...accessApp("phoenix.usnewsmap.com"), type: "bookmark" },
      accessApp("phoenix.usnewsmap.com/admin"),
      accessApp("*.phoenix.usnewsmap.com"),
      accessApp("*.com"),
    ],
  }));
  assert.deepEqual(compare(expected, s), ["access phoenix.usnewsmap.com: no self-hosted Access app covers it"]);
});

test("only the most specific covering app's policies count", () => {
  // Cloudflare applies the exact-host app and inherits nothing from the wildcard app.
  const bypassed = live((s) => ({
    ...s,
    access_apps: [accessApp("*.usnewsmap.com"), accessApp("phoenix.usnewsmap.com", [{ decision: "bypass" }])],
  }));
  assert.deepEqual(compare(expected, bypassed), [
    "access phoenix.usnewsmap.com: Access app phoenix.usnewsmap.com has no allow policy",
  ]);
  const narrower = live((s) => ({
    ...s,
    access_apps: [accessApp("*.usnewsmap.com"), accessApp("ph*.usnewsmap.com", [])],
  }));
  assert.deepEqual(compare(expected, narrower), [
    "access phoenix.usnewsmap.com: Access app ph*.usnewsmap.com has no allow policy",
  ]);
  const guarded = live((s) => ({
    ...s,
    access_apps: [accessApp("*.usnewsmap.com", []), accessApp("phoenix.usnewsmap.com")],
  }));
  assert.deepEqual(compare(expected, guarded), []);
});

test("an Access app without an allow policy is drift", () => {
  const none = live((s) => ({ ...s, access_apps: [accessApp("phoenix.usnewsmap.com", [])] }));
  assert.deepEqual(compare(expected, none), [
    "access phoenix.usnewsmap.com: Access app phoenix.usnewsmap.com has no allow policy",
  ]);
  const others = live((s) => ({
    ...s,
    access_apps: [accessApp("phoenix.usnewsmap.com", [{ decision: "deny" }, { decision: "bypass" }])],
  }));
  assert.deepEqual(compare(expected, others), [
    "access phoenix.usnewsmap.com: Access app phoenix.usnewsmap.com has no allow policy",
  ]);
});

test("a path app with only a bypass policy is drift", () => {
  const s = live((x) => ({
    ...x,
    access_apps: [...x.access_apps, accessApp("phoenix.usnewsmap.com/public", [{ decision: "bypass" }])],
  }));
  assert.deepEqual(compare(expected, s), [
    "access phoenix.usnewsmap.com: Access app phoenix.usnewsmap.com/public on a path has no allow policy",
  ]);
  const none = live((x) => ({
    ...x,
    access_apps: [...x.access_apps, { ...accessApp("phoenix.usnewsmap.com/x"), policies: undefined }],
  }));
  assert.equal(compare(expected, none).length, 1);
});

test("a path app with an allow policy is not drift", () => {
  const s = live((x) => ({
    ...x,
    access_apps: [
      ...x.access_apps,
      accessApp("phoenix.usnewsmap.com/admin", [{ decision: "bypass" }, { decision: "allow" }]),
    ],
  }));
  assert.deepEqual(compare(expected, s), []);
});

test("path apps on other hostnames or of another type are ignored", () => {
  const s = live((x) => ({
    ...x,
    access_apps: [
      ...x.access_apps,
      accessApp("southernblackout.usnewsmap.com/open", [{ decision: "bypass" }]),
      { ...accessApp("phoenix.usnewsmap.com/open", [{ decision: "bypass" }]), type: "bookmark" },
    ],
  }));
  assert.deepEqual(compare(expected, s), []);
});

test("an empty Access app list is drift, not nothing to check", () => {
  for (const access_apps of [[], undefined]) {
    assert.deepEqual(
      compare(
        expected,
        live((s) => ({ ...s, access_apps })),
      ),
      ["access apps: found none (the token needs Access: Apps and Policies Read)"],
    );
  }
});

test("no access_required means Access is not checked", () => {
  const { access_required, ...rest } = expected;
  assert.deepEqual(
    compare(
      rest,
      live((s) => ({ ...s, access_apps: [] })),
    ),
    [],
  );
});

/**
 * Replaces `fetch` for one test with Cloudflare API responses that match
 * zone-expected.json. `apps` are the account's Access apps, `perPage` to a page
 * (two unless given), and `policies` maps an app id to its policies. `info` makes
 * the app list's `result_info` from the page count and the app count. Returns the
 * paths requested.
 */
function mockCloudflare(t, apps, policies, { perPage = 2, info = (pages) => ({ total_pages: pages }) } = {}) {
  const s = live();
  const paths = [];
  const results = {
    "/zones": [{ id: "z1" }],
    "/zones/z1/observability/tracing/settings": s.tracing,
    "/accounts/a1/workers/scripts/usnm-fallback/script-settings": { observability: s.observability },
    "/zones/z1/workers/routes": s.routes,
    "/accounts/a1/workers/domains": s.domains,
  };
  for (const [id, list] of Object.entries(policies)) results[`/accounts/a1/access/apps/${id}/policies`] = list;
  t.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(init.headers.Authorization, "Bearer t0ken");
    const path = url.pathname.replace("/client/v4", "");
    paths.push(path + url.search);
    if (path === "/accounts/a1/access/apps") {
      const page = Number(url.searchParams.get("page"));
      const result = apps.slice((page - 1) * perPage, page * perPage);
      return Response.json({ success: true, result, result_info: info(Math.ceil(apps.length / perPage), apps.length) });
    }
    if (!(path in results)) {
      return Response.json({ success: false, errors: [{ message: "not found" }] }, { status: 404 });
    }
    return Response.json({ success: true, result: results[path] });
  });
  return paths;
}

test("read fetches every page of Access apps and the policies of the covering app", async (t) => {
  const apps = [
    { id: "p1", name: "blackout", type: "self_hosted", domain: "southernblackout.usnewsmap.com" },
    { id: "p2", name: "warp", type: "warp" },
    { id: "p3", name: "phoenix", type: "self_hosted", domain: "phoenix.usnewsmap.com" },
  ];
  const paths = mockCloudflare(t, apps, { p3: [{ decision: "allow" }] });
  const s = await read("t0ken", "a1", expected);
  assert.deepEqual(compare(expected, s), []);
  assert.deepEqual(
    paths.filter((p) => p.includes("/access/")),
    [
      "/accounts/a1/access/apps?page=1&per_page=50",
      "/accounts/a1/access/apps?page=2&per_page=50",
      "/accounts/a1/access/apps/p3/policies?page=1&per_page=50",
    ],
  );
});

test("read fetches the policies of a path app", async (t) => {
  const apps = [
    { id: "p3", name: "phoenix", type: "self_hosted", domain: "phoenix.usnewsmap.com" },
    { id: "p4", name: "phoenix-open", type: "self_hosted", domain: "phoenix.usnewsmap.com/open" },
  ];
  const paths = mockCloudflare(t, apps, { p3: [{ decision: "allow" }], p4: [{ decision: "bypass" }] });
  const s = await read("t0ken", "a1", expected);
  assert.deepEqual(compare(expected, s), [
    "access phoenix.usnewsmap.com: Access app phoenix-open on a path has no allow policy",
  ]);
  assert.ok(paths.includes("/accounts/a1/access/apps/p4/policies?page=1&per_page=50"));
});

test("read fetches later pages of Access apps when the response has no total_pages", async (t) => {
  const phoenix = { id: "p3", name: "phoenix", type: "self_hosted", domain: "phoenix.usnewsmap.com" };
  const other = (i) => ({ id: `o${i}`, name: `other ${i}`, type: "warp" });
  const appPages = (paths) => paths.filter((p) => p.startsWith("/accounts/a1/access/apps?")).length;

  // total_count only: the app is on the second page.
  let paths = mockCloudflare(
    t,
    [other(1), other(2), phoenix],
    { p3: [{ decision: "allow" }] },
    {
      info: (_pages, count) => ({ page: 1, per_page: 2, total_count: count }),
    },
  );
  assert.deepEqual(compare(expected, await read("t0ken", "a1", expected)), []);
  assert.equal(appPages(paths), 2);
  t.mock.restoreAll();

  // No result_info: a full page means there may be another, a short one is the last.
  const full = Array.from({ length: 50 }, (_, i) => other(i));
  paths = mockCloudflare(
    t,
    [...full, phoenix],
    { p3: [{ decision: "allow" }] },
    { perPage: 50, info: () => undefined },
  );
  assert.deepEqual(compare(expected, await read("t0ken", "a1", expected)), []);
  assert.equal(appPages(paths), 2);
  t.mock.restoreAll();

  // A list that fills exactly one page ends on the empty page after it.
  paths = mockCloudflare(
    t,
    [...full.slice(1), phoenix],
    { p3: [{ decision: "allow" }] },
    { perPage: 50, info: () => undefined },
  );
  assert.deepEqual(compare(expected, await read("t0ken", "a1", expected)), []);
  assert.equal(appPages(paths), 2);
});

test("read stops when a list never ends", async (t) => {
  const full = Array.from({ length: 50 }, (_, i) => ({ id: `o${i}`, name: `other ${i}`, type: "warp" }));
  // Every page is the same full page, as from an endpoint that ignores `page`.
  mockCloudflare(t, full, {}, { perPage: 50, info: () => undefined });
  const fetched = globalThis.fetch;
  t.mock.method(globalThis, "fetch", (url, init) => {
    const first = new URL(url);
    first.searchParams.set("page", "1");
    return fetched(first, init);
  });
  await assert.rejects(read("t0ken", "a1", expected), /GET \/accounts\/a1\/access\/apps: more than 200 pages/);
});

test("read finds a missing app, an app without policies and an empty app list", async (t) => {
  const phoenix = { id: "p3", name: "phoenix", type: "self_hosted", domain: "phoenix.usnewsmap.com" };
  mockCloudflare(t, [{ ...phoenix, domain: "other.usnewsmap.com" }], {});
  assert.deepEqual(compare(expected, await read("t0ken", "a1", expected)), [
    "access phoenix.usnewsmap.com: no self-hosted Access app covers it",
  ]);
  t.mock.restoreAll();
  mockCloudflare(t, [phoenix], { p3: [] });
  assert.deepEqual(compare(expected, await read("t0ken", "a1", expected)), [
    "access phoenix.usnewsmap.com: Access app phoenix has no allow policy",
  ]);
  t.mock.restoreAll();
  mockCloudflare(t, [], {});
  assert.deepEqual(compare(expected, await read("t0ken", "a1", expected)), [
    "access apps: found none (the token needs Access: Apps and Policies Read)",
  ]);
});

test("read fails when the policies request is refused", async (t) => {
  const phoenix = { id: "p3", name: "phoenix", type: "self_hosted", domain: "phoenix.usnewsmap.com" };
  mockCloudflare(t, [phoenix], {});
  await assert.rejects(read("t0ken", "a1", expected), /GET \/accounts\/a1\/access\/apps\/p3\/policies: 404 not found/);
});

test("zone-expected.json keys are sorted", () => {
  const sorted = (v) =>
    v === null || typeof v !== "object"
      ? true
      : Object.keys(v).every((k, i, a) => i === 0 || a[i - 1] < k) && Object.values(v).every(sorted);
  assert.ok(sorted(expected));
});
