import contextlib
import importlib.util
import io
import json
import os
import signal
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("release_window", HERE / "release-window.py")
rw = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rw)

spec = importlib.util.spec_from_file_location(
    "app_version_outcomes", HERE.parents[1] / "images/server/app-version-outcomes.py")
avo = importlib.util.module_from_spec(spec)
spec.loader.exec_module(avo)

LOG = """2026-11-27 18:56:17 UTC  [RESULT#121081 usnm_qwen_aa_0] Valid; granted 1966 credit [HOST#10]
2026-11-27 18:56:17 UTC  [HOST#10 AV#138] [outlier=0] Updating HAV in DB.
2026-11-27 18:56:17 UTC  [RESULT#121082 usnm_qwen_aa_1] Valid; granted 1966 credit [HOST#16]
2026-11-27 18:56:17 UTC  [HOST#16 AV#112] [outlier=0] Updating HAV in DB.
2026-11-27 19:00:00 UTC  [RESULT#121090 usnm_qwen_bb_0] Invalid [HOST#5]
"""


def outcomes(valid=0, invalid=0, client_errors=0, validate_errors=0):
    return {"event": "boinc_app_version_outcomes", "valid": valid, "invalid": invalid,
            "client_errors": client_errors, "validate_errors": validate_errors}


class Runner:
    """Answers app-version-hold.php and the outcomes step in order; records every command."""
    def __init__(self, reports, hold_rc=0, stranded=None, release_rc=0):
        self.reports, self.hold_rc, self.release_rc, self.calls = list(reports), hold_rc, release_rc, []
        self.stranded = stranded or {}
        self.trials = {}

    def __call__(self, cmd, **_):
        self.calls.append(cmd)
        if "app-version-outcomes" in cmd:
            return subprocess.CompletedProcess(cmd, 0, json.dumps(self.reports.pop(0)) + "\n", "")
        if "--apply" not in cmd:  # the hold preview
            refused = bool(self.stranded) and "--accept-stranded" not in cmd
            return subprocess.CompletedProcess(
                cmd, 1 if refused else 0, json.dumps({"stranded_workunits": self.stranded}) + "\n",
                "Refusing: unfinished workunits pinned" if refused else "")
        rc = self.release_rc if "release" in cmd else self.hold_rc
        record = json.dumps({"stranded_trial_workunits": self.trials}) + "\n"
        return subprocess.CompletedProcess(cmd, rc, record, "Refusing: example" if rc else "")

    def actions(self):
        """The applied actions, in order (previews left out)."""
        return [c[c.index("--action") + 1] for c in self.calls if "--action" in c and "--apply" in c]


