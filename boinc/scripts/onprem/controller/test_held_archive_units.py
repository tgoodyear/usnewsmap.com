"""Per-plan held-archive units and the pause of every timer (#2052):
python3 -m unittest -v boinc/scripts/onprem/controller/test_held_archive_units.py

The template unit files are parsed and checked (and run through `systemd-analyze verify` where
it is installed), held-archive-plan.sh runs against a fake held-archive.sh, install.sh installs
into a temporary root, and pause-timers.sh runs against a fake systemctl that keeps each unit's
state in a file.
"""

import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ONPREM = HERE.parent
PLAN_SCRIPT = HERE / "held-archive-plan.sh"
PAUSE = HERE / "pause-timers.sh"
INSTALL = HERE / "install.sh"
SERVICE = ONPREM / "usnm-boinc-held-archive@.service"
TIMER = ONPREM / "usnm-boinc-held-archive@.timer"
MAIN_SERVICE = ONPREM / "usnm-boinc-held-archive.service"
MAIN_TIMER = ONPREM / "usnm-boinc-held-archive.timer"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ONPREM.parent))
import feed_collect  # noqa: E402
from test_controller_units import DRAIN_FLAGS, MAIN_FLAGS, NATIVE_FLAGS, parse_unit  # noqa: E402

# The fake held-archive.sh: logs its arguments and the tick lock variable, one JSON line a run.
FAKE_ARCHIVE = r'''#!/usr/bin/env bash
python3 -c 'import json, os, sys; print(json.dumps({"argv": sys.argv[1:], "tick_lock": os.environ.get("USNM_HELD_ARCHIVE_TICK_LOCK")}))' "$@" >> "$FAKE_LOG"
exit "${FAKE_EXIT:-0}"
'''

# The fake systemctl. $FAKE_UNITS holds one file per unit with its active state. list-units
# prints the units matching the patterns whose state is in --state. stop and start set a unit
# inactive or active. A unit with a <unit>.polls file ends (goes inactive) after that many
# list-units calls that show it, and then applies <unit>.then, a "unit state" line: an archive
# run that starts main's timer again when it ends. $FAKE_FAIL names "verb unit" pairs that fail.
FAKE_SYSTEMCTL = r'''#!/usr/bin/env python3
import fnmatch, os, sys
from pathlib import Path
units = Path(os.environ["FAKE_UNITS"])
args = sys.argv[1:]
with open(os.environ["FAKE_SYSTEMCTL_LOG"], "a") as log:
    log.write(" ".join(args) + "\n")
verb = args[0]
failing = [entry.strip() for entry in os.environ.get("FAKE_FAIL", "").split(",") if entry.strip()]
if verb == "list-units":
    if "list-units" in failing:
        sys.exit(1)
    states = next(a.split("=", 1)[1].split(",") for a in args if a.startswith("--state="))
    patterns = [a for a in args[1:] if not a.startswith("--")]
    for path in sorted(units.iterdir()):
        if "." in path.suffix and path.suffix in (".polls", ".then"):
            continue
        state = path.read_text().strip()
        if state not in states or not any(fnmatch.fnmatchcase(path.name, p) for p in patterns):
            continue
        print(f"{path.name} loaded {state} sub A unit")
        polls = units / (path.name + ".polls")
        if polls.exists():
            left = int(polls.read_text()) - 1
            polls.write_text(str(left))
            if left <= 0:
                polls.unlink()
                path.write_text("inactive\n")
                then = units / (path.name + ".then")
                if then.exists():
                    other, new = then.read_text().split()
                    (units / other).write_text(new + "\n")
elif verb in ("stop", "start"):
    for unit in args[1:]:
        if f"{verb} {unit}" in failing:
            sys.exit(1)
        (units / unit).write_text(("inactive" if verb == "stop" else "active") + "\n")
'''


