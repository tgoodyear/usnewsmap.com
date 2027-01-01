"""Argument checks of onprem-step.sh: python3 -m unittest -v boinc/scripts/test_onprem_step.py

Every case stops before podman: --what-if, or a refusal. The host settings come from a scratch
USNM_BOINC_CONF directory.
"""

import ast
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import threading
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "onprem-step.sh"
HANDOFF_SETTINGS = {
    "HANDOFF_URL": "https://example.blob.core.windows.net/boinc-handoff",
    "COSMOS_ENDPOINT": "https://example.documents.azure.com:443/",
    "CURATED_URL": "https://lake.blob.core.windows.net/curated",
    "REFERENCE_URL": "https://lake.blob.core.windows.net/reference",
    "OUT_URL": "https://example.blob.core.windows.net/ocr-out",
    "QUEUE_URL": "https://example.queue.core.windows.net",
    "IDENTITY_ENDPOINT": "http://localhost:40342/metadata/identity/oauth2/token",
    "IMDS_ENDPOINT": "http://localhost:40342",
}


class OnpremStep(unittest.TestCase):
    def setUp(self):
        self.conf = tempfile.TemporaryDirectory()
        Path(self.conf.name, "server.env").write_text("SERVER_IMAGE=localhost/usnm-boinc-bridge:abc\n")
        Path(self.conf.name, "bridge.env").write_text("KEY_VAULT_NAME=kv\nDB_HOST=usnm-boinc-mysql\n")

    def tearDown(self):
        self.conf.cleanup()

    def run_step(self, *args, ssh=None, env=None):
        env = {"PATH": os.environ["PATH"], "USNM_BOINC_CONF": self.conf.name, **(env or {})}
        argv = ["bash", str(SCRIPT)]
        if ssh is not None:
            env["SSH_ORIGINAL_COMMAND"] = ssh
            argv.append("--from-ssh")
        argv += list(args)
        return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30)

    def test_what_if_prints_the_run(self):
        done = self.run_step("--env", "prod", "--step", "submit", "--var", "JOB_ID=" + "a" * 64, "--what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("localhost/usnm-boinc-bridge:abc", done.stdout)
        self.assertIn("BRIDGE_STEP=submit", done.stdout)

    def test_local_handoff_mount_is_fixed_and_rejects_symlink_source(self):
        root = Path(self.conf.name).resolve()
        store = root / "store"
        store.mkdir(mode=0o700)
        binaries = root / "bin"
        binaries.mkdir()
        for name, body in (("flock", "exit 0"), ("podman", "printf '%s\\n' \"$@\"")):
            path = binaries / name
            path.write_text("#!/bin/sh\n" + body + "\n")
            path.chmod(0o755)
        env = {**os.environ, "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
               "USNM_BOINC_CONF": str(root), "USNM_BOINC_STEP_RUN": str(root),
               "USNM_BOINC_HANDOFF_ROOT": str(store)}
        argv = ["bash", str(SCRIPT), "--env", "prod", "--step", "work-volume", "--wait-mins", "1"]
        done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(f"{store}:/handoff-state", done.stdout)
        store.chmod(0o755)
        done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("mode 0700", done.stderr)
        store.chmod(0o700)
        store.rename(root / "real-store")
        store.symlink_to(root / "real-store")
        done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("must not be a symlink", done.stderr)

    def test_refusals(self):
        cases = [
            (("--env", "prod", "--target", "export", "--step", "collect", "--what-if"), "does not run on-prem"),
            (("--env", "prod", "--target", "handoff", "--step", "texts-export", "--what-if"), "stays in Azure"),
            (("--env", "prod", "--target", "handoff", "--step", "collect", "--what-if"), "no "),
            (("--env", "prod", "--step", "submit", "--var", "DB_HOST=x", "--what-if"), "set by the host"),
            (("--env", "prod", "--step", "submit", "--var", "BRIDGE_STEP=x", "--what-if"), "set by the host"),
            (("--env", "prod", "--step", "submit", "--var", "BASH_ENV=/tmp/x", "--what-if"), "steer the shell"),
            (("--env", "prod", "--step", "submit", "--var", "SHELLOPTS=xtrace", "--what-if"), "steer the shell"),
            (("--env", "prod", "--step", "submit", "--var", "LD_PRELOAD=/x.so", "--what-if"), "steer the shell"),
            (("--env", "prod", "--step", "submit", "--var", "lower=x", "--what-if"), "upper-case NAME"),
            (("--env", "prod", "--step", "Submit;id", "--what-if"), "bridge step name"),
            (("--env", "prod", "--step", "submit"), "--wait-mins is required"),
        ]
        for args, message in cases:
            with self.subTest(args=args):
                done = self.run_step(*args)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(message, done.stderr)

    def test_local_lake_mounts_are_fixed_and_fail_closed(self):
        root = Path(self.conf.name).resolve()
        lake = root / "lake"
        lake.mkdir(mode=0o700)
        settings = {**HANDOFF_SETTINGS, "CURATED_URL": "/lake-state/curated",
                    "REFERENCE_URL": "/lake-state/reference", "OUT_URL": "/lake-state/ocr-out"}
        (root / "handoff.env").write_text("".join(f"{key}={value}\n" for key, value in settings.items()))
        for store in ("curated", "reference", "ocr-out"):
            (lake / store).mkdir()
        binaries = root / "bin"
        binaries.mkdir()
        for name, body in (("flock", "exit 0"), ("podman", "printf '%s\\n' \"$@\"")):
            path = binaries / name
            path.write_text("#!/bin/sh\n" + body + "\n")
            path.chmod(0o755)
        env = {**os.environ, "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
               "USNM_BOINC_CONF": str(root), "USNM_BOINC_STEP_RUN": str(root),
               "USNM_BOINC_LAKE_ROOT": str(lake)}
        argv = ["bash", str(SCRIPT), "--env", "prod", "--target", "handoff", "--step", "collect",
                "--wait-mins", "1"]

        def invoke():
            return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=10)

        done = invoke()
        self.assertEqual(done.returncode, 0, done.stderr)
        for store in ("curated", "reference", "ocr-out"):
            self.assertIn(f"{lake}/{store}:/lake-state/{store}", done.stdout)
        lake.chmod(0o755)
        done = invoke()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("mode 0700", done.stderr)
        lake.chmod(0o700)
        (lake / "reference").rmdir()
        done = invoke()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("existing directory", done.stderr)
        (lake / "reference").symlink_to(lake / "curated")
        done = invoke()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("without symlinks", done.stderr)
        settings["CURATED_URL"] = "/etc"
        (root / "handoff.env").write_text("".join(f"{key}={value}\n" for key, value in settings.items()))
        done = invoke()
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("must use /lake-state/curated", done.stderr)

    def test_native_retry_submission_reads_the_local_curated_store(self):
        root = Path(self.conf.name).resolve()
        lake = root / "lake"
        lake.mkdir(mode=0o700)
        (lake / "curated").mkdir()
        binaries = root / "bin"
        binaries.mkdir()
        for name, body in (("flock", "exit 0"), ("podman", "printf '%s\\n' \"$@\"")):
            path = binaries / name
            path.write_text("#!/bin/sh\n" + body + "\n")
            path.chmod(0o755)
        env = {**os.environ, "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
               "USNM_BOINC_CONF": str(root), "USNM_BOINC_STEP_RUN": str(root),
               "USNM_BOINC_LAKE_ROOT": str(lake)}
        unit = "NATIVE_UNITS=" + "a" * 64 + "=10"
        mount = f"{lake}/curated:/lake-state/curated:ro"

        def invoke(*variables, step="submit-remote"):
            argv = ["bash", str(SCRIPT), "--env", "prod", "--target", "bridge", "--step", step,
                    "--wait-mins", "1"]
            for variable in variables:
                argv += ["--var", variable]
            return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=10)

        done = invoke(unit, "COSMOS_ENDPOINT=https://example.documents.azure.com:443/",
                      "CURATED_URL=/lake-state/curated")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(mount, done.stdout)
        # A controller's submission, and a store in Azure, mount nothing.
        done = invoke(unit)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("/lake-state/", done.stdout)
        done = invoke(unit, "CURATED_URL=https://lake.blob.core.windows.net/curated")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("/lake-state/", done.stdout)
        # The host's own setting does the same, for a controller's submission too.
        (root / "bridge.env").write_text("KEY_VAULT_NAME=kv\nCURATED_URL=/lake-state/curated\n")
        done = invoke(unit)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.count(mount), 1)
        (root / "bridge.env").write_text("KEY_VAULT_NAME=kv\nDB_HOST=usnm-boinc-mysql\n")
        # Another step never gets the store.
        done = invoke("CURATED_URL=/lake-state/curated", step="batch-inventory")
        self.assertNotIn(mount, done.stdout)
        # Any other local path, an open root or a symlinked store is refused.
        done = invoke(unit, "CURATED_URL=/etc")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("must use /lake-state/curated", done.stderr)
        lake.chmod(0o755)
        done = invoke(unit, "CURATED_URL=/lake-state/curated")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("mode 0700", done.stderr)
        lake.chmod(0o700)
        (lake / "curated").rmdir()
        (lake / "elsewhere").mkdir()
        (lake / "curated").symlink_to(lake / "elsewhere")
        done = invoke(unit, "CURATED_URL=/lake-state/curated")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("without symlinks", done.stderr)

    def test_curated_store_is_not_an_ssh_input(self):
        done = self.run_step(ssh="--env prod --target bridge --step submit-remote --what-if --var NATIVE_UNITS="
                             + "a" * 64 + "=10 --var CURATED_URL=/lake-state/curated")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("CURATED_URL is not a controller bridge-step input", done.stderr)

    def test_ssh_takes_only_controller_inputs(self):
        ok = self.run_step(ssh="usnm-boinc-step --env prod --target bridge --step spool-out "
                               "--var JOB_ID=" + "b" * 64 + " --var HANDOFF_SPOOL=/project/x --what-if")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("BRIDGE_STEP=spool-out", ok.stdout)
        ok = self.run_step(ssh="--env prod --target bridge --step submit-remote --what-if "
                               "--var GIVE_UP_REFUSED=1 --var JOB_IDS=" + "b" * 64)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("GIVE_UP_REFUSED=1", ok.stdout)
        for command, message in (
            ("--env prod --step gold-prepare --var GOLD_CAMPAIGN=v1 --what-if", "not a controller bridge-step input"),
            ("--env prod --step submit --var 'JOB_ID=$(id)' --var BASH_ENV=/tmp/x --what-if", "steer the shell"),
            ("--from-ssh --env prod --step submit --what-if", "--from-ssh once only"),
        ):
            with self.subTest(command=command):
                done = self.run_step(ssh=command)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(message, done.stderr)

    def test_publish_takes_a_local_image_id(self):
        # boinc-app-release.sh passes the build's image ID, so a moved tag can't change what is published.
        image_id = "sha256:" + "b" * 64
        done = self.run_step("--env", "prod", "--target", "publish", "--step", "publish", "--image", image_id,
                             "--what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(image_id, done.stdout)

    def test_publish_runs_an_appver_image_with_reuse_on(self):
        img = "localhost/usnm-boinc-appver:usnm_ocr-1.6"
        done = self.run_step("--env", "prod", "--target", "publish", "--step", "publish",
                             "--image", img, "--what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(f"would run {img}'s publish-appver.sh", done.stdout)
        self.assertIn("APPVER_REUSE_PROJECT=1", done.stdout)
        done = self.run_step("--env", "prod", "--target", "publish", "--step", "publish", "--image", img,
                             "--var", "APPVER_REUSE_PROJECT=0", "--what-if")
        self.assertIn("APPVER_REUSE_PROJECT=0", done.stdout)

    def test_publish_refusals(self):
        img = "localhost/usnm-boinc-appver:usnm_ocr-1.6"
        cases = [
            (("--env", "prod", "--target", "publish", "--step", "publish", "--what-if"), "needs --image"),
            (("--env", "prod", "--target", "publish", "--step", "submit", "--image", img, "--what-if"),
             "takes --step publish"),
            (("--env", "prod", "--target", "publish", "--step", "publish", "--image", img,
              "--var", "JOB_ID=x", "--what-if"), "takes only --var APPVER_REUSE_PROJECT"),
            (("--env", "prod", "--target", "publish", "--step", "publish", "--image", "bad image;x",
              "--what-if"), "needs --image"),
            (("--env", "prod", "--target", "publish", "--step", "publish", "--image", "sha256:" + "a" * 63,
              "--what-if"), "needs --image"),
            (("--env", "prod", "--step", "submit", "--image", img, "--what-if"), "--image is for --target publish"),
        ]
        for args, message in cases:
            with self.subTest(args=args):
                done = self.run_step(*args)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(message, done.stderr)
        done = self.run_step(ssh=f"--env prod --target publish --step publish --image {img} --what-if")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("isn't allowed over ssh", done.stderr)

    def test_ssh_surya_steps_take_exactly_their_own_inputs(self):
        crops = ("--env prod --step surya-stage-crops --var SURYA_CAMPAIGN=c --var QUALITY_CAMPAIGN=q "
                 "--var SURYA_ENGINE_IMAGE=sha256:a --var SURYA_ENGINE_LLAMA=sha256:b "
                 "--var SURYA_ENGINE_WEIGHTS=sha256:c --var SURYA_MAX=50 --var SURYA_TIMEOUT_SECS=600 --what-if")
        done = self.run_step(ssh=crops)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("BRIDGE_STEP=surya-stage-crops", done.stdout)
        done = self.run_step(ssh="--env prod --step surya-submit --var SURYA_CAMPAIGN=c --var SURYA_MAX=200 --what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        for command in (
            "--env prod --step surya-submit --var SURYA_CAMPAIGN=c --var SURYA_TARGET_HOST=7 --what-if",
            "--env prod --step surya-submit --var SURYA_CAMPAIGN=c --var QUALITY_CAMPAIGN=q --what-if",
            "--env prod --step surya-stage-crops --var SURYA_CAMPAIGN=c --var SURYA_SAMPLE=/x --what-if",
            "--env prod --step surya-stage-crops --var JOB_ID=" + "a" * 64 + " --what-if",
            "--env prod --step submit --var SURYA_CAMPAIGN=c --what-if",
            "--env prod --step surya-collect --var SURYA_SPOOL=/x --what-if",
        ):
            with self.subTest(command=command):
                done = self.run_step(ssh=command)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("not a controller bridge-step input", done.stderr)

    def test_ssh_gold_onboarding_takes_its_settings_and_never_a_threshold(self):
        settings = ("--var GOLD_CAMPAIGN=v1-tess550 --var GOLD_LANGUAGE=eng --var GOLD_PROFILE=eng "
                    "--var GOLD_ENGINE_IMAGE=sha256:a --var GOLD_ENGINE_BASE=base@sha256:b "
                    "--var GOLD_ENGINE_VERSION=5.5.0 --var GOLD_MAX_HOSTS=10")
        for step in ("gold-onboard", "gold-promote"):
            with self.subTest(step=step):
                done = self.run_step(ssh=f"--env prod --step {step} {settings} --what-if")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn(f"BRIDGE_STEP={step}", done.stdout)
        for command in (
            "--env prod --step gold-promote --var GOLD_MAX_CER=1 --what-if",
            "--env prod --step gold-promote --var GOLD_MANIFEST_SHA256=" + "a" * 64 + " --what-if",
            "--env prod --step gold-onboard --var GOLD_TARGET_HOST=7 --what-if",
            "--env prod --step gold-promote --var GOLD_SPOOL=/x --what-if",
            "--env prod --step gold-trust --var GOLD_CAMPAIGN=c --what-if",
            "--env prod --step gold-submit --var GOLD_CAMPAIGN=c --what-if",
            "--env prod --step gold-onboard --var JOB_ID=" + "a" * 64 + " --what-if",
        ):
            with self.subTest(command=command):
                done = self.run_step(ssh=command)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("not a controller bridge-step input", done.stderr)

    def receive(self, members, stage):
        import io
        import tarfile
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for name, data in members:
                info = tarfile.TarInfo(name)
                if data is None:
                    info.type = tarfile.SYMTYPE
                    info.linkname = "/etc/passwd"
                    tar.addfile(info)
                else:
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
        env = {"PATH": os.environ["PATH"], "USNM_BOINC_CONF": self.conf.name,
               "USNM_BOINC_SCAN_STAGE": stage, "USNM_BOINC_STEP_RUN": stage + "-run",
               "SSH_ORIGINAL_COMMAND": "usnm-boinc-step --env prod --target scans --step receive --wait-mins 5"}
        os.makedirs(stage + "-run", exist_ok=True)
        return subprocess.run(["bash", str(SCRIPT), "--from-ssh"], env=env, input=buf.getvalue(),
                              capture_output=True, timeout=60)

    def test_scans_receive_keeps_a_staged_penn_state_scan(self):
        # #1592: another version of a batch has the same path, and a job may still need the first.
        with tempfile.TemporaryDirectory() as d:
            stage = os.path.join(d, "stage")
            for batch, replaced in (("psu_pst_test", False), ("nbu_gage", True)):
                scan = f"keep/{batch}/sn1/1890-05-03/1/7.jp2"
                first = [(scan, b"one"), (scan + ".json", b"{1}")]
                for _ in range(2):
                    done = self.receive(first, stage)
                    self.assertEqual(done.returncode, 0, done.stderr)
                for name, data in first:
                    with self.subTest(name=name):
                        done = self.receive([(name, b"two")], stage)
                        self.assertEqual(done.returncode == 0, replaced, done.stderr)
                        self.assertEqual(b"staged already with other content" in done.stderr, not replaced)
                        self.assertEqual(Path(stage, name).read_bytes(), b"two" if replaced else data)
            # One that is due for the prune is replaced before any prune has removed it.
            scan = "keep/psu_pst_test/sn1/1890-05-03/1/7.jp2"
            for days, replaced in ((3, False), (5, True)):
                with self.subTest(days=days):
                    old = time.time() - days * 86400
                    os.utime(Path(stage, scan), (old, old))
                    done = self.receive([(scan, b"two")], stage)
                    self.assertEqual(done.returncode == 0, replaced, done.stderr)
                    self.assertEqual(Path(stage, scan).read_bytes(), b"two" if replaced else b"one")

    def test_scans_receive_takes_only_staged_scans(self):
        # #1116: the controller's push sends copies of scans; only that layout lands.
        with tempfile.TemporaryDirectory() as d:
            stage = os.path.join(d, "stage")
            done = self.receive([("keep/nbu_gage/sn1/1890-05-03/1/7.jp2", b"scan"),
                                 ("keep/nbu_gage/sn1/1890-05-03/1/7.jp2.json", b"{}")], stage)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn(b"received 2 files", done.stdout)
            self.assertEqual(Path(stage, "keep/nbu_gage/sn1/1890-05-03/1/7.jp2").read_bytes(), b"scan")
            old = Path(stage, "keep/nbu_gage/sn1/1890-01-01/1/1.jpg")
            old.parent.mkdir(parents=True)
            old.write_bytes(b"old")
            os.utime(old, (0, 0))
            for members in ([("../x/sn1/1890-05-03/1/7.jp2", b"x")],
                            [("keep/nbu_gage/sn1/1890-05-03/1/7.png", b"x")],
                            [("keep/nbu_gage/sn1/1890-05-03/1/8.jp2", None)],
                            [("keep/nbu_gage/sn1/1890-05-03/1/9.jp2.json", b"x" * 70000)]):
                with self.subTest(members=members[0][0]):
                    done = self.receive(members, stage)
                    self.assertNotEqual(done.returncode, 0)
            self.assertFalse(Path(stage, "keep/nbu_gage/sn1/1890-05-03/1/8.jp2").exists())
            import io
            import tarfile
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as tar:
                for i in range(5001):
                    info = tarfile.TarInfo(f"keep/d{i}")
                    info.type = tarfile.DIRTYPE
                    tar.addfile(info)
            env = {"PATH": os.environ["PATH"], "USNM_BOINC_CONF": self.conf.name,
                   "USNM_BOINC_SCAN_STAGE": stage, "USNM_BOINC_STEP_RUN": stage + "-run",
                   "SSH_ORIGINAL_COMMAND": "usnm-boinc-step --env prod --target scans --step receive --wait-mins 5"}
            done = subprocess.run(["bash", str(SCRIPT), "--from-ssh"], env=env, input=buf.getvalue(),
                                  capture_output=True, timeout=60)
            self.assertNotEqual(done.returncode, 0)
            self.assertIn(b"more tar entries", done.stderr)
            # The earlier receives pruned within the hour, so this one leaves the old scan (#2387).
            done = self.receive([("keep/nbu_gage/sn1/1890-05-03/1/2.jpg", b"s")], stage)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn(b"pruned 0", done.stdout)
            self.assertTrue(old.exists())
            # An hour after the last prune, and with a stamp from a clock that ran ahead, it prunes.
            stamp = Path(stage + "-run", "usnm-boinc-scans.pruned")
            for at, gone in ((time.time() - 3500, False), (time.time() - 3700, True)):
                os.utime(stamp, (at, at))
                done = self.receive([("keep/nbu_gage/sn1/1890-05-03/1/2.jpg", b"s")], stage)
                self.assertIn(b"pruned 1" if gone else b"pruned 0", done.stdout)
                self.assertEqual(old.exists(), not gone)
            self.assertLess(time.time() - stamp.stat().st_mtime, 60)
            old.parent.mkdir(parents=True)
            old.write_bytes(b"old")
            os.utime(old, (0, 0))
            ahead = time.time() + 86400
            os.utime(stamp, (ahead, ahead))
            done = self.receive([("keep/nbu_gage/sn1/1890-05-03/1/2.jpg", b"s")], stage)
            self.assertIn(b"pruned 1", done.stdout)
            self.assertFalse(old.exists())
            # A directory the walk cannot list: the scans are still received, and the prune is not
            # stamped, so the next receive walks again. Root reads any directory, so not as root.
            if os.geteuid() != 0:
                shut = Path(stage, "keep", "shut")
                shut.mkdir()
                shut.chmod(0)
                try:
                    os.utime(stamp, (0, 0))
                    done = self.receive([("keep/nbu_gage/sn1/1890-05-03/1/2.jpg", b"s")], stage)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertIn(b"could not read 1 directories", done.stderr)
                    self.assertEqual(stamp.stat().st_mtime, 0)
                finally:
                    shut.chmod(0o755)
                done = self.receive([("keep/nbu_gage/sn1/1890-05-03/1/2.jpg", b"s")], stage)
                self.assertEqual(done.stderr, b"")
                self.assertLess(time.time() - stamp.stat().st_mtime, 60)
                self.assertFalse(shut.exists())

    def test_scans_receive_waits_for_the_lock_a_local_staging_holds(self):
        # #2418: the machine that holds the stage can fill and prune it too (stage_scans.py).
        # Both hold a POSIX lock on a file in the stage while they do.
        import concurrent.futures
        import fcntl
        with tempfile.TemporaryDirectory() as d:
            stage = os.path.join(d, "stage")
            os.makedirs(stage)
            with open(os.path.join(stage, ".stage-scans.lock"), "w") as held, \
                    concurrent.futures.ThreadPoolExecutor(1) as pool:
                fcntl.lockf(held, fcntl.LOCK_EX)
                receive = pool.submit(self.receive, [("keep/nbu_gage/sn1/1890-05-03/1/7.jp2", b"scan")], stage)
                time.sleep(1.5)
                self.assertFalse(receive.done(), "the receive went on while the stage was locked")
                self.assertFalse(os.path.exists(os.path.join(stage, "keep")))
                fcntl.lockf(held, fcntl.LOCK_UN)
                done = receive.result(timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn(b"received 1 files", done.stdout)
            self.assertEqual(Path(stage, "keep/nbu_gage/sn1/1890-05-03/1/7.jp2").read_bytes(), b"scan")

    def test_scans_receive_writes_many_files_and_a_repeated_name_in_order(self):
        # The files of a push are written several at a time (8 Dec 2026): every one lands whole,
        # a name sent twice ends as the later one, and no temporary file is left.
        with tempfile.TemporaryDirectory() as d:
            stage = os.path.join(d, "stage")
            members = []
            for i in range(1, 61):
                scan = f"keep/nbu_gage/sn1/1890-05-{i % 28 + 1:02d}/1/{i}.jp2"
                members.append((scan, bytes([i]) * (1000 + 4096 * i)))
                members.append((scan + ".json", b'{"n": %d}' % i))
            again = "keep/nbu_gage/sn1/1890-06-01/1/1.jp2"
            members += [(again, b"first" * 50000), (again, b"second")]
            done = self.receive(members, stage)
            self.assertEqual(done.returncode, 0, done.stderr)
            total = sum(len(data) for _, data in members)
            self.assertIn(f"received {len(members)} files ({total} bytes)".encode(), done.stdout)
            for name, data in members[:-2]:
                self.assertEqual(Path(stage, name).read_bytes(), data, name)
            self.assertEqual(Path(stage, again).read_bytes(), b"second")
            # Besides the lock the receive and a local staging share (#2418).
            left = sorted(str(p.relative_to(stage)) for p in Path(stage).rglob("*")
                          if p.is_file() and p.name != ".stage-scans.lock")
            self.assertEqual(left, sorted({name for name, _ in members}))
            self.assertEqual({oct(p.stat().st_mode & 0o777) for p in Path(stage).rglob("*") if p.is_file()},
                             {"0o644"})

    def test_scans_receive_fails_when_a_file_cannot_be_written(self):
        # A write that fails in a writer fails the receive, and the files before it stay.
        if os.geteuid() == 0:
            self.skipTest("root writes into any directory")
        with tempfile.TemporaryDirectory() as d:
            stage = os.path.join(d, "stage")
            shut = Path(stage, "keep/nbu_gage/sn1/1890-05-04/1")
            shut.mkdir(parents=True)
            shut.chmod(0o555)
            try:
                done = self.receive([("keep/nbu_gage/sn1/1890-05-03/1/7.jp2", b"scan"),
                                     ("keep/nbu_gage/sn1/1890-05-04/1/8.jp2", b"scan"),
                                     ("keep/nbu_gage/sn1/1890-05-05/1/9.jp2", b"scan")], stage)
            finally:
                shut.chmod(0o755)
            self.assertNotEqual(done.returncode, 0)
            self.assertIn(b"the scans were not all received", done.stderr)
            self.assertNotIn(b"received", done.stdout)
            self.assertEqual(Path(stage, "keep/nbu_gage/sn1/1890-05-03/1/7.jp2").read_bytes(), b"scan")
            self.assertEqual(list(shut.iterdir()), [])

    def test_scans_receive_prunes_at_four_days(self):
        with tempfile.TemporaryDirectory() as d:
            stage = os.path.join(d, "stage")
            five_days = Path(stage, "keep/nbu_gage/sn1/1890-01-01/1/1.jpg")
            three_days = Path(stage, "keep/nbu_gage/sn1/1890-01-02/1/1.jpg")
            for scan, days in ((five_days, 5), (three_days, 3)):
                scan.parent.mkdir(parents=True)
                scan.write_bytes(b"old")
                at = time.time() - days * 86400
                os.utime(scan, (at, at))
            done = self.receive([("keep/nbu_gage/sn1/1890-05-03/1/2.jpg", b"s")], stage)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn(b"pruned 1", done.stdout)
            self.assertFalse(five_days.exists())
            self.assertTrue(three_days.exists())

    def test_scans_receive_refuses_big_extension_records_and_leaves_no_partial_file(self):
        import io
        import tarfile
        with tempfile.TemporaryDirectory() as d:
            stage = os.path.join(d, "stage")
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
                info = tarfile.TarInfo("keep/nbu_gage/sn1/1890-05-03/1/7.jp2.json")
                info.pax_headers = {"comment": "x" * 100000}
                info.size = 2
                tar.addfile(info, io.BytesIO(b"{}"))
            env = {"PATH": os.environ["PATH"], "USNM_BOINC_CONF": self.conf.name,
                   "USNM_BOINC_SCAN_STAGE": stage, "USNM_BOINC_STEP_RUN": d,
                   "SSH_ORIGINAL_COMMAND": "usnm-boinc-step --env prod --target scans --step receive --wait-mins 5"}
            done = subprocess.run(["bash", str(SCRIPT), "--from-ssh"], env=env, input=buf.getvalue(),
                                  capture_output=True, timeout=60)
            self.assertNotEqual(done.returncode, 0)
            self.assertFalse(Path(stage, "keep/nbu_gage/sn1/1890-05-03/1/7.jp2.json").exists())
            # A stream cut short inside a file.
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as tar:
                info = tarfile.TarInfo("keep/nbu_gage/sn1/1890-05-03/1/8.jp2")
                info.size = 100000
                tar.addfile(info, io.BytesIO(b"s" * 100000))
            done = subprocess.run(["bash", str(SCRIPT), "--from-ssh"], env=env, input=buf.getvalue()[:60000],
                                  capture_output=True, timeout=60)
            self.assertNotEqual(done.returncode, 0)
            left = [str(p) for p in Path(stage).rglob("*") if p.is_file() and p.name != ".stage-scans.lock"]
            self.assertEqual(left, [])

    def test_scans_receive_takes_no_vars(self):
        done = self.run_step(ssh="usnm-boinc-step --env prod --target scans --step receive --var X=1 --wait-mins 5")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("no --image or --var", done.stderr)

    def archive(self, root, members, batch="0016", wait="5", lock_wait=None, slice_secs=None):
        """Run --target archive over ssh with a tar of `members` ((name, bytes) pairs) on stdin."""
        import io
        import tarfile
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for name, data in members:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        env = {"PATH": os.environ["PATH"], "USNM_BOINC_CONF": self.conf.name,
               "USNM_BOINC_ARCHIVE_ROOT": str(root / "archive"), "USNM_BOINC_STEP_RUN": str(root),
               "USNM_BOINC_ARCHIVE_HANDOFF_DIR": str(root / "handoff"),
               "USNM_BOINC_ARCHIVE_RESULTS": str(root / "results"),
               "USNM_BOINC_HANDOFF_ROOT": str(root / "handoff-root"),
               "SSH_ORIGINAL_COMMAND": "--env prod --target archive --step bridge "
                                       f"--var ARCHIVE_BATCH={batch} "
                                       + (f"--var ARCHIVE_LOCK_WAIT_MINS={lock_wait} " if lock_wait else "")
                                       + (f"--var ARCHIVE_SLICE_SECS={slice_secs} " if slice_secs else "")
                                       + f"--wait-mins {wait}"}
        return subprocess.run(["bash", str(SCRIPT), "--from-ssh"], env=env, input=buf.getvalue(),
                              capture_output=True, timeout=60)

    def archive_lock_wait(self, root, *extra):
        """Run --target archive --step lock-wait over ssh, with nothing on stdin."""
        env = {"PATH": os.environ["PATH"], "USNM_BOINC_CONF": self.conf.name,
               "USNM_BOINC_ARCHIVE_ROOT": str(root / "archive"), "USNM_BOINC_STEP_RUN": str(root),
               "USNM_BOINC_ARCHIVE_HANDOFF_DIR": str(root / "handoff"),
               "SSH_ORIGINAL_COMMAND": " ".join(("--env prod --target archive --step lock-wait", *extra))}
        return subprocess.run(["bash", str(SCRIPT), "--from-ssh"], env=env, stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=60)

    def archive_root(self, d):
        """A scratch archive root whose archive_history.py logs its arguments and prints a receipt."""
        root = Path(d)
        (root / "archive").mkdir()
        (root / "archive" / "archive_history.py").write_text(
            "import json, sys\n"
            "open(sys.argv[0] + '.log', 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
            "print(json.dumps({'event': 'boinc_archive_bridge', 'apply': '--apply' in sys.argv}))\n")
        return root

    @staticmethod
    def batch_files(batch="0016", manifest=b'{"pages": []}', **receipt):
        import hashlib
        import json
        body = {"step": "dispatch", "complete": True, "batch": batch,
                "manifest_sha256": hashlib.sha256(manifest).hexdigest(), **receipt}
        return [("manifest.json", manifest), ("receipts/dispatch.json", json.dumps(body).encode())]

    def test_archive_bridge_receives_the_batch_then_dry_runs_and_applies(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.archive_root(d)
            done = self.archive(root, self.batch_files())
            self.assertEqual(done.returncode, 0, done.stderr)
            batch = root / "archive/batches/0016"
            self.assertEqual((batch / "manifest.json").read_bytes(), b'{"pages": []}')
            self.assertTrue((batch / "receipts/dispatch.json").is_file())
            self.assertEqual(batch.stat().st_mode & 0o777, 0o700)
            calls = (root / "archive/archive_history.py.log").read_text().splitlines()
            common = f"bridge --batch-dir {batch} --handoff-dir {root / 'handoff'} --results {root / 'results'}"
            self.assertEqual(calls, [common, common + " --apply --confirm-controller-paused"])
            self.assertIn(b'"apply": true', done.stdout)
            # Sent again (a resume): the same files are taken, and the step runs again.
            done = self.archive(root, self.batch_files())
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(len((root / "archive/archive_history.py.log").read_text().splitlines()), 4)

    def test_archive_bridge_passes_the_lock_wait_to_the_apply_only(self):
        # #2118: under the controller's pause the wait for the step locks is kept short.
        with tempfile.TemporaryDirectory() as d:
            root = self.archive_root(d)
            done = self.archive(root, self.batch_files(), lock_wait="5")
            self.assertEqual(done.returncode, 0, done.stderr)
            batch = root / "archive/batches/0016"
            calls = (root / "archive/archive_history.py.log").read_text().splitlines()
            common = f"bridge --batch-dir {batch} --handoff-dir {root / 'handoff'} --results {root / 'results'}"
            self.assertEqual(calls, [common, common + " --apply --confirm-controller-paused --lock-wait-mins 5"])

    def test_archive_bridge_in_slices_applies_without_a_dry_run(self):
        for lock_wait in (None, "5"):
            with self.subTest(lock_wait=lock_wait), tempfile.TemporaryDirectory() as d:
                root = self.archive_root(d)
                done = self.archive(root, self.batch_files(), lock_wait=lock_wait, slice_secs="20")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual((root / "archive/archive_history.py.log").read_text().splitlines(), [
                    f"bridge --batch-dir {root / 'archive/batches/0016'} --handoff-dir {root / 'handoff'} "
                    f"--results {root / 'results'} --apply --confirm-controller-paused "
                    + ("--lock-wait-mins 5 " if lock_wait else "")
                    + f"--slice-secs 20 --dispatch-root {root / 'handoff-root'}"])

    def test_archive_bridge_leaves_kept_pages_out_only_when_the_host_says_so(self):
        # #2508: kept-scans alone, which other steps use, changes nothing here.
        conf = Path(self.conf.name)
        with tempfile.TemporaryDirectory() as d:
            root = self.archive_root(d)
            log = root / "archive/archive_history.py.log"
            switch, kept = conf / "archive-leave-kept-pages", conf / "kept-scans"
            kept.write_text("/kept/one\n\n/kept/two")
            self.assertEqual(self.archive(root, self.batch_files()).returncode, 0)
            self.assertNotIn("kept", log.read_text())
            switch.touch()
            self.assertEqual(self.archive(root, self.batch_files()).returncode, 0)
            dry, apply = log.read_text().splitlines()[-2:]
            # The controller is paused: only the apply looks at the kept store.
            self.assertNotIn("kept", dry)
            self.assertRegex(apply, r" --apply --confirm-controller-paused --leave-kept-pages "
                                    r"--time-limit-mins \d+ --scan-stage \S+ --kept-root /kept/one --kept-root /kept/two$")
            # The rules are those of the steps that mount the directories.
            kept.write_text("/kept/one/\n/kept/one\n")
            self.assertEqual(self.archive(root, self.batch_files()).returncode, 0)
            self.assertTrue(log.read_text().endswith(" --kept-root /kept/one\n"))
            runs = log.read_text()
            for bad in ("/kept/a b\n", "/kept/../x\n", "/\n", "/project\n", "/handoff-state/\n", "".join(f"/kept/{n}\n" for n in range(9))):
                with self.subTest(bad=bad):
                    kept.write_text(bad)
                    done = self.archive(root, self.batch_files())
                    self.assertNotEqual(done.returncode, 0)
                    self.assertIn(b"kept-scans", done.stderr)
                    self.assertEqual(log.read_text(), runs)
            kept.unlink()
            done = self.archive(root, self.batch_files())
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn(b"names no directory", done.stderr)
            self.assertNotIn("kept", log.read_text().splitlines()[-1])

    def test_archive_lock_wait_runs_the_tools_bridge_locks_step(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.archive_root(d)
            log = root / "archive/archive_history.py.log"
            done = self.archive_lock_wait(root, "--wait-mins 5")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(log.read_text().splitlines(), [f"bridge-locks --handoff-dir {root / 'handoff'}"])
            done = self.archive_lock_wait(root, "--var ARCHIVE_LOCK_WAIT_MINS=20", "--wait-mins 21")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(log.read_text().splitlines()[-1],
                             f"bridge-locks --handoff-dir {root / 'handoff'} --lock-wait-mins 20")
            # Nothing is received and no batch directory is made.
            self.assertFalse((root / "archive/batches").exists())
            # The tool's refusal (the locks stayed held, or a tool without the step) fails the step.
            (root / "archive/archive_history.py").write_text("import sys\nsys.exit(1)\n")
            done = self.archive_lock_wait(root, "--wait-mins 5")
            self.assertNotEqual(done.returncode, 0)
            self.assertIn("were not free in time", done.stderr)
            for extra, why in ((("--var ARCHIVE_BATCH=0016", "--wait-mins 5"), "ARCHIVE_LOCK_WAIT_MINS=<N>"),
                               (("--var ARCHIVE_LOCK_WAIT_MINS=x", "--wait-mins 5"), "ARCHIVE_LOCK_WAIT_MINS=<N>"),
                               ((), "--wait-mins is required")):
                with self.subTest(extra=extra):
                    done = self.archive_lock_wait(root, *extra)
                    self.assertNotEqual(done.returncode, 0)
                    self.assertIn(why, done.stderr)

    def test_archive_bridge_done_batch_prints_its_receipt_and_runs_nothing(self):
        import hashlib
        import json
        with tempfile.TemporaryDirectory() as d:
            root = self.archive_root(d)
            self.assertEqual(self.archive(root, self.batch_files()).returncode, 0)
            sha = hashlib.sha256(b'{"pages": []}').hexdigest()
            (root / "archive/batches/0016/receipts/bridge.json").write_text(json.dumps(
                {"step": "bridge", "batch": "0016", "complete": True, "manifest_sha256": sha,
                 "workunits": [1, 2, 3]}))
            done = self.archive(root, self.batch_files())
            self.assertEqual(done.returncode, 0, done.stderr)
            line = json.loads(done.stdout.decode().strip().splitlines()[-1])
            self.assertEqual((line["already"], line["workunits"], line["manifest_sha256"]), (True, 3, sha))
            self.assertEqual(len((root / "archive/archive_history.py.log").read_text().splitlines()), 2)

    def test_archive_bridge_refuses_anything_but_the_batch_files(self):
        with tempfile.TemporaryDirectory() as d:
            root = self.archive_root(d)
            files = self.batch_files()
            for members, why in (
                    (files + [("receipts/other.json", b"{}")], b"not a batch manifest"),
                    (files[:1], b"must hold manifest.json and receipts/dispatch.json"),
                    ([("../manifest.json", files[0][1]), files[1]], b"not a batch manifest"),
                    (self.batch_files(complete=False), b"complete receipt"),
                    (self.batch_files(batch="0017"), b"complete receipt"),
                    ([files[0], self.batch_files(manifest=b"other")[1]], b"complete receipt")):
                with self.subTest(why=why):
                    done = self.archive(root, members)
                    self.assertNotEqual(done.returncode, 0)
                    self.assertIn(why, done.stderr)
            self.assertFalse((root / "archive/batches/0016").exists())
            self.assertFalse((root / "archive/archive_history.py.log").exists())
            # A batch already here with another manifest stays as it is.
            self.assertEqual(self.archive(root, files).returncode, 0)
            done = self.archive(root, self.batch_files(manifest=b'{"pages": [1]}'))
            self.assertNotEqual(done.returncode, 0)
            self.assertIn(b"another manifest.json", done.stderr)
            self.assertEqual((root / "archive/batches/0016/manifest.json").read_bytes(), b'{"pages": []}')
            self.assertEqual([p.name for p in (root / "archive/batches").iterdir()], ["0016"])

    def test_archive_bridge_takes_one_batch_var_only(self):
        for command, why in (
                ("--env prod --target archive --step db --var ARCHIVE_BATCH=0016 --wait-mins 5", "--step bridge"),
                ("--env prod --target archive --step bridge --wait-mins 5", "ARCHIVE_BATCH=<NNNN>"),
                ("--env prod --target archive --step bridge --var ARCHIVE_BATCH=16 --wait-mins 5", "ARCHIVE_BATCH=<NNNN>"),
                ("--env prod --target archive --step bridge --var ARCHIVE_BATCH=0016 --var JOB_ID=x --wait-mins 5",
                 "ARCHIVE_BATCH=<NNNN>"),
                ("--env prod --target archive --step bridge --var ARCHIVE_LOCK_WAIT_MINS=5 "
                 "--var ARCHIVE_BATCH=0016 --wait-mins 5", "ARCHIVE_BATCH=<NNNN>"),
                ("--env prod --target archive --step bridge --var ARCHIVE_BATCH=0016 "
                 "--var ARCHIVE_LOCK_WAIT_MINS=5 --var ARCHIVE_LOCK_WAIT_MINS=6 --wait-mins 5", "ARCHIVE_BATCH=<NNNN>"),
                ("--env prod --target archive --step bridge --var ARCHIVE_BATCH=0016 "
                 "--var ARCHIVE_LOCK_WAIT_MINS=-1 --wait-mins 5", "ARCHIVE_BATCH=<NNNN>"),
                ("--env prod --target archive --step bridge --var ARCHIVE_BATCH=0016 "
                 "--var ARCHIVE_SLICE_SECS=200 --wait-mins 5", "ARCHIVE_BATCH=<NNNN>"),
                ("--env prod --target archive --step bridge --var ARCHIVE_BATCH=0016 "
                 "--var ARCHIVE_SLICE_SECS=20 --var ARCHIVE_LOCK_WAIT_MINS=5 --wait-mins 5", "ARCHIVE_BATCH=<NNNN>"),
                # One --var that holds two settings is not two.
                ("--env prod --target archive --step bridge "
                 "--var 'ARCHIVE_BATCH=0016 ARCHIVE_SLICE_SECS=20' --wait-mins 5", "ARCHIVE_BATCH=<NNNN>"),
                ("--env prod --target archive --step bridge --var ARCHIVE_BATCH=0016 "
                 "--var 'ARCHIVE_LOCK_WAIT_MINS=5 ARCHIVE_SLICE_SECS=20' --wait-mins 5", "ARCHIVE_BATCH=<NNNN>")):
            with self.subTest(command=command):
                done = self.run_step(ssh=command)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(why, done.stderr)
        done = self.run_step("--env", "prod", "--target", "archive", "--step", "bridge",
                             "--var", "ARCHIVE_BATCH=0016", "--what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("batches/0016", done.stdout)

    def write_handoff_env(self, **changes):
        settings = dict(HANDOFF_SETTINGS, **changes)
        Path(self.conf.name, "handoff.env").write_text(
            "".join(f"{k}={v}\n" for k, v in settings.items() if v is not None))

    def test_handoff_backend_must_match_controller_before_launch(self):
        azure = HANDOFF_SETTINGS["HANDOFF_URL"]
        for actual, expected, passes in (
                (azure, "/handoff-state", False),
                ("/handoff-state", azure, False),
                ("/handoff-state", None, False),
                ("/handoff-state", "/handoff-state", True),
                (azure, "https://other.blob.core.windows.net/boinc-handoff", False),
                (azure, azure, True)):
            with self.subTest(actual=actual, expected=expected):
                self.write_handoff_env(HANDOFF_URL=actual)
                marker = "" if expected is None else f" --var EXPECTED_HANDOFF_URL={expected}"
                done = self.run_step(ssh="usnm-boinc-step --env prod --target handoff --step claim"
                                         + marker + " --what-if")
                if passes:
                    self.assertEqual(done.returncode, 0, done.stderr)
                else:
                    self.assertNotEqual(done.returncode, 0)
                    self.assertRegex(done.stderr, "backend mismatch|requires EXPECTED_HANDOFF_URL")

    def test_handoff_runs_the_job_command_with_the_hosts_settings(self):
        self.write_handoff_env()
        done = self.run_step(ssh="usnm-boinc-step --env prod --target handoff --step claim "
                                 "--var HANDOFF_MANIFEST=pages-v1/manifest.parquet --var CLAIM_NONCE=abcdefgh12 "
                                 "--var CLAIM_MAX=5 --var CLAIM_QUEUES=ocr-bulk,ocr-priority "
                                 "--var CLAIM_LEASE_HOURS=36 --var CLAIM_LANGUAGES=eng --wait-mins 30 --what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("localhost/usnm-boinc-bridge:abc's handoff-job.sh", done.stdout)
        self.assertIn("handoff.env", done.stdout)
        self.assertIn("HANDOFF_STEP=claim", done.stdout)
        self.assertNotIn("BRIDGE_STEP", done.stdout)
        for command in ("--env prod --target handoff --step collect --var JOB_IDS=" + "a" * 64 +
                        " --var COLLECT_PARALLEL=4 --what-if",
                        "--env prod --target handoff --step collect --var JOB_ID=" + "a" * 64 +
                        " --var HOST_ID=7 --what-if",
                        "--env prod --target handoff --step release --var HANDOFF_DOCS=a_b,c_d --what-if",
                        "--env prod --target handoff --step dead-letter --var JOB_IDS=" + "a" * 64 + " --what-if",
                        # #1457: claimed pages whose JP2 LoC holds cut short.
                        "--env prod --target handoff --step dead-letter --var SOURCE_TRUNCATED_DOCS=a_b:" + "d" * 64 +
                        ",c_d:" + "e" * 64 + " --what-if",
                        "--env prod --target handoff --step export --var HANDOFF_PAGES=sn1/1890-05-03/ed-1/seq-7"
                        " --var HANDOFF_BATCH=nbu_gage --var HANDOFF_PLAN=queue-feed-1"
                        " --var HANDOFF_MANIFEST=pages-v1/manifest.parquet --var ENGINE_IMAGE=sha256:" + "c" * 64 +
                        " --var HANDOFF_SCANS=keep/nbu_gage/sn1/1890-05-03/1/7.jp2 --var HANDOFF_JOBS=" + "d" * 64 +
                        " --var HANDOFF_CLAIMS=1 --what-if",
                        # #2387: one export run for all of an execution's batches.
                        "--env prod --target handoff --step export --var HANDOFF_PAGES=sn1/1890-05-03/ed-1/seq-7,"
                        "sn2/1890-05-03/ed-1/seq-1 --var HANDOFF_BATCHES=nbu_gage,dlc_aaa --var EXPORT_TOGETHER=1"
                        " --var HANDOFF_PLAN=queue-feed-1 --var HANDOFF_MANIFEST=pages-v1/manifest.parquet"
                        " --var ENGINE_IMAGE=sha256:" + "c" * 64 +
                        " --var HANDOFF_SCANS=keep/nbu_gage/sn1/1890-05-03/1/7.jp2,keep/dlc_aaa/sn2/1890-05-03/1/1.jp2"
                        " --var HANDOFF_CLAIMS=1 --what-if",
                        # A resumed export of several batches names each journal's page (8 Dec).
                        "--env prod --target handoff --step export --var HANDOFF_PAGES=sn1/1890-05-03/ed-1/seq-7,"
                        "sn2/1890-05-03/ed-1/seq-1 --var HANDOFF_BATCHES=nbu_gage,dlc_aaa --var EXPORT_TOGETHER=1"
                        " --var HANDOFF_PLAN=queue-feed-1 --var HANDOFF_MANIFEST=pages-v1/manifest.parquet"
                        " --var ENGINE_IMAGE=sha256:" + "c" * 64 +
                        " --var HANDOFF_SCANS=keep/nbu_gage/sn1/1890-05-03/1/7.jp2,keep/dlc_aaa/sn2/1890-05-03/1/1.jp2"
                        " --var HANDOFF_JOBS=" + "d" * 64 + "," + "e" * 64 +
                        " --var HANDOFF_JOB_PAGES=sn1/1890-05-03/ed-1/seq-7,sn2/1890-05-03/ed-1/seq-1"
                        " --var HANDOFF_CLAIMS=1 --what-if"):
            with self.subTest(command=command):
                done = self.run_step(ssh=command)
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_export_takes_every_variable_the_controller_sends(self):
        # 8 Dec: the controller sent HANDOFF_JOB_PAGES on a resumed export of several batches and
        # the step refused it over ssh, so every tick's export failed. The controller's export
        # variables and the step's list are read from the two files and compared here.
        tree = ast.parse((SCRIPT.parent / "batch_scheduler.py").read_text())
        export = next(node for node in ast.walk(tree)
                      if isinstance(node, ast.FunctionDef) and node.name == "export"
                      and any(isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                              and call.func.attr == "step"
                              and [arg.value for arg in call.args if isinstance(arg, ast.Constant)]
                              == ["handoff", "export"] for call in ast.walk(node)))
        sent = set()
        for node in ast.walk(export):
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                    and getattr(node.value.func, "id", "") == "dict"
                    and getattr(node.targets[0], "id", "") == "variables"):
                sent.update(keyword.arg for keyword in node.value.keywords)
            if (isinstance(node, ast.Subscript) and getattr(node.value, "id", "") == "variables"
                    and isinstance(node.slice, ast.Constant)):
                sent.add(node.slice.value)
        self.assertLessEqual({"HANDOFF_PAGES", "HANDOFF_BATCHES", "HANDOFF_JOB_PAGES"}, sent)
        allowed = re.search(r'^HANDOFF_EXPORT_VARS="([^"]*)"$', SCRIPT.read_text(), re.M).group(1).split()
        self.assertEqual(sent - set(allowed), set())

    def test_handoff_takes_only_its_steps_inputs(self):
        self.write_handoff_env()
        for command, message in (
            ("--env prod --target handoff --step claim --var QUEUE_URL=https://evil --what-if", "set by the host"),
            ("--env prod --target handoff --step collect --var HANDOFF_URL=https://evil --what-if", "set by the host"),
            ("--env prod --target handoff --step collect --var HANDOFF_STEP=export --what-if", "set by the host"),
            ("--env prod --target handoff --step collect --var IDENTITY_ENDPOINT=http://x --what-if", "set by the host"),
            ("--env prod --target handoff --step collect --var AZURE_CLIENT_ID=x --what-if", "steer the shell"),
            ("--env prod --target handoff --step collect --var HANDOFF_SPOOL=/project/x --what-if", "takes only"),
            ("--env prod --target handoff --step claim --var JOB_ID=" + "a" * 64 + " --what-if", "takes only"),
            ("--env prod --target handoff --step release --var CLAIM_NONCE=abcdefgh12 --what-if", "takes only"),
            ("--env prod --target handoff --step export --var JOB_ID=" + "a" * 64 + " --what-if", "takes only"),
            ("--env prod --target handoff --step texts-export --what-if", "stays in Azure"),
        ):
            with self.subTest(command=command):
                done = self.run_step(ssh=command)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(message, done.stderr)
        # As root on the host too: a hand-off step never takes another input.
        done = self.run_step("--env", "prod", "--target", "handoff", "--step", "collect",
                             "--var", "KEY_VAULT_NAME=kv2", "--what-if")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("takes only", done.stderr)

    def test_handoff_renew_takes_its_own_inputs_and_the_runners_scope(self):
        # #2146: the controller renews its plan's held claims; the summary goes under the plan's
        # reports, by the runner's BATCH_SCOPE, never the caller's.
        self.write_handoff_env()
        renew = ("usnm-boinc-step --env prod --target handoff --step renew --var HANDOFF_RENEW=a_b:" + "d" * 64 +
                 " --var CLAIM_LEASE_HOURS=36 --var RENEW_NONCE=abcdefgh12 --wait-mins 30")
        done = self.run_step(ssh=renew + " --var PLAN_SCOPE=queue-feed-13 --what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = [line.strip() for line in done.stdout.splitlines()]
        self.assertIn("HANDOFF_STEP=renew", lines)
        self.assertIn("BATCH_SCOPE=queue-feed-13", lines)
        self.assertFalse([line for line in lines if line.startswith("PLAN_SCOPE")])
        done = self.run_step(ssh=renew + " --what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("BATCH_SCOPE", done.stdout)
        for extra in (" --var BATCH_SCOPE=other", " --var HANDOFF_DOCS=a_b", " --var CLAIM_MAX=5",
                      " --var LOCK_HOLDER=x"):
            with self.subTest(extra=extra):
                done = self.run_step(ssh=renew + extra + " --what-if")
                self.assertNotEqual(done.returncode, 0)

    def test_handoff_retire_settled_takes_its_own_inputs_and_the_runners_scope(self):
        self.write_handoff_env()
        step = ("usnm-boinc-step --env prod --target handoff --step retire-settled --var HANDOFF_RETIRE=a_b:" +
                "d" * 64 + ":" + "e" * 64 + " --var RETIRE_NONCE=abcdefgh12 --var RETIRE_CONFIRM=1 --wait-mins 30")
        reread = "a_b:" + "f" * 64 + ":2026-12-13T10:00:00.123456Z:" + "e" * 64
        done = self.run_step(ssh=step + " --var HANDOFF_REREAD=" + reread + " --var PLAN_SCOPE=queue-feed-13 --what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = [line.strip() for line in done.stdout.splitlines()]
        self.assertIn("HANDOFF_STEP=retire-settled", lines)
        self.assertIn("HANDOFF_REREAD=" + reread, lines)
        self.assertIn("BATCH_SCOPE=queue-feed-13", lines)
        done = self.run_step(ssh=step + " --var HANDOFF_SETTLED=" + reread + " --what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("HANDOFF_SETTLED=" + reread, [line.strip() for line in done.stdout.splitlines()])
        for extra in (" --var BATCH_SCOPE=other", " --var HANDOFF_RENEW=a_b", " --var LOCK_HOLDER=x"):
            with self.subTest(extra=extra):
                done = self.run_step(ssh=step + extra + " --what-if")
                self.assertNotEqual(done.returncode, 0)

    def test_handoff_superseding_dead_letter_is_the_operators_only(self):
        # #1417: root on the host may settle a page claimed again after its dead letter; the
        # controller's key may not.
        self.write_handoff_env()
        done = self.run_step("--env", "prod", "--target", "handoff", "--step", "dead-letter",
                             "--var", "SUPERSEDES_FAILED_JOB=" + "a" * 64,
                             "--var", "CONFIRM_MESSAGE_SHA256=" + "b" * 64, "--wait-mins", "10", "--what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("HANDOFF_STEP=dead-letter", done.stdout)
        for var in ("SUPERSEDES_FAILED_JOB=" + "a" * 64, "CONFIRM_MESSAGE_SHA256=" + "b" * 64):
            with self.subTest(var=var):
                done = self.run_step(ssh="usnm-boinc-step --env prod --target handoff --step dead-letter "
                                         f"--var {var} --what-if")
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("takes only JOB_IDS", done.stderr)
        # Only dead-letter takes them.
        done = self.run_step("--env", "prod", "--target", "handoff", "--step", "release",
                             "--var", "SUPERSEDES_FAILED_JOB=" + "a" * 64, "--what-if")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("takes only", done.stderr)

    def test_handoff_retry_is_the_operators_only_and_mounts_an_archive_read_only(self):
        # #1938: root on the host prepares a failed container page's retry; the controller's key
        # may not. An archive copy goes in read-only, from a directory under a configured root.
        self.write_handoff_env()
        job = "a" * 64
        base = ["--env", "prod", "--target", "handoff", "--step", "retry", "--wait-mins", "10", "--what-if",
                "--var", "RETRY_JOB=" + job, "--var", "RETRY_NONCE=" + "0" * 32,
                "--var", "RETRY_IMAGE=sha256:" + "b" * 64, "--var", "RETRY_APP_VERSION=106",
                "--var", "RETRY_REASON=slow-class", "--var", "RETRY_REVIEWED=reviewed"]
        done = self.run_step(*base)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("HANDOFF_STEP=retry", done.stdout)
        done = self.run_step(ssh="usnm-boinc-step " + " ".join(base[:6]) + " --var RETRY_JOB=" + job)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("isn't allowed over ssh", done.stderr)
        for var in ("JOB_IDS=" + job, "SUPERSEDES_FAILED_JOB=" + job):
            with self.subTest(var=var):
                done = self.run_step(*base, "--var", var)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("takes only", done.stderr)
        # The host's kept-scans file gives the retry the kept store (#2508): each directory that
        # is there is mounted read-only, and one that is not is still named.
        kept = (Path(self.conf.name) / "kept").resolve()
        kept.mkdir()
        kept_file = Path(self.conf.name) / "kept-scans"
        kept_file.write_text(f"{kept}\n/nowhere/kept\n")
        done = self.run_step(*base)
        self.assertEqual(done.returncode, 0, done.stderr)
        # At their own paths: a link the cold mover left still leads into a listed directory.
        self.assertIn(f"USNM_KEPT_SCANS={kept}:/nowhere/kept (1 mounted read-only", done.stdout)
        self.assertIn("/nowhere/kept is not there", done.stderr)
        # One that does not answer in time is left out as well, and the step goes on.
        done = self.run_step(*base, env={"USNM_BOINC_KEPT_SCANS_SECS": "0"})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(f"{kept} is not there or does not answer", done.stderr)
        self.assertIn(f"USNM_KEPT_SCANS={kept}:/nowhere/kept (0 mounted", done.stdout)
        done = self.run_step("--env", "prod", "--step", "native-spot", "--what-if")
        self.assertIn(f"USNM_KEPT_SCANS={kept}:/nowhere/kept", done.stdout + done.stderr)
        done = self.run_step("--env", "prod", "--target", "handoff", "--step", "claim", "--what-if")
        self.assertNotIn("USNM_KEPT_SCANS", done.stdout)
        # A trailing slash, a repeat and a link to a listed directory give one mount each
        # destination: two mounts would share one, which podman refuses.
        alias = kept.parent / "kept-alias"
        alias.symlink_to(kept)
        kept_file.write_text(f"{kept}/\n{kept}\n{kept}//\n{alias}/\n")
        done = self.run_step(*base)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(f"USNM_KEPT_SCANS={kept}:{alias} (2 mounted read-only", done.stdout)
        # A place the container uses itself is refused by name and when a link leads there.
        taken, whole = kept.parent / "kept-taken", kept.parent / "kept-whole"
        taken.symlink_to("/usr")
        whole.symlink_to("/")
        for bad in (f"{kept}//keep", f"{kept}/./keep", "/", f"{kept}/.", "/project", "/handoff-state/",
                    "/retry-journal/x", "/var", "/tmp", str(taken), str(whole)):
            with self.subTest(bad=bad):
                kept_file.write_text(bad + "\n")
                done = self.run_step(*base)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("kept-scans:", done.stderr)
        kept_file.write_text("relative/kept\n")
        done = self.run_step(*base)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("kept-scans: each line is an absolute path", done.stderr)
        kept_file.unlink()
        done = self.run_step(*base)
        self.assertNotIn("USNM_KEPT_SCANS", done.stdout)
        evidence = Path(self.conf.name) / "evidence"
        archive = evidence / "queue-feed-old"
        archive.mkdir(parents=True)
        env = {**os.environ, "USNM_BOINC_CONF": self.conf.name,
               "USNM_BOINC_RETRY_JOURNAL_ROOTS": str(evidence.resolve())}
        argv = ["bash", str(SCRIPT), *base, "--var", f"RETRY_JOURNAL_DIR={archive}"]
        done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(f"{archive.resolve()} mounted read-only at /retry-journal", done.stdout)
        self.assertIn("RETRY_JOURNAL_DIR=/retry-journal", done.stdout)
        self.assertNotIn(f"RETRY_JOURNAL_DIR={archive}", done.stdout)
        outside = Path(self.conf.name) / "elsewhere"
        outside.mkdir()
        for path in (outside, archive / "missing", "relative/dir"):
            with self.subTest(path=str(path)):
                argv = ["bash", str(SCRIPT), *base, "--var", f"RETRY_JOURNAL_DIR={path}"]
                done = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30)
                self.assertNotEqual(done.returncode, 0)

    def test_handoff_deadline_retry_is_the_operators_only(self):
        # #1417: root on the host may retry a dead-lettered page with another deadline; the
        # controller's key may not, though it may export what that recorded.
        self.write_handoff_env()
        done = self.run_step("--env", "prod", "--target", "handoff", "--step", "deadline-retry",
                             "--var", "SUPERSEDES_FAILED_JOB=" + "a" * 64, "--var", "TIMEOUT_SECS=3600",
                             "--var", "CONFIRM_MESSAGE_SHA256=" + "b" * 64, "--wait-mins", "10", "--what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("HANDOFF_STEP=deadline-retry", done.stdout)
        done = self.run_step(ssh="usnm-boinc-step --env prod --target handoff --step deadline-retry "
                                 "--var SUPERSEDES_FAILED_JOB=" + "a" * 64 + " --var TIMEOUT_SECS=3600 --what-if")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("isn't allowed over ssh", done.stderr)
        for var in ("JOB_IDS=" + "a" * 64, "HANDOFF_DEADLINE_RETRIES=" + "a" * 64):
            with self.subTest(var=var):
                done = self.run_step("--env", "prod", "--target", "handoff", "--step", "deadline-retry",
                                     "--var", var, "--what-if")
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("takes only", done.stderr)
        done = self.run_step(ssh="usnm-boinc-step --env prod --target handoff --step export "
                                 "--var HANDOFF_PAGES=sn1/1890-05-03/ed-1/seq-7 --var HANDOFF_BATCH=nbu_gage "
                                 "--var HANDOFF_PLAN=queue-feed-1 --var HANDOFF_MANIFEST=pages-v1/manifest.parquet "
                                 "--var ENGINE_IMAGE=sha256:" + "c" * 64 + " --var HANDOFF_CLAIMS=1 "
                                 "--var HANDOFF_DEADLINE_RETRIES=" + "d" * 64 + " --what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        for var in ("TIMEOUT_SECS=3600", "SUPERSEDES_FAILED_JOB=" + "a" * 64):
            with self.subTest(var=var):
                done = self.run_step(ssh="usnm-boinc-step --env prod --target handoff --step export "
                                         f"--var {var} --what-if")
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("takes only", done.stderr)

    def test_handoff_env_must_hold_exactly_the_jobs_settings(self):
        for changes, message in (
            ({"QUEUE_URL": None}, "doesn't set QUEUE_URL"),
            ({"IMDS_ENDPOINT": None}, "doesn't set IMDS_ENDPOINT"),
            ({"KEY_VAULT_NAME": "kv"}, "it takes only"),
            ({"COSMOS_ENDPOINT": ""}, "empty COSMOS_ENDPOINT"),
        ):
            with self.subTest(changes=changes):
                self.write_handoff_env(**changes)
                done = self.run_step("--env", "prod", "--target", "handoff", "--step", "collect",
                                     "--var", "JOB_ID=" + "a" * 64, "--what-if")
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(message, done.stderr)

    def test_handoff_env_may_set_the_optional_settings(self):
        for name in ("USNM_RECORD_EXPORTER_BUILD", "USNM_PAGE_TABLE_WRITE"):
            with self.subTest(name=name):
                self.write_handoff_env(**{name: "1"})
                done, envfile = self.run_for_real("--env", "prod", "--target", "handoff", "--step", "collect",
                                                  "--var", "JOB_ID=" + "a" * 64, "--wait-mins", "1")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn(name + "=1", envfile.splitlines())

    def run_for_real(self, *args, lock_wait=None, flock_script="exit 0\n", extra_env=None):
        # A fake podman copies the env file it is given; flock always gets the lock.
        bin_dir = Path(self.conf.name, "bin")
        bin_dir.mkdir(exist_ok=True)
        run_dir = Path(self.conf.name, "run")
        run_dir.mkdir(exist_ok=True)
        captured = Path(self.conf.name, "envfile")
        (bin_dir / "podman").write_text(
            "#!/usr/bin/env bash\n"
            "printf '%s\\n' \"$@\" > " + str(Path(self.conf.name, "podman-args")) + "\n"
            "while [ $# -gt 0 ]; do [ \"$1\" = --env-file ] && cp \"$2\" " + str(captured) + "; shift; done\n")
        (bin_dir / "flock").write_text("#!/usr/bin/env bash\n"
                                      "printf '%s\\n' \"$@\" > " +
                                      str(Path(self.conf.name, "flock-args")) + "\n" + flock_script)
        for tool in ("podman", "flock"):
            (bin_dir / tool).chmod(0o755)
        env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "USNM_BOINC_CONF": self.conf.name,
               "USNM_BOINC_STEP_RUN": str(run_dir),
               "USNM_BOINC_LOCK_LOG": str(Path(self.conf.name, "locks.jsonl"))}
        if lock_wait is not None:
            env["USNM_BOINC_STEP_LOCK_WAIT_SECS"] = lock_wait
        env.update(extra_env or {})
        done = subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=30)
        return done, captured.read_text() if captured.exists() else None

    def stopped_clock(self, lock_takes=0):
        """Settings for a run whose SECONDS moves only by `lock_takes` for each lock taken. The real
        one moves on whenever a second boundary passes, however short the step."""
        clock = Path(self.conf.name, "clock.sh")
        clock.write_text("unset SECONDS  # it loses its special meaning and becomes a plain variable\nSECONDS=0\n"
                         "flock() { local code=0; command flock \"$@\" || code=$?; "
                         f"SECONDS=$((SECONDS + {lock_takes})); return \"$code\"; }}\n")
        return {"BASH_ENV": str(clock)}

    def test_lock_wait_is_opt_in_and_consumes_the_existing_deadline(self):
        args = ("--env", "prod", "--step", "submit", "--wait-mins", "1")
        done, _ = self.run_for_real(*args)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(Path(self.conf.name, "flock-args").read_text().splitlines(), ["-n", "9"])
        done, _ = self.run_for_real(*args, lock_wait="2", extra_env=self.stopped_clock(lock_takes=1))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(Path(self.conf.name, "flock-args").read_text().splitlines(), ["-w", "2", "9"])
        argv = Path(self.conf.name, "podman-args").read_text().splitlines()
        self.assertEqual(argv[argv.index("--timeout") + 1], "59")

    def test_a_steps_own_lock_wait_replaces_the_hosts_and_is_bounded(self):
        # 20 minutes' wait inside a 50-minute budget, with the host's setting at 300.
        args = ("--env", "prod", "--step", "submit-remote", "--wait-mins", "50", "--lock-wait-secs", "1200")
        done, _ = self.run_for_real(*args, lock_wait="300", extra_env=self.stopped_clock())
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(Path(self.conf.name, "flock-args").read_text().splitlines(), ["-w", "1200", "9"])
        # 0 means no wait at all, whatever the host's setting says.
        done, _ = self.run_for_real(*args[:-1], "0", lock_wait="300")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(Path(self.conf.name, "flock-args").read_text().splitlines(), ["-n", "9"])
        self.assertTrue(Path(self.conf.name, "podman-args").exists())
        for wait, message in (("1201", "0..1200"), ("-1", "0..1200"), ("1.5", "0..1200"), ("x", "0..1200")):
            with self.subTest(wait=wait):
                Path(self.conf.name, "podman-args").unlink(missing_ok=True)
                Path(self.conf.name, "envfile").unlink(missing_ok=True)
                done, captured = self.run_for_real(*args[:-1], wait)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(message, done.stderr)
                self.assertIsNone(captured)
                self.assertFalse(Path(self.conf.name, "podman-args").exists())
        # Never as long as the step's own budget (here 10 minutes).
        Path(self.conf.name, "envfile").unlink(missing_ok=True)
        done, captured = self.run_for_real("--env", "prod", "--step", "submit-remote", "--wait-mins", "10",
                                           "--lock-wait-secs", "1200")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("shorter", done.stderr)
        self.assertIsNone(captured)

    def test_lock_timeout_and_invalid_wait_never_start_a_container(self):
        args = ("--env", "prod", "--step", "submit", "--wait-mins", "1")
        for wait, message in (("2", "still holds the lock"), ("60", "shorter"),
                              ("301", "0..300"), ("-1", "0..300"), ("1.5", "0..300")):
            with self.subTest(wait=wait):
                done, captured = self.run_for_real(*args, lock_wait=wait, flock_script="exit 1\n")
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(message, done.stderr)
                self.assertIsNone(captured)
                self.assertFalse(Path(self.conf.name, "podman-args").exists())

    @unittest.skipUnless(shutil.which("flock"), "native flock is required")
    def test_holder_records_really_run_and_name_the_holder_on_refusal(self):
        import fcntl
        import shlex

        root = Path(self.conf.name, "handoff-root").resolve()
        root.mkdir(mode=0o700)
        script = f'exec {shlex.quote(shutil.which("flock"))} "$@"\n'
        env = {"USNM_BOINC_HANDOFF_ROOT": str(root)}
        args = ("--env", "prod", "--step", "submit", "--wait-mins", "1")
        directory = Path(self.conf.name, "run")
        directory.mkdir()
        # The runner records itself (exclusive path, no shared flag, under set -u) while it runs.
        seen = Path(self.conf.name, "holder-seen")
        first = Path(self.conf.name, "first-bin")
        first.mkdir()
        (first / "podman").write_text(
            "#!/usr/bin/env bash\n"
            f"cp {shlex.quote(str(directory))}/usnm-boinc-step.lock.holder {shlex.quote(str(seen))}\n")
        (first / "podman").chmod(0o755)
        path = f"{first}:{Path(self.conf.name, 'bin')}:{os.environ['PATH']}"
        done, _ = self.run_for_real(*args, flock_script=script, extra_env={**env, "PATH": path})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(seen.exists(), "note-holder never recorded the runner")
        self.assertFalse((directory / "usnm-boinc-step.lock.holder").exists())
        # A refused runner names the live holder instead of "holder unknown".
        tool = Path(__file__).with_name("handoff_lock.py")
        subprocess.run(["python3", str(tool), "--root", str(root), "note-holder", "--lock-dir", str(directory),
                        "--lock", "usnm-boinc-step.lock", "--step", "bridge:other", "--pid", str(os.getpid())],
                       check=True, capture_output=True)
        with (directory / "usnm-boinc-step.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            done, _ = self.run_for_real(*args, flock_script=script, extra_env=env)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("bridge:other", done.stderr)
        self.assertNotIn("holder unknown", done.stderr)

    @unittest.skipUnless(shutil.which("flock"), "native flock is required")
    def test_real_mutex_refuses_overlap_times_out_and_then_accepts_a_released_lock(self):
        import fcntl
        import shlex

        args = ("--env", "prod", "--step", "submit", "--wait-mins", "1")
        directory = Path(self.conf.name, "run")
        directory.mkdir()
        script = f'exec {shlex.quote(shutil.which("flock"))} "$@"\n'
        with (directory / "usnm-boinc-step.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for wait in (None, "1"):
                done, captured = self.run_for_real(*args, lock_wait=wait, flock_script=script)
                self.assertNotEqual(done.returncode, 0)
                self.assertIsNone(captured)
                self.assertFalse(Path(self.conf.name, "podman-args").exists())
            release = threading.Timer(0.3, lambda: fcntl.flock(lock, fcntl.LOCK_UN))
            release.start()
            try:
                done, captured = self.run_for_real(*args, lock_wait="2", flock_script=script)
            finally:
                release.join()
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("BRIDGE_STEP=submit", captured)

    @unittest.skipUnless(shutil.which("flock"), "native flock is required")
    def test_handoff_steps_have_their_own_lock(self):
        import fcntl
        import shlex

        self.write_handoff_env()
        claim = ("--env", "prod", "--target", "handoff", "--step", "claim", "--wait-mins", "1")
        directory = Path(self.conf.name, "run")
        directory.mkdir()
        script = f'exec {shlex.quote(shutil.which("flock"))} "$@"\n'
        with (directory / "usnm-boinc-step.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            done, captured = self.run_for_real(*claim, flock_script=script)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("HANDOFF_STEP=claim", captured)
            for step in ("spool-out", "batch-inventory"):
                done, captured = self.run_for_real("--env", "prod", "--step", step, "--wait-mins", "1",
                                                   flock_script=script)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn(f"BRIDGE_STEP={step}", captured)
        Path(self.conf.name, "envfile").unlink(missing_ok=True)
        with (directory / "usnm-boinc-handoff.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            done, captured = self.run_for_real(*claim, flock_script=script)
            self.assertIn("another bridge step is running", done.stderr)
            self.assertIsNone(captured)

    def lock_events(self):
        log = Path(self.conf.name, "locks.jsonl")
        events = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        log.unlink(missing_ok=True)
        return events

    def test_lock_telemetry_logs_each_lock_taken_and_let_go(self):
        # Host locking design, stage 0: a line per lock taken, refused and let go, with the
        # wait and the hold, and no change to the locks themselves.
        args = ("--env", "prod", "--step", "submit-remote", "--wait-mins", "5")
        done, captured = self.run_for_real(*args, lock_wait="2", flock_script="sleep 0.2\nexit 0\n")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIsNotNone(captured)
        events = self.lock_events()
        self.assertEqual([(e["phase"], e["lock"], e["mode"]) for e in events],
                         [("acquired", "usnm-boinc-step.lock", "exclusive"),
                          ("released", "usnm-boinc-step.lock", "exclusive")])
        for e in events:
            self.assertEqual((e["event"], e["target"], e["step"]), ("boinc_lock", "bridge", "submit-remote"))
            self.assertIsInstance(e["secs"], float)
        self.assertGreaterEqual(events[0]["secs"], 0.2)
        # A refused lock is logged, and nothing was taken, so nothing is let go.
        Path(self.conf.name, "envfile").unlink()
        done, captured = self.run_for_real(*args, lock_wait="2", flock_script="exit 1\n")
        self.assertNotEqual(done.returncode, 0)
        self.assertIsNone(captured)
        self.assertEqual([(e["phase"], e["lock"]) for e in self.lock_events()],
                         [("refused", "usnm-boinc-step.lock")])
        # A journal that blocks doesn't hold the step up: logger is cut off after 2 s a line.
        logger = Path(self.conf.name, "bin", "logger")
        logger.write_text("#!/usr/bin/env bash\nsleep 30\n")
        logger.chmod(0o755)
        Path(self.conf.name, "envfile").unlink(missing_ok=True)
        started = time.monotonic()
        done, captured = self.run_for_real(*args, extra_env={"USNM_BOINC_LOCK_LOG": ""})
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIsNotNone(captured)
        self.assertLess(time.monotonic() - started, 15)
        logger.unlink()
        # Off, and a sink that can't be written: the step runs all the same.
        for extra in ({"USNM_BOINC_LOCK_TELEMETRY": "0"},
                      {"USNM_BOINC_LOCK_LOG": str(Path(self.conf.name, "missing", "locks.jsonl"))}):
            with self.subTest(extra=extra):
                Path(self.conf.name, "envfile").unlink(missing_ok=True)
                done, captured = self.run_for_real(*args, extra_env=extra)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIsNotNone(captured)
                self.assertEqual(self.lock_events(), [])

    @unittest.skipUnless(shutil.which("flock"), "native flock is required")
    def test_lock_telemetry_names_the_gate_the_shared_lock_and_the_plans_own(self):
        import shlex

        self.write_handoff_env()
        Path(self.conf.name, "run").mkdir()
        script = f'exec {shlex.quote(shutil.which("flock"))} "$@"\n'
        done, captured = self.run_for_real(
            "--env", "prod", "--target", "handoff", "--step", "collect", "--wait-mins", "1",
            "--var", "JOB_IDS=" + "a" * 64, "--var", "PLAN_SCOPE=native-feed-9", flock_script=script)
        self.assertEqual(done.returncode, 0, done.stderr)
        events = self.lock_events()
        taken = [(e["phase"], e["lock"], e["mode"]) for e in events]
        # The gate goes as soon as the hand-off lock is held; the other two go at the end.
        self.assertEqual(taken[:3], [("acquired", "usnm-boinc-handoff.lock.gate", "exclusive"),
                                     ("acquired", "usnm-boinc-handoff.lock", "shared"),
                                     ("released", "usnm-boinc-handoff.lock.gate", "exclusive")])
        self.assertEqual(sorted(taken[3:]), [
            ("acquired", "usnm-boinc-handoff.plan-native-feed-9.lock", "exclusive"),
            ("released", "usnm-boinc-handoff.lock", "shared"),
            ("released", "usnm-boinc-handoff.plan-native-feed-9.lock", "exclusive")])
        self.assertEqual({e["plan"] for e in events}, {"native-feed-9"})

    @unittest.skipUnless(shutil.which("flock"), "native flock is required")
    def test_retire_settled_takes_the_handoff_lock_alone_even_when_scoped(self):
        # It rewrites claim files another plan's claim step may also rewrite.
        import shlex

        self.write_handoff_env()
        Path(self.conf.name, "run").mkdir()
        script = f'exec {shlex.quote(shutil.which("flock"))} "$@"\n'
        done, _ = self.run_for_real(
            "--env", "prod", "--target", "handoff", "--step", "retire-settled", "--wait-mins", "1",
            "--var", "HANDOFF_RETIRE=a_b:" + "d" * 64 + ":" + "e" * 64, "--var", "RETIRE_NONCE=abcdefgh12",
            "--var", "PLAN_SCOPE=native-feed-9", flock_script=script)
        self.assertEqual(done.returncode, 0, done.stderr)
        taken = {(e["lock"], e["mode"]) for e in self.lock_events() if e["phase"] == "acquired"}
        self.assertIn(("usnm-boinc-handoff.lock", "exclusive"), taken)
        self.assertFalse([lock for lock, _ in taken if ".plan-" in lock], taken)

    @unittest.skipUnless(shutil.which("flock"), "native flock is required")
    def test_plan_scoped_steps_share_the_handoff_lock_and_take_their_plans_own(self):
        # #1836: plans that tick side by side run their hand-off steps at once, one per plan,
        # and a step without a scope (the archive's, an operator's) still excludes them all.
        import fcntl
        import shlex

        self.write_handoff_env()
        directory = Path(self.conf.name, "run")
        directory.mkdir()
        script = f'exec {shlex.quote(shutil.which("flock"))} "$@"\n'
        job = "JOB_IDS=" + "a" * 64

        def collect(*scope):
            Path(self.conf.name, "envfile").unlink(missing_ok=True)
            argv = ["--env", "prod", "--target", "handoff", "--step", "collect", "--wait-mins", "1",
                    "--var", job] + [arg for plan in scope for arg in ("--var", f"PLAN_SCOPE={plan}")]
            return self.run_for_real(*argv, flock_script=script)

        def inventory(plan):
            Path(self.conf.name, "envfile").unlink(missing_ok=True)
            return self.run_for_real("--env", "prod", "--step", "batch-inventory", "--wait-mins", "1",
                                     "--var", "BATCH_NONCE=" + "b" * 32, "--var", f"PLAN_SCOPE={plan}",
                                     flock_script=script)

        def renew(plan):
            Path(self.conf.name, "envfile").unlink(missing_ok=True)
            return self.run_for_real("--env", "prod", "--target", "handoff", "--step", "renew", "--wait-mins", "1",
                                     "--var", "HANDOFF_RENEW=a_b:" + "d" * 64, "--var", "CLAIM_LEASE_HOURS=36",
                                     "--var", "RENEW_NONCE=abcdefgh12", "--var", f"PLAN_SCOPE={plan}",
                                     flock_script=script)

        def export(batch):
            Path(self.conf.name, "envfile").unlink(missing_ok=True)
            return self.run_for_real("--env", "prod", "--target", "handoff", "--step", "export", "--wait-mins", "1",
                                     "--var", "HANDOFF_PLAN=p", "--var", "ENGINE_IMAGE=sha256:" + "c" * 64,
                                     "--var", f"HANDOFF_BATCH={batch}", "--var", "HANDOFF_MANIFEST=m/manifest.parquet",
                                     "--var", "HANDOFF_PAGES=sn1/1890-05-03/ed-1/seq-7",
                                     "--var", f"HANDOFF_SCANS=keep/{batch}/sn1/1890-05-03/1/7.jp2",
                                     "--var", "PLAN_SCOPE=native-feed-9", flock_script=script)

        with (directory / "usnm-boinc-handoff.lock").open("w") as other:
            # Another plan's scoped step holds the hand-off lock shared.
            fcntl.flock(other, fcntl.LOCK_SH)
            # renew (#2146) rewrites claim files another plan's collect may rewrite: it waits
            # for the hand-off lock alone, even with a scope.
            done, captured = renew("native-feed-9")
            self.assertIn("another bridge step is running", done.stderr)
            self.assertIsNone(captured)
            # A Penn State export looks for its pages' jobs in every plan (#1592): alone as well.
            done, captured = export("psu_pst_test")
            self.assertIn("another bridge step is running", done.stderr)
            self.assertIsNone(captured)
            done, captured = export("nbu_gage")
            self.assertNotIn("another bridge step is running", done.stderr)
            done, captured = collect("native-feed-9")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("HANDOFF_STEP=collect", captured)
            self.assertNotIn("PLAN_SCOPE", captured)
            done, captured = inventory("native-feed-9")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("BATCH_SCOPE=native-feed-9", captured.splitlines())
            self.assertNotIn("PLAN_SCOPE", captured)
            # A step without a scope wants the lock to itself.
            done, captured = collect()
            self.assertIn("another bridge step is running", done.stderr)
            self.assertIsNone(captured)
        # With nothing else holding the hand-off lock it runs, its report under the plan's scope.
        done, captured = renew("native-feed-9")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("BATCH_SCOPE=native-feed-9", captured.splitlines())
        with (directory / "usnm-boinc-handoff.plan-native-feed-9.lock").open("w") as same:
            fcntl.flock(same, fcntl.LOCK_EX)
            for run in (lambda: collect("native-feed-9"), lambda: inventory("native-feed-9")):
                done, captured = run()
                self.assertIn("another bridge step is running", done.stderr)
                self.assertIsNone(captured)
            done, captured = collect("native-feed-8")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("HANDOFF_STEP=collect", captured)
        with (directory / "usnm-boinc-handoff.lock").open("w") as archive:
            # The archive's bridge step, or an operator's, holds it alone.
            fcntl.flock(archive, fcntl.LOCK_EX)
            done, captured = collect("native-feed-9")
            self.assertIn("another bridge step is running", done.stderr)
            self.assertIsNone(captured)
            done, captured = inventory("native-feed-8")
            self.assertIn("another bridge step is running", done.stderr)
            self.assertIsNone(captured)
        # The wait is shared by the two locks: shared hand-off lock, then the plan's.
        done, _ = collect("native-feed-9")
        self.assertEqual(done.returncode, 0, done.stderr)
        # Two plans' steps started in the same second get different container names.
        argv = Path(self.conf.name, "podman-args").read_text().splitlines()
        self.assertRegex(argv[argv.index("--name") + 1], r"^usnm-boinc-step-[0-9TZ]+-collect-native-feed-9-[0-9]+$")
        collect()
        argv = Path(self.conf.name, "podman-args").read_text().splitlines()
        self.assertRegex(argv[argv.index("--name") + 1], r"^usnm-boinc-step-[0-9TZ]+-collect$")

    @unittest.skipUnless(shutil.which("flock"), "native flock is required")
    def test_plan_scope_leaves_the_step_lock_alone(self):
        # Submits, spot checks and gold create workunits and change the trust list: one at a
        # time on the step lock, whatever the plan.
        import fcntl
        import shlex

        directory = Path(self.conf.name, "run")
        directory.mkdir()
        script = f'exec {shlex.quote(shutil.which("flock"))} "$@"\n'
        with (directory / "usnm-boinc-step.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            done, captured = self.run_for_real(
                "--env", "prod", "--step", "native-spot", "--wait-mins", "1",
                "--var", "BATCH_NONCE=" + "b" * 32, "--var", "PLAN_SCOPE=native-feed-9",
                flock_script=script)
            self.assertIn("another bridge step is running", done.stderr)
            self.assertIsNone(captured)
        done, captured = self.run_for_real(
            "--env", "prod", "--step", "native-spot", "--wait-mins", "1",
            "--var", "BATCH_NONCE=" + "b" * 32, "--var", "PLAN_SCOPE=native-feed-9", flock_script=script)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("BATCH_SCOPE=native-feed-9", captured.splitlines())
        Path(self.conf.name, "envfile").unlink()
        done, captured = self.run_for_real(
            "--env", "prod", "--step", "submit-remote", "--wait-mins", "1",
            "--var", "JOB_IDS=" + "a" * 64, "--var", "PLAN_SCOPE=native-feed-9", flock_script=script)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("SCOPE", captured)

    def test_plan_scope_refusals(self):
        self.write_handoff_env()
        nonce = "BATCH_NONCE=" + "b" * 32
        ssh = "--env prod --step batch-inventory --wait-mins 5 --what-if --var " + nonce
        done = self.run_step(ssh=ssh + " --var PLAN_SCOPE=native-feed-9")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("BATCH_SCOPE=native-feed-9", done.stdout)
        self.assertNotIn("PLAN_SCOPE", done.stdout)
        for bad, why in ((" --var PLAN_SCOPE=Native_9", "PLAN_SCOPE is a plan name"),
                         (" --var PLAN_SCOPE=", "PLAN_SCOPE is a plan name"),
                         (" --var PLAN_SCOPE=../x", "PLAN_SCOPE is a plan name"),
                         (" --var PLAN_SCOPE=a --var PLAN_SCOPE=b", "PLAN_SCOPE is given twice"),
                         # Only the runner sets the container's scope.
                         (" --var BATCH_SCOPE=native-feed-9", "BATCH_SCOPE is not a controller bridge-step input")):
            done = self.run_step(ssh=ssh + bad)
            self.assertNotEqual(done.returncode, 0, bad)
            self.assertIn(why, done.stderr, bad)
        for step in ("register-apps", "gold-onboard", "quality-stage"):
            done = self.run_step("--env", "prod", "--step", step, "--wait-mins", "5", "--what-if",
                                 "--var", "PLAN_SCOPE=native-feed-9")
            self.assertNotEqual(done.returncode, 0, step)
            self.assertIn(f"--step {step} takes no PLAN_SCOPE", done.stderr)
        done = self.run_step("--env", "prod", "--target", "handoff", "--step", "deadline-retry",
                             "--wait-mins", "5", "--what-if", "--var", "PLAN_SCOPE=native-feed-9")
        self.assertIn("takes no PLAN_SCOPE", done.stderr)
        done = self.run_step(ssh="--env prod --target handoff --step collect --wait-mins 5 --what-if "
                                 "--var JOB_IDS=" + "a" * 64 + " --var PLAN_SCOPE=main")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("SCOPE", done.stdout)

    def test_handoff_image_applies_to_handoff_steps_only(self):
        self.write_handoff_env()
        image = "sha256:" + "b" * 64
        handoff = Path(self.conf.name, "handoff-image")
        handoff.write_text(image + "\n")
        done = self.run_step("--env", "prod", "--target", "handoff", "--step", "collect",
                             "--var", "JOB_ID=" + "a" * 64, "--wait-mins", "30", "--what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(f"would run {image}'s handoff-job.sh", done.stdout)
        done = self.run_step("--env", "prod", "--step", "submit", "--wait-mins", "30", "--what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn(image, done.stdout)
        handoff.write_text("localhost/not-an-image-id\n")
        done = self.run_step("--env", "prod", "--target", "handoff", "--step", "collect",
                             "--var", "JOB_ID=" + "a" * 64, "--wait-mins", "30", "--what-if")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("handoff-image is not sha256", done.stderr)

    QWEN_SUBMIT = ("--env", "prod", "--step", "qwen-submit", "--wait-mins", "2",
                   "--var", "QWEN_CAMPAIGN=x08-probe", "--var", "QWEN_MAX=250")

    def run_qwen_submit(self, *extra, models="exit 0", submit=QWEN_SUBMIT, stderr=subprocess.PIPE):
        """(the run, its steps in order), each step as (name, is the step lock free, its settings)
        seen from inside the step's container. `models` is what the qwen-models container does."""
        import shlex

        bin_dir, run_dir = Path(self.conf.name, "bin"), Path(self.conf.name, "run")
        for directory in (bin_dir, run_dir):
            directory.mkdir(exist_ok=True)
        steps = Path(self.conf.name, "steps")
        steps.write_text("")
        flock, lock = shlex.quote(shutil.which("flock")), shlex.quote(str(run_dir / "usnm-boinc-step.lock"))
        podman = bin_dir / "podman"
        podman.write_text(
            "#!/usr/bin/env bash\n"
            "while [ $# -gt 0 ]; do [ \"$1\" != --env-file ] || envfile=$2; shift; done\n"
            "step=$(sed -n 's/^BRIDGE_STEP=//p' \"$envfile\")\n"
            f"if {flock} -n {lock} true; then free=free; else free=held; fi\n"
            f"echo \"$step $free $(grep ^QWEN_ \"$envfile\" | tr '\\n' ' ')\" >> {shlex.quote(str(steps))}\n"
            f"[ \"$step\" != qwen-models ] || {{ {models}; }}\n")
        podman.chmod(0o755)
        env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "USNM_BOINC_CONF": self.conf.name,
               "USNM_BOINC_STEP_RUN": str(run_dir),
               "USNM_BOINC_LOCK_LOG": str(Path(self.conf.name, "locks.jsonl"))}
        done = subprocess.run(["bash", str(SCRIPT), *submit, *extra],
                              env=env, stdout=subprocess.PIPE, stderr=stderr, text=True, timeout=30)
        seen = [line.split(maxsplit=2) for line in steps.read_text().splitlines()]
        return done, [(step, free, settings.split()) for step, free, settings in seen]

    @unittest.skipUnless(shutil.which("flock"), "native flock is required")
    def test_a_native_qwen_submit_checks_the_models_before_it_takes_the_step_lock(self):
        target = ("--var", "QWEN_TARGET=native-xiaomi")
        settings = ["QWEN_CAMPAIGN=x08-probe", "QWEN_MAX=250", "QWEN_TARGET=native-xiaomi"]
        done, steps = self.run_qwen_submit(*target)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(steps, [("qwen-models", "free", settings),
                                 ("qwen-submit", "held", [*settings, "QWEN_MODELS_PRECHECKED=1"])])
        # The caller reads one name, the submission's.
        self.assertRegex(done.stdout, r"\Ausnm-boinc-step-\S+-qwen-submit\n\Z")
        self.assertEqual([(e["phase"], e["lock"]) for e in self.lock_events()],
                         [("acquired", "usnm-boinc-models.lock"), ("released", "usnm-boinc-models.lock"),
                          ("acquired", "usnm-boinc-step.lock"), ("released", "usnm-boinc-step.lock")])

    @unittest.skipUnless(shutil.which("flock"), "native flock is required")
    def test_a_target_from_the_hosts_settings_counts_as_the_container_reads_it(self):
        bridge_env = Path(self.conf.name, "bridge.env")
        host = bridge_env.read_text()
        # With no --var at all, and with others. podman takes the last line of a name.
        for submit in (self.QWEN_SUBMIT[:6], self.QWEN_SUBMIT):
            for targets, native in ((("native-xiaomi",), True), (("container",), False),
                                    (("container", "native-8b"), True), (("native-8b", "container"), False)):
                with self.subTest(submit=submit, targets=targets):
                    bridge_env.write_text(host + "".join(f"QWEN_TARGET={target}\n" for target in targets))
                    done, steps = self.run_qwen_submit(submit=submit)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertEqual([(step, free) for step, free, _ in steps],
                                     [("qwen-models", "free")] * native + [("qwen-submit", "held")])
                    self.assertEqual("QWEN_MODELS_PRECHECKED=1" in steps[-1][2], native)

    @unittest.skipUnless(shutil.which("flock"), "native flock is required")
    def test_a_terminal_does_not_replace_the_hosts_first_setting(self):
        import fcntl
        import pty
        import struct
        import termios

        bridge_env = Path(self.conf.name, "bridge.env")
        bridge_env.write_text("QWEN_TARGET=native-8b\n" + bridge_env.read_text())
        master, terminal = pty.openpty()
        try:
            fcntl.ioctl(terminal, termios.TIOCSWINSZ, struct.pack("HHHH", 33, 90, 0, 0))
            done, steps = self.run_qwen_submit(stderr=terminal)
        finally:
            os.close(master)
            os.close(terminal)
        self.assertEqual(done.returncode, 0)
        self.assertEqual([step for step, _, _ in steps], ["qwen-models", "qwen-submit"])
        for _, _, settings in steps:
            self.assertIn("QWEN_TARGET=native-8b", settings)

    @unittest.skipUnless(shutil.which("flock"), "native flock is required")
    def test_an_image_without_the_model_step_leaves_the_check_to_the_submission(self):
        # bridge-job.sh ends with 1 when it refuses a step's name.
        done, steps = self.run_qwen_submit("--var", "QWEN_TARGET=native-8b", models="exit 1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("cannot check the model files before the step lock", done.stderr)
        self.assertEqual([step for step, _, _ in steps], ["qwen-models", "qwen-submit"])
        self.assertFalse([s for s in steps[1][2] if s.startswith("QWEN_MODELS")], steps)

    @unittest.skipUnless(shutil.which("flock"), "native flock is required")
    def test_a_failed_model_check_is_not_repeated_under_the_step_lock(self):
        # 65: a file is wrong or missing. The others: podman, and a container that was killed.
        for status in (65, 125, 137):
            with self.subTest(status=status):
                done, steps = self.run_qwen_submit("--var", "QWEN_TARGET=native-8b", models=f"exit {status}")
                self.assertEqual(done.returncode, 1, done.stderr)
                self.assertIn("the model files were not checked; nothing submitted", done.stderr)
                self.assertEqual(done.stdout, "")
                self.assertEqual([step for step, _, _ in steps], ["qwen-models"])
                self.assertEqual({e["lock"] for e in self.lock_events()}, {"usnm-boinc-models.lock"})

    @unittest.skipUnless(shutil.which("flock"), "native flock is required")
    def test_a_busy_model_check_refuses_the_submission_without_the_step_lock(self):
        import fcntl

        run_dir = Path(self.conf.name, "run")
        run_dir.mkdir()
        target = ("--var", "QWEN_TARGET=native-xiaomi")
        with (run_dir / "usnm-boinc-models.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for extra, said in (((), "another bridge step is running"),
                                (("--lock-wait-secs", "1"), "another bridge step still holds the lock after 1s")):
                with self.subTest(extra=extra):
                    done, steps = self.run_qwen_submit(*target, *extra)
                    self.assertEqual(done.returncode, 1, done.stderr)
                    self.assertIn(said, done.stderr)
                    self.assertIn("nothing submitted", done.stderr)
                    self.assertEqual((done.stdout, steps), ("", []))
                    self.assertEqual([(e["phase"], e["lock"]) for e in self.lock_events()],
                                     [("refused", "usnm-boinc-models.lock")])
            # It waits for the other check when it is given the time, then goes on as usual.
            release = threading.Timer(1, fcntl.flock, (lock, fcntl.LOCK_UN))
            release.start()
            done, steps = self.run_qwen_submit(*target, "--lock-wait-secs", "20")
            release.join()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual([(step, free) for step, free, _ in steps], [("qwen-models", "free"), ("qwen-submit", "held")])
        self.assertIn("QWEN_MODELS_PRECHECKED=1", steps[1][2])

    @unittest.skipUnless(shutil.which("flock"), "native flock is required")
    def test_the_lock_wait_after_the_model_check_ends_with_the_budget(self):
        bin_dir, waits = Path(self.conf.name, "bin"), Path(self.conf.name, "waits")
        bin_dir.mkdir()
        flock = bin_dir / "flock"
        flock.write_text(f"#!/usr/bin/env bash\necho \"$*\" >> '{waits}'\nexec {shutil.which('flock')} \"$@\"\n")
        flock.chmod(0o755)
        done, _ = self.run_qwen_submit("--var", "QWEN_TARGET=native-xiaomi", "--lock-wait-secs", "119",
                                       models="sleep 2.1")
        self.assertEqual(done.returncode, 0, done.stderr)
        models, submit = [int(line.split()[1]) for line in waits.read_text().splitlines()]
        self.assertEqual(models, 119)
        self.assertLessEqual(submit, 117)

    @unittest.skipUnless(shutil.which("flock"), "native flock is required")
    def test_the_model_check_waits_for_no_step_and_uses_up_the_submissions_time(self):
        import fcntl

        run_dir = Path(self.conf.name, "run")
        run_dir.mkdir()
        with (run_dir / "usnm-boinc-step.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            done, steps = self.run_qwen_submit("--var", "QWEN_TARGET=native-xiaomi")
            self.assertNotEqual(done.returncode, 0)
            self.assertIn("another bridge step is running", done.stderr)
            self.assertEqual([step for step, _, _ in steps], ["qwen-models"])
        done, _ = self.run_qwen_submit("--var", "QWEN_TARGET=native-xiaomi", models="sleep 2.1")
        self.assertEqual(done.returncode, 0, done.stderr)
        left = int(re.search(r"running qwen-submit as \S+ for up to (\d+) seconds", done.stderr)[1])
        self.assertLessEqual(left, 118)

    @unittest.skipUnless(shutil.which("flock"), "native flock is required")
    def test_a_container_qwen_submit_has_no_models_to_check(self):
        for extra in ((), ("--var", "QWEN_TARGET=container-8b")):
            with self.subTest(extra=extra):
                done, steps = self.run_qwen_submit(*extra)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual([step for step, _, _ in steps], ["qwen-submit"])
                self.assertFalse([s for s in steps[0][2] if s.startswith("QWEN_MODELS")], steps)

    def test_what_if_names_the_model_check(self):
        done = self.run_step(*self.QWEN_SUBMIT, "--var", "QWEN_TARGET=native-xiaomi", "--what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("would first run the step qwen-models", done.stdout)
        done = self.run_step(*self.QWEN_SUBMIT, "--what-if")
        self.assertNotIn("qwen-models", done.stdout)

    def test_stage_image_applies_to_quality_stage_only(self):
        image = "sha256:" + "c" * 64
        stage = Path(self.conf.name, "stage-image")
        stage.write_text(image + "\n")
        done = self.run_step("--env", "prod", "--step", "quality-stage", "--wait-mins", "30", "--what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(f"would run {image} as", done.stdout)
        for step in ("quality-submit", "submit"):
            done = self.run_step("--env", "prod", "--step", step, "--wait-mins", "30", "--what-if")
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertNotIn(image, done.stdout)
        stage.write_text("localhost/not-an-image-id\n")
        done = self.run_step("--env", "prod", "--step", "quality-stage", "--wait-mins", "30", "--what-if")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("stage-image is not sha256", done.stderr)

    @unittest.skipUnless(shutil.which("flock"), "native flock is required")
    def test_quality_stage_has_its_own_lock_and_other_steps_keep_the_shared_one(self):
        import fcntl
        import shlex

        stage = ("--env", "prod", "--step", "quality-stage", "--wait-mins", "1")
        submit = ("--env", "prod", "--step", "quality-submit", "--wait-mins", "1")
        directory = Path(self.conf.name, "run")
        directory.mkdir()
        script = f'exec {shlex.quote(shutil.which("flock"))} "$@"\n'
        with (directory / "usnm-boinc-step.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            done, captured = self.run_for_real(*stage, flock_script=script)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("BRIDGE_STEP=quality-stage", captured)
            Path(self.conf.name, "envfile").unlink(missing_ok=True)
            done, captured = self.run_for_real(*submit, flock_script=script)
            self.assertIn("another bridge step is running", done.stderr)
            self.assertIsNone(captured)
        with (directory / "usnm-boinc-stage.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            # The shipper retries on these words, for its one stage at a time.
            done, captured = self.run_for_real(*stage, flock_script=script)
            self.assertIn("another bridge step is running", done.stderr)
            self.assertIsNone(captured)
            done, captured = self.run_for_real(*submit, flock_script=script)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn("BRIDGE_STEP=quality-submit", captured)

    def test_pgmq_handoff_mounts_only_fixed_certificate_files_read_only(self):
        url = ("postgres://queue.example/usnm_queue?user=boinc_claim"
               "&sslcert=/etc/usnm/queue/client.crt&sslkey=/etc/usnm/queue/client.key"
               "&sslrootcert=/etc/usnm/queue/ca.pem")
        self.write_handoff_env(QUEUE_URL=url)
        directory = Path(self.conf.name, "queue")
        directory.mkdir()
        for name in ("client.crt", "client.key", "ca.pem"):
            (directory / name).write_text("fixture")
        done, envfile = self.run_for_real("--env", "prod", "--target", "handoff",
                                         "--step", "claim", "--wait-mins", "1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("QUEUE_URL=" + url, envfile)
        arguments = Path(self.conf.name, "podman-args").read_text().splitlines()
        for name in ("client.crt", "client.key", "ca.pem"):
            self.assertIn(f"{directory}/{name}:/etc/usnm/queue/{name}:ro", arguments)
        self.assertNotIn(f"{directory}:/etc/usnm/queue:ro", arguments)
        done = self.run_step("--env", "prod", "--target", "handoff",
                             "--step", "claim", "--what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("pgmq certificates mounted read-only", done.stdout)
        (directory / "client.key").unlink()
        missing = self.run_step("--env", "prod", "--target", "handoff",
                                "--step", "claim", "--what-if")
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("pgmq requires readable", missing.stderr)
        (directory / "client.key").symlink_to(directory / "client.crt")
        linked = self.run_step("--env", "prod", "--target", "handoff",
                               "--step", "claim", "--what-if")
        self.assertNotEqual(linked.returncode, 0)
        self.assertIn("must not be symlinks", linked.stderr)

    def test_azure_handoff_does_not_mount_queue_certificates(self):
        self.write_handoff_env()
        done, _ = self.run_for_real("--env", "prod", "--target", "handoff",
                                   "--step", "claim", "--wait-mins", "1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("/etc/usnm/queue", Path(self.conf.name, "podman-args").read_text())

    def test_line_export_reads_the_pages_staged_on_this_host(self):
        # #1621: a line export takes its scans, ALTO and manifest from the staging tree, like a
        # queue-fed export, and a Penn State batch (#1592) its scans and manifest; any other
        # cohort export still reads the container's copies.
        self.write_handoff_env()
        stage = Path(self.conf.name, "stage")
        stage.mkdir()
        export = ("--env", "prod", "--target", "handoff", "--step", "export", "--wait-mins", "1",
                  "--var", "HANDOFF_PAGES=sn83020866/1828-03-06/ed-1/seq-1",
                  "--var", "HANDOFF_BATCH=dlc_misctopsn83020866", "--var", "HANDOFF_PLAN=chr-lines-1",
                  "--var", "HANDOFF_MANIFEST=chr-lines-a/manifest.parquet",
                  "--var", "ENGINE_IMAGE=sha256:" + "c" * 64,
                  "--var", "HANDOFF_SCANS=keep/dlc_misctopsn83020866/sn83020866/1828-03-06/1/1.jpg")
        psu = tuple("HANDOFF_BATCH=psu_pst_test" if a.startswith("HANDOFF_BATCH=") else a
                    for a in export)
        for args, local in (((*export, "--var", "HANDOFF_LINE_READ=chr"), True), (export, False),
                            ((*export, "--var", "HANDOFF_CLAIMS=1"), True), (psu, True)):
            with self.subTest(args=args):
                done, envfile = self.run_for_real(*args,
                                                  extra_env={"USNM_BOINC_SCAN_STAGE": str(stage)})
                self.assertEqual(done.returncode, 0, done.stderr)
                arguments = Path(self.conf.name, "podman-args").read_text().splitlines()
                self.assertEqual(f"{stage}:/scans:ro" in arguments, local)
                self.assertEqual("HANDOFF_LOCAL_SCANS=1" in envfile.splitlines(), local)
        # Over ssh too, as a hand-off export input.
        done = self.run_step(ssh="usnm-boinc-step --env prod --target handoff --step export "
                                 "--var HANDOFF_LINE_READ=chr --what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        done = self.run_step(ssh="usnm-boinc-step --env prod --target handoff --step export "
                                 "--var HANDOFF_LINE_READ=chr --var HANDOFF_LINE_WORDS=1 --what-if")
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_queue_export_keeps_its_temporary_files_in_memory_when_they_fit(self):
        # 8 Dec 2026: a queue-fed export's copies of the scans and its pages go to a tmpfs sized
        # from the listed scans; a line export, one too large for the cap or for half the host's
        # available memory, or one naming a scan that is not staged uses the container's disk.
        self.write_handoff_env()
        stage = Path(self.conf.name, "stage")
        scans = [f"keep/dlc_misctopsn83020866/sn83020866/1828-03-06/1/{n}.jpg" for n in (1, 2)]
        for scan in scans:
            Path(stage, scan).parent.mkdir(parents=True, exist_ok=True)
            Path(stage, scan).write_bytes(b"s" * (3 << 20))
            Path(stage, scan + ".json").write_text("{}")

        meminfo = Path(self.conf.name, "meminfo")
        meminfo.write_text(f"MemTotal: 33554432 kB\nMemAvailable: {2061 << 11} kB\n")

        def export(*extra, scans=scans, **env):
            env = {"USNM_BOINC_MEMINFO": str(meminfo), **env}
            done, _ = self.run_for_real(
                "--env", "prod", "--target", "handoff", "--step", "export", "--wait-mins", "1",
                "--var", "HANDOFF_PAGES=sn83020866/1828-03-06/ed-1/seq-1,sn83020866/1828-03-06/ed-1/seq-2",
                "--var", "HANDOFF_BATCH=dlc_misctopsn83020866", "--var", "HANDOFF_PLAN=queue-feed-1",
                "--var", "HANDOFF_MANIFEST=queue-a/manifest.parquet",
                "--var", "ENGINE_IMAGE=sha256:" + "c" * 64,
                "--var", "HANDOFF_SCANS=" + ",".join(scans), *extra,
                extra_env={"USNM_BOINC_SCAN_STAGE": str(stage), **env})
            self.assertEqual(done.returncode, 0, done.stderr)
            arguments = Path(self.conf.name, "podman-args").read_text().splitlines()
            self.assertIn(f"{stage}:/scans:ro", arguments)
            return ([a for a, before in zip(arguments[1:], arguments) if before == "--tmpfs"], done.stderr)

        # Twice the 6 MiB of scans, a MiB for the sidecars and the rounding, and the spare 2048.
        mounts, stderr = export("--var", "HANDOFF_CLAIMS=1")
        self.assertEqual(mounts, ["/tmp:rw,exec,nosuid,nodev,mode=1777,size=2061m"])
        self.assertIn("in memory (up to 2061 MiB)", stderr)
        self.assertEqual(export("--var", "HANDOFF_CLAIMS=1", USNM_BOINC_EXPORT_TMPFS_MAX_MB="2061")[0], mounts)
        self.assertEqual(export("--var", "HANDOFF_CLAIMS=1", USNM_BOINC_EXPORT_SIZE_SECS="09")[0], mounts)
        # A read that never ends, as from a mount that stopped answering, is given up on.
        stuck = Path(self.conf.name, "stuck")
        os.mkfifo(stuck)
        mounts, stderr = export("--var", "HANDOFF_CLAIMS=1", USNM_BOINC_MEMINFO=str(stuck),
                                USNM_BOINC_EXPORT_SIZE_SECS="1")
        self.assertEqual(mounts, [])
        self.assertIn("sizes were not read in time", stderr)
        for extra, env in ((("--var", "HANDOFF_LINE_READ=chr"), {}),
                           (("--var", "HANDOFF_CLAIMS=1"), {"USNM_BOINC_EXPORT_TMPFS_MAX_MB": "2060"}),
                           (("--var", "HANDOFF_CLAIMS=1"), {"USNM_BOINC_EXPORT_TMPFS_MAX_MB": "0"})):
            with self.subTest(extra=extra, env=env):
                mounts, stderr = export(*extra, **env)
                self.assertEqual(mounts, [])
                self.assertNotIn("in memory", stderr)
        self.assertEqual(export("--var", "HANDOFF_CLAIMS=1", scans=scans + [scans[0][:-5] + "3.jpg"])[0], [])
        # No more than half of what the host reports as available; none where that cannot be read.
        meminfo.write_text(f"MemAvailable: {(2061 << 11) - 1} kB\n")
        self.assertEqual(export("--var", "HANDOFF_CLAIMS=1")[0], [])
        for unread in ("MemTotal: 33554432 kB\n", "MemAvailable: lots kB\n"):
            meminfo.write_text(unread)
            self.assertEqual(export("--var", "HANDOFF_CLAIMS=1")[0], [])
        self.assertEqual(export("--var", "HANDOFF_CLAIMS=1", USNM_BOINC_MEMINFO=str(meminfo) + ".none")[0], [])
        done, _ = self.run_for_real(
            "--env", "prod", "--target", "handoff", "--step", "export", "--wait-mins", "1",
            "--var", "HANDOFF_CLAIMS=1", "--var", "HANDOFF_SCANS=" + scans[0],
            extra_env={"USNM_BOINC_SCAN_STAGE": str(stage), "USNM_BOINC_EXPORT_TMPFS_MAX_MB": "lots"})
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("USNM_BOINC_EXPORT_TMPFS_MAX_MB is a number of MiB", done.stderr)

    def test_an_export_that_reads_scans_in_place_gets_the_scan_directories(self):
        # #2653: only with the variable, read-only, and the tmpfs is sized from the originals.
        self.write_handoff_env()
        conf = Path(self.conf.name)
        stage, kept = conf / "stage", (conf / "kept").resolve()
        page = "dlc_a/sn83020866/1828-03-06/1/1.jpg"
        (stage / "keep").mkdir(parents=True)
        (kept / "buffer" / page).parent.mkdir(parents=True)
        (kept / "buffer" / page).write_bytes(b"s" * (6 << 20))
        Path(f"{kept / 'buffer' / page}.json").write_text("{}")
        alias = kept.parent / "kept-alias"
        alias.symlink_to(kept)
        (conf / "meminfo").write_text(f"MemAvailable: {8192 << 10} kB\n")

        def export(*extra):
            done, env = self.run_for_real(
                "--env", "prod", "--target", "handoff", "--step", "export", "--wait-mins", "1",
                "--var", "HANDOFF_PAGES=sn83020866/1828-03-06/ed-1/seq-1", "--var", "HANDOFF_BATCH=dlc_a",
                "--var", "HANDOFF_PLAN=queue-feed-1", "--var", "HANDOFF_MANIFEST=queue-a/manifest.parquet",
                "--var", "ENGINE_IMAGE=sha256:" + "c" * 64, "--var", "HANDOFF_SCANS=keep/" + page,
                "--var", "HANDOFF_CLAIMS=1", *extra,
                extra_env={"USNM_BOINC_SCAN_STAGE": str(stage), "USNM_BOINC_MEMINFO": str(conf / "meminfo")})
            if done.returncode:
                return done, []
            return done, (conf / "podman-args").read_text().splitlines() + env.splitlines()

        on = ("--var", "HANDOFF_SCANS_IN_PLACE=1")
        done, _ = export(*on)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("HANDOFF_SCANS_IN_PLACE needs", done.stderr)
        # The directory is mounted at the listed name and at its real one, and both are named.
        (conf / "kept-scans").write_text(f"{alias}\n")
        done, arguments = export(*on)
        self.assertEqual(done.returncode, 0, done.stderr)
        for name in (alias, kept):
            self.assertIn(f"{kept}:{name}:ro", arguments)
        self.assertIn(f"USNM_KEPT_SCANS={kept}:{alias}", arguments)
        self.assertIn("HANDOFF_SCANS_IN_PLACE=1", arguments)
        self.assertIn("/tmp:rw,exec,nosuid,nodev,mode=1777,size=2061m", arguments)
        # A staged copy is what the job reads, so its size counts and not the original's.
        (stage / "keep" / page).parent.mkdir(parents=True)
        (stage / "keep" / page).write_bytes(b"s" * (9 << 20))
        Path(f"{stage / 'keep' / page}.json").write_text("{}")
        done, arguments = export(*on)
        self.assertIn("/tmp:rw,exec,nosuid,nodev,mode=1777,size=2067m", arguments)
        shutil.rmtree(stage / "keep" / "dlc_a")
        # A copy behind a link in the staging tree is not one the job reads: the original counts.
        behind = conf / "behind" / Path(page).relative_to("dlc_a")
        behind.parent.mkdir(parents=True)
        behind.write_bytes(b"s" * (9 << 20))
        Path(f"{behind}.json").write_text("{}")
        (stage / "keep" / "dlc_a").symlink_to(conf / "behind")
        done, arguments = export(*on)
        self.assertIn("/tmp:rw,exec,nosuid,nodev,mode=1777,size=2061m", arguments)
        (stage / "keep" / "dlc_a").unlink()
        # With a listed directory missing, or an empty mountpoint, the job reads no original, so
        # none is sized.
        (conf / "empty").mkdir()
        for other in ("nowhere", "empty"):
            with self.subTest(other=other):
                (conf / "kept-scans").write_text(f"{alias}\n{conf.resolve() / other}\n")
                done, arguments = export(*on)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertFalse([a for a in arguments if a.startswith("/tmp:")], arguments)
        (conf / "kept-scans").write_text(f"{alias}\n")
        # An original that is a link out of the directory is not one the job reads.
        original = kept / "buffer" / page
        original.rename(conf / "elsewhere.jpg")
        original.symlink_to(conf / "elsewhere.jpg")
        done, arguments = export(*on)
        self.assertNotIn("/tmp:rw,exec,nosuid,nodev,mode=1777,size=2061m", arguments)
        original.unlink()
        (conf / "elsewhere.jpg").rename(original)
        done, arguments = export()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse([a for a in arguments if str(kept) in a or "KEPT_SCANS" in a], arguments)

    def test_line_report_is_an_operators_step_taking_only_job_ids(self):
        self.write_handoff_env()
        ids = "a" * 64 + "," + "b" * 64
        done = self.run_step("--env", "prod", "--target", "handoff", "--step", "line-report",
                             "--var", "JOB_IDS=" + ids, "--what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("HANDOFF_STEP=line-report", done.stdout)
        done = self.run_step("--env", "prod", "--target", "handoff", "--step", "line-report",
                             "--var", "JOB_ID=" + "a" * 64, "--what-if")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("takes only", done.stderr)
        done = self.run_step(ssh="usnm-boinc-step --env prod --target handoff --step line-report "
                                 "--var JOB_IDS=" + "a" * 64 + " --what-if")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("isn't allowed over ssh", done.stderr)

    def test_scans_receive_takes_a_line_exports_alto_and_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            stage = os.path.join(d, "stage")
            alto = "loc-alto/sn83020866/1828/03/06/ed-1/seq-1/ocr.xml"
            manifest = "manifests/chr-lines-a/manifest.parquet"
            done = self.receive([("keep/dlc_misctopsn83020866/sn83020866/1828-03-06/1/1.jpg", b"scan"),
                                 ("keep/dlc_misctopsn83020866/sn83020866/1828-03-06/1/1.jpg.json", b"{}"),
                                 (alto, b"<alto/>"), (manifest, b"PAR1")], stage)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn(b"received 4 files", done.stdout)
            self.assertEqual(Path(stage, alto).read_bytes(), b"<alto/>")
            self.assertEqual(Path(stage, manifest).read_bytes(), b"PAR1")
            for name in ("loc-alto/sn1/1828/03/06/ed-1/seq-1/other.xml", "loc-alto/../x/ocr.xml",
                         "manifests/a/b/manifest.parquet", "manifests/.x/manifest.parquet",
                         "manifests/a/manifest.json"):
                with self.subTest(name=name):
                    done = self.receive([(name, b"x")], stage)
                    self.assertNotEqual(done.returncode, 0)
            done = self.receive([(alto, b"x" * (32 * 1024 * 1024 + 1))], stage)
            self.assertNotEqual(done.returncode, 0)
            # Pruned at four days, like the scans.
            old = Path(stage, "loc-alto/sn83020866/1828/03/13/ed-1/seq-1/ocr.xml")
            old.parent.mkdir(parents=True)
            old.write_bytes(b"old")
            os.utime(old, (0, 0))
            # The receives above pruned within the hour: put the stamp back so this one prunes.
            os.utime(Path(stage + "-run", "usnm-boinc-scans.pruned"), (0, 0))
            done = self.receive([(manifest, b"PAR1")], stage)
            self.assertIn(b"pruned 1", done.stdout)
            self.assertFalse(old.exists())
            self.assertTrue(Path(stage, alto).exists())

    def test_scans_receive_takes_a_ghn_line_exports_boxes(self):
        # #1622: a GHN page's line boxes, by its ghn: doc id, in place of LoC's ALTO.
        with tempfile.TemporaryDirectory() as d:
            stage = os.path.join(d, "stage")
            boxes = "line-boxes/ghn/sn83020866_1828-02-21_ed-1_seq-1/boxes.jsonl"
            done = self.receive([("keep/gua_cph/ghnsn83020866/1828-02-21/1/1.jpg", b"scan"),
                                 ("keep/gua_cph/ghnsn83020866/1828-02-21/1/1.jpg.json", b"{}"),
                                 (boxes, b"{}\n"), ("manifests/chr-ghn-a/manifest.parquet", b"PAR1")], stage)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertIn(b"received 4 files", done.stdout)
            self.assertEqual(Path(stage, boxes).read_bytes(), b"{}\n")
            for name in ("line-boxes/ghn/sn83020866_1828-02-21_ed-1_seq-1/other.jsonl",
                         "line-boxes/loc/sn83020866_1828-02-21_ed-1_seq-1/boxes.jsonl",
                         "line-boxes/ghn/../x/boxes.jsonl",
                         "line-boxes/ghn/sn83020866/1828-02-21/ed-1/seq-1/boxes.jsonl"):
                with self.subTest(name=name):
                    done = self.receive([(name, b"x")], stage)
                    self.assertNotEqual(done.returncode, 0)
            done = self.receive([(boxes, b"x" * (4 * 1024 * 1024 + 1))], stage)
            self.assertNotEqual(done.returncode, 0)
            old = Path(stage, "line-boxes/ghn/sn83020866_1828-02-28_ed-1_seq-1/boxes.jsonl")
            old.parent.mkdir(parents=True)
            old.write_bytes(b"old")
            os.utime(old, (0, 0))
            # The receives above pruned within the hour: put the stamp back so this one prunes.
            os.utime(Path(stage + "-run", "usnm-boinc-scans.pruned"), (0, 0))
            done = self.receive([("manifests/chr-ghn-a/manifest.parquet", b"PAR1")], stage)
            self.assertIn(b"pruned 1", done.stdout)
            self.assertFalse(old.exists())
            self.assertTrue(Path(stage, boxes).exists())

    def test_handoff_env_without_a_final_newline(self):
        # The last setting still counts, and it doesn't run into HANDOFF_STEP.
        Path(self.conf.name, "handoff.env").write_text(
            "\n".join(f"{k}={v}" for k, v in HANDOFF_SETTINGS.items()))
        done, envfile = self.run_for_real("--env", "prod", "--target", "handoff", "--step", "collect",
                                          "--var", "JOB_ID=" + "a" * 64, "--wait-mins", "1")
        self.assertEqual(done.returncode, 0, done.stderr)
        lines = envfile.splitlines()
        self.assertEqual(lines, [f"{k}={v}" for k, v in HANDOFF_SETTINGS.items()] +
                         ["HANDOFF_STEP=collect", "JOB_ID=" + "a" * 64])

    def test_bridge_env_without_a_final_newline(self):
        Path(self.conf.name, "bridge.env").write_text("# comment\nKEY_VAULT_NAME=kv\nDB_HOST=usnm-boinc-mysql")
        done, envfile = self.run_for_real("--env", "prod", "--step", "submit", "--var", "JOB_ID=x",
                                          "--wait-mins", "1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(envfile.splitlines(),
                         ["KEY_VAULT_NAME=kv", "DB_HOST=usnm-boinc-mysql", "BRIDGE_STEP=submit", "JOB_ID=x"])

    def test_handoff_settings_match_the_azure_job(self):
        # The Azure job's env, less Container Apps' AZURE_CLIENT_ID, plus the Arc endpoints.
        bicep = (SCRIPT.parents[2] / "infra/modules/boinc-handoff-job.bicep").read_text()
        job = set(re.findall(r"\{ name: '([A-Z_]+)', value:", bicep)) - {"AZURE_CLIENT_ID"}
        script = re.search(r'^HANDOFF_HOST_VARS=" ([A-Z_ ]+) "$', SCRIPT.read_text(), re.M).group(1).split()
        self.assertEqual(set(script), job | {"IDENTITY_ENDPOINT", "IMDS_ENDPOINT"})
        self.assertEqual(set(HANDOFF_SETTINGS), set(script))

    def test_ssh_arguments_are_split_without_a_shell(self):
        # A value with shell syntax stays one literal argument; nothing is evaluated.
        done = self.run_step(ssh="--env prod --step submit --var 'JOB_ID=$(touch /tmp/usnm-pwned); x' --what-if")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("JOB_ID=$(touch /tmp/usnm-pwned); x", done.stdout)
        self.assertFalse(Path("/tmp/usnm-pwned").exists())


class ArchiveSteps(unittest.TestCase):
    """--target handoff --step archive-list|archive-read|archive-delete|archive-write (#1367): the
    per-job hand-off objects for the held-page archive and the cross-build fetch on another host,
    over a scratch hand-off root with the real handoff_archive.py and handoff_lock.py."""

    JOB = "d" * 64

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name).resolve()
        self.conf, self.run_dir, self.root = base / "conf", base / "run", base / "root"
        for directory in (self.conf, self.run_dir):
            directory.mkdir()
        self.root.mkdir(mode=0o700)
        (self.conf / "server.env").write_text("SERVER_IMAGE=localhost/usnm-boinc-bridge:abc\n")
        (self.conf / "bridge.env").write_text("KEY_VAULT_NAME=kv\n")
        (self.conf / "handoff.env").write_text("".join(
            f"{k}={v}\n" for k, v in {**HANDOFF_SETTINGS, "HANDOFF_URL": "/handoff-state"}.items()))
        # The step lock is flock(1), absent from some development machines: it always gets the lock.
        bin_dir = base / "bin"
        bin_dir.mkdir()
        (bin_dir / "flock").write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> " + str(base / "flock-calls") + "\nexit 0\n")
        (bin_dir / "timeout").write_text("#!/bin/sh\nshift\nexec \"$@\"\n")
        for tool in ("flock", "timeout"):
            (bin_dir / tool).chmod(0o755)
        self.bin_dir = bin_dir
        self.flock_calls = base / "flock-calls"
        self.name = f"spool/{self.JOB}/host_id"
        (self.root / f"spool/{self.JOB}").mkdir(parents=True)
        (self.root / self.name).write_bytes(b"13\n")

    def tearDown(self):
        self.tmp.cleanup()

    def step(self, step, *variables, stdin=b"", ssh=False, lock_wait=None):
        env = {"PATH": f"{self.bin_dir}:{os.environ['PATH']}", "USNM_BOINC_CONF": str(self.conf),
               "USNM_BOINC_STEP_RUN": str(self.run_dir), "USNM_BOINC_HANDOFF_ROOT": str(self.root)}
        words = ["--env", "prod", "--target", "handoff", "--step", step, "--wait-mins", "10"]
        if lock_wait is not None:
            words += ["--lock-wait-secs", str(lock_wait)]
        for variable in variables:
            words += ["--var", variable]
        argv = ["bash", str(SCRIPT)]
        if ssh:
            import shlex
            env["SSH_ORIGINAL_COMMAND"] = "usnm-boinc-step " + " ".join(shlex.quote(w) for w in words)
            argv.append("--from-ssh")
        else:
            argv += words
        return subprocess.run(argv, env=env, input=stdin, capture_output=True, timeout=30)

    def listed(self, done):
        self.assertEqual(done.returncode, 0, done.stderr)
        return [entry["name"] for entry in json.loads(done.stdout)["entries"]]

    def lock(self, *args):
        import importlib.util
        spec = importlib.util.spec_from_file_location("handoff_lock", SCRIPT.with_name("handoff_lock.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_list_and_read_run_at_once_over_ssh_with_no_lock_and_no_settings(self):
        (self.conf / "handoff.env").unlink()
        done = self.step("archive-list", "ARCHIVE_PREFIX=spool/", ssh=True)
        self.assertEqual(self.listed(done), [self.name])
        done = self.step("archive-read", f"ARCHIVE_OBJECT={self.name}", ssh=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        header, _, data = done.stdout.partition(b"\n")
        self.assertEqual((json.loads(header)["size"], data), (3, b"13\n"))
        self.assertFalse(self.flock_calls.exists())
        done = self.step("archive-list", "ARCHIVE_PREFIX=spool/", "ARCHIVE_SUFFIX=host_id",
                         "ARCHIVE_MAX_AGE_SECS=86400", ssh=True)
        self.assertEqual(self.listed(done), [self.name])

    def test_read_many_takes_names_as_json_on_stdin_and_no_variables(self):
        names = [self.name, f"spool/{self.JOB}/host_id"]
        done = self.step("archive-read-many", stdin=json.dumps({"names": names}).encode(), ssh=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        header, _, rest = done.stdout.partition(b"\n")
        self.assertEqual((json.loads(header)["name"], rest[:3]), (self.name, b"13\n"))
        self.assertFalse(self.flock_calls.exists())
        done = self.step("archive-read-many", "ARCHIVE_PREFIX=spool/", stdin=b"{}", ssh=True)
        self.assertIn("takes only its own inputs", done.stderr.decode())
        done = self.step("archive-read-many", stdin=json.dumps({"names": ["scheduler/inventory.json"]}).encode(), ssh=True)
        self.assertNotEqual(done.returncode, 0)

    def test_only_the_per_job_prefixes_and_the_steps_own_inputs_are_taken(self):
        done = self.step("archive-list", "ARCHIVE_PREFIX=scheduler/", ssh=True)
        self.assertNotEqual(done.returncode, 0)
        done = self.step("archive-read", "ARCHIVE_OBJECT=scheduler/inventory.json", ssh=True)
        self.assertNotEqual(done.returncode, 0)
        for variable in ("HANDOFF_URL=/x", "JOB_ID=" + "a" * 64, "ARCHIVE_PREFIX=spool/ ARCHIVE_PATH=/"):
            done = self.step("archive-list", "ARCHIVE_PREFIX=spool/", variable, ssh=True)
            self.assertNotEqual(done.returncode, 0, variable)
        done = self.step("archive-list", ssh=True)
        self.assertIn("needs ARCHIVE_PREFIX", done.stderr.decode())
        done = self.step("archive-read", "ARCHIVE_PREFIX=spool/", ssh=True)
        self.assertNotEqual(done.returncode, 0)
        done = self.step("archive-list", "ARCHIVE_PREFIX=spool/", "ARCHIVE_MAX_AGE_SECS=x", ssh=True)
        self.assertIn("number of seconds", done.stderr.decode())

    def test_a_missing_tool_or_root_is_refused(self):
        shutil.rmtree(self.root)
        done = self.step("archive-list", "ARCHIVE_PREFIX=spool/", ssh=True)
        self.assertIn("no local hand-off root", done.stderr.decode())

    def test_what_if_runs_nothing(self):
        env = {"PATH": os.environ["PATH"], "USNM_BOINC_CONF": str(self.conf), "USNM_BOINC_HANDOFF_ROOT": str(self.root)}
        done = subprocess.run(["bash", str(SCRIPT), "--env", "prod", "--target", "handoff", "--step", "archive-list",
                               "--wait-mins", "1", "--var", "ARCHIVE_PREFIX=spool/", "--what-if"],
                              env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("would run", done.stdout)

    def etag(self, name):
        import importlib.util
        spec = importlib.util.spec_from_file_location("handoff_archive", SCRIPT.with_name("handoff_archive.py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.etag((self.root / name).stat())

    def delete(self, items, *variables, **kwargs):
        return self.step("archive-delete", "EXPECTED_HANDOFF_URL=/handoff-state", *variables,
                         stdin=json.dumps({"items": items}).encode(), ssh=True, **kwargs)

    def test_delete_and_write_run_under_the_hand_off_lock_with_the_backend_checked(self):
        done = self.delete([{"name": self.name, "etag": self.etag(self.name)}])
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), {"deleted": 1, "gone": 0})
        self.assertFalse((self.root / self.name).exists())
        # The hand-off lock, exclusively (no plan scope): flock -n 9 (the host's lock wait is 0).
        self.assertEqual(self.flock_calls.read_text().splitlines(), ["-n 8", "-n 9"])
        new = f"dispatch/jobs/{self.JOB}/record.json"
        done = self.step("archive-write", f"ARCHIVE_OBJECT={new}", "EXPECTED_HANDOFF_URL=/handoff-state",
                         stdin=b"{}", ssh=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), {"written": True})
        self.assertEqual((self.root / new).read_bytes(), b"{}")
        # The controller must name the backend: a local root without EXPECTED_HANDOFF_URL is refused.
        done = self.step("archive-write", f"ARCHIVE_OBJECT={new}", stdin=b"{}", ssh=True)
        self.assertIn("requires EXPECTED_HANDOFF_URL", done.stderr.decode())
        done = self.step("archive-write", f"ARCHIVE_OBJECT={new}", "EXPECTED_HANDOFF_URL=https://x.blob.core.windows.net/boinc-handoff",
                         stdin=b"{}", ssh=True)
        self.assertIn("backend mismatch", done.stderr.decode())

    def test_a_change_waits_for_the_lock_as_long_as_the_caller_asks(self):
        done = self.delete([{"name": self.name, "etag": self.etag(self.name)}], lock_wait=300)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertRegex(self.flock_calls.read_text(), r"^-w [0-9]+ 8\n-w [0-9]+ 9$")

    def test_a_plan_scoped_change_shares_the_hand_off_lock_and_takes_its_plans_own(self):
        done = self.delete([{"name": self.name, "etag": self.etag(self.name)}], "PLAN_SCOPE=native-feed-7")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.flock_calls.read_text().splitlines(), ["-n 8", "-n -s 9", "-n 7"])

    def test_a_change_is_fenced_by_the_controllers_lock(self):
        module = self.lock()
        record = module.acquire(self.root, "archive-x", "host-a", 1, 300)
        items = [{"name": self.name, "etag": self.etag(self.name)}]
        done = self.delete(items, "LOCK_HOLDER=someone-else", f"LOCK_GENERATION={record['generation']}")
        self.assertIn("controller lock is not this controller's", done.stderr.decode())
        self.assertTrue((self.root / self.name).exists())
        done = self.delete(items, "LOCK_HOLDER=archive-x", f"LOCK_GENERATION={record['generation']}")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse((self.root / self.name).exists())
        done = self.delete(items, "LOCK_HOLDER=archive-x")
        self.assertIn("go together", done.stderr.decode())

    def test_a_plans_fence_is_its_own_record(self):
        module = self.lock()
        record = module.acquire(self.root, "archive-y", "host-a", 1, 300, plan="native-feed-7")
        items = [{"name": self.name, "etag": self.etag(self.name)}]
        done = self.delete(items, "LOCK_HOLDER=archive-y", f"LOCK_GENERATION={record['generation']}", "PLAN_SCOPE=native-feed-7")
        self.assertIn("controller lock is not this controller's", done.stderr.decode())  # no LOCK_PLAN: the global record
        done = self.delete(items, "LOCK_HOLDER=archive-y", f"LOCK_GENERATION={record['generation']}",
                           "PLAN_SCOPE=native-feed-7", "LOCK_PLAN=native-feed-7")
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_a_change_takes_only_its_own_inputs_and_is_size_capped(self):
        done = self.step("archive-write", f"ARCHIVE_OBJECT={self.name}", "EXPECTED_HANDOFF_URL=/handoff-state",
                         "ARCHIVE_PREFIX=spool/", stdin=b"x", ssh=True)
        self.assertIn("takes only its own inputs", done.stderr.decode())
        done = self.step("archive-delete", "ARCHIVE_OBJECT=x", "EXPECTED_HANDOFF_URL=/handoff-state", stdin=b"{}", ssh=True)
        self.assertNotEqual(done.returncode, 0)
        done = self.step("archive-write", f"ARCHIVE_OBJECT=dispatch/jobs/{self.JOB}/big", "EXPECTED_HANDOFF_URL=/handoff-state",
                         stdin=b"x" * (128 * 1024 * 1024 + 1), ssh=True)
        self.assertIn("over 128 MiB", done.stderr.decode())
        self.assertFalse((self.root / f"dispatch/jobs/{self.JOB}/big").exists())


if __name__ == "__main__":
    unittest.main()
