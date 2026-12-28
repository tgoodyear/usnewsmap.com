// node --test edge/boinc-feed/deploy.test.mjs
//
// Runs deploy.sh in a throwaway git repository with az, npx, curl and sleep replaced by
// stubs. Nothing here reaches Azure, npm, Wrangler or Cloudflare.

import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { chmodSync, copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const HERE = (name) => fileURLToPath(new URL(name, import.meta.url));
const ACCOUNT = "0123456789abcdef0123456789abcdef";
const TOKEN = "fake-workers-token-0123456789";
const PREVIOUS = "11111111-2222-3333-4444-555555555555";
const NEW = "99999999-2222-3333-4444-555555555555";
const GOOD = '{"schema":1,"sections":[{"title":"x"}]}';

const STUBS = {
  az: `#!/bin/sh
echo "az $*" >> "$STUB_DIR/calls.log"
case "$*" in
  *usnm-prod-cloudflare-account-id*) echo "${ACCOUNT}" ;;
  *usnm-prod-workers-ci-token*) echo "\${STUB_TOKEN-${TOKEN}}" ;;
  *) exit 1 ;;
esac
`,
  // The feed answers from $STUB_DIR/live, which the npx stub changes when it deploys.
  curl: `#!/bin/sh
url="" headers=/dev/null body=/dev/stdout
while [ $# -gt 0 ]; do
  case "$1" in
    -D) headers=$2; shift ;;
    -o) body=$2; shift ;;
    http*) url=$1 ;;
  esac
  shift
done
echo "curl $url" >> "$STUB_DIR/calls.log"
case "$url" in
  https://api.cloudflare.com/*) cat > "$STUB_DIR/api-config" ;;
esac
case "$url" in
  */workers/subdomain) printf '%s' '{"result":{"subdomain":"example"}}' ;;
  */scripts/usnm-boinc-feed-test/deployments)
    if [ -e "$STUB_DIR/deployed" ] && [ -n "\${STUB_SPLIT_AFTER:-}" ]; then printf '%s' '{"result":{"deployments":[]}}'
    elif [ -e "$STUB_DIR/deployed" ]; then printf '%s' "$STUB_DEPLOYMENTS" | sed "s/${PREVIOUS}/\${STUB_NEW_VERSION:-${NEW}}/"
    else printf '%s' "$STUB_DEPLOYMENTS"; fi ;;
  https://usnm-boinc-feed-test.example.workers.dev/feed.json*)
    printf 'HTTP/2 200\\r\\nx-feed-build: %s\\r\\nx-feed-version: %s\\r\\n' "$(cat "$STUB_DIR/live")" "$(cat "$STUB_DIR/version")" > "$headers"
    printf '%s' "$STUB_BODY" > "$body"
    printf '%s' "$STUB_STATUS" ;;
  *) exit 6 ;;
esac
`,
  npx: `#!/bin/sh
echo "npx $*" >> "$STUB_DIR/calls.log"
echo "token=$CLOUDFLARE_API_TOKEN account=$CLOUDFLARE_ACCOUNT_ID cwd=$(basename "$PWD")" >> "$STUB_DIR/npx.log"
case "$3" in
  deploy) [ -z "\${STUB_DEPLOY_FAIL:-}" ] || exit 3
    : > "$STUB_DIR/deployed"
    [ -n "\${STUB_NO_ID:-}" ] || printf '{"type":"wrangler-session"}\\n{"type":"deploy","version_id":"%s"}\\n' "${NEW}" > "$WRANGLER_OUTPUT_FILE_PATH"
    [ -n "\${STUB_NEVER_SHOWS:-}" ] || { printf '%s' "$5" > "$STUB_DIR/live"; printf '%s' "${NEW}" > "$STUB_DIR/version"; }
    [ -z "\${STUB_FAIL_AFTER:-}" ] || exit 5 ;;
  rollback) [ -z "\${STUB_ROLLBACK_FAIL:-}" ] || exit 4 ;;
esac
`,
  sleep: `#!/bin/sh
exit 0
`,
};

function git(cwd, ...args) {
  const result = spawnSync("git", ["-c", "user.name=t", "-c", "user.email=t@example.com", ...args], { cwd, encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
  return result.stdout.trim();
}

// live: the build the feed serves before the deploy ("tree" for this tree's own). actions: run as
// GitHub Actions does.
function deploy({ args = [], live = "", version = PREVIOUS, env = {}, actions = false, dirty = false } = {}) {
  const dir = mkdtempSync(join(tmpdir(), "feed-deploy-test-"));
  try {
    const repo = join(dir, "repo");
    mkdirSync(join(repo, "edge/boinc-feed"), { recursive: true });
    copyFileSync(HERE("./deploy.sh"), join(repo, "edge/boinc-feed/deploy.sh"));
    writeFileSync(join(repo, "edge/boinc-feed/wrangler.jsonc"), '{\n  "name": "usnm-boinc-feed-test",\n}\n');
    mkdirSync(join(dir, "bin"));
    for (const [name, body] of Object.entries(STUBS)) {
      writeFileSync(join(dir, "bin", name), body);
      chmodSync(join(dir, "bin", name), 0o755);
    }
    git(repo, "init", "-q");
    git(repo, "add", ".");
    git(repo, "commit", "-q", "-m", "x");
    const build = git(repo, "rev-parse", "HEAD:edge/boinc-feed").slice(0, 12);
    writeFileSync(join(dir, "live"), live === "tree" ? build : live);
    writeFileSync(join(dir, "version"), version);
    if (dirty) writeFileSync(join(repo, "edge/boinc-feed/new.mjs"), "");
    const result = spawnSync("bash", [join(repo, "edge/boinc-feed/deploy.sh"), ...args], {
      cwd: dir,
      encoding: "utf8",
      env: {
        ...process.env, PATH: `${join(dir, "bin")}:${process.env.PATH}`, STUB_DIR: dir,
        GITHUB_ACTIONS: actions ? "true" : "false",
        STUB_STATUS: "200", STUB_BODY: GOOD, FEED_DEPLOY_WAIT_SECONDS: "0",
        STUB_DEPLOYMENTS: JSON.stringify({ result: { deployments: [{ versions: [{ version_id: PREVIOUS, percentage: 100 }] }] } }),
        ...env,
      },
    });
    const read = (name) => (existsSync(join(dir, name)) ? readFileSync(join(dir, name), "utf8") : "");
    const calls = read("calls.log");
    return {
      ...result, build, calls, npx: read("npx.log"), apiConfig: read("api-config"),
      deployed: calls.includes(" deploy "), rolledBack: calls.includes(` rollback ${PREVIOUS} --yes `),
    };
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

test("a live build matching the tree is left alone, unless forced", () => {
  const same = deploy({ live: "tree" });
  assert.equal(same.status, 0, same.stderr);
  assert.match(same.stdout, /already runs/);
  assert.equal(same.deployed, false);
  assert.equal(deploy({ live: "tree", args: ["--force"] }).deployed, true);
});

test("another or an untagged build is replaced and the new one verified", () => {
  for (const live of ["", "000000000000"]) {
    const result = deploy({ live });
    assert.equal(result.status, 0, result.stderr);
    assert.ok(result.calls.includes(`deploy --tag ${result.build} --message`), result.calls);
    assert.ok(result.stdout.includes(`serves edge/boinc-feed ${result.build}`), result.stdout);
    assert.equal(result.rolledBack, false);
    assert.ok(result.npx.includes(`token=${TOKEN} account=${ACCOUNT} cwd=boinc-feed`), result.npx);
    assert.equal(result.calls.includes(TOKEN), false, "the token is on a command line");
    assert.ok(result.apiConfig.includes(TOKEN), "the API read got its token on standard input");
  }
});

test("a version that never shows, or serves no usable document, is rolled back", () => {
  for (const env of [
    { STUB_NEVER_SHOWS: "1" },
    { STUB_STATUS: "502" },
    { STUB_BODY: "not json" },
    { STUB_BODY: '{"schema":1,"sections":[]}' },
    { STUB_BODY: '{"schema":1,"sections":[null]}' },
    { STUB_BODY: '{"schema":1,"sections":[{"title":" "}]}' },
    { STUB_BODY: `{"schema":1,"sections":[{"title":"${"x".repeat(81)}"}]}` },
    { STUB_FAIL_AFTER: "1" },
  ]) {
    const result = deploy({ env });
    assert.equal(result.status, 1, JSON.stringify(env));
    assert.equal(result.rolledBack, true, JSON.stringify(env));
    assert.match(result.stderr, /was rolled back/);
  }
  assert.match(deploy({ env: { STUB_STATUS: "502", STUB_ROLLBACK_FAIL: "1" } }).stderr, /needs a person/);
});

test("the tree's build answering from a version that isn't the live one is not proof", () => {
  assert.equal(deploy({ live: "tree", version: NEW }).deployed, true);
});

test("nothing is put back when the old version is still live, or someone else's is", () => {
  const other = "77777777-2222-3333-4444-555555555555";
  for (const [env, reason] of [
    [{ STUB_DEPLOY_FAIL: "1" }, /still live/],
    [{ STUB_NEW_VERSION: PREVIOUS }, /still live/],
    [{ STUB_NEW_VERSION: other }, /needs a person/],
    [{ STUB_NO_ID: "1" }, /needs a person/],
    [{ STUB_SPLIT_AFTER: "1" }, /unknown.*needs a person/],
  ]) {
    const result = deploy({ env });
    assert.equal(result.status, 1, JSON.stringify(env));
    assert.equal(result.rolledBack, false, JSON.stringify(env));
    assert.match(result.stderr, reason);
  }
});

test("a forced deploy of the same files waits for the new version, not the old one's answer", () => {
  const result = deploy({ live: "tree", args: ["--force"], env: { STUB_NEVER_SHOWS: "1" } });
  assert.equal(result.status, 1);
  assert.equal(result.rolledBack, true);
});

test("nothing is deployed without a version to return to, a token, or a clean tree", () => {
  const split = JSON.stringify({ result: { deployments: [{ versions: [
    { version_id: PREVIOUS, percentage: 50 }, { version_id: PREVIOUS, percentage: 50 }] }] } });
  for (const options of [
    { env: { STUB_DEPLOYMENTS: split } }, { env: { STUB_DEPLOYMENTS: '{"result":{"deployments":[]}}' } },
    { env: { STUB_TOKEN: "" } }, { dirty: true }, { args: ["--what"] }, { args: ["--vault"] },
  ]) {
    const result = deploy(options);
    assert.equal(result.status, 1, JSON.stringify(options));
    assert.equal(result.deployed, false, JSON.stringify(options));
  }
});

test("in Actions the token, account and subdomain are masked", () => {
  const head = deploy({ actions: true });
  assert.equal(head.status, 0, head.stderr);
  assert.equal(head.deployed, true);
  for (const secret of [TOKEN, ACCOUNT, "example"]) assert.ok(head.stdout.includes(`::add-mask::${secret}\n`), secret);
});
