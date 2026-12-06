// Compares the Cloudflare settings that sit outside wrangler.jsonc with
// zone-expected.json: zone request tracing, the Worker's observability, its routes
// (script and quota failure mode), its custom domains, and the Cloudflare Access
// apps that must guard the hostnames in `access_required`. Read-only.
//
//   CLOUDFLARE_API_TOKEN=... CLOUDFLARE_ACCOUNT_ID=... node drift.mjs
//
// The token needs Zone Observability Read, Workers Routes Read, Workers Scripts Read
// and Access: Apps and Policies Read. Exits 1 and names each difference when the
// live settings drift.
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

const API = "https://api.cloudflare.com/client/v4";

/** Every `path: expected X, found Y` where `actual` differs from `expected`. */
function differences(expected, actual, path) {
  if (expected !== null && typeof expected === "object") {
    if (actual === null || typeof actual !== "object") {
      return [`${path}: expected ${JSON.stringify(expected)}, found ${JSON.stringify(actual ?? null)}`];
    }
    return Object.keys(expected).flatMap((k) => differences(expected[k], actual[k], `${path}.${k}`));
  }
  return expected === actual
    ? []
    : [`${path}: expected ${JSON.stringify(expected)}, found ${JSON.stringify(actual ?? null)}`];
}

/**
 * The hostname a route pattern matches, such as `boinc-dev.usnewsmap.com` for
 * `boinc-dev.usnewsmap.com/upload*` or `https://boinc-dev.usnewsmap.com/upload*`.
 */