class TemplateUnits(unittest.TestCase):
    def test_the_service_runs_the_plan_script_as_the_main_units_run(self):
        unit = parse_unit(SERVICE)
        self.assertEqual(set(unit), {"Unit", "Service"})
        service, main = unit["Service"], parse_unit(MAIN_SERVICE)["Service"]
        (start,) = service["ExecStart"]
        argv = start.split()
        self.assertEqual(argv[0], "/usr/bin/bash")
        self.assertEqual(ONPREM.parents[2] / argv[1].removeprefix("/opt/usnm/"), PLAN_SCRIPT)
        self.assertEqual(argv[2:], ["--plan", "%i"])
        # Everything but the command is the main plan's unit: the same locks, limits and stop.
        for key in ("Type", "WorkingDirectory", "Environment", "TimeoutStartSec", "KillMode",
                    "TimeoutStopSec", "Nice"):
            self.assertEqual(service[key], main[key], key)
        self.assertEqual(set(service), set(main))
        # The boot lease break is ordered before this run from this side: its unit names only
        # the main plan's archive.
        self.assertIn("usnm-boinc-controller-lease-break.service", unit["Unit"]["After"][0].split())

    def test_the_timer_keeps_the_main_plans_cadence(self):
        unit = parse_unit(TIMER)
        self.assertEqual(set(unit), {"Unit", "Timer", "Install"})
        self.assertEqual(unit["Timer"], parse_unit(MAIN_TIMER)["Timer"])
        self.assertEqual(unit["Install"], {"WantedBy": ["timers.target"]})

    def test_the_default_flags_are_the_main_units_and_skip_if_idle(self):
        (start,) = parse_unit(MAIN_SERVICE)["Service"]["ExecStart"]
        main_flags = start.split()[2:]
        text = PLAN_SCRIPT.read_text()
        declared = text[text.index("DEFAULT_FLAGS=(") + len("DEFAULT_FLAGS=("):]
        declared = declared[:declared.index(")")].split()
        self.assertEqual(declared, [main_flags[0], "--skip-if-idle", *main_flags[1:]])

    def test_monitoring_and_the_pause_know_an_instance_as_an_archive_unit(self):
        for name in ("usnm-boinc-held-archive@native-feed-4.service",
                     "usnm-boinc-held-archive@queue-feed-13.service"):
            self.assertTrue(feed_collect.ARCHIVE_UNIT.fullmatch(name), name)
        self.assertIn("usnm-boinc-held-archive*.service", feed_collect.ARCHIVE_UNIT_GLOBS)
        self.assertIn("'usnm-boinc-held-archive*.timer'", PAUSE.read_text())

    @unittest.skipUnless(shutil.which("systemd-analyze"), "needs systemd-analyze")
    def test_systemd_analyze_verifies_an_instance(self):
        with tempfile.TemporaryDirectory() as folder:
            units = Path(folder)
            for path in (SERVICE, TIMER):
                shutil.copy(path, units / path.name)
            names = ("usnm-boinc-held-archive@native-feed-4.service",
                     "usnm-boinc-held-archive@native-feed-4.timer")
            for name in names:
                (units / name).symlink_to(units / name.replace("@native-feed-4", "@"))
            done = subprocess.run(
                ["systemd-analyze", "verify", "--man=no", *(str(units / name) for name in names)],
                capture_output=True, text=True, env={**os.environ, "SYSTEMD_LOG_LEVEL": "warning"})
            # The checkout and its scripts aren't here, nor the lease-break unit, and the host's
            # own units are not these files. Anything else is a fault in the files.
            problems = [line for line in done.stderr.splitlines()
                        if line.strip() and "/opt/usnm" not in line and "lease-break" not in line
                        and not line.startswith(("/usr/lib/systemd/", "/lib/systemd/", "/etc/systemd/"))]
            self.assertEqual(problems, [], done.stderr)