class WindowTests(unittest.TestCase):
    def window(self, reports, apply=True, validated=2, max_hours=1, hold_rc=0, poll_secs=60, on_sleep=None,
               stranded=None, accept_stranded=False, release_rc=0):
        self.dir = tempfile.TemporaryDirectory()
        log = Path(self.dir.name) / "validator.log"
        log.write_text("")
        args = rw.arguments(["--app-version", "138", "--validated", str(validated), "--max-hours", str(max_hours),
                             "--poll-secs", str(poll_secs), "--journal-dir", self.dir.name,
                             *(["--apply"] if apply else []),
                             *(["--accept-stranded"] if accept_stranded else [])])
        self.now = [1_000_000]
        runner = Runner(reports, hold_rc, stranded, release_rc)

        self.slept = 0

        def sleep(secs):
            self.slept += 1
            self.now[0] += secs
            if on_sleep:
                on_sleep()
        return rw.Window(args, run=runner, clock=lambda: self.now[0], sleep=sleep, log=log), runner

    def tearDown(self):
        if hasattr(self, "dir"):
            self.dir.cleanup()

    def journal(self):
        (path,) = Path(self.dir.name).glob("release-window-av138-*.jsonl")
        return [json.loads(line)["event"] for line in path.read_text().splitlines()]

    def test_qualifies_after_k_valid_results_and_stays_released(self):
        w, r = self.window([outcomes(valid=1), outcomes(valid=2)])
        self.assertEqual(w.run_window(), 0)
        self.assertEqual(r.actions(), ["release"])
        self.assertEqual(self.journal(), ["window_open", "precheck", "release", "poll", "poll", "window_qualified"])

    def test_first_client_error_holds_at_once(self):
        w, r = self.window([outcomes(valid=1), outcomes(valid=1, client_errors=1)])
        self.assertEqual(w.run_window(), 2)
        self.assertEqual(r.actions(), ["release", "hold"])

    def test_invalid_or_validate_error_holds(self):
        for bad in (outcomes(invalid=1), outcomes(validate_errors=1)):
            w, r = self.window([bad])
            self.assertEqual(w.run_window(), 2)
            self.assertEqual(r.actions(), ["release", "hold"])
            self.dir.cleanup()

    def test_expiry_holds(self):
        w, r = self.window([outcomes(valid=0)] * 61, max_hours=1)
        self.assertEqual(w.run_window(), 3)
        self.assertEqual(r.actions(), ["release", "hold"])

    def test_dry_run_changes_nothing_and_does_not_sleep(self):
        w, r = self.window([], apply=False, poll_secs=3600)
        self.assertEqual(w.run_window(), 0)
        self.assertEqual(r.calls, [])
        self.assertEqual(self.slept, 0)

    def test_failed_release_is_a_tool_error_and_is_held_again(self):
        w, r = self.window([], release_rc=1)
        self.assertEqual(w.run_window(), 1)
        self.assertEqual(r.actions(), ["release", "hold"])

    def test_a_late_read_after_the_deadline_cannot_qualify(self):
        # Copilot on #2180: --max-hours 1 --poll-secs 3600, the first read lands at the deadline.
        w, r = self.window([outcomes(valid=3)], max_hours=1, poll_secs=3600)
        self.assertEqual(w.run_window(), 3)
        self.assertEqual(r.actions(), ["release", "hold"])
        self.assertEqual(rw.decide(outcomes(valid=9), 3, now=100, deadline=100), "expired")

    def test_ctrl_c_while_watching_holds_again(self):
        def interrupt():
            raise KeyboardInterrupt
        w, r = self.window([], on_sleep=interrupt)
        self.assertEqual(w.run_window(), 1)
        self.assertEqual(r.actions(), ["release", "hold"])

    def test_sigterm_and_sighup_hold_again(self):
        for sig in (signal.SIGTERM, signal.SIGHUP):
            w, r = self.window([], on_sleep=lambda: os.kill(os.getpid(), sig))
            self.assertEqual(w.run_window(), 1)
            self.assertEqual(r.actions(), ["release", "hold"])
            self.assertEqual(signal.getsignal(sig), signal.SIG_DFL)
            self.dir.cleanup()

    def test_an_oserror_starting_the_outcomes_command_holds_again(self):
        w, r = self.window([outcomes()])
        real = r.__call__

        def run(cmd, **kw):
            if "app-version-outcomes" in cmd:
                raise OSError("usnm-boinc-step: not found")
            return real(cmd, **kw)
        w.run = run
        self.assertEqual(w.run_window(), 1)
        self.assertEqual(r.actions(), ["release", "hold"])

    def test_a_journal_write_failure_holds_again_without_the_journal(self):
        w, r = self.window([outcomes(valid=0)])

        def broken_note(event, **fields):
            if event == "poll":
                raise OSError("disk full")
        w.note = broken_note
        self.assertEqual(w.run_window(), 1)
        self.assertEqual(r.actions(), ["release", "hold"])

    def test_the_cleanup_hold_does_not_need_the_journal(self):
        # Every write fails from the release on, the cleanup's own entry included.
        w, r = self.window([outcomes(valid=0)])

        def broken_note(event, **fields):
            if event not in ("window_open", "precheck"):
                raise OSError("read-only file system")
        w.note = broken_note
        self.assertEqual(w.run_window(), 1)
        self.assertEqual(r.actions(), ["release", "hold"])

    def test_stranded_work_refuses_to_open_without_accept_stranded(self):
        w, r = self.window([outcomes(valid=2)], stranded={"121": 4})
        self.assertEqual(w.run_window(), 1)
        self.assertEqual(r.actions(), [])  # never released, so nothing to hold

    def test_accept_stranded_opens_and_is_passed_to_every_hold(self):
        w, r = self.window([outcomes(client_errors=1)], stranded={"121": 4}, accept_stranded=True)
        self.assertEqual(w.run_window(), 2)
        self.assertEqual(r.actions(), ["release", "hold"])
        holds = [c for c in r.calls if "--apply" in c and "hold" in c]
        self.assertTrue(all("--accept-stranded" in c for c in holds))
        release = next(c for c in r.calls if "--apply" in c and "release" in c)
        self.assertNotIn("--accept-stranded", release)

    def test_a_qualification_that_cannot_be_journaled_holds_again(self):
        w, r = self.window([outcomes(valid=2)])
        real = w.note

        def note(event, **fields):
            if event == "window_qualified":
                raise OSError("disk full")
            real(event, **fields)
        w.note = note
        self.assertEqual(w.run_window(), 1)
        self.assertEqual(r.actions(), ["release", "hold"])

    def test_every_failed_hold_warns_with_its_stderr_and_the_recovery_command(self):
        w, r = self.window([outcomes(client_errors=1)], hold_rc=1)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(w.run_window(), 1)
        text = err.getvalue()
        self.assertIn("HOLD FAILED", text)
        self.assertIn("Refusing: example", text)
        self.assertIn("--action hold --apply", text)
        # The failure hold and the cleanup hold each warn.
        self.assertEqual(text.count("HOLD FAILED"), 2)

    def test_every_hold_names_the_trial_units_it_strands(self):
        def fails(*_):
            raise OSError("no such command")
        for on_sleep, reports in ((None, [outcomes(client_errors=1)]), (fails, [outcomes()])):
            w, r = self.window(reports, on_sleep=on_sleep)
            r.trials = {"107": 24}
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                w.run_window()
            self.assertEqual(r.actions(), ["release", "hold"])
            self.assertEqual(err.getvalue().count('{"107": 24}'), 1)
            self.assertIn("Stop a trial", err.getvalue())
            entries = [json.loads(line) for line in Path(w.journal).read_text().splitlines()]
            self.assertEqual([e["event"] for e in entries if e.get("stranded_trial_workunits") == {"107": 24}],
                             ["cleanup_hold" if on_sleep else "hold"])

    def test_a_hold_that_strands_no_trial_says_nothing_of_them(self):
        w, _ = self.window([outcomes(client_errors=1)])
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            w.run_window()
        self.assertEqual(err.getvalue(), "")

    def test_qualification_does_not_hold(self):
        w, r = self.window([outcomes(valid=2)])
        self.assertEqual(w.run_window(), 0)
        self.assertEqual(r.actions(), ["release"])

    def test_argument_bounds(self):
        for bad in (["--validated", "0"], ["--max-hours", "200"], ["--poll-secs", "5"]):
            with self.assertRaises(SystemExit):
                rw.arguments(["--app-version", "1", *bad])

    def test_validator_log_attributes_valid_results_to_their_app_version(self):
        self.assertEqual(rw.valid_in_log(LOG.splitlines(), 138), {"121081"})
        self.assertEqual(rw.valid_in_log(LOG.splitlines(), 112), {"121082"})


