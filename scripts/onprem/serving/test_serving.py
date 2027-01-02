"""Tests for the on-prem serving scripts (#955): python3 -m unittest -v
scripts/onprem/serving/test_serving.py. Needs jq; shellcheck is used when
it's installed. Nothing here reaches GitHub, Azure or Cloudflare, or
changes the machine: every host tool the scripts call is a stub in a
directory of each test's own, which also stands in for / (the scripts'
USNM_SERVING_TEST_ROOT).

update-api.sh signs in to the registry on every run, and that and
install.sh need GNU tools (flock, realpath -e, stat -c, base64 -w0), so
their tests run on Linux only, as in CI."""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
LINUX = sys.platform.startswith("linux")
SHA = {n: c * 40 for n, c in (("old", "a"), ("mid", "b"), ("new", "c"))}
REGISTRY = "crexampletest"
HOST = REGISTRY + ".azurecr.io"


def manifest(name):
    return '{"schemaVersion":2,"mediaType":"application/vnd.oci.image.index.v1+json","name":"%s"}' % name


def digest(text):
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


# curl, as the scripts call it: the attestations API, the Arc agent's
# identity endpoint, the registry's token exchange, the searcher's and the
# colors' health, and Caddy's admin API, which reports the port
# upstream.caddy names. Every call is logged to STUB_LOG.
STUB_CURL = r'''#!/usr/bin/env python3
import json, os, re, sys
args = sys.argv[1:]
root = os.environ["USNM_SERVING_TEST_ROOT"]
stubs = os.environ["STUB_DIR"]
def opt(name):
    return args[args.index(name) + 1] if name in args else None
headers = [args[i + 1] for i, a in enumerate(args) if a == "-H"]
url = next(a for a in reversed(args) if a.startswith("http"))
with open(os.environ["STUB_LOG"], "a") as log:
    log.write("curl %s %s\n" % (url, " ".join(h for h in headers if not h.startswith("@"))))
ready = os.environ.get("STUB_READY_PORTS", "").split()
code, body = 200, ""
def upstream():
    try:
        return re.search(r"127\.0\.0\.1:(\d+)", open(root + "/etc/usnm-serving/upstream.caddy").read()).group(1)
    except (OSError, AttributeError):
        return None
if url.startswith("https://api.github.com/repos/tgoodyear/usnewsmap.com/attestations/"):
    f = os.path.join(stubs, "attestations.json")
    if os.path.exists(f):
        body = open(f).read()
    else:
        code = 404
elif url.startswith("http://localhost:40342/"):
    if opt("-D") == "-":
        sys.stdout.write("HTTP/1.1 401 Unauthorized\r\nWWW-Authenticate: Basic realm=/var/opt/azcmagent/tokens/agent.key\r\n\r\n")
        sys.exit(0)
    body = json.dumps({"access_token": "arm-token"})
elif url.endswith("/oauth2/exchange"):
    body = json.dumps({"refresh_token": "registry-refresh-token"})
elif url == "http://127.0.0.1:7280/health/readyz":
    code = 503 if os.environ.get("STUB_SEARCHER_DOWN") else 200
elif url == "http://127.0.0.1:2019/config/apps/http/servers":
    port = os.environ.get("STUB_CADDY_STUCK") or upstream()
    servers = {"srv0": {"listen": ["127.0.0.1:8080"], "routes": [{"handle": [{"handler": "reverse_proxy",
        "upstreams": [{"dial": "127.0.0.1:%s" % port}]}]}]}}
    if os.environ.get("STUB_EXTRA_SERVER"):
        servers["dev"] = {"listen": ["127.0.0.1:8088"], "routes": [{"handle": [
            {"handler": "reverse_proxy", "upstreams": [{"dial": "127.0.0.1:8091"}]}]}]}
    body = json.dumps(servers)
elif re.match(r"http://127\.0\.0\.1:(\d+)/readyz$", url):
    port = re.match(r"http://127\.0\.0\.1:(\d+)/", url).group(1)
    if port == "8080":
        port = os.environ.get("STUB_CADDY_STUCK") or upstream()
    code = 200 if port in ready else 503
else:
    code = 404
if opt("-o") and opt("-o") != "/dev/null":
    with open(opt("-o"), "w") as f:
        f.write(body)
elif not opt("-o"):
    sys.stdout.write(body)
if code >= 400 and any(a.startswith("-") and not a.startswith("--") and "f" in a for a in args):
    sys.exit(22)
'''

# Logs its arguments and succeeds, with the answers the scripts read: the
# registry's manifests from STUB_DIR/manifest-<tag>, and gh's verified
# attestation naming STUB_SOURCE as its source commit.
STUB_TOOL = r'''#!/usr/bin/env bash
echo "$(basename "$0") $*" >> "$STUB_LOG"
case "$(basename "$0") $1" in
  "systemctl is-active")
    for u in ${STUB_ACTIVE-usnm-searcher.service usnm-api@blue.service usnm-api@green.service}; do
      [ "$u" != "$3" ] || exit 0
    done
    exit 3 ;;
  "skopeo inspect")
    for a in "$@"; do ref=$a; done
    [ "${ref##*:}" != "${STUB_SKOPEO_DOWN:-}" ] || { echo "pinging container registry: connection reset" >&2; exit 1; }
    f="$STUB_DIR/manifest-${ref##*:}"
    [ -f "$f" ] || { echo "reading manifest: manifest unknown" >&2; exit 1; }
    cat "$f" ;;
  "gh attestation")
    [ -z "${STUB_BAD_ATTESTATION:-}" ] || exit 1
    printf '[{"verificationResult":{"signature":{"certificate":{"sourceRepositoryDigest":"%s"}}}}]\n' "$STUB_SOURCE" ;;
  "podman images") printf '%s\n' ${STUB_IMAGES:-} | tr , ' ' ;;
  "podman image") [ "$3" != "${STUB_MISSING_IMAGE:-}" ] || exit 1 ;;
  "getent group") echo "himds:x:4242:" ;;
  "getent passwd") exit 2 ;;
esac
exit 0
'''


