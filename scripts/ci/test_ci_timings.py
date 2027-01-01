import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


def load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = load("run-unit-tests")
rust = load("rust-test-times")


class Shards(unittest.TestCase):
    def test_migrated_boinc_scripts_are_discovered_and_exclusions_retained(self):
        run, left_out = runner.selected()
        self.assertIn(("boinc/scripts/test_batch_scheduler.py", None), run)
        self.assertTrue(any(path == "boinc/scripts/test_patch_server_gold_routing.py"
                            for path, _ in left_out))

    def test_every_selected_module_runs_in_exactly_one_balanced_shard(self):
        files = [(name, None) for name in runner.WEIGHTS]
        files += [(f"scripts/new/test_{i}.py", None) for i in range(40)]
        shards = [runner.shard_files(files, i, 3) for i in range(3)]
        flattened = [item for shard in shards for item in shard]
        self.assertEqual(sorted(flattened), sorted(files))
        self.assertEqual(len({item[0] for item in flattened}), len(files))
        for name in list(runner.WEIGHTS)[:3]:
            self.assertEqual(sum(name in {item[0] for item in s} for s in shards), 1)
        heavy = [next(i for i, s in enumerate(shards) if (name, None) in s)
                 for name in list(runner.WEIGHTS)[:3]]
        self.assertEqual(len(set(heavy)), 3)
        self.assertEqual(runner.shard_files(list(reversed(files)), 0, 3), shards[0])

    def test_untracked_files_left_by_the_run_fail_it_and_are_listed(self):
        import contextlib
        import io
        for before, after, status, listed in [
            ({"old.txt"}, {"old.txt"}, 0, False),
            ({"old.txt"}, {"old.txt", ".qwen-x/"}, 1, True),
            (None, {".qwen-x/"}, 0, False),
            ({"old.txt"}, None, 0, False),
        ]:
            with self.subTest(before=before, after=after), \
                    patch.object(runner, "selected", return_value=([("scripts/test_x.py", None)], [])), \
                    patch.object(runner, "run_module", return_value=(0, "Ran 1 test in 0.1s\nOK\n", False)), \
                    patch.object(runner, "untracked", side_effect=[before, after]):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(runner.main([]), status)
                self.assertEqual(".qwen-x/" in out.getvalue(), listed)

    def test_untracked_reads_git_and_tolerates_a_checkout_that_is_not_a_repository(self):
        import os
        import subprocess
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(root.parent)}
            with patch.dict(os.environ, env):
                self.assertIsNone(runner.untracked(root))
                subprocess.run(["git", "init", "-q"], cwd=root, check=True)
                (root / "tracked.txt").write_text("x")
                subprocess.run(["git", "add", "tracked.txt"], cwd=root, check=True)
                (root / "new dir").mkdir()
                (root / "new dir" / "f.txt").write_text("x")
                (root / "plain.txt").write_text("x")
                self.assertEqual(runner.untracked(root), {"new dir/f.txt", "plain.txt"})
                # A file added inside a directory that was already untracked is a new path too.
                before = runner.untracked(root)
                (root / "new dir" / "g.txt").write_text("x")
                self.assertEqual(runner.untracked(root) - before, {"new dir/g.txt"})

    def test_module_failure_and_zero_collection_still_fail(self):
        for code, output in [(1, "Ran 2 tests in 0.1s\nFAILED\n"), (0, "Ran 0 tests in 0.0s\nOK\n")]:
            with self.subTest(code=code, output=output), \
                    patch.object(runner, "selected", return_value=([("scripts/test_x.py", None)], [])), \
                    patch.object(runner, "run_module", return_value=(code, output, False)):
                self.assertEqual(runner.main([]), 1)

    def test_the_output_ends_with_every_modules_time(self):
        import contextlib
        import io
        files = [f"scripts/test_{n}.py" for n in range(12)]
        with patch.object(runner, "selected", return_value=([(rel, None) for rel in files], [])), \
                patch.object(runner, "run_module", return_value=(0, "Ran 3 tests in 0.1s\nOK\n", False)), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(runner.main([]), 0)
        times = out.getvalue().split("Time per module, slowest first:\n")[1].splitlines()
        self.assertEqual(sorted(line.split()[-1] for line in times), sorted(files))
        for line in times:
            self.assertRegex(line, r"^ *\d+\.\d{3}s +3 tests ")

    def test_timings_are_written_for_failed_modules(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch.object(runner, "selected", return_value=([("scripts/test_x.py", None)], [])), \
                patch.object(runner, "run_module",
                             return_value=(1, "Ran 1 test in 0.1s\nFAILED\n", False)):
            import json
            path = Path(directory) / "timings.json"
            self.assertEqual(runner.main(["--timings", str(path)]), 1)
            self.assertEqual(json.loads(path.read_text())[0]["exitcode"], 1)

    def test_nested_unittest_output_uses_the_module_summary(self):
        import json
        for count, status in [(4, 0), (0, 1)]:
            with self.subTest(count=count), tempfile.TemporaryDirectory() as directory, \
                    patch.object(runner, "selected", return_value=([("scripts/test_x.py", None)], [])), \
                    patch.object(runner, "run_module", return_value=(
                        0, f"Ran 2 tests in 0.1s\nOK\nRan {count} tests in 0.2s\nOK\n", False)):
                path = Path(directory) / "timings.json"
                self.assertEqual(runner.main(["--timings", str(path)]), status)
                self.assertEqual(json.loads(path.read_text())[0]["tests"], count)

    def test_a_test_file_that_hangs_is_killed_and_fails_even_when_a_child_keeps_its_output_open(self):
        import contextlib
        import io
        import os
        import time
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "test_hang.py").write_text(
                "import subprocess, sys, time, unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_orphan_then_wait(self):\n"
                "        subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'],\n"
                "                         start_new_session=True)\n"
                "        time.sleep(300)\n")
            started = time.monotonic()
            output = io.StringIO()
            with patch.object(runner, "ROOT", root), \
                    patch.object(runner, "selected", return_value=([("test_hang.py", None)], [])), \
                    contextlib.redirect_stdout(output):
                status = runner.main(["--module-timeout-seconds", "2"])
            self.assertEqual(status, 1)
            self.assertLess(time.monotonic() - started, 20)
            self.assertIn("TIMED OUT: test_hang.py", output.getvalue())
            self.assertIn("FAILED: test_hang.py (timed out)", output.getvalue())

    def test_a_finished_file_is_not_held_up_by_an_orphan_that_inherited_its_output(self):
        import time
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "test_orphan.py").write_text(
                "import subprocess, sys, unittest\n"
                "class T(unittest.TestCase):\n"
                "    def test_leaves_an_orphan(self):\n"
                "        subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(15)'],\n"
                "                         start_new_session=True)\n")
            started = time.monotonic()
            with patch.object(runner, "ROOT", root):
                code, output, timed_out = runner.run_module("test_orphan.py", 60)
            self.assertEqual((code, timed_out), (0, False))
            self.assertIn("Ran 1 test", output)
            self.assertLess(time.monotonic() - started, 10)


