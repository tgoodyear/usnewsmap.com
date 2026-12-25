"""Hermetic on-prem lifecycle, reviewed promotion and interrupted retry tests."""
import argparse
import fcntl
import hashlib
import io
import json
import os
import tempfile
from pathlib import Path
import shutil
import subprocess
import sys
import time
import unittest
from unittest.mock import Mock, mock_open, patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bootstrap_pipeline as pipeline
import onprem_pipeline as onprem
import onprem_artifacts as artifacts


def manifest(kind="container"):
    return dict(schema=1, env="dev", host="fixture.example", ct="230",
                source_commit="a" * 40,
                release=dict(app="usnm_ocr", version="1.0", platform="x86_64-pc-linux-gnu",
                             plan_class="docker", kind=kind),
                images={**{k: "sha256:" + str(i) * 64 for i, k in enumerate(("base", "bin", "server", "bridge"), 1)},
                        "worker": "ghcr.io/tgoodyear/usnm-boinc-worker@sha256:" + "c" * 64},
                worker=dict(source_commit="b" * 40, run=123, attempt=1, receipt_sha256="d" * 64))


class OnpremTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix="onprem-test-")).resolve()
        self.addCleanup(shutil.rmtree, self.directory)
        self.acceptance = self.directory / "client.json"
        self.acceptance.write_text(json.dumps({"client": {"mode": "existing"}}))
        self.config_path = self.directory / "config.json"
        self.config = dict(env="dev", app="usnm_ocr", version="1.0", platform="x86_64-pc-linux-gnu",
                           plan_class="docker", signing_host="signer.example", acceptance_config=str(self.acceptance))
        self.config_path.write_text(json.dumps(self.config))
        self.args = argparse.Namespace(state_dir=self.directory, dry_run=False, approve_retry=None,
                                       onprem_host="fixture.example", onprem_ct="230", authorize_runtime_install=True)
        self.config, identity = onprem.load_onprem(self.config_path, self.args)
        self.p = onprem.OnpremPipeline(self.args, self.config, identity, Mock(return_value=""))

    def test_target_identity_and_binary_bytes_bound_to_resume(self):
        _, first = onprem.load_onprem(self.config_path, self.args)
        self.args.onprem_ct = "231"
        _, second = onprem.load_onprem(self.config_path, self.args)
        self.assertNotEqual(first, second)
        self.args.onprem_ct = "--bad"
        with self.assertRaises(pipeline.PipelineError):
            onprem.load_onprem(self.config_path, self.args)
        binary = self.directory / "binary"
        binary.write_bytes(b"native")
        self.args.onprem_ct = "230"
        config = {k: v for k, v in self.config.items() if k not in ("onprem_host", "onprem_ct")}
        config.update(app="usnm_quality", plan_class="", kind="native", binary=str(binary),
                      binary_sha256=hashlib.sha256(b"native").hexdigest(), binary_source="a" * 40)
        self.config_path.write_text(json.dumps(config))
        loaded, _ = onprem.load_onprem(self.config_path, self.args)
        self.assertEqual(loaded["kind"], "native")
        binary.write_bytes(b"replaced")
        with self.assertRaisesRegex(pipeline.PipelineError, "checksum"):
            onprem.load_onprem(self.config_path, self.args)

    def test_native_missing_qwen_payload_fails_before_lifecycle(self):
        config = dict(self.config, kind="native", app="usnm_qwen", plan_class="mt",
                      binary=str(self.config_path), binary_sha256=hashlib.sha256(self.config_path.read_bytes()).hexdigest(),
                      binary_source="a" * 40)
        with self.assertRaisesRegex(pipeline.PipelineError, "required reviewed extra-file"):
            onprem.verify_binary(config)

    def test_six_gb_release_requires_reviewed_vulkan_payload_and_linux_platform(self):
        binary = self.directory / "binary"
        binary.write_bytes(b"native fixture")
        entry = dict(path=str(binary), sha256=hashlib.sha256(binary.read_bytes()).hexdigest(),
                     source_commit="a" * 40)
        extras = {name: dict(entry) for name in
                  ("llama-server", "llama.lock", "weights.lock", "libggml.so", "libggml-base.so", "libggml-vulkan.so")}
        for plan_class in ("nvidia_vulkan_6gb_8b", "nvidia_vulkan_2b"):
            with self.subTest(plan_class=plan_class):
                config = {key: value for key, value in self.config.items() if key not in ("onprem_host", "onprem_ct")}
                config.update(kind="native", app="usnm_qwen", plan_class=plan_class,
                              binary=str(binary), binary_sha256=entry["sha256"], binary_source=entry["source_commit"],
                              extra_files=extras)
                self.config_path.write_text(json.dumps(config))
                loaded, _ = onprem.load_onprem(self.config_path, self.args)
                self.assertEqual(loaded["plan_class"], plan_class)
                for missing in extras:
                    with self.subTest(missing=missing), self.assertRaisesRegex(pipeline.PipelineError, "required reviewed extra-file"):
                        onprem.verify_binary(dict(config, extra_files={key: value for key, value in extras.items() if key != missing}))
                config["platform"] = "windows_x86_64"
                self.config_path.write_text(json.dumps(config))
                with self.assertRaisesRegex(pipeline.PipelineError, "unsupported native"):
                    onprem.load_onprem(self.config_path, self.args)

    def test_real_signer_manifest_gate_overrides_azure_and_rejects_other_release(self):
        text = (pipeline.ROOT / "boinc/scripts/boinc-app-release.sh").read_text()
        block = 'if [ -n "$ONPREM_MANIFEST$ARTIFACT_RECEIPT" ]; then' + text.split(
            'if [ -n "$ONPREM_MANIFEST$ARTIFACT_RECEIPT" ]; then', 1)[1].split(
                '[ -z "$(git status --porcelain -- "$BOINC_SETTINGS")"', 1)[0]
        path = self.directory / "manifest.json"
        path.write_text(json.dumps(manifest()))
        env = dict(os.environ, ONPREM_MANIFEST=str(path), ARTIFACT_RECEIPT=str(self.directory / "signed.json"),
                   SERVER_MODE="onprem", PREPARE_ONLY="true", ENV_NAME="dev", ONPREM_HOST="fixture.example",
                   ONPREM_CT="230", APP="usnm_ocr", VERSION="1.0", PLATFORM="x86_64-pc-linux-gnu",
                   PLAN_CLASS="docker", KIND="container", WORKER_IMAGE=manifest()["images"]["worker"],
                   BINARY="", SERVER_IMAGE="old.azurecr.io/image@sha256:" + "f" * 64)
        shell = 'set -euo pipefail\ndie() { echo "$*" >&2; exit 1; }\ngit() { :; }\nEXTRA_FILES=()\n'
        result = subprocess.run(["bash", "-c", shell + block + '\necho "$SERVER_IMAGE"'], cwd=pipeline.ROOT,
                                env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), manifest()["images"]["bridge"])
        env["VERSION"] = "2.0"
        result = subprocess.run(["bash", "-c", shell + block], cwd=pipeline.ROOT,
                                env=env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("manifest does not match", result.stderr)

    def test_real_signer_writes_versioned_immutable_receipt_without_publication(self):
        text = (pipeline.ROOT / "boinc/scripts/boinc-app-release.sh").read_text()
        marker = '    if [ -n "$ARTIFACT_RECEIPT" ]; then'
        block = marker + text.split(marker, 1)[1].split('    echo "prepared signed', 1)[0]
        receipt = self.directory / "signed.json"
        result = subprocess.run(["bash", "-c", "set -euo pipefail\n" + block],
                                env=dict(os.environ, ARTIFACT_RECEIPT=str(receipt), appver_image="sha256:" + "e" * 64,
                                         sha="a" * 40, SERVER_IMAGE=manifest()["images"]["bridge"]),
                                cwd=pipeline.ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(receipt.read_text()), dict(schema=1, image="sha256:" + "e" * 64,
                         source_commit="a" * 40, server_image=manifest()["images"]["bridge"]))
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)

    def test_isolated_signer_receives_local_public_runtime_without_azure_fallback(self):
        text = (pipeline.ROOT / "boinc/scripts/boinc-app-release.sh").read_text()
        marker = 'if [ -n "$ONPREM_MANIFEST" ]; then\n  # Transfer'
        block = marker + text.split(marker, 1)[1].split('git archive --format=tar HEAD boinc/scripts/install.py', 1)[0]
        transfer = self.directory / "public-image"
        shell = """set -euo pipefail
die() { echo "$*" >&2; exit 1; }
baz() { exit 99; }
onprem_ct() { printf '%s' "$*"; }
ssh_host() {
  case "$*" in
    "podman load"*) cat > "$TRANSFER" ;;
    "podman image exists"*) ;;
    *) exit 98 ;;
  esac
}
"""
        result = subprocess.run(["bash", "-c", shell + block], cwd=pipeline.ROOT,
                                env=dict(os.environ, ONPREM_MANIFEST="reviewed.json", TRANSFER=str(transfer),
                                         SERVER_IMAGE=manifest()["images"]["bridge"]),
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(transfer.read_text(), "podman save '" + manifest()["images"]["bridge"] + "'")

    def test_native_private_stage_rejects_rebuilt_binary_or_auxiliary_before_transfer(self):
        text = (pipeline.ROOT / "boinc/scripts/boinc-app-release.sh").read_text()
        marker = 'if [ -n "$ONPREM_MANIFEST" ] && [ "$KIND" = native ]; then'
        block = marker + text.split(marker, 1)[1].split("# --- 2. Stage", 1)[0]
        work = self.directory / "stage"
        (work / "extra").mkdir(parents=True)
        binary = work / "binary_payload"
        binary.write_bytes(b"approved native")
        extra = work / "extra/llama-server"
        extra.write_bytes(b"approved helper")
        path = self.directory / "native-manifest.json"
        path.write_text(json.dumps({"worker": {
            "sha256": hashlib.sha256(binary.read_bytes()).hexdigest(),
            "extra_files": {"llama-server": {"sha256": hashlib.sha256(extra.read_bytes()).hexdigest()}}}}))
        shell = 'set -euo pipefail\ndie() { echo "$*" >&2; exit 1; }\n'
        env = dict(os.environ, ONPREM_MANIFEST=str(path), KIND="native", work=str(work), binary_name="binary_payload")
        def verify():
            return subprocess.run(["bash", "-c", shell + block], cwd=pipeline.ROOT, env=env, capture_output=True, text=True)
        self.assertEqual(verify().returncode, 0)
        for changed in (binary, extra):
            old = changed.read_bytes()
            changed.write_bytes(b"concurrent rebuild")
            result = verify()
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("nothing transferred or signed", result.stderr)
            changed.write_bytes(old)

    def test_startup_wait_tolerates_absent_or_old_container_but_is_bounded(self):
        with patch.object(artifacts, "verify_runtime", side_effect=[ValueError("not created"), ValueError("old"), None]) as verify, patch.object(
                artifacts.time, "sleep") as sleep:
            artifacts.wait_for_runtime(manifest(), self.directory)
        self.assertEqual(verify.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        with patch.object(artifacts, "verify_runtime", side_effect=ValueError("wrong image")), patch.object(
                artifacts.time, "monotonic", side_effect=[0, 181]), patch.object(artifacts.time, "sleep") as sleep:
            with self.assertRaisesRegex(ValueError, "wrong image"):
                artifacts.wait_for_runtime(manifest(), self.directory)
        sleep.assert_not_called()

    def test_systemd_job_reconciliation_keeps_waiting_on_pending_or_unknown_job(self):
        with patch.object(artifacts, "call", side_effect=["123", OSError("connection lost"), ""]), patch.object(
                artifacts.time, "sleep") as sleep:
            artifacts.wait_for_jobs()
        self.assertEqual(sleep.call_count, 2)

    @staticmethod
    def alive(pid):
        """Whether pid is a running process: a zombie that nothing has reaped yet is not."""
        try:
            os.kill(pid, 0)
            return Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0] != "Z"
        except ProcessLookupError:
            return False
        except OSError:  # no /proc here, and the process exists
            return True

    def test_supervisor_keeps_exclusion_after_outer_helper_is_killed(self):
        program = self.directory / "child.py"
        ready, release = self.directory / "ready", self.directory / "release"
        program.write_text(f"""import argparse, os, time
from pathlib import Path
parser = argparse.ArgumentParser()
parser.add_argument('--operation')
parser.add_argument('--payload')
parser.add_argument('--lock-fd', type=int)
args = parser.parse_args()
# The pid is written whole or not at all, so a reader never sees an empty file. The loop ends
# when the test directory is gone, and after two minutes in any case: an orphan that waits for
# a release that was deleted with the directory would hold the test runner's output pipe open
# for as long as it lives.
staged = Path({str(ready)!r}).with_suffix('.tmp')
staged.write_text(str(os.getpid()))
os.replace(staged, {str(ready)!r})
deadline = time.monotonic() + 120
while not Path({str(release)!r}).exists():
    if not staged.parent.exists() or time.monotonic() > deadline:
        raise SystemExit(3)
    time.sleep(.01)
os.close(args.lock_fd)
""")
        lock_path = self.directory / "operation.lock"
        wrapper = self.directory / "outer.py"
        wrapper.write_text(f"""import argparse, fcntl, sys
sys.path.insert(0, {str(Path(artifacts.__file__).parent)!r})
import onprem_artifacts as artifacts
with open({str(lock_path)!r}, 'a') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    artifacts.supervise(argparse.Namespace(operation='verify', payload='{{}}'), lock, {str(program)!r})
""")
        process = subprocess.Popen([sys.executable, str(wrapper)], cwd=self.directory)
        child = None
        try:
            deadline = time.monotonic() + 5
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(ready.exists())
            child = int(ready.read_text())
            process.kill()
            process.wait(timeout=5)
            with lock_path.open("a") as lock:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                release.write_text("finished")
                deadline = time.monotonic() + 5
                while True:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            self.fail("completed operation did not release exclusion")
                        time.sleep(.01)
        finally:
            release.write_text("finished")
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            if child is None and ready.exists():
                child = int(ready.read_text())
            if child is not None:
                # The supervised child runs in its own session, so killing the outer process does
                # not reach it. It holds this process's output pipe until it exits, so wait for it
                # and end it if it does not.
                deadline = time.monotonic() + 10
                while self.alive(child):
                    if time.monotonic() > deadline:
                        os.kill(child, 9)
                        break
                    time.sleep(.02)

    def test_ephemeral_azure_client_rejected_before_resource_operations(self):
        self.acceptance.write_text('{"client":{"mode":"ephemeral"}}')
        with self.assertRaisesRegex(pipeline.PipelineError, "independent existing"):
            onprem.load_onprem(self.config_path, self.args)

    def test_preflight_requires_install_authorization_and_never_uses_azure_mode(self):
        self.args.authorize_runtime_install = False
        with patch.object(pipeline.Pipeline, "preflight"):
            with self.assertRaisesRegex(pipeline.PipelineError, "authorize-runtime-install"):
                self.p.preflight()
        self.assertIn("onprem-", self.p.settings)

    def test_interrupted_process_reload_requires_exact_reconciled_phase(self):
        self.p.state.update(active="runtime", status="running", done=list(pipeline.PHASES[:4]))
        self.p.save()
        resumed = onprem.OnpremPipeline(self.args, self.config, self.p.identity, Mock(return_value=""))
        with patch.object(resumed, "preflight"), patch.object(resumed, "receipt"), patch.object(resumed, "phase") as phase:
            with self.assertRaisesRegex(pipeline.PipelineError, "approve-retry"):
                resumed.execute()
            phase.assert_not_called()
            self.args.approve_retry = "runtime"
            self.assertTrue(resumed.execute()["complete"])
        self.assertEqual([call.args[0] for call in phase.call_args_list], list(pipeline.PHASES[4:]))

    def test_busy_step_lock_blocks_phase_and_rerun_resumes_without_retry_approval(self):
        self.p.run.side_effect = pipeline.CommandFailed("ssh", 1)
        with self.assertRaises(pipeline.CommandFailed):
            self.p.remote(self.directory, "verify", manifest())
        self.p.state.update(done=list(pipeline.PHASES[:4]))
        self.p.save()
        self.p.run.side_effect = [pipeline.CommandFailed("ssh", 75), '{"installed": "bridge", "cohort_pin": "absent"}']
        with patch.object(pipeline, "PHASES", pipeline.PHASES[:5]), patch.object(self.p, "preflight"), \
                patch.object(self.p, "receipt"), patch.object(self.p, "workspace", return_value=self.directory), \
                patch.object(self.p, "assert_reviewed"), patch.object(self.p, "candidate", return_value=manifest()), \
                patch.object(self.p, "remove_staging", return_value="removed"):
            with self.assertRaisesRegex(pipeline.Blocked, "install did not start"):
                self.p.execute()
            self.assertEqual((self.p.state["active"], self.p.state["status"]), ("runtime", "blocked"))
            self.assertTrue(self.p.execute()["complete"])
        self.assertEqual(self.p.state["done"], list(pipeline.PHASES[:5]))
        self.assertEqual(self.p.run.call_count, 3)

    def test_publication_refused_at_the_step_lock_retries_once_approved(self):
        # The step runner ends with status 1 when the lock is still held after its wait. That is
        # the same status as a publication that failed part way, so the phase is ambiguous.
        self.p.state.update(done=list(pipeline.PHASES[:7]))
        self.p.save()
        candidate = manifest()
        candidate["images"]["appver"] = "sha256:" + "e" * 64
        commands = []
        outcomes = [pipeline.CommandFailed("ssh", 1), ""]
        def ct(command, **limits):
            commands.append(command)
            if "--target publish" in command:
                outcome = outcomes.pop(0)
                if isinstance(outcome, Exception):
                    raise outcome
            return ""
        with patch.object(pipeline, "PHASES", pipeline.PHASES[:8]), patch.object(self.p, "preflight"), \
                patch.object(self.p, "receipt"), patch.object(self.p, "workspace", return_value=self.directory), \
                patch.object(self.p, "assert_reviewed"), patch.object(self.p, "candidate", return_value=candidate), \
                patch.object(self.p, "remote", return_value={}) as remote, patch.object(self.p, "ct", side_effect=ct), \
                patch.object(self.p, "remove_staging", return_value="removed"):
            with self.assertRaises(pipeline.CommandFailed):
                self.p.execute()
            self.assertEqual((self.p.state["active"], self.p.state["status"]), ("publish", "failed"))
            self.assertNotIn("publish", self.p.state["done"])
            # A reloaded run does not publish again on its own, and no other phase's approval counts.
            resumed = onprem.OnpremPipeline(self.args, self.config, self.p.identity, Mock(return_value=""))
            for approval in (None, "runtime", "acceptance"):
                self.args.approve_retry = approval
                with patch.object(resumed, "preflight"), patch.object(resumed, "phase") as phase:
                    with self.assertRaisesRegex(pipeline.PipelineError, "explicit --approve-retry"):
                        resumed.execute()
                    phase.assert_not_called()
            self.assertEqual(len(commands), 1)
            self.args.approve_retry = "publish"
            self.assertTrue(self.p.execute()["complete"])
            # The approval was for that one attempt: a completed run publishes nothing more.
            self.assertTrue(self.p.execute()["complete"])
        self.assertEqual(self.p.state["done"], list(pipeline.PHASES[:8]))
        self.assertEqual(len(commands), 2)
        self.assertEqual(commands[0], commands[1])
        # Each attempt reads the installed runtime back before it asks for the lock again.
        self.assertEqual([call.args[1] for call in remote.call_args_list], ["verify", "verify"])

    def test_completed_run_removes_its_staging_directory_once(self):
        self.p.state.update(done=list(pipeline.PHASES))
        self.p.save()
        staging = "/root/.usnm-bootstrap-" + self.p.state["id"]
        self.assertEqual(self.p.remote_directory, staging)
        with patch.object(self.p, "preflight"), patch.object(self.p, "receipt"), \
                patch.object(self.p, "ct", return_value="") as ct:
            self.assertEqual(self.p.execute(), {"complete": True, "staging": "removed",
                                                "evidence": str(self.directory / "acceptance.json")})
            self.assertEqual(self.p.execute()["staging"], "removed")
        ct.assert_called_once_with("rm -rf -- " + staging, timeout=300)
        self.assertEqual(json.loads(self.p.path.read_text())["staging"], "removed")

    def test_staging_directory_stays_until_the_run_is_complete(self):
        self.p.state.update(done=list(pipeline.PHASES[:8]))
        self.p.save()
        with patch.object(self.p, "preflight"), patch.object(self.p, "ct") as ct, \
                patch.object(self.p, "phase", side_effect=pipeline.Blocked("waiting")):
            with self.assertRaises(pipeline.Blocked):
                self.p.execute()
        ct.assert_not_called()
        self.assertNotIn("staging", self.p.state)
        self.args.dry_run = True
        with patch.object(self.p, "preflight"), patch.object(self.p, "ct") as ct:
            self.assertNotIn("staging", self.p.execute())
        ct.assert_not_called()

    def test_failed_staging_removal_leaves_the_run_complete_and_is_tried_again(self):
        self.p.state.update(done=list(pipeline.PHASES))
        self.p.save()
        for failure in (pipeline.CommandFailed("ssh", 255), subprocess.TimeoutExpired("ssh", 300)):
            with patch.object(self.p, "preflight"), patch.object(self.p, "receipt"), \
                    patch.object(self.p, "ct", side_effect=failure), \
                    patch.object(onprem.sys, "stderr", new_callable=io.StringIO) as stderr:
                result = self.p.execute()
            self.assertEqual((result["complete"], result["staging"]), (True, "left"))
            self.assertIn("was not removed", stderr.getvalue())
            self.assertEqual(json.loads(self.p.path.read_text())["staging"], "left")
        with patch.object(self.p, "preflight"), patch.object(self.p, "receipt"), \
                patch.object(self.p, "ct", return_value="") as ct:
            self.assertEqual(self.p.execute()["staging"], "removed")
        ct.assert_called_once()

    def test_staging_removal_refuses_a_path_this_pipeline_did_not_name(self):
        self.p.state.update(done=list(pipeline.PHASES))
        for path in ("/root/.usnm-bootstrap-", "/root/.usnm-bootstrap-" + "a" * 32 + "/..", "/root", "/"):
            self.p.remote_directory = path
            with patch.object(self.p, "ct") as ct, patch.object(onprem.sys, "stderr", new_callable=io.StringIO):
                self.assertEqual(self.p.remove_staging(), "left")
            ct.assert_not_called()

    def test_busy_step_lock_exits_75_before_the_operation_starts(self):
        argv = ["onprem_artifacts.py", "--operation", "install", "--payload", "{}"]
        with patch.object(artifacts.sys, "argv", argv), patch("builtins.open", mock_open()), \
                patch.object(artifacts, "supervise") as supervise, \
                patch.object(artifacts.sys, "stderr", new_callable=io.StringIO):
            with patch.object(artifacts.fcntl, "flock", side_effect=BlockingIOError):
                self.assertEqual(artifacts.main(), 75)
            with patch.object(artifacts.fcntl, "flock", side_effect=PermissionError):
                with self.assertRaises(PermissionError):
                    artifacts.main()
        supervise.assert_not_called()

    def test_manifest_rejects_azure_tags_missing_worker_and_changed_provenance(self):
        for edit in (lambda v: v["images"].update(bridge="registry.azurecr.io/image@sha256:" + "a" * 64),
                     lambda v: v["images"].update(server="localhost/server:latest"),
                     lambda v: v.update(worker=None),
                     lambda v: v["worker"].update(attempt=0)):
            value = manifest()
            edit(value)
            with self.assertRaises((ValueError, TypeError)):
                artifacts.validate(value)

    def test_installer_preserves_host_settings_and_reconciles_restart_failure(self):
        conf = self.directory / "etc"
        conf.mkdir()
        env = conf / "server.env"
        old = "SERVER_IMAGE=sha256:" + "f" * 64 + "\nOTHER=preserved\n"
        env.write_text(old)
        value = manifest()
        with patch.object(artifacts, "inspect"), patch.object(artifacts, "verify_runtime") as verify, patch.object(
                artifacts, "call", side_effect=RuntimeError("restart lost")):
            with self.assertRaises(RuntimeError):
                artifacts.install(value, conf)
            verify.assert_not_called()
        self.assertEqual(env.read_text(), "SERVER_IMAGE=" + value["images"]["bridge"] + "\nOTHER=preserved\n")
        self.assertEqual((conf / ("server.env.before-" + value["source_commit"])).read_text(), old)
        with patch.object(artifacts, "inspect"), patch.object(artifacts, "verify_runtime") as verify, patch.object(artifacts, "call") as call:
            artifacts.install(value, conf)
        call.assert_called_once_with("systemctl", "restart", "usnm-boinc-server.service", timeout=300)
        verify.assert_called_once_with(value, conf)

    def cohort_fixture(self, before):
        conf = self.directory / ("etc-" + uuid.uuid4().hex)
        conf.mkdir()
        (conf / "server.env").write_text("SERVER_IMAGE=sha256:" + "f" * 64 + "\n")
        env = conf / "qwen-cohort-auto.env"
        env.write_text("HELPER_SHA256=" + "1" * 64 + "\nCONFIG_SHA256=" + hashlib.sha256(before).hexdigest() +
                       "\nMAX_ADMISSIONS=500\nENABLED_UNTIL=1765000000\nCAMPAIGN_ARGS=--campaign a b\n")
        env.chmod(0o640)
        renew = conf / "qwen-window-renew.sha256"
        renew.write_text(artifacts.settings_hash(env.read_bytes()) + "\n")
        return conf, env, renew

    SERVING = "COMMAND\n/usr/bin/python3 /usr/bin/supervisord -n -c /opt/usnm/supervisord.conf\napache2 -k start"
    STARTING = "COMMAND\n/bin/bash /opt/usnm/entrypoint.sh serve\ncurl https://supervisord.example/secret"

    def install_across(self, conf, configs, tops=(), states=()):
        """Runs install with the host's commands faked. `tops` and `states` are what `podman top` and
        the controller unit's ActiveState answer in turn (an exception is raised); then the server
        is serving and the unit inactive. `self.asked` is the pin each ActiveState query saw."""
        restarted, tops, states, self.asked = [], list(tops), list(states), []
        def call(*argv, **kwargs):
            if argv[:2] == ("systemctl", "restart"):
                restarted.append(rendered.call_count)
            elif argv[:2] == ("podman", "top"):
                self.assertEqual(argv, ("podman", "top", "usnm-boinc-server", "args"))
                reply = tops.pop(0) if tops else self.SERVING
            elif argv[:2] == ("systemctl", "show"):
                self.assertEqual(argv, ("systemctl", "show", "usnm-qwen-cohort-auto.service",
                                        "--property=ActiveState", "--value"))
                self.asked.append((conf / "qwen-cohort-auto.env").read_bytes())
                reply = states.pop(0) if states else "inactive"
            else:
                self.fail(argv)
            if argv[1] != "restart":
                if isinstance(reply, Exception):
                    raise reply
                return reply
        with patch.object(artifacts, "inspect"), patch.object(artifacts, "verify_runtime"), patch.object(
                artifacts, "call", side_effect=call), patch.object(artifacts.time, "sleep"), patch.object(
                artifacts, "rendered_config", side_effect=configs) as rendered:
            result = artifacts.install(manifest(), conf)
        return result, restarted, rendered.call_count

    CONFIG = (b"<boinc><config><db_passwd>secret</db_passwd><host>%s</host>"
              b"<log_dir>/project/usnmocr/log_%s/</log_dir>%s</config></boinc>\n")

    def test_a_restart_that_changes_only_the_host_name_moves_the_cohort_pin(self):
        before, after = self.CONFIG % (b"0a1b2c3d4e5f", b"0a1b2c3d4e5f", b""), self.CONFIG % (b"9f8e7d6c5b4a", b"9f8e7d6c5b4a", b"")
        conf, env, renew = self.cohort_fixture(before)
        old = env.read_bytes()
        # The renewer hashes the settings with grep and sha256sum; the installer's hash must agree.
        shell = subprocess.run("grep -v '^ENABLED_UNTIL=' " + str(env) + " | sha256sum | cut -d' ' -f1",
                               shell=True, check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(artifacts.settings_hash(old), shell)
        self.assertEqual(artifacts.settings_hash(old[:-1]), shell)
        result, restarted, reads = self.install_across(conf, [before, after])
        self.assertEqual((result, restarted, reads), ("updated", [1], 2))
        self.assertEqual(env.read_bytes(), old.replace(hashlib.sha256(before).hexdigest().encode(),
                                                       hashlib.sha256(after).hexdigest().encode()))
        self.assertNotEqual(env.read_bytes(), old)
        self.assertEqual(env.stat().st_mode & 0o777, 0o640)
        self.assertEqual((conf / "qwen-cohort-auto.env.pre-repin").read_bytes(), old)
        self.assertEqual((conf / "qwen-cohort-auto.env.pre-repin").stat().st_mode & 0o777, 0o600)
        self.assertEqual(renew.read_text(), artifacts.settings_hash(env.read_bytes()) + "\n")
        self.assertNotEqual(renew.read_text().strip(), shell)
        self.assertEqual(sorted(path.name for path in conf.iterdir()), [
            "qwen-cohort-auto.env", "qwen-cohort-auto.env.pre-repin", "qwen-window-renew.sha256",
            "server.env", "server.env.before-" + manifest()["source_commit"]])
        # The next restart moves it again, and the kept copy follows.
        again = self.CONFIG % (b"112233445566", b"112233445566", b"")
        middle = env.read_bytes()
        self.assertEqual(self.install_across(conf, [after, again])[0], "updated")
        self.assertIn(hashlib.sha256(again).hexdigest().encode(), env.read_bytes())
        self.assertEqual((conf / "qwen-cohort-auto.env.pre-repin").read_bytes(), middle)

    def test_the_post_restart_read_waits_for_the_server_to_have_rendered_its_config(self):
        # The share still holds the previous container's config.xml until the entrypoint has rendered
        # it again, which is done once supervisord has replaced the entrypoint.
        before, after = self.CONFIG % (b"0a1b2c3d4e5f", b"0a1b2c3d4e5f", b""), self.CONFIG % (b"9f8e7d6c5b4a", b"9f8e7d6c5b4a", b"")
        failed = subprocess.CalledProcessError(125, "podman")
        conf, env, renew = self.cohort_fixture(before)
        result, restarted, reads = self.install_across(conf, [before, after], tops=[failed, self.STARTING, self.STARTING])
        self.assertEqual((result, restarted, reads), ("updated", [1], 2))
        # Never seen serving in the time allowed: the file is not read, and the pin stays.
        for tops in ([self.STARTING] * 5, [failed] * 5, [subprocess.TimeoutExpired("podman", 30)] * 5):
            with self.subTest(tops=tops[0]):
                conf, env, renew = self.cohort_fixture(before)
                old = env.read_bytes()
                with patch.object(artifacts, "RENDER_WAIT", 0):
                    result, restarted, reads = self.install_across(conf, [before, before], tops=tops)
                self.assertEqual((result, reads, env.read_bytes()), ("left-unread", 1, old))
        # Without a controller env file the installer asks nothing about the server's processes.
        conf, env, renew = self.cohort_fixture(before)
        env.unlink()
        self.assertEqual(self.install_across(conf, [], tops=[failed])[0], "absent")

    def test_a_controller_start_that_read_the_old_pin_ends_before_the_lock_is_released(self):
        # systemd expands CONFIG_SHA256 before flock runs. A start that did so before the rewrite
        # is "activating" until it ends at the held lock, so the installer waits it out.
        before, after = self.CONFIG % (b"0a1b2c3d4e5f", b"0a1b2c3d4e5f", b""), self.CONFIG % (b"9f8e7d6c5b4a", b"9f8e7d6c5b4a", b"")
        new = b"CONFIG_SHA256=" + hashlib.sha256(after).hexdigest().encode()
        failed = subprocess.CalledProcessError(1, "systemctl")
        conf, env, renew = self.cohort_fixture(before)
        self.assertEqual(self.install_across(conf, [before, after], states=["activating", failed, "activating", "failed"])[0],
                         "updated")
        # Each query came after the new pin was in place, both pins.
        self.assertEqual(len(self.asked), 4)
        self.assertTrue(all(new in asked for asked in self.asked))
        self.assertEqual(renew.read_text().strip(), artifacts.settings_hash(env.read_bytes()))
        for states in (["activating"] * 3, [failed] * 3):
            with self.subTest(states=states[0]):
                conf, env, renew = self.cohort_fixture(before)
                with patch.object(artifacts, "CONTROLLER_WAIT", 0):
                    result = self.install_across(conf, [before, after], states=states)[0]
                self.assertEqual(result, "updated-controller-unseen")
                self.assertIn(new, env.read_bytes())
        # No rewrite, no query.
        conf, env, renew = self.cohort_fixture(before)
        self.assertEqual(self.install_across(conf, [before, before])[0], "unchanged")
        self.assertEqual(self.asked, [])

    def test_any_other_config_change_or_doubt_leaves_the_cohort_pin_alone(self):
        host = (b"0a1b2c3d4e5f", b"0a1b2c3d4e5f", b"")
        before = self.CONFIG % host
        moved = self.CONFIG % (b"9f8e7d6c5b4a", b"9f8e7d6c5b4a", b"")
        failed = subprocess.CalledProcessError(1, "podman")
        cases = (
            ("left-config-differs", [before, self.CONFIG % (b"9f8e7d6c5b4a", b"9f8e7d6c5b4a", b"<daemon>new</daemon>")]),
            ("left-config-differs", [before, self.CONFIG % (b"9f8e7d6c5b4a", b"0a1b2c3d4e5f", b"<x>9f8e7d6c5b4a</x>")]),
            ("left-config-differs", [before, moved.replace(b"</config>", b"<host>second</host></config>")]),
            ("left-config-differs", [before, moved.replace(b"<host>9f8e7d6c5b4a</host>", b"<host>bad host</host>")]),
            # The host name must be in both places in each file: one without it compares as no host change.
            ("left-config-differs", [before, before.replace(b"log_0a1b2c3d4e5f/", b"log_/")]),
            ("left-config-differs", [before.replace(b"log_0a1b2c3d4e5f/", b"log_/"), before]),
            ("left-config-differs", [before.replace(b"</config>", b"<host></host></config>"),
                                     moved.replace(b"<boinc><config>", b"<boinc><config><host></host>")]),
            ("left-config-differs", [before, moved.replace(b"</config>", b"<log_dir>/x/log_/</log_dir></config>")]),
            ("left-unread", [failed, moved]), ("left-unread", [before, failed]),
            ("left-unread", [before, subprocess.TimeoutExpired("podman", 30)]),
            ("unchanged", [before, before]),
        )
        for index, (expected, configs) in enumerate(cases):
            with self.subTest(expected=expected, index=index):
                conf, env, renew = self.cohort_fixture(configs[0] if isinstance(configs[0], bytes) else before)
                old, pinned = env.read_bytes(), renew.read_bytes()
                self.assertEqual(self.install_across(conf, configs)[0], expected)
                self.assertEqual((env.read_bytes(), renew.read_bytes()), (old, pinned))
                self.assertFalse((conf / "qwen-cohort-auto.env.pre-repin").exists())
        for text in ("CONFIG_SHA256=" + "0" * 64 + "\n",
                     "CONFIG_SHA256=" + hashlib.sha256(before).hexdigest() + "\n" * 2 + "CONFIG_SHA256=" + "0" * 64 + "\n",
                     "CONFIG_SHA256=" + hashlib.sha256(before).hexdigest() + " \n", "OTHER=1\n"):
            with self.subTest(env=text):
                conf, env, renew = self.cohort_fixture(before)
                env.write_text(text)
                self.assertEqual(self.install_across(conf, [before, moved])[0], "left-pin-mismatch")
                self.assertEqual(env.read_text(), text)
        # A retried runtime phase reads only the file its first attempt had already rendered.
        conf, env, renew = self.cohort_fixture(before)
        self.assertEqual(self.install_across(conf, [moved, moved])[0], "left-pin-mismatch")
        self.assertIn(hashlib.sha256(before).hexdigest(), env.read_text())

    def test_cohort_pin_without_a_controller_a_matching_renew_pin_or_a_writable_directory(self):
        before, after = self.CONFIG % (b"aa", b"aa", b""), self.CONFIG % (b"bb", b"bb", b"")
        conf, env, renew = self.cohort_fixture(before)
        env.unlink()
        self.assertEqual(self.install_across(conf, [])[0:3:2], ("absent", 0))
        # A renew pin that did not name the settings was already refusing: it is not touched.
        conf, env, renew = self.cohort_fixture(before)
        renew.write_text("0" * 64 + "\n")
        self.assertEqual(self.install_across(conf, [before, after])[0], "updated")
        self.assertEqual(renew.read_text(), "0" * 64 + "\n")
        conf, env, renew = self.cohort_fixture(before)
        renew.unlink()
        self.assertEqual(self.install_across(conf, [before, after])[0], "updated")
        self.assertFalse(renew.exists())
        conf, env, renew = self.cohort_fixture(before)
        old = env.read_bytes()
        with patch.object(artifacts, "replace_file", side_effect=PermissionError):
            self.assertEqual(self.install_across(conf, [before, after])[0], "left-write-failed")
        self.assertEqual(env.read_bytes(), old)
        written = artifacts.replace_file
        def third_fails(path, payload, mode):
            if path == renew:
                raise PermissionError
            written(path, payload, mode)
        with patch.object(artifacts, "replace_file", side_effect=third_fails):
            self.assertEqual(self.install_across(conf, [before, after])[0], "updated-renew-pin-left")
        self.assertIn(hashlib.sha256(after).hexdigest().encode(), env.read_bytes())
        self.assertEqual(renew.read_text().strip(), artifacts.settings_hash(old))

    def test_runtime_phase_records_the_cohort_pin_in_fixed_words(self):
        by_hand = "pinned by hand"
        for reply, recorded, warned in (('{"installed": "b", "cohort_pin": "updated"}', "updated", ""),
                                        ('{"installed": "b", "cohort_pin": "left-config-differs"}', "left-config-differs", by_hand),
                                        ('{"installed": "b", "cohort_pin": "updated-renew-pin-left"}', "updated-renew-pin-left", by_hand),
                                        ('{"installed": "b", "cohort_pin": "updated-controller-unseen"}',
                                         "updated-controller-unseen", "can still stop the window"),
                                        ('{"installed": "b", "cohort_pin": "secret host output"}', "unknown", by_hand),
                                        ('{"installed": "b"}', "unknown", by_hand)):
            with self.subTest(reply=reply):
                self.p.state.update(done=list(pipeline.PHASES[:4]), active=None, status="ready")
                self.p.state.pop("cohort_pin", None)
                self.p.run = Mock(return_value=reply)
                with patch.object(pipeline, "PHASES", pipeline.PHASES[:5]), patch.object(self.p, "preflight"), \
                        patch.object(self.p, "receipt"), patch.object(self.p, "workspace", return_value=self.directory), \
                        patch.object(self.p, "assert_reviewed"), patch.object(self.p, "candidate", return_value=manifest()), \
                        patch.object(onprem.sys, "stderr", new_callable=io.StringIO) as stderr:
                    result = self.p.execute()
                self.assertEqual((result["cohort_pin"], self.p.state["cohort_pin"]), (recorded, recorded))
                self.assertEqual(json.loads(self.p.path.read_text())["cohort_pin"], recorded)
                self.assertEqual(stderr.getvalue().count("\n"), 1 if warned else 0)
                self.assertIn(warned, stderr.getvalue())
                self.assertNotIn("secret", stderr.getvalue())

    def test_runtime_readback_refuses_pin_or_running_container_mismatch(self):
        conf = self.directory / "etc"
        conf.mkdir()
        env = conf / "server.env"
        value = manifest()
        env.write_text("SERVER_IMAGE=sha256:" + "f" * 64 + "\n")
        with patch.object(artifacts, "inspect"):
            with self.assertRaisesRegex(ValueError, "server.env"):
                artifacts.verify_runtime(value, conf)
            env.write_text("SERVER_IMAGE=" + value["images"]["bridge"] + "\n")
            with patch.object(artifacts, "call", return_value=json.dumps([{"Image": "f" * 64, "State": {"Running": True}}])):
                with self.assertRaisesRegex(ValueError, "running server"):
                    artifacts.verify_runtime(value, conf)

    def test_bad_local_artifact_cannot_replace_privileged_runtime_config(self):
        conf = self.directory / "etc"
        conf.mkdir()
        env = conf / "server.env"
        original = "SERVER_IMAGE=sha256:" + "f" * 64 + "\nOTHER=preserved\n"
        env.write_text(original)
        with patch.object(artifacts, "inspect", side_effect=ValueError("source mismatch")), patch.object(artifacts, "call") as call:
            with self.assertRaisesRegex(ValueError, "source mismatch"):
                artifacts.install(manifest(), conf)
        call.assert_not_called()
        self.assertEqual(env.read_text(), original)
        self.assertEqual(list(conf.iterdir()), [env])

    def test_rollback_and_new_pin_are_durable_before_restart_submission(self):
        conf = self.directory / "etc"
        conf.mkdir()
        (conf / "server.env").write_text("SERVER_IMAGE=sha256:" + "f" * 64 + "\n")
        synced = []
        def restart(*argv, **kwargs):
            self.assertEqual(synced, [conf, conf])
            self.assertTrue((conf / ("server.env.before-" + manifest()["source_commit"])).exists())
        with patch.object(artifacts, "inspect"), patch.object(artifacts, "sync_directory", side_effect=synced.append), patch.object(
                artifacts, "call", side_effect=restart), patch.object(artifacts, "verify_runtime"):
            artifacts.install(manifest(), conf)

    def test_partial_image_build_reuses_only_source_verified_ids(self):
        source = self.directory / "build/source"
        source.mkdir(parents=True)
        iid = source.parent / "base.iid"
        iid.write_text("1" * 64)
        ids = iter(str(i) * 64 for i in (2, 3, 4))
        def build(argv, timeout):
            self.assertEqual(argv[argv.index("--network") + 1], "host")
            self.assertTrue(0 < timeout <= artifacts.BUILD_STAGE_SECS)
            Path(argv[argv.index("--iidfile") + 1]).write_text(next(ids))
        with patch.object(artifacts, "inspect", side_effect=lambda image, source: image), patch.object(
                artifacts, "run_build", side_effect=build) as run:
            images = artifacts.build(source, "a" * 40)
        self.assertEqual(run.call_count, 3)
        self.assertEqual(images["base"], "sha256:" + "1" * 64)
        # Only the binary is built with the commit its job records name.
        self.assertEqual(["USNM_GIT_SHA=" + "a" * 40 in call.args[0] for call in run.call_args_list],
                         [True, False, False])
        with patch.object(artifacts, "inspect", side_effect=ValueError("source differs")), patch.object(artifacts, "run_build") as run:
            with self.assertRaises(ValueError):
                artifacts.build(source, "b" * 40)
        run.assert_not_called()

    def test_the_four_image_builds_share_one_limit_shorter_than_the_pipelines_wait(self):
        # #2493: each build had its own 4 hours and the pipeline waited 4 hours in all, so a
        # long build held the step lock after the pipeline had stopped waiting.
        source = self.directory / "build/source"
        source.mkdir(parents=True)
        clock, given = [1000.0], []
        def build(argv, timeout):
            given.append(timeout)
            if len(given) == 3:
                raise subprocess.TimeoutExpired(argv, timeout)
            clock[0] += 40
            Path(argv[argv.index("--iidfile") + 1]).write_text(str(len(given)) * 64)
        with patch.object(artifacts, "inspect", side_effect=lambda image, source: image), patch.object(
                artifacts.time, "monotonic", side_effect=lambda: clock[0]), patch.object(
                artifacts, "run_build", side_effect=build):
            with self.assertRaisesRegex(TimeoutError, "shared 100 s during the server build"):
                artifacts.build(source, "a" * 40, stage_secs=100)
            # Each build gets what is left of the stage, not a limit of its own.
            self.assertEqual(given, [100, 60, 20])
            # A rerun reuses the two finished images. With no time left it starts no build.
            with patch.object(artifacts, "run_build") as run, self.assertRaisesRegex(
                    TimeoutError, "before the server build started"):
                artifacts.build(source, "a" * 40, stage_secs=0)
            run.assert_not_called()

    def test_a_build_past_its_time_ends_its_whole_process_group(self):
        process = Mock(pid=4242)
        process.wait.side_effect = [subprocess.TimeoutExpired("podman", 5), -9]
        with patch.object(artifacts.subprocess, "Popen", return_value=process) as popen, patch.object(
                artifacts.os, "killpg") as killpg:
            with self.assertRaises(subprocess.TimeoutExpired):
                artifacts.run_build(["podman", "build"], 5)
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        killpg.assert_called_once_with(4242, artifacts.signal.SIGKILL)
        self.assertEqual(process.wait.call_count, 2)
        process = Mock(pid=1)
        process.wait.return_value = 3
        with patch.object(artifacts.subprocess, "Popen", return_value=process):
            with self.assertRaises(subprocess.CalledProcessError):
                artifacts.run_build(["podman", "build"], 5)

    def test_a_timed_out_builds_background_child_no_longer_holds_the_inherited_lock(self):
        # Real processes, no mocks: the build's shell leaves a background child that inherited
        # the lock, and ending only the shell would leave the lock held.
        path = self.directory / "step.lock"
        with path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            started = self.directory / "started"
            script = "sleep 60 & touch " + str(started) + "; wait"
            with patch.object(artifacts, "LOCK_FD", lock.fileno()):
                with self.assertRaises(subprocess.TimeoutExpired):
                    artifacts.run_build(["bash", "-c", script], 2)
            self.assertTrue(started.exists())
        # This process has closed its own handle. Any survivor of the group would still hold it.
        with path.open("a") as other:
            for _ in range(50):
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(0.1)
            else:
                self.fail("a process of the timed-out build still holds the lock")

    def build_step(self, failure, helper):
        self.p.state.setdefault("workspaces", {})["artifacts"] = {"commit": "a" * 40}
        seen = {}
        def remote(work, action, value, **limits):
            seen.update(limits)
            raise failure
        def git(*args, **kwargs):
            return helper if args[0] == "show" else ""
        with patch.object(self.p, "git", side_effect=git) as shown, patch.object(self.p, "run"), patch.object(
                self.p, "ct"), patch.object(self.p, "ssh"), patch.object(
                onprem.Path, "read_bytes", return_value=b""), patch.object(self.p, "remote", side_effect=remote):
            with self.assertRaises(pipeline.PipelineError) as raised:
                self.p.build(self.directory)
        self.assertIn(("show", "a" * 40 + ":boinc/scripts/onprem_artifacts.py"), [c.args for c in shown.call_args_list])
        return str(raised.exception), seen

    def test_the_build_wait_outlasts_the_pinned_helpers_own_limit(self):
        # The build runs the helper archived at the pinned commit. One from before #2493 gives
        # each of four builds 4 hours, so the wait for it covers all four.
        current = Path(artifacts.__file__).read_text()
        self.assertEqual(onprem.build_limit_secs(current), artifacts.BUILD_STAGE_SECS)
        self.assertEqual(onprem.build_limit_secs("BUILD_STAGE_SECS = 7200\n"), 7200)
        for old in ("", "timeout=14400", "# BUILD_STAGE_SECS = 60", "BUILD_STAGE_SECS = 0"):
            self.assertEqual(onprem.build_limit_secs(old), 4 * 14400)
        message, seen = self.build_step(subprocess.TimeoutExpired("ssh", 1), current)
        self.assertEqual(seen, {"timeout": artifacts.BUILD_STAGE_SECS + artifacts.BUILD_WAIT_MARGIN_SECS})
        self.assertRegex(message, "did not report within 14400 s; .*may still be.*holding the production step lock")
        self.assertIn("--approve-retry server", message)
        _, seen = self.build_step(subprocess.TimeoutExpired("ssh", 1), "old helper")
        self.assertEqual(seen, {"timeout": 4 * 14400 + artifacts.BUILD_WAIT_MARGIN_SECS})

    def test_a_build_failure_says_whether_the_lock_may_still_be_held(self):
        current = Path(artifacts.__file__).read_text()
        message, _ = self.build_step(pipeline.CommandFailed("ssh", artifacts.BUILD_TIMED_OUT), current)
        self.assertRegex(message, "shared limit of 13800 s and were ended with their process group; "
                                  "a process that left the group could still hold the production step lock")
        self.assertIn("--approve-retry server", message)
        message, _ = self.build_step(pipeline.CommandFailed("ssh", 255), current)
        self.assertRegex(message, "connection failed or was lost.*may still be.*holding the production step lock")
        # Any other failure is the build's own and stays as it was. A busy lock stays a wait.
        message, _ = self.build_step(pipeline.CommandFailed("ssh", 1), current)
        self.assertEqual(message, "ssh failed (exit 1); output suppressed")
        self.assertNotEqual(artifacts.BUILD_TIMED_OUT, artifacts.BUSY)

    def test_a_build_stage_past_its_limit_exits_with_its_own_status(self):
        lock = self.directory / "step.lock"
        lock.touch()
        payload = json.dumps({"source": str(self.directory), "commit": "a" * 40})
        with lock.open("a") as held, patch.object(
                sys, "argv", ["onprem_artifacts.py", "--operation", "build", "--payload", payload,
                              "--lock-fd", str(os.dup(held.fileno()))]), patch.object(
                artifacts.os, "stat", return_value=os.fstat(held.fileno())), patch.object(
                artifacts, "build", side_effect=TimeoutError("the image builds passed their shared 13800 s")), patch.object(
                artifacts.sys, "stderr", io.StringIO()) as err:
            self.assertEqual(artifacts.main(), artifacts.BUILD_TIMED_OUT)
        self.assertIn("shared 13800 s", err.getvalue())

    def test_end_to_end_two_reviews_worker_receipt_sign_publish_acceptance_and_retry(self):
        self.lifecycle(interrupt=True)

    def test_native_lifecycle_reviews_binary_before_signing_and_publish(self):
        binary = self.directory / "native"
        binary.write_bytes(b"native worker")
        extra = self.directory / "libworker.so"
        extra.write_bytes(b"extra")
        self.config.update(kind="native", app="usnm_quality", plan_class="", binary=str(binary),
                           binary_sha256=hashlib.sha256(binary.read_bytes()).hexdigest(), binary_source="a" * 40,
                           extra_files={"libworker.so": dict(path=str(extra), sha256=hashlib.sha256(b"extra").hexdigest(),
                                                             source_commit="b" * 40)})
        self.p = onprem.OnpremPipeline(self.args, self.config, "native-identity", pipeline.run)
        self.lifecycle()

    def lifecycle(self, interrupt=False):
        repo = self.directory / "repo"
        repo.mkdir()
        def git(*argv, cwd=repo):
            if argv[0] == "push":
                return ""
            return pipeline.run(["git", *argv], cwd=cwd)
        git("init", "-b", "main")
        git("config", "user.email", "fixture@example.invalid")
        git("config", "user.name", "Offline Fixture")
        env = repo / self.p.environment_settings
        env.parent.mkdir(parents=True)
        env.write_text(json.dumps(dict(server="onprem", codeSignPublicKey="PUBLIC", images={})))
        scripts = repo / "boinc/scripts"
        scripts.mkdir(parents=True)
        # A fake isolated signer writes the real versioned receipt contract.
        release = scripts / "boinc-app-release.sh"
        release.write_text("""#!/usr/bin/env python3
import json, subprocess, sys
from pathlib import Path
get = lambda key: sys.argv[sys.argv.index(key) + 1]
assert '--prepare-only' in sys.argv
# #1687: usnm_ocr and usnm_gold need a mode, held by default; other apps take none.
assert ('--hold' in sys.argv) == (get('--app') in ('usnm_ocr', 'usnm_gold')), sys.argv
value = json.loads(Path(get('--onprem-manifest')).read_text())
assert value['images']['bridge'].startswith('sha256:')
if value['release']['kind'] == 'native':
    assert get('--extra-file').startswith('libworker.so=')
source = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
Path(get('--artifact-receipt')).write_text(json.dumps(dict(schema=1, image='sha256:'+'e'*64,
 source_commit=source, server_image=value['images']['bridge'])))
""")
        release.chmod(0o755)
        (scripts / "acceptance.py").write_text("""import json, sys
from pathlib import Path
get = lambda key: sys.argv[sys.argv.index(key) + 1]
if '--dry-run' not in sys.argv:
    config = json.loads(Path(get('--config')).read_text())
    assert '--expected-image sha256:' in config['server_command'][-1]
    major, minor = get('--version').split('.')
    Path(get('--evidence')).write_text(json.dumps(dict(accepted=True, cleanup_complete=True,
      release=dict(app=get('--app'), version_num=int(major)*100+int(minor),
      platform=get('--platform'), plan_class=get('--plan-class')))))
""")
        git("add", ".")
        git("commit", "-m", "offline fixture")
        source = git("rev-parse", "HEAD")
        calls, prs = [], {}
        dispatched = False
        failed_once = False
        def gh(*argv):
            nonlocal dispatched
            if argv[:2] == ("run", "list"):
                return json.dumps([dict(databaseId=123, displayTitle="boinc-worker (bootstrap-" + self.p.state["id"] + ")",
                                        headSha=source, status="completed", conclusion="success")] if dispatched else [])
            if argv[:2] == ("workflow", "run"):
                dispatched = True
                return ""
            if argv[:2] == ("run", "view"):
                if "--attempt" in argv:
                    return json.dumps({"jobs": [dict(name="worker image (publish multi-architecture index)",
                                                    status="completed", conclusion="success")]})
                return json.dumps(dict(databaseId=123, headSha=source, attempt=1, status="completed", conclusion="success"))
            if argv[:2] == ("run", "download"):
                path = Path(argv[argv.index("--dir") + 1]) / "final.json"
                path.write_text(json.dumps(dict(schema=1, run_id="123", run_attempt="1", commit=source,
                                                model="worker", image=manifest()["images"]["worker"])))
                return ""
            if argv[:2] == ("pr", "list"):
                branch = argv[argv.index("--head") + 1]
                return json.dumps([dict(number=prs[branch], state="MERGED")] if branch in prs else [])
            if argv[:2] == ("pr", "create"):
                branch = argv[argv.index("--head") + 1]
                prs[branch] = len(prs) + 1
                git("merge", "--ff-only", branch)
                calls.append("review-" + ("runtime" if len(prs) == 1 else "app"))
                return ""
            if argv[:2] == ("pr", "edit"):
                return ""
            if argv[:2] == ("pr", "view"):
                return json.dumps(dict(baseRefName="main", reviewDecision="APPROVED",
                                       statusCheckRollup=[dict(conclusion="SUCCESS")]))
            self.fail(str(argv))
        def build(work):
            calls.append("build")
            value = manifest()
            value.update(source_commit=source, release=self.p.release())
            value["images"]["worker"] = None
            value["worker"] = None
            path = work / self.p.settings
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(value))
        def remote(work, action, value):
            nonlocal failed_once
            calls.append(action)
            artifacts.validate(value)
            if action == "install" and interrupt and not failed_once:
                failed_once = True
                raise pipeline.PipelineError("interrupted after env write")
            self.assertIn("review-runtime", calls)
            return {"installed": value["images"]["bridge"], "cohort_pin": "updated"} if action == "install" else {}
        def ct(command, **limits):
            if "--target publish" in command:
                self.assertIn("review-app", calls)
                # The verify just released the lock; publication queues for it instead of failing.
                self.assertIn("USNM_BOINC_STEP_LOCK_WAIT_SECS=300 usnm-boinc-step", command)
                self.assertIn("--image sha256:" + "e" * 64, command)
                calls.append("publish")
            return ""
        self.p.run = pipeline.run
        with patch.object(self.p, "git", side_effect=git), patch.object(self.p, "main", side_effect=lambda: git("rev-parse", "main")), patch.object(
                self.p, "preflight"), patch.object(self.p, "gh", side_effect=gh), patch.object(
                self.p, "has_open_findings", return_value=False), patch.object(self.p, "build", side_effect=build), patch.object(
                self.p, "remote", side_effect=remote), patch.object(self.p, "ct", side_effect=ct), patch.object(
                pipeline, "public_worker", return_value=manifest()["images"]["worker"]):
            for attempt in range(10):
                try:
                    self.p.execute()
                    break
                except pipeline.Blocked:
                    continue
                except pipeline.PipelineError:
                    if self.p.state.get("active") != "runtime":
                        raise
                    # Durable ambiguous intent must stop automatic retries.
                    with self.assertRaisesRegex(pipeline.PipelineError, "approve-retry"):
                        self.p.execute()
                    self.args.approve_retry = "runtime"
            else:
                self.fail("pipeline did not complete")
            self.p.execute()
        self.assertEqual(self.p.state["done"], list(pipeline.PHASES))
        self.assertEqual(len(prs), 2)
        self.assertEqual(calls.count("build"), 1)
        self.assertEqual(calls.count("publish"), 1)
        self.assertEqual(calls.count("install"), 2 if interrupt else 1)
        self.assertEqual(self.p.state["cohort_pin"], "updated")
        final = json.loads((repo / self.p.settings).read_text())
        artifacts.validate(final)
        self.assertEqual(final["images"]["appver"], "sha256:" + "e" * 64)
        self.assertTrue(json.loads((self.directory / "acceptance.json").read_text())["cleanup_complete"])


if __name__ == "__main__":
    unittest.main()
