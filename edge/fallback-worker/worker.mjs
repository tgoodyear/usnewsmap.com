// The fallback Worker (ADR-0027 decision 10, #1098). During Phase 3 it sits on the
// usnewsmap.com, www and api routes in front of the Cloudflare Tunnel. Every request goes
// to the tunnel. Only when the tunnel cannot answer does it try the same request once at
// the Container App's default azurecontainerapps.io name:
//
//   - the tunnel answers 502, or 530 (Cloudflare's error 1033, a tunnel with no
//     connectors, arrives as a 530), or
//   - the fetch to the tunnel throws, unless it was aborted.
//
// It never retries anything else. A timeout (504, 524, a TimeoutError) could mean the
// origin did the work, and a repeated search would be logged twice. The API's own
// problem+json 503s (a searcher restart, a failed readiness check) are answers, not
// outages, so they pass through. There is at most one retry: whatever Azure answers is
// returned, so a failure there cannot loop.
//
// The Worker logs nothing. URLs carry the search words in `q`, so no console call may be
// added here (worker.test.mjs checks), and Workers Logs stay off in wrangler.jsonc.
//
// Configuration, all in `env`:
//   AZURE_FALLBACK_ORIGIN  https://<name>.azurecontainerapps.io, the app's default name.
//                          Anything else turns the fallback off, so a typo cannot send
//                          visitors' requests to another host.
//   ADD_DNT                "true" on the drill Worker only: sends `DNT: 1` to both origins,
//                          so searches made during a drill stay out of the search log
//                          (the API's admit() excludes DNT, crates/usnm-api/src/searchlog.rs).
//   ERROR_LAYER            "true" only after the Phase 4 gate, or on an isolated drill.
//   ALLOWED_ORIGINS        Exact comma-separated USNM_ALLOWED_ORIGINS from the API.
//   FALLBACK_METRICS        Analytics Engine binding: fixed outcome/scope/count/status,
//                          never URLs, search words, visitor headers or addresses.
//   HEALTH_FAILOVER         "true" opts into readiness-first selection instead of the
//                          legacy behavior above (ERROR_LAYER takes precedence).
//   HEALTH_HEARTBEAT        "true" also enables the opt-in scheduled readiness/wake path.
//   HEALTH_HOSTNAME         Optional fixed onprem target for incoming and scheduled
//                          probes; omitted means incoming hostname (no heartbeat).
//   SEARCH_EDGE_LIMIT       Edge flood control on the search and MCP paths (#1541):
//                          "normal" (also when unset or unknown), "strict" or "off".
//   SEARCH_LIMIT,           Rate-limiting bindings for the normal and strict limits
//   SEARCH_LIMIT_STRICT     (wrangler.jsonc). Without the binding, nothing is limited.

// 502: the tunnel's connector could not reach Caddy or the API. 530: the tunnel has no
// connector. Phase 2's outage drills (#1101) confirm what a Worker receives in each case;
// change this set only with their results.
const RETRY_STATUSES = new Set([502, 530]);

// The search log admits a search only when Origin or Sec-Fetch-Site says it came from the
// site itself (admit() in crates/usnm-api/src/searchlog.rs), so a search answered by Azure
// reaches the log only if these arrive as the browser sent them. The copy of every header
// carries them already; setting them again, by name, keeps the rule in view and holds if
// the copy is ever narrowed to a list.
const FORWARDED_AS_RECEIVED = ["origin", "sec-fetch-site"];

// The only hosts the fallback may send a request to: a Container Apps default name.
const AZURE_ORIGIN_HOST = /^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+azurecontainerapps\.io$/;
const HEALTH_HOSTNAMES = new Set([
  "usnewsmap.com", "dev.usnewsmap.com", "drill.usnewsmap.com", "failover-drill.usnewsmap.com",
]);