function routeHost(pattern) {
  return pattern
    .replace(/^[a-z][a-z0-9+.-]*:\/\//i, "")
    .split("/")[0]
    .toLowerCase();
}

/**
 * Whether a self-hosted Access app guards every path of `host`. An app's domains are
 * `domain`, `self_hosted_domains` and its public `destinations`. One with a path, such
 * as `phoenix.usnewsmap.com/admin`, leaves the rest of the host open, so it doesn't
 * count. `*` matches within one label: `*.usnewsmap.com` covers `phoenix.usnewsmap.com`.
 */
function covers(app, host) {
  return specificity(app, host) > 0;
}

/**
 * How closely `app` names `host`: the most literal characters in a domain of the app that
 * covers the host, or 0 when none does. The hostname itself scores highest and a pattern
 * with more of it spelled out scores above one with less. Cloudflare applies the policies
 * of the most specific application only and inherits nothing from a broader one.
 */
function specificity(app, host) {
  return Math.max(
    0,
    ...hostDomains(app, host)
      .filter((d) => d.path === "")
      .map((d) => d.name.replaceAll("*", "").length),
  );
}

/**
 * The domains of a self-hosted `app` whose hostname part matches `host`, each as
 * `{name, path}`: `phoenix.usnewsmap.com/admin` is `{name: "phoenix.usnewsmap.com", path: "admin"}`.
 * An app's domains are `domain`, `self_hosted_domains` and its public `destinations`.
 */
function hostDomains(app, host) {
  if (app.type !== "self_hosted") return [];
  const domains = [
    app.domain,
    ...(app.self_hosted_domains ?? []),
    ...(app.destinations ?? []).filter((d) => d.type === "public").map((d) => d.uri),
  ];
  return domains.flatMap((domain) => {
    if (typeof domain !== "string") return [];
    const [name, ...path] = domain
      .replace(/^[a-z][a-z0-9+.-]*:\/\//i, "")
      .toLowerCase()
      .split("/");
    const pattern = name
      .split("*")
      .map((part) => part.replace(/[.+?^${}()|[\]\\]/g, "\\$&"))
      .join("[^.]*");
    return new RegExp(`^${pattern}$`).test(host) ? [{ name, path: path.join("/") }] : [];
  });
}

/** Whether `app` is on a path under `host`, such as `phoenix.usnewsmap.com/admin`. */
function onPath(app, host) {
  return hostDomains(app, host).some((d) => d.path !== "");
}

/**
 * The drift for the hostnames in `required`, given the account's Access apps as read:
 * `[{name, type, domain, self_hosted_domains, destinations, policies: [{decision}]}]`.
 * A hostname needs a self-hosted app that covers it, and the most specific such app
 * needs a policy that allows. An app on a path under the hostname needs one too:
 * Cloudflare applies that app's policies to its path and inherits none from the
 * whole-host app, so a path app with only a bypass policy leaves the path public.
 * An empty app list is drift by itself: Cloudflare returns one, not an error, to a
 * token without Access: Apps and Policies Read.
 */
function accessProblems(required, apps) {
  if (!required.length) return [];
  if (!apps?.length) {
    return ["access apps: found none (the token needs Access: Apps and Policies Read)"];
  }
  return required.flatMap((hostname) => {
    const host = hostname.toLowerCase();
    const covering = apps.filter((app) => covers(app, host));
    const unguarded = (app) => !(app.policies ?? []).some((p) => p.decision === "allow");
    const paths = apps
      .filter((app) => onPath(app, host) && unguarded(app))
      .map((app) => `access ${hostname}: Access app ${app.name} on a path has no allow policy`);
    if (!covering.length) return [`access ${hostname}: no self-hosted Access app covers it`, ...paths];
    // Only the most specific app decides: a wildcard app's allow policy does not reach a
    // hostname that has an app of its own.
    const best = Math.max(...covering.map((app) => specificity(app, host)));
    return [
      ...covering
        .filter((app) => specificity(app, host) === best && unguarded(app))
        .map((app) => `access ${hostname}: Access app ${app.name} has no allow policy`),
      ...paths,
    ];
  });
}

/**
 * The drift between `expected` (zone-expected.json) and `live`, the settings as read:
 * `{ tracing, observability, routes: [{pattern, script, request_limit_fail_open}],
 * domains: [{hostname, service}], access_apps: [...] }`. Routes and domains must
 * match exactly: one the file doesn't name is drift too. Routes on a host in
 * `foreign_route_hosts` belong to another project's deploy and are not compared.
 * `access_apps` is checked by `accessProblems`.
 */
export function compare(expected, live) {
  const problems = [
    ...differences(expected.tracing, live.tracing, "tracing"),
    ...differences(expected.worker_observability, live.observability, "worker.observability"),
  ];
  const foreign = new Set((expected.foreign_route_hosts ?? []).map((h) => h.toLowerCase()));
  const routes = Object.fromEntries(
    (live.routes ?? []).filter((r) => !foreign.has(routeHost(r.pattern))).map((r) => [r.pattern, r]),
  );
  for (const pattern of Object.keys(expected.routes)) {
    if (!routes[pattern]) problems.push(`route ${pattern}: missing`);
    else problems.push(...differences(expected.routes[pattern], routes[pattern], `route ${pattern}`));
  }
  for (const pattern of Object.keys(routes)) {
    if (!(pattern in expected.routes)) problems.push(`route ${pattern}: not in zone-expected.json`);
  }
  const domains = Object.fromEntries((live.domains ?? []).map((d) => [d.hostname, d.service]));
  for (const [host, service] of Object.entries(expected.custom_domains)) {
    if (domains[host] !== service) {
      problems.push(`custom domain ${host}: expected ${service}, found ${domains[host] ?? "nothing"}`);
    }
  }
  for (const host of Object.keys(domains)) {
    if (!(host in expected.custom_domains)) problems.push(`custom domain ${host}: not in zone-expected.json`);
  }
  problems.push(...accessProblems(expected.access_required ?? [], live.access_apps));
  return problems;
}

async function request(token, path, query = {}) {
  const url = new URL(`${API}${path}`);
  for (const [k, v] of Object.entries(query)) url.searchParams.set(k, v);
  const response = await fetch(url, { headers: { Authorization: `Bearer ${token}` } });
  const body = await response.json().catch(() => null);
  if (!response.ok || !body?.success) {
    const why = body?.errors?.map((e) => e.message).join("; ") || response.statusText;
    throw new Error(`GET ${path}: ${response.status} ${why}`);
  }
  return body;
}

async function get(token, path, query = {}) {
  return (await request(token, path, query)).result;
}

const PER_PAGE = 50;
const MAX_PAGES = 200;

/**
 * Every page of a paginated list. The last page is the one `result_info.total_pages`
 * names. A response without it ends the list when `total_count` items have been read,
 * and one with neither when a page comes back short or empty.
 */
async function list(token, path) {
  const all = [];
  for (let page = 1; page <= MAX_PAGES; page++) {
    const body = await request(token, path, { page, per_page: PER_PAGE });
    all.push(...body.result);
    if (!body.result.length) return all;
    const { total_pages: pages, total_count: count } = body.result_info ?? {};
    if (Number.isInteger(pages)) {
      if (page >= pages) return all;
    } else if (Number.isInteger(count)) {
      if (all.length >= count) return all;
    } else if (body.result.length < PER_PAGE) return all;
  }
  throw new Error(`GET ${path}: more than ${MAX_PAGES} pages`);
}

/**
 * The account's Access apps. Each app that covers a hostname in `required`, or sits on
 * a path under one, gets its `policies` read; the others are returned without, since `compare` doesn't use them.
 */
async function readAccessApps(token, account, required) {
  if (!required.length) return [];
  const apps = await list(token, `/accounts/${account}/access/apps`);
  return Promise.all(
    apps.map(async (app) =>
      required.some((hostname) => covers(app, hostname.toLowerCase()) || onPath(app, hostname.toLowerCase()))
        ? { ...app, policies: await list(token, `/accounts/${account}/access/apps/${app.id}/policies`) }
        : app,
    ),
  );
}

/** The live settings `compare` takes. */
export async function read(token, account, expected) {
  const zones = await get(token, "/zones", { name: expected.zone });
  if (zones.length !== 1) throw new Error(`zone ${expected.zone}: found ${zones.length}`);
  const zone = zones[0].id;
  const [tracing, settings, routes, domains, access_apps] = await Promise.all([
    get(token, `/zones/${zone}/observability/tracing/settings`),
    get(token, `/accounts/${account}/workers/scripts/${expected.worker}/script-settings`),
    get(token, `/zones/${zone}/workers/routes`),
    get(token, `/accounts/${account}/workers/domains`, { zone_id: zone }),
    readAccessApps(token, account, expected.access_required ?? []),
  ]);
  return { tracing, observability: settings.observability, routes, domains, access_apps };
}

if (process.argv[1] === fileURLToPath(import.meta.url)) {
  const token = process.env.CLOUDFLARE_API_TOKEN;
  const account = process.env.CLOUDFLARE_ACCOUNT_ID;
  if (!token || !/^[0-9a-f]{32}$/.test(account ?? "")) {
    console.error("error: set CLOUDFLARE_API_TOKEN and CLOUDFLARE_ACCOUNT_ID (32 hex digits)");
    process.exit(2);
  }
  const expected = JSON.parse(readFileSync(new URL("./zone-expected.json", import.meta.url), "utf8"));
  const problems = compare(expected, await read(token, account, expected));
  if (problems.length) {
    console.error(`Cloudflare settings differ from edge/fallback-worker/zone-expected.json:`);
    for (const p of problems) console.error(`- ${p}`);
    process.exit(1);
  }
  console.log("Cloudflare settings match edge/fallback-worker/zone-expected.json");
}