class PlanScript(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.etc = self.root / "etc"
        self.var = self.root / "var"
        self.etc.mkdir()
        self.var.mkdir()
        self.fake = self.root / "held-archive.sh"
        self.fake.write_text(FAKE_ARCHIVE)
        self.log = self.root / "log"
        for plan in ("native-feed-4", "native-feed-7", "queue-feed-11"):
            self.plan(plan)
        self.state("").joinpath("state.json").write_text("{}")

    def tearDown(self):
        self.tmp.cleanup()

    def state(self, suffix):
        folder = self.var / f"usnm-priority-controller{suffix}"
        folder.mkdir(exist_ok=True)
        return folder

    def plan(self, plan, with_state=True):
        (self.etc / f"boinc-priority-controller.{plan}.json").write_text("{}")
        folder = self.state(f".{plan}")
        if with_state:
            (folder / "state.json").write_text("{}")

    def run_script(self, plan, *extra, **env):
        return subprocess.run(
            ["bash", str(PLAN_SCRIPT), "--plan", plan, "--config-dir", str(self.etc),
             "--state-parent", str(self.var), "--script", str(self.fake), *extra],
            env={**os.environ, "FAKE_LOG": str(self.log), **env}, capture_output=True, text=True, timeout=60)

    def expected(self, plan, others, flags):
        main = self.var / "usnm-priority-controller"
        checks = []
        for other in others:
            checks += ["--check-state-dir", str(main) + (f".{other}" if other else "")]
        return ["--config", str(self.etc / f"boinc-priority-controller.{plan}.json"),
                "--state-dir", f"{main}.{plan}", *checks, "--check-state-family", str(main), *flags]

    DEFAULTS = ["--skip-if-busy", "--skip-if-idle", "--pages", "2000", "--max-batches", "10", "--gap-mins", "10",
                "--max-pause-mins", "30", "--max-minutes", "55", "--lock-wait-mins", "30"]

    def test_runs_the_archive_with_the_plans_paths_and_every_other_plans_state(self):
        done = self.run_script("native-feed-4", USNM_HELD_ARCHIVE_TICK_LOCK="/run/tick.lock")
        self.assertEqual(done.returncode, 0, done.stderr)
        (run,) = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(run["argv"], self.expected("native-feed-4", ["", "native-feed-7", "queue-feed-11"],
                                                    self.DEFAULTS))
        # The unit's environment reaches the archive.
        self.assertEqual(run["tick_lock"], "/run/tick.lock")

    def test_a_plan_without_a_state_file_is_not_checked_and_the_archives_exit_is_kept(self):
        self.plan("native-feed-9", with_state=False)
        done = self.run_script("queue-feed-11", FAKE_EXIT="7")
        self.assertEqual(done.returncode, 7)
        (run,) = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual(run["argv"], self.expected("queue-feed-11", ["", "native-feed-4", "native-feed-7"],
                                                    self.DEFAULTS))

    def test_a_flags_file_replaces_the_defaults(self):
        (self.etc / "boinc-held-archive.native-feed-7.flags").write_text(
            "# native-feed-7 archives in small batches\n\n--skip-if-idle --pages 200\n--max-batches 5\n--pre-batch-tick")
        done = self.run_script("native-feed-7", "--print-command")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(self.log.exists())
        command = done.stdout.splitlines()
        self.assertEqual(command[:3], ["/usr/bin/env", "bash", str(self.fake)])
        self.assertEqual(command[3:], self.expected(
            "native-feed-7", ["", "native-feed-4", "queue-feed-11"],
            ["--skip-if-idle", "--pages", "200", "--max-batches", "5", "--pre-batch-tick"]))

    def test_a_flags_file_is_not_expanded(self):
        (self.etc / "boinc-held-archive.native-feed-7.flags").write_text("--pages $(id) * `id`\n")
        done = self.run_script("native-feed-7", "--print-command")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.splitlines()[-4:], ["--pages", "$(id)", "*", "`id`"])

    def test_a_flags_file_may_not_set_what_the_plans_name_decides(self):
        flags = self.etc / "boinc-held-archive.native-feed-7.flags"
        for line, flag in (("--config /etc/other.json", "--config"), ("--pages 5 --state-dir=/tmp/x", "--state-dir"),
                           ("--check-state-dir /tmp/y", "--check-state-dir"),
                           ("--check-state-family=/tmp/y", "--check-state-family"), ("--tool /tmp/tool.py", "--tool")):
            with self.subTest(line=line):
                flags.write_text(line + "\n")
                done = self.run_script("native-feed-7")
                self.assertEqual(done.returncode, 1)
                self.assertIn(f"sets {flag},", done.stderr)
                self.assertFalse(self.log.exists())
        flags.unlink()
        flags.symlink_to(self.etc / "boinc-priority-controller.native-feed-7.json")
        done = self.run_script("native-feed-7")
        self.assertEqual(done.returncode, 1)
        self.assertIn("not a regular file", done.stderr)

    def test_refuses_main_an_unknown_plan_and_a_bad_name(self):
        for plan, message in (("main", "usnm-boinc-held-archive.service"),
                              ("native-feed-99", "no configuration"),
                              ("Native", "plan name"), ("../etc", "plan name"), ("", "plan name")):
            with self.subTest(plan=plan):
                done = self.run_script(plan)
                self.assertEqual(done.returncode, 1)
                self.assertIn(message, done.stderr)
                self.assertEqual(json.loads(done.stdout)["event"], "boinc_held_archive_failure")
        (self.etc / "boinc-priority-controller.native-feed-8.json").write_text("{}")
        done = self.run_script("native-feed-8")
        self.assertEqual(done.returncode, 1)
        self.assertIn("no state directory", done.stderr)
        self.assertFalse(self.log.exists())

    def test_refuses_unknown_arguments(self):
        done = self.run_script("native-feed-4", "--pages", "5")
        self.assertEqual(done.returncode, 2)
        self.assertIn("unknown argument", done.stderr)
        self.assertFalse(self.log.exists())