export default {
  async fetch(request, env = {}) {
    if (env.HEALTHCHECK_HOSTNAME && new URL(request.url).hostname === env.HEALTHCHECK_HOSTNAME) {
      return healthcheck(request, env);
    }
    const limited = await edgeLimit(request, env);
    if (limited) return limited;
    if (env.HEALTH_FAILOVER === "true" && !errorLayer(env)) return healthFailover(request, env);
    // Cloned before the first fetch, which uses the body up: a POST (the page-view beacon)
    // has to reach Azure whole when the tunnel fails.
    const replay = request.clone();
    let tunnel;
    try {
      tunnel = await fetch(toTunnel(request, env));
    } catch (error) {
      if (aborted(error, request)) throw error;
      if (errorLayer(env)) return degraded(replay, env);
      return fallBack(replay, env, null, error);
    }
    if (!RETRY_STATUSES.has(tunnel.status)) {
      return errorLayer(env) ? rememberShell(replay, tunnel) : tunnel;
    }
    if (errorLayer(env)) {
      let cleanupFailed = false;
      try {
        await tunnel.body?.cancel();
      } catch {
        cleanupFailed = true;
      }
      const answer = await degraded(replay, env);
      return cleanupFailed ? notified(answer, "X-USNM-Error-Layer-Cleanup", "cancel-failed") : answer;
    }
    return fallBack(replay, env, tunnel, null);
  },
  scheduled(event, env, ctx) {
    if (env.HEALTH_FAILOVER !== "true" || env.HEALTH_HEARTBEAT !== "true" || errorLayer(env)) return;
    if (!HEALTH_HOSTNAMES.has(env.HEALTH_HOSTNAME)) return;
    ctx.waitUntil(heartbeat(env));
  },
};

// Edge flood control (#1541, ADR-0027 settled decision 9). The API's own limiter (120
// requests a minute, burst 40, per client, IPv6 by /64) still decides normal traffic; this
// stops a flood at Cloudflare so its rejected requests no longer cross the tunnel. The
// paths are the searches under both prefixes and both MCP paths; test_serving.py checks
// them against the API's routes. Every method but OPTIONS counts, so MCP's POST tool
// calls do, and a browser's preflight doesn't count twice.
export const LIMITED_PATHS = new Set([
  "/v1/aggregate", "/v1/hits", "/v1/search-report", "/v1/word-feedback",
  "/api/v1/aggregate", "/api/v1/hits", "/api/v1/search-report", "/api/v1/word-feedback",
  "/mcp", "/mcp/",
]);
// A page's layout (/v1/pages/{doc_id}/layout, #2026) counts too: each request lists the
// store's blobs, so a flood of made-up page ids would cost the origin even when it answers 404.
// It shares the searches' budget, and has a pattern because its path carries the page id.
// A page's ALTO and words (#1907) list the store the same way, so they count too.
// The word-feedback POST (#2026) is in LIMITED_PATHS: it writes to the origin's store.
export const LIMITED_PATTERN = /^(?:\/api)?\/v1\/pages\/[^/]+\/(?:layout|alto|words)$/;
const MCP_ORIGINS = ["https://usnewsmap.com", "https://api.usnewsmap.com"];
// Both bindings count over 10 seconds (wrangler.jsonc), so a limited client waits that long.
const LIMIT_PERIOD_SECS = 10;

/**
 * The 429 for a client over the edge limit, or null to go on. Fails open: no binding,
 * no client address, or a limiter error lets the request through to the API's limiter.
 */
async function edgeLimit(request, env) {
  const mode = env.SEARCH_EDGE_LIMIT === "off" || env.SEARCH_EDGE_LIMIT === "strict"
    ? env.SEARCH_EDGE_LIMIT : "normal";
  if (mode === "off" || request.method === "OPTIONS") return null;
  const url = new URL(request.url);
  if (!LIMITED_PATHS.has(url.pathname) && !LIMITED_PATTERN.test(url.pathname)) return null;
  const limiter = mode === "strict" ? env.SEARCH_LIMIT_STRICT : env.SEARCH_LIMIT;
  const address = clientKey(request.headers.get("cf-connecting-ip"));
  if (typeof limiter?.limit !== "function" || address === null) return null;
  // www is counted apart: the API answers it with a 301 to the apex before its own limiter
  // (www_redirect in crates/usnm-api/src/site.rs), and the redirected request counts at
  // the apex, so one count for both would charge a www search twice.
  const key = url.hostname === "www.usnewsmap.com" ? `www|${address}` : address;
  let outcome;
  try {
    outcome = await limiter.limit({ key });
  } catch {
    return null;
  }
  if (outcome?.success !== false) return null;
  const headers = new Headers({
    "Content-Type": "application/problem+json",
    "Cache-Control": "no-store",
    "Retry-After": String(LIMIT_PERIOD_SECS),
    "X-USNM-Edge-Limit": mode,
    "Vary": "Origin",
  });
  const origin = request.headers.get("origin");
  const allowed = typeof env.ALLOWED_ORIGINS === "string" ? env.ALLOWED_ORIGINS.split(",").map((s) => s.trim()) : [];
  // MCP always allows the apex and api origins as well (allowed_origins in mcp.rs).
  if (url.pathname.startsWith("/mcp")) allowed.push(...MCP_ORIGINS);
  if (origin && allowed.includes(origin)) {
    headers.set("Access-Control-Allow-Origin", origin);
    headers.set("Access-Control-Expose-Headers", "Retry-After");
  }
  // The API's own 429 body (crates/usnm-api/src/error.rs), so clients handle both alike.
  const answer = new Response(request.method === "HEAD" ? null : JSON.stringify({
    type: "/errors/rate-limited",
    title: "Too many requests",
    status: 429,
    detail: "This client has sent too many requests.",
    hint: "Wait for the time in Retry-After, then try again.",
  }), { status: 429, headers });
  return selected(answer, env, "edge", "edge-rate-limit");
}