class OutcomesTests(unittest.TestCase):
    def test_summary(self):
        doc = avo.summary([(1, 1, 3), (3, 0, 1), (1, 2, 1), (6, 0, 2)], 138, 100)
        self.assertEqual((doc["valid"], doc["invalid"], doc["client_errors"], doc["validate_errors"]), (3, 1, 1, 2))

    def test_trials_do_not_count_for_or_against_a_version(self):
        # A new model that fails in a trial (batch 7301) must not hold a released version again.
        with patch.object(avo.subprocess, "run") as run, contextlib.redirect_stdout(io.StringIO()):
            run.return_value.stdout = ""
            self.assertEqual(avo.main(["--mysql-defaults-file", "x", "--database", "db", "--app-version-id", "7",
                                       "--since", "100"]), 0)
        sql = run.call_args.args[0][-1]
        with contextlib.closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
CREATE TABLE result (app_version_id INTEGER, batch INTEGER, received_time INTEGER, server_state INTEGER,
 outcome INTEGER, validate_state INTEGER);
INSERT INTO result VALUES (7, 1, 100, 5, 1, 1), (7, 0, 100, 5, 3, 0), (7, 7301, 100, 5, 3, 0),
 (7, 7301, 100, 5, 1, 1), (8, 1, 100, 5, 1, 1), (7, 1, 99, 5, 1, 1);
""")
            self.assertEqual(sorted(db.execute(sql)), [(1, 1, 1), (3, 0, 1)])

    def test_argument_checks(self):
        self.assertEqual(avo.main(["--mysql-defaults-file", "x", "--database", "a;b", "--app-version-id", "1",
                                   "--since", "0"]), 2)


if __name__ == "__main__":
    unittest.main()