def write(path, text, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(text)
    os.chmod(path, mode)


class Stubbed(unittest.TestCase):
    """A directory with stub tools first on PATH and a stand-in for /."""

    TOOLS = ("systemctl", "skopeo", "gh", "podman", "getent", "useradd", "chown",
             "systemd-tmpfiles", "caddy", "cloudflared", "mountpoint")

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.bin = os.path.join(self.tmp, "bin")
        self.root = os.path.join(self.tmp, "root")
        self.stubs = os.path.join(self.tmp, "stubs")
        self.log = os.path.join(self.tmp, "log")
        os.makedirs(self.root)
        os.makedirs(self.stubs)
        write(os.path.join(self.bin, "curl"), STUB_CURL, 0o755)
        for tool in self.TOOLS:
            write(os.path.join(self.bin, tool), STUB_TOOL, 0o755)
        write(os.path.join(self.bin, "sleep"), "#!/bin/sh\n", 0o755)
        open(self.log, "w").close()
        self.env = {**os.environ, "PATH": self.bin + os.pathsep + os.environ["PATH"],
                    "USNM_SERVING_TEST_ROOT": self.root, "STUB_DIR": self.stubs, "STUB_LOG": self.log,
                    "STUB_SOURCE": SHA["new"], "TMPDIR": self.tmp}
        self.env.pop("JOURNAL_STREAM", None)

    def calls(self):
        with open(self.log) as f:
            return f.read().splitlines()

    def assert_cache_owned(self, cache):
        """install.sh chowns the cache to uid 1000 unless it already has that owner. The test's
        directory belongs to whoever runs it, so a runner whose user is uid 1000 sees no chown."""
        chown = "chown 1000:1000 %s" % cache
        if os.stat(cache).st_uid == 1000:
            self.assertNotIn(chown, self.calls())
        else:
            self.assertIn(chown, self.calls())


class UpdateApiFlags(Stubbed):
    def test_flags_are_checked(self):
        script = os.path.join(HERE, "update-api.sh")
        for args in (["--registry", "UPPER"], ["--registry", REGISTRY, "--commit", "abc"],
                     ["--registry", REGISTRY, "--ready-secs", "0"], ["--registry", REGISTRY, "--tag", "a b"],
                     ["--registry", REGISTRY, "extra"]):
            r = subprocess.run(["bash", script, *args, "--dry-run"], env=self.env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, (args, r.stderr))


@unittest.skipUnless(LINUX, "needs GNU flock, realpath, stat and base64")
class UpdateApi(Stubbed):
    SCRIPT = os.path.join(HERE, "update-api.sh")

    def setUp(self):
        super().setUp()
        write(os.path.join(self.root, "var/opt/azcmagent/tokens/agent.key"), "challenge", 0o600)
        self.attested(True)

    def image(self, tag, name):
        """The registry's tag points at the manifest called name; its digest."""
        write(os.path.join(self.stubs, "manifest-" + tag), manifest(name))
        return digest(manifest(name))

    def release(self, commit, name):
        """A commit CI published: main and the commit's tag at one manifest."""
        self.image(commit, name)
        return self.image("main", name)

    def attested(self, yes):
        f = os.path.join(self.stubs, "attestations.json")
        if yes:
            write(f, json.dumps({"attestations": [{"bundle": {"b": 1}}]}))
        elif os.path.exists(f):
            os.remove(f)

    def serving(self, color, commit, name):
        port = {"blue": 8081, "green": 8082}[color]
        self.image(commit, name)
        write(os.path.join(self.root, "var/lib/usnm-serving/active"), color + "\n")
        write(os.path.join(self.root, "etc/usnm-serving/api-%s.env" % color),
              "API_IMAGE=%s/usnewsmap-api@%s\nAPI_COMMIT=%s\nUSNM_BIND=127.0.0.1:%d\n"
              % (HOST, digest(manifest(name)), commit, port))
        write(os.path.join(self.root, "etc/usnm-serving/upstream.caddy"), "reverse_proxy 127.0.0.1:%d\n" % port)

    def update(self, *extra, **env):
        return subprocess.run(["bash", self.SCRIPT, "--registry", REGISTRY, "--drain-secs", "0", "--ready-secs", "1",
                               *extra], env={**self.env, **env}, capture_output=True, text=True)

    def read(self, rel):
        with open(os.path.join(self.root, rel)) as f:
            return f.read()

    def exists(self, rel):
        return os.path.exists(os.path.join(self.root, rel))

    def github_calls(self):
        return [c for c in self.calls() if c.startswith("curl https://api.github.com/")]

    def test_first_deploy_starts_blue_and_points_caddy_at_it(self):
        d = self.release(SHA["new"], "new")
        r = self.update(STUB_READY_PORTS="8081")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(self.read("etc/usnm-serving/api-blue.env"),
                         "API_IMAGE=%s/usnewsmap-api@%s\nAPI_COMMIT=%s\nUSNM_BIND=127.0.0.1:8081\n" % (HOST, d, SHA["new"]))
        self.assertEqual(self.read("etc/usnm-serving/upstream.caddy"), "reverse_proxy 127.0.0.1:8081\n")
        self.assertEqual(self.read("var/lib/usnm-serving/active"), "blue\n")
        calls = self.calls()
        verify = next(c for c in calls if c.startswith("gh attestation verify"))
        for part in ("--source-ref refs/heads/main", "--signer-workflow tgoodyear/usnewsmap.com/.github/workflows/ci.yml",
                     "--format json"):
            self.assertIn(part, verify)
        self.assertNotIn("--source-digest", verify)
        order = [c for c in calls if c.startswith(("systemctl restart", "systemctl reload", "systemctl enable",
                                                     "podman pull"))]
        self.assertEqual([c.split()[1] for c in order], ["pull", "restart", "reload", "enable", "restart"], order)
        # The edge warms only once traffic has moved to the new color.
        self.assertEqual(order[-1], "systemctl restart --no-block usnm-edge-warm.service")
        self.assertFalse(any("arm-token" in c or "registry-refresh-token" in c for c in calls))
        self.assertFalse(self.exists("etc/usnm-serving/hold") or self.exists("var/lib/usnm-serving/pending"))

    def test_the_image_serving_asks_github_nothing(self):
        self.release(SHA["old"], "old")
        self.serving("blue", SHA["old"], "old")
        r = self.update()
        self.assertEqual((r.returncode, r.stdout), (0, ""), r.stderr)
        self.assertEqual(self.github_calls(), [])

    def test_switch_verifies_only_production_listener(self):
        self.serving("blue", SHA["old"], "old")
        self.release(SHA["new"], "new")
        r = self.update(STUB_READY_PORTS="8081 8082", STUB_EXTRA_SERVER="1")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(self.read("var/lib/usnm-serving/active"), "green\n")

    def test_a_new_image_waits_for_its_attestation_then_gives_up(self):
        self.serving("blue", SHA["old"], "old")
        d = self.release(SHA["new"], "new")
        self.attested(False)
        r = self.update()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("waiting for the attestation", r.stdout)
        self.assertEqual(self.read("var/lib/usnm-serving/pending").split()[0], d)
        self.assertEqual(len(self.github_calls()), 1)
        # Past the first half hour, asked at most every 10 minutes.
        now = int(time.time())
        write(os.path.join(self.root, "var/lib/usnm-serving/pending"), "%s %d %d\n" % (d, now - 3600, now - 60))
        open(self.log, "w").close()
        self.assertEqual(self.update().returncode, 0)
        self.assertEqual(self.github_calls(), [])
        write(os.path.join(self.root, "var/lib/usnm-serving/pending"), "%s %d %d\n" % (d, now - 3600, now - 700))
        self.update()
        self.assertEqual(len(self.github_calls()), 1)
        # After 3 hours, rejected, and then never asked about again.
        write(os.path.join(self.root, "var/lib/usnm-serving/pending"), "%s %d %d\n" % (d, now - 4 * 3600, now - 700))
        r = self.update()
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.read("var/lib/usnm-serving/rejected"), d + "\n")
        open(self.log, "w").close()
        self.attested(True)
        r = self.update(STUB_READY_PORTS="8081 8082")
        self.assertEqual((r.returncode, self.github_calls()), (0, []))
        self.assertEqual(self.read("var/lib/usnm-serving/active"), "blue\n")

    def test_switch_drains_and_stops_the_old_color(self):
        self.serving("blue", SHA["old"], "old")
        self.release(SHA["new"], "new")
        r = self.update(STUB_READY_PORTS="8081 8082")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertEqual(self.read("etc/usnm-serving/upstream.caddy"), "reverse_proxy 127.0.0.1:8082\n")
        self.assertEqual(self.read("var/lib/usnm-serving/active"), "green\n")
        calls = self.calls()
        self.assertIn("systemctl disable --quiet usnm-api@blue.service", calls)
        self.assertIn("systemctl stop usnm-api@blue.service", calls)
        self.assertLess(calls.index("systemctl reload caddy.service"), calls.index("systemctl stop usnm-api@blue.service"))

    def test_a_color_that_never_gets_ready_is_rejected_and_blue_keeps_serving(self):
        self.serving("blue", SHA["old"], "old")
        d = self.release(SHA["new"], "new")
        r = self.update(STUB_READY_PORTS="8081")
        self.assertEqual(r.returncode, 1)
        self.assertIn("is rejected", r.stdout + r.stderr)
        self.assertEqual(self.read("var/lib/usnm-serving/rejected"), d + "\n")
        self.assertEqual(self.read("etc/usnm-serving/upstream.caddy"), "reverse_proxy 127.0.0.1:8081\n")
        self.assertEqual(self.read("var/lib/usnm-serving/active"), "blue\n")
        self.assertIn("systemctl stop usnm-api@green.service", self.calls())
        self.assertNotIn("systemctl reload caddy.service", self.calls())

    def test_nothing_ready_means_the_host_not_the_image(self):
        self.serving("blue", SHA["old"], "old")
        self.release(SHA["new"], "new")
        r = self.update(STUB_READY_PORTS="")
        self.assertEqual(r.returncode, 1)
        self.assertIn("isn't rejected", r.stdout + r.stderr)
        self.assertFalse(self.exists("var/lib/usnm-serving/rejected"))

    def test_a_first_deploy_that_never_gets_ready_is_tried_again(self):
        self.release(SHA["new"], "new")
        r = self.update(STUB_READY_PORTS="")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no color serves to compare", r.stdout + r.stderr)
        self.assertFalse(self.exists("var/lib/usnm-serving/rejected"))
        self.assertIn("systemctl stop usnm-api@blue.service", self.calls())

    def test_a_switch_whose_rollback_cant_be_confirmed_holds_with_both_up(self):
        self.serving("blue", SHA["old"], "old")
        d = self.release(SHA["new"], "new")
        r = self.update(STUB_READY_PORTS="8081 8082", STUB_CADDY_STUCK="8099")
        self.assertEqual(r.returncode, 1)
        self.assertIn("can't be confirmed", r.stdout + r.stderr)
        self.assertTrue(self.exists("etc/usnm-serving/hold"))
        self.assertIn(d, self.read("var/lib/usnm-serving/rejected"))
        self.assertEqual(self.read("var/lib/usnm-serving/active"), "blue\n")
        self.assertFalse([c for c in self.calls() if c.startswith("systemctl stop usnm-api@")])

    def test_a_switch_that_doesnt_take_goes_back(self):
        self.serving("blue", SHA["old"], "old")
        d = self.release(SHA["new"], "new")
        r = self.update(STUB_READY_PORTS="8081 8082", STUB_CADDY_STUCK="8081")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.read("etc/usnm-serving/upstream.caddy"), "reverse_proxy 127.0.0.1:8081\n")
        self.assertEqual(self.read("var/lib/usnm-serving/active"), "blue\n")
        self.assertIn(d, self.read("var/lib/usnm-serving/rejected"))
        self.assertIn("systemctl stop usnm-api@green.service", self.calls())
        self.assertFalse(self.exists("etc/usnm-serving/hold"))

    def test_bad_attestation_or_mismatched_tag_rejects_before_pulling(self):
        d = self.release(SHA["new"], "new")
        r = self.update(STUB_READY_PORTS="8081", STUB_BAD_ATTESTATION="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn(d, self.read("var/lib/usnm-serving/rejected"))
        # main moved on, but the attestation's commit tags another manifest.
        d2 = self.image("main", "newer")
        r = self.update(STUB_READY_PORTS="8081")
        self.assertEqual(r.returncode, 1)
        self.assertIn("isn't the same manifest", r.stdout + r.stderr)
        self.assertIn(d2, self.read("var/lib/usnm-serving/rejected"))
        self.assertFalse(any(c.startswith("podman pull") for c in self.calls()))

    def test_a_registry_error_on_the_commit_tag_is_tried_again(self):
        self.serving("blue", SHA["old"], "old")
        d = self.release(SHA["new"], "new")
        r = self.update(STUB_READY_PORTS="8081 8082", STUB_SKOPEO_DOWN=SHA["new"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("connection reset", r.stdout + r.stderr)
        self.assertFalse(self.exists("var/lib/usnm-serving/rejected"))
        # The registry answering that there's no such tag is final.
        os.remove(os.path.join(self.stubs, "manifest-" + SHA["new"]))
        r = self.update(STUB_READY_PORTS="8081 8082")
        self.assertEqual(r.returncode, 1)
        self.assertEqual(self.read("var/lib/usnm-serving/rejected"), d + "\n")

    def test_dry_run_never_records_a_rejection(self):
        self.release(SHA["new"], "new")
        r = self.update("--dry-run", STUB_BAD_ATTESTATION="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("dry run:", r.stdout + r.stderr)
        self.assertFalse(self.exists("var/lib/usnm-serving/rejected") or self.exists("var/lib/usnm-serving/pending"))

    def test_the_default_wait_covers_the_apis_start_budget(self):
        with open(self.SCRIPT) as f:
            default = int(re.search(r"READY_SECS=(\d+)", f.read()).group(1))
        with open(os.path.join(ROOT, "infra/modules/containerapp.bicep")) as f:
            bicep = f.read()
        load = int(re.search(r"var loadSecs = (\d+)", bicep).group(1))
        warm = int(re.search(r"var startupWarmUpSecs = (\d+)", bicep).group(1))
        self.assertGreaterEqual(default, load + warm + 60)

    def test_commit_rolls_back_and_holds(self):
        self.release(SHA["old"], "old")
        self.serving("green", SHA["new"], "new")
        self.image("main", "new")
        r = self.update("--commit", SHA["old"], STUB_READY_PORTS="8081 8082", STUB_SOURCE=SHA["old"])
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        self.assertIn("API_COMMIT=" + SHA["old"], self.read("etc/usnm-serving/api-blue.env"))
        verify = next(c for c in self.calls() if c.startswith("gh attestation verify"))
        self.assertIn("--source-digest " + SHA["old"], verify)
        self.assertTrue(self.exists("etc/usnm-serving/hold"))
        r = self.update(STUB_READY_PORTS="8081 8082")
        self.assertIn("held:", r.stdout)

    def test_a_late_first_check_still_counts(self):
        # Stalls the script past the wait, right after it sets the deadline.
        stall = os.path.join(self.root, "stall.sh")
        write(stall, """trap 'if [ -n "${set:-}" ]; then trap - DEBUG; /bin/sleep 1.1; echo stalled
elif [[ $BASH_COMMAND == deadline=* ]]; then set=1; fi' DEBUG
""")
        self.release(SHA["new"], "new")
        r = self.update(STUB_READY_PORTS="8081", BASH_ENV=stall)
        self.assertIn("stalled", r.stdout)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)

    def test_commit_already_serving_still_holds(self):
        self.serving("blue", SHA["old"], "old")
        r = self.update("--commit", SHA["old"])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.exists("etc/usnm-serving/hold"))
        self.assertFalse(any(c.startswith("podman pull") for c in self.calls()))

    def test_dry_run_changes_nothing(self):
        self.serving("blue", SHA["old"], "old")
        self.release(SHA["new"], "new")
        r = self.update("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("would deploy %s to green (now %s on blue)" % (SHA["new"], SHA["old"]), r.stdout)
        self.assertFalse(self.exists("var/lib/usnm-serving/pending") or self.exists("etc/usnm-serving/api-green.env"))

    def test_hold_and_searcher_down_do_nothing(self):
        self.serving("blue", SHA["old"], "old")
        self.release(SHA["new"], "new")
        write(os.path.join(self.root, "etc/usnm-serving/hold"), "")
        self.assertIn("held:", self.update().stdout)
        os.remove(os.path.join(self.root, "etc/usnm-serving/hold"))
        self.assertIn("searcher isn't ready", self.update(STUB_SEARCHER_DOWN="1").stdout)
        self.assertIn("searcher isn't ready", self.update(STUB_ACTIVE="").stdout)
        self.assertFalse(any(c.startswith("skopeo") for c in self.calls()))

    def test_unused_images_are_removed(self):
        self.serving("blue", SHA["old"], "old")
        self.release(SHA["new"], "new")
        keep = "%s/usnewsmap-api@%s" % (HOST, digest(manifest("old")))
        stale = "%s/usnewsmap-api@sha256:%s" % (HOST, "9" * 64)
        other = "docker.io/library/other@sha256:%s" % ("8" * 64)
        r = self.update(STUB_READY_PORTS="8081 8082", STUB_IMAGES=" ".join((keep, stale, other)))
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        removed = [c for c in self.calls() if c.startswith("podman rmi")]
        self.assertEqual(removed, ["podman rmi " + stale])

    def dev_pin_cleanup(self, pinned):
        self.serving("blue", SHA["old"], "old")
        self.release(SHA["new"], "new")
        write(os.path.join(self.root, "etc/usnm-serving-dev/image.env"), "DEV_API_IMAGE=%s\n" % pinned)
        images = ("%s/usnewsmap-api@sha256:%s" % (HOST, "7" * 64),
                  "%s/usnewsmap-api@sha256:%s,sha256:%s" % (HOST, "6" * 64, "5" * 64),
                  "%s/usnewsmap-api@sha256:%s" % (HOST, "9" * 64))
        r = self.update(STUB_READY_PORTS="8081 8082", STUB_IMAGES=" ".join(images))
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return [c[len("podman rmi "):] for c in self.calls() if c.startswith("podman rmi")]

    def test_the_dev_pin_by_digest_survives_image_cleanup(self):
        removed = self.dev_pin_cleanup("%s/usnewsmap-api@sha256:%s" % (HOST, "7" * 64))
        self.assertEqual(sorted(removed), sorted("%s/usnewsmap-api@sha256:%s" % (HOST, c * 64) for c in "69"))

    def test_the_dev_pin_by_image_id_survives_image_cleanup(self):
        removed = self.dev_pin_cleanup("sha256:" + "5" * 64)
        self.assertEqual(sorted(removed), sorted("%s/usnewsmap-api@sha256:%s" % (HOST, c * 64) for c in "79"))

class GenEnv(unittest.TestCase):
    SCRIPT = os.path.join(HERE, "gen-env.sh")
    LOCAL = {"STORAGE_ACCOUNT": "stexampletest", "COSMOS_ENDPOINT": "https://cosmos-example.documents.azure.com:443/",
             "APPLICATIONINSIGHTS_CONNECTION_STRING": "IngestionEndpoint=https://in.example/;ApplicationId=app",
             "API_APP": "ca-example", "AZURE_RESOURCE_GROUP": "rg-example"}

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        env_dir = os.path.join(self.tmp, "env")
        os.makedirs(env_dir)
        shutil.copy(os.path.join(ROOT, "infra", "env", "schema.json"), env_dir)
        committed = {"$schema": "./schema.json", "USNM_BROWSE_PAGES": True, "USNM_CONGRESS_SEARCH": False,
                     "USNM_DNS_ZONE": "usnewsmap.com", "USNM_INGEST_CRON": "0 6 * * 1", "USNM_INGEST_JOBS": True,
                     "USNM_SEARCH_BACKEND": "quickwit", "USNM_USE_ACR": True}
        write(os.path.join(env_dir, "prod.json"), json.dumps(dict(sorted(committed.items())), indent=2) + "\n")
        settings = os.path.join(self.tmp, "settings")
        write(os.path.join(settings, "prod", ".env"), "".join('%s="%s"\n' % kv for kv in self.LOCAL.items()))
        self.bin = os.path.join(self.tmp, "bin")
        write(os.path.join(self.bin, "az"), '#!/bin/sh\necho "az $*" >> "$STUB_LOG"\ncat "$STUB_AZ"\n', 0o755)
        self.env = {**os.environ, "PATH": self.bin + os.pathsep + os.environ["PATH"], "HOME": self.tmp,
                    "USNM_ENV_DIR": env_dir, "USNM_SETTINGS_HOME": settings, "TMPDIR": self.tmp,
                    "STUB_LOG": os.path.join(self.tmp, "log"), "STUB_AZ": os.path.join(self.tmp, "az.json")}

    def gen(self, *extra):
        return subprocess.run(["bash", self.SCRIPT, "--env", "prod", "--index-dir", "/srv/usnm/runs/e/qw", *extra],
                              env=self.env, capture_output=True, text=True, cwd=self.tmp)

    def test_production_enables_shared_log_and_configured_ocr_requests(self):
        env_file = os.path.join(self.env["USNM_ENV_DIR"], "prod.json")
        with open(env_file) as stream:
            settings = json.load(stream)
        settings.update(USNM_OCR_LOCAL=False, USNM_OCR_NODES=True)
        write(env_file, json.dumps(dict(sorted(settings.items())), indent=2) + "\n")
        r = self.gen("--dry-run", "--production")
        self.assertEqual(r.returncode, 0, r.stderr)
        api = dict(line.split("=", 1) for line in self.files(r.stdout)["api.env"].splitlines())
        self.assertEqual(api["USNM_SEARCH_LOG_URL"], "/srv/usnm-lake-t/searches")
        self.assertEqual(api["USNM_OCR_REQUESTS_URL"], "/srv/usnm-lake-t/ocr-requests")

    def test_production_ocr_writer_follows_azure_infrastructure_not_local_ocr(self):
        env_file = os.path.join(self.env["USNM_ENV_DIR"], "prod.json")
        with open(env_file) as stream:
            base = json.load(stream)
        base.update(USNM_OCR_NODES=True, USNM_OCR_LOCAL=False)
        for changes, host, enabled in (
            ({"USNM_INGEST_JOBS": False, "USNM_OCR_SYNC_ONPREM": True}, "batch.example", True),
            ({"USNM_OCR_NODES": False}, "", False),
            ({"USNM_USE_ACR": False}, "", False),
            ({"USNM_INGEST_JOBS": False, "USNM_OCR_LOCAL": True}, "", False),
            ({"USNM_INGEST_JOBS": False, "USNM_OCR_SYNC_ONPREM": True}, "   ", False),
        ):
            with self.subTest(changes=changes, host=host):
                write(env_file, json.dumps(dict(sorted({**base, **changes}.items())), indent=2) + "\n")
                local = {**self.LOCAL, "USNM_BATCH_HOST": host}
                write(os.path.join(self.env["USNM_SETTINGS_HOME"], "prod", ".env"),
                      "".join('%s="%s"\n' % kv for kv in local.items()))
                result = self.gen("--dry-run", "--production")
                self.assertEqual(result.returncode, 0, result.stderr)
                api = self.files(result.stdout)["api.env"]
                self.assertEqual("USNM_OCR_REQUESTS_URL=" in api, enabled)

    def test_check_app_requires_shared_writer_parity_in_production(self):
        self.azure_app(
            USNM_SEARCH_LOG_URL="https://stexampletest.blob.core.windows.net/searches",
            USNM_OCR_REQUESTS_URL="https://stexampletest.blob.core.windows.net/ocr-requests")
        result = self.gen("--dry-run", "--check-app", "--production")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("USNM_OCR_REQUESTS_URL: only in the Azure app", result.stderr)
        env_file = os.path.join(self.env["USNM_ENV_DIR"], "prod.json")
        with open(env_file) as stream:
            settings = json.load(stream)
        settings["USNM_OCR_NODES"] = True
        write(env_file, json.dumps(dict(sorted(settings.items())), indent=2) + "\n")
        result = self.gen("--dry-run", "--check-app", "--production")
        self.assertEqual(result.returncode, 0, result.stderr)

    def files(self, out):
        parts = re.split(r"^== (\S+)\n", out, flags=re.M)[1:]
        return dict(zip(parts[::2], parts[1::2]))

    def test_api_env_follows_the_settings_and_leaves_the_search_log_unset(self):
        r = self.gen("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        api = dict(line.split("=", 1) for line in self.files(r.stdout)["api.env"].splitlines())
        self.assertEqual(api["USNM_REFERENCE_URL"], "/srv/usnm-lake-t/reference")
        self.assertNotIn("blob.core.windows.net", self.files(r.stdout)["api.env"])
        self.assertEqual(api["USNM_QUICKWIT_URL"], "http://127.0.0.1:7280")
        self.assertEqual(api["USNM_RESPONSE_CACHE_URL"], "/srv/usnm-serving/cache")
        self.assertEqual(api["USNM_SITEMAP_STATE_URL"], "/srv/usnm-serving/sitemap-state")
        self.assertEqual(api["USNM_WORD_FEEDBACK_URL"], "/srv/usnm-serving/word-feedback")
        self.assertEqual(api["USNM_ALTO_URL"], "/srv/usnm-lake-t")
        self.assertNotIn("USNM_SITEMAP_GENERATE", api)
        self.assertEqual(api["USNM_ALLOWED_ORIGINS"], "https://usnewsmap.com,https://www.usnewsmap.com")
        self.assertEqual(api["USNM_CONGRESS_SEARCH"], "false")
        self.assertEqual(api["USNM_BROWSE_PAGES"], "true")
        self.assertEqual(api["USNM_INGEST_CRON"], "0 6 * * 1")
        self.assertEqual(api["USNM_COMPUTE_CONCURRENCY"], "2")
        self.assertEqual((api["USNM_PREWARM_STARTUP_BUDGET_SECS"], api["USNM_READY_CAP_SECS"]), ("300", "360"))
        self.assertEqual(api["USNM_PREWARM_BUDGET_SECS"], "0")
        self.assertEqual(api["IDENTITY_ENDPOINT"], "http://localhost:40342/metadata/identity/oauth2/token")
        self.assertEqual(api["USNM_TRUST_CF_CONNECTING_IP"], "true")
        self.assertEqual(api["USNM_READY_REQUIRES_PUBLISHED_INDEXES"], "true")
        for unset in ("USNM_SEARCH_LOG_URL", "USNM_OCR_REQUESTS_URL", "AZURE_CLIENT_ID", "IDENTITY_HEADER",
                      "USNM_AMERICAN_STORIES_SEARCH", "USNM_BIND"):
            self.assertNotIn(unset, api)

    def test_searcher_yaml_reads_the_local_index_with_azures_limits(self):
        files = self.files(self.gen("--dry-run").stdout)
        yaml = files["searcher.yaml"]
        self.assertIn("metastore_uri: file:///srv/usnm/runs/e/qw#polling_interval=30s\n", yaml)
        self.assertIn("default_index_root_uri: file:///srv/usnm/runs/e/qw\n", yaml)
        self.assertIn("data_dir: /var/lib/usnm-searcher\n", yaml)
        self.assertNotIn("azure", yaml)
        self.assertNotIn("__STORAGE_ACCOUNT__", yaml)
        with open(os.path.join(ROOT, "infra/quickwit/searcher.yaml")) as f:
            source = f.read()
        onprem = ("fast_field_cache_capacity", "partial_request_cache_capacity", "max_num_concurrent_split_searches")
        for line in source.splitlines():
            if line.startswith("  ") and not line.lstrip().startswith("#") and line.strip() not in ("azure:",) \
                    and "account:" not in line and not line.lstrip().startswith(onprem):
                self.assertIn(line + "\n", yaml)

    def test_searcher_yaml_carries_the_hosts_values_and_no_comments(self):
        yaml = self.files(self.gen("--dry-run").stdout)["searcher.yaml"]
        for line in ("cluster_id: usnm-isolated-benchmark", "node_id: benchmark",
                     "  fast_field_cache_capacity: 6GB", "  partial_request_cache_capacity: 1GB",
                     "  max_num_concurrent_split_searches: 32", "  request_timeout_secs: 125"):
            self.assertIn(line + "\n", yaml)
        self.assertNotRegex(yaml, r"(?m)^\s*#")

    def test_searcher_env_matches_the_azure_sidecar(self):
        env = dict(line.split("=", 1) for line in self.files(self.gen("--dry-run").stdout)["searcher.env"].splitlines())
        with open(os.path.join(ROOT, "infra/modules/containerapp.bicep")) as f:
            bicep = f.read()
        block = bicep[bicep.index("var quickwitContainer = {"):]
        block = block[block.index("env: ["):block.index("probes:")]
        azure = dict(re.findall(r"name: '([A-Z_]+)'\s*,?\s*value: '([^']*)'", block))
        # On-prem runs the binary, not the image whose QW_LISTEN_ADDRESS this overrides.
        self.assertEqual(azure.pop("QW_LISTEN_ADDRESS"), "127.0.0.1")
        self.assertEqual(env, azure)

    def test_out_writes_private_files_once(self):
        out = os.path.join(self.tmp, "out")
        r = self.gen("--out", out)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(stat.S_IMODE(os.stat(out).st_mode), 0o700)
        for f in ("api.env", "searcher.env", "searcher.yaml"):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(out, f)).st_mode), 0o600, f)
        self.assertNotEqual(self.gen("--out", out).returncode, 0)

    def azure_app(self, **changes):
        api = dict(line.split("=", 1) for line in self.files(self.gen("--dry-run").stdout)["api.env"].splitlines())
        for k in ("IDENTITY_ENDPOINT", "IMDS_ENDPOINT", "USNM_SITEMAP_STATE_URL", "USNM_ALTO_URL", "USNM_WORD_FEEDBACK_URL",
                  "USNM_PREWARM_BUDGET_SECS", "USNM_TRUST_CF_CONNECTING_IP",
                  "USNM_READY_REQUIRES_PUBLISHED_INDEXES"):
            del api[k]
        api.update({"USNM_QUICKWIT_URL": "http://usnm-search-ca-prod", "USNM_RESPONSE_CACHE_URL": "https://x/cache",
                    "USNM_TRUSTED_PROXY_HOPS": "1", "USNM_COMPUTE_CONCURRENCY": "1", "AZURE_CLIENT_ID": "id",
                    "USNM_SITEMAP_GENERATE": "false",
                    "USNM_SEARCH_LOG_URL": "https://x/searches", "USNM_OCR_REQUESTS_URL": "https://x/ocr-requests",
                    "USNM_ALLOWED_ORIGINS": "https://usnewsmap.com,https://www.usnewsmap.com,https://ca.example"})
        api.update(changes)
        with open(self.env["STUB_AZ"], "w") as f:
            json.dump([{"name": k, "value": v} for k, v in api.items() if v is not None], f)

    def test_check_app_accepts_declared_cold_standby_but_rejects_readiness_drift(self):
        env_file = os.path.join(self.env["USNM_ENV_DIR"], "prod.json")
        with open(env_file) as stream:
            settings = json.load(stream)
        settings["USNM_API_MIN_REPLICAS"] = 0
        write(env_file, json.dumps(dict(sorted(settings.items())), indent=2) + "\n")
        self.azure_app(USNM_PREWARM_STARTUP_BUDGET_SECS="0", USNM_READY_CAP_SECS="60")
        result = self.gen("--dry-run", "--check-app")
        self.assertEqual(result.returncode, 0, result.stderr)
        api = dict(line.split("=", 1) for line in self.files(result.stdout)["api.env"].splitlines())
        self.assertEqual(api["USNM_PREWARM_STARTUP_BUDGET_SECS"], "300")
        self.assertEqual(api["USNM_READY_CAP_SECS"], "360")
        self.azure_app(USNM_PREWARM_STARTUP_BUDGET_SECS="0", USNM_READY_CAP_SECS="360")
        result = self.gen("--dry-run", "--check-app")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("expected Azure 60", result.stderr)

    def test_check_app_allows_only_the_listed_differences(self):
        self.azure_app()
        r = self.gen("--dry-run", "--check-app")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("matches ca-example", r.stderr)
        self.azure_app(USNM_CONGRESS_SEARCH=None, USNM_PAGE_LANGUAGE_FILTER="match")
        r = self.gen("--dry-run", "--check-app")
        self.assertEqual(r.returncode, 1)
        self.assertIn("USNM_CONGRESS_SEARCH: only here", r.stderr)
        self.assertIn("USNM_PAGE_LANGUAGE_FILTER: only in the Azure app", r.stderr)

    def test_bad_index_dir_is_refused(self):
        for bad in ("relative/qw", "/srv/../etc", "/srv/qw/", "/srv/q w"):
            r = subprocess.run(["bash", self.SCRIPT, "--env", "prod", "--index-dir", bad, "--dry-run"],
                               env=self.env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 2, bad)


@unittest.skipUnless(LINUX, "needs GNU stat and install")
class Install(Stubbed):
    SCRIPT = os.path.join(HERE, "install.sh")

    def setUp(self):
        super().setUp()
        self.config = os.path.join(self.tmp, "config")
        write(os.path.join(self.config, "api.env"), "USNM_BACKEND=quickwit\n")
        write(os.path.join(self.config, "searcher.env"), "QW_DISABLE_TELEMETRY=1\n")
        write(os.path.join(self.config, "searcher.yaml"), "default_index_root_uri: file:///srv/usnm/runs/e/qw\n")

    def install(self, *extra):
        return subprocess.run(["bash", self.SCRIPT, "--registry", REGISTRY, "--config-dir", self.config,
                               "--skip-quickwit", *extra], env=self.env, capture_output=True, text=True)

    def test_dry_run_changes_nothing(self):
        r = self.install("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("would install %s/etc/systemd/system/usnm-api@.service" % self.root, r.stdout)
        self.assertEqual(os.listdir(self.root), [])

    def test_install_then_nothing_to_change(self):
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        etc = os.path.join(self.root, "etc")
        with open(os.path.join(etc, "usnm-serving/host.env")) as f:
            self.assertEqual(f.read(), "HIMDS_GID=4242\nUSNM_SERVING_REGISTRY=%s\n" % REGISTRY)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(etc, "usnm-serving/api.env")).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.root, "usr/local/sbin/usnm-serving-update")).st_mode),
                         0o755)
        with open(os.path.join(etc, "usnm-serving/upstream.caddy")) as f:
            self.assertEqual(f.read(), "reverse_proxy 127.0.0.1:8081\n")
        for unit in ("usnm-searcher.service", "usnm-api@.service", "cloudflared-usnm-serving.service",
                     "usnm-serving-update.service", "usnm-serving-update.timer",
                     "usnm-edge-warm.service", "usnm-edge-warm.timer"):
            self.assertTrue(os.path.isfile(os.path.join(etc, "systemd/system", unit)), unit)
        self.assertTrue(os.path.isfile(os.path.join(etc, "systemd/journald.conf.d/usnm-serving.conf")))
        self.assert_cache_owned(os.path.join(self.root, "srv/usnm-serving/cache"))
        self.assertIn("chown 1000:1000 %s/srv/usnm-serving/sitemap-state" % self.root, self.calls())
        self.assertIn("chown 1000:1000 %s/srv/usnm-serving/word-feedback" % self.root, self.calls())
        # The ALTO mount point exists before the host mounts the dataset on it, so a color still starts.
        self.assertTrue(os.path.isdir(os.path.join(self.root, "srv/usnm-lake/ocr-local")))
        for d in ("ocr-local", "reference", "searches", "ocr-requests"):
            self.assertTrue(os.path.isdir(os.path.join(self.root, "srv/usnm-lake-t", d)), d)
        # No dev origin unless asked for.
        self.assertFalse(os.path.exists(os.path.join(etc, "systemd/system/usnm-api-dev.service")))
        open(self.log, "w").close()
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("installed", r.stdout)
        self.assertFalse(any(c.startswith(("systemctl restart", "systemctl daemon-reload")) for c in self.calls()))

    def test_per_color_cache_entries_are_linked_into_the_shared_one(self):
        cache = os.path.join(self.root, "srv/usnm-serving/cache")
        entry = "v1/f8/{}.json.zst"
        for where, name, body in (("blue", "only-blue", "blue"), ("blue", "both", "blue"),
                                  ("blue", "kept", "blue"), ("green", "both", "green"),
                                  ("green", "only-green", "green"), ("shared", "kept", "shared")):
            write(os.path.join(cache, where, entry.format(name)), body)
        old = 1_700_000_000
        for name in ("only-blue", "both", "kept"):
            os.utime(os.path.join(cache, "blue", entry.format(name)), (old, old))

        def shared():
            found = {}
            for name in ("only-blue", "only-green", "both", "kept"):
                path = os.path.join(cache, "shared", entry.format(name))
                if os.path.exists(path):
                    with open(path) as f:
                        found[name] = f.read()
            return found

        r = self.install("--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("would run: cp -aln %s/blue/. %s/shared/" % (cache, cache), r.stdout)
        self.assertEqual(shared(), {"kept": "shared"})

        want = {"only-blue": "blue", "only-green": "green", "both": "blue", "kept": "shared"}
        for _ in range(2):
            r = self.install()
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(shared(), want)
            for name in ("only-blue", "both"):
                source = os.stat(os.path.join(cache, "blue", entry.format(name)))
                linked = os.stat(os.path.join(cache, "shared", entry.format(name)))
                self.assertEqual(source.st_ino, linked.st_ino, name)
                self.assertEqual(int(linked.st_mtime), old, name)

    def test_the_old_lake_drop_in_is_removed(self):
        dropin = os.path.join(self.root, "etc/systemd/system/usnm-api@.service.d/azexit-lake.conf")
        write(dropin, "[Service]\nExecStart=\n")
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(dropin))
        metrics = os.path.join(self.root, "etc/systemd/system/cloudflared-usnm-serving.service.d/metrics.conf")
        write(metrics, "[Service]\nEnvironment=TUNNEL_METRICS=127.0.0.1:20242\n")
        r = self.install()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(metrics))
        self.assertIn("systemctl daemon-reload", self.calls())

    def test_dev_needs_an_image_the_first_time(self):
        r = self.install("--dev")
        self.assertEqual(r.returncode, 1)
        self.assertIn("--dev-image", r.stderr)
        r = self.install("--dev-image", "sha256:" + "0" * 64)
        self.assertEqual(r.returncode, 2)
        r = self.install("--dev", "--dev-image", "latest")
        self.assertEqual(r.returncode, 2)

    def test_a_new_tunnel_helper_restarts_the_dev_connector(self):
        r = self.install("--dev", "--dev-image", "sha256:" + "ab" * 32)
        self.assertEqual(r.returncode, 0, r.stderr)
        write(os.path.join(self.root, "etc/cloudflared/usnm-serving-dev.env"), "TUNNEL_TOKEN=x\n")
        helper = os.path.join(self.root, "usr/local/libexec/usnm-serving/run-cloudflared")
        with open(helper, "a") as f:
            f.write("# older\n")
        open(self.log, "w").close()
        self.env["STUB_ACTIVE"] = "usnm-searcher.service caddy.service usnm-api-dev.service cloudflared-usnm-serving-dev.service"
        r = self.install("--dev")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("systemctl restart cloudflared-usnm-serving-dev.service", self.calls())
        self.assertNotIn("systemctl restart usnm-api-dev.service", self.calls())

    def test_dev_refuses_an_image_that_isnt_stored(self):
        image = "sha256:" + "cd" * 32
        self.env["STUB_MISSING_IMAGE"] = image
        r = self.install("--dev", "--dev-image", image)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("isn't stored here", r.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.root, "etc/usnm-serving-dev/image.env")))
        # A dry run doesn't look.
        r = self.install("--dev", "--dev-image", image, "--dry-run")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_dev_cache_expires_and_its_sitemap_state_does_not(self):
        with open(os.path.join(HERE, "usnm-serving.tmpfiles")) as f:
            lines = [l.split() for l in f if l.strip() and not l.startswith("#")]
        self.assertIn(["e", "/srv/usnm-serving-dev/cache", "-", "-", "-", "mM:14d"], lines)
        self.assertFalse(any("usnm-serving-dev/sitemap-state" in l[1] for l in lines))

    def test_dev_origin_install_then_nothing_to_change(self):
        image = "sha256:" + "ab" * 32
        r = self.install("--dev", "--dev-image", image)
        self.assertEqual(r.returncode, 0, r.stderr)
        etc = os.path.join(self.root, "etc")
        with open(os.path.join(etc, "usnm-serving-dev/image.env")) as f:
            self.assertEqual(f.read(), "DEV_API_IMAGE=%s\n" % image)
        for path in ("usnm-serving-dev/api.env", "usnm-serving-dev/robots.txt", "usnm-serving/extra/dev.caddy",
                     "systemd/system/usnm-api-dev.service", "systemd/system/cloudflared-usnm-serving-dev.service"):
            self.assertTrue(os.path.isfile(os.path.join(etc, path)), path)
        self.assertIn("chown 1000:1000 %s/srv/usnm-serving-dev/cache" % self.root, self.calls())
        self.assertIn("systemctl start usnm-api-dev.service", self.calls())
        open(self.log, "w").close()
        # Later runs keep the image without --dev-image, and change nothing.
        r = self.install("--dev")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("installed", r.stdout)
        self.assertFalse(any(c.startswith(("systemctl restart", "systemctl daemon-reload", "systemctl reload"))
                             for c in self.calls()))

    def test_search_log_is_refused_before_the_cutover(self):
        write(os.path.join(self.config, "api.env"), "USNM_SEARCH_LOG_URL=https://x/searches\n")
        r = self.install("--dry-run")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Phase 3", r.stderr)

    def test_production_explicitly_preserves_shared_writers(self):
        write(os.path.join(self.config, "api.env"),
              "USNM_SEARCH_LOG_URL=https://x/searches\nUSNM_OCR_REQUESTS_URL=https://x/ocr-requests\n")
        r = self.install("--production")
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        with open(os.path.join(self.root, "etc/usnm-serving/api.env")) as stream:
            self.assertIn("USNM_SEARCH_LOG_URL=https://x/searches", stream.read())