/**
 * The rate-limit key for a client address: an IPv4 address whole, an IPv6 address by its
 * /64 (one household or host usually owns a whole /64), as the API's limiter keys it. An
 * IPv4-mapped IPv6 address counts as its IPv4 address. Null when there is no address. The
 * key stays in Cloudflare's counters only; nothing logs it.
 */
export function clientKey(address) {
  if (typeof address !== "string") return null;
  const ip = address.trim().toLowerCase();
  if (ip === "") return null;
  if (!ip.includes(":")) return `4:${ip}`;
  const groups = ipv6Groups(ip.split("%")[0]);
  if (groups === null) return `?:${ip}`;
  if (groups.slice(0, 5).every((g) => g === 0) && groups[5] === 0xffff) {
    return `4:${groups[6] >> 8}.${groups[6] & 255}.${groups[7] >> 8}.${groups[7] & 255}`;
  }
  return `6:${groups.slice(0, 4).map((g) => g.toString(16)).join(":")}::/64`;
}

// The eight 16-bit groups of an IPv6 address, or null when it isn't one.
function ipv6Groups(ip) {
  const halves = ip.split("::");
  if (halves.length > 2) return null;
  const parse = (part) => {
    if (part === "") return [];
    const out = [];
    const pieces = part.split(":");
    for (const [i, piece] of pieces.entries()) {
      if (i === pieces.length - 1 && piece.includes(".")) {
        const octets = piece.split(".");
        if (octets.length !== 4 || !octets.every((o) => /^\d{1,3}$/.test(o) && Number(o) < 256)) return null;
        const [a, b, c, d] = octets.map(Number);
        out.push((a << 8) | b, (c << 8) | d);
      } else if (/^[0-9a-f]{1,4}$/.test(piece)) {
        out.push(parseInt(piece, 16));
      } else {
        return null;
      }
    }
    return out;
  };
  const head = parse(halves[0]);
  const tail = halves.length === 2 ? parse(halves[1]) : [];
  if (head === null || tail === null) return null;
  if (halves.length === 1) return head.length === 8 ? head : null;
  if (head.length + tail.length > 7) return null;
  return [...head, ...new Array(8 - head.length - tail.length).fill(0), ...tail];
}

const PRIMARY_HEALTH_MS = 3000;
// How long one Cloudflare location trusts a ready primary before probing again.
const HEALTHY_MEMORY_SECS = 10;
const ORIGIN_MS = 30000;
const AZURE_PROBE_MS = 5000;
const AZURE_WAIT_MS = 180000;
const POLL_MS = 3000;
// Before Azure is chosen, the primary must fail a second readiness probe (#308). A blip,
// a Caddy reload or one slow answer then costs a visitor a second probe, not a cold
// start of the Azure spare. After a failed preflight probe the second one waits this long.
const CONFIRM_PAUSE_MS = 1000;
// Workers Free allows 50 subrequests, and cache operations count:
// 1 cache match + 1 primary probe + 1 cache put + 1 primary delivery +
// 1 cache delete + 1 confirming primary probe + 43 Azure probes + 1 Azure delivery <= 50.
const MAX_AZURE_PROBES = 43;

function checkAbort(signal) {
  if (signal?.aborted) throw signal.reason ?? new DOMException("Aborted", "AbortError");
}

