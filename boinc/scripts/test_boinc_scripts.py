"""Tests for boinc/scripts/start-boinc-bridge.sh against a stub az.

The stub answers the calls the script makes and logs each one to STUB_LOG. STUB_TEMPLATE is
the job's template (JSON), STUB_EXEC_STATUS an execution's status, and STUB_NO_JOB=1 gives a
stack with no bridge job. STUB_HANG_MATCH (a substring of the call), STUB_HANG_SKIP and
STUB_HANG_COUNT make chosen calls hang, and STUB_HANG_PIDS lists the processes a hung call
started, so a test can show they were killed. The settings are the committed
boinc/infra/boinc/env/prod.json, read only."""

import json
import os
import sys
import re
import shutil
import signal
import subprocess
import tarfile
import tempfile
import time
import unittest
import importlib.util
import io
from unittest import mock
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
SCRIPTS = os.path.join(ROOT, "scripts")
SCRIPT = os.path.join(HERE, "start-boinc-bridge.sh")
SUB = json.load(open(os.path.join(ROOT, "boinc/infra/boinc/env/prod.json")))["subscriptionId"]

# A hung az, as the tests of the az timeouts need one: the calls whose arguments contain
# STUB_HANG_MATCH are counted in STUB_HANG_STATE; after the first STUB_HANG_SKIP of them, the
# next STUB_HANG_COUNT (default: all) never answer. Like the real az (a Python process with
# children of its own), a hung call leaves a small process tree, and STUB_HANG_PIDS lists it:
# killing only its top process would leave the children holding the caller's pipe open.
STUB_HANG = r"""
if [ -n "${STUB_HANG_MATCH:-}" ] && [[ "$*" == *"$STUB_HANG_MATCH"* ]]; then
  hang_n=$(( $(cat "$STUB_HANG_STATE" 2>/dev/null || echo 0) + 1 )); echo "$hang_n" > "$STUB_HANG_STATE"
  if [ "$hang_n" -gt "${STUB_HANG_SKIP:-0}" ] && [ "$hang_n" -le $(( ${STUB_HANG_SKIP:-0} + ${STUB_HANG_COUNT:-1000000} )) ]; then
    printf '%s\n' "$*" >> "$STUB_LOG"
    echo $$ >> "$STUB_HANG_PIDS"
    bash -c 'echo $$ >> "$0"; sleep 600 & echo $! >> "$0"; wait' "$STUB_HANG_PIDS" &
    wait
  fi
fi
"""

STUB_AZ_BODY = r"""printf '%s\n' "$*" >> "$STUB_LOG"
case "$*" in
  "account show"*) echo "$STUB_SUB" ;;
  "group show"*) ;;
  "stack sub show"*) echo '{"OCR_EXCHANGE_ACCOUNT":{"value":"exchangeprod"}}' ;;
  "storage blob exists"*) echo true ;;
  "storage blob lease acquire"* | "storage blob lease release"*) ;;
  "stack group show"*)
    if [ -n "${STUB_NO_JOB:-}" ]; then echo '{}'
    else echo '{"bridgeJobName": {"type": "String", "value": "usnm-boinc-bridge-caj-prod"}}'; fi ;;
  "containerapp job show"*) printf '%s\n' "$STUB_TEMPLATE" ;;
  "containerapp job update"*) ;;
  "containerapp job start"*) echo usnm-boinc-bridge-caj-prod-abc12 ;;
  "containerapp job execution list"*)
    if [ -n "${STUB_RUNNING_JOB:-}" ]; then
      if [[ "$*" == *"--name $STUB_RUNNING_JOB "* ]]; then printf '%s' "${STUB_RUNNING:-}"; fi
    else
      printf '%s' "${STUB_RUNNING:-}"
    fi ;;
  "containerapp job execution show"*"--query properties.status"*) echo "${STUB_EXEC_STATUS:-Succeeded}" ;;
  "containerapp job execution show"*"properties.template"*)
    if [ -n "${STUB_EXEC_ENV:-}" ]; then printf '%s\n' "$STUB_EXEC_ENV"
    else grep '^containerapp job update' "$STUB_LOG" | tail -n 1 |
      sed -e 's/.*--replace-env-vars //' -e 's/ -o none.*//' | tr ' ' '\n' |
      jq -R 'split("=") | {name: .[0], value: (.[1:] | join("="))}' | jq -s .; fi ;;
  *) echo "stub az: unexpected call: $*" >&2; exit 9 ;;
esac
"""
STUB_AZ = "#!/usr/bin/env bash\n" + STUB_HANG + STUB_AZ_BODY

BASE = {
    "AZURE_CLIENT_ID": "client-1",
    "KEY_VAULT_NAME": "usnmboinckvprod",
    "DB_HOST": "db.example.org",
    "DB_NAME": "usnmocr",
    "MASTER_HOST": "boinc.usnewsmap.com",
    "PROJECT_DIR": "/project",
    "HANDOFF_DIR": "/project/handoff",
}


def process_command(pid):
    return subprocess.run(["ps", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout


def pid_alive(pid):
    """Whether the process still runs; a zombie waiting for its parent to reap it does not."""
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


def template(extra=None, drop=None):
    env = [{"name": k, "value": v} for k, v in BASE.items() if k != drop]
    env += [{"name": k, "value": v} for k, v in (extra or {}).items()]
    return json.dumps({"containers": [{"name": "bridge", "image": "x.azurecr.io/b@sha256:" + "0" * 64,
                                       "env": env, "volumeMounts": [{"volumeName": "project"}]}],
                       "volumes": [{"name": "project"}]})


class OperatorWorkspace(unittest.TestCase):
    def test_workspaces_are_unique_private_and_beneath_checkout(self):
        command = 'ENV_NAME=prod; die() { exit 1; }; . scripts/lib/boinc.sh; boinc_workdir; boinc_workdir'
        output = subprocess.check_output(["bash", "-c", command], cwd=ROOT, text=True)
        paths = [Path(line) for line in output.splitlines()]
        try:
            self.assertEqual(len(set(paths)), 2)
            for path in paths:
                self.assertEqual(path.parent, Path(ROOT))
                self.assertEqual(path.stat().st_mode & 0o777, 0o700)
        finally:
            for path in paths:
                shutil.rmtree(path)

    def test_failed_execution_log_is_printed_and_never_fails_the_caller(self):
        stub = r"""
az() {
  case "$*" in
    *"workspace list"*) echo ws-id ;;
  esac
}
python3() {
  [[ "$*" == *"'bad-exec-'"* ]] && echo '{"tables":[{"rows":[["t1","Error: boom"]]}]}' || echo '{"tables":[{"rows":[]}]}'
}
"""
        command = (stub + "set -euo pipefail; ENV_NAME=prod; SUBSCRIPTION=s; die() { exit 1; }; "
                   ". scripts/lib/boinc.sh; boinc_execution_log bad-exec 0; boinc_execution_log quiet-exec 0; "
                   "boinc_execution_log 'x; rm' 0; echo done")
        result = subprocess.run(["bash", "-c", command], cwd=ROOT, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "done")
        self.assertIn("t1  Error: boom", result.stderr)
        self.assertIn("no log lines for quiet-exec yet", result.stderr)
        self.assertNotIn("x; rm", result.stderr)

    def test_release_staging_paths_match_image_build_paths(self):
        release = Path(ROOT, "boinc/scripts/boinc-app-release.sh").read_text()
        container = Path(ROOT, "boinc/images/appver/Containerfile").read_text()
        self.assertIn('appver_binary="/opt/usnm-appver-build/wrapper-candidate/$binary_name"', release)
        self.assertIn("COPY wrapper-candidate /opt/usnm-appver-build/wrapper-candidate", container)
        for name in ("boinc-app-release.sh", "provision-boinc.sh", "build-boinc-images.sh"):
            text = Path(ROOT, "boinc", "scripts", name).read_text()
            self.assertNotIn("mktemp", text)
            self.assertNotIn("/var/tmp", text)


class AcrBuildVerification(unittest.TestCase):
    """Queue/poll/digest regression tests: no Azure calls or paid builds."""

    DIGEST = "sha256:" + "a" * 64
    STUB = r"""#!/usr/bin/env python3
import json, os, pathlib, sys, time
args = sys.argv[1:]
log = pathlib.Path(os.environ["STUB_LOG"])
with log.open("a") as out:
    out.write(json.dumps(args) + "\n")
if args[:2] == ["acr", "build"]:
    if os.environ.get("STUB_STDERR"):
        print(os.environ["STUB_STDERR"], file=sys.stderr)
    print(os.environ["STUB_RUN_ID"])
    sys.exit(int(os.environ.get("STUB_SUBMIT_EXIT", "0")))
if args[:3] == ["acr", "task", "show-run"]:
    time.sleep(float(os.environ.get("STUB_RUN_DELAY", "0")))
    calls = [json.loads(line) for line in log.read_text().splitlines()]
    count = sum(call[:3] == ["acr", "task", "show-run"] for call in calls)
    runs = json.loads(os.environ["STUB_RUNS"])
    run = runs[min(count - 1, len(runs) - 1)]
    if run == "error":
        sys.exit(3)
    print(run if isinstance(run, str) else json.dumps(run))
    sys.exit(0)
if args[:3] == ["acr", "repository", "show"]:
    time.sleep(float(os.environ.get("STUB_DIGEST_DELAY", "0")))
    print(os.environ["STUB_DIGEST"])
    sys.exit(int(os.environ.get("STUB_DIGEST_EXIT", "0")))
sys.exit("unexpected az command: " + repr(args))
"""

    def succeeded(self, **changes):
        return {"status": "Succeeded", "outputImages": [
            {"repository": "nested/image", "tag": "test", "digest": self.DIGEST, **changes}]}

    # For a test whose request is cut off. Unset, SECONDS becomes a plain variable, which only a sleep
    # moves: however slow the machine is, there is time left when the request named in STUB_AWAIT is
    # due. The timer that cuts it off is a real sleep, which starts once the request has reached the
    # stub. A pause between two requests comes after that, so it sleeps at once.
    CLOCK = r"""
unset SECONDS
SECONDS=0
sleep() {
  until grep -qF "$STUB_AWAIT" "$STUB_LOG"; do command sleep 0.05; done
  command sleep "$1"
  SECONDS=$((SECONDS + $1))
}
"""

    def invoke(self, runs=None, **env):
        with tempfile.TemporaryDirectory(prefix=".acr-test-") as work:
            stub = Path(work, "az")
            stub.write_text(self.STUB)
            stub.chmod(0o700)
            log = Path(work, "calls.jsonl")
            values = {**os.environ, "STUB_AZ": str(stub), "STUB_LOG": str(log),
                      "STUB_RUN_ID": "ch2c", "STUB_RUNS": json.dumps(runs or [self.succeeded()]),
                      "STUB_DIGEST": self.DIGEST, "ACR_WAIT_SECONDS": "60", "ACR_POLL_INTERVAL": "0",
                      **env}
            command = (self.CLOCK if "STUB_AWAIT" in env else "") + r"""
set -euo pipefail
. scripts/lib/acr-build.sh
scoped_az() { "$STUB_AZ" "$@" --subscription test-sub; }
acr_build_verified scoped_az test-registry nested/image:test 7200 \
  --platform linux/amd64 --build-arg 'BASE_IMAGE=some image' --file 'a context/Containerfile' 'a context'
echo verified
"""
            result = subprocess.run(["bash", "-c", command], cwd=ROOT, env=values,
                                    capture_output=True, text=True, timeout=90)
            calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
            return result, calls

    def assert_failed(self, runs=None, **env):
        result, calls = self.invoke(runs, **env)
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("verified", result.stdout)
        self.assertEqual(sum(call[:2] == ["acr", "build"] for call in calls), 1)
        return result, calls

    def test_nonzero_cli_exit_does_not_override_successful_remote_run(self):
        result, calls = self.invoke(STUB_SUBMIT_EXIT="17")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Succeeded; verified", result.stderr)
        self.assertEqual(result.stdout.strip(), "verified")
        self.assertEqual(len(calls), 3)
        self.assertIn("--no-wait", calls[0])
        self.assertNotIn("--no-logs", calls[0])
        self.assertEqual(calls[0][-2:], ["--subscription", "test-sub"])
        self.assertIn("BASE_IMAGE=some image", calls[0])
        self.assertIn("a context/Containerfile", calls[0])
        self.assertEqual(calls[0][-3], "a context")
        self.assertEqual(calls[0][calls[0].index("--timeout") + 1], "7200")
        for call in calls:
            self.assertEqual(call[-2:], ["--subscription", "test-sub"])
        self.assertEqual(calls[1][calls[1].index("--run-id") + 1], "ch2c")

    def test_waits_through_queued_started_running_and_transient_read_failures(self):
        runs = [{"status": status} for status in ("Queued", "Started", "Running")]
        result, calls = self.invoke([*runs, "error", "not json", self.succeeded()])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sum(call[:2] == ["acr", "build"] for call in calls), 1)
        self.assertEqual(sum(call[:3] == ["acr", "task", "show-run"] for call in calls), 6)

    def test_failed_terminal_run_rejects_even_an_existing_valid_tag(self):
        for status in ("Failed", "Canceled", "Cancelled", "Error", "Timeout", "Unknown"):
            with self.subTest(status=status):
                result, calls = self.assert_failed([{"status": status}])
                self.assertIn(status, result.stderr)
                self.assertFalse(any(call[:2] == ["acr", "repository"] for call in calls))

    def test_submission_without_valid_run_id_never_falls_back_to_old_tag(self):
        for run_id in ("", "null", "two runs", "ch2c\nch2d", "../ch2c"):
            for exit_code in ("0", "1"):
                with self.subTest(run_id=run_id, exit_code=exit_code):
                    result, calls = self.invoke(STUB_RUN_ID=run_id, STUB_SUBMIT_EXIT=exit_code,
                                                STUB_RUNS=json.dumps([{"status": "Failed"}]))
                    self.assertNotEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(len(calls), 1)

    def test_run_id_acknowledged_only_on_stderr_is_polled(self):
        # Azure CLI 2.90: --no-wait --query runId prints nothing; stderr names the queued run.
        result, calls = self.invoke(STUB_RUN_ID="", STUB_STDERR="WARNING: Queued a build with ID: ch80")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Queued a build with ID: ch80", result.stderr)
        self.assertEqual(calls[1][calls[1].index("--run-id") + 1], "ch80")
        result, calls = self.invoke(STUB_RUN_ID="ch80", STUB_STDERR="WARNING: Queued a build with ID: ch80")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_disagreeing_or_malformed_acknowledgements_are_rejected(self):
        for run_id, stderr in (("ch2c", "WARNING: Queued a build with ID: ch80"),
                               ("", "WARNING: Queued a build with ID: ../ch80"),
                               ("", "WARNING: Queued a build with ID: ch80 and ch81"),
                               ("", "Queued a build with ID: ch80\nQueued a build with ID: ch81")):
            with self.subTest(run_id=run_id, stderr=stderr):
                result, calls = self.invoke(STUB_RUN_ID=run_id, STUB_STDERR=stderr)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(calls), 1)

    def test_polling_timeout_never_reads_an_old_tag(self):
        for run in ({"status": "Running"}, "error", "invalid json", {}, {"status": None}):
            with self.subTest(run=run):
                result, calls = self.assert_failed([run], ACR_WAIT_SECONDS="0")
                self.assertIn("timed out", result.stderr)
                self.assertEqual(len(calls), 1)

    # The stub sleeps past invoke's own limit, so a run that ends at all cut the request off.
    def test_slow_successful_and_failed_status_requests_are_bounded(self):
        for run in (self.succeeded(), {"status": "Failed"}, "error"):
            with self.subTest(run=run):
                # The pause after the request uses the rest of the wait, so no second one starts.
                result, calls = self.assert_failed([run], ACR_WAIT_SECONDS="1", ACR_POLL_INTERVAL="1",
                                                   STUB_RUN_DELAY="120", STUB_AWAIT="show-run")
                self.assertIn("timed out", result.stderr)
                self.assertEqual(len(calls), 2)

    def test_slow_digest_verification_is_bounded(self):
        result, calls = self.assert_failed(ACR_WAIT_SECONDS="1", STUB_DIGEST_DELAY="120",
                                           STUB_AWAIT='"repository", "show"')
        self.assertIn("cannot verify", result.stderr)
        self.assertEqual(calls[-1][:3], ["acr", "repository", "show"])

    def test_success_requires_valid_matching_run_output_and_registry_digest(self):
        invalid_runs = [
            {"status": "Succeeded"},
            self.succeeded(digest="sha256:bad"),
            self.succeeded(repository="other/image"),
            self.succeeded(tag="other"),
            {"status": "Succeeded", "outputImages": []},
            {"status": "Succeeded", "outputImages": self.succeeded()["outputImages"] * 2},
        ]
        for run in invalid_runs:
            with self.subTest(run=run):
                self.assert_failed([run])
        for env in ({"STUB_DIGEST": ""}, {"STUB_DIGEST": "sha256:" + "b" * 64},
                    {"STUB_DIGEST_EXIT": "1"}):
            with self.subTest(env=env):
                self.assert_failed(**env)

    def test_all_build_wrappers_use_shared_helper(self):
        expected = {"boinc/scripts/build-boinc-images.sh": 4, "boinc/scripts/boinc-app-release.sh": 3,
                    "scripts/azure/build-quickwit.sh": 1, "scripts/azure/stand-up.sh": 1}
        for name, count in expected.items():
            text = Path(ROOT, name).read_text()
            self.assertIn(". scripts/lib/acr-build.sh", text)
            self.assertEqual(text.count("acr_build_verified "), count, name)
            # --only-show-errors would hide the queued run id (Azure CLI 2.90).
            self.assertNotIn("acr_build_verified baz ", text, name)
        # Prevent a new shell/workflow caller from reintroducing direct streaming builds/runs.
        for path in [*Path(ROOT).rglob("*.sh"), *Path(ROOT, ".github/workflows").glob("*.yml")]:
            if path.name == "acr-build.sh":
                continue
            commands = "\n".join(line for line in path.read_text().splitlines()
                                 if not line.lstrip().startswith("#"))
            self.assertNotRegex(commands, r"\b(?:az|baz)\s+acr\s+(?:build|run)\b", str(path))


class LogsFrontendRetry(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.dict(os.environ, {"LOG_ANALYTICS_QUERY_HOST": "westus2.api.loganalytics.io"})
        patch.start()
        self.addCleanup(patch.stop)

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("logs_client", Path(SCRIPTS, "azure", "log_analytics.py"))
        cls.client = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.client)

    def test_retry_classification(self):
        error = {"error": {"code": "InsufficientAccessError"}}
        for status in (403, 429, 500, 502, 503):
            self.assertTrue(self.client.retryable(status, error))
        for status, body in [(401, error), (400, error), (403, {}),
                             (403, {"error": {"code": "AuthorizationFailedError"}}),
                             (403, {"error": "InsufficientAccessError"}), (200, error)]:
            self.assertFalse(self.client.retryable(status, body))

    @staticmethod
    def response(status, body):
        response = mock.MagicMock()
        response.status = status
        response.headers = {"via": "frontend", "x-ms-request-id": "request"}
        response.read.return_value = json.dumps(body).encode()
        response.__enter__.return_value = response
        return response

    def run_query(self, responses):
        opener = mock.Mock()
        opener.open.side_effect = responses
        with mock.patch.object(self.client.urllib.request, "build_opener", return_value=opener) as fresh, \
                mock.patch.object(self.client.time, "sleep") as sleep, \
                mock.patch.object(self.client.random, "uniform", return_value=3), \
                mock.patch("sys.stderr", new_callable=io.StringIO) as stderr:
            body, history = self.client.query(SUB, "print 1", token="not-a-real-token")
        return body, history, fresh.call_count, sleep.call_count, stderr.getvalue()

    def test_fresh_connection_then_success(self):
        success = {"tables": [{"columns": [], "rows": []}]}
        result = self.run_query([
            self.response(403, {"error": {"code": "InsufficientAccessError"}}),
            self.response(200, success)])
        self.assertEqual(result[:4], (success, [
            {"attempt": 1, "status": 403, "via": "frontend", "requestId": "request",
             "host": "westus2.api.loganalytics.io"},
            {"attempt": 2, "status": 200, "via": "frontend", "requestId": "request",
             "host": "westus.api.loganalytics.io"}], 2, 0))
        self.assertNotIn("not-a-real-token", result[4])

    def test_partial_response_is_not_success(self):
        with self.assertRaises(self.client.QueryError):
            self.run_query([self.response(200, {"tables": [], "error": {"code": "PartialError"}})])

    def test_real_http_error_is_classified(self):
        error = self.client.urllib.error.HTTPError(
            "https://api.loganalytics.io/query", 403, "Forbidden",
            {"via": "frontend"}, io.BytesIO(b'{"error":{"code":"InsufficientAccessError"}}'))
        result = self.run_query([error, self.response(
            200, {"tables": [{"columns": [], "rows": []}]})])
        self.assertEqual(result[2:4], (2, 0))

    def test_transport_error_preserves_attempts_without_secret(self):
        error = self.client.urllib.error.URLError("sensitive transport payload")
        opener = mock.Mock()
        opener.open.side_effect = [self.response(
            403, {"error": {"code": "InsufficientAccessError"}})] + [error] * 11
        with mock.patch.object(self.client.urllib.request, "build_opener", return_value=opener), \
                mock.patch.object(self.client.time, "sleep"), \
                mock.patch("sys.stderr", new_callable=io.StringIO), \
                self.assertRaises(self.client.QueryError) as caught:
            self.client.query(SUB, "print 1", token="fake")
        self.assertEqual(len(caught.exception.history), 12)
        self.assertEqual(caught.exception.history[-1]["status"], "transport-error")
        self.assertNotIn("sensitive", str(caught.exception))

    def test_response_read_failure_preserves_request_metadata(self):
        response = self.response(200, {})
        response.read.side_effect = self.client.http.client.IncompleteRead(b"sensitive")
        with mock.patch.object(self.client.urllib.request, "build_opener") as opener, \
                mock.patch("sys.stderr", new_callable=io.StringIO), \
                self.assertRaises(self.client.QueryError) as caught:
            opener.return_value.open.return_value = response
            self.client.query(SUB, "print 1", token="fake")
        self.assertEqual(caught.exception.history[0]["requestId"], "request")
        self.assertEqual(caught.exception.history[0]["error"], "response-read-failed")
        self.assertNotIn("sensitive", str(caught.exception))

    def test_absolute_deadline_interrupts_continuously_slow_read(self):
        response = self.response(200, {})
        def slow_read():
            while True:
                time.sleep(0.01)
        response.read.side_effect = slow_read
        started = time.monotonic()
        with mock.patch.object(self.client.urllib.request, "build_opener") as opener, \
                mock.patch("sys.stderr", new_callable=io.StringIO), \
                self.assertRaises(self.client.QueryError) as caught:
            opener.return_value.open.return_value = response
            self.client.query(SUB, "print 1", token="fake", budget=0.1)
        self.assertLess(time.monotonic() - started, 2)
        self.assertEqual(caught.exception.history[0]["error"], "deadline-expired")

    def test_retry_cap(self):
        with self.assertRaisesRegex(self.client.QueryError, "12 attempts"):
            self.run_query([self.response(403, {"error": {"code": "InsufficientAccessError"}})] * 12)

    def test_absolute_deadline_is_not_retried_as_connect_timeout(self):
        dumps = self.client.json.dumps
        def delayed_dump(*args, **kwargs):
            time.sleep(0.08)
            return dumps(*args, **kwargs)
        def slow_connect(*args, **kwargs):
            time.sleep(0.2)
            return self.response(200, {"tables": [{"columns": [], "rows": []}]})
        started = time.monotonic()
        with mock.patch.object(self.client.json, "dumps", side_effect=delayed_dump), \
                mock.patch.object(self.client.urllib.request, "build_opener") as opener, \
                self.assertRaisesRegex(self.client.QueryError, "absolute deadline"):
            opener.return_value.open.side_effect = slow_connect
            self.client.query(SUB, "print 1", token="fake", budget=0.12)
        self.assertLess(time.monotonic() - started, 0.25)
        self.assertEqual(opener.return_value.open.call_count, 1)

    def test_socket_timeout_still_fails_over(self):
        result = self.run_query([TimeoutError("socket inactivity"),
                                 self.response(200, {"tables": [{"columns": [], "rows": []}]})])
        self.assertEqual(result[1][1]["host"], "westus.api.loganalytics.io")

    def test_nonretryable_http_error_stops_once(self):
        for status in (400, 401, 403):
            with self.subTest(status=status), self.assertRaisesRegex(self.client.QueryError, "non-retryable"):
                self.run_query([self.response(status, {"error": {"code": "OtherError"}})])

    def test_time_budget_stops_before_backoff(self):
        with mock.patch.object(self.client.time, "monotonic", side_effect=[0] + [0] * 6 + [89]), \
                mock.patch.object(self.client.time, "sleep") as sleep, \
                mock.patch.object(self.client.random, "uniform", return_value=3), \
                mock.patch.object(self.client.urllib.request, "build_opener") as opener:
            opener.return_value.open.return_value = self.response(
                403, {"error": {"code": "InsufficientAccessError"}})
            with self.assertRaises(self.client.QueryError):
                self.client.query(SUB, "print 1", token="fake")
            sleep.assert_not_called()

    def test_host_derivation_from_workspace_metadata(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(self.client.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout='["westus2"]')
            self.assertEqual(self.client.query_host(SUB.upper(), subscription=SUB),
                             "westus2.api.loganalytics.io")
            self.assertIn(f"[?customerId=='{SUB}'].location", run.call_args.args[0])
            self.assertIn("--subscription", run.call_args.args[0])

    def test_explicit_host_and_location_and_arc_without_az(self):
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(self.client.subprocess, "run") as run:
            self.assertEqual(self.client.query_host(SUB, location="westus2", identity="arc"),
                             "westus2.api.loganalytics.io")
            self.assertEqual(self.client.query_host(SUB, host="eastus.api.loganalytics.io"),
                             "eastus.api.loganalytics.io")
            for host in ("evil.example", "https://westus2.api.loganalytics.io", "api.loganalytics.io/"):
                with self.assertRaises(self.client.QueryError):
                    self.client.query_host(SUB, host=host)
            with self.assertRaises(self.client.QueryError):
                self.client.query_host(SUB, identity="arc")
            run.assert_not_called()

    def test_ordered_hosts_then_global_and_one_extra_pass(self):
        failure = self.response(403, {"error": {"code": "InsufficientAccessError"}})
        result = self.run_query([failure] * 6 + [
            self.response(200, {"tables": [{"columns": [], "rows": []}]})])
        self.assertEqual([x["host"] for x in result[1]],
                         [f"{x}.api.loganalytics.io" for x in
                          ("westus2", "westus", "eastus", "northcentralus", "westcentralus")]
                         + ["api.loganalytics.io", "westus2.api.loganalytics.io"])
        self.assertEqual(result[2:4], (7, 1))

    def test_regional_dns_failure_falls_back_immediately(self):
        error = self.client.urllib.error.URLError("connect failed")
        result = self.run_query([error, self.response(
            200, {"tables": [{"columns": [], "rows": []}]})])
        self.assertEqual([x["host"] for x in result[1]],
                         ["westus2.api.loganalytics.io", "westus.api.loganalytics.io"])
        self.assertEqual(result[3], 0)

    def test_configured_host_order_deduplicated_and_validated(self):
        hosts = "eastus.api.loganalytics.io, westus.api.loganalytics.io,eastus.api.loganalytics.io"
        with mock.patch.dict(os.environ, {"LOG_ANALYTICS_QUERY_HOSTS": hosts}):
            self.assertEqual(self.client.query_hosts(SUB),
                             ["eastus.api.loganalytics.io", "westus.api.loganalytics.io"])
            self.assertEqual(self.client.query_hosts(SUB, hosts="api.loganalytics.io"),
                             ["api.loganalytics.io"])
        for hosts in ("", "westus.api.loganalytics.io,", "evil.example"):
            with self.assertRaises(self.client.QueryError):
                self.client.query_hosts(SUB, hosts=hosts)

    def test_all_retryable_statuses_move_to_next_host(self):
        for status in (403, 429, 500, 503):
            with self.subTest(status=status):
                result = self.run_query([
                    self.response(status, {"error": {"code": "InsufficientAccessError"}}),
                    self.response(200, {"tables": [{"columns": [], "rows": []}]})])
                self.assertEqual([x["host"] for x in result[1]],
                                 ["westus2.api.loganalytics.io", "westus.api.loganalytics.io"])
                self.assertEqual(result[3], 0)


class WorkbookValidation(unittest.TestCase):
    def load_validator(self):
        client_spec = importlib.util.spec_from_file_location(
            "log_analytics", Path(SCRIPTS, "azure", "log_analytics.py"))
        client = importlib.util.module_from_spec(client_spec)
        client_spec.loader.exec_module(client)
        spec = importlib.util.spec_from_file_location(
            "workbook_validation", Path(HERE, "validate-boinc-workbook.py"))
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict("sys.modules", {"log_analytics": client}):
            spec.loader.exec_module(module)
        return module

    def test_exact_nine_queries_are_extracted_and_raw_messages_excluded(self):
        validator = self.load_validator()
        result = {"tables": [{"columns": [{"name": "Log_s"}, {"name": "Count"}],
                              "rows": [["private log contents", 7]]}]}
        positive = {"tables": [{"columns": [{"name": "QueryRouteControl"}], "rows": [[1]]}]}
        with mock.patch("sys.argv", ["validator", "--workspace", SUB, "--location", "westus2"]), \
                mock.patch.object(validator.log_analytics, "access_token", return_value="fake"), \
                mock.patch.object(validator.log_analytics, "query",
                                  side_effect=[(positive, [])] + [(result, [])] * 9) as query, \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(validator.main(), 0)
        receipt = json.loads(out.getvalue())
        self.assertEqual(len(receipt["panels"]), 10)
        self.assertEqual(query.call_count, 10)
        self.assertNotIn("private log contents", out.getvalue())
        self.assertEqual(receipt["panels"][1]["tables"][0]["rowCount"], 1)
        source = json.loads(Path(ROOT, "infra/workbooks/boinc.json").read_text())
        expected = [x["content"]["query"].replace("{TimeRange:grain}", "1h")
                    for x in source["items"] if x["type"] == 3]
        self.assertEqual([call.args[1] for call in query.call_args_list[1:]], expected)

    def test_failure_is_not_zero_rows(self):
        validator = self.load_validator()
        with mock.patch("sys.argv", ["validator", "--workspace", SUB, "--location", "westus2"]), \
                mock.patch.object(validator.log_analytics, "access_token", return_value="fake"), \
                mock.patch.object(validator.log_analytics, "query",
                                  side_effect=validator.log_analytics.QueryError("denied")), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out, \
                mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(validator.main(), 1)
        receipt = json.loads(out.getvalue())
        self.assertTrue(all(row["status"] == "failed" and "tables" not in row
                            for row in receipt["panels"]))


class LogsCallerSubscriptions(unittest.TestCase):
    def test_environment_shell_callers_forward_subscription(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("scripts/lib", "scripts/azure", "ocr/ja-ocr/tools", "ops/queries", "bin"):
                (root / name).mkdir(parents=True)
            (root / "settings.env").write_text("fixture\n")
            (root / "ops/queries/fixture.kql").write_text("print 1")
            (root / "scripts/lib/env.sh").write_text(
                'ENV_FILE=settings.env\n'
                'aget() { case "$1" in AZURE_SUBSCRIPTION_ID) echo selected-subscription ;; '
                '*) echo workspace-guid ;; esac; }\n')
            stub = root / "bin/python3"
            stub.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$CALLER_LOG"\n'
                            'echo \'{"tables":[{"columns":[],"rows":[]}]}\'\n')
            stub.chmod(0o755)
            for script, args in (
                ("scripts/azure/logs.sh", ["--env", "prod", "--query-name", "fixture"]),
                ("ocr/ja-ocr/tools/quality-rows.sh", ["--env", "prod", "--execution",
                                                  "usnm-jaocr-caj-prod-fixture"])):
                target = root / script
                shutil.copy(Path(ROOT, script), target)
                log = root / "arguments"
                result = subprocess.run(
                    ["bash", str(target), *args], cwd=root, text=True, capture_output=True,
                    env={**os.environ, "PATH": str(root / "bin") + os.pathsep + os.environ["PATH"],
                         "CALLER_LOG": str(log), "AZURE_SUBSCRIPTION_ID": "wrong-default"})
                self.assertEqual(result.returncode, 0, result.stderr)
                values = log.read_text().splitlines()
                self.assertEqual(values[values.index("--subscription") + 1], "selected-subscription")

    def test_cluster_report_forwards_selected_subscription(self):
        spec = importlib.util.spec_from_file_location("cluster_report", Path(SCRIPTS, "azure", "qwcluster-report.py"))
        report = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(report)
        with mock.patch.object(report.subprocess, "run") as run:
            run.return_value = mock.Mock(stdout='{"tables":[{"columns":[],"rows":[]}]}', stderr="")
            report.log_query(SUB, "print 1", "P1D", "selected-subscription")
        args = run.call_args.args[0]
        self.assertEqual(args[args.index("--subscription") + 1], "selected-subscription")


class StartBridge(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        bin_dir = os.path.join(self.tmp, "bin")
        os.mkdir(bin_dir)
        with open(os.path.join(bin_dir, "az"), "w") as f:
            f.write(STUB_AZ)
        os.chmod(os.path.join(bin_dir, "az"), 0o755)
        self.log = os.path.join(self.tmp, "az.log")
        self.lock_dir = os.path.join(self.tmp, "boinc.lock")
        self.env = {"PATH": bin_dir + os.pathsep + os.environ["PATH"], "HOME": self.tmp,
                    "STUB_LOG": self.log, "STUB_SUB": SUB, "STUB_TEMPLATE": template(),
                    "USNM_BOINC_LOCK_DIR": self.lock_dir,
                    # The guard's settling window after a failed start: none in tests.
                    "BOINC_START_RECONCILE_SECS": "0", "BOINC_START_RECONCILE_POLL": "0",
                    # A failed read is retried at once, not after the real pause.
                    "BOINC_AZ_READ_BACKOFF": "0",
                    "STUB_HANG_STATE": os.path.join(self.tmp, "hang-state"),
                    "STUB_HANG_PIDS": os.path.join(self.tmp, "hang-pids")}

    def tearDown(self):
        # A test that failed with a hung az still running must not leave it for ten minutes.
        for pid in self.hang_pids():
            command = process_command(pid)
            if pid_alive(pid) and (self.tmp in command or "sleep 600" in command):
                os.kill(pid, signal.SIGKILL)
        shutil.rmtree(self.tmp)

    def hang_pids(self):
        try:
            with open(self.env["STUB_HANG_PIDS"]) as f:
                return [int(line) for line in f.read().split()]
        except FileNotFoundError:
            return []

    def run_script(self, *args, env_name="prod", timeout=None, **extra):
        return subprocess.run([SCRIPT, "--env", env_name, *args], cwd=ROOT, env={**self.env, **extra},
                              capture_output=True, text=True, timeout=timeout)

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as f:
            return f.read().splitlines()

    def update_vars(self):
        [call] = [c for c in self.calls() if c.startswith("containerapp job update")]
        tail = call.split("--replace-env-vars ", 1)[1].split(" -o none", 1)[0]
        return tail.split(" ")

    def test_sets_base_settings_and_step_then_starts_without_override(self):
        r = self.run_script("--step", "gold-prepare", "--var", "GOLD_CAMPAIGN=v1-tess550")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, "usnm-boinc-bridge-caj-prod-abc12\n")
        self.assertEqual(self.update_vars(), [f"{k}={v}" for k, v in BASE.items()]
                         + ["BRIDGE_STEP=gold-prepare", "GOLD_CAMPAIGN=v1-tess550"])
        update = [c for c in self.calls() if c.startswith("containerapp job update")][0]
        self.assertIn("--container-name bridge", update)
        self.assertIn(f"--subscription {SUB}", update)
        [start] = [c for c in self.calls() if c.startswith("containerapp job start")]
        for flag in ("--env-vars", "--image", "--args", "--command", "--container-name"):
            self.assertNotIn(flag, start)
        order = [c.split(" ")[2] for c in self.calls() if c.startswith("containerapp job ")]
        self.assertEqual(order, ["show", "execution", "update", "start", "execution", "execution"])

    def test_drops_a_previous_runs_settings(self):
        r = self.run_script("--step", "register-apps",
                            STUB_TEMPLATE=template({"BRIDGE_STEP": "submit", "JOB_ID": "old"}))
        self.assertEqual(r.returncode, 0, r.stderr)
        vars_ = self.update_vars()
        self.assertIn("BRIDGE_STEP=register-apps", vars_)
        self.assertFalse([v for v in vars_ if v.startswith("JOB_ID=") or v == "BRIDGE_STEP=submit"])

    def test_refuses_to_override_the_jobs_own_settings(self):
        for bad in ("PROJECT_DIR=/tmp", "BRIDGE_STEP=submit", "lower=1", "NOEQUALS"):
            r = self.run_script("--step", "submit", "--var", bad)
            self.assertEqual(r.returncode, 1, bad)
        self.assertEqual(self.calls(), [])

    def test_refuses_a_repeated_var(self):
        r = self.run_script("--step", "submit", "--var", "JOB_ID=a", "--var", "JOB_ID=b")
        self.assertEqual(r.returncode, 1)
        self.assertIn("given twice", r.stderr)

    def test_stops_when_a_base_setting_is_missing(self):
        r = self.run_script("--step", "submit", STUB_TEMPLATE=template(drop="DB_HOST"))
        self.assertEqual(r.returncode, 1)
        self.assertIn("no DB_HOST", r.stderr)
        self.assertFalse([c for c in self.calls() if "job update" in c or "job start" in c])

    def test_no_bridge_job(self):
        r = self.run_script("--step", "submit", STUB_NO_JOB="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no bridge job", r.stderr)

    def test_refuses_while_an_execution_runs(self):
        r = self.run_script("--step", "register-apps", STUB_RUNNING="usnm-boinc-bridge-caj-prod-old11\n")
        self.assertEqual(r.returncode, 1)
        self.assertIn("still running usnm-boinc-bridge-caj-prod-old11", r.stderr)
        self.assertFalse([c for c in self.calls() if "job update" in c or "job start" in c])

    def test_running_quality_or_bridge_job_blocks_only_matching_job_update(self):
        r = self.run_script("--step", "register-apps",
                            STUB_RUNNING_JOB="usnm-boinc-quality-caj-prod",
                            STUB_RUNNING="usnm-boinc-quality-caj-prod-q1\n")
        self.assertEqual(r.returncode, 0, r.stderr)
        base = {"AZURE_CLIENT_ID": "client-2", "HANDOFF_URL": "https://x.blob.core.windows.net/boinc-handoff",
                "COSMOS_ENDPOINT": "https://c.documents.azure.com:443/", "CURATED_URL": "https://d/curated",
                "REFERENCE_URL": "https://d/reference", "OUT_URL": "https://x/ocr-out"}
        tmpl = json.dumps({"containers": [{"name": "handoff", "env": [{"name": k, "value": v} for k, v in base.items()]}]})
        settings_home = os.path.join(self.tmp, "settings-conflict")
        env_dir = os.path.join(settings_home, "prod")
        os.makedirs(env_dir)
        with open(os.path.join(env_dir, ".env"), "w") as f:
            f.write(f'AZURE_SUBSCRIPTION_ID="{SUB}"\n')
            f.write('AZURE_RESOURCE_GROUP="rg-usnm-prod"\n')
            f.write('BOINC_HANDOFF_JOB="usnm-boinc-handoff-caj-prod"\n')
        r_handoff = self.run_script(
            "--target", "handoff", "--step", "collect", "--var", "JOB_ID=" + "a" * 64,
            STUB_TEMPLATE=tmpl, STUB_SUB=SUB, USNM_SETTINGS_HOME=settings_home,
            STUB_RUNNING_JOB="usnm-boinc-bridge-caj-prod",
            STUB_RUNNING="usnm-boinc-bridge-caj-prod-old11\n")
        self.assertEqual(r_handoff.returncode, 0, r_handoff.stderr)
        r_bridge = self.run_script(
            "--target", "bridge", "--step", "register-apps",
            STUB_RUNNING_JOB="usnm-boinc-bridge-caj-prod",
            STUB_RUNNING="usnm-boinc-bridge-caj-prod-old11\n")
        self.assertEqual(r_bridge.returncode, 1)
        self.assertIn("still running usnm-boinc-bridge-caj-prod-old11", r_bridge.stderr)

    def test_fails_when_the_execution_has_another_runs_settings(self):
        r = self.run_script("--step", "register-apps",
                            STUB_EXEC_ENV='[{"name": "BRIDGE_STEP", "value": "submit"}]')
        self.assertEqual(r.returncode, 1)
        self.assertIn("did not start with this run's settings", r.stderr)
        self.assertIn("job stop", r.stderr)

    def test_what_if_changes_nothing(self):
        r = self.run_script("--step", "register-apps", "--what-if")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("BRIDGE_STEP=register-apps", r.stdout)
        self.assertFalse([c for c in self.calls() if "job update" in c or "job start" in c])

    def test_wait_reports_a_failed_execution(self):
        r = self.run_script("--step", "register-apps", "--wait-mins", "5", STUB_EXEC_STATUS="Failed")
        self.assertEqual(r.returncode, 1)
        self.assertIn("ended Failed", r.stderr)
        r = self.run_script("--step", "register-apps", "--wait-mins", "5")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, "usnm-boinc-bridge-caj-prod-abc12\n")

    # Calls that hang: az has no timeout of its own (#932). The timeouts here are a few seconds
    # so a test takes seconds (a read is retried, so one slow stub call is not a failure), and
    # every test that hangs a call also shows that the whole process tree the call started is gone.
    HANG_STATUS = {"STUB_HANG_MATCH": "--query properties.status", "BOINC_AZ_READ_TIMEOUT": "2"}

    def assert_hung_az_gone(self, trees):
        pids = self.hang_pids()
        # Each hung call: the stub az, the shell it started and that shell's sleep.
        self.assertEqual(len(pids), 3 * trees, pids)
        self.assertEqual([p for p in pids if pid_alive(p)], [])

    def status_calls(self):
        return [c for c in self.calls() if "--query properties.status" in c]

    def test_a_hung_status_poll_is_killed_and_retried(self):
        # The first status read is the start guard's, which answers. The poll's first attempt
        # hangs, and the retry finds the execution done.
        start = time.monotonic()
        r = self.run_script("--step", "register-apps", "--wait-mins", "5", timeout=60,
                            STUB_HANG_SKIP="1", STUB_HANG_COUNT="1", **self.HANG_STATUS)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, "usnm-boinc-bridge-caj-prod-abc12\n")
        self.assertIn("timed out after 2s and was killed (attempt 1 of 3); retrying", r.stderr)
        self.assertEqual(len(self.status_calls()), 3)
        self.assertLess(time.monotonic() - start, 30)
        self.assert_hung_az_gone(1)

    def test_a_poll_that_hangs_on_every_attempt_fails_clearly(self):
        r = self.run_script("--step", "register-apps", "--wait-mins", "5", timeout=60,
                            STUB_HANG_SKIP="1", BOINC_AZ_READ_ATTEMPTS="2", **self.HANG_STATUS)
        self.assertEqual(r.returncode, 1)
        self.assertEqual(r.stdout, "")
        self.assertIn("gave up after 2 of 2 attempts", r.stderr)
        self.assertIn("can't read usnm-boinc-bridge-caj-prod-abc12's status", r.stderr)
        self.assertEqual(len(self.status_calls()), 3)
        self.assert_hung_az_gone(2)

    def test_a_poll_is_not_retried_past_the_wait_window(self):
        # With no minutes to wait, the one attempt the window allows is the only one.
        start = time.monotonic()
        r = self.run_script("--step", "register-apps", "--wait-mins", "0", timeout=60,
                            STUB_HANG_SKIP="1", **self.HANG_STATUS)
        self.assertEqual(r.returncode, 1)
        self.assertIn("gave up after 1 of 3 attempts", r.stderr)
        self.assertEqual(len(self.status_calls()), 2)
        self.assertLess(time.monotonic() - start, 30)
        self.assert_hung_az_gone(1)

    def test_a_hung_job_update_is_killed_and_not_retried(self):
        r = self.run_script("--step", "register-apps", timeout=60, BOINC_AZ_WRITE_TIMEOUT="3",
                            STUB_HANG_MATCH="containerapp job update")
        self.assertEqual(r.returncode, 1)
        self.assertIn("az containerapp job update timed out after 3s and was killed; it is not retried", r.stderr)
        self.assertIn("can't set the run's settings", r.stderr)
        self.assertEqual(len([c for c in self.calls() if c.startswith("containerapp job update")]), 1)
        self.assertFalse([c for c in self.calls() if c.startswith("containerapp job start")])
        self.assert_hung_az_gone(1)

    def test_a_hung_job_start_is_killed_and_not_retried(self):
        r = self.run_script("--step", "register-apps", timeout=60, BOINC_AZ_WRITE_TIMEOUT="3",
                            STUB_HANG_MATCH="containerapp job start")
        self.assertEqual(r.returncode, 1)
        self.assertIn("az containerapp job start timed out after 3s and was killed; it is not retried", r.stderr)
        self.assertIn("can't start", r.stderr)
        self.assertEqual(len([c for c in self.calls() if c.startswith("containerapp job start")]), 1)
        self.assertEqual(len([c for c in self.calls() if c.startswith("containerapp job update")]), 1)
        self.assert_hung_az_gone(1)

    def test_handoff_target_sets_handoff_step_in_the_main_group(self):
        base = {"AZURE_CLIENT_ID": "client-2", "HANDOFF_URL": "https://x.blob.core.windows.net/boinc-handoff",
                "COSMOS_ENDPOINT": "https://c.documents.azure.com:443/", "CURATED_URL": "https://d/curated",
                "REFERENCE_URL": "https://d/reference", "OUT_URL": "https://x/ocr-out"}
        tmpl = json.dumps({"containers": [{"name": "handoff", "env": [{"name": k, "value": v} for k, v in base.items()]}]})
        settings_home = os.path.join(self.tmp, "settings")
        for env_name in ("prod", "dev"):
            env_dir = os.path.join(settings_home, env_name)
            os.makedirs(env_dir)
            with open(os.path.join(env_dir, ".env"), "w") as f:
                f.write(f'AZURE_SUBSCRIPTION_ID="{SUB}"\n')
                f.write(f'AZURE_RESOURCE_GROUP="rg-usnm-{env_name}"\n')
                f.write(f'BOINC_HANDOFF_JOB="usnm-boinc-handoff-caj-{env_name}"\n')
            r = self.run_script("--target", "handoff", "--step", "collect", "--var", "JOB_ID=" + "a" * 64,
                                env_name=env_name, STUB_TEMPLATE=tmpl, STUB_SUB=SUB,
                                USNM_SETTINGS_HOME=settings_home)
            self.assertEqual(r.returncode, 0, r.stderr)
            update = [c for c in self.calls() if c.startswith("containerapp job update")][-1]
            self.assertIn(f"--name usnm-boinc-handoff-caj-{env_name} --resource-group rg-usnm-{env_name}", update)
            self.assertIn("HANDOFF_STEP=collect", update)
            self.assertNotIn("BRIDGE_STEP", update)
            # A job deployed before the queue steps has no QUEUE_URL and still runs.
            self.assertNotIn("QUEUE_URL", update)
        with_queue = json.dumps({"containers": [{"name": "handoff", "env": [
            {"name": k, "value": v} for k, v in {**base, "QUEUE_URL": "https://x.queue.core.windows.net"}.items()]}]})
        r = self.run_script("--target", "handoff", "--step", "claim", "--var", "CLAIM_NONCE=abcdefgh12",
                            env_name="prod", STUB_TEMPLATE=with_queue, STUB_SUB=SUB,
                            USNM_SETTINGS_HOME=settings_home)
        self.assertEqual(r.returncode, 0, r.stderr)
        update = [c for c in self.calls() if c.startswith("containerapp job update")][-1]
        self.assertIn("QUEUE_URL=https://x.queue.core.windows.net", update)
        self.assertIn("HANDOFF_STEP=claim", update)
        r = self.run_script("--target", "handoff", "--step", "claim", "--var", "QUEUE_URL=https://evil",
                            env_name="prod", STUB_TEMPLATE=with_queue, USNM_SETTINGS_HOME=settings_home)
        self.assertEqual(r.returncode, 1)
        self.assertIn("can't be changed per run", r.stderr)
        r = self.run_script("--target", "handoff", "--step", "collect", "--var", "HANDOFF_STEP=x",
                            STUB_TEMPLATE=tmpl, USNM_SETTINGS_HOME=settings_home)
        self.assertEqual(r.returncode, 1)


class BaseVarsMatchBicep(unittest.TestCase):
    def test_lists_agree(self):
        with open(SCRIPT) as f:
            m = re.search(r"^BASE_VARS=\(([^)]*)\)", f.read(), re.M)
        script = m.group(1).split()
        with open(os.path.join(ROOT, "boinc/infra/boinc/modules/bridge-job.bicep")) as f:
            bicep = re.findall(r"\{ name: '([A-Z_]+)', value:", f.read())
        self.assertEqual(sorted(script), sorted(bicep))

    def test_handoff_lists_agree(self):
        with open(SCRIPT) as f:
            text = f.read()
        script = re.search(r"^HANDOFF_BASE_VARS=\(([^)]*)\)", text, re.M).group(1).split()
        script += re.search(r"^HANDOFF_OPTIONAL_VARS=\(([^)]*)\)", text, re.M).group(1).split()
        with open(os.path.join(ROOT, "infra/modules/boinc-handoff-job.bicep")) as f:
            bicep = re.findall(r"\{ name: '([A-Z_]+)', value:", f.read())
        self.assertEqual(sorted(script), sorted(bicep))


TEST_CLIENT_SCRIPT = os.path.join(HERE, "boinc-test-client.sh")
APP_RELEASE_SCRIPT = os.path.join(HERE, "boinc-app-release.sh")
HANDOFF_JOB_SCRIPT = os.path.join(ROOT, "boinc/images/bridge/handoff-job.sh")
BRIDGE_JOB_SCRIPT = os.path.join(ROOT, "boinc/images/server/bridge-job.sh")

STUB_TEST_CLIENT_AZ = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_LOG"
case "$*" in
  "account show"*) echo "$STUB_SUB" ;;
  "group show"*) ;;
  "stack group show"*)
    if [ -n "${STUB_NO_VAULT:-}" ]; then echo '{}'
    else echo '{"keyVaultName": {"type": "String", "value": "usnmboinckvprod"}}'; fi ;;
  "group create"*) ;;
  "group exists"*) echo "${STUB_GROUP_EXISTS:-true}" ;;
  "group delete"*) ;;
  "deployment group create"*)
    for arg in "$@"; do
      case "$arg" in
        @*) cp "${arg#@}" "$STUB_PARAMS_OUT" ;;
      esac
    done ;;
  *) echo "stub az: unexpected call: $*" >&2; exit 9 ;;
esac
"""


class TestClient(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        bin_dir = os.path.join(self.tmp, "bin")
        os.mkdir(bin_dir)
        with open(os.path.join(bin_dir, "az"), "w") as f:
            f.write(STUB_TEST_CLIENT_AZ)
        os.chmod(os.path.join(bin_dir, "az"), 0o755)
        self.log = os.path.join(self.tmp, "az.log")
        self.params_out = os.path.join(self.tmp, "params.json")
        self.env = {
            "PATH": bin_dir + os.pathsep + os.environ["PATH"],
            "HOME": self.tmp,
            "TMPDIR": self.tmp,
            "STUB_LOG": self.log,
            "STUB_SUB": SUB,
            "STUB_PARAMS_OUT": self.params_out,
        }

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def run_script(self, *args, **extra):
        return subprocess.run(
            [TEST_CLIENT_SCRIPT, "--env", "prod", *args],
            cwd=ROOT,
            env={**self.env, **extra},
            capture_output=True,
            text=True,
        )

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as f:
            return f.read().splitlines()

    def test_create_defaults_to_disposable_account_and_deploys_test_group(self):
        r = self.run_script("--create")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertTrue(any(c.startswith("group create --name usnm-boinc-test-rg-prod") for c in calls))
        self.assertTrue(any(c.startswith("deployment group create --name usnm-boinc-test-prod --resource-group usnm-boinc-test-rg-prod") for c in calls))
        with open(self.params_out) as f:
            params = json.load(f)["parameters"]
        self.assertEqual(params["env"]["value"], "prod")
        self.assertEqual(params["vmSize"]["value"], "Standard_NC4as_T4_v3")
        self.assertIs(params["spot"]["value"], True)
        self.assertEqual(params["projectUrl"]["value"], "https://boinc.usnewsmap.com/")
        self.assertEqual(params["projectAuthenticator"]["value"], "")

    def test_create_supports_paygo_custom_sku_and_authenticator_file(self):
        auth_file = os.path.join(self.tmp, "auth.txt")
        with open(auth_file, "w") as f:
            f.write("0123456789abcdef0123456789abcdef\n")
        r = self.run_script("--create", "--paygo", "--sku", "Standard_D4s_v5", "--authenticator-file", auth_file)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.params_out) as f:
            params = json.load(f)["parameters"]
        self.assertEqual(params["vmSize"]["value"], "Standard_D4s_v5")
        self.assertIs(params["spot"]["value"], False)
        self.assertEqual(params["projectAuthenticator"]["value"], "0123456789abcdef0123456789abcdef")

    def test_create_what_if_does_not_create_group_or_deployment(self):
        r = self.run_script("--create", "--what-if")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("would create usnm-boinc-test-rg-prod", r.stdout)
        self.assertFalse([c for c in self.calls() if c.startswith("group create") or c.startswith("deployment group create")])

    def test_create_fails_when_stack_or_authenticator_file_is_invalid(self):
        r = self.run_script("--create", STUB_NO_VAULT="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("has no keyVaultName output", r.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith("group create")])

        empty_auth = os.path.join(self.tmp, "empty.txt")
        open(empty_auth, "w").close()
        r = self.run_script("--create", "--authenticator-file", empty_auth)
        self.assertEqual(r.returncode, 1)
        self.assertIn("must contain a non-empty BOINC authenticator", r.stderr)

    def test_delete_removes_group_or_respects_what_if(self):
        r = self.run_script("--delete", "--what-if")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("would delete resource group usnm-boinc-test-rg-prod", r.stdout)
        self.assertFalse([c for c in self.calls() if c.startswith("group delete")])

        r = self.run_script("--delete")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(any(c.startswith("group delete --name usnm-boinc-test-rg-prod --yes --no-wait") for c in self.calls()))

    def test_rejects_invalid_arguments(self):
        for bad in (["--create", "--delete"], [], ["--create", "--sku", "bad/sku"], ["--create", "--authenticator-file", "/nonexistent/auth"]):
            r = self.run_script(*bad)
            self.assertNotEqual(r.returncode, 0, bad)


class AppReleaseArgs(unittest.TestCase):
    def run_release(self, *args):
        return subprocess.run(
            [APP_RELEASE_SCRIPT, "--env", "prod", "--version", "1.0", "--signing-host", "bad host!", *args],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )

    def test_allows_quality_and_qwen_plan_classes(self):
        img = "ghcr.io/tgoodyear/usnm-boinc-worker@sha256:" + "a" * 64
        r = self.run_release("--app", "usnm_quality", "--plan-class", "docker")
        self.assertIn("--signing-host must be a host name", r.stderr)

        for pc in ("docker_mt_2b", "docker_nvidia_cuda_8b"):
            r = self.run_release("--app", "usnm_qwen", "--plan-class", pc, "--worker-image", img)
            self.assertIn("--signing-host must be a host name", r.stderr)
        for pc in ("docker_mt", "docker_nvidia_cuda", "docker_intel_vulkan"):
            r = self.run_release("--app", "usnm_surya", "--plan-class", pc, "--worker-image", img)
            self.assertIn("--signing-host must be a host name", r.stderr)
        r = self.run_release("--app", "usnm_surya", "--plan-class", "intel_vulkan_8b", "--worker-image", img)
        self.assertEqual(r.returncode, 1)
        self.assertIn("unsupported --app and --plan-class", r.stderr)
        r = self.run_release("--app", "usnm_qwen_train", "--plan-class", "docker_nvidia_train", "--worker-image", img)
        self.assertIn("--signing-host must be a host name", r.stderr)

    def test_prepare_only_is_recognized_before_signing_host_validation(self):
        r = self.run_release("--app", "usnm_ocr", "--prepare-only", "--what-if")
        self.assertEqual(r.returncode, 1)
        self.assertIn("--signing-host must be a host name", r.stderr)

    def test_native_amd_allows_only_pinned_vulkan_platforms(self):
        with tempfile.TemporaryDirectory() as folder:
            binary = Path(folder) / "usnm_qwen"
            binary.write_bytes(b"fixture")
            for platform in ("x86_64-pc-linux-gnu", "windows_x86_64",
                             "aarch64-unknown-linux-gnu", "arm64-apple-darwin", "x86_64-apple-darwin"):
                r = subprocess.run(
                    [APP_RELEASE_SCRIPT, "--env", "prod", "--version", "1.0",
                     "--signing-host", "fixture.invalid", "--app", "usnm_qwen",
                     "--kind", "native", "--binary", str(binary),
                     "--plan-class", "amd_vulkan_8b", "--platform", platform],
                    cwd=ROOT, capture_output=True, text=True,
                )
                self.assertNotEqual(r.returncode, 0)
                if platform in ("x86_64-pc-linux-gnu", "windows_x86_64"):
                    self.assertIn("requires --extra-file llama-server", r.stderr)
                else:
                    self.assertIn("native --plan-class amd_vulkan_8b is not supported", r.stderr)
            r = self.run_release("--app", "usnm_surya", "--kind", "native",
                                 "--binary", str(binary), "--plan-class", "amd_vulkan_8b")
            self.assertIn("--app and --plan-class for --kind native", r.stderr)

    def test_native_nvidia_vulkan_8b_classes_allow_linux_and_windows_x86_64(self):
        # nvidia_vulkan_8b and the 6 GB partial-offload class share the Windows Vulkan bundle (#1672).
        with tempfile.TemporaryDirectory() as folder:
            binary = Path(folder) / "usnm_qwen"
            binary.write_bytes(b"fixture")
            for plan in ("nvidia_vulkan_8b", "nvidia_vulkan_6gb_8b"):
                for platform in ("x86_64-pc-linux-gnu", "windows_x86_64",
                                 "aarch64-unknown-linux-gnu", "arm64-apple-darwin", "x86_64-apple-darwin"):
                    with self.subTest(plan=plan, platform=platform):
                        r = subprocess.run(
                            [APP_RELEASE_SCRIPT, "--env", "prod", "--version", "1.0",
                             "--signing-host", "fixture.invalid", "--app", "usnm_qwen",
                             "--kind", "native", "--binary", str(binary),
                             "--plan-class", plan, "--platform", platform],
                            cwd=ROOT, capture_output=True, text=True,
                        )
                        self.assertNotEqual(r.returncode, 0)
                        if platform in ("x86_64-pc-linux-gnu", "windows_x86_64"):
                            self.assertIn("requires --extra-file llama-server", r.stderr)
                        else:
                            self.assertIn(f"native --plan-class {plan} is not supported", r.stderr)

    def test_native_xiaomi_classes_allow_the_platforms_of_their_qwen_classes(self):
        # #1776: releasable later; mt_x08 on every platform but ARM Linux, the GPU classes
        # where their 8B class runs.
        platforms = ("x86_64-pc-linux-gnu", "windows_x86_64", "aarch64-unknown-linux-gnu",
                     "arm64-apple-darwin", "x86_64-apple-darwin")
        allowed = {
            "mt_x08": set(platforms) - {"aarch64-unknown-linux-gnu"},
            "apple_gpu_x08": {"arm64-apple-darwin"},
            "nvidia_vulkan_x08": {"x86_64-pc-linux-gnu", "windows_x86_64"},
            "intel_vulkan_x08": {"x86_64-pc-linux-gnu", "windows_x86_64"},
            "amd_vulkan_x08": {"x86_64-pc-linux-gnu", "windows_x86_64"},
        }
        with tempfile.TemporaryDirectory() as folder:
            binary = Path(folder) / "usnm_qwen"
            binary.write_bytes(b"fixture")
            for plan, ok in allowed.items():
                for platform in platforms:
                    with self.subTest(plan=plan, platform=platform):
                        r = subprocess.run(
                            [APP_RELEASE_SCRIPT, "--env", "prod", "--version", "1.0",
                             "--signing-host", "fixture.invalid", "--app", "usnm_qwen",
                             "--kind", "native", "--binary", str(binary),
                             "--plan-class", plan, "--platform", platform],
                            cwd=ROOT, capture_output=True, text=True,
                        )
                        self.assertNotEqual(r.returncode, 0)
                        if platform in ok:
                            self.assertIn("requires --extra-file llama-server", r.stderr)
                        else:
                            self.assertIn(f"native --plan-class {plan} is not supported", r.stderr)

    def test_onprem_host_and_ct_are_validated(self):
        # #961: checked with the other arguments, before the settings are read.
        r = subprocess.run(
            [APP_RELEASE_SCRIPT, "--env", "prod", "--version", "1.0", "--signing-host", "fixture.invalid",
             "--app", "usnm_ocr", "--onprem-host", "bad host!", "--onprem-ct", "930"],
            cwd=ROOT, capture_output=True, text=True)
        self.assertIn("--onprem-host must be a host name", r.stderr)
        for ct in ("23", "abc", "230; id"):
            r = subprocess.run(
                [APP_RELEASE_SCRIPT, "--env", "prod", "--version", "1.0", "--signing-host", "fixture.invalid",
                 "--app", "usnm_ocr", "--onprem-host", "pve.example", "--onprem-ct", ct],
                cwd=ROOT, capture_output=True, text=True)
            self.assertIn("--onprem-ct must be a container id", r.stderr, ct)

    def run_with_settings(self, server, *extra):
        """The release script on a copy of prod's settings with "server" set, through the loader
        (scripts/lib/boinc.sh) and a stub az that sees the subscription and the group."""
        settings = json.loads(Path(ROOT, "boinc/infra/boinc/env/prod.json").read_text())
        settings["server"] = server
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "prod.json")
            path.write_text(json.dumps(settings, indent=2, sort_keys=True) + "\n")
            bin_dir = Path(tmp, "bin"); bin_dir.mkdir()
            az = bin_dir / "az"
            az.write_text('#!/usr/bin/env bash\ncase "$*" in "account show"*) echo "$STUB_SUB" ;; "group show"*) ;; '
                          '*) echo "stub az: unexpected $*" >&2; exit 9 ;; esac\n')
            az.chmod(0o755)
            env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", USNM_BOINC_TEST="1",
                       USNM_BOINC_SETTINGS_FILE=str(path), STUB_SUB=settings["subscriptionId"])
            return subprocess.run(
                [APP_RELEASE_SCRIPT, "--env", "prod", "--version", "1.0", "--signing-host", "fixture.invalid",
                 "--app", "usnm_ocr", *extra], cwd=ROOT, env=env, capture_output=True, text=True)

    def test_onprem_settings_load_and_need_the_onprem_host(self):
        # #974 review: "server": "onprem" goes through the shared loader, then asks for the host.
        r = self.run_with_settings("onprem", "--what-if")
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("unknown keys", r.stderr)
        self.assertIn('has "server": "onprem": give --onprem-host and --onprem-ct', r.stderr)
        r = self.run_with_settings("azure", "--onprem-host", "pve.example", "--onprem-ct", "930", "--what-if")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('--onprem-host and --onprem-ct are for "server": "onprem"', r.stderr)

    def test_ocr_and_gold_need_hold_or_outrank_pinned(self):
        # #1687: a new usnm_ocr version outranked 106 and starved the bundles pinned to it.
        r = self.run_with_settings("azure", "--what-if")
        self.assertEqual(r.returncode, 1)
        self.assertIn("Give --hold to publish it deprecated", r.stderr)
        r = self.run_with_settings("azure", "--hold", "--outrank-pinned", "--what-if")
        self.assertIn("not both", r.stderr)
        for flag in ("--hold", "--outrank-pinned"):
            r = self.run_with_settings("azure", flag, "--what-if")
            self.assertNotIn("Give --hold", r.stderr)
        text = Path(APP_RELEASE_SCRIPT).read_text()
        self.assertIn('! $HOLD || [ -z "$ACCEPTANCE_CONFIG" ] || die "a held version', text)
        # The image carries the hold, so a --prepare-only image published later is held too.
        self.assertIn('--build-arg "HOLD=$hold_arg"', text.split("acr_build_verified baz_build", 2)[2])
        self.assertIn('--build-arg "BINARY_PATH=$appver_binary" --build-arg "HOLD=$hold_arg")', text)
        # Gold reads the binding from the running server, not from the checkout.
        self.assertIn("podman exec usnm-boinc-server cat /usr/local/lib/usnm-boinc/gold-engine-platforms.json", text)
        self.assertIn('$HOLD || die "the running server\'s gold-engine-platforms.json binds no', text)

    def test_every_caller_of_the_release_script_passes_a_mode(self):
        # #1687: a caller that releases usnm_ocr or usnm_gold without --hold or --outrank-pinned
        # fails at signing. Every tracked file that runs the script, other than its tests and
        # docs, must pass release_mode_args() (or a literal mode).
        files = subprocess.run(["git", "grep", "-l", "boinc-app-release.sh", "--", ":!*.md",
                                ":!boinc/scripts/boinc-app-release.sh", ":!**/test_*.py"],
                               cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
        runs = re.compile(r"""["']boinc-app-release\.sh["'],|boinc/scripts/boinc-app-release\.sh\s+--""")
        callers = sorted(name for name in files if runs.search(Path(ROOT, name).read_text()))
        self.assertEqual(callers, ["boinc/scripts/bootstrap_pipeline.py", "boinc/scripts/onprem_pipeline.py"])
        for name in callers:
            text = Path(ROOT, name).read_text()
            call = text.index('"boinc-app-release.sh", *args)')
            self.assertIn("args += release_mode_args(self.config)", text[:call][-400:], name)

    def test_hold_flags_are_only_for_ocr_and_gold(self):
        img = "ghcr.io/tgoodyear/usnm-boinc-worker@sha256:" + "a" * 64
        settings = json.loads(Path(ROOT, "boinc/infra/boinc/env/prod.json").read_text())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "prod.json")
            path.write_text(json.dumps(dict(settings, server="azure"), indent=2, sort_keys=True) + "\n")
            bin_dir = Path(tmp, "bin"); bin_dir.mkdir()
            (bin_dir / "az").write_text('#!/usr/bin/env bash\ncase "$*" in "account show"*) echo "$STUB_SUB" ;; '
                                        '"group show"*) ;; *) exit 9 ;; esac\n')
            (bin_dir / "az").chmod(0o755)
            env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", USNM_BOINC_TEST="1",
                       USNM_BOINC_SETTINGS_FILE=str(path), STUB_SUB=settings["subscriptionId"])
            r = subprocess.run([APP_RELEASE_SCRIPT, "--env", "prod", "--version", "1.0", "--signing-host",
                                "fixture.invalid", "--app", "usnm_qwen", "--plan-class", "docker_mt_2b",
                                "--worker-image", img, "--hold", "--what-if"],
                               cwd=ROOT, env=env, capture_output=True, text=True)
        # A container Qwen version still can't be held; native Qwen can (#1672).
        self.assertIn("--hold is for usnm_ocr and usnm_gold container versions and native usnm_qwen and usnm_ocr_native versions",
                      r.stderr)

    def test_onprem_publish_builds_on_the_host_and_skips_acr(self):
        text = Path(APP_RELEASE_SCRIPT).read_text()
        onprem = text.split('if [ "$SERVER_MODE" = onprem ]; then\n  # The same context')[1].split("\nacr_build_verified")[0]
        self.assertIn('--build-arg "SERVER_IMAGE=$SERVER_IMAGE"', onprem)
        self.assertIn("--pull=never --network=none", onprem)
        self.assertIn('--iidfile "$d/iid"', onprem)
        self.assertIn("--image $(printf '%q' \"$appver_image\")", onprem)
        self.assertIn("appver_image=$(tr -d", onprem)
        self.assertIn("usnm-boinc-step --env $ENV_NAME --target publish --step publish", onprem)
        self.assertNotIn("images.appver =", onprem)
        self.assertNotIn("boinc/scripts/provision-boinc.sh --env", onprem)
        self.assertIn('boinc_check_public_health "$work/project.xml"', onprem)
        # It ends before the ACR build, the Azure publish and the images.appver write.
        self.assertIn("  exit 0\nfi", onprem + "\nfi")

    def test_rejects_qwen_without_worker_image_or_wrong_plan_class(self):
        r = self.run_release("--app", "usnm_qwen", "--plan-class", "docker_nvidia_cuda_8b")
        self.assertEqual(r.returncode, 1)
        self.assertIn("usnm_qwen has its own worker image: give --worker-image", r.stderr)

        r = self.run_release("--app", "usnm_qwen", "--plan-class", "docker")
        self.assertEqual(r.returncode, 1)
        self.assertIn("--app and --plan-class", r.stderr)

        r = self.run_release("--app", "usnm_quality", "--plan-class", "docker_mt")
        self.assertEqual(r.returncode, 1)
        self.assertIn("--app and --plan-class", r.stderr)


class AppReleaseSigningKeyFile(unittest.TestCase):
    """--signing-key-file, the operator-authorized fallback to the signing dataset."""

    def script(self):
        return Path(APP_RELEASE_SCRIPT).read_text()

    def run_release(self, *args):
        return subprocess.run(
            [APP_RELEASE_SCRIPT, "--env", "prod", "--app", "usnm_ocr", "--version", "1.0",
             "--signing-host", "signing.example", *args],
            cwd=ROOT, capture_output=True, text=True)

    def test_the_key_file_replaces_the_dataset_and_key_dir(self):
        for other in (["--signing-dataset", "cold/signing"], ["--signing-key-dir", "/cold/signing/boinc"]):
            with self.subTest(other=other):
                r = self.run_release("--signing-key-file", "/dev/shm/k/code_sign_private", *other)
                self.assertEqual(r.returncode, 1)
                self.assertIn("--signing-key-file replaces --signing-key-dir and --signing-dataset", r.stderr)

    def test_the_key_file_must_be_under_dev_shm_or_run(self):
        for path in ("/tmp/code_sign_private", "relative/key", "/dev/shm/../etc/key", "/run/k/../../root/key",
                     "/cold/signing/boinc/code_sign_private"):
            with self.subTest(path=path):
                r = self.run_release("--signing-key-file", path)
                self.assertEqual(r.returncode, 1)
                self.assertIn("must be an absolute path under /dev/shm or /run", r.stderr)

    def check_command(self, path, uid):
        text = self.script()
        start = text.index("key_file_check() {")
        end = text.index("\n}\n", start) + 3
        r = subprocess.run(["bash", "-c", text[start:end] + 'key_file_check "$1" "$2"', "_", path, str(uid)],
                           capture_output=True, text=True, check=True)
        return r.stdout

    def run_check(self, path, uid=None):
        command = self.check_command(path, os.getuid() if uid is None else uid)
        return subprocess.run(["bash", "-c", command], capture_output=True, text=True)

    @unittest.skipUnless(os.path.isdir("/dev/shm") and sys.platform.startswith("linux"), "needs a Linux tmpfs")
    def test_the_signing_host_accepts_only_a_private_tmpfs_file(self):
        with tempfile.TemporaryDirectory(dir="/dev/shm") as shm:
            key = Path(shm, "code_sign_private")
            key.write_text("secret key material\n")
            key.chmod(0o600)
            ok = self.run_check(str(key))
            self.assertEqual(ok.returncode, 0, ok.stdout)
            self.assertEqual(ok.stdout, "")
            # The check never prints the key, whatever it refuses.
            self.assertNotIn("secret", self.check_command(str(key), 0))
            key.chmod(0o644)
            r = self.run_check(str(key))
            self.assertEqual((r.returncode, r.stdout.strip()), (1, "mode is not 0600"))
            key.chmod(0o600)
            r = self.run_check(str(key), uid=os.getuid() + 1)
            self.assertEqual(r.returncode, 1)
            self.assertIn("not owned by uid", r.stdout)
            link = Path(shm, "link")
            link.symlink_to(key)
            r = self.run_check(str(link))
            self.assertEqual((r.returncode, r.stdout.strip()), (1, "not a regular file, or a symlink"))
            r = self.run_check(str(Path(shm, "missing")))
            self.assertEqual(r.returncode, 1)
            empty = Path(shm, "empty")
            empty.touch(mode=0o600)
            empty.chmod(0o600)
            r = self.run_check(str(empty))
            self.assertEqual((r.returncode, r.stdout.strip()), (1, "empty"))
        # A disk-backed directory: the system temporary directory is often tmpfs, which would skip
        # this case. target/ is in the checkout and git ignores it.
        (Path(ROOT) / "target").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="signing-key-test-", dir=Path(ROOT) / "target") as disk:
            fs = subprocess.run(["stat", "-f", "-c", "%T", disk], capture_output=True, text=True).stdout.strip()
            if fs in ("tmpfs", "ramfs"):
                self.skipTest("the checkout is on tmpfs")
            key = Path(disk, "code_sign_private")
            key.write_text("k")
            key.chmod(0o600)
            r = self.run_check(str(key))
            self.assertEqual((r.returncode, r.stdout.strip()), (1, "not on tmpfs or ramfs"))

    def key_match(self, key_text, public_text, sign_empty=False):
        """KEY_MATCH with stand-ins: a "signature" is the hash of the key and the nonce, and it
        verifies when the public key file holds the same text as the private one."""
        text = self.script()
        start = text.index("KEY_MATCH='") + len("KEY_MATCH='")
        body = text[start:text.index("'", start)]
        with tempfile.TemporaryDirectory() as tmp:
            w = Path(tmp, "w")
            w.mkdir()
            Path(w, "code_sign_public").write_text(public_text)
            key = Path(tmp, "code_sign_private")
            key.write_text(key_text)
            sign = Path(tmp, "sign")
            sign.write_text("#!/bin/sh\n" + ("exit 0\n" if sign_empty else 'cat "$2" "$1" | sha256sum | cut -c1-64\n'))
            crypt = Path(tmp, "crypt")
            crypt.write_text('#!/bin/sh\n[ "$1" = -verify ] || exit 2\n'
                             '[ "$(cat "$4" "$2" | sha256sum | cut -c1-64)" = "$(cat "$3")" ]\n')
            for tool in (sign, crypt):
                tool.chmod(0o755)
            return subprocess.run(["sh", "-ec", body], env=dict(os.environ, SIGN=str(sign), CRYPT=str(crypt),
                                                                   W=str(w), KEY=str(key)),
                                  capture_output=True, text=True)

    def test_the_key_must_be_the_published_one(self):
        self.assertEqual(self.key_match("the project key", "the project key").returncode, 0)
        self.assertNotEqual(self.key_match("another key", "the project key").returncode, 0)
        # A key that signs nothing fails closed too.
        self.assertNotEqual(self.key_match("the project key", "the project key", sign_empty=True).returncode, 0)

    def test_the_fallback_signs_in_the_same_isolated_container_and_never_shows_the_key(self):
        text = self.script()
        sign = text[text.index('echo "3. signing on the signing host"'):text.index("mkdir \"$work/sigs\"")]
        self.assertIn('key_mount="-v $KEY_FILE:/key/code_sign_private:ro"', sign)
        self.assertIn('key_mount="-v $KEY_DIR:/key:ro"', sign)
        # The key check and the signing both run with --network=none and the key read-only.
        self.assertEqual(sign.count("podman run --rm --network=none $key_mount"), 2)
        self.assertLess(sign.index("$KEY_MATCH"), sign.index("sign_executable \\\"\\$f\\\""))
        self.assertIn("OPERATOR-AUTHORIZED FALLBACK", text)
        # Nothing reads the key file's contents outside the container.
        for leak in ("cat $KEY_FILE", 'cat "$KEY_FILE"', "< $KEY_FILE", "base64 $KEY_FILE"):
            self.assertNotIn(leak, text)

class AppReleasePublication(unittest.TestCase):
    def test_native_extra_archive_contains_only_requested_files(self):
        text = Path(APP_RELEASE_SCRIPT).read_text()
        command = next(line.strip().split(" | ssh_host", 1)[0]
                       for line in text.splitlines() if 'tar -C "$work" -c extra |' in line)
        with tempfile.TemporaryDirectory() as tmp:
            extra = Path(tmp, "extra")
            extra.mkdir()
            library = extra / "libggml.so"
            library.write_bytes(b"native-library")
            if os.uname().sysname == "Darwin":
                subprocess.run(["xattr", "-w", "com.usnm.release-test", "metadata", str(library)],
                               check=True, capture_output=True)
            archive = subprocess.run(["bash", "-c", command],
                                     env=dict(os.environ, work=tmp),
                                     capture_output=True, check=True)
            with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as bundle:
                self.assertEqual(sorted(name.rstrip("/") for name in bundle.getnames()),
                                 ["extra", "extra/libggml.so"])

    def test_prepare_and_publish_paths_update_only_the_appver_pin(self):
        text = Path(APP_RELEASE_SCRIPT).read_text()
        # The Azure path's: the on-prem branch (#961) has its own, earlier.
        _, marker, tail = text.rpartition('echo "   $appver_image"\n')
        self.assertTrue(marker)
        old = {"images": {"appver": "old", "worker": "unchanged"}, "assessment": True}
        image = "registry.example.azurecr.io/usnm-boinc-appver@sha256:" + "a" * 64
        for prepare, provision_rc in (("true", "0"), ("false", "0"), ("false", "9")):
            with self.subTest(prepare=prepare, provision_rc=provision_rc), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "boinc" / "scripts").mkdir(parents=True)
                (root / "build").mkdir()
                settings = root / "settings.json"
                settings.write_text(json.dumps(old))
                log = root / "provision.log"
                provision = root / "boinc/scripts/provision-boinc.sh"
                provision.write_text('#!/usr/bin/env bash\nprintf "%s\\n" "$*" > "$STUB_LOG"\nexit "$STUB_PROVISION_RC"\n')
                provision.chmod(0o755)
                env = dict(os.environ, PREPARE_ONLY=prepare, STUB_PROVISION_RC=provision_rc,
                           STUB_LOG=str(log), ENV_NAME="prod", appver_image=image,
                           BOINC_SETTINGS=str(settings), work=str(root / "build"),
                           APP="usnm_ocr", VERSION="1.2", PLATFORM="arm64-apple-darwin",
                           PLAN_CLASS="docker")
                result = subprocess.run(["bash", "-c", "set -euo pipefail\n" + tail],
                                        cwd=root, env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, int(provision_rc))
                self.assertEqual(log.exists(), prepare == "false")
                if provision_rc != "0":
                    self.assertEqual(json.loads(settings.read_text()), old)
                    self.assertNotIn("published and verified", result.stdout)
                    continue
                expected = dict(old, images=dict(old["images"], appver=image))
                self.assertEqual(json.loads(settings.read_text()), expected)
                if prepare == "true":
                    self.assertIn("not published or registered", result.stdout)
                    self.assertNotIn("release registration and public health verified", result.stdout)
                else:
                    self.assertEqual(log.read_text().strip(), f"--env prod --publish-image {image}")
                    self.assertIn("published and verified", result.stdout)


class HandoffAndBridgeQualitySteps(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        bin_dir = os.path.join(self.tmp, "bin")
        os.mkdir(bin_dir)
        self.log = os.path.join(self.tmp, "usnm-boinc.log")
        stub = os.path.join(bin_dir, "usnm-boinc")
        with open(stub, "w") as f:
            f.write(
                '#!/usr/bin/env bash\n'
                'printf "%s\\n" "$*" >> "$STUB_LOG"\n'
                'while [ $# -gt 0 ]; do\n'
                '  if [ "$1" = "--to" ]; then\n'
                '    mkdir -p "$2" && : > "$2/sample.jsonl"\n'
                '    shift 2\n'
                '  elif [ "$1" = "--summary" ]; then\n'
                '    mkdir -p "$(dirname "$2")" && : > "$2"\n'
                '    shift 2\n'
                '  else\n'
                '    shift\n'
                '  fi\n'
                'done\n'
            )
        os.chmod(stub, 0o755)
        self.env = {
            "PATH": bin_dir + os.pathsep + os.environ["PATH"],
            "TMPDIR": self.tmp,
            "STUB_LOG": self.log,
        }

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as f:
            return f.read().splitlines()

    def test_handoff_texts_export(self):
        env = {
            **self.env,
            "HANDOFF_STEP": "texts-export",
            "HANDOFF_URL": "https://usnmst.blob.core.windows.net/boinc-handoff",
            "CURATED_URL": "https://usnmst.blob.core.windows.net/curated",
            "COSMOS_ENDPOINT": "https://c.documents.azure.com:443/",
            "REFERENCE_URL": "https://usnmst.blob.core.windows.net/reference",
            "OUT_URL": "https://usnmst.blob.core.windows.net/ocr-out",
            "HANDOFF_PAGES": "sn83045462_1890-05-03_ed-1_seq-1,sn83045462_1890-05-03_ed-1_seq-2",
            "HANDOFF_SAMPLE": "sample.jsonl",
        }
        r = subprocess.run([HANDOFF_JOB_SCRIPT], cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 3)
        self.assertIn("handoff get --from-url https://usnmst.blob.core.windows.net/boinc-handoff --prefix quality-samples", calls[0])
        self.assertIn("quality texts-export --curated-url https://usnmst.blob.core.windows.net/curated", calls[1])
        self.assertIn("--doc-id sn83045462_1890-05-03_ed-1_seq-1 --doc-id sn83045462_1890-05-03_ed-1_seq-2", calls[1])
        self.assertIn("sample.jsonl", calls[1])
        self.assertIn("handoff put", calls[2])
        self.assertIn("--prefix texts", calls[2])

    def test_texts_export_onprem_reads_american_stories_locally(self):
        # #1116: the on-prem runner gives the step the host's copy of curated.
        root = os.path.join(self.tmp, "curated-copy")
        os.makedirs(os.path.join(root, "american-stories", "pages"))
        settings = os.path.join(self.tmp, "texts.env")
        with open(settings, "w") as f:
            f.write("HANDOFF_URL=https://usnmst.blob.core.windows.net/boinc-handoff\n"
                    "CURATED_URL=https://usnmst.blob.core.windows.net/curated\n"
                    "COSMOS_ENDPOINT=https://c.documents.azure.com:443/\n"
                    "REFERENCE_URL=https://usnmst.blob.core.windows.net/reference\n"
                    "OUT_URL=https://usnmst.blob.core.windows.net/ocr-out\n")
        runner = os.path.join(ROOT, "boinc", "scripts", "texts-export-onprem.sh")
        stub = os.path.join(self.tmp, "bin", "usnm-boinc")
        env = {**self.env}
        r = subprocess.run([runner, "--settings", settings, "--usnm-boinc", stub, "--american-stories-root", root,
                            "--doc-id", "sn83045462_1890-05-03_ed-1_seq-1"],
                           cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        (export,) = [c for c in self.calls() if c.startswith("quality texts-export")]
        self.assertIn(f"--american-stories-url {root}", export)
        self.assertIn("--curated-url https://usnmst.blob.core.windows.net/curated", export)
        # A settings file may set only the step's settings.
        with open(settings, "a") as f:
            f.write("PATH=/tmp/evil\n")
        r = subprocess.run([runner, "--settings", settings, "--usnm-boinc", stub, "--american-stories-root", root,
                            "--doc-id", "sn83045462_1890-05-03_ed-1_seq-1"],
                           cwd=ROOT, env=env, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("takes only", r.stderr)

    def handoff(self, step, **extra):
        env = {
            **self.env,
            "HANDOFF_STEP": step,
            "HANDOFF_URL": "https://usnmst.blob.core.windows.net/boinc-handoff",
            "CURATED_URL": "https://usnmst.blob.core.windows.net/curated",
            "COSMOS_ENDPOINT": "https://c.documents.azure.com:443/",
            "REFERENCE_URL": "https://usnmst.blob.core.windows.net/reference",
            "OUT_URL": "https://usnmst.blob.core.windows.net/ocr-out",
            **extra,
        }
        return subprocess.run([HANDOFF_JOB_SCRIPT], cwd=ROOT, env=env, capture_output=True, text=True)

    def stub(self, body):
        """Replace the usnm-boinc stub: log every call, then run `body` (bash)."""
        path = os.path.join(self.tmp, "bin", "usnm-boinc")
        with open(path, "w") as f:
            f.write('#!/usr/bin/env bash\nprintf "%s\\n" "$*" >> "$STUB_LOG"\n' + body + "\nexit 0\n")
        os.chmod(path, 0o755)

    # Creates what `handoff get` and `get-file` would have copied down.
    COPY_STUB = (
        'to=""; for ((i = 1; i <= $#; i++)); do [ "${!i}" = --to ] && j=$((i + 1)) && to=${!j}; done\n'
        'case "$1 $2" in\n'
        '  "handoff get-file") mkdir -p "$(dirname "$to")" && : > "$to" ;;\n'
        '  "handoff get") mkdir -p "$to/pages-v1" && : > "$to/pages-v1/manifest.parquet" ;;\n'
        'esac'
    )

    def test_handoff_claim_takes_pages_and_writes_claims_before_the_summary(self):
        r = self.handoff(
            "claim",
            QUEUE_URL="https://usnmst.queue.core.windows.net",
            HANDOFF_MANIFEST="pages-v1/manifest.parquet",
            CLAIM_NONCE="abcdefgh12",
            CLAIM_MAX="7",
            CLAIM_QUEUES="ocr-bulk,ocr-priority",
            CLAIM_LANGUAGES="eng,fra",
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 3, calls)
        self.assertTrue(calls[0].startswith("claim pull --queue-url https://usnmst.queue.core.windows.net "))
        self.assertIn("--manifest-version pages-v1", calls[0])
        self.assertIn("--max 7 --lease-hours 96", calls[0])
        # The controller's held-pages list is read from the hand-off container.
        self.assertIn(" --handoff-url ", calls[0])
        self.assertIn("--nonce abcdefgh12 --queue ocr-bulk --queue ocr-priority "
                      "--language eng --language fra", calls[0])
        # The pop receipts exist only in the claim files: they go up first.
        self.assertIn("handoff put", calls[1])
        self.assertIn("--prefix claims", calls[1])
        self.assertIn("--prefix scheduler", calls[2])

    def test_handoff_claim_passes_postgres_location_to_validating_rust_client(self):
        url = ("postgres://queue.example/usnm_queue?user=boinc_claim"
               "&sslcert=/etc/usnm/queue/client.crt&sslkey=/etc/usnm/queue/client.key"
               "&sslrootcert=/etc/usnm/queue/ca.pem")
        for location in (url, url.replace("postgres://", "postgresql://")):
            with self.subTest(location=location):
                r = self.handoff("claim", QUEUE_URL=location,
                                 HANDOFF_MANIFEST="pages-v1/manifest.parquet",
                                 CLAIM_NONCE="abcdefgh12")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertTrue(any(call.startswith("claim pull --queue-url " + location + " ")
                                    for call in self.calls()))

    def test_handoff_claim_refuses_bad_settings(self):
        base = dict(QUEUE_URL="https://usnmst.queue.core.windows.net",
                    HANDOFF_MANIFEST="pages-v1/manifest.parquet", CLAIM_NONCE="abcdefgh12")
        for bad in (dict(QUEUE_URL="http://x"), dict(CLAIM_MAX="501"), dict(CLAIM_MAX="0"),
                    dict(CLAIM_QUEUES="ocr-deadletter"), dict(CLAIM_NONCE="short"),
                    dict(CLAIM_LEASE_HOURS="169"), dict(HANDOFF_MANIFEST="../manifest.parquet"),
                    dict(CLAIM_LANGUAGES="en"), dict(CLAIM_LANGUAGES="eng,ENG"),
                    dict(CLAIM_LANGUAGES="eng;x")):
            r = self.handoff("claim", **{**base, **bad})
            self.assertNotEqual(r.returncode, 0, bad)
        self.assertEqual(self.calls(), [])
        r = self.handoff("claim", HANDOFF_MANIFEST=base["HANDOFF_MANIFEST"], CLAIM_NONCE="abcdefgh12")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("QUEUE_URL is not set", r.stderr)

    def test_handoff_claim_still_uploads_claims_when_the_pull_fails(self):
        # The pull fails after taking messages: their claim files still go up, because the
        # messages are hidden now and their pop receipts exist nowhere else.
        self.stub('[ "$1 $2" = "claim pull" ] && exit 3')
        r = self.handoff(
            "claim",
            QUEUE_URL="https://usnmst.queue.core.windows.net",
            HANDOFF_MANIFEST="pages-v1/manifest.parquet",
            CLAIM_NONCE="abcdefgh12",
        )
        self.assertEqual(r.returncode, 3, r.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 2, calls)
        self.assertIn("--prefix claims", calls[1])

    RENEW_STUB = (
        'if [ "$1 $2" = "claim renew" ]; then\n'
        '  for ((i = 1; i <= $#; i++)); do [ "${!i}" = --summary ] && j=$((i + 1)) && echo "{}" > "${!j}"; done\n'
        '  [ -z "${RENEW_FAIL:-}" ] || exit 5\n'
        'fi'
    )

    def test_handoff_renew_extends_the_named_claims_and_puts_the_summary_back(self):
        # #2146: the plan's held claims, then the summary under the plan's own reports.
        self.stub(self.RENEW_STUB)
        sha = "a" * 64
        r = self.handoff("renew", QUEUE_URL="https://usnmst.queue.core.windows.net", RENEW_NONCE="abcdefgh12",
                         CLAIM_LEASE_HOURS="36", BATCH_SCOPE="queue-feed-13",
                         HANDOFF_RENEW=f"sn1_1900-01-01_ed-1_seq-1:{sha}:2026-11-25T01:02:03.456789Z,"
                                       f"sn1_1900-01-01_ed-1_seq-2:{sha}")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 2, calls)
        self.assertTrue(calls[0].startswith("claim renew --handoff-url https://usnmst.blob.core.windows.net/"
                                            "boinc-handoff --queue-url https://usnmst.queue.core.windows.net "
                                            "--lease-hours 36 "), calls[0])
        self.assertIn("--nonce abcdefgh12 "
                      f"--claim sn1_1900-01-01_ed-1_seq-1:{sha}:2026-11-25T01:02:03.456789Z "
                      f"--claim sn1_1900-01-01_ed-1_seq-2:{sha}", calls[0])
        self.assertIn("handoff put", calls[1])
        self.assertIn("--prefix scheduler/plans/queue-feed-13", calls[1])
        # Unscoped, and after a failure: the summary still goes back, to scheduler/.
        os.remove(self.log)
        r = self.handoff("renew", QUEUE_URL="https://usnmst.queue.core.windows.net", RENEW_NONCE="abcdefgh12",
                         CLAIM_LEASE_HOURS="36", HANDOFF_RENEW=f"sn1_1900-01-01_ed-1_seq-1:{sha}", RENEW_FAIL="1")
        self.assertEqual(r.returncode, 5, r.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 2, calls)
        self.assertTrue(calls[1].endswith("--prefix scheduler"), calls[1])

    def test_handoff_renew_refuses_bad_settings(self):
        sha = "a" * 64
        base = dict(QUEUE_URL="https://usnmst.queue.core.windows.net", RENEW_NONCE="abcdefgh12",
                    CLAIM_LEASE_HOURS="36", HANDOFF_RENEW=f"sn1_1900-01-01_ed-1_seq-1:{sha}")
        for bad in (dict(QUEUE_URL=""), dict(RENEW_NONCE="short"), dict(CLAIM_LEASE_HOURS="0"),
                    dict(CLAIM_LEASE_HOURS="169"), dict(CLAIM_LEASE_HOURS=""), dict(HANDOFF_RENEW=""),
                    dict(HANDOFF_RENEW="sn1_1900-01-01_ed-1_seq-1"),
                    dict(HANDOFF_RENEW=f"sn1_1900-01-01_ed-1_seq-1:{'A' * 64}"),
                    dict(HANDOFF_RENEW=f"../x:{sha}"),
                    dict(HANDOFF_RENEW=f"sn1_1900-01-01_ed-1_seq-1:{sha}:$(id)"),
                    dict(HANDOFF_RENEW=",".join([f"sn1_1900-01-01_ed-1_seq-1:{sha}"] * 501)),
                    dict(BATCH_SCOPE="Bad_Scope")):
            r = self.handoff("renew", **{**base, **bad})
            self.assertNotEqual(r.returncode, 0, bad)
        self.assertEqual(self.calls(), [])

    RETIRE_STUB = (
        'if [ "$1 $2" = "claim retire-settled" ]; then\n'
        '  for ((i = 1; i <= $#; i++)); do [ "${!i}" = --summary ] && j=$((i + 1)) && echo "{}" > "${!j}"; done\n'
        'fi'
    )

    def test_handoff_retire_settled_is_a_dry_run_unless_confirmed(self):
        # Stale-claim design (13 Dec 2026): the summary goes under the plan's own reports.
        self.stub(self.RETIRE_STUB)
        sha, job = "a" * 64, "b" * 64
        claims = f"sn1_1900-01-01_ed-1_seq-1:{sha}:{job}"
        r = self.handoff("retire-settled", RETIRE_NONCE="abcdefgh12", BATCH_SCOPE="queue-feed-13",
                         HANDOFF_RETIRE=claims)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 2, calls)
        self.assertTrue(calls[0].startswith("claim retire-settled "), calls[0])
        self.assertIn(f"--claim {claims}", calls[0])
        self.assertNotIn("--confirm", calls[0])
        self.assertIn("--prefix scheduler/plans/queue-feed-13", calls[1])
        os.remove(self.log)
        r = self.handoff("retire-settled", RETIRE_NONCE="abcdefgh12", RETIRE_CONFIRM="1", HANDOFF_RETIRE=claims)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertIn("--confirm", calls[0])
        self.assertTrue(calls[1].endswith("--prefix scheduler"), calls[1])

    def test_handoff_retire_settled_settles_rereads_only_when_confirmed_with_a_queue(self):
        # A re-read of a retired claim's page: its sha256 and claimed_at go to the step, which
        # checks them, records already_imported and deletes the message.
        self.stub(self.RETIRE_STUB)
        sha, job, newer = "a" * 64, "b" * 64, "c" * 64
        claims = f"sn1_1900-01-01_ed-1_seq-1:{sha}:{job}"
        reread = f"sn1_1900-01-01_ed-1_seq-1:{newer}:2026-12-13T10:00:00.123456Z:{job}"
        queue = "https://x.queue.core.windows.net"
        r = self.handoff("retire-settled", RETIRE_NONCE="abcdefgh12", RETIRE_CONFIRM="1", HANDOFF_RETIRE=claims,
                         HANDOFF_REREAD=reread, QUEUE_URL=queue)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertIn(f"--reread {reread}", calls[0])
        self.assertIn(f"--queue-url {queue}", calls[0])
        os.remove(self.log)
        base = dict(RETIRE_NONCE="abcdefgh12", RETIRE_CONFIRM="1", HANDOFF_RETIRE=claims,
                    HANDOFF_REREAD=reread, QUEUE_URL=queue)
        for bad in (dict(RETIRE_CONFIRM=""), dict(QUEUE_URL=""),
                    dict(HANDOFF_REREAD=f"sn1_1900-01-01_ed-1_seq-1:{newer}:{job}"),
                    dict(HANDOFF_REREAD=f"sn1_1900-01-01_ed-1_seq-1:{newer}:2026-12-13 10:00:00Z:{job}"),
                    dict(HANDOFF_REREAD=",".join([reread] * 101))):
            r = self.handoff("retire-settled", **{**base, **bad})
            self.assertNotEqual(r.returncode, 0, bad)
        self.assertEqual(self.calls(), [])

    def test_handoff_retire_settled_settles_settled_claims_only_when_confirmed_with_a_queue(self):
        # A claim settled for good by a journal of its page (an archived run, or another plan's
        # published one): no HANDOFF_RETIRE needed; the step checks the ledger and deletes it.
        self.stub(self.RETIRE_STUB)
        sha, job = "a" * 64, "b" * 64
        entry = f"sn1_1900-01-01_ed-1_seq-1:{sha}:2026-12-13T10:00:00.123456Z:{job}"
        queue = "https://x.queue.core.windows.net"
        base = dict(RETIRE_NONCE="abcdefgh12", RETIRE_CONFIRM="1", HANDOFF_SETTLED=entry, QUEUE_URL=queue)
        r = self.handoff("retire-settled", **base)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertIn(f"--settled {entry}", calls[0])
        self.assertIn(f"--queue-url {queue}", calls[0])
        self.assertNotIn("--claim ", calls[0])
        os.remove(self.log)
        for bad in (dict(RETIRE_CONFIRM=""), dict(QUEUE_URL=""), dict(HANDOFF_SETTLED=""),
                    dict(HANDOFF_SETTLED=f"sn1_1900-01-01_ed-1_seq-1:{sha}:{job}"),
                    dict(HANDOFF_SETTLED=f"../x:{sha}:2026-12-13T10:00:00Z:{job}"),
                    dict(HANDOFF_SETTLED=",".join([entry] * 101))):
            r = self.handoff("retire-settled", **{**base, **bad})
            self.assertNotEqual(r.returncode, 0, bad)
        self.assertEqual(self.calls(), [])

    def test_handoff_retire_settled_refuses_bad_settings(self):
        sha, job = "a" * 64, "b" * 64
        base = dict(RETIRE_NONCE="abcdefgh12", HANDOFF_RETIRE=f"sn1_1900-01-01_ed-1_seq-1:{sha}:{job}")
        for bad in (dict(RETIRE_NONCE="short"), dict(HANDOFF_RETIRE=""),
                    dict(HANDOFF_RETIRE=f"sn1_1900-01-01_ed-1_seq-1:{sha}"),
                    dict(HANDOFF_RETIRE=f"../x:{sha}:{job}"), dict(RETIRE_CONFIRM="yes"),
                    dict(HANDOFF_RETIRE=",".join([f"sn1_1900-01-01_ed-1_seq-1:{sha}:{job}"] * 101)),
                    dict(BATCH_SCOPE="Bad_Scope")):
            r = self.handoff("retire-settled", **{**base, **bad})
            self.assertNotEqual(r.returncode, 0, bad)
        self.assertEqual(self.calls(), [])

    def test_handoff_collect_deletes_the_queue_message_after_the_journal_is_written_back(self):
        job = "a" * 64
        self.stub(
            self.COPY_STUB + "\n"
            'if [ "$1 $2" = "handoff get-spool" ]; then\n'
            '  for ((i = 1; i <= $#; i++)); do [ "${!i}" = --trust-out ] && j=$((i + 1)) && : > "${!j}"; done\n'
            "  echo 17\n"
            "fi"
        )
        r = self.handoff("collect", JOB_ID=job, QUEUE_URL="https://usnmst.queue.core.windows.net")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        (collect,) = [i for i, c in enumerate(calls) if c.startswith("collect ")]
        (finish,) = [i for i, c in enumerate(calls) if c.startswith("claim finish")]
        puts = [i for i, c in enumerate(calls) if c.startswith("handoff put")]
        self.assertTrue(puts and max(puts) < finish and collect < min(puts), calls)
        self.assertIn(f"--job {job}", calls[finish])
        self.assertIn("--queue-url https://usnmst.queue.core.windows.net", calls[finish])
        # A line job's sidecars (#1621) come down before collect merges its result.
        (sidecars,) = [i for i, c in enumerate(calls) if c.startswith("handoff get-line-read ")]
        self.assertIn(f"--job {job}", calls[sidecars])
        self.assertLess(sidecars, collect)

    def test_handoff_collect_without_a_queue_url_or_after_a_failure_deletes_nothing(self):
        job = "a" * 64
        body = (
            self.COPY_STUB + "\n"
            'if [ "$1 $2" = "handoff get-spool" ]; then\n'
            '  for ((i = 1; i <= $#; i++)); do [ "${!i}" = --trust-out ] && j=$((i + 1)) && : > "${!j}"; done\n'
            "  echo 17\n"
            "fi\n"
        )
        self.stub(body)
        r = self.handoff("collect", JOB_ID=job)  # a job deployed before the queue steps
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith("claim finish")])
        os.remove(self.log)
        self.stub(body + '[ "$1" = collect ] && exit 4')
        r = self.handoff("collect", JOB_ID=job, QUEUE_URL="https://usnmst.queue.core.windows.net")
        self.assertEqual(r.returncode, 4)
        self.assertFalse([c for c in self.calls() if c.startswith("claim finish")])

    def test_handoff_collect_of_a_requeued_page_changes_nothing(self):
        # #1059: the page failed in its OCR bundle and goes to BOINC again alone.
        job = "a" * 64
        self.stub(self.COPY_STUB + "\n" + '[ "$1 $2" = "handoff get-spool" ] && echo requeued')
        r = self.handoff("collect", JOB_ID=job, QUEUE_URL="https://usnmst.queue.core.windows.net")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("requeued from its bundle", r.stderr)
        self.assertFalse([c for c in self.calls()
                          if c.startswith(("collect ", "claim finish", "handoff put "))])

    def test_handoff_collect_of_a_held_scope_needs_no_host_and_keeps_the_result_before_the_journal(self):
        # #835: a held scope's result is kept whatever the host, so an unknown host id doesn't
        # stop it; the journal, marked held and so settled, goes up only after what it kept.
        job = "a" * 64
        body = (
            self.COPY_STUB + "\n"
            'if [ "$1 $2" = "handoff get-spool" ]; then\n'
            '  for ((i = 1; i <= $#; i++)); do [ "${!i}" = --trust-out ] && j=$((i + 1)) && : > "${!j}"; done\n'
            "  echo unknown\n"
            "fi\n"
            'if [ "$1" = collect ]; then\n'
            '  for ((i = 1; i <= $#; i++)); do [ "${!i}" = --root ] && j=$((i + 1)) && r=${!j}; done\n'
            f'  mkdir -p "$r/quarantine/{job}"\n'
            "fi\n"
        )
        self.stub(body)
        r = self.handoff("collect", JOB_ID=job, QUEUE_URL="https://usnmst.queue.core.windows.net")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        (collect,) = [c for c in calls if c.startswith("collect ")]
        self.assertIn("--trust ", collect)
        self.assertNotIn("--host-id", collect)
        puts = [c.split("--prefix ")[1].split()[0] for c in calls if c.startswith("handoff put")]
        self.assertEqual(puts, [f"dispatch/quarantine/{job}", f"dispatch/jobs/{job}"])
        self.assertTrue(calls[-1].startswith("claim finish"), calls)
        # Any other scope is refused with no host id, as before, and says how to give one.
        os.remove(self.log)
        self.stub(body + '[ "$1" = collect ] && exit 1')
        r = self.handoff("collect", JOB_ID=job, QUEUE_URL="https://usnmst.queue.core.windows.net")
        self.assertEqual(r.returncode, 1)
        self.assertIn("pass HOST_ID", r.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith("claim finish")])

    def test_handoff_release(self):
        r = self.handoff(
            "release",
            QUEUE_URL="https://usnmst.queue.core.windows.net",
            HANDOFF_DOCS="sn83045462_1890-05-03_ed-1_seq-1,sn83045462_1890-05-03_ed-1_seq-2",
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        (call,) = self.calls()
        self.assertIn("claim release --handoff-url https://usnmst.blob.core.windows.net/boinc-handoff", call)
        self.assertIn("--doc-id sn83045462_1890-05-03_ed-1_seq-1 --doc-id sn83045462_1890-05-03_ed-1_seq-2", call)
        r = self.handoff("release", QUEUE_URL="https://usnmst.queue.core.windows.net", HANDOFF_DOCS="a b")
        self.assertNotEqual(r.returncode, 0)

    def test_handoff_release_of_named_claims(self):
        # #2667: a page named with its claim isn't released from another plan's.
        queue = "https://usnmst.queue.core.windows.net"
        first = "sn83045462_1890-05-03_ed-1_seq-1:" + "d" * 64
        second = "sn83045462_1890-05-03_ed-1_seq-2:" + "e" * 64 + ":2026-12-25T01:02:03.456789Z"
        r = self.handoff("release", QUEUE_URL=queue, HANDOFF_DOCS=f"{first},{second},a_b")
        self.assertEqual(r.returncode, 0, r.stderr)
        (call,) = self.calls()
        self.assertIn(f"--claim {first} --claim {second} --doc-id a_b", call)
        for bad in ("a:" + "D" * 64, "a:" + "d" * 63, "a:" + "d" * 64 + ":yesterday", "a:", "a,,b", "",
                    "a\n:" + "d" * 64, "a:" + "d" * 64 + "\nb",
                    ",".join(["a:" + "d" * 64] * 101)):
            self.assertNotEqual(self.handoff("release", QUEUE_URL=queue, HANDOFF_DOCS=bad).returncode, 0, bad)
        self.assertEqual(len(self.calls()), 1)

    def test_handoff_dead_letter(self):
        r = self.handoff("dead-letter", QUEUE_URL="https://usnmst.queue.core.windows.net",
                         JOB_IDS="a" * 64 + "," + "b" * 64)
        self.assertEqual(r.returncode, 0, r.stderr)
        (call,) = self.calls()
        self.assertIn("claim dead-letter --handoff-url https://usnmst.blob.core.windows.net/boinc-handoff", call)
        self.assertIn("--job " + "a" * 64 + " --job " + "b" * 64, call)
        self.assertNotEqual(self.handoff("dead-letter", JOB_IDS="a_b").returncode, 0)

    def test_handoff_dead_letter_of_pages_whose_jp2_loc_holds_cut_short(self):
        # #1457: claimed pages never exported, so named by doc id, not by job.
        queue = "https://usnmst.queue.core.windows.net"
        # Each with the sha256 of the message claimed, so a newer claim isn't taken.
        first, second = "sn83045462_1890-05-03_ed-1_seq-1:" + "d" * 64, "sn83045462_1890-05-03_ed-1_seq-2:" + "e" * 64
        r = self.handoff("dead-letter", QUEUE_URL=queue, SOURCE_TRUNCATED_DOCS=f"{first},{second}")
        self.assertEqual(r.returncode, 0, r.stderr)
        (call,) = self.calls()
        self.assertIn("claim dead-letter --handoff-url https://usnmst.blob.core.windows.net/boinc-handoff", call)
        self.assertIn(f"--source-truncated {first} --source-truncated {second}", call)
        self.assertNotIn("--job ", call)
        one = "a:" + "d" * 64
        for bad in (dict(SOURCE_TRUNCATED_DOCS="a"), dict(SOURCE_TRUNCATED_DOCS="a:" + "D" * 64),
                    dict(SOURCE_TRUNCATED_DOCS="a:" + "d" * 63), dict(SOURCE_TRUNCATED_DOCS=f"{one} {one}"),
                    dict(SOURCE_TRUNCATED_DOCS=",".join([one] * 101)),
                    dict(SOURCE_TRUNCATED_DOCS=one, JOB_IDS="b" * 64),
                    dict(SOURCE_TRUNCATED_DOCS=one, SUPERSEDES_FAILED_JOB="b" * 64),
                    dict(SOURCE_TRUNCATED_DOCS=one, CONFIRM_MESSAGE_SHA256="c" * 64)):
            with self.subTest(bad=bad):
                self.assertNotEqual(self.handoff("dead-letter", QUEUE_URL=queue, **bad).returncode, 0)

    def test_handoff_dead_letter_superseding_is_a_dry_run_unless_confirmed(self):
        # #1417: an operator settles a page claimed again after its job was dead-lettered.
        queue = "https://usnmst.queue.core.windows.net"
        r = self.handoff("dead-letter", QUEUE_URL=queue, SUPERSEDES_FAILED_JOB="a" * 64)
        self.assertEqual(r.returncode, 0, r.stderr)
        (call,) = self.calls()
        self.assertIn("--supersedes-failed-job " + "a" * 64, call)
        self.assertIn("--curated-url ", call)
        self.assertNotIn("--confirm-message-sha256", call)
        self.assertNotIn("--job ", call)
        r = self.handoff("dead-letter", QUEUE_URL=queue, SUPERSEDES_FAILED_JOB="a" * 64,
                         CONFIRM_MESSAGE_SHA256="c" * 64)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("--confirm-message-sha256 " + "c" * 64, self.calls()[-1])
        for bad in (dict(SUPERSEDES_FAILED_JOB="a" * 63),
                    dict(SUPERSEDES_FAILED_JOB="a" * 64, JOB_IDS="b" * 64),
                    dict(SUPERSEDES_FAILED_JOB="a" * 64, CONFIRM_MESSAGE_SHA256="C" * 64),
                    dict(JOB_IDS="b" * 64, CONFIRM_MESSAGE_SHA256="c" * 64)):
            with self.subTest(bad=bad):
                self.assertNotEqual(self.handoff("dead-letter", QUEUE_URL=queue, **bad).returncode, 0)

    def test_handoff_exact_identity_retry_gives_one_process_the_list(self):
        # #2600: one controller-retry for all ids, which share its ledger; the dry run is
        # forwarded, its lines are the step's, and a refusal it reports fails the step.
        a, b, c = "a" * 64, "b" * 64, "c" * 64
        self.stub(f'echo "checked {a}"\ncase "$*" in *"{b}"*) echo "1 of 3 refused" >&2; exit 1;; esac')
        base = {"RETRY_REASON": "exact-identity", "RETRY_IMAGE": "sha256:" + "e" * 64,
                "RETRY_APP_VERSION": "106", "RETRY_REVIEWED": "reviewed"}
        r = self.handoff("retry", **base, RETRY_JOBS=f"{a},{c}", RETRY_DRY_RUN="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertEqual(len(calls), 1, calls)
        self.assertTrue(calls[0].startswith("controller-retry "), calls)
        self.assertIn(f"--jobs {a},{c} ", calls[0])
        self.assertIn("--reason exact-identity", calls[0])
        self.assertTrue(calls[0].endswith("--dry-run"), calls)
        self.assertNotIn("--nonce", calls[0])
        self.assertEqual(r.stdout.splitlines(), [f"checked {a}"])
        os.remove(self.log)
        r = self.handoff("retry", **base, RETRY_JOBS=f"{a},{b},{c}")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(len(self.calls()), 1)
        self.assertNotIn("--dry-run", "".join(self.calls()))
        self.assertIn("1 of 3 refused", r.stderr)
        # It takes only its own settings, and the other reasons don't take its list.
        for extra in ({"RETRY_JOB": a}, {"RETRY_NONCE": "f" * 32}, {"RETRY_TIMEOUT_SECS": "600"},
                      {"RETRY_TARGET_HOSTS": "9"}, {"RETRY_JOBS": "x"}, {"RETRY_JOBS": ""}):
            with self.subTest(extra=extra):
                if os.path.exists(self.log):
                    os.remove(self.log)
                r = self.handoff("retry", **{**base, "RETRY_JOBS": a, **extra})
                self.assertNotEqual(r.returncode, 0)
                self.assertFalse(os.path.exists(self.log) and self.calls())

    def test_handoff_slow_class_retry_gives_one_process_the_list(self):
        # A list for the reasons the database proves: one process, one nonce and the same
        # deadline and hosts for every job.
        a, b, nonce = "a" * 64, "b" * 64, "f" * 32
        self.stub(f'echo "retried {a} {b}"\ncase "$*" in *"{b}"*) echo "1 of 2 refused" >&2; exit 1;; esac')
        base = {"RETRY_REASON": "slow-class", "RETRY_IMAGE": "sha256:" + "e" * 64,
                "RETRY_APP_VERSION": "115", "RETRY_REVIEWED": "reviewed", "RETRY_NONCE": nonce,
                "RETRY_TIMEOUT_SECS": "3600"}
        r = self.handoff("retry", **base, RETRY_JOBS=a, RETRY_TARGET_HOSTS="1,9")
        self.assertEqual(r.returncode, 0, r.stderr)
        (call,) = self.calls()
        self.assertTrue(call.startswith("controller-retry "), call)
        for want in (f"--jobs {a} ", "--reason slow-class", f"--nonce {nonce}", "--timeout-secs 3600",
                     "--target-host 1 --target-host 9"):
            self.assertIn(want, call)
        self.assertNotIn("--job ", call)
        self.assertNotIn("--dry-run", call)
        self.assertEqual(r.stdout.splitlines(), [f"retried {a} {b}"])
        os.remove(self.log)
        # A refusal the process reports fails the step.
        r = self.handoff("retry", **base, RETRY_JOBS=f"{a},{b}")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(len(self.calls()), 1)
        # One job alone still goes as --job.
        os.remove(self.log)
        self.handoff("retry", **base, RETRY_JOB=a)
        self.assertIn(f"--job {a} ", self.calls()[0])
        for extra in ({"RETRY_JOB": a}, {"RETRY_JOBS": "x"}, {"RETRY_JOBS": ",".join([a] * 101)},
                      {"RETRY_JOBS": ""}, {"RETRY_NONCE": ""}):
            with self.subTest(extra=extra):
                if os.path.exists(self.log):
                    os.remove(self.log)
                r = self.handoff("retry", **{**base, "RETRY_JOBS": a, **extra})
                self.assertNotEqual(r.returncode, 0)
                self.assertFalse(os.path.exists(self.log) and self.calls())

    def test_handoff_deadline_retry_is_a_dry_run_unless_confirmed(self):
        # #1417: an operator retries a dead-lettered job's page with another page deadline.
        r = self.handoff("deadline-retry", SUPERSEDES_FAILED_JOB="a" * 64, TIMEOUT_SECS="3600")
        self.assertEqual(r.returncode, 0, r.stderr)
        (call,) = self.calls()
        self.assertTrue(call.startswith(
            "claim deadline-retry --handoff-url https://usnmst.blob.core.windows.net/boinc-handoff "
            "--curated-url https://usnmst.blob.core.windows.net/curated "), call)
        self.assertIn("--supersedes-failed-job " + "a" * 64 + " --timeout-secs 3600", call)
        self.assertNotIn("--confirm-message-sha256", call)
        r = self.handoff("deadline-retry", SUPERSEDES_FAILED_JOB="a" * 64, TIMEOUT_SECS="1",
                         CONFIRM_MESSAGE_SHA256="c" * 64)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.calls()[-1].endswith("--timeout-secs 1 --confirm-message-sha256 " + "c" * 64))
        for bad in (dict(SUPERSEDES_FAILED_JOB="a" * 64), dict(TIMEOUT_SECS="3600"),
                    dict(SUPERSEDES_FAILED_JOB="a" * 63, TIMEOUT_SECS="3600"),
                    *(dict(SUPERSEDES_FAILED_JOB="a" * 64, TIMEOUT_SECS=t)
                      for t in ("0", "3601", "0600", "36000", "1e3", "600 ")),
                    dict(SUPERSEDES_FAILED_JOB="a" * 64, TIMEOUT_SECS="3600", CONFIRM_MESSAGE_SHA256="C" * 64)):
            with self.subTest(bad=bad):
                calls = len(self.calls())
                self.assertNotEqual(self.handoff("deadline-retry", **bad).returncode, 0)
                self.assertEqual(len(self.calls()), calls)

    def test_handoff_export_brings_down_each_deadline_retry_before_it_runs(self):
        # #1417: the dead-lettered job's journal and the operator's record, for export to check.
        self.stub(self.COPY_STUB)
        failed = "c" * 64
        common = dict(HANDOFF_MANIFEST="pages-v1/manifest.parquet", HANDOFF_PAGES="sn83045462/1890-05-03/ed-1/seq-1",
                      HANDOFF_BATCH="dlc_abc", HANDOFF_SCANS="keep/dlc_abc/sn83045462/1890-05-03/1/1.jp2",
                      HANDOFF_PLAN="queue-feed", ENGINE_IMAGE="sha256:" + "a" * 64, HANDOFF_CLAIMS="1")
        for jobs in (failed, None):
            with self.subTest(jobs=jobs):
                if os.path.exists(self.log):
                    os.remove(self.log)
                extra = {"HANDOFF_JOBS": jobs} if jobs else {}
                r = self.handoff("export", **common, **extra, HANDOFF_DEADLINE_RETRIES=failed)
                self.assertEqual(r.returncode, 0, r.stderr)
                calls = self.calls()
                # Once, with HANDOFF_JOBS or for the retry.
                self.assertEqual(len([c for c in calls if f"--path dispatch/jobs/{failed}/record.json" in c]), 1)
                # The fake logs its arguments joined by spaces: the prefix has none of its own.
                (record,) = [c for c in calls if f"--prefix dispatch/jobs/{failed}/deadline-retry --to " in c]
                self.assertTrue(record.startswith("handoff get "), record)
                (export,) = [c for c in calls if c.startswith("export ")]
                self.assertIn("--claims ", export)
                self.assertTrue(export.endswith(" --deadline-retry " + failed), export)
                self.assertLess(calls.index(record), calls.index(export))
        os.remove(self.log)
        for bad, message in ((dict(HANDOFF_CLAIMS=""), "goes with HANDOFF_CLAIMS=1"),
                             (dict(HANDOFF_DEADLINE_RETRIES="C" * 64), "comma-separated job ids"),
                             (dict(HANDOFF_DEADLINE_RETRIES=failed + ","), "comma-separated job ids"),
                             (dict(HANDOFF_DEADLINE_RETRIES=",".join([failed] * 501)), "comma-separated job ids")):
            with self.subTest(bad=bad):
                r = self.handoff("export", **{**common, "HANDOFF_DEADLINE_RETRIES": failed, **bad})
                self.assertNotEqual(r.returncode, 0)
                self.assertIn(message, r.stderr)
                self.assertFalse([c for c in self.calls() if c.startswith("export ")])

    def test_handoff_export_with_claims_downloads_each_claim_first(self):
        self.stub(self.COPY_STUB)
        r = self.handoff(
            "export",
            HANDOFF_MANIFEST="pages-v1/manifest.parquet",
            HANDOFF_PAGES="sn83045462/1890-05-03/ed-1/seq-1,sn83045462/1890-05-03/ed-1/seq-2",
            HANDOFF_BATCH="dlc_abc",
            HANDOFF_PLAN="queue-feed",
            ENGINE_IMAGE="sha256:" + "a" * 64,
            HANDOFF_CLAIMS="1",
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        # The claims are read side by side, so in either order.
        claim_gets = sorted((c for c in calls if "--path claims/" in c), key=lambda c: c.split("--path ")[1])
        self.assertEqual(len(claim_gets), 2, calls)
        self.assertIn("--path claims/sn83045462_1890-05-03_ed-1_seq-1.json", claim_gets[0])
        self.assertIn("--path claims/sn83045462_1890-05-03_ed-1_seq-2.json", claim_gets[1])
        export = [c for c in calls if c.startswith("export ")]
        self.assertEqual(len(export), 1)
        self.assertIn("--claims ", export[0])
        self.assertLess(max(map(calls.index, claim_gets)), calls.index(export[0]))
        self.assertNotIn("--deadline-retry", export[0])
        self.assertFalse([c for c in calls if "/deadline-retry" in c])

    def test_handoff_export_without_claims_is_unchanged(self):
        self.stub(self.COPY_STUB)
        r = self.handoff(
            "export",
            HANDOFF_MANIFEST="pages-v1/manifest.parquet",
            HANDOFF_PAGES="sn83045462/1890-05-03/ed-1/seq-1",
            HANDOFF_BATCH="dlc_abc",
            HANDOFF_PLAN="pilot",
            ENGINE_IMAGE="sha256:" + "a" * 64,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        export = [c for c in self.calls() if c.startswith("export ")]
        self.assertEqual(len(export), 1)
        self.assertNotIn("--claims", export[0])

    def test_handoff_export_on_the_boinc_host_reads_the_pushed_scans(self):
        # #1116: scans from the mount, no scan or manifest download, and no page back up.
        mount = os.path.join(self.tmp, "scans-mount")
        scan = "keep/dlc_abc/sn83045462/1890-05-03/1/1.jp2"
        os.makedirs(os.path.dirname(os.path.join(mount, scan)))
        for suffix in ("", ".json"):
            Path(mount, scan + suffix).write_text("x")
        job = "a" * 64
        self.stub(self.COPY_STUB + "\n" +
                  'if [ "$1" = export ]; then\n'
                  '  for ((i = 1; i <= $#; i++)); do [ "${!i}" = --root ] && j=$((i + 1)) && root=${!j}; done\n'
                  f'  mkdir -p "$root/jobs/{job}"\n'
                  f'  for f in page request.json record.json; do echo x > "$root/jobs/{job}/$f"; done\n'
                  '  for ((i = 1; i <= $#; i++)); do [ "${!i}" = --scans ] && j=$((i + 1)) && scans=${!j}; done\n'
                  '  (cd "$scans" && find . -type f | sort | sed "s/^/copied /") >> "$STUB_LOG"\n'
                  'fi\n'
                  'if [ "$1 $2" = "handoff put" ]; then\n'
                  '  for ((i = 1; i <= $#; i++)); do [ "${!i}" = --from ] && j=$((i + 1)) && from=${!j}; done\n'
                  '  ls "$from" >> "$STUB_LOG"\n'
                  'fi')
        r = self.handoff(
            "export",
            HANDOFF_MANIFEST="pages-v1/manifest.parquet",
            HANDOFF_PAGES="sn83045462/1890-05-03/ed-1/seq-1",
            HANDOFF_BATCH="dlc_abc",
            HANDOFF_SCANS=scan,
            HANDOFF_PLAN="queue-feed",
            ENGINE_IMAGE="sha256:" + "a" * 64,
            HANDOFF_CLAIMS="1",
            HANDOFF_LOCAL_SCANS="1",
            USNM_HANDOFF_SCANS_MOUNT=mount,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertFalse([c for c in calls if "--path scans/" in c or "--path manifests/" in c], calls)
        (export,) = [c for c in calls if c.startswith("export ")]
        # Only the listed files, copied out of the staging tree, which may hold other formats.
        self.assertNotIn(f"--scans {mount} ", export)
        self.assertIn("--scans ", export)
        # Both files of the scan are there when the export runs, though the copies run side by side.
        self.assertEqual([c for c in calls if c.startswith("copied ")],
                         [f"copied ./{scan}", f"copied ./{scan}.json"])
        self.assertIn("record.json", calls)
        self.assertIn("request.json", calls)
        self.assertNotIn("page", calls)
        # A scan the host doesn't have stops the export before it runs.
        os.remove(self.log)
        r = self.handoff("export", HANDOFF_MANIFEST="pages-v1/manifest.parquet",
                         HANDOFF_PAGES="sn83045462/1890-05-03/ed-1/seq-2", HANDOFF_BATCH="dlc_abc",
                         HANDOFF_SCANS="keep/dlc_abc/sn83045462/1890-05-03/1/2.jp2", HANDOFF_PLAN="queue-feed",
                         ENGINE_IMAGE="sha256:" + "a" * 64, HANDOFF_CLAIMS="1", HANDOFF_LOCAL_SCANS="1",
                         USNM_HANDOFF_SCANS_MOUNT=mount)
        self.assertEqual(r.returncode, 1)
        self.assertIn("among the scans pushed", r.stderr)

    def test_handoff_export_reads_the_original_scans_in_place(self):
        # #2653: each scan from its staged copy, else from the scan directories.
        mount, tank, cold, away = (os.path.join(self.tmp, n) for n in ("scans-mount", "tank", "cold", "away"))
        for root in (mount, tank, cold, away):
            os.makedirs(root)

        def write(root, name, body):
            os.makedirs(os.path.dirname(os.path.join(root, name)), exist_ok=True)
            Path(root, name).write_text(body)
            Path(root, name + ".json").write_text(body + " sidecar")

        def tail(batch):
            return f"{batch}/sn83045462/1890-05-03/1/1.jp2"

        write(tank, "buffer/" + tail("dlc_here"), "here")
        write(cold, "buffer/" + tail("dlc_cold"), "cold")
        os.symlink(os.path.join(cold, "buffer/dlc_cold"), os.path.join(tank, "buffer/dlc_cold"))
        write(mount, "keep/" + tail("dlc_staged"), "staged")
        # Both have it: the staged copy is read, whatever the original is like.
        write(tank, "keep/" + tail("psu_ada"), "original")
        write(away, tail("dlc_out"), "original")
        os.symlink(os.path.join(away, "dlc_out"), os.path.join(tank, "keep/dlc_out"))
        write(tank, "keep/" + tail("dlc_bare"), "original")
        os.remove(os.path.join(tank, "keep", tail("dlc_bare") + ".json"))
        write(tank, "keep/" + tail("dlc_both"), "original")
        for batch in ("psu_ada", "dlc_out", "dlc_bare", "dlc_both"):
            write(mount, "keep/" + tail(batch), "staged")
        # Two originals that are the same, and two that are not.
        for root, body in ((tank, "one"), (cold, "other")):
            write(root, "buffer/" + tail("dlc_twice"), "same")
            write(root, "buffer/" + tail("dlc_differ"), body)
        self.stub(self.COPY_STUB + "\n" +
                  'if [ "$1" = export ]; then\n'
                  '  for ((i = 1; i <= $#; i++)); do [ "${!i}" = --root ] && j=$((i + 1)) && root=${!j}; done\n'
                  f'  mkdir -p "$root/jobs/{"a" * 64}"\n'
                  f'  for f in page request.json record.json; do echo x > "$root/jobs/{"a" * 64}/$f"; done\n'
                  '  for ((i = 1; i <= $#; i++)); do [ "${!i}" = --scans ] && j=$((i + 1)) && scans=${!j}; done\n'
                  '  (cd "$scans" && grep -r . . | sort | sed "s/^/copied /") >> "$STUB_LOG"\n'
                  'fi')

        def export(batches, **env):
            if os.path.exists(self.log):
                os.remove(self.log)
            return self.handoff("export", **{
                "HANDOFF_MANIFEST": "pages-v1/manifest.parquet",
                "HANDOFF_PAGES": "sn83045462/1890-05-03/ed-1/seq-1", "HANDOFF_BATCH": batches[0],
                "HANDOFF_SCANS": ",".join("keep/" + tail(b) for b in batches), "HANDOFF_PLAN": "queue-feed",
                "ENGINE_IMAGE": "sha256:" + "a" * 64, "HANDOFF_CLAIMS": "1", "HANDOFF_LOCAL_SCANS": "1",
                "USNM_HANDOFF_SCANS_MOUNT": mount, "HANDOFF_SCANS_IN_PLACE": "1",
                "USNM_KEPT_SCANS": f"{tank}:{cold}", **env})

        want = {"dlc_here": "here", "dlc_cold": "cold", "dlc_staged": "staged", "psu_ada": "staged",
                "dlc_out": "staged", "dlc_bare": "staged", "dlc_both": "staged", "dlc_twice": "same"}
        r = export(list(want))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(
            sorted(c for c in self.calls() if c.startswith("copied ")),
            sorted(f"copied ./keep/{tail(b)}{end}:{body}{more}" for b, body in want.items()
                   for end, more in (("", ""), (".json", " sidecar"))))
        self.assertIn("reading 3 of 8 scans in place", r.stdout + r.stderr)
        # The jobs are written to the dispatch directory, not to one of the scans'.
        call = next(c for c in self.calls() if c.startswith("export ")).split()
        root = call[call.index("--root") + 1]
        self.assertFalse([d for d in (tank, cold, mount) if root.startswith(d)], root)
        # Nor is any scan copied into a job's directory, from which it would be deleted at once.
        self.assertIn("--no-page-copy", call)
        self.assertFalse([d for d in (tank, cold) if os.path.exists(os.path.join(d, "jobs"))])
        r = export(["dlc_differ"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("different copies of keep/" + tail("dlc_differ"), r.stderr)
        # The push's size limits hold for an original as well.
        for name, size in ((tail("dlc_big"), (64 << 20) + 1), (tail("dlc_big") + ".json", (64 << 10) + 1)):
            with self.subTest(over=name):
                write(tank, "buffer/" + tail("dlc_big"), "big")
                os.truncate(os.path.join(tank, "buffer", name), size)
                r = export(["dlc_big"])
                self.assertEqual(r.returncode, 1)
                self.assertIn("over the size limit", r.stderr)
        # Without the setting only the staging tree is read, whatever is mounted.
        r = export(["dlc_here"], HANDOFF_SCANS_IN_PLACE="")
        self.assertEqual(r.returncode, 1)
        self.assertIn("among the scans pushed", r.stderr)
        # A scan in neither place stops the export before it runs.
        r = export(["dlc_here", "dlc_none"])
        self.assertEqual(r.returncode, 1)
        self.assertIn("dlc_none/sn83045462/1890-05-03/1/1.jp2 among the scans pushed", r.stderr)
        self.assertFalse(os.path.exists(self.log) and [c for c in self.calls() if c.startswith("export ")])
        # With every scan read in place the prune may have emptied the staging tree.
        shutil.rmtree(os.path.join(mount, "keep"))
        self.assertEqual(export(["dlc_here"]).returncode, 0)
        os.mkdir(os.path.join(mount, "keep"))
        # Nor is an original read when a listed directory is away, which may hold another copy.
        # A staged page still goes.
        write(mount, "keep/" + tail("dlc_staged"), "staged")
        # An empty mountpoint is away too.
        empty = os.path.join(self.tmp, "empty")
        os.mkdir(empty)
        for kept, gone in ((f"{tank}:{cold}:/nowhere", "/nowhere"), ("/nowhere", "/nowhere"),
                           (f"{tank}:{cold}:{empty}", empty), ("", "")):
            with self.subTest(kept=kept):
                r = export(["dlc_here"], USNM_KEPT_SCANS=kept)
                self.assertEqual(r.returncode, 1)
                self.assertIn("among the scans pushed", r.stderr)
                self.assertEqual(f"{gone} is not mounted" in r.stdout + r.stderr, bool(kept))
                self.assertEqual(export(["dlc_staged"], USNM_KEPT_SCANS=kept).returncode, 0)
        # A copy behind a link in the staging tree is no staged copy.
        away = os.path.join(self.tmp, "away")
        write(away, tail("dlc_here").split("/", 1)[1], "linked")
        os.symlink(away, os.path.join(mount, "keep", "dlc_here"))
        self.assertEqual(export(["dlc_here"]).returncode, 0)
        self.assertIn(f"copied ./keep/{tail('dlc_here')}:here", self.calls())
        self.assertEqual(export(["dlc_here"], HANDOFF_SCANS_IN_PLACE="").returncode, 1)
        for env in ({"HANDOFF_SCANS_IN_PLACE": "yes"}, {"HANDOFF_CLAIMS": ""}):
            with self.subTest(env=env):
                r = export(["dlc_here"], **env)
                self.assertEqual(r.returncode, 1)
                self.assertIn("HANDOFF_SCANS_IN_PLACE", r.stderr)

    def test_handoff_line_export_reads_the_staged_pages_alto_and_manifest(self):
        # #1621: a line export's scans, LoC ALTO and manifest all come from the staging tree.
        mount = os.path.join(self.tmp, "scans-mount")
        page = "sn83020866/1828-03-06/ed-1/seq-1"
        scan = "keep/dlc_misctopsn83020866/sn83020866/1828-03-06/1/1.jpg"
        alto = "loc-alto/sn83020866/1828/03/06/ed-1/seq-1/ocr.xml"
        manifest = "chr-lines-a/manifest.parquet"
        for rel, body in ((scan, "jpg"), (scan + ".json", "{}"), (alto, "<alto/>"),
                          ("manifests/" + manifest, "PAR1")):
            os.makedirs(os.path.dirname(os.path.join(mount, rel)), exist_ok=True)
            Path(mount, rel).write_text(body)
        self.stub(self.COPY_STUB + "\n" +
                  'if [ "$1" = export ]; then\n'
                  '  for ((i = 1; i <= $#; i++)); do\n'
                  '    [ "${!i}" = --loc-alto ] && j=$((i + 1)) && cat "${!j}/sn83020866/1828/03/06/ed-1/seq-1/ocr.xml" >> "$STUB_LOG"\n'
                  '    [ "${!i}" = --manifest ] && j=$((i + 1)) && cat "${!j}" >> "$STUB_LOG"\n'
                  '  done\n'
                  '  echo >> "$STUB_LOG"\n'
                  'fi')
        line = dict(HANDOFF_MANIFEST=manifest, HANDOFF_PAGES=page, HANDOFF_BATCH="dlc_misctopsn83020866",
                    HANDOFF_SCANS=scan, HANDOFF_PLAN="chr-lines-1", ENGINE_IMAGE="sha256:" + "a" * 64,
                    HANDOFF_LINE_READ="chr", HANDOFF_LOCAL_SCANS="1", USNM_HANDOFF_SCANS_MOUNT=mount)
        r = self.handoff("export", **line)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        # Nothing comes down from the container: not the scan, the manifest or any ALTO.
        self.assertFalse([c for c in calls if c.startswith("handoff get")], calls)
        (export,) = [c for c in calls if c.startswith("export ")]
        self.assertIn("--line-read chr --loc-alto ", export)
        self.assertIn("--batch dlc_misctopsn83020866 ", export)
        self.assertNotIn("--claims", export)
        self.assertIn("PAR1<alto/>", calls)
        # Each staged file must be there, and the line read takes only what it can use.
        os.remove(Path(mount, alto))
        for extra, message in (({}, "no loc-alto/sn83020866/1828/03/06/ed-1/seq-1/ocr.xml"),
                               ({"HANDOFF_LINE_READ": "eng"}, "chr"),
                               ({"HANDOFF_CLAIMS": "1"}, "not HANDOFF_CLAIMS"),
                               ({"HANDOFF_LOCAL_SCANS": ""}, "staged on the BOINC host"),
                               ({"HANDOFF_PAGES": "sn83020866/1828-3-6/ed-1/seq-1"}, "page key"),
                               ({"HANDOFF_BATCH": "", "HANDOFF_BATCHES": "dlc_misctopsn83020866"},
                                "one batch")):
            with self.subTest(extra=extra):
                if os.path.exists(self.log):
                    os.remove(self.log)
                r = self.handoff("export", **{**line, **extra})
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn(message, r.stderr)
                self.assertFalse([c for c in self.calls() if c.startswith("export ")])

    def test_handoff_penn_state_export_reads_the_staged_pages_and_manifest(self):
        # #1592: these scans and their manifest are only in the staging tree.
        mount = os.path.join(self.tmp, "scans-mount")
        scan = "keep/psu_pst_test/sn83031981/1900-01-01/1/1.jp2"
        manifest = "psu-a/manifest.parquet"
        for rel, body in ((scan, "jp2"), (scan + ".json", "{}"), ("manifests/" + manifest, "PAR1")):
            os.makedirs(os.path.dirname(os.path.join(mount, rel)), exist_ok=True)
            Path(mount, rel).write_text(body)
        self.stub(self.COPY_STUB + "\n" +
                  'if [ "$1" = export ]; then\n'
                  '  for ((i = 1; i <= $#; i++)); do\n'
                  '    [ "${!i}" = --manifest ] && j=$((i + 1)) && cat "${!j}" >> "$STUB_LOG"\n'
                  '  done\n'
                  '  echo >> "$STUB_LOG"\n'
                  'fi')
        psu = dict(HANDOFF_MANIFEST=manifest, HANDOFF_PAGES="sn83031981/1900-01-01/ed-1/seq-1",
                   HANDOFF_BATCH="psu_pst_test", HANDOFF_SCANS=scan, HANDOFF_PLAN="psu-test",
                   ENGINE_IMAGE="sha256:" + "a" * 64, HANDOFF_LOCAL_SCANS="1",
                   USNM_HANDOFF_SCANS_MOUNT=mount)
        r = self.handoff("export", **psu)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertFalse([c for c in calls if c.startswith("handoff get")], calls)
        (export,) = [c for c in calls if c.startswith("export ")]
        self.assertIn("--batch psu_pst_test ", export)
        self.assertNotIn("--line-read", export)
        self.assertIn("PAR1", calls)
        os.remove(self.log)
        r = self.handoff("export", **{**psu, "HANDOFF_LOCAL_SCANS": ""})
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("staged on the BOINC host", r.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith("export ")])

    def test_handoff_penn_state_export_never_writes_over_an_earlier_record(self):
        # #1592: the same export again makes the same job ids, whose jobs may be submitted.
        mount, job = os.path.join(self.tmp, "scans-mount"), "b" * 64
        scan, manifest = "keep/psu_pst_test/sn83031981/1900-01-01/1/1.jp2", "psu-a/manifest.parquet"
        for rel in (scan, scan + ".json", "manifests/" + manifest):
            os.makedirs(os.path.dirname(os.path.join(mount, rel)), exist_ok=True)
            Path(mount, rel).write_text("{}")
        export = ('if [ "$1" = export ]; then root=""\n'
                  '  for ((i = 1; i <= $#; i++)); do [ "${!i}" = --root ] && j=$((i + 1)) && root=${!j}; done\n'
                  f'  mkdir -p "$root/jobs/{job}"\n'
                  f'  echo \'{{"page":"sn83031981/1900-01-01/ed-1/seq-1"}}\' > "$root/jobs/{job}/record.json"\n'
                  f'  echo jp2 > "$root/jobs/{job}/page"\n'
                  'fi\n')
        to = 'to=""; for ((i = 1; i <= $#; i++)); do [ "${!i}" = --to ] && j=$((i + 1)) && to=${!j}; done\n'
        there = '[[ "$1 $2 $*" != "handoff get "*dispatch/jobs/* ]] || { mkdir -p "$to" && echo "{}" > "$to/record.json"; }\n'
        # Archived (archive_history.py --include-penn-state): only its result is left.
        read = ('[[ "$1 $2 $*" != "handoff get "*dispatch/jobs/* ]] || '
                '{ mkdir -p "$to/accepted" && echo "{}" > "$to/accepted/result.json"; }\n')
        get_file = '[ "$1 $2" != "handoff get-file" ] || { mkdir -p "$(dirname "$to")" && echo "{}" > "$to"; }\n'
        psu = dict(HANDOFF_MANIFEST=manifest, HANDOFF_PAGES="sn83031981/1900-01-01/ed-1/seq-1",
                   HANDOFF_BATCH="psu_pst_test", HANDOFF_SCANS=scan, HANDOFF_PLAN="psu-test",
                   ENGINE_IMAGE="sha256:" + "a" * 64, HANDOFF_LOCAL_SCANS="1",
                   USNM_HANDOFF_SCANS_MOUNT=mount)
        down = '[ "$1 $2" != "handoff get" ] || exit 1\n'

        def owner(who):
            return ('[[ "$1 $2 $*" != "handoff get "*psu-pages/psu-test/sn83031981_1900-01-01_ed-1_seq-1* ]] || '
                    f'{{ mkdir -p "$to" && echo {who} > "$to/job"; }}\n')
        # What goes back: the job keeps its own page, since the staged scan can be pruned.
        sent = ('from=""; for ((i = 1; i <= $#; i++)); do [ "${!i}" = --from ] && j=$((i + 1)) && from=${!j}; done\n'
                '[ "$1 $2" != "handoff put" ] || (cd "$from" && find . -type f | sort >> "$STUB_LOG")\n')
        for body, extra, code, puts in ((sent + export, {}, 0, 2), (to + there + export, {}, 1, 0),
                                        (to + read + export, {}, 1, 0),
                                        (to + read + owner(job) + export, {}, 1, 0),
                                        # Its page's job, written down by an export that stopped.
                                        (to + owner(job) + export, {}, 0, 2),
                                        # Another job of the page: other settings make another id.
                                        (to + owner("c" * 64) + export, {}, 1, 0),
                                        (down + export, {}, 1, 0),
                                        (to + there + get_file + export, {"HANDOFF_JOBS": job}, 0, 1)):
            with self.subTest(code=code, extra=extra, body=body):
                self.stub(body)
                r = self.handoff("export", **{**psu, **extra})
                self.assertEqual(r.returncode, code, r.stderr)
                self.assertEqual(len([c for c in self.calls() if c.startswith("handoff put")]), puts)
                if body == to + there + export:
                    self.assertIn("HANDOFF_JOBS=" + job, r.stderr)
                if read in body:
                    self.assertIn("read already and the record archived", r.stderr)
                    self.assertIn(job, r.stderr)
                    self.assertNotIn("HANDOFF_JOBS", r.stderr)
                    # A new plan alone gives the same job id, which would be refused again.
                    self.assertIn("a new plan with a different HANDOFF_TIMEOUT_SECS", r.stderr)
                if body == sent + export:
                    calls = self.calls()
                    self.assertIn("./page", calls)
                    self.assertFalse([c for c in calls if "--no-page-copy" in c])
                    self.assertIn("./sn83031981_1900-01-01_ed-1_seq-1/job", calls)
                if body == to + owner("c" * 64) + export:
                    self.assertIn("has job " + "c" * 64, r.stderr)
                os.remove(self.log)

    def test_handoff_ghn_line_export_reads_the_staged_boxes(self):
        # #1622: a GHN page, by its wire key, takes its line boxes from the staging tree.
        mount = os.path.join(self.tmp, "scans-mount")
        page = "ghnsn83020866/1828-02-21/ed-1/seq-1"
        scan = "keep/gua_cph/ghnsn83020866/1828-02-21/1/1.jpg"
        boxes = "line-boxes/ghn/sn83020866_1828-02-21_ed-1_seq-1/boxes.jsonl"
        manifest = "chr-ghn-a/manifest.parquet"
        for rel, body in ((scan, "jpg"), (scan + ".json", "{}"), (boxes, "BOXES"),
                          ("manifests/" + manifest, "PAR1")):
            os.makedirs(os.path.dirname(os.path.join(mount, rel)), exist_ok=True)
            Path(mount, rel).write_text(body)
        self.stub(self.COPY_STUB + "\n" +
                  'if [ "$1" = export ]; then\n'
                  '  for ((i = 1; i <= $#; i++)); do\n'
                  '    [ "${!i}" = --line-boxes ] && j=$((i + 1)) && cat "${!j}/ghn/sn83020866_1828-02-21_ed-1_seq-1/boxes.jsonl" >> "$STUB_LOG"\n'
                  '  done\n'
                  '  echo >> "$STUB_LOG"\n'
                  'fi')
        line = dict(HANDOFF_MANIFEST=manifest, HANDOFF_PAGES=page, HANDOFF_BATCH="gua_cph",
                    HANDOFF_SCANS=scan, HANDOFF_PLAN="chr-ghn-1", ENGINE_IMAGE="sha256:" + "a" * 64,
                    HANDOFF_LINE_READ="chr", HANDOFF_LINE_WORDS="1", HANDOFF_LOCAL_SCANS="1",
                    USNM_HANDOFF_SCANS_MOUNT=mount)
        r = self.handoff("export", **line)
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertFalse([c for c in calls if c.startswith("handoff get")], calls)
        (export,) = [c for c in calls if c.startswith("export ")]
        self.assertIn("--line-read chr --line-boxes ", export)
        self.assertIn(" --line-words", export)
        self.assertNotIn("--loc-alto", export)
        self.assertNotIn("--timeout-secs", export)
        os.remove(self.log)
        r = self.handoff("export", **{**line, "HANDOFF_TIMEOUT_SECS": "2400"})
        self.assertEqual(r.returncode, 0, r.stderr)
        (export,) = [c for c in self.calls() if c.startswith("export ")]
        self.assertIn(" --timeout-secs 2400", export)
        self.assertIn("BOXES", calls)
        # Without the boxes, mixed with a LoC page, or with a bad HANDOFF_LINE_WORDS, nothing runs.
        alto = "loc-alto/sn83020866/1828/03/06/ed-1/seq-1/ocr.xml"
        os.makedirs(os.path.dirname(os.path.join(mount, alto)), exist_ok=True)
        Path(mount, alto).write_text("<alto/>")
        mixed = page + ",sn83020866/1828-03-06/ed-1/seq-1"
        os.remove(Path(mount, boxes))
        for extra, message in (({}, "no " + boxes),
                               ({"HANDOFF_PAGES": mixed}, "no " + boxes),
                               ({"HANDOFF_LINE_WORDS": "yes"}, "HANDOFF_LINE_WORDS is 1"),
                               ({"HANDOFF_TIMEOUT_SECS": "0"}, "1 to 3600 seconds"),
                               ({"HANDOFF_COLUMN_CUT": "1"}, "not HANDOFF_LINE_READ"),
                               ({"HANDOFF_LINE_READ": "", "HANDOFF_LOCAL_SCANS": ""}, "goes with HANDOFF_LINE_READ")):
            with self.subTest(extra=extra):
                if os.path.exists(self.log):
                    os.remove(self.log)
                r = self.handoff("export", **{**line, **extra})
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn(message, r.stderr)
                self.assertFalse([c for c in self.calls() if c.startswith("export ")])
        Path(mount, boxes).write_text("BOXES")
        if os.path.exists(self.log):
            os.remove(self.log)
        r = self.handoff("export", **{**line, "HANDOFF_PAGES": mixed})
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("mixes GHN and LoC pages", r.stderr)

    def test_handoff_line_report_brings_each_jobs_files_down_then_reports(self):
        self.stub(self.COPY_STUB)
        j1, j2 = "1" * 64, "2" * 64
        r = self.handoff("line-report", JOB_IDS=f"{j1},{j2}")
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        for j in (j1, j2):
            self.assertTrue([c for c in calls if f"--path dispatch/jobs/{j}/record.json" in c], calls)
            self.assertTrue([c for c in calls if f"--prefix dispatch/jobs/{j}/accepted" in c], calls)
            self.assertTrue([c for c in calls if c.startswith("handoff get-line-read") and f"--job {j}" in c])
        (report,) = [c for c in calls if c.startswith("line-report ")]
        self.assertEqual(calls[-1], report)
        # It only reads: nothing goes back up.
        self.assertFalse([c for c in calls if c.startswith("handoff put")])
        for bad in ("", "x", ",".join(["1" * 64] * 101)):
            with self.subTest(bad=bad[:10]):
                r = self.handoff("line-report", JOB_IDS=bad)
                self.assertEqual(r.returncode, 1, r.stderr)

    def test_handoff_export_batches_goes_on_past_a_failed_batch(self):
        # #1055: one execution exports a tick's pages from all their batches, one batch at a time.
        self.stub(self.COPY_STUB + "\n" + 'case "$*" in "export "*"--batch dlc_bbb"*) exit 4 ;; esac')
        pages = ["sn1/1890-05-03/ed-1/seq-1", "sn2/1890-05-03/ed-1/seq-1", "sn1/1890-05-03/ed-1/seq-2"]
        r = self.handoff(
            "export",
            HANDOFF_MANIFEST="pages-v1/manifest.parquet",
            HANDOFF_PAGES=",".join(pages),
            HANDOFF_BATCHES="dlc_aaa,dlc_bbb,dlc_aaa",
            HANDOFF_SCANS="keep/dlc_aaa/sn1/1890-05-03/1/1.jp2,keep/dlc_bbb/sn2/1890-05-03/1/1.jp2,"
                          "keep/dlc_aaa/sn1/1890-05-03/1/2.jp2",
            HANDOFF_PLAN="queue-feed",
            ENGINE_IMAGE="sha256:" + "a" * 64,
            HANDOFF_CLAIMS="1",
        )
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("export failed for 1 of 2 batches", r.stderr)
        calls = self.calls()
        exports = [c for c in calls if c.startswith("export ")]
        self.assertEqual(len(exports), 2, calls)
        self.assertIn("--batch dlc_aaa", exports[0])
        self.assertIn("--batch dlc_bbb", exports[1])
        scans = [c for c in calls if "--path scans/" in c and c.endswith(".jp2") or "--path scans/keep" in c]
        self.assertTrue(any("scans/keep/dlc_aaa/sn1/1890-05-03/1/2.jp2" in c for c in scans), calls)
        claims = [c for c in calls if "--path claims/" in c]
        self.assertEqual(len(claims), 3)

    def export_of_jobs(self, jobs, extra_stub="", keeps="record.json", **env):
        """One batch of three pages, whose export makes `jobs`, each with a file `keeps`."""
        self.stub(extra_stub + self.COPY_STUB + "\n"
                  'if [ "$1" = export ]; then root=""\n'
                  '  for ((i = 1; i <= $#; i++)); do [ "${!i}" = --root ] && j=$((i + 1)) && root=${!j}; done\n'
                  f'  for j in {" ".join(jobs)}; do\n'
                  '    mkdir -p "$root/jobs/$j" && echo "{}" > "$root/jobs/$j/record.json"\n'
                  f'    echo "{{}}" > "$root/jobs/$j/{keeps}"\n'
                  '  done\n'
                  'fi\n')
        return self.handoff(
            "export",
            HANDOFF_MANIFEST="pages-v1/manifest.parquet",
            HANDOFF_PAGES=",".join(f"sn1/1890-05-03/ed-1/seq-{n}" for n in (1, 2, 3)),
            HANDOFF_BATCHES="dlc_aaa,dlc_aaa,dlc_aaa",
            HANDOFF_SCANS=",".join(f"keep/dlc_aaa/sn1/1890-05-03/1/{n}.jp2" for n in (1, 2, 3)),
            HANDOFF_PLAN="queue-feed",
            ENGINE_IMAGE="sha256:" + "a" * 64,
            HANDOFF_CLAIMS="1",
            **env,
        )

    def job_puts(self):
        return sorted(c.split("--prefix dispatch/jobs/")[1].split()[0] for c in self.calls()
                      if c.startswith("handoff put") and "--prefix dispatch/jobs/" in c)

    def test_handoff_export_writes_every_job_back_once(self):
        jobs = [f"{n:064x}" for n in range(1, 21)]
        r = self.export_of_jobs(jobs)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.job_puts(), jobs)
        claims = sorted(c.split("--path claims/")[1].split()[0] for c in self.calls() if "--path claims/" in c)
        self.assertEqual(claims, [f"sn1_1890-05-03_ed-1_seq-{n}.json" for n in (1, 2, 3)])

    def test_handoff_export_retries_a_job_whose_write_failed(self):
        # One failed write among those running together is made again, and no other job is.
        jobs, bad = [f"{n:064x}" for n in range(1, 21)], f"{7:064x}"
        once = os.path.join(self.tmp, "failed-once")
        r = self.export_of_jobs(jobs, f'case "$*" in "handoff put "*dispatch/jobs/{bad}*)\n'
                                      f'  [ -e "{once}" ] || {{ : > "{once}"; exit 1; }} ;; esac\n')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.job_puts(), sorted(jobs + [bad]))

    def test_handoff_export_logs_every_job_it_could_not_write(self):
        # Two jobs that can never be written: the others are, and both records are in the log.
        jobs = [f"{n:064x}" for n in range(1, 21)]
        bad = [f"{7:064x}", f"{12:064x}"]
        nap = os.path.join(self.tmp, "bin", "sleep")  # the waits between tries
        with open(nap, "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(nap, 0o755)
        r = self.export_of_jobs(jobs, 'case "$*" in ' + "|".join(f'"handoff put "*dispatch/jobs/{b}*' for b in bad)
                                + ') exit 1 ;; esac\n')
        self.assertEqual(r.returncode, 1, r.stderr)
        last = r.stderr.split("could not write 2 of 20 jobs back")[1].splitlines()[0]
        self.assertEqual(set(re.findall(r"[0-9a-f]{64}", last)), set(bad))
        self.assertEqual(set(self.job_puts()), set(jobs))
        # Side by side once, or not at all if the other had failed before it started, then five
        # tries for the first and one for the second. The export names its jobs in no set order.
        self.assertIn(sorted(self.job_puts().count(b) for b in bad), ([1, 5], [1, 6], [2, 5], [2, 6]))
        for b in bad:
            self.assertRegex(r.stdout + r.stderr, rf"USNM-HANDOFF-RECORD \S*{b}/record.json ")

    def test_handoff_export_logs_the_unwritten_jobs_before_it_tries_them_again(self):
        # The store is down, and the run's time limit ends it at the first try after the parallel one.
        jobs = [f"{n:064x}" for n in range(1, 41)]
        r = self.export_of_jobs(jobs, 'case "$*" in "handoff put "*dispatch/jobs/*)\n'
                                      '  case "$(ps -o args= -p $PPID)" in *handoff-job.sh*) kill -9 $PPID ;; esac\n'
                                      '  exit 1 ;; esac\n')
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertNotIn("back failed (attempt", r.stderr)
        for job in jobs:
            self.assertRegex(r.stdout, rf"USNM-HANDOFF-RECORD \S*/jobs/{job}/record.json \{{\}}")
        self.assertLess(len(self.job_puts()), len(jobs))

    def test_handoff_export_starts_no_write_after_one_failed(self):
        # The writer that failed is held at its log line: xargs hasn't seen it end, and a write
        # that ends meanwhile makes room for another.
        jobs = [f"{n:064x}" for n in range(1, 41)]
        find = os.path.join(self.tmp, "bin", "find")
        with open(find, "w") as f:
            f.write(f'#!/bin/bash\ncase "$*" in *record.json*exec*) sleep 1 ;; esac\nexec {shutil.which("find")} "$@"\n')
        os.chmod(find, 0o755)
        failed = os.path.join(self.tmp, "failed-once")
        r = self.export_of_jobs(jobs, 'case "$*" in "handoff put "*dispatch/jobs/*)\n'
                                      f'  mkdir "{failed}" 2>/dev/null && exit 1\n'
                                      '  case "$(ps -o args= -p $PPID)" in *put_one_of_many*) sleep 0.3 ;; esac ;; esac\n')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(set(self.job_puts()), set(jobs))
        # Eight at most had started: the rest were written one by one afterwards.
        self.assertGreaterEqual(r.stderr.count("back after all"), len(jobs) - 8)

    def test_handoff_export_tries_no_job_again_before_every_writer_ended(self):
        # All writers but one fail while that one still writes. xargs may not end before it does.
        jobs = [f"{n:064x}" for n in range(1, 21)]
        slow, ended, early = (os.path.join(self.tmp, name) for name in ("slow", "ended", "early"))
        r = self.export_of_jobs(jobs, 'case "$*" in "handoff put "*dispatch/jobs/*)\n'
                                      '  case "$(ps -o args= -p $PPID)" in\n'
                                      f'    *put_one_of_many*) mkdir "{slow}" 2>/dev/null || {{ sleep 0.2; exit 1; }}\n'
                                      f'      sleep 2; : > "{ended}" ;;\n'
                                      f'    *) [ -e "{ended}" ] || : > "{early}" ;; esac ;; esac\n')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.exists(ended), r.stderr)
        self.assertFalse(os.path.exists(early), r.stderr)
        self.assertEqual(set(self.job_puts()), set(jobs))

    def test_handoff_export_logs_the_records_while_other_writes_still_wait(self):
        # One write fails at once. Another starts with it and ends only when it sees the records.
        jobs = [f"{n:064x}" for n in range(1, 21)]
        bad, slow = jobs[0], jobs[1]
        out, seen = os.path.join(self.tmp, "stdout"), os.path.join(self.tmp, "seen")
        wait = (f'  for i in $(seq 100); do grep -q "{slow}/record.json" "{out}" && : > "{seen}" && break\n'
                '    sleep 0.1; done ;;\n')
        once = os.path.join(self.tmp, "failed-once")
        real = subprocess.run

        def run(*a, **kw):
            with open(out, "w") as f:
                kw.pop("capture_output", None)
                r = real(*a, **{**kw, "stdout": f, "stderr": subprocess.PIPE})
            with open(out) as f:
                r.stdout = f.read()
            return r

        with mock.patch.object(subprocess, "run", run):
            r = self.export_of_jobs(jobs, f'case "$*" in "handoff put "*dispatch/jobs/{bad}*)\n'
                                          f'  [ -e "{once}" ] || {{ sleep 0.5; : > "{once}"; exit 1; }} ;;\n'
                                          f'"handoff put "*dispatch/jobs/{slow}*)\n' + wait + 'esac\n')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.exists(seen), r.stdout + r.stderr)
        for job in (bad, slow):
            self.assertIn(f"wrote dispatch/jobs/{job} back after all", r.stderr)

    def test_handoff_export_works_in_a_directory_with_an_at_sign(self):
        # xargs puts the name in place of every @ in its command.
        jobs, scratch = [f"{n:064x}" for n in range(1, 4)], os.path.join(self.tmp, "a@b")
        os.mkdir(scratch)
        r = self.export_of_jobs(jobs, TMPDIR=scratch)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.job_puts(), jobs)
        work = [c.split(" --to ")[1].split()[0] for c in self.calls() if "--path claims/" in c]
        self.assertTrue(len(work) == 3 and all(w.startswith(scratch + "/") for w in work), work)

    def test_handoff_export_writes_jobs_that_keep_their_scan_one_at_a_time(self):
        # A put holds its files in memory, so eight scans at once could pass the job's limit.
        jobs, busy = [f"{n:064x}" for n in range(1, 9)], os.path.join(self.tmp, "busy")
        for scan, together in (("page", False), ("page.json", True)):
            with self.subTest(scan=scan):
                overlaps = os.path.join(self.tmp, f"overlaps-{scan}")
                r = self.export_of_jobs(
                    jobs, f'case "$*" in "handoff put "*dispatch/jobs/*) mkdir "{busy}" 2>/dev/null || : > "{overlaps}"\n'
                          f'  sleep 0.2; rmdir "{busy}" 2>/dev/null ;; esac\n', keeps=scan)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(os.path.exists(overlaps), together)

    def test_handoff_export_stops_when_a_claim_cannot_be_read(self):
        r = self.export_of_jobs(["1" * 64], 'case "$*" in *"--path claims/"*seq-2.json*) exit 1 ;; esac\n')
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("copying the pages' claims failed", r.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith("export ")])
        self.assertEqual(self.job_puts(), [])

    def test_handoff_export_batches_reads_each_batchs_own_journals(self):
        # 29 Nov: with HANDOFF_JOB_PAGES, each base batch's run reads only its own pages' journals.
        self.stub(self.COPY_STUB)
        pages = ["sn1/1890-05-03/ed-1/seq-1", "sn2/1890-05-03/ed-1/seq-1"]
        j1, j2 = "1" * 64, "2" * 64
        common = dict(HANDOFF_MANIFEST="pages-v1/manifest.parquet", HANDOFF_PAGES=",".join(pages),
                      HANDOFF_BATCHES="dlc_aaa,dlc_bbb",
                      HANDOFF_SCANS="keep/dlc_aaa/sn1/1890-05-03/1/1.jp2,keep/dlc_bbb/sn2/1890-05-03/1/1.jp2",
                      HANDOFF_PLAN="queue-feed", ENGINE_IMAGE="sha256:" + "a" * 64, HANDOFF_CLAIMS="1",
                      HANDOFF_JOBS=f"{j1},{j2}")
        for job_pages, reads in ((",".join(pages), 2), (None, 4)):
            with self.subTest(job_pages=bool(job_pages)):
                if os.path.exists(self.log):
                    os.unlink(self.log)
                extra = {"HANDOFF_JOB_PAGES": job_pages} if job_pages else {}
                r = self.handoff("export", **common, **extra)
                self.assertEqual(r.returncode, 0, r.stderr)
                calls = self.calls()
                got = [c for c in calls if "--path dispatch/jobs/" in c and "record.json" in c]
                self.assertEqual(len(got), reads, calls)
        r = self.handoff("export", **common, HANDOFF_JOB_PAGES=pages[0])
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("HANDOFF_JOB_PAGES names one page", r.stderr)

    def test_handoff_export_passes_a_plans_page_deadline(self):
        # A plan's own page deadline (the controller's page_deadline_secs) reaches every export
        # run of queue-fed pages: each batch's own, and the one run for all the batches.
        self.stub(self.COPY_STUB)
        pages = ["sn1/1890-05-03/ed-1/seq-1", "sn2/1890-05-03/ed-1/seq-1"]
        common = dict(HANDOFF_MANIFEST="pages-v1/manifest.parquet", HANDOFF_PAGES=",".join(pages),
                      HANDOFF_BATCHES="dlc_aaa,dlc_bbb",
                      HANDOFF_SCANS="keep/dlc_aaa/sn1/1890-05-03/1/1.jp2,keep/dlc_bbb/sn2/1890-05-03/1/1.jp2",
                      HANDOFF_PLAN="queue-feed", ENGINE_IMAGE="sha256:" + "a" * 64, HANDOFF_CLAIMS="1")
        for extra, runs in (({}, 2), ({"EXPORT_TOGETHER": "1"}, 1)):
            with self.subTest(extra=extra):
                for deadline in ("3600", None):
                    if os.path.exists(self.log):
                        os.unlink(self.log)
                    timeout = {"HANDOFF_TIMEOUT_SECS": deadline} if deadline else {}
                    r = self.handoff("export", **common, **extra, **timeout)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    exports = [c for c in self.calls() if c.startswith("export ")]
                    self.assertEqual(len(exports), runs, exports)
                    for export in exports:
                        self.assertIn("--claims ", export)
                        self.assertEqual(" --timeout-secs 3600" in export, bool(deadline), export)
        for bad in ("0", "3601", "1e3", "-5"):
            with self.subTest(bad=bad):
                if os.path.exists(self.log):
                    os.unlink(self.log)
                r = self.handoff("export", **common, HANDOFF_TIMEOUT_SECS=bad)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn("1 to 3600 seconds", r.stderr)
                self.assertFalse([c for c in self.calls() if c.startswith("export ")])

    def test_handoff_export_passes_a_plans_column_cut(self):
        # A plan's column_cut (#2467) reaches every export run of queue-fed pages as
        # --column-cut; without it, export reads pages whole as before.
        self.stub(self.COPY_STUB)
        pages = ["sn1/1890-05-03/ed-1/seq-1", "sn2/1890-05-03/ed-1/seq-1"]
        common = dict(HANDOFF_MANIFEST="pages-v1/manifest.parquet", HANDOFF_PAGES=",".join(pages),
                      HANDOFF_BATCHES="dlc_aaa,dlc_bbb",
                      HANDOFF_SCANS="keep/dlc_aaa/sn1/1890-05-03/1/1.jp2,keep/dlc_bbb/sn2/1890-05-03/1/1.jp2",
                      HANDOFF_PLAN="queue-feed", ENGINE_IMAGE="sha256:" + "a" * 64, HANDOFF_CLAIMS="1")
        for extra, runs in (({}, 2), ({"EXPORT_TOGETHER": "1"}, 1)):
            for cut in ("1", None):
                with self.subTest(extra=extra, cut=cut):
                    if os.path.exists(self.log):
                        os.unlink(self.log)
                    flag = {"HANDOFF_COLUMN_CUT": cut} if cut else {}
                    r = self.handoff("export", **common, **extra, **flag)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    exports = [c for c in self.calls() if c.startswith("export ")]
                    self.assertEqual(len(exports), runs, exports)
                    for export in exports:
                        self.assertEqual(" --column-cut" in export, bool(cut), export)
        for bad in ("0", "yes", "true"):
            with self.subTest(bad=bad):
                if os.path.exists(self.log):
                    os.unlink(self.log)
                r = self.handoff("export", **common, HANDOFF_COLUMN_CUT=bad)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn("HANDOFF_COLUMN_CUT is 1 or unset", r.stderr)
                self.assertFalse([c for c in self.calls() if c.startswith("export ")])

    def test_handoff_export_passes_each_runs_re_read_pages(self):
        # A plan's re-read pages (#2122) reach each export run that takes them; every run gets
        # the list's sha256, a run with none of them an empty page file, so the export refuses
        # a page reserved as a re-read off another list. They need the cut, a sha256 and pages
        # HANDOFF_PAGES names.
        show = ('for ((i = 1; i <= $#; i++)); do [ "${!i}" = --reread-pages ] && j=$((i + 1)) && '
                'sed "s/^/reread: /" "${!j}" >> "$STUB_LOG"; done')
        self.stub(self.COPY_STUB + "\n" + show)
        pages = ["sn1/1890-05-03/ed-1/seq-1", "sn2/1890-05-03/ed-1/seq-1", "sn1/1890-05-03/ed-1/seq-2"]
        sha = "c" * 64
        common = dict(HANDOFF_MANIFEST="pages-v1/manifest.parquet", HANDOFF_PAGES=",".join(pages),
                      HANDOFF_BATCHES="dlc_aaa,dlc_bbb,dlc_aaa",
                      HANDOFF_SCANS="keep/dlc_aaa/a.jp2,keep/dlc_bbb/b.jp2,keep/dlc_aaa/c.jp2",
                      HANDOFF_PLAN="queue-feed", ENGINE_IMAGE="sha256:" + "a" * 64, HANDOFF_CLAIMS="1",
                      HANDOFF_COLUMN_CUT="1")
        for extra, runs in (({}, 2), ({"EXPORT_TOGETHER": "1"}, 1)):
            with self.subTest(extra=extra):
                if os.path.exists(self.log):
                    os.unlink(self.log)
                r = self.handoff("export", **common, **extra, HANDOFF_REREAD_PAGES=pages[2],
                                 HANDOFF_REREAD_LIST_SHA256=sha)
                self.assertEqual(r.returncode, 0, r.stderr)
                exports = [c for c in self.calls() if c.startswith("export ")]
                self.assertEqual(len(exports), runs, exports)
                for export in exports:
                    self.assertIn(" --reread-pages ", export)
                    self.assertIn(f"--reread-list-sha256 {sha}", export)
                self.assertEqual([c for c in self.calls() if c.startswith("reread: ")],
                                 [f"reread: {pages[2]}"])
        with self.subTest("a sha256 without pages"):
            if os.path.exists(self.log):
                os.unlink(self.log)
            r = self.handoff("export", **common, HANDOFF_REREAD_LIST_SHA256=sha)
            self.assertEqual(r.returncode, 0, r.stderr)
            exports = [c for c in self.calls() if c.startswith("export ")]
            self.assertEqual(len(exports), 2, exports)
            for export in exports:
                self.assertIn(f"--reread-list-sha256 {sha}", export)
            self.assertFalse([c for c in self.calls() if c.startswith("reread: ")])
        refused = (
            (dict(HANDOFF_COLUMN_CUT=""), "goes with HANDOFF_COLUMN_CUT=1"),
            (dict(HANDOFF_REREAD_LIST_SHA256="C" * 64), "64 lowercase hex digits"),
            (dict(HANDOFF_REREAD_LIST_SHA256=""), "64 lowercase hex digits"),
            (dict(HANDOFF_REREAD_PAGES="sn9/1890-05-03/ed-1/seq-1"), "which HANDOFF_PAGES does not"),
        )
        for change, error in refused:
            with self.subTest(change=change):
                if os.path.exists(self.log):
                    os.unlink(self.log)
                env = {**common, "HANDOFF_REREAD_PAGES": pages[0], "HANDOFF_REREAD_LIST_SHA256": sha, **change}
                r = self.handoff("export", **env)
                self.assertNotEqual(r.returncode, 0, r.stderr)
                self.assertIn(error, r.stderr)
                self.assertFalse([c for c in self.calls() if c.startswith("export ")])
        one = dict(common, HANDOFF_BATCHES="", HANDOFF_BATCH="dlc_aaa", HANDOFF_PAGES=pages[0],
                   HANDOFF_SCANS="keep/dlc_aaa/a.jp2")
        with self.subTest("one batch, a sha256 without pages"):
            if os.path.exists(self.log):
                os.unlink(self.log)
            r = self.handoff("export", **one, HANDOFF_REREAD_LIST_SHA256=sha)
            self.assertEqual(r.returncode, 0, r.stderr)
            exports = [c for c in self.calls() if c.startswith("export ")]
            self.assertEqual(len(exports), 1, exports)
            self.assertIn(f"--reread-list-sha256 {sha}", exports[0])
            self.assertFalse([c for c in self.calls() if c.startswith("reread: ")])
        with self.subTest("one batch, pages without a sha256"):
            if os.path.exists(self.log):
                os.unlink(self.log)
            r = self.handoff("export", **one, HANDOFF_REREAD_PAGES=pages[0])
            self.assertNotEqual(r.returncode, 0, r.stderr)
            self.assertIn("goes with HANDOFF_REREAD_LIST_SHA256", r.stderr)
            self.assertFalse([c for c in self.calls() if c.startswith("export ")])

    def test_handoff_export_together_runs_one_export_for_all_batches(self):
        # #2387: one export run takes every batch's queue-fed pages, each with its own batch.
        show = ('for ((i = 1; i <= $#; i++)); do [ "${!i}" = --page-batches ] && j=$((i + 1)) && '
                'sed "s/^/page-batch: /" "${!j}" >> "$STUB_LOG"; done')
        pages = ["sn1/1890-05-03/ed-1/seq-1", "sn2/1890-05-03/ed-1/seq-1", "sn1/1890-05-03/ed-1/seq-2"]
        j1, j2 = "1" * 64, "2" * 64
        common = dict(HANDOFF_MANIFEST="pages-v1/manifest.parquet", HANDOFF_PAGES=",".join(pages),
                      HANDOFF_BATCHES="dlc_aaa,dlc_bbb,dlc_aaa",
                      HANDOFF_SCANS="keep/dlc_aaa/sn1/1890-05-03/1/1.jp2,keep/dlc_bbb/sn2/1890-05-03/1/1.jp2,"
                                    "keep/dlc_aaa/sn1/1890-05-03/1/2.jp2",
                      HANDOFF_PLAN="queue-feed", ENGINE_IMAGE="sha256:" + "a" * 64, HANDOFF_CLAIMS="1",
                      HANDOFF_JOBS=f"{j1},{j2}", HANDOFF_JOB_PAGES=f"{pages[0]},{pages[1]}")
        self.stub(self.COPY_STUB + "\n" + show)
        r = self.handoff("export", **common, EXPORT_TOGETHER="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("export 3 pages of 2 batches together", r.stderr)
        self.assertNotIn("on its own", r.stderr)
        calls = self.calls()
        [export] = [c for c in calls if c.startswith("export ")]
        self.assertIn("--page-batches ", export)
        self.assertNotIn("--batch ", export)
        self.assertIn("--claims ", export)
        self.assertEqual([c for c in calls if c.startswith("page-batch: ")],
                         [f"page-batch: {pages[0]} dlc_aaa", f"page-batch: {pages[1]} dlc_bbb",
                          f"page-batch: {pages[2]} dlc_aaa"])
        # The one run reads every page's claim and every journal once.
        self.assertEqual(len([c for c in calls if "--path claims/" in c]), 3)
        self.assertEqual(len([c for c in calls if "--path dispatch/jobs/" in c and "record.json" in c]), 2)
        # If that run fails, each batch is exported on its own, with its own journals.
        os.unlink(self.log)
        self.stub(self.COPY_STUB + "\n" + 'case "$*" in "export "*"--page-batches"*) exit 4 ;; esac')
        r = self.handoff("export", **common, EXPORT_TOGETHER="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("exporting each batch on its own", r.stderr)
        exports = [c for c in self.calls() if c.startswith("export ")]
        self.assertEqual(len(exports), 3, exports)
        self.assertIn("--page-batches ", exports[0])
        self.assertIn("--batch dlc_aaa", exports[1])
        self.assertIn("--batch dlc_bbb", exports[2])
        self.assertFalse(any("--page-batches" in c for c in exports[1:]))
        # A batch that fails on its own too fails the execution, as without EXPORT_TOGETHER.
        os.unlink(self.log)
        self.stub(self.COPY_STUB + "\n" +
                  'case "$*" in "export "*"--page-batches"* | "export "*"--batch dlc_bbb"*) exit 4 ;; esac')
        r = self.handoff("export", **common, EXPORT_TOGETHER="1")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("export failed for 1 of 2 batches", r.stderr)

    def test_handoff_export_together_is_for_queue_fed_batches(self):
        self.stub(self.COPY_STUB)
        common = dict(HANDOFF_MANIFEST="pages-v1/manifest.parquet",
                      HANDOFF_PAGES="sn1/1890-05-03/ed-1/seq-1,sn2/1890-05-03/ed-1/seq-1",
                      HANDOFF_SCANS="keep/a/1.jp2,keep/b/1.jp2", HANDOFF_PLAN="queue-feed",
                      ENGINE_IMAGE="sha256:" + "a" * 64)
        for extra, message in (
                (dict(HANDOFF_BATCHES="dlc_aaa,dlc_bbb", EXPORT_TOGETHER="1"), "EXPORT_TOGETHER is for queue-fed pages"),
                (dict(HANDOFF_BATCHES="dlc_aaa,dlc_bbb", EXPORT_TOGETHER="2", HANDOFF_CLAIMS="1"),
                 "EXPORT_TOGETHER is 1 or unset"),
                # HANDOFF_PAGE_BATCHES is the job's own: never with a batch, a line read or no claims.
                (dict(HANDOFF_PAGE_BATCHES="dlc_aaa,dlc_bbb", HANDOFF_BATCH="dlc_aaa", HANDOFF_CLAIMS="1"),
                 "HANDOFF_PAGE_BATCHES is for queue-fed pages"),
                (dict(HANDOFF_PAGE_BATCHES="dlc_aaa,dlc_bbb"), "HANDOFF_PAGE_BATCHES is for queue-fed pages"),
                (dict(HANDOFF_PAGE_BATCHES="dlc_aaa,../x", HANDOFF_CLAIMS="1"), "comma-separated base batches"),
                (dict(HANDOFF_PAGE_BATCHES="dlc_aaa", HANDOFF_CLAIMS="1"), "one batch for each of HANDOFF_PAGES")):
            with self.subTest(extra=extra):
                if os.path.exists(self.log):
                    os.unlink(self.log)
                r = self.handoff("export", **common, **extra)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn(message, r.stderr)
                self.assertFalse([c for c in self.calls() if c.startswith("export ")])

    def test_handoff_export_batches_must_match_the_pages(self):
        self.stub(self.COPY_STUB)
        for extra in (dict(HANDOFF_BATCHES="dlc_aaa", HANDOFF_SCANS="keep/a/1.jp2,keep/b/1.jp2"),
                      dict(HANDOFF_BATCHES="dlc_aaa,dlc_bbb", HANDOFF_BATCH="dlc_aaa",
                           HANDOFF_SCANS="keep/a/1.jp2,keep/b/1.jp2"),
                      dict(HANDOFF_BATCHES="dlc_aaa,../x", HANDOFF_SCANS="keep/a/1.jp2,keep/b/1.jp2"),
                      dict(HANDOFF_BATCHES="dlc_aaa,dlc_bbb", HANDOFF_SCANS=",keep/b/1.jp2")):
            with self.subTest(extra=extra):
                r = self.handoff("export", HANDOFF_MANIFEST="pages-v1/manifest.parquet",
                                 HANDOFF_PAGES="sn1/1890-05-03/ed-1/seq-1,sn2/1890-05-03/ed-1/seq-1",
                                 HANDOFF_PLAN="queue-feed", ENGINE_IMAGE="sha256:" + "a" * 64, **extra)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertFalse([c for c in self.calls() if c.startswith("export ")])

    # A usnm-boinc stub's own reading of its arguments, for the collect stubs below.
    ARGS_STUB = ('to="" job="" spool="" trust=""; for ((i = 1; i <= $#; i++)); do j=$((i + 1))\n'
                 '  case ${!i} in --to) to=${!j} ;; --job) job=${!j} ;; --spool) spool=${!j} ;;\n'
                 '    --trust-out) trust=${!j} ;; esac; done\n')

    @staticmethod
    def group_collect(per_job=""):
        """Bash for a usnm-boinc stub: what `collect --jobs FILE` does with the file. It logs each
        job's line (`group-job <line>`), runs `per_job` (which reads $job and may set $rc; `none`
        is a process that died before the job ended) and leaves the status where the line says."""
        return ('group_collect() {\n'
                '  local dir line job status rc\n'
                '  dir=$(dirname "$1")\n'
                '  while IFS= read -r line; do\n'
                r'    job=${line#*\"job\":\"}; job=${job%%\"*}' '\n'
                r'    status=${line#*\"status\":\"}; status=${status%%\"*}' '\n'
                '    printf "group-job %s\\n" "$line" >> "$STUB_LOG"\n'
                '    rc=0\n'
                f'    {per_job}\n'
                '    [ "$rc" = none ] || printf %s "$rc" > "$dir/$status"\n'
                '  done < "$1"\n'
                '}\n')

    def group_jobs(self):
        """The lines of the --jobs files the stub's group collects read, in order."""
        return [json.loads(c.split(" ", 1)[1]) for c in self.calls() if c.startswith("group-job ")]

    def test_handoff_collect_batch_goes_on_past_a_failed_job(self):
        # #932: JOB_IDS collects a tick's results in one execution. Each job is fetched and
        # finished by the single-job path, and one collect process takes them all.
        j1, j2, j3 = "1" * 64, "2" * 64, "3" * 64
        self.stub(self.ARGS_STUB + self.group_collect(f'[ "$job" != {j2} ] || rc=4') +
                  'case "$*" in\n'
                  '  "handoff get-spool"*) echo "{}" > "$trust"; echo 8 ;;\n'
                  '  "collect --jobs "*) group_collect "$3" ;;\n'
                  'esac')
        r = self.handoff("collect", JOB_IDS=f"{j1},{j2},{j3}", QUEUE_URL="https://usnmst.queue.core.windows.net")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn(f"collect failed for {j2}", r.stderr)
        self.assertIn("collect failed for 1 of 3 jobs", r.stderr)
        calls = self.calls()
        (collect,) = [i for i, c in enumerate(calls) if c.startswith("collect ")]
        self.assertIn(" --parallel 1 ", calls[collect])
        self.assertIn("--curated-url https://usnmst.blob.core.windows.net/curated", calls[collect])
        self.assertIn("--out-url https://usnmst.blob.core.windows.net/ocr-out", calls[collect])
        self.assertNotIn("--job ", calls[collect])
        jobs = self.group_jobs()
        self.assertEqual([j["job"] for j in jobs], [j1, j2, j3])
        self.assertTrue(all(j["host_id"] == 8 and j["trust"].endswith("/trust.json") for j in jobs), jobs)
        # Each job has a dispatch root, spool and status of its own.
        for field in ("root", "spool", "status"):
            self.assertEqual(len({j[field] for j in jobs}), 3, jobs)
        # Every job is fetched before the one collect, and only a collected job's queue message
        # is deleted, after it.
        fetched = [i for i, c in enumerate(calls) if c.startswith("handoff get-spool ")]
        finished = [i for i, c in enumerate(calls) if c.startswith("claim finish ")]
        self.assertEqual(len(fetched), 3)
        self.assertLess(max(fetched), collect)
        self.assertLess(collect, min(finished))
        self.assertEqual([calls[i].split("--job ")[1].split()[0] for i in finished], [j1, j3])

    def test_handoff_collect_batch_leaves_out_what_it_cannot_or_need_not_collect(self):
        j1, j2, j3, j4 = "1" * 64, "2" * 64, "3" * 64, "4" * 64
        queue = "https://usnmst.queue.core.windows.net"
        body = (self.ARGS_STUB + self.group_collect(f'[ "$job" != {j4} ] || rc=none') +
                'case "$*" in\n'
                f'  "handoff get-file"*"{j2}"*) exit 3 ;;\n'
                '  "handoff get-file"*) mkdir -p "$(dirname "$to")" && : > "$to" ;;\n'
                f'  "handoff get-spool"*"--job {j3}"*) echo requeued ;;\n'
                '  "handoff get-spool"*) echo "{}" > "$trust"; echo unknown ;;\n'
                '  "collect --jobs "*) group_collect "$3" ;;\n'
                'esac')
        for parallel in ("1", "2"):
            with self.subTest(parallel=parallel):
                if os.path.exists(self.log):
                    os.unlink(self.log)
                self.stub(body)
                r = self.handoff("collect", JOB_IDS=f"{j1},{j2},{j3},{j4}", COLLECT_PARALLEL=parallel,
                                 QUEUE_URL=queue)
                self.assertEqual(r.returncode, 1, r.stderr)
                # A job that could not be fetched, and one the collect process left no status for.
                self.assertIn(f"collect failed for {j2}", r.stderr)
                self.assertIn(f"collect failed for {j4}", r.stderr)
                self.assertIn("collect failed for 2 of 4 jobs", r.stderr)
                # #1059: a requeued job is not collected, written back or finished.
                self.assertIn(f"job {j3} was requeued from its bundle", r.stderr)
                calls = self.calls()
                jobs = self.group_jobs()
                self.assertEqual(sorted(j["job"] for j in jobs), [j1, j4])
                # The server recorded no host: the line has none, as the single job has no --host-id.
                self.assertFalse([j for j in jobs if "host_id" in j], jobs)
                self.assertIn(f"no host id for {j4}", r.stderr)
                self.assertNotIn(f"no host id for {j1}", r.stderr)
                puts = sorted(c.split("--prefix ")[1].split()[0] for c in calls if c.startswith("handoff put "))
                self.assertEqual(puts, [f"dispatch/jobs/{j1}", f"dispatch/jobs/{j4}"])
                finished = [c.split("--job ")[1].split()[0] for c in calls if c.startswith("claim finish ")]
                self.assertEqual(finished, [j1])
        # Nothing but requeued jobs: no collect process at all.
        os.unlink(self.log)
        r = self.handoff("collect", JOB_IDS=j3, QUEUE_URL=queue)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith(("collect ", "claim finish", "handoff put "))])

    def test_handoff_collect_batch_refuses_a_job_named_twice_before_any_fetch(self):
        # A job named twice was fetched twice when collected one at a time: the second copy of
        # its journal, read before the first was collected, could go back over the published one.
        j1, j2 = "1" * 64, "2" * 64
        self.stub(self.ARGS_STUB + self.group_collect() +
                  'case "$*" in\n'
                  '  "handoff get-spool"*) echo "{}" > "$trust"; echo 8 ;;\n'
                  '  "collect --jobs "*) group_collect "$3" ;;\n'
                  'esac')
        for parallel in ("1", "2", "8"):
            for ids in (f"{j1},{j1}", f"{j1},{j2},{j1}"):
                with self.subTest(parallel=parallel, ids=ids):
                    r = self.handoff("collect", JOB_IDS=ids, COLLECT_PARALLEL=parallel)
                    self.assertEqual(r.returncode, 1, r.stderr)
                    self.assertIn("JOB_IDS names each job once", r.stderr)
                    self.assertEqual(self.calls(), [])

    def test_handoff_collect_batch_keeps_only_one_group_of_jobs_on_disk(self):
        # 100 jobs fetched before any is collected could hold over 3 GiB of ALTO in the Azure
        # job's 2 GiB of scratch. COLLECT_GROUP_JOBS jobs are fetched, collected and finished,
        # and their files deleted, before the next are fetched.
        ids = [f"{n:x}" * 64 for n in range(1, 6)]
        self.stub(self.ARGS_STUB + self.group_collect(f'[ "$job" != {ids[0]} ] && [ "$job" != {ids[4]} ] || rc=4') +
                  'case "$*" in\n'
                  '  "handoff get-spool"*) mkdir -p "$spool"; : > "$spool/layout.xml"\n'
                  '    work=$(dirname "$spool"); ls -d "$(dirname "$work")"/*/spool | wc -l >> "$STUB_LOG.held"\n'
                  '    echo "{}" > "$trust"; echo 8 ;;\n'
                  '  "collect --jobs "*) echo "jobs-file $3" >> "$STUB_LOG"; group_collect "$3" ;;\n'
                  'esac')
        r = self.handoff("collect", JOB_IDS=",".join(ids), COLLECT_GROUP_JOBS="2",
                         QUEUE_URL="https://usnmst.queue.core.windows.net")
        self.assertEqual(r.returncode, 1, r.stderr)
        calls = self.calls()
        # Three collect processes, of two, two and one jobs, in the order of JOB_IDS.
        groups, fetched_before = [], []
        for i, c in enumerate(calls):
            if c.startswith("collect "):
                groups.append([])
                fetched_before.append(len([x for x in calls[:i] if x.startswith("handoff get-spool ")]))
            elif c.startswith("group-job "):
                groups[-1].append(json.loads(c.split(" ", 1)[1])["job"])
        self.assertEqual(groups, [ids[0:2], ids[2:4], ids[4:5]])
        self.assertEqual(fetched_before, [2, 4, 5])
        # A group is finished before the next is fetched, and its files are gone by then: no
        # fetch ever saw more than its own group's spools.
        order = [c.split()[0] + " " + c.split("--job ")[1].split()[0] for c in calls
                 if c.startswith(("handoff get-spool ", "claim finish "))]
        self.assertLess(order.index(f"claim {ids[1]}"), order.index(f"handoff {ids[2]}"), order)
        self.assertLess(order.index(f"claim {ids[3]}"), order.index(f"handoff {ids[4]}"), order)
        with open(self.log + ".held") as f:
            self.assertEqual([int(n) for n in f.read().split()], [1, 2, 1, 2, 1])
        # The run removed the last group's directory as well.
        (last,) = {os.path.dirname(c.split(" ", 1)[1]) for c in calls if c.startswith("jobs-file ")}
        self.assertFalse(os.path.exists(last))
        # Failures in two groups are one count, which names the whole of JOB_IDS: the
        # controller reads exactly one such line (batch_scheduler.collect_failed_jobs).
        self.assertEqual(re.findall(r"collect failed for (\d+) of (\d+) jobs", r.stderr), [("2", "5")])
        self.assertEqual(set(re.findall(r"collect failed for ([0-9a-f]{64})\b", r.stderr)), {ids[0], ids[4]})
        self.assertEqual(sorted(c.split("--job ")[1].split()[0] for c in calls if c.startswith("claim finish ")),
                         ids[1:4])
        # The default is ten jobs: eleven are two collect processes.
        os.unlink(self.log)
        more = [f"{n:064x}" for n in range(1, 12)]
        self.stub(self.ARGS_STUB + self.group_collect() +
                  'case "$*" in\n'
                  '  "handoff get-spool"*) echo "{}" > "$trust"; echo 8 ;;\n'
                  '  "collect --jobs "*) echo "jobs-file $3" >> "$STUB_LOG"; group_collect "$3" ;;\n'
                  'esac')
        r = self.handoff("collect", JOB_IDS=",".join(more))
        self.assertEqual(r.returncode, 0, r.stderr)
        sizes, calls = [], self.calls()
        for c in calls:
            if c.startswith("collect "):
                sizes.append(0)
            elif c.startswith("group-job "):
                sizes[-1] += 1
        self.assertEqual(sizes, [10, 1])

    def terminal_stub(self, terminal, broken=(), unwritten=()):
        """A usnm-boinc whose spool for each of `terminal` holds the error marker and whose
        collect of it ends as the real one does once the journal says failed (status 10), for
        one job (`--job`) or in a group (`--jobs`). `broken` jobs fail in collect, and the
        journal of an `unwritten` job can't go back."""
        marks = "".join(f'    [ "$job" != {j} ] || : > "$spool/usnm_{j}_error"\n' for j in terminal)
        ends = "".join(f'    [ "$job" != {j} ] || exit 10\n' for j in terminal)
        ends += "".join(f'    [ "$job" != {j} ] || exit 1\n' for j in broken)
        group = "; ".join([f'[ "$job" != {j} ] || rc=10' for j in terminal] +
                          [f'[ "$job" != {j} ] || rc=1' for j in broken])
        puts = "".join(f'  "handoff put "*"dispatch/jobs/{j}"*) exit 1 ;;\n' for j in unwritten)
        self.stub(self.ARGS_STUB + self.group_collect(group) +
                  'case "$*" in\n'
                  '  "handoff get-file"*) mkdir -p "$(dirname "$to")" && : > "$to" ;;\n'
                  '  "handoff get-spool"*) mkdir -p "$spool"\n' + marks +
                  '    echo "{}" > "$trust"; echo 8 ;;\n'
                  '  "collect --jobs "*) group_collect "$3" ;;\n'
                  '  "collect"*)\n' + ends + '    ;;\n' + puts +
                  'esac')
        with open(os.path.join(self.tmp, "bin", "sleep"), "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(os.path.join(self.tmp, "bin", "sleep"), 0o755)

    def test_handoff_collect_batch_counts_a_page_that_failed_for_good_as_handled(self):
        # #2518: a job whose workunit failed for good no longer fails the step. Its journal is
        # marked failed and written back in the same run, and the step says how many there were.
        j1, j2, j3 = "1" * 64, "2" * 64, "3" * 64
        for parallel in ("1", "2"):
            with self.subTest(parallel=parallel):
                self.terminal_stub([j2])
                # A second run finds the same journal and ends the same way.
                for _ in range(2):
                    if os.path.exists(self.log):
                        os.unlink(self.log)
                    r = self.handoff("collect", JOB_IDS=f"{j1},{j2},{j3}", COLLECT_PARALLEL=parallel,
                                     QUEUE_URL="https://usnmst.queue.core.windows.net")
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertEqual(r.stderr.count(f"collect recorded a terminal failure for {j2}"), 1)
                    self.assertIn("collect recorded 1 of 3 jobs as failed for good", r.stderr)
                    self.assertNotIn("collect failed for", r.stderr)
                    calls = self.calls()
                    # The failed job is collected with no host and no trust list, its journal goes
                    # back once, and its queue message is left for the dead letter.
                    jobs = self.group_jobs()
                    self.assertEqual(len(jobs), 3)
                    (failed,) = [j for j in jobs if j["job"] == j2]
                    self.assertNotIn("trust", failed)
                    self.assertNotIn("host_id", failed)
                    self.assertEqual(len([c for c in calls if c.startswith("handoff put ")
                                          and c.endswith(f"--prefix dispatch/jobs/{j2}")]), 1)
                    self.assertEqual(len([c for c in calls if c.startswith("collect ")]), 1)
                    self.assertEqual(sorted(c.split("--job ")[1].split()[0] for c in calls
                                            if c.startswith("claim finish ")), [j1, j3])

    def test_handoff_collect_batch_still_fails_on_any_other_failure(self):
        j1, j2, j3 = "1" * 64, "2" * 64, "3" * 64
        for parallel in ("1", "2"):
            # A page that failed for good beside a collect that could not do its work.
            with self.subTest(parallel=parallel, case="terminal and broken"):
                self.terminal_stub([j2], broken=[j3])
                r = self.handoff("collect", JOB_IDS=f"{j1},{j2},{j3}", COLLECT_PARALLEL=parallel)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn("collect recorded 1 of 3 jobs as failed for good", r.stderr)
                self.assertIn(f"collect failed for {j3}", r.stderr)
                self.assertNotIn(f"collect failed for {j2}", r.stderr)
                self.assertIn("collect failed for 1 of 3 jobs", r.stderr)
            # A failed job whose journal can't be written back is not handled.
            with self.subTest(parallel=parallel, case="journal not written"):
                self.terminal_stub([j2], unwritten=[j2])
                r = self.handoff("collect", JOB_IDS=f"{j1},{j2},{j3}", COLLECT_PARALLEL=parallel)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn(f"could not write dispatch/jobs/{j2} back", r.stderr)
                self.assertIn(f"collect failed for {j2}", r.stderr)
                self.assertIn("collect failed for 1 of 3 jobs", r.stderr)
                self.assertNotIn("as failed for good", r.stderr)
            # A collect that fails with no page failed for good, as before.
            with self.subTest(parallel=parallel, case="broken alone"):
                self.terminal_stub([], broken=[j3])
                r = self.handoff("collect", JOB_IDS=f"{j1},{j2},{j3}", COLLECT_PARALLEL=parallel)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn("collect failed for 1 of 3 jobs", r.stderr)
                self.assertNotIn("as failed for good", r.stderr)

    def test_handoff_collect_of_one_job_that_failed_for_good_keeps_a_status_of_its_own(self):
        j1 = "1" * 64
        self.terminal_stub([j1])
        r = self.handoff("collect", JOB_ID=j1)
        self.assertEqual(r.returncode, 10, r.stderr)
        calls = self.calls()
        # One job alone is still one collect of that job, not a group of one.
        (collect,) = [c for c in calls if c.startswith("collect ")]
        self.assertIn(f"--job {j1}", collect)
        self.assertNotIn("--jobs", collect)
        self.assertFalse([c for c in calls if c.startswith("claim finish")])

    def test_handoff_collect_batch_rejects_mixed_or_malformed_ids(self):
        j1 = "1" * 64
        for extra in ({"JOB_IDS": j1, "JOB_ID": j1}, {"JOB_IDS": "not-a-job"},
                      {"JOB_IDS": ",".join([j1] * 101)}, {"JOB_IDS": j1, "COLLECT_PARALLEL": "0"},
                      {"JOB_IDS": j1, "COLLECT_PARALLEL": "9"}, {"JOB_IDS": j1, "COLLECT_PARALLEL": "2x"},
                      {"JOB_IDS": f"{j1},{j1}", "COLLECT_PARALLEL": "2"}, {"JOB_IDS": f"{j1},{j1}"},
                      {"JOB_IDS": j1, "COLLECT_GROUP_JOBS": "0"}, {"JOB_IDS": j1, "COLLECT_GROUP_JOBS": "101"},
                      {"JOB_IDS": j1, "COLLECT_GROUP_JOBS": "2x"},
                      # COLLECT_PHASE is the script's own, for one job of a group it is running.
                      {"JOB_IDS": j1, "COLLECT_PHASE": "fetch"}, {"JOB_ID": j1, "COLLECT_PHASE": "fetch"},
                      {"JOB_ID": j1, "COLLECT_PHASE": "finish", "COLLECT_WORK": "/nonexistent"},
                      {"JOB_ID": j1, "COLLECT_PHASE": "collect", "COLLECT_WORK": self.tmp}):
            with self.subTest(extra=extra):
                r = self.handoff("collect", **extra)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertEqual(self.calls(), [])

    def test_handoff_collect_batch_runs_jobs_at_once_sharing_one_token_cache(self):
        # #1447: COLLECT_PARALLEL fetches and finishes that many jobs at once, starting the next
        # as soon as any ends, and gives the one collect process the same bound. Every
        # usnm-boinc process of the execution shares one token cache, which goes when it ends.
        j1, j2, j3 = "1" * 64, "2" * 64, "3" * 64
        self.stub(self.ARGS_STUB + self.group_collect(f'[ "$job" != {j2} ] || rc=4') +
                  'printf "%s\\n" "${USNM_TOKEN_CACHE:-}" >> "$STUB_LOG.cache"\n'
                  'slow() { echo "start $1 $job" >> "$STUB_LOG.order"; touch "$STUB_LOG.run.$$"\n'
                  '  if [ "$job" = ' + j1 + ' ]; then sleep 1.5; else sleep 0.3; fi\n'
                  '  ls "$STUB_LOG".run.* | wc -l >> "$STUB_LOG.peak"; rm "$STUB_LOG.run.$$"\n'
                  '  echo "end $1 $job" >> "$STUB_LOG.order"; }\n'
                  'case "$*" in\n'
                  '  "handoff get-spool"*) slow fetch; echo "{}" > "$trust"; echo 8 ;;\n'
                  '  "collect --jobs "*) group_collect "$3" ;;\n'
                  '  "claim finish"*) slow finish ;;\n'
                  'esac')
        r = self.handoff("collect", JOB_IDS=f"{j1},{j2},{j3}", COLLECT_PARALLEL="2",
                         QUEUE_URL="https://usnmst.queue.core.windows.net")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("collect failed for 1 of 3 jobs", r.stderr)
        (collect,) = [c for c in self.calls() if c.startswith("collect ")]
        self.assertIn(" --parallel 2 ", collect)
        with open(self.log + ".order") as f:
            order = f.read().splitlines()
        self.assertEqual(sorted(order), sorted(
            [f"{e} fetch {j}" for e in ("start", "end") for j in (j1, j2, j3)] +
            [f"{e} finish {j}" for e in ("start", "end") for j in (j1, j3)]))
        # The slow first job doesn't hold up the third: it starts once the second ends.
        self.assertLess(order.index(f"start fetch {j3}"), order.index(f"end fetch {j1}"), order)
        # No job is finished before every job is fetched.
        self.assertLess(max(order.index(f"end fetch {j}") for j in (j1, j2, j3)),
                        min(order.index(f"start finish {j}") for j in (j1, j3)), order)
        with open(self.log + ".peak") as f:
            self.assertEqual(max(int(n) for n in f.read().split()), 2)
        with open(self.log + ".cache") as f:
            caches = set(f.read().splitlines())
        self.assertEqual(len(caches), 1, caches)
        cache = caches.pop()
        self.assertTrue(cache)
        self.assertFalse(os.path.exists(cache))
        # One the caller gives is used as it is, and kept.
        os.remove(self.log + ".cache")
        given = os.path.join(self.tmp, "tokens")
        os.mkdir(given, 0o700)
        r = self.handoff("collect", JOB_ID=j1, USNM_TOKEN_CACHE=given)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.log + ".cache") as f:
            self.assertEqual(set(f.read().splitlines()), {given})
        self.assertTrue(os.path.isdir(given))

    def bridge_copy(self):
        share = os.path.join(self.tmp, "share")
        proj = os.path.join(share, "usnmocr")
        os.makedirs(proj, exist_ok=True)
        open(os.path.join(proj, ".usnm-initialised"), "w").close()
        bridge = os.path.join(self.tmp, "bridge-job.sh")
        lib_path = os.path.join(ROOT, "boinc/images/server/lib.sh")
        with open(BRIDGE_JOB_SCRIPT) as src, open(bridge, "w") as dst:
            dst.write(src.read().replace("/usr/local/lib/usnm-boinc/lib.sh", lib_path))
        os.chmod(bridge, 0o755)
        env = {**self.env, "KEY_VAULT_NAME": "usnmboinckvprod", "DB_HOST": "db.example.org",
               "DB_NAME": "usnmocr", "MASTER_HOST": "boinc.usnewsmap.com", "PROJECT_DIR": share,
               "HANDOFF_DIR": os.path.join(share, "handoff"),
               "HANDOFF_URL": "https://usnmst.blob.core.windows.net/boinc-handoff"}
        return bridge, env

    def bridge_batch_copy(self, fail_job):
        """bridge-job.sh's header and batch modes, with the single-job path after them replaced by
        a stub that logs each run and fails for `fail_job` (the real path needs Key Vault)."""
        bridge, env = self.bridge_copy()
        text = open(bridge).read()
        marker = "# End of the batch modes (#932).\n"
        self.assertIn(marker, text)
        stub = ('printf "single %s %s %s %s\\n" "$step" "${JOB_ID:-}" "${HANDOFF_SPOOL:-}" "${NATIVE_TARGET_HOST:-}" >> "$STUB_LOG"\n'
                f'[ "${{JOB_ID:-}}" != {fail_job} ] || exit 4\nexit 0\n')
        # Key Vault and the config: stubs that log, so a test can count what a batch fetches (#958).
        lib_line = f". {os.path.join(ROOT, 'boinc/images/server/lib.sh')}\n"
        stubs = ('SECRETS="$STUB_SECRETS"\n'
                   'fetch_secrets() { echo "stub fetch_secrets" >> "$STUB_LOG"; mkdir -p "$SECRETS/keys"; '
                   'echo x > "$SECRETS/db-runtime"; echo x > "$SECRETS/keys/upload_private"; '
                   'echo x > "$SECRETS/keys/upload_public"; }\n'
                   'render_config() { echo "stub render_config" >> "$STUB_LOG"; }\n'
                   'kv_get() { echo "stub kv_get $1" >> "$STUB_LOG"; mkdir -p "$(dirname "$2")"; echo x > "$2"; }\n')
        head = text.split(marker)[0]
        self.assertIn(lib_line, head)
        with open(bridge, "w") as f:
            f.write(head.replace(lib_line, lib_line + stubs, 1) + marker + stub)
        env = {**env, "STUB_SECRETS": os.path.join(self.tmp, "secrets")}
        return bridge, env

    def test_bridge_submit_remote_batch_stops_at_the_first_failure(self):
        # #932: JOB_IDS submits a tick's jobs in one execution, stopping at the first failure
        # (the next tick reconciles that job before submitting anything else).
        j1, j2, j3 = "1" * 64, "2" * 64, "3" * 64
        bridge, env = self.bridge_batch_copy(j2)
        r = subprocess.run([bridge], cwd=ROOT, env={**env, "BRIDGE_STEP": "submit-remote",
                                                    "JOB_IDS": f"{j1},{j2},{j3}"},
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn(f"submit-remote stopped at {j2}", r.stderr)
        self.assertEqual([c.split()[1:3] for c in self.calls() if c.startswith("single ")],
                         [["submit-remote", j1], ["submit-remote", j2]])
        # One fetch of every secret and one config for the whole batch; no per-job Key Vault read.
        stubs = [c for c in self.calls() if c.startswith("stub ")]
        self.assertEqual(stubs, ["stub fetch_secrets", "stub render_config"])

    def test_bridge_native_units_go_one_by_one_to_their_hosts(self):
        # #1780: NATIVE_UNITS submits each job as a usnm_ocr_native unit for its host, through the
        # single-job path, and stops at the first failure as JOB_IDS does.
        j1, j2, j3 = "1" * 64, "2" * 64, "3" * 64
        bridge, env = self.bridge_batch_copy(j2)
        r = subprocess.run([bridge], cwd=ROOT, env={**env, "BRIDGE_STEP": "submit-remote",
                                                    "NATIVE_UNITS": f"{j1}=13,{j2}=13,{j3}=7"},
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn(f"submit-remote stopped at {j2}", r.stderr)
        self.assertEqual([c.split()[1:] for c in self.calls() if c.startswith("single ")],
                         [["submit-remote", j1, "13"], ["submit-remote", j2, "13"]])
        stubs = [c for c in self.calls() if c.startswith("stub ")]
        self.assertEqual(stubs, ["stub fetch_secrets", "stub render_config"])
        # A unit with no host, host 0, or mixed with the other batch modes runs nothing.
        for extra in ({"NATIVE_UNITS": j1}, {"NATIVE_UNITS": f"{j1}="}, {"NATIVE_UNITS": f"{j1}=0"},
                      {"NATIVE_UNITS": f"{j1}=13", "JOB_ID": j1},
                      {"NATIVE_UNITS": f"{j1}=13", "JOB_IDS": j1},
                      {"NATIVE_UNITS": f"{j1}=13", "NATIVE_TARGET_HOST": "13"}):
            with self.subTest(extra=extra):
                os.remove(self.log)
                r = subprocess.run([bridge], cwd=ROOT, env={**env, "BRIDGE_STEP": "submit-remote", **extra},
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertFalse([c for c in self.calls() if c.startswith("single ")])

    def test_bridge_native_unit_submits_with_its_host_and_the_trust_list(self):
        # #1780: the single-job path gives usnm-boinc the native app, the host and the trust list,
        # and never the line pin. The retry stores go with it (#1919): a native retry's child
        # revalidates its reservation under the lease, and a first attempt ignores them.
        text = open(BRIDGE_JOB_SCRIPT).read()
        function = "submit_ocr_job() {" + text.split("submit_ocr_job() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
        function += "set_fail_for_good() {" + text.split("set_fail_for_good() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
        bindir = os.path.join(self.tmp, "native-bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "usnm-boinc"), "w") as f:
            f.write('#!/bin/sh\nprintf "%s\\n" "$*" >> "$STUB_LOG"\n')
        os.chmod(os.path.join(bindir, "usnm-boinc"), 0o755)
        # The database's loaded usnm_ocr_native versions; the query keeps only what the feeder
        # loads (sched_shmem.cpp): not deprecated, at or above min_version, else the highest.
        with open(os.path.join(bindir, "mysql"), "w") as f:
            f.write('#!/bin/sh\nprintf "%s\\n" "$*" >> "$STUB_LOG.sql"\n'
                    'case "$*" in *"UPDATE workunit SET max_error_results=0"*) printf "%s\\n" "${STUB_UPDATED:-1}";; '
                    '*) printf "%s\\n" "$STUB_VERSIONS";; esac\n')
        os.chmod(os.path.join(bindir, "mysql"), 0o755)
        share = os.path.join(self.tmp, "native-share")
        os.makedirs(os.path.join(share, "gold"))
        script = ('fail() { echo "error: $*" >&2; exit 1; }\n'
                  f'write_mycnf() {{ mycnf={self.tmp}/native.cnf; : > "$mycnf"; }}\n' + function + "submit_ocr_job\n")
        env = {**self.env, "PATH": bindir + os.pathsep + os.environ["PATH"], "STUB_LOG": self.log,
               "HANDOFF_DIR": "/h", "PROJ": "/p", "JOB_ID": "1" * 64, "SHARE_DIR": share,
               "DB_NAME": "usnmocr", "STUB_VERSIONS": "100,101",
               "COSMOS_ENDPOINT": "https://c.documents.azure.com:443/", "CURATED_URL": "https://d/curated"}

        def run(**extra):
            if os.path.exists(self.log):
                os.remove(self.log)
            return subprocess.run(["bash", "-euo", "pipefail", "-c", script], env={**env, **extra},
                                  capture_output=True, text=True)

        # A page alone of a plan that sends bundles is pinned to their version; a line job, a
        # Penn State page and a targeted unit keep the version they have.
        r = run(BUNDLE_APP_VERSION="106")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(" --page-app-version-num 106", self.calls()[0])
        r = run(BUNDLE_APP_VERSION="106", LINE_APP_VERSION="108")
        self.assertIn(" --app-version-num 108", self.calls()[0])
        self.assertNotIn("--page-app-version-num", self.calls()[0])
        r = run(BUNDLE_APP_VERSION="1;2")
        self.assertIn("BUNDLE_APP_VERSION is a usnm_ocr version_num", r.stderr)
        self.assertEqual(self.calls(), [])
        # A controller gives a refused job up; not one that goes to a host of its own.
        self.assertIn(" --give-up-refused", (run(GIVE_UP_REFUSED="1"), self.calls()[0])[1])
        for extra in ({"GIVE_UP_REFUSED": "yes"}, {"GIVE_UP_REFUSED": "1", "NATIVE_TARGET_HOST": "13"}):
            r = run(**extra)
            self.assertEqual(r.returncode, 1)
            self.assertEqual(self.calls(), [])
        r = run(NATIVE_TARGET_HOST="13")
        self.assertEqual(r.returncode, 1)
        self.assertIn("needs the trust list", r.stderr)
        self.assertEqual(self.calls(), [])
        open(os.path.join(share, "gold/trust.json"), "w").close()
        r = run(NATIVE_TARGET_HOST="13")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls(), [f"submit --root /h --project /p --job {'1' * 64} --app usnm_ocr_native "
                                        f"--target-host 13 --trust {share}/gold/trust.json --native-versions 100,101 "
                                        "--cosmos https://c.documents.azure.com:443/ --curated-url https://d/curated"])
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "native.cnf")))
        with open(self.log + ".sql") as f:
            query = f.read()
        # #1919: stock create_work refuses --max_error_results 0, so the row is set to 0 after it,
        # for exactly this unit's workunit.
        self.assertIn(f"UPDATE workunit SET max_error_results=0 WHERE name='usnm_{'1' * 64}'", query)
        r = run(NATIVE_TARGET_HOST="13", STUB_UPDATED="0")
        self.assertEqual(r.returncode, 1)
        self.assertIn("does not have max_error_results 0", r.stderr)
        for clause in ("v.deprecated = 0", "a.min_version > 0 AND v.version_num >= a.min_version",
                       "SELECT MAX(w.version_num)", "w.plan_class = v.plan_class"):
            self.assertIn(clause, query)
        # No live native version registered: nothing is submitted.
        r = run(NATIVE_TARGET_HOST="13", STUB_VERSIONS="")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no loaded usnm_ocr_native version", r.stderr)
        self.assertEqual(self.calls(), [])
        for extra in ({"NATIVE_TARGET_HOST": "0"}, {"NATIVE_TARGET_HOST": "x"},
                      {"NATIVE_TARGET_HOST": "13", "LINE_APP_VERSION": "108"}):
            with self.subTest(extra=extra):
                self.assertEqual(run(**extra).returncode, 1)
                self.assertEqual(self.calls(), [])
        # Without a host it is a container unit, as before.
        r = run()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("usnm_ocr_native", self.calls()[0])

    def test_bridge_retry_child_submits_to_its_host_with_the_trust_list(self):
        # #1938: RETRY_TARGET_HOST gives usnm-boinc the host and the trust list, beside the retry
        # stores, and never goes with a line pin or a native unit.
        text = open(BRIDGE_JOB_SCRIPT).read()
        function = "submit_ocr_job() {" + text.split("submit_ocr_job() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
        function += "set_fail_for_good() {" + text.split("set_fail_for_good() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
        bindir = os.path.join(self.tmp, "retry-bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "usnm-boinc"), "w") as f:
            f.write('#!/bin/sh\nprintf "%s\\n" "$*" >> "$STUB_LOG"\n')
        os.chmod(os.path.join(bindir, "usnm-boinc"), 0o755)
        with open(os.path.join(bindir, "mysql"), "w") as f:
            f.write('#!/bin/sh\nprintf "%s\\n" "$*" >> "$STUB_LOG.sql"\nprintf "%s\\n" "${STUB_UPDATED:-1}"\n')
        os.chmod(os.path.join(bindir, "mysql"), 0o755)
        share = os.path.join(self.tmp, "retry-share")
        os.makedirs(os.path.join(share, "gold"))
        script = ('fail() { echo "error: $*" >&2; exit 1; }\n'
                  f'write_mycnf() {{ mycnf={self.tmp}/retry.cnf; : > "$mycnf"; }}\n' + function + "submit_ocr_job\n")
        env = {**self.env, "PATH": bindir + os.pathsep + os.environ["PATH"], "STUB_LOG": self.log,
               "HANDOFF_DIR": "/h", "PROJ": "/p", "JOB_ID": "1" * 64, "SHARE_DIR": share,
               "DB_NAME": "usnmocr",
               "COSMOS_ENDPOINT": "https://c.documents.azure.com:443/", "CURATED_URL": "https://d/curated"}

        def run(**extra):
            if os.path.exists(self.log):
                os.remove(self.log)
            return subprocess.run(["bash", "-euo", "pipefail", "-c", script], env={**env, **extra},
                                  capture_output=True, text=True)

        r = run(RETRY_TARGET_HOST="9")
        self.assertEqual(r.returncode, 1)
        self.assertIn("needs the trust list", r.stderr)
        self.assertEqual(self.calls(), [])
        open(os.path.join(share, "gold/trust.json"), "w").close()
        r = run(RETRY_TARGET_HOST="9")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.calls(), [
            f"submit --root /h --project /p --job {'1' * 64} --cosmos https://c.documents.azure.com:443/ "
            f"--curated-url https://d/curated --target-host 9 --trust {share}/gold/trust.json"])
        # #1919: stock create_work refuses 0, so the child's row is set to 0 after it; a row that
        # does not take it fails the step.
        with open(self.log + ".sql") as f:
            self.assertIn(f"UPDATE workunit SET max_error_results=0 WHERE name='usnm_{'1' * 64}'", f.read())
        r = run(RETRY_TARGET_HOST="9", STUB_UPDATED="0")
        self.assertEqual(r.returncode, 1)
        self.assertIn("does not have max_error_results 0", r.stderr)
        # #2600: an exact-only job is settled with no workunit, so there is no row to set.
        os.remove(self.log + ".sql")
        with open(os.path.join(bindir, "usnm-boinc"), "w") as f:
            f.write('#!/bin/sh\nprintf "%s\\n" "$*" >> "$STUB_LOG"\nprintf "exact-only %s\\n" "$JOB_ID"\n')
        r = run(RETRY_TARGET_HOST="9")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, f"exact-only {'1' * 64}\n")
        self.assertFalse(os.path.exists(self.log + ".sql"))
        # #1698: a submit that fails leaves the row as create_work made it, if it did; settling
        # the submit looks for that.
        with open(os.path.join(bindir, "usnm-boinc"), "w") as f:
            f.write("#!/bin/sh\nexit 1\n")
        self.assertEqual(run(RETRY_TARGET_HOST="9").returncode, 1)
        self.assertFalse(os.path.exists(self.log + ".sql"))
        # A job the server's checks refused has no row either.
        with open(os.path.join(bindir, "usnm-boinc"), "w") as f:
            f.write('#!/bin/sh\nprintf "%s\\n" "$*" >> "$STUB_LOG"\nprintf "refused %s\\n" "$JOB_ID"\n')
        r = run(RETRY_TARGET_HOST="9")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(self.log + ".sql"))
        with open(os.path.join(bindir, "usnm-boinc"), "w") as f:
            f.write('#!/bin/sh\nprintf "%s\\n" "$*" >> "$STUB_LOG"\n')
        for extra in ({"RETRY_TARGET_HOST": "0"}, {"RETRY_TARGET_HOST": "x"},
                      {"RETRY_TARGET_HOST": "9", "LINE_APP_VERSION": "108"},
                      {"RETRY_TARGET_HOST": "9", "NATIVE_TARGET_HOST": "13"}):
            with self.subTest(extra=extra):
                self.assertEqual(run(**extra).returncode, 1)
                self.assertEqual(self.calls(), [])

    def test_bridge_batch_inventory_goes_to_its_plans_own_prefix_with_a_scope(self):
        # #1836: with BATCH_SCOPE a plan's inventory is written and put apart from every other
        # plan's, so two plans ticking at once never read each other's; without it, as before.
        text = open(BRIDGE_JOB_SCRIPT).read()
        helpers = "report_dir() {" + text.split("report_dir() {", 1)[1].split("validate_handoff_location() {", 1)[0]
        block = text.split('  elif [ "$step" = batch-inventory ]; then\n', 1)[1].split("  else\n", 1)[0]
        for name in ("native-spot", "container-spot"):
            self.assertIn(f'--out "$out/{name}.json"', text)
        self.assertEqual(text.count('handoff put --from "$out" --to-url "$HANDOFF_URL" --prefix "$(report_prefix)"'), 3)
        bindir = os.path.join(self.tmp, "inv-bin")
        templates = os.path.join(self.tmp, "inv-templates")
        handoff = os.path.join(self.tmp, "inv-handoff")
        for d in (bindir, templates, handoff):
            os.makedirs(d)
        with open(os.path.join(bindir, "usnm-boinc"), "w") as f:
            f.write('#!/bin/sh\nprintf "%s\\n" "$*" >> "$STUB_LOG"\n'
                    '[ "$1" != start-failures ] || exit "${LIMIT_EXIT:-0}"\n'
                    'if [ "$1" = settle-submitting ]; then\n'
                    '  [ -s "$5" ] || exit 9\n  echo "settled line"\n  exit "${SETTLE_EXIT:-0}"\nfi\n')
        os.chmod(os.path.join(bindir, "usnm-boinc"), 0o755)
        with open(os.path.join(templates, "batch-inventory.py"), "w") as f:
            f.write("import json, sys\nargs = sys.argv[1:]\n"
                    "json.dump({'nonce': args[args.index('--nonce') + 1]}, open(args[args.index('--out') + 1], 'w'))\n")
        # #2518: the step that gives a timed out single page three tries runs before the inventory.
        with open(os.path.join(templates, "single-page-timeouts.py"), "w") as f:
            f.write("import os, sys\nopen(os.environ['STUB_LOG'], 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
                    "sys.exit(int(os.environ.get('SET_ASIDE_EXIT', '0')))\n")
        script = ('fail() { echo "error: $*" >&2; exit 1; }\nlog() { echo "log: $*" >&2; }\n'
                  'validate_handoff_location() { :; }\n'
                  'mycnf=/dev/null\nDB_NAME=usnmocr\nPROJ=/project/usnmocr\n' + helpers +
                  "if true; then :\n" + block + "fi\n")
        env = {**self.env, "PATH": bindir + os.pathsep + os.environ["PATH"], "STUB_LOG": self.log,
               "TEMPLATES": templates, "HANDOFF_DIR": handoff, "HANDOFF_URL": "/handoff-state",
               "BATCH_NONCE": "c" * 32, "SHARE_DIR": "/share",
               # Its own cases are at the end.
               "USNM_SETTLE_SUBMITTING": "0"}

        def run(**extra):
            open(self.log, "w").close()
            return subprocess.run(["bash", "-euo", "pipefail", "-c", script], env={**env, **extra},
                                  capture_output=True, text=True)

        # The native trusted hosts (#1780) are listed first, from the BOINC host's trust list.
        trusted = "host-trust native-trusted --trust /share/gold/trust.json"
        settle = ("settle --mysql-defaults-file /dev/null --database usnmocr --handoff " + handoff +
                  " --deadline-secs 120 --tries 3 --journal /share/maintenance/single-page-timeouts.jsonl")
        # #2891: then the computers that cannot start a program, in preview unless bridge.env says 1.
        limit = ("start-failures --mysql-defaults-file /dev/null"
                 " --mysql-ca-file /usr/local/share/usnm/mysql-ca.pem --database usnmocr")
        r = run(BATCH_SCOPE="native-feed-9")
        self.assertEqual(r.returncode, 0, r.stderr)
        scoped = os.path.join(handoff, "scheduler-plans", "native-feed-9")
        with open(os.path.join(scoped, "inventory.json")) as f:
            self.assertEqual(json.load(f)["nonce"], "c" * 32)
        self.assertFalse(os.path.exists(os.path.join(handoff, "scheduler", "inventory.json")))
        with open(self.log) as f:
            self.assertEqual(f.read().splitlines(),
                             [trusted, settle + " --apply", limit,
                              f"handoff put --from {scoped} --to-url /handoff-state --prefix scheduler/plans/native-feed-9"])
        r = run()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(os.path.exists(os.path.join(handoff, "scheduler", "inventory.json")))
        with open(self.log) as f:
            self.assertEqual(f.read().splitlines(),
                             [trusted, settle + " --apply", limit,
                              f"handoff put --from {handoff}/scheduler --to-url /handoff-state --prefix scheduler"])
        # The switch in bridge.env: preview writes nothing, 0 skips the step. A failed step is
        # logged and the inventory is still written.
        put = f"handoff put --from {handoff}/scheduler --to-url /handoff-state --prefix scheduler"
        for extra, lines in (({"USNM_SINGLE_PAGE_TIMEOUT_SET_ASIDE": "preview"}, [trusted, settle, limit, put]),
                             ({"USNM_SINGLE_PAGE_TIMEOUT_SET_ASIDE": "0"}, [trusted, limit, put]),
                             ({"USNM_SINGLE_PAGE_TIMEOUT_SET_ASIDE": "1"}, [trusted, settle + " --apply", limit, put]),
                             ({"SET_ASIDE_EXIT": "1"}, [trusted, settle + " --apply", limit, put])):
            with self.subTest(extra=extra):
                r = run(**extra)
                self.assertEqual(r.returncode, 0, r.stderr)
                with open(self.log) as f:
                    self.assertEqual(f.read().splitlines(), lines)
                self.assertEqual("could not set aside" in r.stderr, "SET_ASIDE_EXIT" in extra)
        # Only the three values are read. Anything else, an empty value too, skips the step.
        for value in ("", "off", "Preview", "previw", "true", "2"):
            with self.subTest(value=value):
                r = run(USNM_SINGLE_PAGE_TIMEOUT_SET_ASIDE=value)
                self.assertEqual(r.returncode, 0, r.stderr)
                with open(self.log) as f:
                    self.assertEqual(f.read().splitlines(), [trusted, limit, put])
                self.assertIn("must be 1, preview or 0", r.stderr)
        # The number of tries is 1 to 3, and any other value skips the step too.
        r = run(USNM_SINGLE_PAGE_TIMEOUT_TRIES="1")
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.log) as f:
            self.assertEqual(f.read().splitlines(),
                             [trusted, settle.replace("--tries 3", "--tries 1") + " --apply", limit, put])
        for value in ("", "0", "4", "three"):
            with self.subTest(tries=value):
                r = run(USNM_SINGLE_PAGE_TIMEOUT_TRIES=value)
                self.assertEqual(r.returncode, 0, r.stderr)
                with open(self.log) as f:
                    self.assertEqual(f.read().splitlines(), [trusted, limit, put])
                self.assertIn("must be 1, 2 or 3", r.stderr)
        # The switch of the start failures: unset is a preview.
        settle += " --apply"
        for extra, lines, said in (
                ({"USNM_START_FAILURE_LIMIT": "preview"}, [trusted, settle, limit, put], ""),
                ({"USNM_START_FAILURE_LIMIT": "1"}, [trusted, settle, limit + " --apply", put], ""),
                ({"USNM_START_FAILURE_LIMIT": "0"}, [trusted, settle, put], ""),
                ({"USNM_START_FAILURE_LIMIT": ""}, [trusted, settle, put], "must be 1, preview or 0"),
                ({"USNM_START_FAILURE_LIMIT": "yes"}, [trusted, settle, put], "must be 1, preview or 0"),
                ({"LIMIT_EXIT": "1"}, [trusted, settle, limit, put], "could not limit")):
            with self.subTest(extra=extra):
                r = run(**extra)
                self.assertEqual(r.returncode, 0, r.stderr)
                with open(self.log) as f:
                    self.assertEqual(f.read().splitlines(), lines)
                self.assertIn(said, r.stderr)
                self.assertEqual(bool(said), "log: " in r.stderr)
        # #1698: the uncertain submits are settled once the inventory that names them is written,
        # and before it is put. On unless bridge.env says otherwise; a failure is only logged.
        del env["USNM_SETTLE_SUBMITTING"]
        uncertain = (f"settle-submitting --root {handoff} --inventory {handoff}/scheduler/inventory.json"
                     " --mysql-defaults-file /dev/null --mysql-ca-file /usr/local/share/usnm/mysql-ca.pem"
                     " --database usnmocr")
        before = [trusted, settle, limit]
        for extra, lines in (({}, [*before, uncertain + " --apply", put]),
                             ({"USNM_SETTLE_SUBMITTING": "1"}, [*before, uncertain + " --apply", put]),
                             ({"USNM_SETTLE_SUBMITTING": "preview"}, [*before, uncertain, put]),
                             ({"SETTLE_EXIT": "1"}, [*before, uncertain + " --apply", put])):
            with self.subTest(extra=extra):
                r = run(**extra)
                self.assertEqual(r.returncode, 0, r.stderr)
                with open(self.log) as f:
                    self.assertEqual(f.read().splitlines(), lines)
                self.assertIn("settled line", r.stderr)
                self.assertEqual(r.stdout, "")
                self.assertEqual("could not settle the uncertain submits" in r.stderr, "SETTLE_EXIT" in extra)
        for value in ("", "off", "true", "2"):
            with self.subTest(settle=value):
                r = run(USNM_SETTLE_SUBMITTING=value)
                self.assertEqual(r.returncode, 0, r.stderr)
                with open(self.log) as f:
                    self.assertEqual(f.read().splitlines(), [*before, put])
                self.assertIn("USNM_SETTLE_SUBMITTING must be 1, preview or 0", r.stderr)
        for bad in ("Native-9", "../x", "a/b", "-x"):
            with self.subTest(scope=bad):
                r = run(BATCH_SCOPE=bad)
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("BATCH_SCOPE is a plan name", r.stderr)
                with open(self.log) as f:
                    self.assertEqual(f.read(), "")

    def test_bridge_settle_absent_takes_one_named_workunit(self):
        # #1698: a person names the workunit, and the step takes an inventory of its own first.
        text = open(BRIDGE_JOB_SCRIPT).read()
        condition = text.split('if [ "$step" = work-volume ]', 1)[1].split("; then", 1)[0]
        self.assertIn('[ "$step" = settle-absent ]', condition)
        block = text.split('  elif [ "$step" = settle-absent ]; then\n', 1)[1].split("  elif ", 1)[0]
        bindir = os.path.join(self.tmp, "absent-bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "usnm-boinc"), "w") as f:
            f.write('#!/bin/sh\n[ -s "$5" ] || exit 9\nprintf "%s\\n" "$*" | sed "s|$5|INVENTORY|" >> "$STUB_LOG"\n'
                    'exit "${SETTLE_EXIT:-0}"\n')
        os.chmod(os.path.join(bindir, "usnm-boinc"), 0o755)
        with open(os.path.join(bindir, "batch-inventory.py"), "w") as f:
            f.write("import re, sys\nargs = sys.argv[1:]\n"
                    "assert re.fullmatch('[0-9a-f]{32}', args[args.index('--nonce') + 1])\n"
                    "open(args[args.index('--out') + 1], 'w').write('{}')\n")
        script = 'fail() { echo "error: $*" >&2; exit 1; }\nmycnf=/c\nDB_NAME=d\nPROJ=/p\nHANDOFF_DIR=/h\n' + block

        def run(**extra):
            open(self.log, "w").close()
            env = {**self.env, "PATH": bindir + os.pathsep + os.environ["PATH"], "STUB_LOG": self.log,
                   "TEMPLATES": bindir, **extra}
            r = subprocess.run(["bash", "-euo", "pipefail", "-c", script], env=env, capture_output=True, text=True)
            with open(self.log) as f:
                return r, f.read().splitlines()

        base = ("settle-submitting --root /h --inventory INVENTORY --mysql-defaults-file /c "
                "--mysql-ca-file /usr/local/share/usnm/mysql-ca.pem --database d --absent ")
        for name in ("usnm_" + "a" * 64, "usnm_ocrb_" + "b" * 64):
            for extra, more in (({}, ""), ({"ABSENT_APPLY": "0"}, ""), ({"ABSENT_APPLY": "1"}, " --apply")):
                with self.subTest(name=name, extra=extra):
                    r, calls = run(ABSENT_WORKUNIT=name, **extra)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertEqual(calls, [base + name + more])
        # A refusal ends the step with an error.
        self.assertEqual(run(ABSENT_WORKUNIT="usnm_" + "a" * 64, SETTLE_EXIT="1")[0].returncode, 1)
        for extra in ({}, {"ABSENT_WORKUNIT": "a" * 64}, {"ABSENT_WORKUNIT": "usnm_" + "a" * 64 + ",usnm_" + "b" * 64},
                      {"ABSENT_WORKUNIT": "usnm_" + "a" * 64, "ABSENT_APPLY": "yes"}):
            with self.subTest(extra=extra):
                r, calls = run(**extra)
                self.assertEqual(r.returncode, 1)
                self.assertIn("ABSENT_", r.stderr)
                self.assertEqual(calls, [])

    def test_bridge_wu_terminal_reads_the_database_and_writes_one_proof(self):
        # #1938: the step names its workunits and nonce, reads only, and puts one file.
        text = open(BRIDGE_JOB_SCRIPT).read()
        # The read-only steps that share the runtime defaults file (host-eligibility joined them, #2178).
        condition = text.split('if [ "$step" = work-volume ]', 1)[1].split("; then", 1)[0]
        for step in ("batch-inventory", "wu-terminal", "host-eligibility"):
            self.assertIn(f'[ "$step" = {step} ]', condition)
        block = text.split('if [ "$step" = wu-terminal ]; then', 1)[1].split("  elif [ \"$step\" = batch-inventory ]", 1)[0]
        self.assertIn("SELECT name, id, error_mask, canonical_resultid, assimilate_state FROM workunit", block)
        for write in ("INSERT", "UPDATE", "DELETE"):
            self.assertNotIn(write, block)
        self.assertIn("handoff put --from \"$proof_dir\" --to-url \"$HANDOFF_URL\" --prefix scheduler", block)
        bindir = os.path.join(self.tmp, "wu-bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "usnm-boinc"), "w") as f:
            f.write('#!/bin/sh\ncp "$4/wu-terminal.json" "$STUB_LOG.proof"\n')
        with open(os.path.join(bindir, "mysql"), "w") as f:
            f.write('#!/bin/sh\nprintf "%s\\n" "$*" >> "$STUB_LOG.sql"\nprintf "%s\\t20337\\t2\\t0\\t2\\n" "$STUB_WU"\n')
        for name in ("usnm-boinc", "mysql"):
            os.chmod(os.path.join(bindir, name), 0o755)
        wu = "usnm_" + "a" * 64
        # The block runs on its own, with the step's helpers stubbed.
        script = ('fail() { echo "error: $*" >&2; exit 1; }\nvalidate_handoff_location() { :; }\n'
                  'step=wu-terminal\nmycnf=/dev/null\nDB_NAME=usnmocr\n' + block.rsplit("\n", 1)[0] + "\n")
        env = {**self.env, "PATH": bindir + os.pathsep + os.environ["PATH"], "STUB_LOG": self.log,
               "STUB_WU": wu, "HANDOFF_URL": "/handoff-state", "BATCH_NONCE": "c" * 32, "WU_NAMES": wu}
        r = subprocess.run(["bash", "-euo", "pipefail", "-c", script], env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        with open(self.log + ".proof") as f:
            proof = json.load(f)
        self.assertEqual(proof["nonce"], "c" * 32)
        self.assertEqual(proof["workunits"], [{"name": wu, "id": 20337, "error_mask": 2,
                                               "canonical_resultid": 0, "assimilate_state": 2}])
        with open(self.log + ".sql") as f:
            self.assertIn(f"IN ('{wu}')", f.read())
        for extra in ({"WU_NAMES": "usnm_x"}, {"WU_NAMES": wu + ",bad"}, {"BATCH_NONCE": "zz"},
                      {"WU_NAMES": "x' OR '1'='1"}):
            with self.subTest(extra=extra):
                r = subprocess.run(["bash", "-euo", "pipefail", "-c", script], env={**env, **extra},
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 1)

    def test_bridge_recall_lists_unless_told_to_cancel(self):
        with open(BRIDGE_JOB_SCRIPT) as f:
            text = f.read()
        block = text.split('  elif [ "$step" = recall ]; then\n', 1)[1].split("\n  else\n", 1)[0]
        bindir = os.path.join(self.tmp, "recall-bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "usnm-boinc"), "w") as f:
            f.write('#!/bin/sh\nprintf "%s\\n" "$*" >> "$STUB_LOG"\n')
        os.chmod(os.path.join(bindir, "usnm-boinc"), 0o755)
        script = ('fail() { echo "error: $*" >&2; exit 1; }\nmycnf=/c\nDB_NAME=usnmocr\nHANDOFF_DIR=/h\n' + block + "\n")
        base = ("recall --root /h --mysql-defaults-file /c "
                "--mysql-ca-file /usr/local/share/usnm/mysql-ca.pem --database usnmocr")
        env = {**self.env, "PATH": bindir + os.pathsep + os.environ["PATH"], "STUB_LOG": self.log}
        pairing = {"RECALL_BUILD": "a" * 40, "RECALL_KIND": "page-score", "RECALL_APP_VERSION": "106"}
        named = f" --build {'a' * 40} --kind page-score --app-version-num 106"
        for extra, expected in (
            ({}, base), ({"RECALL_BUILD": "unrecorded"}, base + " --build unrecorded"),
            (pairing, base + named),
            ({**pairing, "RECALL_APPLY": "1", "RECALL_IN_PROGRESS": "1"}, base + named + " --in-progress --apply"),
            ({"RECALL_BUILD": "abc"}, None), ({"RECALL_KIND": "page; x"}, None),
            ({"RECALL_APP_VERSION": "0"}, None), ({"RECALL_APPLY": "yes"}, None), ({"RECALL_IN_PROGRESS": "2"}, None),
        ):
            with self.subTest(extra=extra):
                if os.path.exists(self.log):
                    os.remove(self.log)
                r = subprocess.run(["bash", "-euo", "pipefail", "-c", script], env={**env, **extra},
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 0 if expected else 1, r.stderr)
                self.assertEqual(self.calls(), [expected] if expected else [])

    def test_bridge_submits_a_batch_of_retries_in_one_process(self):
        # #1869: JOB_IDS with RETRY_BATCH=1 goes to one submit, which holds the ledger's lease and
        # reads the ledger once. A job past reserved is left out. Without RETRY_BATCH the run stays
        # per job, stores or not, and a setting the batch can't honour is refused.
        j1, j2, j3 = "1" * 64, "2" * 64, "3" * 64
        bridge, env = self.bridge_batch_copy("none")
        self.stub('if [ "$1 $2" = "handoff pull" ]; then [ -z "${PULL_EXIT:-}" ] || exit "$PULL_EXIT"; prev=; for a in "$@"; do '
                  'if [ "$prev" = --job ] && [ "$a" != "${PULL_SILENT:-}" ]; then '
                  f'case $a in {j2}) echo "$a submitted" ;; *) echo "$a ${{PULL_STATE:-reserved}}" ;; esac; fi; prev=$a; done; fi\n'
                  '[ "$1" != submit ] || exit "${SUBMIT_EXIT:-0}"')
        stores = {"COSMOS_ENDPOINT": "https://c.example/", "CURATED_URL": "/lake-state/curated"}
        batch = {**env, "BRIDGE_STEP": "submit-remote", "JOB_IDS": f"{j1},{j2},{j3}", "RETRY_BATCH": "1", **stores}
        for extra, code, submits, singles in (
                ({}, 0, 1, 0), ({"SUBMIT_EXIT": "5"}, 5, 1, 0), ({"PULL_EXIT": "3"}, 1, 0, 0),
                ({"PULL_SILENT": j3}, 1, 0, 0), ({"PULL_STATE": "submitted"}, 0, 0, 0),
                ({"JOB_IDS": j1, "PULL_SILENT": j1}, 1, 0, 0), ({"RETRY_BATCH": ""}, 0, 0, 3),
                ({"RETRY_BATCH": "yes"}, 1, 0, 0), ({"CURATED_URL": ""}, 1, 0, 0),
                ({"BUNDLE_APP_VERSION": "114"}, 1, 0, 0), ({"GIVE_UP_REFUSED": "1"}, 1, 0, 0),
                ({"RETRY_TARGET_HOST": "7"}, 1, 0, 0), ({"JOB_UNITS": j1}, 1, 0, 0),
                ({"NATIVE_UNITS": f"{j1}=7"}, 1, 0, 0), ({"JOB_IDS": "", "JOB_ID": j1}, 1, 0, 0),
                ({"BRIDGE_STEP": "submit", "JOB_IDS": "", "JOB_ID": j1}, 1, 0, 0),
                ({"BRIDGE_STEP": "submit"}, 1, 0, 0)):
            with self.subTest(extra=extra):
                if os.path.exists(self.log):
                    os.remove(self.log)
                r = subprocess.run([bridge], cwd=ROOT, env={**batch, **extra}, capture_output=True, text=True)
                self.assertEqual(r.returncode, code, r.stderr)
                calls = [c for c in self.calls() if c.startswith("submit ")]
                self.assertEqual(len(calls), submits, r.stderr)
                self.assertEqual(len([c for c in self.calls() if c.startswith("single ")]), singles)
                if submits:
                    # Set for one job too, so a first attempt is refused there as well.
                    self.assertTrue(calls[0].startswith("submit --retry-batch "), calls[0])
                    self.assertTrue(calls[0].endswith(
                        f"--cosmos https://c.example/ --curated-url /lake-state/curated --job {j1} --job {j3}"), calls[0])

    def test_bridge_submit_reads_the_pairings_once_and_only_with_the_gate_set(self):
        # Checks 3 and 4 (docs/boinc/server/job-gate.md): the step reads what came back before it
        # submits, once for all its jobs. A failed read is logged and the submits go on.
        j1, j2 = "1" * 64, "2" * 64
        for fail_job, value, observed in (("9" * 64, None, 0), ("9" * 64, "0", 0), ("9" * 64, "1", 1),
                                          ("9" * 64, "preview", 1), ('""', "1", 1)):
            with self.subTest(fail_job=fail_job, value=value):
                bridge, env = self.bridge_batch_copy(fail_job)
                if os.path.exists(self.log):
                    os.remove(self.log)
                if value is not None:
                    env = {**env, "USNM_PAIRING_GATE": value}
                r = subprocess.run([bridge], cwd=ROOT, env={**env, "BRIDGE_STEP": "submit-remote",
                                                            "JOB_IDS": f"{j1},{j2}"},
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 0, r.stderr)
                steps = [c.split()[1] for c in self.calls() if c.startswith("single ")]
                self.assertEqual(steps, ["gate"] * observed + ["submit-remote"] * 2)
                self.assertEqual("could not read the pairings" in r.stderr, fail_job == '""')
        r = subprocess.run([bridge], cwd=ROOT, env={**env, "BRIDGE_STEP": "submit-remote", "JOB_IDS": j1,
                                                    "USNM_PAIRING_GATE": "yes"}, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1)
        self.assertIn("USNM_PAIRING_GATE is 1, preview or 0", r.stderr)

    def test_bridge_gate_actions_check_what_they_are_given(self):
        with open(BRIDGE_JOB_SCRIPT) as f:
            text = f.read()
        block = text.split('if [ "$step" = gate ]; then\n', 1)[1].split("\nfi\n", 1)[0]
        bindir = os.path.join(self.tmp, "gate-bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "usnm-boinc"), "w") as f:
            f.write('#!/bin/sh\nprintf "%s\\n" "$*" >> "$STUB_LOG"\n')
        os.chmod(os.path.join(bindir, "usnm-boinc"), 0o755)
        script = ('fail() { echo "error: $*" >&2; exit 1; }\nwrite_mycnf() { mycnf=/c; }\n'
                  "DB_NAME=usnmocr\nHANDOFF_DIR=/h\n" + block + "\n")
        env = {**self.env, "PATH": bindir + os.pathsep + os.environ["PATH"], "STUB_LOG": self.log}
        order = {"GATE_ACTION": "set", "GATE_BUILD": "a" * 40, "GATE_KIND": "page-score",
                 "GATE_APP_VERSION": "106", "GATE_STATE": "open"}
        for extra, expected in (
            ({}, "gate refused --root /h"), ({"GATE_ACTION": "list"}, "gate list --root /h"),
            (order, f"gate set --root /h --build {'a' * 40} --kind page-score --app-version-num 106 --state open"),
            ({"GATE_ACTION": "observe"}, "gate observe --root /h --mysql-defaults-file /c "
                                         "--mysql-ca-file /usr/local/share/usnm/mysql-ca.pem --database usnmocr"),
            ({"GATE_ACTION": "drop"}, None), ({"GATE_ACTION": "set"}, None), ({**order, "GATE_BUILD": "abc"}, None),
            ({**order, "GATE_KIND": "page; x"}, None), ({**order, "GATE_APP_VERSION": "0"}, None),
            ({**order, "GATE_STATE": "closed"}, None),
        ):
            with self.subTest(extra=extra):
                if os.path.exists(self.log):
                    os.remove(self.log)
                r = subprocess.run(["bash", "-euo", "pipefail", "-c", script], env={**env, **extra},
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 0 if expected else 1, r.stderr)
                self.assertEqual(self.calls(), [expected] if expected else [])

    def test_bridge_spool_out_reads_a_failed_result_only_when_the_host_setting_is_on(self):
        # #1869: with USNM_RECORD_ENGINE_FAILURE=1, a failed unit's result row goes to put-spool in
        # a private file. Without the setting the step runs the commands it ran before.
        with open(BRIDGE_JOB_SCRIPT) as f:
            text = f.read()
        block = text.split('if [ "$step" = spool-out ]; then\n  # Reads the spool', 1)[1].split("\n  exit 0\nfi\n", 1)[0]
        for write in ("INSERT", "UPDATE", "DELETE"):
            self.assertNotIn(write, block)
        bindir = os.path.join(self.tmp, "spool-bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "usnm-boinc"), "w") as f:
            f.write('#!/bin/bash\nif [ "$2" = workunit ]; then echo "$STUB_WU"; exit 0; fi\n'
                    'printf "%s\\n" "$*" >> "$STUB_LOG"\n'
                    'while [ $# -gt 0 ]; do\n'
                    '  if [ "$1" = --failed-result ]; then cp "$2" "$STUB_LOG.row"; fi\n  shift\ndone\n')
        with open(os.path.join(bindir, "mysql"), "w") as f:
            f.write('#!/bin/bash\nprintf "%s\\n" "$*" >> "$STUB_LOG.sql"\n'
                    'case "$*" in *r.hostid*) echo 41; exit 0 ;; esac\n'
                    '[ -z "${STUB_SQL_FAILS:-}" ] || { echo partial; exit 1; }\n'
                    'printf "%s\\n" "$STUB_ROW"\n')
        for name in ("usnm-boinc", "mysql"):
            os.chmod(os.path.join(bindir, name), 0o755)
        job = "a" * 64
        wu = "usnm_" + job
        proj = os.path.join(self.tmp, "proj")
        spool = os.path.join(proj, "results", "batch")
        secrets = os.path.join(self.tmp, "spool-secrets")
        os.makedirs(spool)
        os.makedirs(secrets)
        with open(os.path.join(secrets, "db-runtime"), "w") as f:
            f.write("pw")
        script = ('fail() { echo "error: $*" >&2; exit 1; }\nlog() { echo "$*" >&2; }\nruntime_password() { :; }\n'
                  'send_trust() { [ ! -f "$SHARE_DIR/gold/trust.json" ] || usnm-boinc handoff put-trust; }\n'
                  'step=spool-out\n  # Reads the spool' + block + "\n")
        env = {**self.env, "PATH": bindir + os.pathsep + os.environ["PATH"], "STUB_LOG": self.log,
               "STUB_WU": wu, "STUB_ROW": "1\tABCD", "PROJ": proj, "SECRETS": secrets, "DB_HOST": "db",
               "DB_RUNTIME_USER": "u", "DB_NAME": "usnmocr", "HANDOFF_DIR": "/handoff", "HANDOFF_URL": "/handoff-state",
               "SHARE_DIR": os.path.join(self.tmp, "no-share"), "JOB_ID": job, "HANDOFF_SPOOL": spool}
        base = f"handoff put-spool --to-url /handoff-state --root /handoff --spool {spool} --job {job} --host-id 41"

        def run(markers, **extra):
            for name in os.listdir(spool):
                os.remove(os.path.join(spool, name))
            for marker in markers:
                with open(os.path.join(spool, wu + marker), "w") as f:
                    f.write("0x2\n")
            for path in (self.log, self.log + ".sql", self.log + ".row"):
                if os.path.exists(path):
                    os.remove(path)
            r = subprocess.run(["bash", "-euo", "pipefail", "-c", script], env={**env, **extra},
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            # The password file and the row file are gone when the step ends.
            self.assertEqual(os.listdir(secrets), ["db-runtime"])
            with open(self.log) as f:
                put = f.read().splitlines()
            with open(self.log + ".sql") as f:
                sql = f.read().splitlines()
            row = None
            if os.path.exists(self.log + ".row"):
                with open(self.log + ".row") as f:
                    row = f.read()
            return r, put, sql, row

        # Off (unset, or any value but 1): one query, for the host id, and the same put-spool.
        for off in ({}, {"USNM_RECORD_ENGINE_FAILURE": "0"}, {"USNM_RECORD_ENGINE_FAILURE": "true"}):
            for markers in (["_error"], ["_no_output_files"], ["__file_result.json"]):
                with self.subTest(off=off, markers=markers):
                    _, put, sql, row = run(markers, **off)
                    self.assertEqual(put, [base])
                    self.assertEqual(len(sql), 1)
                    self.assertIsNone(row)
        on = {"USNM_RECORD_ENGINE_FAILURE": "1"}
        # On, a unit with an error mask: the last result a client reported as failed.
        _, put, sql, row = run(["_error"], **on)
        self.assertEqual(len(put), 1)
        self.assertRegex(put[0], "^" + re.escape(base) + " --failed-result " + re.escape(secrets) + r"/failed-result\.\w{6}$")
        self.assertEqual(len(sql), 2)
        self.assertIn(f"SELECT r.exit_status, HEX(r.stderr_out) FROM workunit w JOIN result r ON r.workunitid = w.id "
                      f"WHERE w.name = '{wu}' AND r.outcome = 3 ORDER BY r.received_time DESC, r.id DESC LIMIT 1", sql[1])
        self.assertEqual(row, "1\tABCD\n")
        # On, a unit that returned no files: the canonical result's status, and no stderr.
        _, put, sql, row = run(["_no_output_files"], **on)
        self.assertIn(" --failed-result ", put[0])
        self.assertIn(f"SELECT r.exit_status, '' FROM workunit w JOIN result r ON r.id = w.canonical_resultid "
                      f"WHERE w.name = '{wu}'", sql[1])
        self.assertNotIn("stderr_out", sql[1])
        # On, the error marker wins when a spool has both, as it does in collect.
        _, put, sql, row = run(["_error", "_no_output_files"], **on)
        self.assertIn("r.outcome = 3", sql[1])
        # On, a query that fails: the step goes on with an empty file.
        r, put, sql, row = run(["_error"], **on, STUB_SQL_FAILS="1")
        self.assertIn(" --failed-result ", put[0])
        self.assertEqual(row, "")
        self.assertIn(f"could not read the failed result of {wu}", r.stderr)
        # On, a unit that succeeded, and a page in a bundle: nothing more is read or passed.
        for markers, extra in ((["__file_result.json"], {}), (["_error"], {"STUB_WU": "usnm_ocrb_" + "b" * 64})):
            with self.subTest(markers=markers, extra=extra):
                _, put, sql, row = run(markers, **on, **extra)
                self.assertEqual(put, [base])
                self.assertEqual(len(sql), 1)
                self.assertIsNone(row)

    @unittest.skipUnless(os.environ.get("USNM_SPOOL_OUT_MYSQL_PORT"),
                         "set USNM_SPOOL_OUT_MYSQL_PORT to a disposable MySQL server")
    def test_bridge_spool_out_failed_result_queries_run_on_mysql(self):
        # #1869: the step's own queries, run by the real client against MySQL. Only the columns
        # the step reads, with their types from BOINC 22bbebe0 db/schema.sql. The row file is
        # what put-spool is given (crates/usnm-boinc/src/failed_result.rs tests the same forms).
        with open(BRIDGE_JOB_SCRIPT) as f:
            text = f.read()
        block = text.split('if [ "$step" = spool-out ]; then\n  # Reads the spool', 1)[1].split("\n  exit 0\nfi\n", 1)[0]
        client = shutil.which("mysql")
        self.assertIsNotNone(client)
        admin = [client, "--no-defaults", "--protocol=TCP", "--host=127.0.0.1",
                 f"--port={os.environ['USNM_SPOOL_OUT_MYSQL_PORT']}", "--user=root"]
        database = "spool_out_" + os.urandom(6).hex()

        def sql(statements):
            subprocess.run(admin, input=statements, text=True, capture_output=True, check=True)

        bindir = os.path.join(self.tmp, "spool-bin")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "usnm-boinc"), "w") as f:
            f.write('#!/bin/bash\nif [ "$2" = workunit ]; then echo "$STUB_WU"; exit 0; fi\n'
                    'printf "%s\\n" "$*" >> "$STUB_LOG"\n'
                    'while [ $# -gt 0 ]; do\n'
                    '  if [ "$1" = --failed-result ]; then cp "$2" "$STUB_LOG.row"; fi\n  shift\ndone\n')
        # The step's arguments, without its TLS and account options: the test server has neither.
        with open(os.path.join(bindir, "mysql"), "w") as f:
            f.write('#!/bin/bash\nargs=()\nfor a in "$@"; do\n'
                    '  case "$a" in --defaults-extra-file=*|--ssl*) ;; *) args+=("$a") ;; esac\ndone\n'
                    'exec ' + " ".join(admin) + ' "${args[@]}"\n')
        for name in ("usnm-boinc", "mysql"):
            os.chmod(os.path.join(bindir, name), 0o755)
        job, other = "a" * 64, "c" * 64
        wu = "usnm_" + job
        proj = os.path.join(self.tmp, "proj")
        spool = os.path.join(proj, "results", "batch")
        secrets = os.path.join(self.tmp, "spool-secrets")
        os.makedirs(spool)
        os.makedirs(secrets)
        with open(os.path.join(secrets, "db-runtime"), "w") as f:
            f.write("pw")
        script = ('fail() { echo "error: $*" >&2; exit 1; }\nlog() { echo "$*" >&2; }\nruntime_password() { :; }\n'
                  'send_trust() { [ ! -f "$SHARE_DIR/gold/trust.json" ] || usnm-boinc handoff put-trust; }\n'
                  'step=spool-out\n  # Reads the spool' + block + "\n")
        env = {**self.env, "PATH": bindir + os.pathsep + os.environ["PATH"], "STUB_LOG": self.log,
               "STUB_WU": wu, "PROJ": proj, "SECRETS": secrets, "DB_HOST": "db", "DB_RUNTIME_USER": "u",
               "DB_NAME": database, "HANDOFF_DIR": "/handoff", "HANDOFF_URL": "/handoff-state",
               "SHARE_DIR": os.path.join(self.tmp, "no-share"), "JOB_ID": job, "HANDOFF_SPOOL": spool,
               "USNM_RECORD_ENGINE_FAILURE": "1"}

        def run(marker):
            for name in os.listdir(spool):
                os.remove(os.path.join(spool, name))
            with open(os.path.join(spool, wu + marker), "w") as f:
                f.write("0x2\n")
            for path in (self.log, self.log + ".row"):
                if os.path.exists(path):
                    os.remove(path)
            r = subprocess.run(["bash", "-euo", "pipefail", "-c", script], env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn("could not read", r.stderr)
            self.assertEqual(os.listdir(secrets), ["db-runtime"])
            with open(self.log) as f:
                [put] = f.read().splitlines()
            self.assertIn(" --failed-result ", put)
            with open(self.log + ".row", "rb") as f:
                return put, f.read()

        # What a client sends: its XML around the task's stderr, a byte that is not UTF-8, a
        # tab, and a line the wrapper wrote after the failure line.
        newest = (b"<core_client_version>8.2.4</core_client_version>\n<![CDATA[\n<stderr_txt>\n"
                  b"page\t1 \xff\nusnm_engine_failure "
                  b'{"class":"timeout","exit_status":null,"signal":9,"stderr_tail":"killed"}\n'
                  b"wrapper: cleaning up\n</stderr_txt>\n]]>\n")
        older = b'usnm_engine_failure {"class":"exit","exit_status":3,"signal":null,"stderr_tail":""}\n'
        sql(f"""CREATE DATABASE {database};
USE {database};
CREATE TABLE workunit (id integer NOT NULL PRIMARY KEY, name varchar(191) NOT NULL,
  canonical_resultid integer NOT NULL);
CREATE TABLE result (id integer NOT NULL PRIMARY KEY, workunitid integer NOT NULL, outcome integer NOT NULL,
  hostid integer NOT NULL, received_time integer NOT NULL, stderr_out blob, exit_status integer NOT NULL);
INSERT INTO workunit VALUES (7, '{wu}', 0), (8, 'usnm_{other}', 0);
INSERT INTO result VALUES (1, 7, 3, 41, 100, UNHEX('{older.hex()}'), 3),
  (9, 7, 3, 42, 200, UNHEX('{newest.hex()}'), 117), (3, 7, 3, 43, 200, UNHEX('{older.hex()}'), 1),
  (4, 7, 4, 44, 300, UNHEX('{older.hex()}'), 5), (5, 8, 3, 45, 400, UNHEX('{older.hex()}'), 6);
""")
        try:
            # No canonical result: no host id. Of this unit's results that a client reported as
            # failed, the one received last, and of two received together the higher id.
            put, row = run("_error")
            self.assertNotIn("--host-id", put)
            status, stderr = row.split(b"\t")
            self.assertEqual(status, b"117")
            self.assertEqual(stderr, newest.hex().upper().encode() + b"\n")
            # A result with no stderr at all.
            sql(f"UPDATE {database}.result SET stderr_out = NULL WHERE id = 9;")
            self.assertEqual(run("_error")[1], b"117\tNULL\n")
            # No result that a client reported as failed: no row.
            sql(f"UPDATE {database}.result SET outcome = 6 WHERE workunitid = 7;")
            self.assertEqual(run("_error")[1], b"")
            # A unit with no files: its canonical result's status and host, and no stderr.
            sql(f"UPDATE {database}.workunit SET canonical_resultid = 4 WHERE id = 7;")
            put, row = run("_no_output_files")
            self.assertIn(" --host-id 44 ", put)
            self.assertEqual(row, b"5\t\n")
        finally:
            sql(f"DROP DATABASE {database};")

    def test_bridge_spool_out_batch_goes_on_past_a_failed_job(self):
        j1, j2, j3 = "1" * 64, "2" * 64, "3" * 64
        spools = {j: f"{self.tmp}/share/usnmocr/results/{i}" for i, j in enumerate((j1, j2, j3))}
        bridge, env = self.bridge_batch_copy(j2)
        r = subprocess.run([bridge], cwd=ROOT, env={**env, "BRIDGE_STEP": "spool-out",
                                                    "HANDOFF_SPOOLS": ",".join(f"{j}={s}" for j, s in spools.items())},
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("spool-out failed for 1 of 3 jobs", r.stderr)
        # They run side by side, in any order; the one that failed is tried once more at the end.
        ran = [c.split()[1:4] for c in self.calls() if c.startswith("single ")]
        self.assertEqual(sorted(ran[:3]), [["spool-out", j, spools[j]] for j in (j1, j2, j3)])
        self.assertEqual(ran[3:], [["spool-out", j2, spools[j2]]])
        self.assertEqual(r.stderr.count(f"spool-out failed for {j2}"), 1)
        # Spool-out needs only the database password, read once for the batch.
        stubs = [c for c in self.calls() if c.startswith("stub ")]
        self.assertEqual(stubs, ["stub kv_get mysql-runtime-password"])
        # One at a time: in the order asked, with no second try.
        os.remove(self.log)
        r = subprocess.run([bridge], cwd=ROOT, env={**env, "BRIDGE_STEP": "spool-out", "USNM_SPOOL_PARALLEL": "1",
                                                    "HANDOFF_SPOOLS": ",".join(f"{j}={s}" for j, s in spools.items())},
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("spool-out failed for 1 of 3 jobs", r.stderr)
        self.assertEqual([c.split()[1:4] for c in self.calls() if c.startswith("single ")],
                         [["spool-out", j, spools[j]] for j in (j1, j2, j3)])

    def trust_bin(self, fails=False):
        """A share with a trust list, and a usnm-boinc that logs its arguments. Returns the PATH."""
        gold = os.path.join(self.tmp, "share", "gold")
        os.makedirs(gold)
        with open(os.path.join(gold, "trust.json"), "w") as f:
            f.write("{}")
        bindir = os.path.join(self.tmp, f"trust-bin-{fails}")
        os.makedirs(bindir)
        with open(os.path.join(bindir, "usnm-boinc"), "w") as f:
            f.write(f'#!/bin/bash\nprintf "%s\\n" "$*" >> "$STUB_LOG"\nexit {int(fails)}\n')
        os.chmod(os.path.join(bindir, "usnm-boinc"), 0o755)
        return bindir + os.pathsep + self.env["PATH"]

    def test_bridge_spool_out_batch_sends_the_trust_list_after_its_last_job(self):
        # #2738: a hold recorded between a job's files and its collection has to be in the list.
        nonce = "c" * 32
        path = self.trust_bin()
        body = 'printf "single %s\\n" "$SPOOL_IN_BATCH" >> "$STUB_LOG"\n[ "$JOB_ID" != "$BAD" ] || exit 4\nexit 0\n'
        for bad, code in (("none", 0), (f"{2:064x}", 1)):
            with self.subTest(bad=bad):
                if os.path.exists(self.log):
                    os.remove(self.log)
                _, r = self.spool_batch(body, 3, PATH=path, BATCH_NONCE=nonce, BAD=bad)
                self.assertEqual(r.returncode, code, r.stderr)
                calls = [c for c in self.calls() if not c.startswith("stub ")]
                self.assertEqual(calls[:-1], ["single 1"] * (3 + code))
                self.assertRegex(calls[-1], r"^handoff put-trust --to-url \S+ --trust \S+/gold/trust\.json$")
                self.assertRegex(r.stderr, rf"(?m)^usnm-boinc: trust list current {nonce}$")

    def test_bridge_spool_out_batch_fails_without_its_line_when_the_trust_list_does_not_go_up(self):
        # The jobs' files are all there, as they are after an earlier attempt.
        _, r = self.spool_batch("exit 0\n", 2, PATH=self.trust_bin(fails=True), BATCH_NONCE="c" * 32)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("must not be collected yet", r.stderr)
        self.assertNotIn("trust list current", r.stderr)

    def test_bridge_spool_out_of_one_job_sends_the_trust_list_after_its_results(self):
        # #2738, with the script's own send_trust: outside a batch the job sends the list itself.
        with open(BRIDGE_JOB_SCRIPT) as f:
            text = f.read()
        block = text.split('if [ "$step" = spool-out ]; then\n  # Reads the spool', 1)[1].split("\n  exit 0\nfi\n", 1)[0]
        send = "send_trust() {" + text.split("\nsend_trust() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
        bindir, share = os.path.join(self.tmp, "one-bin"), os.path.join(self.tmp, "one-share")
        proj, secrets = os.path.join(self.tmp, "one-proj"), os.path.join(self.tmp, "one-secrets")
        spool, trust = os.path.join(proj, "results", "batch"), os.path.join(share, "gold", "trust.json")
        job = "a" * 64
        for path in (bindir, os.path.dirname(trust), spool, secrets):
            os.makedirs(path)
        with open(os.path.join(bindir, "usnm-boinc"), "w") as f:
            f.write('#!/bin/bash\nif [ "$2" = workunit ]; then echo "$STUB_WU"; exit 0; fi\n'
                    'printf "%s\\n" "$2" >> "$STUB_LOG"\n[ "$2" != "$STUB_FAILS" ]\n')
        with open(os.path.join(bindir, "mysql"), "w") as f:
            f.write("#!/bin/bash\necho 41\n")
        for name in ("usnm-boinc", "mysql"):
            os.chmod(os.path.join(bindir, name), 0o755)
        for path in (os.path.join(secrets, "db-runtime"), os.path.join(spool, f"usnm_{job}__file_result.json")):
            with open(path, "w") as f:
                f.write("x")
        script = ('fail() { echo "error: $*" >&2; exit 1; }\nlog() { echo "$*" >&2; }\nruntime_password() { :; }\n'
                  "validate_handoff_location() { :; }\n" + send + "step=spool-out\n  # Reads the spool" + block + "\n")
        env = {**self.env, "PATH": bindir + os.pathsep + os.environ["PATH"], "STUB_LOG": self.log,
               "STUB_WU": "usnm_" + job, "PROJ": proj, "SECRETS": secrets, "DB_HOST": "db",
               "DB_RUNTIME_USER": "u", "DB_NAME": "usnmocr", "HANDOFF_DIR": "/handoff",
               "HANDOFF_URL": "/handoff-state", "SHARE_DIR": share, "JOB_ID": job, "HANDOFF_SPOOL": spool}
        both = ["put-spool", "put-trust"]
        for case, batched, fails, code, calls, says in (
                ("list", "", "", 0, both, ""),
                ("list", "1", "", 0, both[:1], ""),
                ("list", "", "put-trust", 1, both, "the trust list did not go up after the results"),
                ("list", "", "put-spool", 1, both[:1], ""),
                ("none", "", "", 0, both[:1], "none sent"),
                ("dangling", "", "", 1, both[:1], "the trust list can't be read"),
                ("unreadable", "", "", 1, both[:1], "the trust list can't be read")):
            with self.subTest(case=case, batched=batched, fails=fails):
                for path in (trust, self.log):
                    if os.path.lexists(path):
                        os.remove(path)
                if case == "list":
                    with open(trust, "w") as f:
                        f.write("{}")
                elif case == "dangling":
                    os.symlink(trust + ".gone", trust)
                elif case == "unreadable":
                    # A link to itself: ls fails, for another reason than a missing file, as root too.
                    os.symlink(trust, trust)
                r = subprocess.run(["bash", "-euo", "pipefail", "-c", script], capture_output=True, text=True,
                                   env={**env, "SPOOL_IN_BATCH": batched, "STUB_FAILS": fails})
                self.assertEqual(r.returncode, code, r.stderr)
                self.assertEqual(self.calls(), calls)
                self.assertIn(says, r.stderr)

    def test_bridge_spool_out_batch_refuses_a_bad_nonce(self):
        _, r = self.spool_batch("echo ran\nexit 0\n", 2, BATCH_NONCE="x")
        self.assertEqual((r.returncode, r.stdout), (1, ""), r.stderr)
        self.assertIn("BATCH_NONCE must be 32 hex", r.stderr)

    def spool_batch(self, body, count, **extra):
        """A spool-out batch of `count` jobs whose single-job path is the bash `body`."""
        bridge, env = self.bridge_batch_copy("none")
        with open(bridge) as f:
            head = f.read().split("# End of the batch modes (#932).\n")[0]
        with open(bridge, "w") as f:
            f.write(head + body)
        ids = [f"{i:064x}" for i in range(1, count + 1)]
        r = subprocess.run([bridge], cwd=ROOT, env={
            **env, "BRIDGE_STEP": "spool-out", **extra,
            "HANDOFF_SPOOLS": ",".join(f"{j}={self.tmp}/share/usnmocr/results/b" for j in ids)},
            capture_output=True, text=True, timeout=60)
        return ids, r

    def test_bridge_spool_out_batch_runs_jobs_side_by_side(self):
        # 27 Dec 2026: 100 jobs one after another held the hand-off lock for 686 s on a slow disk.
        # Each job here ends only once four have started, so one at a time would never finish.
        started = os.path.join(self.tmp, "started")
        os.makedirs(started)
        body = (f'touch "{started}/$JOB_ID"\n'
                f'for _ in $(seq 200); do [ "$(ls "{started}" | wc -l)" -lt 4 ] || {{ echo "out $JOB_ID"; exit 0; }}; '
                'sleep 0.1; done\nexit 4\n')
        ids, r = self.spool_batch(body, 9)
        self.assertEqual(r.returncode, 0, r.stderr)
        # Each job ran once, and its own output reached the step's.
        self.assertEqual(sorted(r.stdout.split()[1::2]), ids)
        self.assertEqual(sorted(re.findall(r"spool-out ([0-9a-f]{64})", r.stderr)), ids)

    def test_bridge_spool_out_batch_shares_one_token_cache(self):
        body = '[ -d "$USNM_TOKEN_CACHE" ] || exit 4\necho "cache $USNM_TOKEN_CACHE"\nexit 0\n'
        _, r = self.spool_batch(body, 6, USNM_TOKEN_CACHE="")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.count("cache "), 6)
        (cache,) = {line.split(" ", 1)[1] for line in r.stdout.splitlines() if line.startswith("cache ")}
        self.assertFalse(os.path.exists(cache), "the batch removes its own cache")
        # A cache the caller gave is used and left alone.
        given = os.path.join(self.tmp, "tokens")
        os.makedirs(given)
        _, r = self.spool_batch(body, 2, USNM_TOKEN_CACHE=given)
        self.assertEqual(r.stdout.splitlines(), [f"cache {given}"] * 2, r.stderr)
        self.assertTrue(os.path.isdir(given))

    def test_bridge_spool_out_batch_tries_a_job_that_failed_beside_others_again(self):
        # put-spool requeues a page that failed in its bundle under a lock it doesn't wait for.
        lock = os.path.join(self.tmp, "requeue-lock")
        body = (f'mkdir "{lock}" 2>/dev/null || exit 4\nsleep 0.5\nrmdir "{lock}"\nexit 0\n')
        ids, r = self.spool_batch(body, 4)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertGreater(len(re.findall(r"spool-out [0-9a-f]{64}", r.stderr)), len(ids))
        self.assertNotIn("failed", r.stderr)

    def test_bridge_spool_out_batch_checks_its_settings_before_any_job(self):
        for extra, why in (({"USNM_SPOOL_PARALLEL": "0"}, "USNM_SPOOL_PARALLEL is a count from 1 to 16"),
                           ({"USNM_SPOOL_PARALLEL": "17"}, "USNM_SPOOL_PARALLEL is a count from 1 to 16"),
                           ({"USNM_SPOOL_PARALLEL": "x"}, "USNM_SPOOL_PARALLEL is a count from 1 to 16")):
            with self.subTest(**extra):
                _, r = self.spool_batch("echo ran\nexit 0\n", 2, **extra)
                self.assertEqual((r.returncode, r.stdout), (1, ""), r.stderr)
                self.assertIn(why, r.stderr)
        bridge, env = self.bridge_batch_copy("none")
        good, results = (f"{digit * 64}={self.tmp}/share/usnmocr/results/b" for digit in "12")
        for bad, why in (("bad", "HANDOFF_SPOOLS is <job id>=<spool>[,...]"),
                         ("2" * 64 + "=/etc/passwd", "every spool must be under"),
                         (results + "/../../outside", "must not contain .."),
                         (good, "twice")):
            with self.subTest(bad=bad):
                r = subprocess.run([bridge], cwd=ROOT, env={**env, "BRIDGE_STEP": "spool-out",
                                                            "HANDOFF_SPOOLS": f"{good},{bad}"},
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn(why, r.stderr)
                self.assertEqual([c for c in self.calls() if c.startswith("single ")], [])

    def test_bridge_submit_remote_units_bundle_each_group(self):
        # #1059: JOB_UNITS submits each +-joined group as one OCR bundle; pages the server already
        # has past reserved are left out, and a failed unit stops the ones after it.
        j1, j2, j3, j4 = "1" * 64, "2" * 64, "3" * 64, "4" * 64
        bridge, env = self.bridge_batch_copy("none")
        templates = os.path.join(self.tmp, "templates")
        os.makedirs(templates)
        for name in ("usnm_ocr_bundle_in", "usnm_ocr_bundle_out"):
            shutil.copy(os.path.join(ROOT, "boinc/apps", name), templates)
        os.makedirs(os.path.join(env["PROJECT_DIR"], "usnmocr/templates"))
        with open(bridge) as f:
            text = f.read()
        with open(bridge, "w") as f:
            f.write(text.replace('SECRETS="$STUB_SECRETS"\n',
                                 f'SECRETS="$STUB_SECRETS"\nTEMPLATES={templates}\n', 1))
        # The step's pages are pulled by one call (#2387), which prints "<id> <state>" for each.
        pull = ('if [ "$1 $2" = "handoff pull" ]; then [ -z "${PULL_EXIT:-}" ] || exit "$PULL_EXIT"; prev=; for a in "$@"; do '
                'if [ "$prev" = --job ] && [ "$a" != "${PULL_SILENT:-}" ]; then '
                f'case $a in {j2}) echo "$a submitted" ;; *) echo "$a reserved" ;; esac; fi; prev=$a; done; fi\n')
        self.stub(pull + f'[ "$1" = submit-bundle ] && [[ "$*" == *{j4}* ]] && exit 5')
        units = {"BRIDGE_STEP": "submit-remote", "JOB_UNITS": f"{j1}+{j2}+{j3},{j4}", "BUNDLE_APP_VERSION": "106"}
        r = subprocess.run([bridge], cwd=ROOT, env={**env, **units}, capture_output=True, text=True)
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertIn("stopped at the unit the error names", r.stderr)
        pulls = [c for c in self.calls() if c.startswith("handoff pull ")]
        self.assertEqual(len(pulls), 1, pulls)
        self.assertIn(f"--list --parallel 4 --job {j1} --job {j2} --job {j3} --job {j4}", pulls[0])
        # The step's units go to one submit call (#2387), one bundle at a time unless the host
        # says otherwise; a page already past reserved is left out of its unit.
        bundles = [c for c in self.calls() if c.startswith("submit-bundle ")]
        self.assertEqual(len(bundles), 1, bundles)
        self.assertIn(f"--app-version-num 106 --parallel 1 --unit {j1}+{j3} --unit {j4}", bundles[0])
        self.assertNotIn(j2, bundles[0])
        self.assertNotIn("--job", bundles[0])
        self.assertTrue(os.path.exists(os.path.join(env["PROJECT_DIR"], "usnmocr/templates/usnm_ocr_bundle_in")))
        stubs = [c for c in self.calls() if c.startswith("stub ")]
        self.assertEqual(stubs, ["stub fetch_secrets", "stub render_config"])
        # The host's bridge.env may set how many pages are pulled at once, from 1 to 16.
        for count, ok in (("0", False), ("17", False), ("x", False), ("16", True), ("8", True)):
            with self.subTest(count=count):
                if os.path.exists(self.log):
                    os.remove(self.log)
                r = subprocess.run([bridge], cwd=ROOT, env={**env, **units, "USNM_PULL_PARALLEL": count},
                                   capture_output=True, text=True)
                pulls = [c for c in self.calls() if c.startswith("handoff pull ")]
                if ok:
                    self.assertIn(f"--list --parallel {count} --job {j1}", pulls[0])
                else:
                    self.assertEqual(r.returncode, 1, r.stderr)
                    self.assertIn("USNM_PULL_PARALLEL is a count from 1 to 16", r.stderr)
                    self.assertEqual(pulls, [])
        # The host's bridge.env may also set how many bundles are created at once, from 1 to 16.
        for count, ok in (("0", False), ("17", False), ("x", False), ("16", True), ("8", True)):
            with self.subTest(submit=count):
                if os.path.exists(self.log):
                    os.remove(self.log)
                r = subprocess.run([bridge], cwd=ROOT, env={**env, **units, "USNM_SUBMIT_PARALLEL": count},
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 1, r.stderr)
                calls = [c for c in self.calls() if c.startswith(("submit-bundle ", "handoff pull "))]
                if ok:
                    self.assertIn(f"--parallel {count} --unit {j1}+{j3} --unit {j4}", calls[1])
                else:
                    self.assertIn("USNM_SUBMIT_PARALLEL is a count from 1 to 16", r.stderr)
                    self.assertEqual(calls, [])
        # Sharing the staged scans (#2653) is off unless the host's bridge.env turns it on, and is
        # asked for only where scans are staged.
        with open(bridge) as f:
            text = f.read()
        staged = os.path.join(self.tmp, "handoff-scans")
        os.makedirs(os.path.join(staged, "keep"))
        self.assertIn("/project/handoff-scans", text)
        for share, scans, kept, args in (
                (None, True, "", f"--scans {staged}"), ("0", True, "/kept", f"--scans {staged}"),
                ("1", True, "", f"--scans {staged} --share-scans"), ("1", False, "", ""),
                ("1", False, "/kept", "--share-scans"), ("0", False, "/kept", ""), ("yes", True, "", None)):
            with self.subTest(share=share, scans=scans, kept=kept):
                with open(bridge, "w") as f:
                    f.write(text.replace("/project/handoff-scans", staged) if scans else text)
                if os.path.exists(self.log):
                    os.remove(self.log)
                setting = {"USNM_KEPT_SCANS": kept, **({} if share is None else {"USNM_SHARE_SCANS": share})}
                r = subprocess.run([bridge], cwd=ROOT, env={**env, **units, **setting}, capture_output=True, text=True)
                pulls = [c for c in self.calls() if c.startswith("handoff pull ")]
                if args is None:
                    self.assertEqual(r.returncode, 1, r.stderr)
                    self.assertIn("USNM_SHARE_SCANS is 0 or 1", r.stderr)
                    self.assertEqual(pulls, [])
                else:
                    self.assertEqual(len(pulls), 1, r.stderr)
                    self.assertTrue(pulls[0].strip().endswith(f"--job {j4} {args}".strip()), pulls[0])
        with open(bridge, "w") as f:
            f.write(text)
        # Bundles joined from the originals at download time, off unless bridge.env turns it on.
        for value, asked in ((None, False), ("0", False), ("1", True), ("yes", None)):
            with self.subTest(from_originals=value):
                if os.path.exists(self.log):
                    os.remove(self.log)
                setting = {} if value is None else {"USNM_BUNDLE_FROM_ORIGINALS": value}
                r = subprocess.run([bridge], cwd=ROOT, env={**env, **units, **setting}, capture_output=True, text=True)
                bundles = [c for c in self.calls() if c.startswith("submit-bundle ")]
                if asked is None:
                    self.assertEqual(r.returncode, 1, r.stderr)
                    self.assertIn("USNM_BUNDLE_FROM_ORIGINALS is 0 or 1", r.stderr)
                    self.assertEqual(self.calls(), [])
                else:
                    self.assertEqual(len(bundles), 1, r.stderr)
                    self.assertEqual("--bundle-from-originals" in bundles[0], asked, bundles[0])
        # A step whose pages are all past reserved submits nothing and succeeds.
        if os.path.exists(self.log):
            os.remove(self.log)
        r = subprocess.run([bridge], cwd=ROOT, env={**env, **units, "JOB_UNITS": j2}, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse([c for c in self.calls() if c.startswith("submit-bundle ")])
        # A pull that fails, or reports nothing for a page, submits no unit that holds the page:
        # the units ahead of the silent page go in the one call, and the step then fails.
        for extra, said, submitted in (({"PULL_EXIT": "3"}, "none of its units was submitted", None),
                                       ({"PULL_SILENT": j4}, f"no state for {j4}", f"--unit {j1}+{j3}"),
                                       ({"PULL_SILENT": j1}, f"no state for {j1}", None)):
            with self.subTest(extra=extra):
                if os.path.exists(self.log):
                    os.remove(self.log)
                r = subprocess.run([bridge], cwd=ROOT, env={**env, **units, **extra},
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertIn(said, r.stderr)
                bundles = [c for c in self.calls() if c.startswith("submit-bundle ")]
                if submitted is None:
                    self.assertEqual(bundles, [])
                else:
                    self.assertEqual(len(bundles), 1, bundles)
                    self.assertTrue(bundles[0].endswith(submitted), bundles[0])
        for extra in ({"JOB_UNITS": f"{j1}+{j2}", "JOB_ID": j1}, {"JOB_UNITS": "x"},
                      {"JOB_UNITS": "+".join([j1] * 33)},
                      {"JOB_UNITS": ",".join([j1] * 257)}, {"BUNDLE_APP_VERSION": ""}):
            with self.subTest(extra=extra):
                if os.path.exists(self.log):
                    os.remove(self.log)
                r = subprocess.run([bridge], cwd=ROOT, env={**env, **units, **extra},
                                   capture_output=True, text=True)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertFalse([c for c in self.calls() if c.startswith(("submit-bundle", "handoff pull"))])

    def test_bridge_batches_reject_mixed_or_malformed_input(self):
        j1 = "1" * 64
        bridge, env = self.bridge_copy()
        for extra in ({"BRIDGE_STEP": "submit-remote", "JOB_IDS": j1, "JOB_ID": j1},
                      {"BRIDGE_STEP": "submit-remote", "JOB_IDS": "x"},
                      {"BRIDGE_STEP": "spool-out", "HANDOFF_SPOOLS": f"{j1}=/etc/passwd/..", "JOB_ID": j1},
                      {"BRIDGE_STEP": "spool-out", "HANDOFF_SPOOLS": "nope"}):
            with self.subTest(extra=extra):
                r = subprocess.run([bridge], cwd=ROOT, env={**env, **extra}, capture_output=True, text=True)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertFalse([c for c in self.calls() if c.startswith(("submit ", "handoff put-spool"))])

    def test_bridge_gold_trust_writes_a_line_scope_from_several_campaigns(self):
        # #1621: one fresh campaign root per targeted host, built together into the line scope.
        self.stub("")
        bridge, env = self.bridge_copy()
        share = env["PROJECT_DIR"]
        base = {**env, "BRIDGE_STEP": "gold-trust", "GOLD_CAMPAIGN": "lines8404-h2",
                "GOLD_MAX_CER": "0.08734328574534386", "GOLD_MANIFEST_SHA256": "d" * 64,
                "GOLD_LANGUAGE": "eng", "GOLD_PROFILE": "eng"}
        line = {"GOLD_CAMPAIGNS": "lines8404-h9,lines8404-h10", "GOLD_LINE_SCOPE": "chr/chr_phoenix",
                "GOLD_LINE_EVIDENCE": "#1621 line jobs, report step 3"}
        r = subprocess.run([bridge], cwd=ROOT, env={**base, **line}, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        (call,) = [c for c in self.calls() if c.startswith("gold trust ")]
        for c in ("lines8404-h2", "lines8404-h9", "lines8404-h10"):
            self.assertIn(f"--reports {share}/gold/{c}/out/reports.jsonl", call)
            self.assertIn(f"--outcomes {share}/gold/{c}/out/native-outcomes.jsonl", call)
        self.assertIn("--line-scope chr/chr_phoenix --line-evidence #1621 line jobs, report step 3", call)
        self.assertIn(f"--out {share}/gold/trust.json", call)
        # Without the line variables, the page scope as before.
        os.remove(self.log)
        r = subprocess.run([bridge], cwd=ROOT, env=base, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        (call,) = [c for c in self.calls() if c.startswith("gold trust ")]
        self.assertNotIn("--line-scope", call)
        self.assertEqual(call.count("--reports "), 1)
        for bad in ({"GOLD_LINE_EVIDENCE": "x"}, {"GOLD_LINE_SCOPE": "chr/chr_phoenix"},
                    {"GOLD_LINE_SCOPE": "chr", "GOLD_LINE_EVIDENCE": "x"},
                    {"GOLD_CAMPAIGNS": "lines8404-h2"}, {"GOLD_CAMPAIGNS": "../x"}):
            with self.subTest(bad=bad):
                if os.path.exists(self.log):
                    os.remove(self.log)
                r = subprocess.run([bridge], cwd=ROOT, env={**base, **bad}, capture_output=True, text=True)
                self.assertEqual(r.returncode, 1, r.stderr)
                self.assertFalse([c for c in self.calls() if c.startswith("gold trust")])

    def test_bridge_quality_and_qwen_steps(self):
        share = os.path.join(self.tmp, "share")
        proj = os.path.join(share, "usnmocr")
        os.makedirs(proj)
        open(os.path.join(proj, ".usnm-initialised"), "w").close()
        bridge_copy = os.path.join(self.tmp, "bridge-job.sh")
        lib_path = os.path.join(ROOT, "boinc/images/server/lib.sh")
        with open(BRIDGE_JOB_SCRIPT) as src, open(bridge_copy, "w") as dst:
            dst.write(src.read().replace("/usr/local/lib/usnm-boinc/lib.sh", lib_path))
        os.chmod(bridge_copy, 0o755)
        base = {
            **self.env,
            "KEY_VAULT_NAME": "usnmboinckvprod",
            "DB_HOST": "db.example.org",
            "DB_NAME": "usnmocr",
            "MASTER_HOST": "boinc.usnewsmap.com",
            "PROJECT_DIR": share,
            "QUALITY_CAMPAIGN": "pilot-1",
            "QWEN_CAMPAIGN": "pilot-1",
            "QUALITY_ENGINE_IMAGE": "sha256:" + "0" * 64,
            "QWEN_ENGINE_IMAGE": "sha256:" + "1" * 64,
            "QWEN_ENGINE_LLAMA": "sha256:" + "2" * 64,
            "QWEN_ENGINE_WEIGHTS": "sha256:" + "3" * 64,
        }
        r = subprocess.run(
            [bridge_copy],
            cwd=ROOT,
            env={
                **base,
                "BRIDGE_STEP": "quality-stage",
                "HANDOFF_URL": "https://usnmst.blob.core.windows.net/boinc-handoff",
                "QUALITY_LANGS": "eng,deu",
                "QUALITY_PAGES": "probe:eng:sn83045462_1890-05-03_ed-1_seq-1:dlc_abc_ver01",
            },
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        calls = self.calls()
        self.assertTrue(any("handoff get --from-url https://usnmst.blob.core.windows.net/boinc-handoff --prefix texts" in c for c in calls))
        self.assertTrue(any("quality function-words --lang eng --lang deu" in c for c in calls))
        self.assertTrue(any("quality stage --page probe:eng:sn83045462_1890-05-03_ed-1_seq-1:dlc_abc_ver01" in c for c in calls))

        r = subprocess.run(
            [bridge_copy],
            cwd=ROOT,
            env={**base, "BRIDGE_STEP": "qwen-stage"},
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(
            any(
                "qwen stage --quality-root" in c and "--bundle-size 16" in c
                for c in self.calls()
            )
        )

        for step, expected in [
            ("qwen-benchmark-stage", "qwen benchmark-stage"),
            ("qwen-benchmark-collect", "qwen benchmark-collect"),
        ]:
            r = subprocess.run(
                [bridge_copy], cwd=ROOT,
                env={**base, "BRIDGE_STEP": step, "QWEN_SPOOL": "/spool/v"},
                capture_output=True, text=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(any(expected in c for c in self.calls()))
        self.assertTrue(any("--crops " + share + "/qwen/pilot-1/test/crops.jsonl" in c for c in self.calls()))
        self.assertTrue(any("--out " + share + "/qwen/pilot-1/out" in c for c in self.calls()))

        # #983: an unset QWEN_DOC_IDS adds nothing, so usnm-boinc picks the spelling.
        for step in ("qwen-benchmark-stage",):
            for doc_ids, flag in (("", None), ("legacy", "--doc-ids legacy"), ("sample", "--doc-ids sample")):
                before = len(self.calls())
                r = subprocess.run(
                    [bridge_copy], cwd=ROOT,
                    env={**base, "BRIDGE_STEP": step, **({"QWEN_DOC_IDS": doc_ids} if doc_ids else {})},
                    capture_output=True, text=True,
                )
                self.assertEqual(r.returncode, 0, r.stderr)
                (call,) = self.calls()[before:]
                self.assertIn("qwen benchmark-stage", call)
                if flag is None:
                    self.assertNotIn("--doc-ids", call)
                    self.assertTrue(call.endswith("--max-crops 20"), call)
                else:
                    self.assertTrue(call.endswith("--max-crops 20 " + flag), call)
            before = len(self.calls())
            r = subprocess.run(
                [bridge_copy], cwd=ROOT,
                env={**base, "BRIDGE_STEP": step, "QWEN_DOC_IDS": "benchmark"},
                capture_output=True, text=True,
            )
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("QWEN_DOC_IDS must be legacy or sample", r.stderr)
            self.assertEqual(len(self.calls()), before)

        # #2309: optional reader settings pass through; unset adds nothing (checked above).
        before = len(self.calls())
        r = subprocess.run(
            [bridge_copy], cwd=ROOT,
            env={**base, "BRIDGE_STEP": "qwen-benchmark-stage", "QWEN_PROMPT_VERSION": "3",
                 "QWEN_MODEL": "qwen3-vl-8b-q4km", "QWEN_BUNDLE_SIZE": "16",
                 "QWEN_CROPS_PER_PAGE": "64", "QWEN_UNSCORED": "1"},
            capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        (call,) = self.calls()[before:]
        self.assertTrue(
            call.endswith("--max-crops 20 --prompt-version 3 --model qwen3-vl-8b-q4km --bundle-size 16"
                          " --crops-per-page 64 --unscored"),
            call,
        )
        r = subprocess.run(
            [bridge_copy], cwd=ROOT,
            env={**base, "BRIDGE_STEP": "qwen-benchmark-stage", "QWEN_UNSCORED": "0"},
            capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.calls()[-1].endswith("--max-crops 20"), self.calls()[-1])
        for name, value, message in [
            ("QWEN_PROMPT_VERSION", "0", "QWEN_PROMPT_VERSION must be a positive integer"),
            ("QWEN_PROMPT_VERSION", "3 --unscored", "QWEN_PROMPT_VERSION must be a positive integer"),
            ("QWEN_MODEL", "../weights", "QWEN_MODEL must be 1-32 of [a-z0-9-]"),
            ("QWEN_MODEL", "Qwen3", "QWEN_MODEL must be 1-32 of [a-z0-9-]"),
            ("QWEN_BUNDLE_SIZE", "33", "QWEN_BUNDLE_SIZE must be 1 to 32"),
            ("QWEN_BUNDLE_SIZE", "08", "QWEN_BUNDLE_SIZE must be 1 to 32"),
            ("QWEN_CROPS_PER_PAGE", "65", "QWEN_CROPS_PER_PAGE must be 1 to 64"),
            ("QWEN_CROPS_PER_PAGE", "0", "QWEN_CROPS_PER_PAGE must be 1 to 64"),
            ("QWEN_UNSCORED", "yes", "QWEN_UNSCORED must be 0 or 1"),
        ]:
            before = len(self.calls())
            r = subprocess.run(
                [bridge_copy], cwd=ROOT,
                env={**base, "BRIDGE_STEP": "qwen-benchmark-stage", name: value},
                capture_output=True, text=True,
            )
            self.assertNotEqual(r.returncode, 0, (name, value))
            self.assertIn(message, r.stderr)
            self.assertEqual(len(self.calls()), before, (name, value))

        python_stub = os.path.join(self.tmp, "bin", "python3")
        with open(python_stub, "w") as dst:
            dst.write('#!/usr/bin/env bash\nprintf "prepare %s\\n" "$*" >> "$STUB_LOG"\nexit "${PREP_FAIL:-0}"\n')
        os.chmod(python_stub, 0o755)
        for fail in ("0", "1"):
            before = len(self.calls())
            r = subprocess.run(
                [bridge_copy], cwd=ROOT,
                env={**base, "BRIDGE_STEP": "qwen-benchmark-prepare", "PREP_FAIL": fail},
                capture_output=True, text=True,
            )
            self.assertEqual(r.returncode, int(fail), r.stderr)
            calls = self.calls()[before:]
            self.assertIn("--selection /usr/local/lib/usnm-boinc/gold/selections/transcription-audited-20261015.json", calls[0])
            self.assertIn("--cache " + share + "/gold/build-v1/out", calls[0])
            if fail == "0":
                self.assertIn("qwen benchmark-stage", calls[1])
                self.assertNotIn("submit", " ".join(calls))
            else:
                self.assertEqual(len(calls), 1)
        before = len(self.calls())
        r = subprocess.run(
            [bridge_copy], cwd=ROOT,
            env={**base, "BRIDGE_STEP": "qwen-benchmark-prepare", "QWEN_DOC_IDS": "sample"},
            capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.calls()[before:][1].endswith("--doc-ids sample"))
        before = len(self.calls())
        r = subprocess.run(
            [bridge_copy], cwd=ROOT,
            env={**base, "BRIDGE_STEP": "qwen-benchmark-prepare", "QWEN_DOC_IDS": "bad"},
            capture_output=True, text=True,
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(len(self.calls()), before, "validation fails before any work")

        r = subprocess.run(
            [bridge_copy], cwd=ROOT,
            env={**base, "BRIDGE_STEP": "qwen-benchmark-prepare", "QWEN_SELECTION": "../other"},
            capture_output=True, text=True,
        )
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("invalid reviewed selection", r.stderr)

        r = subprocess.run(
            [bridge_copy],
            cwd=ROOT,
            env={**base, "BRIDGE_STEP": "quality-collect", "QUALITY_SPOOL": "/spool/q", "QWEN_SPOOL": "/spool/v"},
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(any("quality collect --campaign pilot-1" in c for c in self.calls()))

        # #1070: the optional Surya arguments are empty arrays here (no SURYA_CAMPAIGN above),
        # and set when a campaign is given; both must work under `set -u` on bash 3.2.
        before = len(self.calls())
        r = subprocess.run(
            [bridge_copy], cwd=ROOT,
            env={**base, "BRIDGE_STEP": "quality-collect", "QUALITY_SPOOL": "/spool/q",
                 "QWEN_SPOOL": "/spool/v", "SURYA_CAMPAIGN": "pilot-1", "SURYA_SPOOL": "/spool/s"},
            capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        collect = [c for c in self.calls()[before:] if c.startswith("quality collect")]
        self.assertEqual(len(collect), 1, collect)
        self.assertIn("--surya-root " + share + "/surya/pilot-1 --surya-spool /spool/s", collect[0])

        # #2407: a run that uploads its tables keeps them locally too, away from `out`, so it has
        # the coverage record the spool archive step reads.
        before = len(self.calls())
        r = subprocess.run(
            [bridge_copy], cwd=ROOT,
            env={**base, "BRIDGE_STEP": "quality-collect", "QUALITY_SPOOL": "/spool/q",
                 "QWEN_SPOOL": "/spool/w", "QUALITY_CURATED_URL": "/curated"},
            capture_output=True, text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        collect = [c for c in self.calls()[before:] if c.startswith("quality collect")]
        self.assertEqual(len(collect), 1, collect)
        self.assertIn(f"--curated-url /curated --out-dir {share}/quality/pilot-1/curated-out", collect[0])

        # surya-submit reads the database, so it fetches secrets first: stub that out.
        with open(bridge_copy) as src:
            text = src.read()
        lib_line = f". {lib_path}\n"
        self.assertIn(lib_line, text)
        submit_copy = os.path.join(self.tmp, "bridge-job-submit.sh")
        with open(submit_copy, "w") as dst:
            dst.write(text.replace(
                lib_line, lib_line + "fetch_secrets() { :; }\nrender_config() { :; }\nsecrets_present() { return 1; }\n", 1))
        os.chmod(submit_copy, 0o755)
        for extra, expected in [({}, None), ({"SURYA_TARGET_HOST": "7"}, "--target-host 7")]:
            before = len(self.calls())
            r = subprocess.run(
                [submit_copy], cwd=ROOT,
                env={**base, "BRIDGE_STEP": "surya-submit", "SURYA_CAMPAIGN": "pilot-1", **extra},
                capture_output=True, text=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            submit = [c for c in self.calls()[before:] if c.startswith("surya submit")]
            self.assertEqual(len(submit), 1, submit)
            if expected is None:
                self.assertNotIn("--target-host", submit[0])
            else:
                self.assertIn(expected, submit[0])


PVE_BOINC_CT_SCRIPT = os.path.join(HERE, "pve-boinc-ct.sh")


class BoincLockAndPveClient(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        bin_dir = os.path.join(self.tmp, "bin")
        os.mkdir(bin_dir)
        with open(os.path.join(bin_dir, "az"), "w") as f:
            f.write(STUB_AZ)
        os.chmod(os.path.join(bin_dir, "az"), 0o755)
        self.log = os.path.join(self.tmp, "az.log")
        self.lock_dir = os.path.join(self.tmp, "boinc-prod.lock")
        self.env = {
            "PATH": bin_dir + os.pathsep + os.environ["PATH"],
            "HOME": self.tmp,
            "STUB_LOG": self.log,
            "STUB_SUB": SUB,
            "STUB_TEMPLATE": template(),
            "USNM_BOINC_LOCK_DIR": self.lock_dir,
        }

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_refuses_when_live_pid_holds_lock_and_allows_reentrant_owner(self):
        os.mkdir(self.lock_dir)
        with open(os.path.join(self.lock_dir, "pid"), "w") as f:
            f.write(f"{os.getpid()}\n")
        with open(os.path.join(self.lock_dir, "cmd"), "w") as f:
            f.write("provision-boinc.sh --env prod\n")

        r = subprocess.run(
            [SCRIPT, "--env", "prod", "--step", "register-apps"],
            cwd=ROOT,
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, 1)
        self.assertIn("another BOINC operation is already holding", r.stderr)

        r_reentrant = subprocess.run(
            [SCRIPT, "--env", "prod", "--step", "register-apps"],
            cwd=ROOT,
            env={**self.env, "USNM_BOINC_LOCK_OWNER": str(os.getpid())},
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_reentrant.returncode, 0, r_reentrant.stderr)
        self.assertTrue(os.path.isdir(self.lock_dir))

    def test_recovers_stale_dead_pid_lock_and_releases_on_exit(self):
        os.mkdir(self.lock_dir)
        with open(os.path.join(self.lock_dir, "pid"), "w") as f:
            f.write("999999\n")
        r = subprocess.run(
            [SCRIPT, "--env", "prod", "--step", "register-apps"],
            cwd=ROOT,
            env=self.env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(os.path.exists(self.lock_dir))

    def test_pve_boinc_ct_what_if_and_validation(self):
        r = subprocess.run(
            [PVE_BOINC_CT_SCRIPT, "--ctid", "901", "--name", "boinc-volunteer-2", "--what-if"],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("pct create 901", r.stdout)
        self.assertIn("--features nesting=1,keyctl=1", r.stdout)
        self.assertIn("ram_max_pct=90", r.stdout)
        self.assertIn("restarts on failure", r.stdout)
        low = subprocess.run([PVE_BOINC_CT_SCRIPT, "--ctid", "901", "--ram-max-pct", "55", "--what-if"],
                             cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(low.returncode, 0, low.stderr)
        self.assertIn("ram_max_pct=55", low.stdout)

        for bad in (
            ["--ctid", "50", "--what-if"],
            ["--name", "bad_name", "--what-if"],
            ["--max-ncpus-pct", "120", "--what-if"],
            ["--ram-max-pct", "0", "--what-if"],
            ["--ram-max-pct", "101", "--what-if"],
            ["--project-url", "http://insecure.example.org/", "--what-if"],
        ):
            res = subprocess.run([PVE_BOINC_CT_SCRIPT, *bad], cwd=ROOT, capture_output=True, text=True,
                                 env={**os.environ, "CTID": "901"})
            self.assertNotEqual(res.returncode, 0, bad)

        environment = {k: v for k, v in os.environ.items() if k != "CTID"}
        missing = subprocess.run([PVE_BOINC_CT_SCRIPT, "--what-if"], cwd=ROOT, capture_output=True, text=True,
                                 env=environment)
        self.assertEqual(missing.returncode, 1)
        self.assertIn("give --ctid", missing.stderr)


QUALITY_CAMPAIGN_SCRIPT = os.path.join(HERE, "boinc-quality-campaign.py")


class QualityCampaignCli(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_prepare_splits_manifest_into_round_robin_shards(self):
        manifest = Path(self.tmp, "sample.jsonl")
        rows = [{"doc_id": f"sn83045081_1900-01-{i:02d}_ed-1_seq-1", "lang": "deu"} for i in range(1, 11)]
        manifest.write_text("".join(json.dumps(r) + "\n" for r in rows))
        out_dir = Path(self.tmp, "out")
        res = subprocess.run(
            [
                "python3",
                QUALITY_CAMPAIGN_SCRIPT,
                "prepare",
                "--campaign",
                "v1-test",
                "--manifest",
                str(manifest),
                "--out-dir",
                str(out_dir),
                "--count",
                "8",
                "--shards",
                "4",
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("Prepared 8 pages across 4 shards", res.stdout)
        for s in range(4):
            self.assertTrue((out_dir / "shards" / f"shard-s{s}.tar.gz").is_file())


class CrossHostStartGuard(StartBridge):
    # Reuse launcher fixtures; the remote lease is an atomic directory in the
    # private test tree, shared by processes with different host-local locks.
    def setUp(self):
        super().setUp()
        self.remote = Path(self.tmp, "remote")
        self.remote.mkdir()
        self.env["STUB_REMOTE_STATE"] = str(self.remote)
        az = Path(self.tmp, "bin", "az")
        az.write_text("#!/usr/bin/env bash\n" + STUB_HANG + r"""case "$*" in
  "storage blob exists"*)
    if [ -d "$STUB_REMOTE_STATE/blob" ]; then echo true; else echo false; fi
    exit ;;
  "storage blob upload"*)
    printf '%s\n' "$*" >> "$STUB_LOG"
    mkdir "$STUB_REMOTE_STATE/blob" || exit 9
    [ -z "${STUB_UPLOAD_RACE:-}" ]; exit ;;
  "storage blob lease acquire"*)
    printf '%s\n' "$*" >> "$STUB_LOG"
    mkdir "$STUB_REMOTE_STATE/held" 2>/dev/null; exit ;;
  "storage blob lease release"*)
    printf '%s\n' "$*" >> "$STUB_LOG"
    [ -z "${STUB_RELEASE_FAILURE:-}" ] || exit 9
    rmdir "$STUB_REMOTE_STATE/held"; exit ;;
  "stack sub show"*)
    [ -z "${STUB_NO_EXCHANGE:-}" ] || { echo '{}'; exit; } ;;
  "containerapp job update"*)
    [ -z "${STUB_UPDATE_FAILURE:-}" ] || exit 9 ;;
  "containerapp job show"*"provisioningState"*)
    echo "${STUB_PROVISIONING:-Succeeded}"; exit ;;
  "containerapp job execution list"*"[].name"*)
    # The guard's reconciliation listing: counted, and scripted from a given call on.
    printf '%s\n' "$*" >> "$STUB_LOG"
    n=$(( $(cat "$STUB_REMOTE_STATE/lists" 2>/dev/null || echo 0) + 1 )); echo "$n" > "$STUB_REMOTE_STATE/lists"
    if [ -n "${STUB_LIST_FAIL_FROM:-}" ] && [ "$n" -ge "$STUB_LIST_FAIL_FROM" ]; then exit 9; fi
    if [ -n "${STUB_LIST_VISIBLE_FROM:-}" ] && [ "$n" -ge "$STUB_LIST_VISIBLE_FROM" ]; then echo usnm-boinc-bridge-caj-prod-abc12; fi
    exit ;;
  "containerapp job execution list"*)
    if [ -n "${STUB_ACTIVE_VISIBLE:-}" ] && [ -f "$STUB_REMOTE_STATE/started" ]; then
      printf '%s\n' "$*" >> "$STUB_LOG"
      echo usnm-boinc-bridge-caj-prod-abc12
      exit
    fi ;;
  "containerapp job start"*)
    touch "$STUB_REMOTE_STATE/started"
    [ -z "${STUB_START_FAILURE:-}" ] || exit 9
    if [ -n "${STUB_PAUSE_START:-}" ]; then
      touch "$STUB_REMOTE_STATE/starting"
      while [ ! -f "$STUB_REMOTE_STATE/continue" ]; do sleep 0.02; done
    fi ;;
  "containerapp job execution show"*"--query properties.status"*)
    [ -z "${STUB_STATUS_FAILURE:-}" ] || exit 9 ;;
esac
""" + STUB_AZ_BODY)

    def test_cross_host_lease_denies_second_starter_before_template_write(self):
        first = subprocess.Popen(
            [SCRIPT, "--env", "prod", "--step", "register-apps"], cwd=ROOT,
            env={**self.env, "STUB_PAUSE_START": "1"},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            deadline = time.monotonic() + 10
            while not (self.remote / "starting").exists() and time.monotonic() < deadline:
                self.assertIsNone(first.poll(), "first launcher exited before start barrier")
                time.sleep(0.02)
            self.assertTrue((self.remote / "starting").exists())
            second = self.run_script("--step", "submit",
                                     USNM_BOINC_LOCK_DIR=str(Path(self.tmp, "other-host.lock")))
            self.assertEqual(second.returncode, 1, second.stderr)
            self.assertIn("cross-host start guard", second.stderr)
            self.assertEqual(sum(c.startswith("containerapp job update") for c in self.calls()), 1)
            (self.remote / "continue").touch()
            out, err = first.communicate(timeout=10)
            self.assertEqual(first.returncode, 0, err)
            self.assertIn("abc12", out)
            self.assertFalse((self.remote / "held").exists())
            self.assertFalse(Path(self.lock_dir).exists())
        finally:
            if first.poll() is None:
                first.terminate()
                first.communicate(timeout=10)

    def test_busy_remote_lease_refuses_handoff_too(self):
        (self.remote / "blob").mkdir()
        (self.remote / "held").mkdir()
        settings = Path(self.tmp, "settings", "prod")
        settings.mkdir(parents=True)
        (settings / ".env").write_text(
            f'AZURE_SUBSCRIPTION_ID="{SUB}"\nAZURE_RESOURCE_GROUP="rg-prod"\n'
            'BOINC_HANDOFF_JOB="handoff-prod"\n')
        values = dict(AZURE_CLIENT_ID="client", HANDOFF_URL="https://exchangeprod.blob.core.windows.net/boinc-handoff",
                      COSMOS_ENDPOINT="https://cosmos", CURATED_URL="https://curated",
                      REFERENCE_URL="https://reference", OUT_URL="https://out")
        tmpl = json.dumps({"containers": [{"name": "handoff", "env": [
            {"name": k, "value": v} for k, v in values.items()]}]})
        result = self.run_script("--target", "handoff", "--step", "collect",
                                 STUB_TEMPLATE=tmpl, USNM_SETTINGS_HOME=str(settings.parent))
        self.assertEqual(result.returncode, 1)
        self.assertIn("cross-host start guard", result.stderr)
        self.assertFalse(any("job update" in c or "job start" in c for c in self.calls()))

    def test_missing_storage_discovery_fails_closed(self):
        result = self.run_script("--step", "register-apps", STUB_NO_EXCHANGE="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("no OCR_EXCHANGE_ACCOUNT", result.stderr)
        self.assertFalse(any("job update" in c or "job start" in c for c in self.calls()))
        self.assertFalse(Path(self.lock_dir).exists())

    def test_unknown_nonterminal_status_is_checked_before_update(self):
        result = self.run_script("--step", "register-apps", STUB_RUNNING="pending-execution")
        self.assertEqual(result.returncode, 1)
        self.assertIn("still running pending-execution", result.stderr)
        [query] = [c for c in self.calls() if c.startswith("containerapp job execution list")]
        self.assertIn("properties.status!='Succeeded'", query)
        self.assertNotIn("status=='Running'", query)
        self.assertFalse((self.remote / "held").exists())

    def test_ambiguous_update_start_and_failed_readback_release_once_listed(self):
        # A failed update, start or read-back: the job's executions are listed for the settling
        # window; when every listing succeeds, the lease is released (the next launcher sees
        # anything that did start) and the run still fails.
        # The update and start failures leave no execution name; the status and settings
        # failures have one, released once the list shows it.
        for failure in ({"STUB_UPDATE_FAILURE": "1"}, {"STUB_START_FAILURE": "1"},
                        {"STUB_STATUS_FAILURE": "1", "STUB_LIST_VISIBLE_FROM": "1"},
                        {"STUB_EXEC_ENV": '[{"name":"BRIDGE_STEP","value":"wrong"}]', "STUB_LIST_VISIBLE_FROM": "1"}):
            with self.subTest(failure=failure):
                for f in ("started", "lists"):
                    (self.remote / f).unlink(missing_ok=True)
                result = self.run_script("--step", "register-apps", **failure)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("releasing the cross-host lease", result.stderr)
                self.assertNotIn("lease retained", result.stderr)
                self.assertFalse((self.remote / "held").exists())
                self.assertTrue(any(c.startswith("containerapp job execution list") and "[].name" in c
                                    for c in self.calls()))
                self.assertFalse(Path(self.lock_dir).exists())
                self.assertFalse(list(Path(ROOT).glob(".boinc-start-*")))

    def ticking_clock(self):
        # Each `date` call is 10 s later, so the settling window is walked deterministically.
        clock = Path(self.tmp, "bin", "date")
        clock.write_text('#!/usr/bin/env bash\n'
                         'n=$(( $(cat "$STUB_REMOTE_STATE/now" 2>/dev/null || echo 1000) + 10 ))\n'
                         'echo "$n" > "$STUB_REMOTE_STATE/now"; echo "$n"\n')
        clock.chmod(0o755)
        return {"BOINC_START_RECONCILE_SECS": "30", "BOINC_START_RECONCILE_POLL": "0"}

    def reconcile_lists(self):
        f = self.remote / "lists"
        return int(f.read_text()) if f.exists() else 0

    def test_unknown_start_holds_the_lease_for_the_whole_settling_window(self):
        result = self.run_script("--step", "register-apps", STUB_START_FAILURE="1", **self.ticking_clock())
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("releasing the cross-host lease", result.stderr)
        # 30 s at 10 s a tick: listed until the deadline, not released on the first clean list.
        self.assertGreaterEqual(self.reconcile_lists(), 3)
        self.assertFalse((self.remote / "held").exists())

    def test_known_execution_is_released_when_a_later_poll_shows_it(self):
        result = self.run_script("--step", "register-apps", STUB_STATUS_FAILURE="1",
                                 STUB_LIST_VISIBLE_FROM="2", **self.ticking_clock())
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("releasing the cross-host lease", result.stderr)
        self.assertEqual(self.reconcile_lists(), 2)
        self.assertFalse((self.remote / "held").exists())

    def test_a_later_listing_failure_retains_the_lease(self):
        result = self.run_script("--step", "register-apps", STUB_START_FAILURE="1",
                                 STUB_LIST_FAIL_FROM="2", **self.ticking_clock())
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("lease retained", result.stderr)
        self.assertTrue((self.remote / "held").exists())

    def test_template_update_still_in_flight_retains_the_lease(self):
        result = self.run_script("--step", "register-apps", STUB_UPDATE_FAILURE="1",
                                 STUB_PROVISIONING="InProgress", **self.ticking_clock())
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("lease retained", result.stderr)
        self.assertTrue((self.remote / "held").exists())

    def test_known_execution_missing_from_the_list_retains_remote_lease(self):
        result = self.run_script("--step", "register-apps", STUB_STATUS_FAILURE="1")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("lease retained", result.stderr)
        self.assertTrue((self.remote / "held").exists())

    def test_ambiguous_start_retains_remote_lease_when_listing_fails(self):
        result = self.run_script("--step", "register-apps", STUB_START_FAILURE="1",
                                 STUB_LIST_FAIL_FROM="1")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("lease retained", result.stderr)
        self.assertTrue((self.remote / "held").exists())
        self.assertFalse(Path(self.lock_dir).exists())

    def test_simultaneous_marker_creation_is_safe(self):
        result = self.run_script("--step", "register-apps", STUB_UPLOAD_RACE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        [upload] = [c for c in self.calls() if c.startswith("storage blob upload")]
        self.assertIn("--overwrite false", upload)
        self.assertFalse((self.remote / "held").exists())

    def test_unobservable_execution_times_out_without_unlocking(self):
        clock = Path(self.tmp, "bin", "date")
        clock.write_text('#!/usr/bin/env bash\n'
                         'if [ -f "$STUB_REMOTE_STATE/clock" ]; then echo 121; '
                         'else touch "$STUB_REMOTE_STATE/clock"; echo 0; fi\n')
        clock.chmod(0o755)
        result = self.run_script("--step", "register-apps", STUB_EXEC_STATUS="Running")
        self.assertEqual(result.returncode, 1)
        self.assertIn("start visibility is uncertain", result.stderr)
        self.assertIn("lease retained", result.stderr)
        self.assertTrue((self.remote / "held").exists())
        self.assertFalse(Path(self.lock_dir).exists())

    def test_active_execution_is_visible_before_unlocking_without_wait(self):
        result = self.run_script("--step", "register-apps", STUB_EXEC_STATUS="Running",
                                 STUB_ACTIVE_VISIBLE="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        lists = [i for i, c in enumerate(calls) if c.startswith("containerapp job execution list")]
        release = next(i for i, c in enumerate(calls) if c.startswith("storage blob lease release"))
        self.assertEqual(len(lists), 2)
        self.assertLess(lists[-1], release)
        self.assertFalse((self.remote / "held").exists())

    def test_wait_mins_releases_remote_lease_before_status_poll(self):
        result = self.run_script("--step", "register-apps", "--wait-mins", "5")
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        release = next(i for i, c in enumerate(calls) if c.startswith("storage blob lease release"))
        status_polls = [i for i, c in enumerate(calls) if "--query properties.status" in c]
        self.assertEqual(len(status_polls), 2)
        self.assertLess(status_polls[0], release)
        self.assertLess(release, status_polls[1])
        self.assertEqual(sum(c.startswith("storage blob lease release") for c in calls), 1)
        self.assertFalse((self.remote / "held").exists())

    def test_release_failure_is_reported_and_local_mutex_is_cleaned(self):
        result = self.run_script("--step", "register-apps", STUB_RELEASE_FAILURE="1")
        self.assertEqual(result.returncode, 1)
        self.assertIn("lease release failed", result.stderr)
        self.assertTrue((self.remote / "held").exists())
        self.assertFalse(Path(self.lock_dir).exists())

    def lease_calls(self, kind):
        return [c for c in self.calls() if c.startswith(f"storage blob lease {kind}")]

    def test_a_hung_lease_acquire_names_the_blob_and_the_lease_id(self):
        # A timed-out acquire may have taken the lease server-side, so the error says which
        # blob and ID to reconcile. The cleanup does not release a lease it can't know is its own.
        r = self.run_script("--step", "register-apps", timeout=60, BOINC_AZ_WRITE_TIMEOUT="3",
                            STUB_HANG_MATCH="lease acquire")
        self.assertEqual(r.returncode, 1)
        [acquire] = self.lease_calls("acquire")
        lease_id = acquire.split("--proposed-lease-id ")[1].split(" ")[0]
        self.assertIn("timed out acquiring the cross-host start guard", r.stderr)
        self.assertIn("scheduler/starts/usnm-boinc-rg-prod/usnm-boinc-bridge-caj-prod.lock", r.stderr)
        self.assertIn(lease_id, r.stderr)
        self.assertFalse([c for c in self.calls() if "job update" in c or "job start" in c])
        self.assertEqual(self.lease_calls("release"), [])
        self.assertFalse(Path(self.lock_dir).exists())
        self.assert_hung_az_gone(1)

    def test_a_hung_lease_release_is_reported_and_not_retried(self):
        r = self.run_script("--step", "register-apps", timeout=60, BOINC_AZ_WRITE_TIMEOUT="3",
                            STUB_HANG_MATCH="lease release")
        self.assertEqual(r.returncode, 1)
        self.assertIn("lease release failed", r.stderr)
        self.assertIn("reconcile it before another launch", r.stderr)
        self.assertEqual(len(self.lease_calls("release")), 1)
        self.assertTrue((self.remote / "held").exists())
        self.assertFalse(Path(self.lock_dir).exists())
        self.assert_hung_az_gone(1)

    def test_a_hung_job_update_still_in_flight_retains_the_lease(self):
        r = self.run_script("--step", "register-apps", timeout=60, BOINC_AZ_WRITE_TIMEOUT="3",
                            STUB_HANG_MATCH="containerapp job update", STUB_PROVISIONING="InProgress")
        self.assertEqual(r.returncode, 1)
        self.assertIn("lease retained", r.stderr)
        self.assertTrue((self.remote / "held").exists())
        self.assertEqual(len([c for c in self.calls() if c.startswith("containerapp job update")]), 1)
        self.assert_hung_az_gone(1)

    def test_a_hung_job_start_whose_listing_fails_retains_the_lease(self):
        r = self.run_script("--step", "register-apps", timeout=60, BOINC_AZ_WRITE_TIMEOUT="3",
                            STUB_HANG_MATCH="containerapp job start", STUB_LIST_FAIL_FROM="1")
        self.assertEqual(r.returncode, 1)
        self.assertIn("lease retained", r.stderr)
        self.assertTrue((self.remote / "held").exists())
        self.assertEqual(len([c for c in self.calls() if c.startswith("containerapp job start")]), 1)
        self.assert_hung_az_gone(1)

    def test_a_confirm_that_hangs_retains_the_lease(self):
        r = self.run_script("--step", "register-apps", timeout=60, BOINC_AZ_READ_ATTEMPTS="2", **self.HANG_STATUS)
        self.assertEqual(r.returncode, 1)
        self.assertIn("gave up after 2 of 2 attempts", r.stderr)
        self.assertIn("start visibility is uncertain", r.stderr)
        self.assertIn("lease retained", r.stderr)
        self.assertTrue((self.remote / "held").exists())
        self.assertEqual(len(self.status_calls()), 2)
        self.assert_hung_az_gone(2)

    def test_the_confirm_window_bounds_its_retries(self):
        # Three 2-second attempts fit in 6 seconds; the 3-second window leaves room for the
        # first, and for a second one cut short to what is left of the window. Which of the two
        # depends on where in a second the run began, so either is right, and a third is not.
        r = self.run_script("--step", "register-apps", timeout=60, BOINC_START_CONFIRM_SECS="3", **self.HANG_STATUS)
        self.assertEqual(r.returncode, 1)
        self.assertRegex(r.stderr, r"gave up after [12] of 3 attempts")
        calls = len(self.status_calls())
        self.assertIn(calls, (1, 2))
        self.assertTrue((self.remote / "held").exists())
        self.assert_hung_az_gone(calls)

    def test_a_hung_reconcile_read_retains_the_lease_inside_its_window(self):
        # With no settling window, the reconcile's listing gets its one attempt: it hangs,
        # is killed, and the outcome stays unknown.
        r = self.run_script("--step", "register-apps", timeout=60, STUB_START_FAILURE="1",
                            STUB_HANG_MATCH="[].name", BOINC_AZ_READ_TIMEOUT="2")
        self.assertEqual(r.returncode, 1)
        self.assertIn("gave up after 1 of 3 attempts", r.stderr)
        self.assertIn("lease retained", r.stderr)
        self.assertTrue((self.remote / "held").exists())
        self.assertEqual(len([c for c in self.calls() if "[].name" in c]), 1)
        self.assert_hung_az_gone(1)

    def test_controller_lease_is_never_recursively_acquired(self):
        result = self.run_script("--step", "register-apps")
        self.assertEqual(result.returncode, 0, result.stderr)
        lease_calls = [c for c in self.calls() if c.startswith("storage blob lease")]
        self.assertEqual(len(lease_calls), 2)
        self.assertTrue(all("scheduler/starts/" in c for c in lease_calls))
        self.assertFalse(any("scheduler/controller.lock" in c for c in lease_calls))
        self.assertIn("--lease-duration -1", lease_calls[0])
        self.assertFalse(list(Path(ROOT).glob(".boinc-start-*")))


class BoundedAz(unittest.TestCase):
    """scripts/lib/bounded-az.sh on its own, with a shell function standing in for baz."""

    # A hung call, as in STUB_HANG: a shell with a sleep under it, their pids written to $PIDS.
    HANG = 'hang() { bash -c \'echo $$ >> "$0"; sleep 600 & echo $! >> "$0"; wait\' "$PIDS" & wait; }\n'
    # Calls counted in $COUNT, one line each.
    COUNTED = 'baz() { echo "$*" >> "$COUNT"; '

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.pids = os.path.join(self.tmp, "pids")
        self.count = os.path.join(self.tmp, "count")

    def tearDown(self):
        for pid in self.hung_pids():
            if pid_alive(pid) and "sleep 600" in process_command(pid):
                os.kill(pid, signal.SIGKILL)
        shutil.rmtree(self.tmp)

    def hung_pids(self):
        return [int(p) for p in Path(self.pids).read_text().split()] if os.path.exists(self.pids) else []

    def calls(self):
        return Path(self.count).read_text().splitlines() if os.path.exists(self.count) else []

    def run_bash(self, body, **env):
        script = "set -euo pipefail\n. scripts/lib/bounded-az.sh\n" + body
        return subprocess.run(["bash", "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=60,
                              env={**os.environ, "PIDS": self.pids, "COUNT": self.count,
                                   "BOINC_AZ_READ_BACKOFF": "0", **env})

    def test_the_deadline_kills_the_whole_process_group(self):
        start = time.monotonic()
        r = self.run_bash(self.HANG + 'rc=0; run_before_deadline $((SECONDS + 2)) hang || rc=$?; echo "rc=$rc"')
        self.assertEqual(r.stdout, "rc=124\n", r.stderr)
        self.assertLess(time.monotonic() - start, 20)
        pids = self.hung_pids()
        self.assertEqual(len(pids), 2)
        self.assertEqual([p for p in pids if pid_alive(p)], [])

    def test_a_deadline_already_past_runs_nothing(self):
        r = self.run_bash(self.COUNTED + 'true; }\nrc=0; run_before_deadline $SECONDS baz x || rc=$?; echo "rc=$rc"')
        self.assertEqual(r.stdout, "rc=124\n", r.stderr)
        self.assertEqual(self.calls(), [])

    def test_only_the_attempt_that_succeeds_prints(self):
        r = self.run_bash(self.COUNTED + 'if [ $(($(wc -l < "$COUNT"))) -lt 3 ]; then echo "partial"; return 7; fi; echo complete; }\n'
                          'out=$(baz_ro group show --name x); echo "out=[$out]"')
        self.assertEqual(r.stdout, "out=[complete]\n", r.stderr)
        self.assertEqual(len(self.calls()), 3)
        self.assertEqual(r.stderr.count("az group show failed (exit 7) (attempt"), 2)

    def test_a_read_gives_up_with_the_last_status(self):
        r = self.run_bash(self.COUNTED + 'return 7; }\nrc=0; baz_ro group show || rc=$?; echo "rc=$rc"')
        self.assertEqual(r.stdout, "rc=7\n", r.stderr)
        self.assertEqual(len(self.calls()), 3)
        self.assertIn("gave up after 3 of 3 attempts", r.stderr)

    def test_a_hung_read_is_killed_with_its_children_and_retried(self):
        r = self.run_bash(self.HANG + self.COUNTED + 'if [ $(($(wc -l < "$COUNT"))) -lt 2 ]; then hang; fi; echo up; }\n'
                          'baz_ro group show', BOINC_AZ_READ_TIMEOUT="2")
        self.assertEqual(r.stdout, "up\n", r.stderr)
        self.assertIn("az group show timed out after 2s and was killed (attempt 1 of 3); retrying", r.stderr)
        self.assertEqual(len(self.calls()), 2)
        self.assertEqual([p for p in self.hung_pids() if pid_alive(p)], [])
        self.assertEqual(len(self.hung_pids()), 2)

    def test_a_window_ends_the_retries(self):
        r = self.run_bash(self.COUNTED + 'return 7; }\n'
                          'rc=0; BAZ_RO_UNTIL=$SECONDS baz_ro group show || rc=$?; echo "rc=$rc"')
        self.assertEqual(r.stdout, "rc=7\n", r.stderr)
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("gave up after 1 of 3 attempts", r.stderr)
        Path(self.count).unlink()
        r = self.run_bash(self.COUNTED + 'return 7; }\n'
                          'rc=0; BAZ_RO_UNTIL=$((SECONDS + 60)) baz_ro group show || rc=$?; echo "rc=$rc"')
        self.assertEqual(len(self.calls()), 3)

    def test_the_first_attempt_gets_a_chance_even_in_an_exhausted_window(self):
        # A window that has run out (the reconcile with no settling time) still reads once: the
        # first attempt gets at least ten seconds, here for a call that takes two.
        r = self.run_bash(self.COUNTED + 'sleep 2; echo up; }\nBAZ_RO_UNTIL=$SECONDS baz_ro group show')
        self.assertEqual(r.stdout, "up\n", r.stderr)
        self.assertEqual(len(self.calls()), 1)

    def test_a_change_runs_once_and_a_timeout_says_so(self):
        r = self.run_bash(self.COUNTED + 'return 3; }\nrc=0; baz_mut group delete || rc=$?; echo "rc=$rc"')
        self.assertEqual(r.stdout, "rc=3\n", r.stderr)
        self.assertEqual(len(self.calls()), 1)
        Path(self.count).unlink()
        r = self.run_bash(self.HANG + self.COUNTED + 'hang; }\nrc=0; baz_mut group delete --name x || rc=$?; echo "rc=$rc"',
                          BOINC_AZ_WRITE_TIMEOUT="3")
        self.assertEqual(r.stdout, "rc=124\n", r.stderr)
        self.assertEqual(len(self.calls()), 1)
        self.assertIn("az group delete timed out after 3s and was killed; it is not retried", r.stderr)
        self.assertNotIn("--name", r.stderr)
        self.assertEqual([p for p in self.hung_pids() if pid_alive(p)], [])

    def test_a_bad_setting_is_refused_before_anything_runs(self):
        for name, value in (("BOINC_AZ_READ_TIMEOUT", "soon"), ("BOINC_AZ_READ_TIMEOUT", "0"),
                            ("BOINC_AZ_READ_ATTEMPTS", "0"), ("BOINC_AZ_READ_BACKOFF", "-1")):
            with self.subTest(name=name, value=value):
                r = self.run_bash(self.COUNTED + 'true; }\nrc=0; baz_ro group show || rc=$?; echo "rc=$rc"', **{name: value})
                self.assertEqual(r.stdout, "rc=1\n", r.stderr)
                self.assertIn(f"{name} must be a whole number of seconds", r.stderr)
        r = self.run_bash(self.COUNTED + 'true; }\nrc=0; baz_mut group delete || rc=$?; echo "rc=$rc"',
                          BOINC_AZ_WRITE_TIMEOUT="soon")
        self.assertEqual(r.stdout, "rc=1\n", r.stderr)
        self.assertEqual(self.calls(), [])


if __name__ == "__main__":
    unittest.main()