class InstallNamesEachPlansArchiveTimer(unittest.TestCase):
    def test_install_names_the_archive_timer_of_every_plan_but_main(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            tick = root / "opt/usnm/boinc/scripts/onprem/controller/controller-tick.sh"
            tick.parent.mkdir(parents=True)
            tick.write_text("#!/bin/sh\n")
            etc = root / "etc/usnm"
            etc.mkdir(parents=True)
            (etc / "boinc-priority-controller.flags").write_text(MAIN_FLAGS)
            (etc / "boinc-priority-controller.native-feed-4.flags").write_text(NATIVE_FLAGS)
            (etc / "boinc-priority-controller.queue-feed-10.flags").write_text(DRAIN_FLAGS)
            done = subprocess.run(["bash", str(INSTALL), "--root", str(root)], capture_output=True, text=True,
                                  timeout=60)
            self.assertEqual(done.returncode, 0, done.stderr)
            named = [line for line in done.stdout.splitlines() if line.startswith("plan ")]
            self.assertEqual(len(named), 2, done.stdout)
            for line, plan in zip(named, ("native-feed-4", "queue-feed-10")):
                self.assertIn(f"systemctl enable --now usnm-boinc-held-archive@{plan}.timer", line)
            self.assertNotIn("held-archive@main", done.stdout)
            units = root / "etc/systemd/system"
            for source in (SERVICE, TIMER):
                self.assertEqual((units / source.name).read_bytes(), source.read_bytes())
            # Nothing is enabled: no instance exists until the operator enables one.
            self.assertEqual(list(units.glob("usnm-boinc-held-archive@[a-z]*")), [])


MAIN_PLAN_TIMER = "usnm-boinc-priority-controller@main.timer"
FEED_TIMER = "usnm-boinc-priority-controller@native-feed-4.timer"
ARCHIVE_TIMERS = ["usnm-boinc-held-archive-native-feed-9.timer", "usnm-boinc-held-archive.timer",
                  "usnm-boinc-held-archive@native-feed-4.timer"]


class PauseTimers(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "bin").mkdir()
        systemctl = self.root / "bin/systemctl"
        systemctl.write_text(FAKE_SYSTEMCTL)
        systemctl.chmod(0o755)
        self.units = self.root / "units"
        self.units.mkdir()
        self.file = self.root / "controller-timers.txt"
        self.log = self.root / "systemctl.log"
        for timer in (*ARCHIVE_TIMERS, MAIN_PLAN_TIMER, FEED_TIMER):
            self.set(timer, "active")
        # Not this script's to stop, whatever its state.
        self.set("usnm-boinc-feed-health.timer", "active")
        self.set("usnm-boinc-archive-report.timer", "active")

    def tearDown(self):
        self.tmp.cleanup()

    def set(self, unit, state):
        (self.units / unit).write_text(state + "\n")

    def state(self, unit):
        return (self.units / unit).read_text().strip()

    def run_pause(self, action, *extra, **env):
        environment = {**os.environ, "PATH": f"{self.root / 'bin'}{os.pathsep}{os.environ['PATH']}",
                       "FAKE_UNITS": str(self.units), "FAKE_SYSTEMCTL_LOG": str(self.log),
                       "USNM_PAUSE_TIMERS_POLL_SECS": "1", **env}
        return subprocess.run(["bash", str(PAUSE), "--action", action, "--file", str(self.file), *extra],
                              env=environment, capture_output=True, text=True, timeout=120)

    def calls(self, verb):
        return [line.split()[1] for line in self.log.read_text().splitlines() if line.startswith(verb + " ")]

    def test_pause_then_resume_starts_exactly_what_was_running(self):
        # An operator had stopped one plan and one plan's archive before the pause.
        self.set(FEED_TIMER, "inactive")
        self.set("usnm-boinc-held-archive.timer", "inactive")
        running = ["usnm-boinc-held-archive-native-feed-9.timer", "usnm-boinc-held-archive@native-feed-4.timer",
                   MAIN_PLAN_TIMER]
        done = self.run_pause("pause")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), {"event": "boinc_controller_pause", "action": "paused",
                                                   "file": str(self.file), "timers": running})
        self.assertEqual(self.file.read_text().splitlines(), running)
        self.assertEqual(self.calls("stop"), running)
        for timer in (*ARCHIVE_TIMERS, MAIN_PLAN_TIMER, FEED_TIMER):
            self.assertEqual(self.state(timer), "inactive", timer)
        self.assertEqual(self.state("usnm-boinc-feed-health.timer"), "active")
        self.assertEqual(self.state("usnm-boinc-archive-report.timer"), "active")

        shown = self.run_pause("show")
        self.assertEqual(shown.stdout.splitlines(), running)

        done = self.run_pause("resume")
        self.assertEqual(done.returncode, 0, done.stderr)
        # The controller timer first, then the archive timers.
        self.assertEqual(self.calls("start"), [MAIN_PLAN_TIMER, *running[:2]])
        self.assertEqual(json.loads(done.stdout)["timers"], [MAIN_PLAN_TIMER, *running[:2]])
        for timer in running:
            self.assertEqual(self.state(timer), "active", timer)
        self.assertEqual(self.state(FEED_TIMER), "inactive")
        self.assertEqual(self.state("usnm-boinc-held-archive.timer"), "inactive")
        self.assertFalse(self.file.exists())
        self.assertEqual(self.run_pause("show").stdout, "")

    def test_pause_waits_for_an_archive_run_and_then_lists_the_timer_it_started(self):
        # A run has main's timer stopped and starts it again when it ends, two polls from now.
        self.set(MAIN_PLAN_TIMER, "inactive")
        self.set("usnm-boinc-held-archive@native-feed-4.service", "activating")
        (self.units / "usnm-boinc-held-archive@native-feed-4.service.polls").write_text("2")
        (self.units / "usnm-boinc-held-archive@native-feed-4.service.then").write_text(f"{MAIN_PLAN_TIMER} active")
        done = self.run_pause("pause")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.file.read_text().splitlines(), [*ARCHIVE_TIMERS, MAIN_PLAN_TIMER, FEED_TIMER])
        self.assertEqual(self.state(MAIN_PLAN_TIMER), "inactive")
        # The archive timers were stopped before the wait, the controller timers after it.
        log = self.log.read_text().splitlines()
        waits = [i for i, line in enumerate(log) if "activating" in line and "held-archive" in line]
        self.assertGreater(min(waits), log.index(f"stop {ARCHIVE_TIMERS[-1]}"))
        self.assertLess(max(waits), log.index(f"stop {MAIN_PLAN_TIMER}"))

    def test_pause_waits_for_a_hand_run_archive_and_a_running_tick(self):
        # A hand-run archive started as a simple service is active, not activating, while it runs.
        self.set("usnm-held-archive-catchup-feed-9.service", "active")
        (self.units / "usnm-held-archive-catchup-feed-9.service.polls").write_text("2")
        self.set("usnm-boinc-priority-controller@native-feed-4.service", "activating")
        (self.units / "usnm-boinc-priority-controller@native-feed-4.service.polls").write_text("2")
        done = self.run_pause("pause")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.state("usnm-held-archive-catchup-feed-9.service"), "inactive")
        self.assertEqual(self.state("usnm-boinc-priority-controller@native-feed-4.service"), "inactive")

    def test_a_second_pause_is_refused_and_keeps_the_first_list(self):
        self.assertEqual(self.run_pause("pause").returncode, 0)
        before = self.file.read_text()
        stops = len(self.calls("stop"))
        done = self.run_pause("pause")
        self.assertEqual(done.returncode, 1)
        self.assertIn("was not resumed", done.stderr)
        self.assertEqual(self.file.read_text(), before)
        self.assertEqual(len(self.calls("stop")), stops)

    def test_a_run_that_outlasts_the_wait_undoes_the_pause(self):
        self.set("usnm-boinc-held-archive.service", "activating")
        done = self.run_pause("pause", "--wait-mins", "1", USNM_PAUSE_TIMERS_WAIT_SECS="2")
        self.assertEqual(done.returncode, 1)
        self.assertIn("still running after 1 minutes", done.stderr)
        self.assertIn("nothing is left paused", done.stderr)
        for timer in (*ARCHIVE_TIMERS, MAIN_PLAN_TIMER, FEED_TIMER):
            self.assertEqual(self.state(timer), "active", timer)
        self.assertFalse(self.file.exists())

    def test_a_failed_stop_or_listing_undoes_the_pause(self):
        for failing in (f"stop {MAIN_PLAN_TIMER}", "list-units"):
            with self.subTest(failing=failing):
                done = self.run_pause("pause", FAKE_FAIL=failing)
                self.assertEqual(done.returncode, 1)
                self.assertIn("nothing is left paused", done.stderr)
                for timer in (*ARCHIVE_TIMERS, MAIN_PLAN_TIMER, FEED_TIMER):
                    self.assertEqual(self.state(timer), "active", timer)
                self.assertFalse(self.file.exists())

    def test_an_interrupted_pause_is_undone(self):
        # The archive never ends, so the pause is waiting when the signal arrives.
        self.set("usnm-boinc-held-archive.service", "activating")
        environment = {**os.environ, "PATH": f"{self.root / 'bin'}{os.pathsep}{os.environ['PATH']}",
                       "FAKE_UNITS": str(self.units), "FAKE_SYSTEMCTL_LOG": str(self.log),
                       "USNM_PAUSE_TIMERS_POLL_SECS": "1"}
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=signum):
                running = subprocess.Popen(["bash", str(PAUSE), "--action", "pause", "--file", str(self.file)],
                                           env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                deadline = time.monotonic() + 60
                while time.monotonic() < deadline and not (
                        self.file.exists() and len(self.file.read_text().splitlines()) == len(ARCHIVE_TIMERS)):
                    time.sleep(0.1)
                time.sleep(0.5)
                running.send_signal(signum)
                out, err = running.communicate(timeout=60)
                self.assertEqual(running.returncode, 1, err)
                self.assertEqual(out, "")
                self.assertIn("interrupted (nothing is left paused)", err)
                for timer in (*ARCHIVE_TIMERS, MAIN_PLAN_TIMER, FEED_TIMER):
                    self.assertEqual(self.state(timer), "active", timer)
                self.assertFalse(self.file.exists())

    def test_a_pause_or_resume_during_another_fails_and_changes_nothing(self):
        self.assertEqual(self.run_pause("pause").returncode, 0)
        before, calls = self.file.read_text(), self.log.read_text()
        with open(f"{self.file}.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for action in ("pause", "resume"):
                done = self.run_pause(action)
                self.assertEqual(done.returncode, 1, action)
                self.assertIn(f"another pause or resume holds {self.file}.lock", done.stderr)
            self.assertEqual((self.file.read_text(), self.log.read_text()), (before, calls))
            self.assertEqual(self.run_pause("show").stdout, before)
        self.assertEqual(self.run_pause("resume").returncode, 0)

    def test_an_undo_that_cannot_start_a_timer_keeps_the_list(self):
        done = self.run_pause("pause", FAKE_FAIL=f"stop {MAIN_PLAN_TIMER},start {ARCHIVE_TIMERS[1]}")
        self.assertEqual(done.returncode, 1)
        self.assertNotIn("nothing is left paused", done.stderr)
        self.assertIn(f"could not start {ARCHIVE_TIMERS[1]} again", done.stderr)
        self.assertEqual(self.state(ARCHIVE_TIMERS[1]), "inactive")
        self.assertIn(ARCHIVE_TIMERS[1], self.file.read_text().splitlines())
        done = self.run_pause("resume")
        self.assertEqual(done.returncode, 0, done.stderr)
        for timer in (*ARCHIVE_TIMERS, MAIN_PLAN_TIMER, FEED_TIMER):
            self.assertEqual(self.state(timer), "active", timer)
        self.assertFalse(self.file.exists())

    def test_a_failed_start_keeps_the_list_for_another_resume(self):
        self.assertEqual(self.run_pause("pause").returncode, 0)
        before = self.file.read_text()
        done = self.run_pause("resume", FAKE_FAIL=f"start {ARCHIVE_TIMERS[1]}")
        self.assertEqual(done.returncode, 1)
        self.assertIn(ARCHIVE_TIMERS[1], done.stderr)
        self.assertEqual(self.file.read_text(), before)
        # Every other timer was still started.
        self.assertEqual(self.state(ARCHIVE_TIMERS[0]), "active")
        self.assertEqual(self.state(FEED_TIMER), "active")
        done = self.run_pause("resume")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.state(ARCHIVE_TIMERS[1]), "active")
        self.assertFalse(self.file.exists())

    def test_resume_reads_a_list_the_older_runbook_wrote_and_refuses_other_units(self):
        for timer in (*ARCHIVE_TIMERS, MAIN_PLAN_TIMER):
            self.set(timer, "inactive")
        self.file.write_text(f"usnm-boinc-held-archive.timer\n{MAIN_PLAN_TIMER}\n")
        done = self.run_pause("resume")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.calls("start"), [MAIN_PLAN_TIMER, "usnm-boinc-held-archive.timer"])
        self.file.write_text(f"{MAIN_PLAN_TIMER}\nsshd.service\n")
        self.log.unlink()
        done = self.run_pause("resume")
        self.assertEqual(done.returncode, 1)
        self.assertIn("sshd.service is not a controller or archive timer", done.stderr)
        self.assertFalse(self.log.exists())
        self.assertTrue(self.file.exists())

    def test_resume_without_a_pause_and_bad_arguments_fail(self):
        done = self.run_pause("resume")
        self.assertEqual(done.returncode, 1)
        self.assertIn("no pause is on record", done.stderr)
        self.assertEqual(self.run_pause("restart").returncode, 2)
        self.assertEqual(self.run_pause("pause", "--wait-mins", "0").returncode, 1)
        self.assertEqual(self.run_pause("pause", "--now").returncode, 2)
        self.assertFalse(self.log.exists())


if __name__ == "__main__":
    unittest.main()
