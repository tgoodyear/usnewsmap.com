"""The BOINC server's host and container id come from a flag or SERVER_HOST / SERVER_CT, never a default.

Precedence for every script that reaches the BOINC server container: the flag, then the
environment variable, then an error that names both and a run that has done nothing. Nothing here
touches a network: ssh and pct are stubs or the dispatching functions are patched.
"""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def load(name):
    spec = importlib.util.spec_from_file_location(name, HERE / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


results = load("quality_results")
partial = load("quality_results_partial")
feed = load("qwen_feed")
source = load("qwen_source")

ENGINE = "sha256:" + "a" * 64
SETTINGS = ("SERVER_HOST", "SERVER_CT", "CTID")


def environment(**values):
    """os.environ without any of the settings, plus `values`."""
    env = {k: v for k, v in os.environ.items() if k not in SETTINGS}
    return mock.patch.dict(os.environ, env | values, clear=True)


class PythonSettingsTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)

    def silently(self, function, *args):
        with contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
            try:
                function(*args)
            except SystemExit as exit:
                return exit.code, err.getvalue()
        return None, err.getvalue()

    # quality_results.py: every run reaches the server.
    def results_main(self, *argv):
        base = ["--campaign", "test", "--engine-image", ENGINE, "--ctid", "902", "--lock", str(self.tmp / "lock")]
        with mock.patch.object(results, "run", return_value={}) as run:
            code, err = self.silently(results.main, [*base, *argv])
        return code, err, run

    def test_results_take_the_environment_when_no_flag_is_given(self):
        with environment(SERVER_HOST="env.example.invalid", SERVER_CT="904"):
            code, _, run = self.results_main()
        self.assertIsNone(code)
        self.assertEqual((run.call_args.args[0].server_host, run.call_args.args[0].server_ct),
                         ("env.example.invalid", 904))

    def test_results_flags_win_over_the_environment(self):
        with environment(SERVER_HOST="env.example.invalid", SERVER_CT="904"):
            code, _, run = self.results_main("--server-host", "flag.example.invalid", "--server-ct", "905")
        self.assertIsNone(code)
        self.assertEqual((run.call_args.args[0].server_host, run.call_args.args[0].server_ct),
                         ("flag.example.invalid", 905))

    def test_results_without_settings_name_the_flag_and_the_variable(self):
        for env, flags, expected in (({}, [], ("--server-host", "SERVER_HOST")),
                                     ({"SERVER_HOST": "h.example.invalid"}, [], ("--server-ct", "SERVER_CT")),
                                     ({}, ["--server-host", "h.example.invalid"], ("--server-ct", "SERVER_CT"))):
            with self.subTest(env=env, flags=flags), environment(**env):
                code, err, run = self.results_main(*flags)
                self.assertEqual(code, 2)
                for text in expected:
                    self.assertIn(text, err)
                run.assert_not_called()
                self.assertFalse((self.tmp / "lock").exists())

    # quality_results_partial.py: only the host-side modes reach the server.
    def partial_main(self, *argv):
        base = ["--campaign", "test", "--engine-image", ENGINE, "--collector", "/project/x", "--ctid", "902",
                "--lock", str(self.tmp / "lock"), "--inventory-lock", str(self.tmp / "inventory-lock"),
                "--state-dir", str(self.tmp / "state")]
        with mock.patch.object(partial, "host_passes", return_value={}) as passes, \
                mock.patch.object(partial, "host_refresh_inventory", return_value={}) as refresh, \
                mock.patch.object(partial, "refresh_inventory", return_value={}) as remote_inventory, \
                mock.patch.object(partial, "verified_load", return_value={}) as load_mode:
            code, err = self.silently(partial.main, [*base, *argv])
        return code, err, passes, refresh, remote_inventory, load_mode

    def test_partial_host_modes_take_the_environment_then_the_flags(self):
        for mode in ((), ("--refresh-inventory-only",)):
            with self.subTest(mode=mode):
                with environment(SERVER_HOST="env.example.invalid", SERVER_CT="904"):
                    code, _, passes, refresh, _, _ = self.partial_main(*mode)
                    called = refresh if mode else passes
                    self.assertIsNone(code)
                    self.assertEqual((called.call_args.args[0].server_host, called.call_args.args[0].server_ct),
                                     ("env.example.invalid", 904))
                with environment(SERVER_HOST="env.example.invalid", SERVER_CT="904"):
                    code, _, passes, refresh, _, _ = self.partial_main(
                        *mode, "--server-host", "flag.example.invalid", "--server-ct", "905")
                    called = refresh if mode else passes
                    self.assertEqual((called.call_args.args[0].server_host, called.call_args.args[0].server_ct),
                                     ("flag.example.invalid", 905))

    def test_partial_host_modes_without_settings_fail_before_doing_anything(self):
        for mode in ((), ("--refresh-inventory-only",)):
            with self.subTest(mode=mode), environment():
                code, err, passes, refresh, _, _ = self.partial_main(*mode)
                self.assertEqual(code, 2)
                self.assertIn("--server-host", err)
                self.assertIn("SERVER_HOST", err)
                passes.assert_not_called()
                refresh.assert_not_called()
                self.assertFalse((self.tmp / "lock").exists())
                self.assertFalse((self.tmp / "inventory-lock").exists())
            with self.subTest(mode=mode, missing="container"), environment(SERVER_HOST="h.example.invalid"):
                code, err, passes, refresh, _, _ = self.partial_main(*mode)
                self.assertEqual(code, 2)
                self.assertIn("SERVER_CT", err)
                passes.assert_not_called()
                refresh.assert_not_called()

    def test_partial_modes_that_run_inside_the_server_need_no_settings(self):
        with environment():
            code, err, _, _, remote_inventory, _ = self.partial_main("--remote-inventory")
        self.assertIsNone(code, err)
        remote_inventory.assert_called_once()

    # qwen_feed.py: the feed itself and the subset shipment.
    def feed_main(self, *argv):
        base = ["qwen_feed.py", "--campaign", "test", "--state", str(self.tmp), "--archive-host", "a.example.invalid",
                "--scan-server", "http://scan.example.invalid:8380", "--prep-ct", "902", "--server-host", "s.invalid"]
        with mock.patch.object(sys, "argv", [*base, *argv]), mock.patch.object(feed, "tick") as tick:
            code, err = self.silently(feed.main)
        return code, err, tick

    def test_feed_container_comes_from_the_flag_then_the_environment(self):
        with environment(SERVER_CT="904"):
            code, _, tick = self.feed_main()
            self.assertIsNone(code)
            self.assertEqual(tick.call_args.args[0].server_ct, 904)
            code, _, tick = self.feed_main("--server-ct", "905")
            self.assertEqual(tick.call_args.args[0].server_ct, 905)
        with environment():
            code, err, tick = self.feed_main()
            self.assertEqual(code, 2)
            self.assertIn("--server-ct", err)
            self.assertIn("SERVER_CT", err)
            tick.assert_not_called()

    def ship_main(self, *argv):
        base = ["quality-ship.sh", "--ship-subsets", "--campaign", "test", "--engine-image", ENGINE,
                "--qwen-engine-plan", "/project/plan.json", "--qwen-models", "/project/models",
                "--outbox", str(self.tmp), "--ship-lock-fd", "9"]
        with mock.patch.object(sys, "argv", [*base, *argv]), \
                mock.patch.object(feed, "ship_subsets", return_value=0) as ship:
            code, err = self.silently(feed.ship_main)
        return code, err, ship

    def test_subset_shipment_takes_flags_then_the_environment(self):
        with environment(SERVER_HOST="env.example.invalid", SERVER_CT="904"):
            code, _, ship = self.ship_main()
            self.assertIsNone(code)
            self.assertEqual((ship.call_args.args[0].server_host, ship.call_args.args[0].server_ct),
                             ("env.example.invalid", 904))
            code, _, ship = self.ship_main("--server-host", "flag.example.invalid", "--server-ct", "905")
            self.assertEqual((ship.call_args.args[0].server_host, ship.call_args.args[0].server_ct),
                             ("flag.example.invalid", 905))

    def test_subset_shipment_without_settings_does_nothing(self):
        for env, expected in (({}, "SERVER_HOST"), ({"SERVER_HOST": "h.example.invalid"}, "SERVER_CT")):
            with self.subTest(env=env), environment(**env):
                code, err, ship = self.ship_main()
                self.assertEqual(code, 2)
                self.assertIn(expected, err)
                ship.assert_not_called()
                self.assertEqual(list(self.tmp.iterdir()), [])

    # qwen_source.py: only --mode inspect reaches the server container.
    def source_main(self, *argv):
        base = ["qwen_source.py", "--campaign", "test", "--state", str(self.tmp), "--server-host", "s.invalid",
                "--scan-server", "http://scan.example.invalid:8380", "--archive-host", "a.invalid",
                "--prep-ct", "902"]
        with mock.patch.object(sys, "argv", [*base, *argv]), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps({"source": {}, "max_pages": 1}))), \
                mock.patch.object(source, "specification", side_effect=RuntimeError("reached the request")):
            try:
                code, err = self.silently(source.main)
            except RuntimeError:
                return "reached", ""
        return code, err

    def test_source_inspect_needs_the_container_and_register_does_not(self):
        with environment():
            code, err = self.source_main("--mode", "inspect")
            self.assertEqual(code, 2)
            self.assertIn("--server-ct", err)
            self.assertIn("SERVER_CT", err)
            self.assertEqual(self.source_main("--mode", "register")[0], "reached")
        with environment(SERVER_CT="904"):
            self.assertEqual(self.source_main("--mode", "inspect")[0], "reached")
        with environment():
            self.assertEqual(self.source_main("--mode", "inspect", "--server-ct", "905")[0], "reached")


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class ShellSettingsTest(unittest.TestCase):
    """Scripts run with stub ssh, scp and pct that only record their calls."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.tmp = Path(directory.name)
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.log = self.tmp / "log"
        for name in ("ssh", "scp", "pct"):
            stub = self.bin / name
            stub.write_text('#!/bin/sh\necho "%s $*" >> "$LOG"\ncat > /dev/null < /dev/null\n' % name)
            stub.chmod(0o755)

    def run_script(self, script, *argv, env=None):
        environment = {k: v for k, v in os.environ.items() if k not in SETTINGS}
        environment.update(PATH=f"{self.bin}{os.pathsep}{os.environ['PATH']}", LOG=str(self.log), **(env or {}))
        return subprocess.run(["bash", str(script), *argv], env=environment, capture_output=True, text=True,
                              timeout=60, stdin=subprocess.DEVNULL)

    def calls(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    # quality-retention.sh and provenance-export-fetch.sh: the settings check comes before any work.
    # Past it, each fails on something else here (no installed code, no export script).
    def test_retention_and_fetch_check_flags_then_environment_then_fail(self):
        scripts = (
            (HERE / "quality-retention.sh", "--server-host", "--server-ct", ("--code", str(self.tmp / "code")),
             "is not installed"),
            (HERE.parents[3] / "scripts/onprem/quality/provenance-export-fetch.sh", "--boinc-host", "--boinc-ct",
             ("--script", str(self.tmp / "none.py"), "--dest", str(self.tmp / "dest")), "no export script"),
        )
        for script, host_flag, ct_flag, extra, past in scripts:
            name = script.name
            with self.subTest(script=name, case="environment"):
                result = self.run_script(script, *extra, env={"SERVER_HOST": "env.example.invalid", "SERVER_CT": "904"})
                self.assertIn(past, result.stderr)
            with self.subTest(script=name, case="flags win"):
                # The environment would be rejected as a host name or a number; the flags are fine.
                result = self.run_script(script, host_flag, "flag.example.invalid", ct_flag, "905", *extra,
                                         env={"SERVER_HOST": "bad host", "SERVER_CT": "x"})
                self.assertIn(past, result.stderr)
            for env, flags, expected in (({}, (), (host_flag, "SERVER_HOST")),
                                         ({"SERVER_HOST": "h.example.invalid"}, (), (ct_flag, "SERVER_CT")),
                                         ({}, (host_flag, "h.example.invalid"), (ct_flag, "SERVER_CT"))):
                with self.subTest(script=name, env=env, flags=flags):
                    result = self.run_script(script, *flags, *extra, env=env)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("error:", result.stderr)
                    for text in expected:
                        self.assertIn(text, result.stderr)
                    self.assertNotIn(past, result.stderr)
                    self.assertEqual(self.calls(), [])
                    self.assertFalse((self.tmp / "dest").exists())
                    self.assertFalse((self.tmp / "code").exists())

    # The installers and the one-off setup script take required named flags only.
    def test_writer_setup_requires_its_three_flags(self):
        script = HERE / "qe_loc_writer_setup.sh"
        full = ["--src-ct", "902", "--dst-host", "h.example.invalid", "--dst-ct", "903"]
        for drop, flag in ((0, "--src-ct"), (2, "--dst-host"), (4, "--dst-ct")):
            with self.subTest(missing=flag):
                result = self.run_script(script, *full[:drop], *full[drop + 2:],
                                         env={"SERVER_HOST": "env.example.invalid", "SERVER_CT": "904"})
                self.assertEqual(result.returncode, 2)
                self.assertIn(flag, result.stderr)
                self.assertEqual(self.calls(), [])
        result = self.run_script(script, *full)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertTrue(any(c.startswith("pct exec 902 -- tar") for c in calls), calls)
        self.assertTrue(any(c.startswith("ssh") and "h.example.invalid" in c and "pct exec 903" in c for c in calls), calls)

    def test_handoff_installer_requires_its_three_flags(self):
        script = HERE.parent / "handoff-retention/install.sh"
        full = ["--host", "h.example.invalid", "--ctid", "903", "--storage-host", "s.example.invalid"]
        for drop, flag in ((0, "--host"), (2, "--ctid"), (4, "--storage-host")):
            with self.subTest(missing=flag):
                result = self.run_script(script, *full[:drop], *full[drop + 2:],
                                         env={"SERVER_HOST": "env.example.invalid", "SERVER_CT": "904"})
                self.assertEqual(result.returncode, 1)
                self.assertIn(flag, result.stderr)
                self.assertEqual(self.calls(), [])
        result = self.run_script(script, *full)
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls()
        self.assertTrue(any("root@h.example.invalid" in c and "bash -s -- 903" in c for c in calls), calls)
        self.assertTrue(any("root@s.example.invalid" in c for c in calls), calls)

    def test_quality_installer_requires_host_container_scan_server_and_server_flags(self):
        script = HERE / "quality-feed-install.sh"
        full = ["--campaign", "test", "--engine-image", ENGINE, "--host", "h.example.invalid", "--ctid", "902",
                "--scan-server", "http://scan.example.invalid:8380",
                "--server-host", "s.example.invalid", "--server-ct", "903"]
        for flag in ("--host", "--ctid", "--scan-server", "--server-host", "--server-ct"):
            with self.subTest(missing=flag):
                at = full.index(flag)
                result = self.run_script(script, *full[:at], *full[at + 2:],
                                         env={"SERVER_HOST": "env.example.invalid", "SERVER_CT": "904"})
                self.assertEqual(result.returncode, 1)
                self.assertIn(flag, result.stderr)
                self.assertEqual(self.calls(), [])
        result = self.run_script(script, *full)
        self.assertEqual(result.returncode, 0, result.stderr)
        remote = [c for c in self.calls() if c.startswith("ssh") and "bash -s --" in c]
        self.assertEqual(len(remote), 1, self.calls())
        self.assertIn("root@h.example.invalid", remote[0])
        self.assertIn("s.example.invalid 903 1", remote[0])
        result = self.run_script(script, *full, "--submit-chunks", "4")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(any("s.example.invalid 903 4" in c for c in self.calls()))
        # What quality-ship.sh refuses is refused here, before anything is sent.
        before = self.calls()
        for bad in ("0", "1000", "x"):
            with self.subTest(submit_chunks=bad):
                result = self.run_script(script, *full, "--submit-chunks", bad)
                self.assertEqual(result.returncode, 1)
                self.assertIn("--submit-chunks: 1 to 999", result.stderr)
                self.assertEqual(self.calls(), before)

    def test_the_quality_service_runs_with_an_env_file_from_before_submit_chunks(self):
        unit = (HERE / "usnm-quality-ship.service").read_text()
        # A later setting wins, so the default has to come before the file.
        self.assertLess(unit.index("\nEnvironment=SUBMIT_CHUNKS=1\n"), unit.index("\nEnvironmentFile="))
        self.assertIn("--submit-chunks ${SUBMIT_CHUNKS}", unit)


if __name__ == "__main__":
    unittest.main()