class RustTimings(unittest.TestCase):
    def test_ansi_and_failed_binaries_are_reported_without_reusing_old_name(self):
        text = ("\x1b[92mRunning\x1b[0m tests/a.rs (target/a)\n"
                "test result: ok. 2 passed; finished in 1.20s\n"
                "test result: ok. 0 passed; finished in 50.00s\n"
                "Running tests/b.rs (target/b)\n"
                "test result: FAILED. 1 failed; finished in 2.50s\n"
                "Doc-tests crate_a\n"
                "test result: ok. 0 passed; finished in 0.00s\n")
        self.assertEqual(rust.timings(text), [
            (2.5, "FAILED", "tests/b.rs (target/b)"),
            (1.2, "ok", "tests/a.rs (target/a)"), (0.0, "ok", "crate_a"),
        ])

    def test_nextest_junit_sums_each_binary_and_flags_failures(self):
        report = """<testsuites>
          <testsuite name="a::lib"><testcase name="x" time="1.5"/><testcase name="y" time="0.5"/></testsuite>
          <testsuite name="b::api"><testcase name="z" time="0.25"><failure message="boom"/></testcase></testsuite>
        </testsuites>"""
        self.assertEqual(rust.junit_timings(report), [(2.0, "ok", "a::lib"), (0.25, "FAILED", "b::api")])