// Race as well as signal: deadlines still finish if an outbound adapter ignores abort.
// The signal aborts the actual workerd fetch, including readiness body consumption.
async function bounded(operation, ms, signal) {
  checkAbort(signal);
  const controller = new AbortController();
  let timer;
  let onAbort;
  const deadline = new Promise((resolve, reject) => {
    onAbort = () => {
      controller.abort(signal.reason);
      reject(signal.reason ?? new DOMException("Aborted", "AbortError"));
    };
    signal?.addEventListener("abort", onAbort, { once: true });
    timer = setTimeout(() => {
      const error = new Error("Origin deadline exceeded");
      error.name = "OriginDeadlineError";
      controller.abort(error);
      reject(error);
    }, ms);
  });
  try {
    return await Promise.race([deadline, operation(controller.signal)]);
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", onAbort);
  }
}

async function ready(origin, ms, signal, primary = false) {
  try {
    return await bounded(async (probeSignal) => {
      const probe = new Request(new URL("/readyz", origin), {
        method: "GET",
        headers: { DNT: "1", "Cache-Control": "no-cache, no-store" },
        redirect: "manual",
        signal: probeSignal,
      });
      // No `cf` cache options: `cacheTtl: 0` stores the answer and revalidates it, so a
      // 503 comes back as the last 200 with cf-cache-status STALE, and readiness never fails.
      const answer = await fetch(probe);
      if (answer.status !== 200 || !answer.body ||
          (primary && answer.headers.get("X-USNM-Origin") === "azure")) {
        void answer.body?.cancel().catch(() => {});
        return false;
      }
      const reader = answer.body.getReader();
      let value = "";
      try {
        for (;;) {
          checkAbort(probeSignal);
          const chunk = await reader.read();
          if (chunk.done) return value === "ready";
          // Exact five ASCII bytes; do not buffer arbitrary health response bodies.
          if (chunk.value.length + value.length > 5) return false;
          value += String.fromCharCode(...chunk.value);
        }
      } finally {
        void reader.cancel().catch(() => {});
      }
    }, ms, signal);
  } catch (error) {
    checkAbort(signal);
    if (error?.name === "AbortError") throw error;
    return false;
  }
}