class Static(unittest.TestCase):
    def test_metrics_listener_rejects_non_loopback_and_invalid_ports(self):
        for value in ("0.0.0.0:20241", "127.0.0.1:0", "127.0.0.1:65536"):
            result = subprocess.run(
                ["bash", os.path.join(HERE, "run-cloudflared.sh")],
                env={**os.environ, "TUNNEL_METRICS": value},
                capture_output=True, text=True)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("TUNNEL_METRICS", result.stderr)
    def read(self, name):
        with open(os.path.join(HERE, name)) as f:
            return f.read()

    def test_shell_syntax_and_shellcheck(self):
        scripts = sorted(f for f in os.listdir(HERE) if f.endswith(".sh"))
        for s in scripts:
            subprocess.run(["bash", "-n", os.path.join(HERE, s)], check=True)
        if shutil.which("shellcheck"):
            r = subprocess.run(["shellcheck", "-x", "-S", "warning",
                                *("scripts/onprem/serving/" + s for s in scripts)],
                               cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stdout)

    def test_every_installed_file_is_here(self):
        install = self.read("install.sh")
        for name in re.findall(r'"\$HERE/([^"]+)"', install) + re.findall(r"(?<![\w-])((?:cloudflared-)?usnm-[a-z@.-]+\.(?:service|timer))\b", install):
            if name.startswith("../") or "$" in name:
                continue
            self.assertTrue(os.path.isfile(os.path.join(HERE, name)), name)

    def test_ports_agree(self):
        caddy = self.read("Caddyfile")
        self.assertIn("http://:8080 {\n\tbind 127.0.0.1\n", caddy)
        self.assertIn("admin 127.0.0.1:2019", caddy)
        self.assertIn("import /etc/usnm-serving/upstream.caddy", caddy)
        update = self.read("update-api.sh")
        self.assertIn("blue) echo 8081 ;; green) echo 8082", update)
        self.assertIn("http://127.0.0.1:8080/readyz", update)
        self.assertIn("http://127.0.0.1:7280/health/readyz", update)
        unit = self.read("usnm-api@.service")
        self.assertIn("-e USNM_BIND=${USNM_BIND}", unit)
        self.assertIn("--stop-timeout 40", unit)
        self.assertIn("--network host", unit)

    def test_edge_flood_limit_covers_exactly_the_searches(self):
        # #1541, ADR-0027 settled decision 9: the fallback Worker's rate-limiting binding,
        # not a zone rule (the Free zone's one rate-limit slot holds the leaked-credential
        # rule). Its paths are checked against the API's own routes here, because this test
        # runs on API changes and the edge job doesn't, so a rename can't leave the edge
        # limit matching nothing.
        with open(os.path.join(ROOT, "edge", "fallback-worker", "worker.mjs")) as f:
            worker = f.read()
        match = re.search(r"export const LIMITED_PATHS = new Set\(\[([^\]]*)\]\);", worker)
        self.assertIsNotNone(match)
        self.assertEqual(sorted(re.findall(r'"([^"]+)"', match.group(1))),
                         ["/api/v1/aggregate", "/api/v1/hits", "/api/v1/search-report", "/api/v1/word-feedback",
                          "/mcp", "/mcp/", "/v1/aggregate", "/v1/hits", "/v1/search-report", "/v1/word-feedback"])
        # The page layout's path has the page id in it, so it is a pattern beside the set (#2026).
        self.assertIn(r'export const LIMITED_PATTERN = /^(?:\/api)?\/v1\/pages\/[^/]+\/(?:layout|alto|words)$/;', worker)
        with open(os.path.join(ROOT, "crates", "usnm-api", "src", "lib.rs")) as f:
            api = f.read()
        for route in ('("/aggregate", get(routes::aggregate))', '("/hits", get(routes::hits))',
                      '("/pages/{doc_id}/layout", get(routes::layout))',
                      '("/search-report", post(routes::search_report))',
                      '("/word-feedback", post(routes::word_feedback))',
                      '.nest("/v1", v1.clone())', '.nest("/api/v1", v1)'):
            self.assertIn(route, api)
        with open(os.path.join(ROOT, "crates", "usnm-api", "src", "mcp.rs")) as f:
            mcp = f.read()
        for path in ("/mcp", "/mcp/"):
            self.assertIn(f'.route_service("{path}",', mcp)
        # No zone rule is recorded any more.
        self.assertFalse(os.path.exists(os.path.join(HERE, "flood-rule.json")))

    def test_logs_keep_no_addresses_or_queries(self):
        self.assertIn("ExecStart=/usr/local/libexec/usnm-serving/run-cloudflared",
                      self.read("cloudflared-usnm-serving.service"))
        run = self.read("run-cloudflared.sh")
        self.assertIn("--loglevel info", run)
        self.assertNotIn("debug", run.split("set -euo pipefail")[1])
        caddy = self.read("Caddyfile")
        # No site logs access; the default log drops each line's request.
        self.assertEqual(caddy.split("http://:8080")[1].count("log"), 0)
        self.assertIn("\tlog default {\n\t\tformat filter {\n\t\t\twrap json\n\t\t\tfields {\n"
                      "\t\t\t\trequest delete\n", caddy)
        self.assertIn("MaxRetentionSec=30day", self.read("journald-usnm-serving.conf"))
        tmpfiles = self.read("usnm-serving.tmpfiles")
        for name in ("shared", "blue", "green"):
            self.assertIn("d /srv/usnm-serving/cache/%s 0750 1000 1000 mM:14d" % name, tmpfiles)
        self.assertIn("-v /srv/usnm-serving/cache/shared:/srv/usnm-serving/cache",
                      self.read("usnm-api@.service"))
        self.assertIn("-v /srv/usnm-serving/sitemap-state:/srv/usnm-serving/sitemap-state",
                      self.read("usnm-api@.service"))
        self.assertIn("d /srv/usnm-serving/sitemap-state 0750 1000 1000 -", tmpfiles)
        self.assertIn("-v /srv/usnm-serving/word-feedback:/srv/usnm-serving/word-feedback",
                      self.read("usnm-api@.service"))
        self.assertIn("d /srv/usnm-serving/word-feedback 0750 1000 1000 -", tmpfiles)

    def test_dev_follows_the_published_reference(self):
        unit = self.read("usnm-api-dev.service")
        env = dict(line.split("=", 1) for line in self.read("api-dev.env").splitlines())
        self.assertEqual(env["USNM_REFERENCE_URL"], "/srv/usnm-lake-t/reference")
        self.assertIn("-v /srv/usnm-lake-t/reference:/srv/usnm-lake-t/reference:ro", unit)
        self.assertNotIn("usnm-serving-dev/reference", unit)
        self.assertEqual(env["USNM_BIND"], "127.0.0.1:8091")
        self.assertIn("reverse_proxy 127.0.0.1:8091", self.read("dev.caddy"))
        self.assertIn("http://:8088 {\n\tbind 127.0.0.1\n", self.read("dev.caddy"))
        # Dev writes nothing prod reads.
        for unset in ("USNM_SEARCH_LOG_URL", "USNM_OCR_REQUESTS_URL", "USNM_COSMOS_ENDPOINT",
                      "USNM_WORD_FEEDBACK_URL", "APPLICATIONINSIGHTS_CONNECTION_STRING"):
            self.assertNotIn(unset, env)
        tunnel = self.read("cloudflared-usnm-serving-dev.service")
        self.assertIn("ExecStart=/usr/local/libexec/usnm-serving/run-cloudflared", tunnel)
        self.assertIn("Environment=TUNNEL_METRICS=127.0.0.1:20241", tunnel)
        self.assertIn("Environment=TUNNEL_METRICS=127.0.0.1:20242", self.read("cloudflared-usnm-serving.service"))

    def test_the_api_reads_the_local_lake(self):
        unit = self.read("usnm-api@.service")
        for mount in ("/srv/usnm-lake-t/ocr-local:/srv/usnm-lake-t/ocr-local:ro",
                      "/srv/usnm-lake-t/reference:/srv/usnm-lake-t/reference:ro",
                      "/srv/usnm-lake-t/searches:/srv/usnm-lake-t/searches",
                      "/srv/usnm-lake-t/ocr-requests:/srv/usnm-lake-t/ocr-requests"):
            self.assertIn("-v " + mount + " ", unit)

    def test_alto_copy_is_mounted_read_only_for_the_api(self):
        unit = self.read("usnm-api@.service")
        self.assertIn("-v /srv/usnm-lake/ocr-local:/srv/usnm-lake/ocr-local:ro --group-add 2101", unit)

    @unittest.skipUnless(LINUX, "needs GNU sed")
    def test_cloudflared_lines_lose_their_query_strings(self):
        program = re.search(r"sed -u -E '([^']+)'", self.read("run-cloudflared.sh")).group(1)
        line = ('ERR  error="Unable to reach the origin service: Get \\"http://127.0.0.1:8080/v1/aggregate'
                '?q=secret+words&from=1900\\": dial tcp 127.0.0.1:8080: connect: connection refused" '
                'dest=https://usnewsmap.com/v1/hits?q=other+secret&page=2 ip=198.41.200.13 type=http')
        # A search with an unescaped backslash or quote: cloudflared quotes and escapes the URL. The
        # two dest= forms were logged by cloudflared 2026.10.6 in the #2901 drill, the Get form follows
        # the line above.
        line += ('\nERR Request failed error="Get \\"http://127.0.0.1:8080/?q=a\\\\secret\\": EOF" event=0'
                 '\nERR Request failed dest="https://usnewsmap.com/?q=a\\\\secret" event=1'
                 '\nERR Request failed dest="https://usnewsmap.com/?q=\\"secret\\"" event=2')
        out = subprocess.run(["sed", "-E", program], input=line + "\nINF Registered tunnel connection\n",
                             capture_output=True, text=True, check=True).stdout
        self.assertNotIn("secret", out)
        self.assertIn('/v1/aggregate?[query removed] dial tcp', out)
        self.assertIn("dest=https://usnewsmap.com/v1/hits?[query removed] ip=198.41.200.13", out)
        for event in range(3):
            self.assertIn(f"?[query removed] {'EOF' + chr(34) + ' ' if event == 0 else ''}event={event}\n", out)
        self.assertIn("INF Registered tunnel connection\n", out)

    def test_no_private_addresses(self):
        private = re.compile(r"(^|[^0-9.])(10\.\d+\.\d+\.\d+|172\.(1[6-9]|2\d|3[01])\.\d+\.\d+|192\.168\.\d+\.\d+)")
        for name in os.listdir(HERE):
            path = os.path.join(HERE, name)
            if name == os.path.basename(__file__) or not os.path.isfile(path):
                continue
            with open(path, errors="replace") as f:
                text = f.read()
            self.assertIsNone(private.search(text), name)


if __name__ == "__main__":
    unittest.main()
