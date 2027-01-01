"""Canonical collection pipeline: ordering, fail-closed phases and fresh snapshot transfer."""
import contextlib
import importlib.util
import fcntl
import json
import io
import os
from pathlib import Path
import shutil
import subprocess
import shlex
import sys
import tempfile
import time
import threading
import types
import unittest
import uuid
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))  # quality_results imports its sibling ct_exec
spec = importlib.util.spec_from_file_location("quality_results", HERE / "quality_results.py")
results = importlib.util.module_from_spec(spec)
spec.loader.exec_module(results)


_SETTINGS = mock.patch.dict(os.environ, {"SERVER_HOST": "settings.example.invalid", "SERVER_CT": "903",
                                         "SCAN_SERVER": "http://scan.example.invalid:8380"})


def setUpModule():
    """The scripts have no built-in server host, container or scan server: the tests set them."""
    _SETTINGS.start()


def tearDownModule():
    _SETTINGS.stop()


class ResultsTest(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"CTID": "901"})
        env.start()
        self.addCleanup(env.stop)
        fixed = mock.patch.object(results.uuid, "uuid4", return_value=types.SimpleNamespace(hex="a" * 32))
        fixed.start()
        self.addCleanup(fixed.stop)
        transfer = mock.patch.object(results, "transfer",
                                     side_effect=lambda command: results.subprocess.run(
                                         command, check=True, timeout=300))
        transfer.start()
        self.addCleanup(transfer.stop)

    def args(self):
        return types.SimpleNamespace(campaign="v1-test", engine_image="sha256:" + "a" * 64,
                                     server_host="server.example", server_ct=903, ctid=902,
                                     qwen_campaign=None, incremental=False, max_dirty_units=8,
                                     collector="usnm-boinc", step_lock_wait_secs=0)

    def test_invalid_lock_wait_is_rejected_before_remote_work(self):
        for bound in ("-1", "301"):
            with self.subTest(bound=bound), mock.patch.object(results, "run") as run:
                with self.assertRaises(SystemExit):
                    results.main(["--campaign", "test", "--engine-image", "sha256:" + "a" * 64,
                                  "--step-lock-wait-secs", bound])
                run.assert_not_called()

    @unittest.skipUnless(shutil.which("flock"), "real util-linux flock requires Linux")
    def test_real_bounded_admission_busy_then_free_timeout_and_collect_failure(self):
        root = Path(tempfile.mkdtemp(prefix="results-admission-"))
        self.addCleanup(shutil.rmtree, root)
        lock_path, ran = root / "step.lock", root / "collected"
        actual_run = subprocess.run
        args = self.args()
        args.step_lock_wait_secs = 1
        for outcome in ("released", "busy", "error", "error75"):
            with self.subTest(outcome=outcome), lock_path.open("a") as lock:
                if ran.exists():
                    ran.unlink()
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                timer = None
                if outcome != "busy":
                    timer = threading.Timer(0.1, lambda: fcntl.flock(lock, fcntl.LOCK_UN))
                    timer.start()

                def transport(command, **kwargs):
                    if command[0] != "ssh":
                        return subprocess.CompletedProcess(command, 0)
                    remote = shlex.split(command[-1])[4:]
                    remote[remote.index("/run/usnm-boinc-step.lock")] = str(lock_path)
                    start = remote.index("podman")
                    code = 75 if outcome == "error75" else 7 if outcome == "error" else 0
                    remote[start:] = [
                        sys.executable, "-c",
                        f"from pathlib import Path;Path({str(ran)!r}).touch();raise SystemExit({code})",
                    ]
                    self.assertLessEqual(kwargs["timeout"], 1320)
                    return actual_run(remote, **kwargs)

                try:
                    with mock.patch.object(results.subprocess, "run", side_effect=transport) as run, \
                            mock.patch.object(results.sys, "stderr", new_callable=io.StringIO) as log:
                        if outcome == "released":
                            self.assertEqual(results.run(args)["campaign"], args.campaign)
                            self.assertEqual(run.call_count, 4)
                        else:
                            with self.assertRaises(subprocess.CalledProcessError) as error:
                                results.run(args)
                            self.assertEqual(error.exception.returncode,
                                             75 if outcome in ["busy", "error75"] else 7)
                            self.assertEqual(run.call_count, 1)
                        self.assertEqual(ran.exists(), outcome != "busy")
                        self.assertEqual('"phase": "step_lock_timeout"' in log.getvalue(),
                                         outcome == "busy")
                        self.assertEqual('"phase": "collection_failed"' in log.getvalue(),
                                         outcome in ["error", "error75"])
                finally:
                    if timer:
                        timer.join()

    def test_missing_admission_receipt_never_transfers_even_after_remote_success(self):
        args = self.args()
        args.step_lock_wait_secs = 1
        with mock.patch.object(results.subprocess, "run",
                               return_value=subprocess.CompletedProcess(["ssh"], 0, stderr="")) as run:
            with self.assertRaises(RuntimeError):
                results.run(args)
            self.assertEqual(run.call_count, 1)

    def test_bounded_admission_transport_timeout_replays_receipt_and_never_loads(self):
        args = self.args()
        args.step_lock_wait_secs = 60
        receipt = results.LOCK_ACQUIRED + " 2026-10-28T05:00:00Z\ncollector diagnostic\n"
        for stderr in (receipt, receipt.encode(), b"remote diagnostic\n", None):
            with self.subTest(stderr=stderr):
                error = subprocess.TimeoutExpired(["ssh"], 1320, stderr=stderr)
                with mock.patch.object(results.subprocess, "run", side_effect=error) as run, \
                        mock.patch.object(results.sys, "stderr", new_callable=io.StringIO) as log:
                    with self.assertRaises(subprocess.TimeoutExpired) as raised:
                        results.run(args)
                    self.assertIs(raised.exception, error)
                    self.assertEqual(run.call_count, 1)
                    text = log.getvalue()
                    event = json.loads(text.splitlines()[-1])
                    self.assertEqual(event["phase"], "collection_transport_timeout")
                    self.assertEqual(event["step_lock_acquired"], stderr in (receipt, receipt.encode()))
                    self.assertEqual(event["budget_seconds"], 1320)
                    if stderr:
                        self.assertIn(stderr.decode() if isinstance(stderr, bytes) else stderr, text)

    def test_incremental_forwarding_and_incomplete_warming_never_pulls_stale_snapshot(self):
        args = self.args()
        args.incremental = True
        args.max_dirty_units = 3
        args.collector = "/project/ops/quality-results/usnm-boinc"
        with mock.patch.object(results.subprocess, "run",
                               side_effect=subprocess.CalledProcessError(1, ["warming"])) as run:
            with self.assertRaises(subprocess.CalledProcessError):
                results.run(args)
            self.assertEqual(run.call_count, 1)
            command = run.call_args.args[0][-1]
            self.assertIn("--cache /project/quality/v1-test/collected-parts", command)
            self.assertIn("--max-dirty-units 3", command)
            self.assertIn("/project/ops/quality-results/usnm-boinc quality collect", command)

    def test_nonpositive_dirty_bound_is_rejected_before_lock_or_remote_work(self):
        for bound in ("0", "-1"):
            with self.subTest(bound=bound), mock.patch.object(results, "run") as run:
                with self.assertRaises(SystemExit) as error:
                    results.main(["--campaign", "test", "--engine-image", "sha256:" + "a" * 64,
                                  "--max-dirty-units", bound])
                self.assertEqual(error.exception.code, 2)
                run.assert_not_called()

    def test_collection_pull_then_certificate_load_with_bounded_locks_and_retry(self):
        with mock.patch.object(results.subprocess, "run") as run:
            for _ in range(2):
                self.assertEqual(results.run(self.args())["campaign"], "v1-test")
            calls = run.call_args_list
            self.assertEqual(len(calls), 8)
            self.assertEqual(calls[:4], calls[4:])
            collect, pull, load, cleanup = [c.args[0] for c in calls[:4]]
            self.assertIn("flock -n /run/usnm-boinc-step.lock", collect[-1])
            self.assertIn("podman exec usnm-boinc-server timeout --signal=TERM --kill-after=30s 20m",
                          collect[-1])
            self.assertIn("--spool /project/usnmocr/results/0", collect[-1])
            self.assertIn("--snapshot-only", pull)
            self.assertEqual(pull[pull.index("--snapshot-id") + 1], "a" * 32)
            self.assertEqual(pull[pull.index("--ctid") + 1], "902")
            self.assertEqual(load[:4], ["pct", "exec", "902", "--"])
            self.assertIn('$(cat /etc/usnm/quality-db/dsn)', load[-1])
            self.assertIn("/results/v1-test/snapshots/" + "a" * 32 + "/out/pages.parquet", load[-1])
            self.assertEqual(cleanup[-1], "/var/lib/usnm-quality-feed/results/v1-test/snapshots/" + "a" * 32)
            for call in calls:
                self.assertTrue(call.kwargs["check"])
                self.assertGreater(call.kwargs["timeout"], 0)

    def test_local_ctid_runs_batch_side_directly_and_keeps_server_hop(self):
        args = self.args()
        args.ctid = "local"
        args.server_host, args.server_ct = "example.invalid", 902
        with mock.patch.object(results.subprocess, "run") as run:
            results.run(args)
        collect, pull, load, cleanup = [c.args[0] for c in run.call_args_list]
        self.assertEqual(collect[:6], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", "root@example.invalid"])
        self.assertIn("pct exec 902 --", collect[-1])
        self.assertEqual(pull[pull.index("--ctid") + 1], "local")
        self.assertEqual(pull[pull.index("--server-ct") + 1], "902")
        self.assertEqual(load[:2], ["timeout", "--signal=TERM"])
        self.assertEqual(cleanup[:3], ["rm", "-rf", "/var/lib/usnm-quality-feed/results/v1-test/snapshots/" + "a" * 32])
        self.assertFalse(any(part == "pct" for call in (load, cleanup) for part in call))

    def test_ctid_flag_accepts_local_and_rejects_junk(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(results, "run", return_value={}) as run:
            results.main(["--campaign", "test", "--engine-image", "sha256:" + "a" * 64, "--ctid", "local",
                          "--lock", str(Path(folder) / "lock")])
            self.assertEqual(run.call_args.args[0].ctid, "local")
        with mock.patch.dict(os.environ):
            os.environ.pop("CTID", None)
            with mock.patch.object(results, "default_ctid", return_value=None), \
                    mock.patch.object(results, "run") as run:
                with self.assertRaises(SystemExit) as error:
                    results.main(["--campaign", "test", "--engine-image", "sha256:" + "a" * 64])
                self.assertEqual(error.exception.code, 2)
                run.assert_not_called()
        for bad in ("0", "x"):
            with self.subTest(bad=bad), mock.patch.object(results, "run") as run:
                with self.assertRaises(SystemExit) as error:
                    results.main(["--campaign", "test", "--engine-image", "sha256:" + "a" * 64, "--ctid", bad])
                self.assertEqual(error.exception.code, 2)
                run.assert_not_called()

    def test_failed_or_timed_out_phase_never_advances(self):
        for phase in range(4):
            for error in (subprocess.CalledProcessError(1, ["phase"]),
                          subprocess.TimeoutExpired(["phase"], 1)):
                with self.subTest(phase=phase, error=type(error).__name__):
                    with mock.patch.object(results.subprocess, "run",
                                           side_effect=[None] * phase + [error]) as run:
                        with self.assertRaises(type(error)):
                            results.run(self.args())
                        self.assertEqual(run.call_count, phase + 1)

    def warm_args(self):
        args = self.args()
        args.incremental = True
        args.step_lock_wait_secs = 60
        args.warm_without_lock = True
        args.warm_budget_secs = 1500
        args.warm_round_secs = 600
        args.locked_compute_secs = 20
        args.locked_timeout_secs = 150
        args.collector = "/project/ops/qwen-feed/new/usnm-boinc"
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        args.lock = Path(directory.name) / "host.lock"
        args.host_lock_wait_secs = 0
        return args

    @staticmethod
    def progress(deferred, dirty=3):
        return json.dumps({"phase": "warm", "progress": {"dirty": dirty, "deferred": deferred}}) + "\n"

    def test_warm_without_lock_computes_first_then_takes_the_lock_only_to_publish(self):
        args = self.warm_args()
        locked = (results.LOCK_ACQUIRED + " 2026-11-12T08:00:00Z\n"
                  + '{"phase":"collect","progress":{"dirty":0,"deferred":false}}\n'
                  + results.LOCK_RELEASED + " 2026-11-12T08:01:10Z\n")
        replies = [self.progress(True), self.progress(False), locked]
        calls = []

        def fake(command, **kwargs):
            calls.append(command)
            if command[0] == "ssh":
                return subprocess.CompletedProcess(command, 0, stderr=replies.pop(0))
            return subprocess.CompletedProcess(command, 0)

        with mock.patch.object(results.subprocess, "run", side_effect=fake), \
                mock.patch.object(results.sys, "stderr", new_callable=io.StringIO) as log:
            self.assertEqual(results.run(args)["campaign"], "v1-test")
        warm1, warm2, publish = (c[-1] for c in calls[:3])
        for warm in (warm1, warm2):
            self.assertNotIn("flock", warm)
            self.assertNotIn("--out-dir", warm)
            self.assertIn("nice -n 15 timeout --signal=TERM --kill-after=30s 900s", warm)
            self.assertIn("--warm-only --max-dirty-units 100000 --max-compute-secs 600", warm)
            self.assertIn("--cache /project/quality/v1-test/collected-parts", warm)
        self.assertIn("flock -w 60 -E 75 /run/usnm-boinc-step.lock", publish)
        self.assertIn("timeout --signal=TERM --kill-after=30s 150s", publish)
        self.assertIn("--max-dirty-units 8 --max-compute-secs 20", publish)
        self.assertNotIn("--warm-only", publish)
        self.assertIn("--out-dir /project/quality/v1-test/out", publish)
        self.assertEqual(len(calls), 6)  # two warm rounds, publish, pull, load, cleanup
        held = [json.loads(line) for line in log.getvalue().splitlines() if "step_lock_held" in line]
        self.assertEqual(held, [{"phase": "step_lock_held", "seconds": 70.0}])

    def test_a_failed_or_silent_warm_round_never_takes_the_lock(self):
        for reply in (subprocess.CompletedProcess(["ssh"], 1, stderr="boom\n"),
                      subprocess.CompletedProcess(["ssh"], 0, stderr="no progress line\n")):
            with self.subTest(code=reply.returncode), \
                    mock.patch.object(results.subprocess, "run", return_value=reply) as run:
                with self.assertRaises((subprocess.CalledProcessError, RuntimeError)):
                    results.run(self.warm_args())
                self.assertEqual(run.call_count, 1)
                self.assertNotIn("flock", run.call_args.args[0][-1])

    def test_warming_stops_when_its_budget_is_spent_and_publication_still_decides(self):
        args = self.warm_args()
        args.warm_budget_secs = 60
        clock = iter([0, 0, 1000, 1000, 1000])
        locked = results.LOCK_ACQUIRED + " 2026-11-12T08:00:00Z\n"
        replies = [self.progress(True), locked]
        calls = []

        def fake(command, **kwargs):
            calls.append(command)
            if command[0] == "ssh":
                return subprocess.CompletedProcess(command, 0, stderr=replies.pop(0))
            return subprocess.CompletedProcess(command, 0)

        with mock.patch.object(results.subprocess, "run", side_effect=fake), \
                mock.patch.object(results.time, "monotonic", side_effect=lambda: next(clock)), \
                mock.patch.object(results.sys, "stderr", new_callable=io.StringIO) as log:
            results.run(args)
        self.assertEqual(len(calls), 5)  # one warm round, publish, pull, load, cleanup
        self.assertIn("warm_budget_spent", log.getvalue())

    def skip_run(self, args, warm_dirty, publish_code=0):
        """One run of a root with --skip-unchanged-secs: the remote commands it sent."""
        locked = (results.LOCK_ACQUIRED + " 2026-11-12T08:00:00Z\n"
                  + results.LOCK_RELEASED + " 2026-11-12T08:00:02Z\n")
        calls = []

        def fake(command, **kwargs):
            calls.append(command)
            if command[0] != "ssh":
                return subprocess.CompletedProcess(command, 0)
            if "--warm-only" in command[-1]:
                return subprocess.CompletedProcess(command, 0, stderr=self.progress(False, dirty=warm_dirty))
            return subprocess.CompletedProcess(command, publish_code, stderr=locked if not publish_code else "")

        with mock.patch.object(results.subprocess, "run", side_effect=fake), \
                mock.patch.object(results.sys, "stderr", new_callable=io.StringIO) as log:
            try:
                got = results.run(args)
            except subprocess.CalledProcessError as error:
                got = error
        return got, calls, log.getvalue()

    def skip_args(self):
        args = self.warm_args()
        args.skip_unchanged_secs = 3600
        args.state_dir = args.lock.parent / "state"
        return args

    def test_an_idle_root_is_published_once_and_then_takes_no_lock(self):
        args = self.skip_args()
        first, calls, _ = self.skip_run(args, warm_dirty=0)
        self.assertNotIn("unchanged", first)  # no record of a publication yet: it publishes
        self.assertTrue(any("flock" in c[-1] for c in calls))
        second, calls, log = self.skip_run(args, warm_dirty=0)
        self.assertEqual(second, {"campaign": "v1-test", "unchanged": True, "qwen_campaign": None})
        self.assertEqual(len(calls), 1)  # the warm round only
        self.assertNotIn("flock", calls[0][-1])
        self.assertIn("publication_skipped", log)

    def test_new_rows_another_collector_or_an_old_publication_are_published(self):
        args = self.skip_args()
        self.skip_run(args, warm_dirty=0)
        for name, change in (("new rows", lambda: None),
                             ("collector", lambda: setattr(args, "collector", "/project/ops/other/usnm-boinc")),
                             ("engine image", lambda: setattr(args, "engine_image", "sha256:" + "b" * 64)),
                             ("server", lambda: setattr(args, "server_ct", 904)),
                             ("batch container", lambda: setattr(args, "ctid", 905)),
                             ("old", lambda: results.published_path(args).write_text(json.dumps(
                                 {"at": time.time() - 3601, "inputs": json.loads(
                                     results.published_path(args).read_text())["inputs"]})))):
            with self.subTest(name):
                change()
                got, calls, _ = self.skip_run(args, warm_dirty=2 if name == "new rows" else 0)
                self.assertNotIn("unchanged", got)
                self.assertTrue(any("flock" in c[-1] for c in calls))
                self.assertTrue(self.skip_run(args, warm_dirty=0)[0]["unchanged"])

    def test_rows_warmed_before_a_deferred_publication_are_published_by_the_next_run(self):
        args = self.skip_args()
        self.skip_run(args, warm_dirty=0)
        deferred, _, _ = self.skip_run(args, warm_dirty=4, publish_code=75)
        self.assertEqual(deferred.returncode, 75)
        got, calls, _ = self.skip_run(args, warm_dirty=0)  # nothing new to warm, tables still behind
        self.assertNotIn("unchanged", got)
        self.assertTrue(any("flock" in c[-1] for c in calls))

    def test_a_warm_that_caches_rows_and_then_fails_leaves_no_record(self):
        args = self.skip_args()
        self.skip_run(args, warm_dirty=0)
        self.assertTrue(results.published_path(args).exists())
        with mock.patch.object(results.subprocess, "run",
                               return_value=subprocess.CompletedProcess(["ssh"], 1, stderr="boom\n")), \
                self.assertRaises(subprocess.CalledProcessError):
            results.run(args)
        self.assertFalse(results.published_path(args).exists())
        got, calls, _ = self.skip_run(args, warm_dirty=0)
        self.assertNotIn("unchanged", got)

    def test_a_run_without_the_flag_removes_an_earlier_record(self):
        args = self.skip_args()
        self.skip_run(args, warm_dirty=0)
        args.skip_unchanged_secs = 0
        self.skip_run(args, warm_dirty=3, publish_code=75)
        self.assertFalse(results.published_path(args).exists())

    def test_a_run_that_does_not_warm_removes_the_record_before_it_collects(self):
        args = self.skip_args()
        self.skip_run(args, warm_dirty=0)
        args.warm_without_lock = False
        args.skip_unchanged_secs = 0
        with mock.patch.object(results, "publish", side_effect=RuntimeError("load failed")), \
                self.assertRaises(RuntimeError):
            results.run(args)
        self.assertEqual([p.name for p in args.state_dir.iterdir()], ["v1-test.run.lock"])

    def test_a_record_that_expires_during_the_warm_does_not_skip(self):
        args = self.skip_args()
        self.skip_run(args, warm_dirty=0)
        loaded = json.loads(results.published_path(args).read_text())["at"]
        clock = iter([loaded + 3599, loaded + 3601])  # before the warm, then after it
        with mock.patch.object(results.time, "time", side_effect=lambda: next(clock, loaded + 3602)):
            got, calls, _ = self.skip_run(args, warm_dirty=0)
        self.assertNotIn("unchanged", got)
        self.assertTrue(any("flock" in c[-1] for c in calls))

    def test_a_record_another_run_took_meanwhile_is_not_put_back(self):
        args = self.skip_args()
        self.skip_run(args, warm_dirty=0)
        held = results.take_publication_record(args, ["same"])  # not this run's inputs: nothing stands
        self.assertIsNone(held)
        self.skip_run(args, warm_dirty=0)
        ours = results.take_publication_record(args, self.collect_args_of(args))
        self.assertIsNotNone(ours)
        self.assertIsNone(results.take_publication_record(args, self.collect_args_of(args)))  # the other run
        self.assertFalse(results.put_back_publication_record(args, self.collect_args_of(args), ours))
        self.assertEqual([p.name for p in args.state_dir.iterdir()], ["v1-test.run.lock"])

    @staticmethod
    def collect_args_of(args):
        root = f"/project/quality/{args.campaign}"
        return [args.collector, "quality", "collect", "--campaign", args.campaign, "--root", root,
                "--spool", "/project/usnmocr/results/0", "--qwen-root", root + "/no-qwen",
                "--qwen-spool", root + "/no-qwen", "--cache", root + "/collected-parts"]

    def test_a_second_run_of_the_same_root_is_deferred_while_the_first_holds_it(self):
        args = self.skip_args()
        args.state_dir.mkdir(parents=True)
        with (args.state_dir / "v1-test.run.lock").open("a") as other:
            fcntl.flock(other, fcntl.LOCK_EX)
            with mock.patch.object(results.subprocess, "run") as remote, \
                    mock.patch.object(results.sys, "stderr", new_callable=io.StringIO), \
                    self.assertRaises(subprocess.CalledProcessError) as busy:
                results.run(args)
            self.assertEqual(busy.exception.returncode, 75)
            remote.assert_not_called()
        self.assertNotIn("unchanged", self.skip_run(args, warm_dirty=0)[0])

    def test_a_record_that_cannot_be_set_aside_fails_the_root_before_it_collects(self):
        args = self.skip_args()
        self.skip_run(args, warm_dirty=0)
        with mock.patch.object(results.os, "replace", side_effect=PermissionError("read-only")), \
                mock.patch.object(results.subprocess, "run") as remote, \
                self.assertRaises(RuntimeError):
            results.run(args)
        remote.assert_not_called()

    def test_a_skipped_root_keeps_the_time_of_its_load(self):
        args = self.skip_args()
        self.skip_run(args, warm_dirty=0)
        before = results.published_path(args).read_text()
        self.assertTrue(self.skip_run(args, warm_dirty=0)[0]["unchanged"])
        self.assertEqual(results.published_path(args).read_text(), before)

    def test_a_held_root_is_never_recorded_or_skipped(self):
        args = self.skip_args()
        args.hold = True
        for _ in range(2):
            got, calls, _ = self.skip_run(args, warm_dirty=0)
            self.assertNotIn("unchanged", got)
        self.assertFalse(results.published_path(args).exists())

    def test_without_the_flag_every_run_publishes_and_nothing_is_recorded(self):
        args = self.warm_args()
        args.state_dir = args.lock.parent / "state"
        for _ in range(2):
            got, calls, _ = self.skip_run(args, warm_dirty=0)
            self.assertNotIn("unchanged", got)
            self.assertTrue(any("flock" in c[-1] for c in calls))
        self.assertFalse(results.published_path(args).exists())

    def test_skipping_needs_warming_and_a_bounded_age(self):
        base = ["--native-campaign", "v1-test", "--engine-image", "sha256:" + "a" * 64, "--ctid", "local"]
        for extra in (["--skip-unchanged-secs", "600"],
                      ["--skip-unchanged-secs", "600", "--hold", "--warm-without-lock", "--incremental",
                       "--step-lock-wait-secs", "60"],
                      ["--skip-unchanged-secs", "604801", "--warm-without-lock", "--incremental",
                       "--step-lock-wait-secs", "60"]):
            with self.subTest(extra=extra), mock.patch.object(results.sys, "stderr", new_callable=io.StringIO), \
                    self.assertRaises(SystemExit):
                results.main(base + extra)

    def test_warming_runs_while_the_host_lock_is_held_and_publication_defers_instead_of_waiting(self):
        args = self.warm_args()
        calls = []

        def fake(command, **kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, stderr=self.progress(False))

        with args.lock.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the partial loader's pass
            with mock.patch.object(results.subprocess, "run", side_effect=fake), \
                    mock.patch.object(results.sys, "stderr", new_callable=io.StringIO) as log:
                with self.assertRaises(subprocess.CalledProcessError) as error:
                    results.run(args)
        self.assertEqual(error.exception.returncode, 75)  # run_native reports it as deferred
        self.assertEqual(len(calls), 1)  # the warm round ran; no step lock, pull or load did
        self.assertNotIn("flock", calls[0][-1])
        self.assertIn("host_lock_busy", log.getvalue())

    def test_publication_waits_for_a_gap_in_the_host_lock(self):
        args = self.warm_args()
        args.host_lock_wait_secs = 30
        calls = []

        def fake(command, **kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 0, stderr=self.progress(False)
                                               if len(calls) == 1 else results.LOCK_ACQUIRED + " 2026-11-12T08:00:00Z\n")

        with args.lock.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            timer = threading.Timer(0.3, lambda: fcntl.flock(lock, fcntl.LOCK_UN))
            timer.start()
            try:
                with mock.patch.object(results.subprocess, "run", side_effect=fake):
                    self.assertEqual(results.run(args)["campaign"], "v1-test")
            finally:
                timer.join()
        self.assertEqual(len(calls), 5)  # warm, publish, pull, load, cleanup

    def test_the_whole_run_of_a_warming_service_holds_its_own_lock_not_the_host_lock(self):
        path, warm_path = self.root_lock("host.lock"), self.root_lock("warm.lock")
        argv = ["--campaign", "v1-test", "--engine-image", "sha256:" + "a" * 64, "--incremental",
                "--step-lock-wait-secs", "60", "--warm-without-lock",
                "--lock", str(path), "--warm-lock", str(warm_path)]
        with path.open("a") as host, mock.patch.object(results, "run", return_value={}) as run:
            fcntl.flock(host, fcntl.LOCK_EX | fcntl.LOCK_NB)
            results.main(argv)
            run.assert_called_once()
            with warm_path.open("a") as other:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(BlockingIOError):
                    results.main(argv)

    def root_lock(self, name):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return Path(directory.name) / name

    def test_a_publication_with_more_to_compute_than_the_lock_allows_is_deferred_not_failed(self):
        args = self.warm_args()
        locked = (results.LOCK_ACQUIRED + " 2026-11-12T08:00:00Z\n"
                  + '{"phase":"collect","progress":{"dirty":2,"deferred":true}}\n'
                  + results.LOCK_RELEASED + " 2026-11-12T08:00:50Z\n")
        replies = [self.progress(False), locked]
        calls = []

        def fake(command, **kwargs):
            calls.append(command)
            return subprocess.CompletedProcess(command, 1 if len(calls) == 2 else 0,
                                               stderr=replies.pop(0))

        with mock.patch.object(results.subprocess, "run", side_effect=fake), \
                mock.patch.object(results.sys, "stderr", new_callable=io.StringIO) as log:
            with self.assertRaises(subprocess.CalledProcessError) as error:
                results.run(args)
        self.assertEqual(error.exception.returncode, 75)  # run_native reports it as deferred
        self.assertEqual(len(calls), 2)  # nothing pulled or loaded
        self.assertIn('"phase": "collection_deferred"', log.getvalue())
        self.assertNotIn('"phase": "collection_failed"', log.getvalue())

    def test_a_locked_collection_ended_by_its_timeout_is_out_of_time_not_failed(self):
        args = self.warm_args()
        locked = results.LOCK_ACQUIRED + " 2026-11-12T08:00:00Z\n" + results.LOCK_RELEASED + " 2026-11-12T08:02:30Z\n"
        replies = [(0, self.progress(False)), (124, locked)]
        calls = []

        def fake(command, **kwargs):
            calls.append(command)
            code, stderr = replies.pop(0)
            return subprocess.CompletedProcess(command, code, stderr=stderr)

        with mock.patch.object(results.subprocess, "run", side_effect=fake), \
                mock.patch.object(results.sys, "stderr", new_callable=io.StringIO) as log:
            with self.assertRaises(results.OutOfTime) as error:
                results.run(args)
        self.assertEqual(error.exception.step, "locked collection")
        self.assertEqual(error.exception.returncode, 75)
        self.assertEqual(len(calls), 2)  # nothing pulled or loaded
        self.assertIn('"phase": "collection_out_of_time", "budget_seconds": 150', log.getvalue())
        self.assertNotIn("collection_failed", log.getvalue())

    def test_exit_124_before_the_lock_or_from_the_collector_itself_stays_a_failure(self):
        args = self.args()
        args.step_lock_wait_secs = 60
        for stderr, code in (("no receipt\n", 124), (results.LOCK_ACQUIRED + " 2026-11-12T08:00:00Z\n", 1)):
            with self.subTest(code=code), mock.patch.object(
                    results.subprocess, "run",
                    return_value=subprocess.CompletedProcess(["ssh"], code, stderr=stderr)), \
                    mock.patch.object(results.sys, "stderr", new_callable=io.StringIO):
                with self.assertRaises(subprocess.CalledProcessError) as error:
                    results.run(args)
                self.assertNotIsInstance(error.exception, results.OutOfTime)
                self.assertEqual(error.exception.returncode, code)

    def test_a_warm_round_or_load_ended_by_its_timeout_is_out_of_time(self):
        args = self.warm_args()
        with mock.patch.object(results.subprocess, "run",
                               return_value=subprocess.CompletedProcess(["ssh"], 124, stderr="")) as run, \
                mock.patch.object(results.sys, "stderr", new_callable=io.StringIO) as log:
            with self.assertRaises(results.OutOfTime) as error:
                results.run(args)
        self.assertEqual(error.exception.step, "warm round")
        self.assertEqual(run.call_count, 1)  # the lock is never taken
        self.assertIn("warm_out_of_time", log.getvalue())
        args = self.args()
        for code, expected in ((124, results.OutOfTime), (1, subprocess.CalledProcessError)):
            replies = [None, None, subprocess.CalledProcessError(code, ["pct"])]
            with self.subTest(code=code), mock.patch.object(results.subprocess, "run", side_effect=replies), \
                    mock.patch.object(results.sys, "stderr", new_callable=io.StringIO):
                with self.assertRaises(expected) as error:
                    results.run(args)
                self.assertEqual(isinstance(error.exception, results.OutOfTime), code == 124)

    def test_a_receipt_cut_off_by_a_timeout_is_still_an_acquisition(self):
        with mock.patch.object(results.sys, "stderr", new_callable=io.StringIO) as log:
            self.assertTrue(results.replay_collection_diagnostics(results.LOCK_ACQUIRED + " \n"))
            self.assertTrue(results.replay_collection_diagnostics(
                results.LOCK_ACQUIRED + " 2026-11-12T08:00:00Z\n" + results.LOCK_RELEASED + " \n"))
        self.assertNotIn("step_lock_held", log.getvalue())

    def test_the_lock_is_let_go_by_a_shell_that_says_so(self):
        args = self.args()
        args.step_lock_wait_secs = 60
        replies = [results.LOCK_ACQUIRED + " 2026-11-12T08:00:00Z\n"]
        with mock.patch.object(results.subprocess, "run",
                               return_value=subprocess.CompletedProcess(["ssh"], 0, stderr=replies[0])) as run:
            results.run(args)
        remote = shlex.split(run.call_args_list[0].args[0][-1])
        script = remote[remote.index("-c") + 1]
        self.assertIn(results.LOCK_RELEASED, script)
        self.assertNotIn("exec", script)  # exec would end the shell before it could say so

    def test_warming_without_the_lock_needs_a_cache_and_a_lock_wait(self):
        for extra in (["--step-lock-wait-secs", "60"], ["--incremental"]):
            with self.subTest(extra=extra), mock.patch.object(results, "run") as run:
                with self.assertRaises(SystemExit) as error:
                    results.main(["--campaign", "test", "--engine-image", "sha256:" + "a" * 64,
                                  "--warm-without-lock", *extra])
                self.assertEqual(error.exception.code, 2)
                run.assert_not_called()

    def test_native_qwen_joins_matching_campaign_and_batch8_without_submission(self):
        args = self.args()
        args.campaign = args.qwen_campaign = "qwen-nonenglish-v1"
        with mock.patch.object(results.subprocess, "run") as run:
            report = results.run(args)
            command = run.call_args_list[0].args[0][-1]
            self.assertIn("--root /project/quality/qwen-nonenglish-v1", command)
            self.assertIn("--qwen-root /project/qwen/qwen-nonenglish-v1", command)
            self.assertIn("--qwen-spool /project/usnmocr/results/8", command)
            # A loaded root's collector may predate the flag; its jobs never read batch 108.
            self.assertNotIn("--qwen-xiaomi-spool", command)
            self.assertIn("quality collect", command)
            self.assertNotIn("submit", command)
            self.assertEqual(report["qwen_campaign"], args.campaign)
            load = run.call_args_list[2].args[0][-1]
            self.assertIn("--campaign qwen-nonenglish-v1", load)
            self.assertIn("/results/qwen-nonenglish-v1/snapshots/", load)
            self.assertNotIn("--qwen-crop-states", command)

    def test_a_full_resolution_qwen_root_is_collected_from_batch_9(self):
        # A --crop-res full root submits as native-8b-full, batch 9 (#2168).
        args = self.args()
        args.campaign = args.qwen_campaign = "qwen-full"
        args.qwen_batch = 9
        with mock.patch.object(results.subprocess, "run") as run:
            results.run(args)
        command = run.call_args_list[0].args[0][-1]
        self.assertIn("--qwen-spool /project/usnmocr/results/9", command)
        self.assertNotIn("results/8", command)
        # The flag takes half or full only.
        source = Path(results.__file__).read_text()
        self.assertIn('"--qwen-batch", type=int, choices=(8, 9), default=8', source)

    def test_a_held_xiaomi_root_is_collected_from_batch_108_and_never_loaded(self):
        args = self.args()
        args.campaign = args.qwen_campaign = "x08-fre-wf1415"
        args.hold = True
        with mock.patch.object(results.subprocess, "run") as run:
            report = results.run(args)
        collect, pull, keep = [c.args[0] for c in run.call_args_list]
        self.assertIn("--qwen-xiaomi-spool /project/usnmocr/results/108", collect[-1])
        self.assertIn("--qwen-root /project/qwen/x08-fre-wf1415", collect[-1])
        self.assertIn("--snapshot-only", pull)
        self.assertFalse(any("load.py" in " ".join(map(str, call.args[0])) for call in run.call_args_list))
        self.assertEqual(keep[-2:], ["/var/lib/usnm-quality-feed/results/x08-fre-wf1415", "a" * 32])
        self.assertEqual((report["loaded"], report["held"]),
                         (False, "/var/lib/usnm-quality-feed/results/x08-fre-wf1415/held/latest/out/pages.parquet"))

    def test_a_held_root_sent_to_the_cpu_class_is_collected_from_batch_110_alone(self):
        args = self.args()
        args.campaign = args.qwen_campaign = "x08-cpu-pilot"
        args.hold, args.qwen_xiaomi_batch = True, 110
        with mock.patch.object(results.subprocess, "run") as run:
            self.assertFalse(results.run(args)["loaded"])
        command = shlex.split(run.call_args_list[0].args[0][-1])
        # The collector takes the flag once.
        self.assertEqual(command.count("--qwen-xiaomi-spool"), 1)
        self.assertEqual(command[command.index("--qwen-xiaomi-spool") + 1], "/project/usnmocr/results/110")
        self.assertNotIn("/project/usnmocr/results/108", command)

    def test_the_xiaomi_batch_reaches_held_roots_and_is_refused_elsewhere(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        common = ["--engine-image", "sha256:" + "a" * 64, "--lock", directory.name + "/lock",
                  "--state-dir", directory.name]
        root = ["--native-campaign", "x08-cpu-pilot"]
        for extra, batch in (([], 108), (["--qwen-xiaomi-batch", "110"], 110)):
            with self.subTest(batch=batch), mock.patch.object(results, "run", return_value={}) as run, \
                    mock.patch.object(results.sys, "stdout", new_callable=io.StringIO):
                results.main([*common, *root, "--hold", *extra])
                self.assertEqual(run.call_args.args[0].qwen_xiaomi_batch, batch)
        for extra in ([*root, "--qwen-xiaomi-batch", "110"],
                      [*root, "--hold", "--qwen-xiaomi-batch", "109"],
                      ["--campaign", "test", "--hold", "--qwen-xiaomi-batch", "110"]):
            with self.subTest(extra=extra), mock.patch.object(results, "run") as run, \
                    mock.patch.object(results.sys, "stderr", new_callable=io.StringIO):
                with self.assertRaises(SystemExit) as error:
                    results.main([*common, *extra])
                self.assertEqual(error.exception.code, 2)
                run.assert_not_called()

    def test_no_xiaomi_spool_without_a_qwen_campaign(self):
        with mock.patch.object(results.subprocess, "run") as run:
            results.run(self.args())
            self.assertNotIn("--qwen-xiaomi-spool", run.call_args_list[0].args[0][-1])

    def test_crop_states_reach_collectors_that_join_readings_only(self):
        args = self.args()
        args.qwen_crop_states = "/project/usnmocr/qwen/crop-states"
        with mock.patch.object(results.subprocess, "run") as run:
            results.run(args)
            self.assertNotIn("--qwen-crop-states", run.call_args_list[0].args[0][-1])
        args.campaign = args.qwen_campaign = "qwen-nonenglish-v1"
        with mock.patch.object(results.subprocess, "run") as run:
            results.run(args)
            self.assertIn("--qwen-crop-states /project/usnmocr/qwen/crop-states",
                          run.call_args_list[0].args[0][-1])

    def test_qwen_pages_reach_collectors_that_join_readings_only(self):
        args = self.args()
        args.qwen_pages = "/project/usnmocr/qwen/pages"
        with mock.patch.object(results.subprocess, "run") as run:
            results.run(args)
            self.assertNotIn("--qwen-pages", shlex.split(run.call_args_list[0].args[0][-1]))
        args.campaign = args.qwen_campaign = "qwen-nonenglish-v1"
        with mock.patch.object(results.subprocess, "run") as run:
            results.run(args)
            argv = shlex.split(run.call_args_list[0].args[0][-1])
            self.assertEqual(argv[argv.index("--qwen-pages") + 1], "/project/usnmocr/qwen/pages")


class NativeCampaignsTest(unittest.TestCase):
    ENGINE = "sha256:" + "a" * 64

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)

    def main(self, run, *extra):
        with mock.patch.object(results, "run", side_effect=run), \
                mock.patch.dict(os.environ, {"CTID": "901"}), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            results.main(["--engine-image", self.ENGINE, "--lock", os.devnull,
                          "--state-dir", str(self.state), *extra])
        return output.getvalue()

    def test_a_root_out_of_time_is_deferred_until_it_is_out_of_time_runs_in_a_row(self):
        outcomes = []

        def run(args):
            if args.campaign == "slow" and outcomes.pop(0):
                raise results.OutOfTime("locked collection", ["ssh"])
            return {"campaign": args.campaign}

        roots = ["--native-campaign", "slow", "--native-campaign", "other"]
        outcomes[:] = [True, True, False]  # two out of time, then a success clears the count
        for _ in range(3):
            output = self.main(run, *roots)
        self.assertIn('{"campaign": "other"}', output)
        self.assertFalse((self.state / "slow.out-of-time.json").exists())
        outcomes[:] = [True, True, True]
        for runs in (1, 2):
            output = self.main(run, *roots)
            self.assertIn('"status": "deferred"', output)
            self.assertIn(f'"out_of_time_runs": {runs}', output)
        with self.assertRaisesRegex(SystemExit, "native campaigns failed: slow"):
            self.main(run, *roots)

    def test_each_root_is_read_with_its_own_collector_and_named_joins_itself(self):
        seen = []

        def run(args):
            seen.append((args.campaign, args.qwen_campaign, args.collector))
            return {}

        self.main(run, "--collector", "/old/usnm-boinc", "--native-campaign", "qwen-nonenglish-v1",
                  "--native-campaign", "guard-v3=/guard/usnm-boinc")
        self.assertEqual(seen, [("qwen-nonenglish-v1", "qwen-nonenglish-v1", "/old/usnm-boinc"),
                                ("guard-v3", "guard-v3", "/guard/usnm-boinc")])

    def test_a_root_that_fails_does_not_stop_the_others_and_is_reported(self):
        seen = []

        def run(args):
            seen.append(args.campaign)
            if args.campaign == "first":
                raise subprocess.CalledProcessError(1, ["collect"])
            return {}

        with self.assertRaisesRegex(SystemExit, "native campaigns failed: first"):
            self.main(run, "--native-campaign", "first", "--native-campaign", "second")
        self.assertEqual(seen, ["first", "second"])

    def test_a_held_step_lock_defers_a_root_without_failing_the_run(self):
        def run(args):
            if args.campaign == "first":
                raise subprocess.CalledProcessError(75, ["collect"])
            return {"campaign": args.campaign}

        output = self.main(run, "--native-campaign", "first", "--native-campaign", "second")
        self.assertIn('"status": "deferred"', output)
        self.assertIn('{"campaign": "second"}', output)

    def test_one_way_of_naming_campaigns(self):
        for extra in ([], ["--campaign", "a", "--native-campaign", "b"]):
            with self.subTest(extra=extra), self.assertRaises(SystemExit), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.main(lambda args: {}, *extra)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            self.main(lambda args: {}, "--native-campaign", "a=relative/path")


class PullTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="results-test-"))
        self.addCleanup(shutil.rmtree, self.root)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name, body in {
            "pct": '#!/bin/sh\nexit 0\n',
            "ssh": """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
Path(os.environ["CALL"]).write_text(json.dumps(sys.argv[1:]))
raise SystemExit(int(os.environ.get("SSH_EXIT", "0")))
""",
        }.items():
            path = self.bin / name
            path.write_text(body)
            path.chmod(0o755)
        self.env = {**os.environ, "PATH": str(self.bin) + os.pathsep + os.environ["PATH"],
                    "CALL": str(self.root / "call.json"), "SERVER_HOST": "example.invalid",
                    "SERVER_CT": "902", "CTID": "901"}

    def test_snapshot_only_requires_fresh_file_and_propagates_remote_failure(self):
        for code in (0, 1):
            with self.subTest(code=code):
                result = subprocess.run(
                    ["bash", str(HERE / "quality-results-pull.sh"), "--campaign", "v1-test",
                     "--snapshot-only"], env={**self.env, "SSH_EXIT": str(code)},
                    capture_output=True, timeout=10)
                self.assertEqual(result.returncode, code)
                remote = json.loads((self.root / "call.json").read_text())[-1]
                self.assertIn("set -euo pipefail", remote)
                self.assertIn("test -f out/pages.parquet", remote)
                self.assertNotIn("collected/", remote)
                command = shlex.split(remote)[-1].replace(
                    "/srv/usnm-boinc/project/quality/v1-test", str(self.root))
                (self.root / "out").mkdir(exist_ok=True)
                page = self.root / "out/pages.parquet"
                if page.exists():
                    page.unlink()
                missing = subprocess.run(["bash", "-c", command], capture_output=True, timeout=10)
                self.assertNotEqual(missing.returncode, 0)
                page.write_bytes(b"fresh-snapshot")
                fresh = subprocess.run(["bash", "-c", command], capture_output=True, timeout=10)
                self.assertEqual(fresh.returncode, 0, fresh.stderr)
                self.assertIn(b"fresh-snapshot", fresh.stdout)

    def test_second_pipeline_cannot_run_while_host_lock_is_held(self):
        path = self.root / "results.lock"
        with path.open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.object(results, "run") as run:
                with self.assertRaises(BlockingIOError):
                    results.main(["--campaign", "v1-test", "--engine-image",
                                  "sha256:" + "a" * 64, "--ctid", "901", "--lock", str(path)])
                run.assert_not_called()

    def test_invalid_native_campaign_never_reaches_a_host(self):
        with mock.patch.object(results, "run") as run:
            with self.assertRaises(SystemExit):
                results.main(["--campaign", "v1-test", "--engine-image", "sha256:" + "a" * 64,
                              "--qwen-campaign", "../wrong-campaign"])
            run.assert_not_called()

    def test_timed_out_transfer_kills_children_even_when_parent_exits_on_term(self):
        late = self.root / "late-write"
        child = ("import signal,time;from pathlib import Path;"
                 "signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(1);"
                 f"Path({str(late)!r}).write_text('orphan')")
        parent = ("import subprocess,sys,time;"
                  f"subprocess.Popen([sys.executable,'-c',{child!r}]);time.sleep(20)")
        with self.assertRaises(subprocess.TimeoutExpired):
            results.transfer([sys.executable, "-c", parent], timeout=0.4)
        time.sleep(1)
        self.assertFalse(late.exists())