function pause(ms, signal) {
  checkAbort(signal);
  return new Promise((resolve, reject) => {
    const onAbort = () => {
      clearTimeout(timer);
      reject(signal.reason ?? new DOMException("Aborted", "AbortError"));
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal?.addEventListener("abort", onAbort, { once: true });
  }).finally(() => checkAbort(signal));
}

async function azureReady(env, signal) {
  const target = azureUrl("https://usnewsmap.com/readyz", env.AZURE_FALLBACK_ORIGIN);
  if (!target) return false;
  const end = Date.now() + AZURE_WAIT_MS;
  for (let n = 0; n < MAX_AZURE_PROBES && Date.now() < end; n++) {
    checkAbort(signal);
    if (await ready(target, Math.min(AZURE_PROBE_MS, end - Date.now()), signal)) return true;
    if (n + 1 < MAX_AZURE_PROBES && Date.now() < end) {
      await pause(Math.min(POLL_MS, end - Date.now()), signal);
    }
  }
  return false;
}

// A second readiness probe of the primary, after `pauseMs`. Azure is selected only when this
// one fails too: the primary is down, not slow once.
async function confirmedDown(origin, signal, pauseMs) {
  if (pauseMs > 0) await pause(pauseMs, signal);
  return !await ready(origin, PRIMARY_HEALTH_MS, signal, true);
}

async function heartbeat(env) {
  const origin = `https://${env.HEALTH_HOSTNAME}`;
  const primary = await ready(origin, PRIMARY_HEALTH_MS, undefined, true) ||
    !await confirmedDown(origin, undefined, CONFIRM_PAUSE_MS);
  const azure = !primary && await azureReady(env);
  if (env.LOG_OUTCOMES === "true") {
    console.log({
      origin: primary ? "onprem" : azure ? "azure" : "unavailable",
      reason: primary ? "primary-ready" : azure ? "primary-unhealthy" : "azure-unready",
      status: primary || azure ? 200 : 503,
      trigger: "heartbeat",
    });
  }
}

async function healthcheck(request, env) {
  const headers = { "Cache-Control": "no-store", "Content-Type": "application/json" };
  const path = new URL(request.url).pathname;
  if (env.HEALTHCHECK_HOSTNAME !== "healthcheck.usnewsmap.com" ||
      !["/", "/readyz"].includes(path)) return new Response(null, { status: 404, headers });
  if (!["GET", "HEAD"].includes(request.method)) {
    return new Response(null, { status: 405, headers: { ...headers, Allow: "GET, HEAD" } });
  }
  checkAbort(request.signal);
  const valid = HEALTH_HOSTNAMES.has(env.HEALTH_HOSTNAME);
  const primaryOrigin = `https://${env.HEALTH_HOSTNAME}`;
  const primary = valid && (await ready(primaryOrigin, PRIMARY_HEALTH_MS, request.signal, true) ||
    !await confirmedDown(primaryOrigin, request.signal, CONFIRM_PAUSE_MS));
  const azure = !primary && valid && await azureReady(env, request.signal);
  const origin = primary ? "onprem" : azure ? "azure" : "unavailable";
  const available = primary || azure;
  const reason = !valid ? "health-config-invalid" : primary ? "primary-ready" : azure ? "primary-unhealthy" : "azure-unready";
  const body = path === "/readyz" ? (available ? "ready" : "unavailable") :
    JSON.stringify({ available, origin, primary_ready: primary });
  if (path === "/readyz") headers["Content-Type"] = "text/plain; charset=utf-8";
  if (!available) headers["Retry-After"] = "10";
  return selected(new Response(request.method === "HEAD" ? null : body, {
    status: available ? 200 : 503, headers,
  }), env, origin, reason);
}

function selected(answer, env, origin, reason) {
  if (env.LOG_OUTCOMES === "true") {
    console.log({ origin, reason, status: answer.status });
  }
  const copy = notified(notified(answer, "X-USNM-Origin", origin), "X-USNM-Failover-Reason", reason);
  return counted(copy, env, origin);
}

function unavailable(request, env, reason) {
  const answer = problem(request, "unavailable", env);
  answer.headers.delete("X-USNM-Error-Layer");
  answer.headers.set("Retry-After", "10");
  return selected(answer, env, "unavailable", reason);
}

async function deliver(request, env, target) {
  return bounded((signal) => {
    const outgoing = target ? toAzure(request, target, env) : toTunnel(request, env);
    return fetch(new Request(outgoing, { signal, redirect: "manual" }));
  }, ORIGIN_MS, request.signal);
}

function healthyKey(origin) {
  return new Request(`${origin}/__usnm_fallback/primary-ready-v1`);
}

/**
 * Whether the primary is ready, remembered briefly in this location's cache so
 * a request doesn't wait for a trip to the origin, which would cost an edge
 * cache hit most of its value. Only a ready answer is remembered: an unready
 * primary is asked again every time, and a failed delivery forgets it.
 */
async function primaryReady(origin, signal) {
  try {
    if (await caches.default.match(healthyKey(origin))) return true;
  } catch {
    // Without the cache this is a probe per request, as before.
  }
  if (!await ready(origin, PRIMARY_HEALTH_MS, signal, true)) return false;
  try {
    await caches.default.put(healthyKey(origin), new Response("ready", {
      headers: { "Cache-Control": `public, max-age=${HEALTHY_MEMORY_SECS}` },
    }));
  } catch {
    // The next request probes.
  }
  return true;
}

async function forgetHealthy(origin) {
  try {
    await caches.default.delete(healthyKey(origin));
  } catch {
    // It expires by itself.
  }
}

async function healthFailover(request, env) {
  const safe = request.method === "GET" || request.method === "HEAD";
  checkAbort(request.signal);
  if (env.HEALTH_HOSTNAME !== undefined && !HEALTH_HOSTNAMES.has(env.HEALTH_HOSTNAME)) {
    return unavailable(request, env, "health-config-invalid");
  }
  const healthOrigin = env.HEALTH_HOSTNAME ? `https://${env.HEALTH_HOSTNAME}` : new URL(request.url).origin;
  let reason = "primary-unhealthy";
  // A failed preflight probe is asked once more before Azure is woken. A ready second
  // answer isn't remembered: the next request probes again.
  const primary = await primaryReady(healthOrigin, request.signal) ||
    !await confirmedDown(healthOrigin, request.signal, CONFIRM_PAUSE_MS);
  if (primary) {
    let answer;
    try {
      answer = await deliver(request, env, null);
    } catch (error) {
      checkAbort(request.signal);
      if (error?.name === "AbortError") throw error;
      reason = ["OriginDeadlineError", "TimeoutError"].includes(error?.name) ? "primary-timeout" : "primary-network";
      await forgetHealthy(healthOrigin);
      if (!safe) return unavailable(request, env, reason);
      // A slow search or a dropped connection from a primary that still answers ready is
      // not an outage: answer 503 with Retry-After rather than cold-start Azure (#308).
      if (!await confirmedDown(healthOrigin, request.signal, 0)) return unavailable(request, env, reason);
    }
    if (answer) {
      if (answer.status < 500 || answer.status > 599) return selected(answer, env, "onprem", "primary-ready");
      reason = "primary-5xx";
      await forgetHealthy(healthOrigin);
      if (!safe) return selected(answer, env, "onprem", reason);
      // The primary's own 5xx passes through while its readiness still answers ready.
      if (!await confirmedDown(healthOrigin, request.signal, 0)) return selected(answer, env, "onprem", reason);
      void answer.body?.cancel().catch(() => {});
    }
  }
  checkAbort(request.signal);
  const target = azureUrl(request.url, env.AZURE_FALLBACK_ORIGIN);
  if (!target) return unavailable(request, env, "azure-config-invalid");
  if (!await azureReady(env, request.signal)) return unavailable(request, env, "azure-unready");
  checkAbort(request.signal);
  try {
    return selected(await deliver(request, env, target), env, "azure", reason);
  } catch (error) {
    checkAbort(request.signal);
    if (error?.name === "AbortError") throw error;
    return unavailable(request, env,
      ["OriginDeadlineError", "TimeoutError"].includes(error?.name) ? "azure-timeout" : "azure-network");
  }
}

// Azure's answer, whatever it is. If Azure cannot answer at all, the tunnel's own answer
// when it gave one (the visitor sees what they would without a Worker), else Azure's error.
async function fallBack(replay, env, tunnel, tunnelError) {
  const target = azureUrl(replay.url, env.AZURE_FALLBACK_ORIGIN);
  if (target === null) {
    if (tunnel !== null) return tunnel;
    throw tunnelError;
  }
  let answer;
  try {
    answer = await fetch(toAzure(replay, target, env));
  } catch (error) {
    if (tunnel !== null) return tunnel;
    throw error;
  }
  if (tunnel !== null) await tunnel.body?.cancel().catch(() => {});
  return counted(answer, env, "azure");
}

function notified(answer, header, value) {
  const copy = new Response(answer.body, answer);
  copy.headers.set(header, value);
  return copy;
}

function counted(answer, env, outcome) {
  if (env.METRICS_MODE === "native") {
    return notified(answer, "X-USNM-Fallback-Metric", "native-aggregate");
  }
  if (!env.FALLBACK_METRICS) {
    return notified(answer, "X-USNM-Fallback-Metric", "unavailable");
  }
  try {
    const scope = addDnt(env) ? "drill" : "production";
    env.FALLBACK_METRICS.writeDataPoint({
      blobs: [outcome, scope],
      doubles: [1, answer.status],
      indexes: [scope],
    });
  } catch {
    return notified(answer, "X-USNM-Fallback-Metric", "write-failed");
  }
  return answer;
}

function errorLayer(env) {
  return env.ERROR_LAYER === "true" || env.ERROR_LAYER === "1";
}

function shellKey(request) {
  return new Request(`${new URL(request.url).origin}/__usnm_fallback/shell-v1`);
}

async function rememberShell(request, answer) {
  const url = new URL(request.url);
  if (
    request.method !== "GET" || url.pathname !== "/" || url.search !== "" ||
    request.headers.has("authorization") || request.headers.has("cookie") ||
    answer.status !== 200 || answer.headers.has("set-cookie") ||
    !answer.headers.get("content-type")?.toLowerCase().startsWith("text/html") ||
    /\b(private|no-store)\b/i.test(answer.headers.get("cache-control") ?? "")
  ) return answer;
  const stored = new Response(answer.clone().body, answer);
  stored.headers.set("Cache-Control", "public, max-age=86400");
  try {
    await caches.default.put(shellKey(request), stored);
  } catch {
    return notified(answer, "X-USNM-Error-Layer", "cache-write-failed");
  }
  return answer;
}

// `/blog` and `/blog/<slug>` (web/src/blog/posts.ts). The Worker has no post
// list, so an unknown slug of the same shape also gets the shell's 503.
const BLOG_PATH = /^\/blog(?:\/[a-z0-9-]+)?$/;

async function degraded(request, env) {
  const path = new URL(request.url).pathname.replace(/\/+$/, "") || "/";
  const api = path === "/v1" || path.startsWith("/v1/") ||
    path === "/api/v1" || path.startsWith("/api/v1/");
  const html = !api && (request.method === "GET" || request.method === "HEAD") &&
    (path === "/" || ["/index.html", "/datasets", "/status", "/privacy", "/credits"].includes(path) ||
      path.startsWith("/search/") || BLOG_PATH.test(path)) &&
    request.headers.get("accept")?.toLowerCase().includes("text/html");
  if (html) {
    let shell;
    try {
      shell = await caches.default.match(shellKey(request));
    } catch {
      return counted(problem(request, "cache-read-failed", env), env, "degraded");
    }
    if (shell) {
      const headers = new Headers(shell.headers);
      headers.set("Cache-Control", "no-store");
      headers.set("Retry-After", "30");
      headers.set("X-USNM-Error-Layer", "cached-shell");
      for (const header of ["etag", "last-modified", "content-length"]) headers.delete(header);
      const answer = new Response(request.method === "HEAD" ? null : shell.body, { status: 503, headers });
      if (request.method === "HEAD") return counted(answer, env, "degraded");
      const marked = new HTMLRewriter().on("body", {
        element(element) {
          element.prepend(
            '<div role="status">Search is temporarily unavailable. Please try again later.</div>',
            { html: true },
          );
        },
      }).transform(answer);
      return counted(marked, env, "degraded");
    }
  }
  return counted(problem(request, "unavailable", env), env, "degraded");
}

function problem(request, reason, env) {
  const headers = new Headers({
    "Content-Type": "application/problem+json",
    "Cache-Control": "no-store",
    "Retry-After": "30",
    "X-USNM-Error-Layer": reason,
    "Vary": "Origin",
  });
  const origin = request.headers.get("origin");
  const allowed = typeof env.ALLOWED_ORIGINS === "string" ? env.ALLOWED_ORIGINS.split(",").map((s) => s.trim()) : [];
  if (origin && allowed.includes(origin)) headers.set("Access-Control-Allow-Origin", origin);
  return new Response(request.method === "HEAD" ? null : JSON.stringify({
    type: "about:blank",
    title: "Service Unavailable",
    status: 503,
    detail: "The origin is temporarily unavailable. Please retry later.",
  }), {
    status: 503,
    headers,
  });
}

function toTunnel(request, env) {
  if (!addDnt(env)) return request;
  const headers = new Headers(request.headers);
  headers.set("DNT", "1");
  return new Request(request, { headers });
}

function toAzure(replay, target, env) {
  const headers = new Headers(replay.headers);
  // The Host header names the site. Azure is reached by its own name, so the runtime sets it.
  headers.delete("host");
  for (const name of FORWARDED_AS_RECEIVED) {
    const value = replay.headers.get(name);
    if (value !== null) headers.set(name, value);
  }
  if (addDnt(env)) headers.set("DNT", "1");
  // Redirects belong to the visitor's browser, not to the Worker. The client IP headers
  // (CF-Connecting-IP, X-Forwarded-For) are neither added nor removed here: the Worker
  // sets no header of its own that the API could be asked to trust.
  return new Request(target, {
    method: replay.method,
    headers,
    body: replay.body,
    redirect: "manual",
    duplex: "half",
  });
}

// The request's own path and query at the Azure name, or null when the name is not one the
// fallback may use. The path is assigned, never parsed against the base: `//host/x` would
// otherwise name another host.
function azureUrl(requestUrl, origin) {
  if (typeof origin !== "string") return null;
  let base;
  try {
    base = new URL(origin);
  } catch {
    return null;
  }
  const plain =
    base.protocol === "https:" &&
    base.port === "" &&
    base.username === "" &&
    base.password === "" &&
    base.pathname === "/" &&
    base.search === "" &&
    base.hash === "" &&
    AZURE_ORIGIN_HOST.test(base.hostname);
  if (!plain) return null;
  const incoming = new URL(requestUrl);
  const target = new URL(base);
  target.pathname = incoming.pathname;
  target.search = incoming.search;
  return target;
}

function addDnt(env) {
  return env.ADD_DNT === "true" || env.ADD_DNT === "1";
}

// A visitor who goes away, or a deadline that passes, is not an outage of the tunnel.
function aborted(error, request) {
  return error?.name === "AbortError" || error?.name === "TimeoutError" || request.signal?.aborted === true;
}
