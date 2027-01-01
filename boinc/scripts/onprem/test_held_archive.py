"""The held-page archive's run (#835): python3 -m unittest -v boinc/scripts/onprem/test_held_archive.py

held-archive.sh runs against fakes: systemctl (the controller's timer and service), the step
command (the BOINC host's bridge step, over ssh in production) and archive_history.py. Linux
only: it needs flock and sha256sum.
"""

import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / "held-archive.sh"

# The fake archive tool: each --apply dispatch plans the next batch from $FAKE_BATCHES (a count),
# writes its manifest and receipt, and prints the receipt; with none left it prints batch null.
FAKE_TOOL = r'''
import hashlib, json, os, sys
from pathlib import Path
args = sys.argv[1:]
log = Path(os.environ["FAKE_LOG"])
log.open("a").write("tool " + " ".join(args) + "\n")
if os.environ.get("FAKE_TICK_LOCK"):
    import subprocess
    free = subprocess.run(["flock", "-n", os.environ["FAKE_TICK_LOCK"], "true"]).returncode == 0
    log.open("a").write("tick lock " + ("free" if free else "held") + "\n")
if os.environ.get("FAKE_LOCK_PROBE"):
    # What another plan's tick (controller-tick.sh's skip_reason) would see while this step runs.
    import subprocess
    lock = os.environ["USNM_HELD_ARCHIVE_LOCK"]
    free = subprocess.run(["flock", "-n", lock, "true"]).returncode == 0
    log.open("a").write("%s sees: archive lock %s, gap file %s\n" % (
        "dispatch" if "--apply" in args else "dry run", "free" if free else "held",
        "present" if os.path.exists(lock + ".gap") else "absent"))
if os.environ.get("FAKE_NEW_PLAN") and "--apply" in args:
    # A plan that writes its first state.json while the lock is let go after this batch.
    new = Path(os.environ["FAKE_NEW_PLAN"])
    new.mkdir(exist_ok=True)
    (new / "state.json").write_text("{}")
archive = Path(args[args.index("--archive-dir") + 1])
left = Path(os.environ["FAKE_LEFT"])
n = int(left.read_text())
if os.environ.get("FAKE_DISPATCH_FAILS") and "--apply" in args:
    sys.exit(1)
if "--pre-copy" in args or "--finish" in args:
    # --short-pause: both run with the controller ticking.
    mode = "pre-copy" if "--pre-copy" in args else "finish"
    log.open("a").write("%s: timer %s\n" % (mode, Path(os.environ["FAKE_TIMER"]).read_text().strip()))
    if mode == "pre-copy":
        import time
        # "beside N" sleeps only in a pre-copy that follows a dispatch: the one beside a bridge step.
        beside, _, secs = os.environ.get("FAKE_PRE_COPY_SLEEP", "0").rpartition(" ")
        try:
            if not beside or "--apply" in log.read_text():
                if beside:
                    log.open("a").write("beside a bridge step\n")
                time.sleep(float(secs))
        except KeyboardInterrupt:
            time.sleep(float(os.environ.get("FAKE_PRE_COPY_CLEANUP", "0")))  # a second signal would end this
            if os.environ.get("FAKE_PRE_COPY_ENDS"):
                log.open("a").write("pre-copy stopped\n")
            raise
        if os.environ.get("FAKE_PRE_COPY_ENDS"):
            log.open("a").write("pre-copy ended\n")
        if os.environ.get("FAKE_PRE_COPY_STOPS"):
            Path(os.environ["FAKE_TIMER"]).write_text("inactive\n")  # by an operator, meanwhile
        if os.environ.get("FAKE_PRE_COPY_FAILS"):
            sys.exit(1)
        print(json.dumps({"event": "boinc_archive_pre_copy", "copied": 5, "pages": 5 * (n > 0),
                          **json.loads(os.environ.get("FAKE_PRE_COPY_CHECK")
                                       or '{"outstanding_pages": {"unchanged": true, "error": null}}')}))
        sys.exit(0)
    if os.environ.get("FAKE_FINISH_FAILS"):
        sys.exit(1)
    batch = sorted((archive / "batches").iterdir())[-1]
    receipt = {**json.loads((batch / "dispatch-drained.json").read_text()), "complete": True}
    (batch / "receipts/dispatch.json").write_text(json.dumps(receipt))
    print(json.dumps({"event": "boinc_archive_dispatch", "apply": True, **receipt}))
    sys.exit(0)
if "--apply" not in args:
    if os.environ.get("FAKE_DRY_PROBE"):
        # What a plan's tick would see while the dry run reads (--skip-if-idle).
        import subprocess
        lock = os.environ["USNM_HELD_ARCHIVE_LOCK"]
        free = subprocess.run(["flock", "-n", lock, "true"]).returncode == 0
        queued = sorted(os.listdir(lock + ".queued.d")) if os.path.isdir(lock + ".queued.d") else []
        log.open("a").write("dry run: archive lock %s, queued %s, timer %s\n" % (
            "free" if free else "held", ",".join(queued), Path(os.environ["FAKE_TIMER"]).read_text().strip()))
    once = Path(os.environ["FAKE_LEFT"]).with_name("dry-once")
    if os.environ.get("FAKE_DRY_ONCE") and not once.exists():
        # Only the first dry run fails or hangs: the closing one answers.
        once.write_text("")
        if os.environ["FAKE_DRY_ONCE"] == "sleep":
            import time
            time.sleep(30)
        sys.exit(1)
    print(json.dumps({"event": "boinc_archive_dispatch", "apply": False, "journals": 15, "journal_cap": 10000,
                      "resume": json.loads(os.environ.get("FAKE_RESUME", "null")),
                      "outstanding_pages": json.loads(os.environ.get(
                          "FAKE_DRY_CHECK", '{"before": 0, "after": 0, "unchanged": true, "error": null}')),
                      **json.loads(os.environ.get("FAKE_DRY_PAGES", '{"pages": {"eligible": %d}}' % (1000 * n)))}))
    sys.exit(0)
if n == 0:
    print(json.dumps({"event": "boinc_archive_dispatch", "apply": True, "batch": None, "journals": 15}))
    sys.exit(0)
left.write_text(str(n - 1))
existing = sorted(p.name for p in (archive / "batches").iterdir())
name = "%04d" % (int(existing[-1]) + 1 if existing else 1)
batch = archive / "batches" / name
(batch / "receipts").mkdir(parents=True)
manifest = json.dumps({"pages": [{"page": "p%d" % i, "held": i < 3} for i in range(5)]}).encode()
(batch / "manifest.json").write_bytes(manifest)
pages = 5
if os.environ.get("FAKE_SECS_PER_PAGE"):
    # Honours --pages, taking this long per page, like a real batch.
    import time
    pages = int(args[args.index("--pages") + 1])
    time.sleep(pages * float(os.environ["FAKE_SECS_PER_PAGE"]))
receipt = {"step": "dispatch", "batch": name, "complete": True, "pages": pages,
           "manifest_sha256": hashlib.sha256(manifest).hexdigest()}
if "--short-pause" in args:
    receipt.update(complete=False, drained=True)
    (batch / "dispatch-drained.json").write_text(json.dumps(receipt))
else:
    (batch / "receipts/dispatch.json").write_text(json.dumps(receipt))
print(json.dumps({"event": "boinc_archive_dispatch", "apply": True, **receipt}))
'''

# The fake step command: checks the tar and the arguments, answers with a bridge receipt.
FAKE_STEP = r'''
import hashlib, io, json, os, sys, tarfile
args = sys.argv[1:]
open(os.environ["FAKE_LOG"], "a").write("step " + " ".join(args) + "\n")
import time
def sleep(secs):
    if "FAKE_CLOCK" in os.environ and float(secs):
        import subprocess
        subprocess.run(["sleep", secs], check=True)  # the fake one, which moves the run's clock
    else:
        time.sleep(float(secs))
if args[args.index("--step") + 1] == "lock-wait":
    # The wait for the bridge step locks (#2118): no tar, and what a plan's tick would see meanwhile.
    import subprocess
    lock = os.environ["USNM_HELD_ARCHIVE_LOCK"]
    free = subprocess.run(["flock", "-n", lock, "true"]).returncode == 0
    queued = sorted(os.listdir(lock + ".queued.d")) if os.path.isdir(lock + ".queued.d") else []
    open(os.environ["FAKE_LOG"], "a").write("lock-wait: timer %s, archive lock %s, gap file %s, queued %s\n" % (
        open(os.environ["FAKE_TIMER"]).read().strip(), "free" if free else "held",
        "present" if os.path.exists(lock + ".gap") else "absent", ",".join(queued)))
    sleep(os.environ.get("FAKE_LOCK_WAIT_SLEEP", "0"))
    if os.path.exists(lock + ".gap"):
        sleep(os.environ.get("FAKE_LOCK_WAIT_GAP_SLEEP", "0"))
    sys.exit(1 if os.environ.get("FAKE_LOCK_WAIT_FAILS") else 0)
if os.environ.get("FAKE_BRIDGE_PROBE"):
    # What the plans' ticks would see while the bridge step runs (--alongside).
    import subprocess
    def state(path):
        return "free" if subprocess.run(["flock", "-n", path, "true"]).returncode == 0 else "held"
    lock = os.environ["USNM_HELD_ARCHIVE_LOCK"]
    open(os.environ["FAKE_LOG"], "a").write("bridge: timer %s, archive lock %s, tick lock %s, run lock %s, gap file %s\n" % (
        open(os.environ["FAKE_TIMER"]).read().strip(), state(lock), state(os.environ["FAKE_BRIDGE_PROBE"]),
        state(lock + ".run"), "present" if os.path.exists(lock + ".gap") else "absent"))
sleep(os.environ.get("FAKE_BRIDGE_SLEEP", "0"))
if os.environ.get("FAKE_BRIDGE_FAILS"):
    sys.exit(1)
files = {}
with tarfile.open(fileobj=io.BytesIO(sys.stdin.buffer.read()), mode="r:") as tar:
    for m in tar:
        if m.isreg():
            files[m.name] = tar.extractfile(m).read()
assert sorted(files) == ["manifest.json", "receipts/dispatch.json"], sorted(files)
batch = args[args.index("--var") + 1].split("=", 1)[1]
print(json.dumps({"event": "boinc_archive_bridge", "apply": True, "batch": batch, "complete": True,
                  "manifest_sha256": hashlib.sha256(files["manifest.json"]).hexdigest()}))
'''

FAKE_SYSTEMCTL = r'''#!/bin/sh
echo "systemctl $*" >> "$FAKE_LOG"
case "$1" in
  is-active)
    case "$2" in
      # The shared unit from before #1690, when a test sets it apart.
      usnm-boinc-priority-controller.timer) cat "${FAKE_LEGACY_TIMER:-$FAKE_TIMER}" ;;
      *.timer)
        # With FAKE_JOB_SLOW systemd takes that long to answer while a started tick's job is there.
        if [ -n "$FAKE_JOB_SLOW" ] && [ "$(cat "$FAKE_LOG.job" 2> /dev/null || echo 0)" -gt 0 ]; then
          sleep "$FAKE_JOB_SLOW"
        fi
        cat "$FAKE_TIMER" ;;
      # A tick that is running on the first look and then ends in the state the test names: the
      # gap's, so with the gap file there and the timer started (a pause writes the file too, with
      # the timer stopped, while it waits for the plan's own tick).
      *.service)
        if [ -n "$FAKE_OWN_TICK" ] && [ "$(cat "$FAKE_TIMER")" = inactive ] &&
          { [ -z "$FAKE_OWN_TICK_AFTER_APPLY" ] || grep -q -- '--apply' "$FAKE_LOG"; } &&
          [ "$(cat "$FAKE_OWN_TICK_N" 2> /dev/null || echo 0)" -lt "$FAKE_OWN_TICK" ]; then
          # (With FAKE_OWN_TICK_AFTER_APPLY only after a batch: the tick a gap started, outlasting it.)
          # The plan's own tick, still running after its timer was stopped for a pause: what
          # another plan's tick would see meanwhile.
          n=$(cat "$FAKE_OWN_TICK_N" 2> /dev/null || echo 0); echo $((n + 1)) > "$FAKE_OWN_TICK_N"
          if flock -n "$USNM_HELD_ARCHIVE_LOCK" true; then a=free; else a=held; fi
          if [ -e "$USNM_HELD_ARCHIVE_LOCK.gap" ]; then g=present; else g=absent; fi
          echo "own tick running: archive lock $a, gap file $g" >> "$FAKE_LOG"
          if [ -n "$FAKE_SHARED_TICK" ] && [ "$n" -eq 0 ]; then
            # Another plan's side-by-side tick starts in the wait, holding the tick lock shared,
            # and outlasts this plan's tick.
            (flock -s -n "$FAKE_SHARED_TICK" sh -c \
              'echo "other tick holds the tick lock shared" >> "$FAKE_LOG"; sleep 8; echo "other tick ends" >> "$FAKE_LOG"' \
              || echo "other tick could not take the tick lock" >> "$FAKE_LOG") > /dev/null 2>&1 &
            for _ in $(seq 50); do grep -q '^other tick' "$FAKE_LOG" && break; sleep 0.1; done
          fi
          echo active
        elif [ -n "$FAKE_GAP_TICK" ] && [ -e "$USNM_HELD_ARCHIVE_LOCK.gap" ] && [ "$(cat "$FAKE_TIMER")" = active ]; then
          n=$(cat "$FAKE_GAP_TICK_N" 2> /dev/null || echo 0); echo $((n + 1)) > "$FAKE_GAP_TICK_N"
          if [ "$n" -eq 0 ]; then echo activating; else [ -z "$FAKE_GAP_TICK_SLEEP" ] || sleep "$FAKE_GAP_TICK_SLEEP"; echo "$FAKE_GAP_TICK"; fi
        else echo inactive; fi ;;
      *) echo inactive ;;
    esac ;;
  stop) echo inactive > "$FAKE_TIMER" ;;
  show)
    # The queued or running tick of a `start --no-block`: its job is there for FAKE_JOB_LOOKS looks.
    n=$(cat "$FAKE_LOG.job" 2> /dev/null || echo 0)
    if [ "$n" -gt 0 ]; then
      echo $((n - 1)) > "$FAKE_LOG.job"
      # An operator stops the timer while the tick runs.
      [ "$n" != "$FAKE_JOB_STOP" ] || echo inactive > "$FAKE_TIMER"
      [ "$n" -gt 1 ] || echo "started tick ended" >> "$FAKE_LOG"
      # With FAKE_JOB_CHANGES every look finds another tick's job, as when they run back to back.
      if [ -n "$FAKE_JOB_CHANGES" ]; then echo $((77 + n)); else echo 77; fi
    else echo; fi ;;
  start)
    [ -z "$FAKE_START_FAILS" ] || exit 1
    if [ -n "$FAKE_JOB_LOOKS" ] && [ "$2" = --no-block ]; then echo "$FAKE_JOB_LOOKS" > "$FAKE_LOG.job"; fi
    # The tick before a batch (--pre-batch-tick) starts the plan's service and waits for it.
    case "$2" in *.service)
      [ -z "$FAKE_TICK_STOP" ] || echo inactive > "$FAKE_TIMER"  # by an operator, while the tick runs
      if [ -n "$FAKE_TICK_SLEEP" ]; then
        trap 'kill $p 2> /dev/null; exit 143' TERM
        "${FAKE_TICK_SLEEP_CMD:-sleep}" "$FAKE_TICK_SLEEP" & p=$!
        wait $p
        trap - TERM
      fi
      [ -z "$FAKE_TICK_FAILS" ] || exit 1 ;; esac
    if [ -n "$FAKE_PROBE" ]; then
      [ ! -e "$USNM_HELD_ARCHIVE_LOCK.gap" ] || echo "gap file present" >> "$FAKE_LOG"
      if flock -n "$USNM_HELD_ARCHIVE_LOCK" true; then echo "archive lock free" >> "$FAKE_LOG"; else echo "archive lock held" >> "$FAKE_LOG"; fi
      if flock -n "$USNM_HELD_ARCHIVE_LOCK.run" true; then echo "run lock free" >> "$FAKE_LOG"; else echo "run lock held" >> "$FAKE_LOG"; fi
      if [ -n "$FAKE_TICK_LOCK" ]; then
        if flock -n "$FAKE_TICK_LOCK" true; then echo "tick lock free" >> "$FAKE_LOG"; else echo "tick lock held" >> "$FAKE_LOG"; fi
      fi
    fi
    case "$2" in *.timer) echo active > "$FAKE_TIMER" ;; esac ;;
esac
'''


@unittest.skipUnless(shutil.which("flock") and shutil.which("sha256sum"), "needs flock and sha256sum (Linux)")
class HeldArchive(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # Registered first so it runs last: the cleanups that stop a run or a holder come before it.
        self.addCleanup(self.tmp.cleanup)
        root = self.root = Path(self.tmp.name)
        (root / "bin").mkdir()
        (root / "bin/systemctl").write_text(FAKE_SYSTEMCTL)
        (root / "bin/systemctl").chmod(0o755)
        (root / "tool.py").write_text(FAKE_TOOL)
        (root / "step.py").write_text(FAKE_STEP)
        (root / "archive/batches").mkdir(parents=True)
        (root / "state").mkdir()
        (root / "state/state.json").write_text(json.dumps({"claims": {"a": 1}, "archived_held": {"b": 1, "c": 2}}))
        (root / "config.json").write_text(json.dumps(
            {"env": "prod", "step_command": ["python3", str(root / "step.py"), "--"]}))
        (root / "config.flags").write_text("--ssh-reads\n--local-lock\n")
        (root / "timer").write_text("active\n")
        (root / "left").write_text("2")

    def run_archive(self, *extra, **env):
        root = self.root
        environment = {**os.environ, "PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}",
                       "FAKE_LOG": str(root / "log"), "FAKE_TIMER": str(root / "timer"),
                       "FAKE_LEFT": str(root / "left"), "USNM_HELD_ARCHIVE_LOCK": str(root / "lock"),
                       # As the shipped units set it; --alongside is refused without it.
                       **({"USNM_HELD_ARCHIVE_TICK_LOCK": str(root / "tick")} if "--alongside" in extra else {}),
                       **env}
        return subprocess.run(
            ["bash", str(SCRIPT), "--config", str(root / "config.json"), "--state-dir", str(root / "state"),
             "--archive-dir", str(root / "archive"), "--tool", str(root / "tool.py"), "--wait-mins", "1", *extra],
            env=environment, capture_output=True, text=True, timeout=300)  # only for a run that hangs

    def controlled_clock(self, start):
        """Settings for a run whose SECONDS starts at `start` and moves only by what the run and the
        fakes sleep. They don't really sleep, and however long a step takes, it takes no time."""
        clock = self.root / "clock"
        clock.write_text(f"{start}\n")
        (self.root / "bin/sleep").write_text(
            # One at a time: the run sleeps beside a tick that sleeps, and both must count.
            f'#!/bin/sh\nexec 9> "{clock}.lock"\nflock 9\nread -r now < "{clock}"\necho $((now + $1)) > "{clock}.$$"\n'
            f'mv "{clock}.$$" "{clock}"\n')
        (self.root / "bin/sleep").chmod(0o755)
        # Unset, SECONDS becomes a plain variable. The trap reads the clock before every command, in
        # functions and subshells too, so a fake that sleeps in a $(...) moves the run's clock.
        (self.root / "clock.sh").write_text(
            f"unset SECONDS\nSECONDS={start} CLOCK_READ={start}\nset -o functrace\n"
            # A SECONDS that the script has set itself since the last look is the clock's new time.
            f"trap '[ \"$SECONDS\" = \"$CLOCK_READ\" ] || echo \"$SECONDS\" > \"{clock}\"; "
            f"read -r SECONDS < \"{clock}\"; CLOCK_READ=$SECONDS' DEBUG\n")
        return {"BASH_ENV": str(self.root / "clock.sh"), "FAKE_CLOCK": str(clock)}

    def move_clock(self, now):
        """Sets a controlled clock, whole for a run that reads it meanwhile."""
        (self.root / "clock.new").write_text(f"{now}\n")
        (self.root / "clock.new").replace(self.root / "clock")

    def log(self):
        return (self.root / "log").read_text().splitlines()

    def after_the_bridge(self):
        """What the run asked systemd once its only bridge step had started."""
        log = self.log()
        bridge = next(n for n, line in enumerate(log) if line.startswith("step "))
        return [line for line in log[bridge:] if line.startswith("systemctl ")]

    def summary(self, done):
        return json.loads([line for line in done.stdout.splitlines() if '"boinc_held_archive"' in line][-1])

    def test_the_controlled_clock_counts_sleeps_that_overlap(self):
        self.controlled_clock(0)
        sleeps = [subprocess.Popen([str(self.root / "bin/sleep"), "1"]) for _ in range(100)]
        self.assertEqual([sleep.wait() for sleep in sleeps], [0] * 100)
        self.assertEqual((self.root / "clock").read_text(), "100\n")

    def test_pauses_dispatches_and_bridges_each_batch_then_resumes(self):
        done = self.run_archive()
        self.assertEqual(done.returncode, 0, done.stderr)
        log = self.log()
        self.assertIn("systemctl stop usnm-boinc-priority-controller@main.timer", log)
        stop = log.index("systemctl stop usnm-boinc-priority-controller@main.timer")
        first_apply = next(i for i, line in enumerate(log) if line.startswith("tool dispatch") and "--apply" in line)
        self.assertLess(stop, first_apply)
        self.assertEqual(log[-2:], ["systemctl start usnm-boinc-priority-controller@main.timer",
                                    "systemctl start --no-block usnm-boinc-priority-controller@main.service"])
        steps = [line for line in log if line.startswith("step ")]
        self.assertEqual(steps, [f"step -- --env prod --target archive --step bridge --var ARCHIVE_BATCH={n} "
                                 "--wait-mins 1" for n in ("0001", "0002")])
        for n in ("0001", "0002"):
            receipt = json.loads((self.root / f"archive/batches/{n}/receipts/bridge.json").read_text())
            self.assertEqual((receipt["batch"], receipt["complete"]), (n, True))
        summary = self.summary(done)
        self.assertEqual((summary["batches"], summary["pages"], summary["held"]), (["0001", "0002"], 10, 6))
        self.assertEqual(summary["state"], {"claims": 1, "selected": 0, "held_since": 0, "archived_held": 2})
        self.assertEqual((self.root / "timer").read_text().strip(), "active")

    def test_nothing_to_archive_still_resumes(self):
        (self.root / "left").write_text("0")
        done = self.run_archive()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.summary(done)["batches"], [])
        self.assertEqual((self.root / "timer").read_text().strip(), "active")

    def test_an_operator_pause_is_left_alone(self):
        (self.root / "timer").write_text("inactive\n")
        done = self.run_archive()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("an operator has paused the controller", done.stdout)
        self.assertFalse(any(line.startswith(("tool", "step", "systemctl stop", "systemctl start"))
                             for line in self.log()))
        self.assertEqual((self.root / "timer").read_text().strip(), "inactive")

    def test_the_main_plans_unit_is_the_default(self):
        done = self.run_archive()
        self.assertEqual(done.returncode, 0, done.stderr)
        tool = [line for line in self.log() if line.startswith("tool dispatch")]
        self.assertTrue(tool and all("--controller-unit usnm-boinc-priority-controller@main" in line
                                     for line in tool))

    def test_a_controller_still_on_the_shared_unit_fails_instead_of_skipping(self):
        # #1690: before the host moves to the per-plan units, the main plan's timer isn't there
        # but the shared one ticks. That isn't an operator's pause: skipping would let the
        # journals reach the cap unnoticed.
        (self.root / "timer").write_text("inactive\n")
        (self.root / "legacy").write_text("active\n")
        done = self.run_archive(FAKE_LEGACY_TIMER=str(self.root / "legacy"))
        self.assertEqual(done.returncode, 1)
        self.assertIn("migrate to the per-plan units", done.stdout)
        self.assertFalse(any(line.startswith(("tool", "step", "systemctl stop", "systemctl start"))
                             for line in self.log()))
        # Named on purpose, the shared unit is still archived around.
        done = self.run_archive(FAKE_LEGACY_TIMER=str(self.root / "legacy"),
                                USNM_CONTROLLER_UNIT="usnm-boinc-priority-controller")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("systemctl stop usnm-boinc-priority-controller.timer", self.log())

    def test_a_failed_bridge_fails_the_run_resumes_and_is_retried_first_next_time(self):
        done = self.run_archive(FAKE_BRIDGE_FAILS="1")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("boinc_held_archive_failure", done.stdout)
        self.assertEqual((self.root / "timer").read_text().strip(), "active")
        self.assertFalse((self.root / "archive/batches/0001/receipts/bridge.json").exists())
        (self.root / "log").write_text("")
        done = self.run_archive()
        self.assertEqual(done.returncode, 0, done.stderr)
        steps = [line.split("ARCHIVE_BATCH=")[1].split()[0] for line in self.log() if line.startswith("step ")]
        self.assertEqual(steps, ["0001", "0002"])
        self.assertEqual(self.summary(done)["batches"], ["0002"])

    def test_a_failed_dispatch_fails_the_run_and_resumes(self):
        done = self.run_archive(FAKE_DISPATCH_FAILS="1")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("the dispatch step failed", done.stderr)
        self.assertEqual((self.root / "timer").read_text().strip(), "active")

    TIMER = "usnm-boinc-priority-controller@main.timer"
    TIMER_STATE = f"systemctl is-active {TIMER}"
    JOB = "systemctl show -p Job --value usnm-boinc-priority-controller@main.service"
    BESIDE = "bridge: timer active, archive lock free, tick lock free, run lock held, gap file present"

    def order(self):
        """The run's pauses, dispatches and bridge steps, in order."""
        names = {f"systemctl stop {self.TIMER}": "pause", f"systemctl start {self.TIMER}": "resume"}
        return [names[line] if line in names else "dispatch" if line.startswith("tool dispatch") else "bridge"
                for line in self.log() if line in names or line.startswith("step ")
                or (line.startswith("tool dispatch") and "--apply" in line)]

    def test_alongside_pauses_for_the_dispatch_only(self):
        tick = str(self.root / "tick")
        # The options of the shipped unit, which --alongside is added to.
        done = self.run_archive("--alongside", "--gap-mins", "10", "--max-pause-mins", "30", "--max-batches", "2",
                                "--tick-lock", tick, FAKE_BRIDGE_PROBE=tick, FAKE_LOCK_PROBE="1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.order(), ["pause", "dispatch", "resume", "bridge"] * 2)
        log = self.log()
        self.assertEqual([line for line in log if line.startswith("bridge: ")], [self.BESIDE] * 2)
        self.assertEqual([line for line in log if line.startswith("dispatch sees")],
                         ["dispatch sees: archive lock held, gap file absent"] * 2)
        self.assertEqual([line for line in log if line.startswith("step ")],
                         [f"step -- --env prod --target archive --step bridge --var ARCHIVE_BATCH={n} "
                          "--var ARCHIVE_SLICE_SECS=90 --wait-mins 1" for n in ("0001", "0002")])
        self.assertEqual(self.summary(done)["batches"], ["0001", "0002"])
        self.assertFalse((self.root / "lock.gap").exists())
        self.assertEqual((self.root / "timer").read_text().strip(), "active")

    def short_order(self):
        """order(), with the pre-copies and the finishes of --short-pause."""
        names = {f"systemctl stop {self.TIMER}": "pause", f"systemctl start {self.TIMER}": "resume"}
        found = []
        for line in self.log():
            if line in names:
                found.append(names[line])
            elif line.startswith("step "):
                found.append("bridge")
            elif line.startswith("tool dispatch"):
                found += [mode for mode in ("pre-copy", "finish", "apply") if f"--{mode}" in line.split()]
        return found

    def test_short_pause_copies_before_the_pause_and_finishes_after_it(self):
        done = self.run_archive("--alongside", "--short-pause", "--max-batches", "2", "--pages", "7")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.short_order(), ["pre-copy", "pause", "apply", "resume", "finish", "bridge"] * 2)
        log = self.log()
        self.assertEqual([line for line in log if line.startswith(("pre-copy: ", "finish: "))],
                         ["pre-copy: timer active", "finish: timer active"] * 2)
        for line in log:
            if "--pre-copy" in line or "--apply" in line:
                # The pre-copy plans what the dispatch will.
                self.assertIn("--include-held --min-age-hours 1 --pages 7", line)
            self.assertEqual("--short-pause" in line, "--apply" in line, line)
        summary = self.summary(done)
        self.assertEqual((summary["batches"], summary["pages"]), (["0001", "0002"], 10))

    def test_the_gold_wait_reaches_every_dispatch_call_and_is_off_by_default(self):
        for extra, wanted in (((), "--include-held --min-age-hours 1"),
                              (("--gold-wait-hours", "00"), "--include-held --min-age-hours 1"),
                              (("--gold-wait-hours", "72"),
                               "--include-held --gold-wait-hours 72 --gold-wait-pages 20000 "
                               "--gold-wait-journals-under 0 --min-age-hours 1"),
                              (("--gold-wait-hours", "72", "--gold-wait-pages", "50",
                                "--gold-wait-journals-under", "270000"),
                               "--include-held --gold-wait-hours 72 --gold-wait-pages 50 "
                               "--gold-wait-journals-under 270000 --min-age-hours 1")):
            with self.subTest(extra=extra):
                (self.root / "left").write_text("5")
                (self.root / "log").write_text("")
                done = self.run_archive("--skip-if-idle", "--max-batches", "1", *extra)
                self.assertEqual(done.returncode, 0, done.stderr)
                calls = [line for line in self.log() if line.startswith("tool dispatch") and "--finish" not in line]
                self.assertTrue([line for line in calls if "--apply" in line])
                self.assertTrue([line for line in calls if "--apply" not in line])
                for line in calls:
                    self.assertIn(wanted, line)
        for bad in (("--gold-wait-hours", "soon"), ("--gold-wait-journals-under", "-1")):
            self.assertNotEqual(self.run_archive(*bad).returncode, 0)

    def test_a_run_with_only_pages_that_wait_for_gold_pauses_nothing(self):
        args = ("--alongside", "--short-pause", "--max-batches", "2")
        gold = (*args, "--gold-wait-hours", "72")
        waiting = json.dumps({"pages": {"eligible": 0, "skipped": {"held_for_a_gold_report": 9}}})
        (self.root / "left").write_text("0")
        done = self.run_archive(*gold, FAKE_DRY_PAGES=waiting)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.short_order(), ["pre-copy"])
        summary = self.summary(done)
        self.assertEqual((summary["batches"], summary["eligible_left"], summary["held_for_a_gold_report"]), ([], 0, 9))
        # Without the wait, after a pre-copy that failed, and when its plan did not find the journals
        # and the state in agreement (or doesn't say), the dispatch looks for itself.
        checks = ({"outstanding_pages": {"unchanged": False, "error": "claim is not in the ledger"}},
                  {"outstanding_pages": {"unchanged": False, "error": None}},
                  {"outstanding_pages": {"unchanged": True, "error": "claim is not in the ledger"}},
                  {"outstanding_pages": {"unchanged": True}}, {"outstanding_pages": None})
        for extra, env in ((args, {}), (gold, {"FAKE_PRE_COPY_FAILS": "1"}),
                           *((gold, {"FAKE_PRE_COPY_CHECK": json.dumps(check)}) for check in checks)):
            (self.root / "log").write_text("")
            done = self.run_archive(*extra, **env)
            self.assertEqual(done.returncode, 0, done.stderr)
            self.assertEqual(self.short_order(), ["pre-copy", "pause", "apply", "resume"])
        # The same after a batch.
        (self.root / "left").write_text("1")
        (self.root / "log").write_text("")
        done = self.run_archive(*gold)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.short_order(), ["pre-copy", "pause", "apply", "resume", "finish", "bridge", "pre-copy"])

    def test_include_failed_reaches_every_dispatch_call_and_is_off_by_default(self):
        args = ("--skip-if-idle", "--max-batches", "1", "--pages", "7")
        for extra, wanted in (((), None), (("--include-failed",), "168"),
                              (("--include-failed", "--failed-min-age-hours", "48"), "48")):
            with self.subTest(extra=extra):
                (self.root / "left").write_text("5")
                (self.root / "log").write_text("")
                done = self.run_archive(*args, *extra)
                self.assertEqual(done.returncode, 0, done.stderr)
                calls = [line for line in self.log() if line.startswith("tool dispatch") and "--finish" not in line]
                self.assertTrue([line for line in calls if "--apply" in line])
                self.assertTrue([line for line in calls if "--apply" not in line])
                for line in calls:
                    self.assertIn("--include-held --min-age-hours 1 --pages 7", line)
                    if wanted is None:
                        self.assertNotIn("failed", line)
                    else:
                        self.assertIn(f"--include-failed --failed-min-age-hours {wanted}", line)

    def test_include_penn_state_reaches_every_dispatch_call_and_is_off_by_default(self):
        for extra in ((), ("--include-penn-state",)):
            with self.subTest(extra=extra):
                (self.root / "left").write_text("5")
                (self.root / "log").write_text("")
                done = self.run_archive("--skip-if-idle", "--max-batches", "1", "--pages", "7", *extra)
                self.assertEqual(done.returncode, 0, done.stderr)
                calls = [line for line in self.log() if line.startswith("tool dispatch") and "--finish" not in line]
                self.assertTrue([line for line in calls if "--apply" in line])
                self.assertTrue([line for line in calls if "--apply" not in line])
                for line in calls:
                    self.assertEqual("--include-held --include-penn-state " in line, bool(extra), line)

    def test_include_failed_is_refused_beside_a_running_controller_or_with_a_bad_age(self):
        (self.root / "log").write_text("")
        for extra, message in ((("--include-failed", "--alongside"), "does not go with --alongside"),
                               (("--include-failed", "--failed-min-age-hours", "week"), "are numbers"),
                               (("--include-failed", "--failed-min-age-hours", "-1"), "are numbers")):
            with self.subTest(extra=extra):
                done = self.run_archive(*extra)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(message, done.stderr)
                self.assertEqual(self.log(), [])

    def test_alongside_leaves_an_unfinished_batch_of_failed_pages_to_a_paused_run(self):
        batch = self.root / "archive/batches/0001"
        (batch / "receipts").mkdir(parents=True)
        (batch / "manifest.json").write_text(json.dumps({"pages": [{"page": "a"}, {"page": "b", "failed": True}]}))
        for dispatched in (False, True):
            with self.subTest(dispatched=dispatched):
                if dispatched:
                    (batch / "receipts/dispatch.json").write_text("{}")
                (self.root / "log").write_text("")
                done = self.run_archive("--alongside")
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("batch 0001 has failed pages and is not finished", done.stderr)
                self.assertEqual(self.order(), [])
        (batch / "receipts/bridge.json").write_text("{}")
        done = self.run_archive("--alongside", "--max-batches", "1")
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_no_tick_runs_before_an_unfinished_batch_of_failed_pages(self):
        batch = self.root / "archive/batches/0001"
        batch.mkdir(parents=True)
        for failed in (True, False):
            with self.subTest(failed=failed):
                shutil.rmtree(batch / "receipts", ignore_errors=True)
                (batch / "manifest.json").write_text(json.dumps({"pages": [{"page": "a", "failed": failed}]}))
                (self.root / "log").write_text("")
                self.run_archive("--max-batches", "1", "--pre-batch-tick")
                log = self.log()
                self.assertTrue([line for line in log if line.startswith("tool ") and "--apply" in line], log)
                self.assertEqual(self.TICK in log, not failed, log)

    def test_the_budget_does_not_skip_an_unfinished_batch_of_failed_pages(self):
        batch = self.root / "archive/batches/0001"
        batch.mkdir(parents=True)
        for failed in (True, False):
            with self.subTest(failed=failed):
                shutil.rmtree(batch / "receipts", ignore_errors=True)
                (batch / "manifest.json").write_text(json.dumps({"pages": [{"page": "a", "failed": failed}]}))
                (self.root / "log").write_text("")
                done = self.run_archive("--max-batches", "1", "--max-minutes", "1", "--batch-mins", "10")
                self.assertEqual(done.returncode, 0, done.stderr)
                applied = [line for line in self.log() if line.startswith("tool ") and "--apply" in line]
                self.assertEqual(len(applied), int(failed), self.log())
                self.assertEqual(any("--step bridge" in line for line in self.log()), failed)

    def test_short_pause_goes_on_without_a_pre_copy_that_fails(self):
        done = self.run_archive("--alongside", "--short-pause", "--max-batches", "1", FAKE_PRE_COPY_FAILS="1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("warning: the pre-copy failed (status 1", done.stderr)
        self.assertEqual(self.short_order(), ["pre-copy", "pause", "apply", "resume", "finish", "bridge"])
        self.assertEqual(self.summary(done)["batches"], ["0001"])

    def test_short_pause_a_pre_copy_leaves_the_batch_its_time(self):
        # Five minutes in all, two of them a batch's: the pre-copy may take the three left, less the
        # 75 s kept for stopping it. The fake timeout says what it was given and answers as when that has run out.
        timeout = self.root / "bin/timeout"
        timeout.write_text('#!/bin/sh\necho "timeout $1 $2 $3" >> "$FAKE_LOG"\nexit 124\n')
        timeout.chmod(0o755)
        done = self.run_archive("--alongside", "--short-pause", "--max-minutes", "5", "--batch-mins", "2",
                                "--wait-mins", "60", "--max-batches", "1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("warning: the pre-copy failed (status 124", done.stderr)
        [limit] = [int(line.split()[-1]) for line in self.log() if line.startswith("timeout -k 60 ")]
        self.assertTrue(85 <= limit <= 105, limit)
        self.assertEqual(self.short_order(), ["pause", "apply", "resume", "finish", "bridge"])

    def test_short_pause_no_pre_copy_without_time_to_stop_it(self):
        # One minute is left beside the batch's four, less than stopping a pre-copy may take.
        done = self.run_archive("--alongside", "--short-pause", "--max-minutes", "5", "--batch-mins", "4",
                                "--wait-mins", "60", "--max-batches", "1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.short_order(), ["pause", "apply", "resume", "finish", "bridge"])

    def test_short_pause_an_operators_stop_in_the_pre_copy_ends_the_run(self):
        done = self.run_archive("--alongside", "--short-pause", FAKE_PRE_COPY_STOPS="1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.short_order(), ["pre-copy"])
        self.assertTrue(self.summary(done)["operator_paused"])
        self.assertEqual((self.root / "timer").read_text().strip(), "inactive")

    def test_short_pause_a_failed_finish_is_done_first_by_the_next_run(self):
        done = self.run_archive("--alongside", "--short-pause", FAKE_FINISH_FAILS="1")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("batch 0001's closing checks failed", done.stderr)
        # Nothing is bridged without a receipt, and the controller runs.
        self.assertEqual(self.short_order(), ["pre-copy", "pause", "apply", "resume", "finish"])
        self.assertEqual((self.root / "timer").read_text().strip(), "active")
        for flags in ((), ("--short-pause",)):
            # Still failing, whether or not the flag is still set: nothing is paused.
            (self.root / "log").write_text("")
            done = self.run_archive("--alongside", *flags, FAKE_FINISH_FAILS="1")
            self.assertNotEqual(done.returncode, 0)
            self.assertEqual(self.short_order(), ["finish"])
        (self.root / "log").write_text("")
        done = self.run_archive("--alongside", "--short-pause", "--max-batches", "1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.short_order(),
                         ["finish", "bridge", "pre-copy", "pause", "apply", "resume", "finish", "bridge"])
        self.assertEqual(self.summary(done)["batches"], ["0002"])

    def test_short_pause_does_not_copy_ahead_of_a_batch_to_resume(self):
        batch = self.root / "archive/batches/0001"
        (batch / "receipts").mkdir(parents=True)
        (batch / "manifest.json").write_text("{}")
        done = self.run_archive("--alongside", "--short-pause", "--max-batches", "1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.short_order(), ["pause", "apply", "resume", "finish", "bridge"])

    def test_short_pause_a_stop_reaches_the_pre_copy(self):
        done = self.stop_during("pre-copy: ", FAKE_PRE_COPY_SLEEP="30")
        self.assertEqual(done, 143)
        self.assertEqual(self.short_order(), ["pre-copy"])
        self.assertEqual((self.root / "timer").read_text().strip(), "active")

    def stop_during(self, said, *extra, **env):
        root = self.root
        run = subprocess.Popen(
            ["bash", str(SCRIPT), "--config", str(root / "config.json"), "--state-dir", str(root / "state"),
             "--archive-dir", str(root / "archive"), "--tool", str(root / "tool.py"), "--wait-mins", "1",
             "--alongside", "--short-pause", *extra],
            env={**os.environ, "PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}", "FAKE_LOG": str(root / "log"),
                 "FAKE_TIMER": str(root / "timer"), "FAKE_LEFT": str(root / "left"),
                 "USNM_HELD_ARCHIVE_LOCK": str(root / "lock"), "USNM_HELD_ARCHIVE_TICK_LOCK": str(root / "tick"), **env},
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(run.kill)
        until = time.time() + 20
        while time.time() < until and not ((root / "log").exists() and any(l.startswith(said) for l in self.log())):
            time.sleep(0.1)
        run.send_signal(signal.SIGTERM)
        return run.wait(timeout=15)

    def test_copy_beside_bridge_copies_the_next_batch_while_the_bridge_step_runs(self):
        done = self.run_archive("--alongside", "--short-pause", "--copy-beside-bridge", "--max-batches", "2",
                                "--pages", "7", FAKE_BRIDGE_SLEEP="2")
        self.assertEqual(done.returncode, 0, done.stderr)
        order = self.short_order()
        # Beside each bridge step, in either order as they start together, and again before the pause.
        beside = ["bridge", "pre-copy"]
        self.assertEqual(order[:5] + sorted(order[5:7]) + order[7:12] + sorted(order[12:]),
                         (["pre-copy", "pause", "apply", "resume", "finish"] + beside) * 2)
        self.assertEqual([line for line in self.log() if line.startswith("pre-copy: ")], ["pre-copy: timer active"] * 4)
        self.assertEqual(self.summary(done)["batches"], ["0001", "0002"])

    def test_copy_beside_bridge_is_waited_for_before_the_next_pre_copy(self):
        done = self.run_archive("--alongside", "--short-pause", "--copy-beside-bridge", "--max-batches", "2",
                                FAKE_PRE_COPY_SLEEP="1", FAKE_PRE_COPY_ENDS="1")
        self.assertEqual(done.returncode, 0, done.stderr)
        copies = [line for line in self.log() if line.startswith("pre-copy")]
        self.assertEqual(copies, ["pre-copy: timer active", "pre-copy ended"] * 4)

    def test_copy_beside_bridge_asks_for_the_next_batchs_size(self):
        done = self.run_archive("--alongside", "--short-pause", "--copy-beside-bridge", "--max-batches", "1",
                                "--pages", "400", "--max-pause-mins", "20")
        self.assertEqual(done.returncode, 0, done.stderr)
        asked = [line.split("--pages ")[1].split()[0] for line in self.log() if "--pre-copy" in line]
        [size] = [json.loads(line) for line in done.stdout.splitlines() if "boinc_held_archive_batch_size" in line]
        self.assertEqual(asked, ["100", str(size["next_pages"])])
        self.assertNotEqual(size["next_pages"], 100)

    def test_copy_beside_bridge_that_fails_is_a_warning(self):
        done = self.run_archive("--alongside", "--short-pause", "--copy-beside-bridge", "--max-batches", "1",
                                FAKE_PRE_COPY_FAILS="1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stderr.count("warning: the pre-copy failed (status 1"), 2)
        self.assertEqual(self.summary(done)["batches"], ["0001"])

    def test_copy_beside_bridge_ends_with_a_bridge_step_that_fails(self):
        started = time.monotonic()
        done = self.run_archive("--alongside", "--short-pause", "--copy-beside-bridge", FAKE_BRIDGE_FAILS="1",
                                FAKE_BRIDGE_SLEEP="2", FAKE_PRE_COPY_SLEEP="beside 60", FAKE_PRE_COPY_ENDS="1")
        self.assertNotEqual(done.returncode, 0)
        self.assertLess(time.monotonic() - started, 40)
        self.assertIn("batch 0001's bridge step failed", done.stderr)
        # The one before the pause ended by itself, the one beside the bridge step was ended.
        self.assertEqual([line for line in self.log() if line.startswith("pre-copy")],
                         ["pre-copy: timer active", "pre-copy ended", "pre-copy: timer active", "pre-copy stopped"])

    def test_copy_beside_bridge_a_stop_reaches_both(self):
        done = self.stop_during("beside a bridge step", "--copy-beside-bridge", FAKE_BRIDGE_SLEEP="30",
                                FAKE_PRE_COPY_SLEEP="beside 30", FAKE_PRE_COPY_ENDS="1")
        self.assertEqual(done, 143)
        self.assertEqual(self.log()[-1], "pre-copy stopped")
        self.assertEqual((self.root / "timer").read_text().strip(), "active")

    def test_copy_beside_bridge_a_stop_leaves_the_copy_time_to_close(self):
        done = self.stop_during("beside a bridge step", "--copy-beside-bridge", FAKE_BRIDGE_SLEEP="30",
                                FAKE_PRE_COPY_SLEEP="beside 30", FAKE_PRE_COPY_ENDS="1", FAKE_PRE_COPY_CLEANUP="3")
        self.assertEqual(done, 143)
        self.assertEqual(self.log().count("pre-copy stopped"), 1)

    def test_copy_beside_bridge_is_cut_short_to_keep_the_next_batchs_place(self):
        # 85 s are left. The 75 s reserve and the 4 s and more of a batch end the wait before the copy's own limit does.
        done = self.run_archive("--alongside", "--short-pause", "--copy-beside-bridge", "--max-batches", "2",
                                "--max-minutes", "2", "--batch-mins", "0", FAKE_PRE_COPY_SLEEP="beside 60",
                                FAKE_PRE_COPY_ENDS="1", FAKE_BRIDGE_SLEEP="4", **self.controlled_clock(35))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.summary(done)["batches"], ["0001", "0002"])
        self.assertIn("was ended to leave time for the next batch", done.stderr)

    def test_copy_beside_bridge_is_refused_without_short_pause(self):
        done = self.run_archive("--alongside", "--copy-beside-bridge")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("--copy-beside-bridge needs --short-pause", done.stderr)

    def test_without_short_pause_the_tool_gets_todays_options(self):
        done = self.run_archive("--alongside", "--max-batches", "2")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.short_order(), ["pause", "apply", "resume", "bridge"] * 2)
        self.assertFalse(any("--short-pause" in line for line in self.log()))

    def test_short_pause_is_refused_without_alongside(self):
        done = self.run_archive("--short-pause")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("--short-pause needs --alongside", done.stderr)
        self.assertFalse((self.root / "log").exists())

    def test_alongside_bridges_an_earlier_batch_before_it_pauses(self):
        tick = str(self.root / "tick")
        done = self.run_archive("--alongside", FAKE_BRIDGE_FAILS="1", FAKE_BRIDGE_PROBE=tick)
        self.assertNotEqual(done.returncode, 0)
        self.assertEqual((self.root / "timer").read_text().strip(), "active")
        self.assertFalse((self.root / "archive/batches/0001/receipts/bridge.json").exists())
        (self.root / "log").write_text("")
        done = self.run_archive("--alongside", "--tick-lock", tick, FAKE_BRIDGE_PROBE=tick)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.order()[:5], ["bridge", "pause", "dispatch", "resume", "bridge"])
        self.assertEqual({line for line in self.log() if line.startswith("bridge: ")}, {self.BESIDE})
        self.assertTrue((self.root / "archive/batches/0001/receipts/bridge.json").exists())

    def test_alongside_a_spent_budget_ends_the_run_unpaused(self):
        done = self.run_archive("--alongside", "--max-minutes", "1", "--batch-mins", "0", FAKE_BRIDGE_SLEEP="31")
        self.assertEqual(done.returncode, 0, done.stderr)
        # 31 s of the minute went to the first batch: another would not fit, and none is paused for.
        self.assertEqual(self.order(), ["pause", "dispatch", "resume", "bridge"])
        self.assertTrue(self.summary(done)["budget_ended"])

    def test_alongside_sizes_a_batch_by_its_pause(self):
        # The size of a run without --alongside, whose pause holds the bridge step too, is kept apart.
        (self.root / "archive/held-archive.pages").write_text("700\n")
        (self.root / "archive/held-archive.alongside.pages").write_text("50\n")
        done = self.run_archive("--alongside", "--max-pause-mins", "30", "--max-batches", "1", "--pages", "1000",
                                FAKE_SECS_PER_PAGE="0.02", FAKE_BRIDGE_SLEEP="4", USNM_HELD_ARCHIVE_MAX_PAUSE_SECS="2")
        self.assertEqual(done.returncode, 0, done.stderr)
        size = next(json.loads(line) for line in done.stdout.splitlines() if "boinc_held_archive_batch_size" in line)
        self.assertLess(size["seconds"], 4)
        self.assertEqual(size["pages"], 50)
        self.assertEqual((self.root / "archive/held-archive.pages").read_text(), "700\n")
        self.assertEqual(int((self.root / "archive/held-archive.alongside.pages").read_text()), size["next_pages"])

    def test_alongside_the_started_tick_ends_before_the_next_pause(self):
        done = self.run_archive("--alongside", "--max-batches", "2", FAKE_JOB_LOOKS="3")
        self.assertEqual(done.returncode, 0, done.stderr)
        log = self.log()
        pauses = [n for n, line in enumerate(log) if line == f"systemctl stop {self.TIMER}"]
        self.assertEqual(len(pauses), 2)
        self.assertLess(log.index("started tick ended"), pauses[1])

    def test_alongside_a_started_tick_that_does_not_end_spends_the_budget_and_no_pause_follows(self):
        done = self.run_archive("--alongside", "--max-minutes", "1", "--batch-mins", "0",
                                FAKE_JOB_LOOKS="1000", **self.controlled_clock(52))
        # It looked at the tick at every second from 52 to 60, and for an operator's pause in between.
        self.assertEqual(self.after_the_bridge()[:17], ([self.JOB, self.TIMER_STATE] * 9)[:17], done.stderr)
        self.assertEqual(self.after_the_bridge().count(self.JOB), 9)
        self.assert_ended_on_budget(done, ["pause", "dispatch", "resume", "bridge"])

    def test_alongside_the_budget_can_run_out_while_systemd_answers(self):
        # There is budget at the only look at the tick, and none when the timer's state is back.
        done = self.run_archive("--alongside", "--max-minutes", "1", "--batch-mins", "0",
                                FAKE_JOB_LOOKS="1000", FAKE_JOB_SLOW="9", **self.controlled_clock(52))
        self.assertEqual(self.after_the_bridge()[:2], [self.JOB, self.TIMER_STATE], done.stderr)
        self.assertEqual(self.after_the_bridge().count(self.JOB), 1)
        self.assert_ended_on_budget(done, ["pause", "dispatch", "resume", "bridge"])

    def test_alongside_a_later_tick_is_not_waited_out_as_the_started_one(self):
        done = self.run_archive("--alongside", "--max-minutes", "1", "--batch-mins", "0", "--max-batches", "2",
                                FAKE_JOB_LOOKS="1000", FAKE_JOB_CHANGES="1", **self.controlled_clock(30))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.order(), ["pause", "dispatch", "resume", "bridge"] * 2)

    def test_alongside_the_controller_ticks_through_the_closing_dry_run(self):
        batch = ["pause", "dispatch", "resume", "bridge"]
        for left, order in (("0", batch[:3]), ("1", batch + batch[:3])):
            with self.subTest(left=left):
                (self.root / "left").write_text(left)
                (self.root / "log").write_text("")
                done = self.run_archive("--alongside", FAKE_DRY_PROBE="1")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(self.order(), order)
                self.assertEqual([line for line in self.log() if line.startswith("dry run: ")],
                                 ["dry run: archive lock free, queued , timer active"])

    def test_alongside_leaves_a_controller_an_operator_stopped_meanwhile(self):
        # The timer is stopped during the bridge step, when the run itself pauses nothing.
        (self.root / "step.py").write_text(FAKE_STEP.replace(
            'if os.environ.get("FAKE_BRIDGE_FAILS")',
            'open(os.environ["FAKE_TIMER"], "w").write("inactive")\nif os.environ.get("FAKE_BRIDGE_FAILS")'))
        done = self.run_archive("--alongside", "--pre-batch-tick")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.order(), ["pause", "dispatch", "resume", "bridge"])
        self.assertTrue(self.summary(done)["operator_paused"])
        self.assertEqual((self.root / "timer").read_text().strip(), "inactive")
        # After the run's last batch too, and when the bridge step fails.
        for fails in ("", "1"):
            with self.subTest(fails=fails):
                (self.root / "timer").write_text("active")
                (self.root / "left").write_text("1")
                done = self.run_archive("--alongside", "--max-batches", "1", FAKE_BRIDGE_FAILS=fails)
                self.assertEqual(done.returncode, 1 if fails else 0, done.stderr)
                self.assertEqual((self.root / "timer").read_text().strip(), "inactive")
                if not fails:
                    self.assertTrue(self.summary(done)["operator_paused"])
                    self.assertEqual(self.summary(done)["closing_dry_run"], "skipped")

    def test_alongside_an_operators_stop_ends_the_wait_for_the_started_tick(self):
        done = self.run_archive("--alongside", "--max-batches", "2", FAKE_JOB_LOOKS="12", FAKE_JOB_STOP="11")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertTrue(self.summary(done)["operator_paused"])
        self.assertEqual(self.order(), ["pause", "dispatch", "resume", "bridge"])
        self.assertEqual((self.root / "timer").read_text().strip(), "inactive")
        self.assertNotIn("started tick ended", self.log())

    def test_alongside_an_operators_stop_ends_the_wait_for_the_tick_before_the_batch(self):
        started = time.monotonic()
        done = self.run_archive("--alongside", "--pre-batch-tick", FAKE_TICK_STOP="1", FAKE_TICK_SLEEP="20")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertLess(time.monotonic() - started, 15)
        self.assertTrue(self.summary(done)["operator_paused"])
        self.assertEqual(self.order(), [])

    def test_alongside_refuses_a_lock_wait_under_the_pause(self):
        done = self.run_archive("--alongside", "--bridge-lock-wait-mins", "5")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("--bridge-lock-wait-mins", done.stderr)
        self.assertFalse((self.root / "log").exists())

    def test_alongside_refuses_a_run_without_the_tick_lock(self):
        # Another plan's tick could be running beside the dispatch: the archive lock was let go.
        done = self.run_archive("--alongside", USNM_HELD_ARCHIVE_TICK_LOCK="")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("--alongside needs --tick-lock", done.stderr)
        self.assertFalse((self.root / "log").exists())
        self.assertEqual((self.root / "timer").read_text().strip(), "active")

    def test_alongside_refuses_a_plan_whose_handoff_is_on_azure(self):
        # Its dispatch takes and its ticks renew a blob lease; only the on-prem path was made for this.
        for flags in (None, "--ssh-reads\n", "--local-lock\n"):
            with self.subTest(flags=flags):
                path = self.root / "config.flags"
                path.unlink(missing_ok=True)
                if flags:
                    path.write_text(flags)
                done = self.run_archive("--alongside")
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("--alongside needs the on-prem hand-off", done.stderr)
                self.assertFalse((self.root / "log").exists())
        self.assertEqual(self.run_archive().returncode, 0)

    def assert_ended_on_budget(self, done, order):
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.order(), order)
        summary = self.summary(done)
        self.assertTrue(summary.get("budget_ended"), summary)
        # No closing dry run: it would read with the timer stopped for nothing.
        self.assertEqual([line for line in self.log() if line.startswith("tool ") and "--apply" not in line], [])

    def test_alongside_a_tick_that_spends_the_budget_is_followed_by_no_pause(self):
        done = self.run_archive("--alongside", "--max-minutes", "2", "--batch-mins", "1", "--pre-batch-tick",
                                FAKE_TICK_SLEEP="12", **self.controlled_clock(50))
        self.assert_ended_on_budget(done, [])

    def test_alongside_a_pause_that_spends_the_budget_ends_at_once(self):
        ticks = {"FAKE_OWN_TICK": "2", "FAKE_OWN_TICK_N": str(self.root / "own")}
        # The plan's own tick outlasts the timer by 10 s: the 1-minute estimate no longer fits.
        done = self.run_archive("--alongside", "--max-minutes", "2", "--batch-mins", "1", **ticks,
                                **self.controlled_clock(52))
        self.assert_ended_on_budget(done, ["pause", "resume"])

    def test_alongside_a_later_pause_that_spends_the_budget_ends_at_once(self):
        ticks = {"FAKE_OWN_TICK": "2", "FAKE_OWN_TICK_N": str(self.root / "own"), "FAKE_OWN_TICK_AFTER_APPLY": "1"}
        done = self.run_archive("--alongside", "--max-minutes", "1", "--batch-mins", "0",
                                FAKE_BRIDGE_SLEEP="12", **ticks, **self.controlled_clock(30))
        self.assert_ended_on_budget(done, ["pause", "dispatch", "resume", "bridge", "pause", "resume"])

    INVOCATION = "0123456789abcdef0123456789abcdef"

    def pauses(self):
        """What monitoring (feed_collect.archive_runs) reads of this run's pauses."""
        path = Path(f"{self.root / 'lock'}.pauses.d") / self.INVOCATION
        return [[int(word) for word in line.split()] for line in path.read_text().splitlines()]

    YIELD = ("--alongside", "--yield-backlog", "3", "--yield-journals-under", "100")

    def counts(self, held, journals, **more):
        (self.root / "state/state.json").write_text(json.dumps(
            {"held_since": {str(n): 1 for n in range(held)}, "journal_count": journals, **more}))

    def test_yield_starts_no_batch_while_collection_is_behind(self):
        self.counts(3, 99)
        done = self.run_archive(*self.YIELD)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.order(), [])
        summary = self.summary(done)
        self.assertTrue(summary["yielded_to_collect"])
        self.assertEqual((summary["batches"], summary["closing_dry_run"]), ([], "skipped"))
        event = next(json.loads(line) for line in done.stdout.splitlines() if "boinc_held_archive_yield" in line)
        self.assertEqual((event["collection_held"], event["journals"]), (3, 99))
        self.assertEqual((self.root / "timer").read_text().strip(), "active")

    def test_yield_archives_with_a_small_backlog_or_too_many_journals_or_no_sound_count(self):
        state = self.root / "state/state.json"
        def old():
            self.counts(3, 99)
            os.utime(state, (time.time() - 4 * 3600,) * 2)
        cases = {"small backlog": lambda: self.counts(2, 99), "journals": lambda: self.counts(3, 100),
                 "no count": lambda: state.write_text(json.dumps({"held_since": {"a": 1, "b": 1, "c": 1}})),
                 "null count": lambda: self.counts(3, None), "old state": old}
        for name, prepare in cases.items():
            with self.subTest(name):
                (self.root / "left").write_text("1")
                (self.root / "log").write_text("")
                prepare()
                done = self.run_archive(*self.YIELD, "--max-batches", "1")
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual(self.order()[:4], ["pause", "dispatch", "resume", "bridge"])

    def test_yield_is_looked_at_again_before_each_batch(self):
        # Collection falls behind during the first batch's bridge step.
        self.counts(0, 99)
        late = json.dumps({"held_since": {"a": 1, "b": 1, "c": 1}, "journal_count": 99})
        (self.root / "step.py").write_text(FAKE_STEP.replace(
            'if os.environ.get("FAKE_BRIDGE_FAILS")',
            f'open({str(self.root / "state/state.json")!r}, "w").write({late!r})\nif os.environ.get("FAKE_BRIDGE_FAILS")'))
        done = self.run_archive(*self.YIELD)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.order(), ["pause", "dispatch", "resume", "bridge"])
        self.assertEqual((self.summary(done)["batches"], self.summary(done)["yielded_to_collect"]), (["0001"], True))

    def test_yield_never_holds_back_a_half_dispatched_batch(self):
        # Batch 0001 was planned (manifest) by a run that stopped before its dispatch receipt.
        batch = self.root / "archive/batches/0001"
        batch.mkdir(parents=True)
        (batch / "manifest.json").write_text(json.dumps({"pages": []}))
        fake = (self.root / "tool.py").read_text().replace(
            'existing = sorted(p.name for p in (archive / "batches").iterdir())\nname = "%04d" % (int(existing[-1]) + 1 if existing else 1)',
            'existing = sorted(p.name for p in (archive / "batches").iterdir())\n'
            'unfinished = existing and not (archive / "batches" / existing[-1] / "receipts/dispatch.json").exists()\n'
            'name = existing[-1] if unfinished else "%04d" % (int(existing[-1]) + 1 if existing else 1)')
        fake = fake.replace('(batch / "receipts").mkdir(parents=True)', '(batch / "receipts").mkdir(parents=True, exist_ok=True)')
        self.assertIn("unfinished", fake)
        (self.root / "tool.py").write_text(fake)
        self.counts(3, 99)
        done = self.run_archive(*self.YIELD)
        self.assertEqual(done.returncode, 0, done.stderr)
        # Batch 0001 is finished, and the backlog then holds back the next one.
        self.assertEqual(self.order(), ["pause", "dispatch", "resume", "bridge"])
        self.assertEqual((self.summary(done)["batches"], self.summary(done)["yielded_to_collect"]), (["0001"], True))

    def test_yield_options_go_together_and_with_alongside(self):
        for args, message in ((("--alongside", "--yield-backlog", "3"), "go together"),
                              (("--alongside", "--yield-journals-under", "3"), "go together"),
                              (("--yield-backlog", "3", "--yield-journals-under", "3"), "needs --alongside"),
                              (("--alongside", "--yield-backlog", "x", "--yield-journals-under", "3"), "are numbers")):
            with self.subTest(args):
                done = self.run_archive(*args)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(message, done.stderr)

    def test_a_batch_above_5000_pages_needs_alongside_and_a_long_wait(self):
        for args in (("--pages", "5001", "--wait-mins", "170"), ("--alongside", "--pages", "5001", "--wait-mins", "119")):
            with self.subTest(args):
                done = self.run_archive(*args)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("--pages above 5000 needs --alongside and --wait-mins 120", done.stderr)
                self.assertFalse((self.root / "log").exists())
        done = self.run_archive("--alongside", "--pages", "20000", "--wait-mins", "120")
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_an_unfinished_batch_above_5000_pages_needs_the_same_options(self):
        batch = self.root / "archive/batches/0001"
        (batch / "receipts").mkdir(parents=True)
        for dispatched in (False, True):
            if dispatched:
                (batch / "receipts/dispatch.json").write_text("{}")
            for pages, args, refused in ((5001, (), True), (5001, ("--alongside", "--wait-mins", "119"), True),
                                         (5001, ("--alongside", "--wait-mins", "120"), False), (5000, (), False)):
                with self.subTest(dispatched=dispatched, pages=pages, args=args):
                    (batch / "manifest.json").write_text(
                        json.dumps({"pages": [{"page": str(number)} for number in range(pages)]}))
                    (self.root / "log").write_text("")
                    done = self.run_archive("--max-batches", "1", *args)
                    refusal = "batch 0001 has 5001 pages and is not finished: it needs --alongside and --wait-mins 120"
                    self.assertEqual(refusal in done.stderr, refused, done.stderr)
                    if refused:
                        self.assertNotEqual(done.returncode, 0)
                        self.assertEqual(self.order(), [])

    def test_alongside_records_its_pause_and_not_its_bridge_step(self):
        old = Path(f"{self.root / 'lock'}.pauses.d") / ("f" * 32)
        old.parent.mkdir()
        old.touch()
        os.utime(old, (1, 1))
        before = int(time.time())
        # One batch, 4 s of bridge step, and no closing dry run worth a second.
        done = self.run_archive("--alongside", "--max-batches", "1", FAKE_BRIDGE_SLEEP="4", INVOCATION_ID=self.INVOCATION)
        after = int(time.time())
        self.assertEqual(done.returncode, 0, done.stderr)
        [[start, end]] = self.pauses()
        self.assertTrue(before <= start <= end <= after - 4, (before, start, end, after))
        self.assertEqual([path.name for path in old.parent.iterdir()], [self.INVOCATION])

    def test_alongside_a_run_that_paused_nothing_records_no_pause(self):
        done = self.run_archive("--alongside", "--max-minutes", "1", "--batch-mins", "2", INVOCATION_ID=self.INVOCATION)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.pauses(), [])

    def test_alongside_a_controller_left_stopped_leaves_its_pause_open(self):
        done = self.run_archive("--alongside", FAKE_START_FAILS="1", INVOCATION_ID=self.INVOCATION)
        self.assertNotEqual(done.returncode, 0)
        [pause] = self.pauses()
        self.assertEqual(len(pause), 1)

    def test_alongside_a_pause_record_that_cannot_be_updated_goes(self):
        # Without a record monitoring counts the whole run; an old one would say that nothing paused.
        mv = self.root / "bin/mv"
        mv.write_text(f"""#!/bin/sh
case "$*" in *pauses.d*)
  n=$(cat "$FAKE_LOG.mv" 2> /dev/null || echo 0); echo $((n + 1)) > "$FAKE_LOG.mv"
  case " $FAKE_MV_FAILS " in *" $n "*) exit 1 ;; esac ;;
esac
exec {shutil.which("mv")} "$@"
""")
        mv.chmod(0o755)
        for fails, left in (("1 2", []), ("1", [self.INVOCATION])):
            with self.subTest(fails=fails):
                (self.root / "log.mv").unlink(missing_ok=True)
                (self.root / "left").write_text("1")
                done = self.run_archive("--alongside", "--max-batches", "1", FAKE_MV_FAILS=fails,
                                        INVOCATION_ID=self.INVOCATION)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("could not record this run's pauses", done.stderr)
                self.assertEqual(os.listdir(f"{self.root / 'lock'}.pauses.d"), left)
        [[start, end]] = self.pauses()  # written again by the next update, whole
        self.assertLessEqual(start, end)

    def test_alongside_records_every_pause_of_the_run(self):
        done = self.run_archive("--alongside", "--max-batches", "2", FAKE_BRIDGE_SLEEP="2",
                                INVOCATION_ID=self.INVOCATION)
        self.assertEqual(done.returncode, 0, done.stderr)
        first, second = self.pauses()
        self.assertTrue(first[0] <= first[1] < second[0] <= second[1], (first, second))

    def test_without_alongside_no_pause_is_recorded(self):
        done = self.run_archive(INVOCATION_ID=self.INVOCATION)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(Path(f"{self.root / 'lock'}.pauses.d").exists())

    def hold_tick_lock(self, tick, seconds):
        """A tick queued on the lock: it holds it for `seconds`, logs its release, and has the
        lock before this returns."""
        ready = self.root / "holder-ready"
        holder = subprocess.Popen(["flock", str(tick), "sh", "-c",
                                   f'touch "{ready}"; sleep {seconds}; echo "holder released" >> "$FAKE_LOG"'],
                                  env={**os.environ, "FAKE_LOG": str(self.root / "log")},
                                  start_new_session=True)
        # flock, sh and sleep together: killing only the flock wrapper would leave its children
        # holding the lock and writing into a removed directory after tearDown.
        self.addCleanup(self.end_group, holder)
        for _ in range(500):
            if ready.exists():
                break
            time.sleep(0.01)
        self.assertTrue(ready.exists(), "the holder never took the tick lock")
        return holder

    def hold_lock(self, path, seconds=30):
        """Holds the flock on `path` for up to `seconds` or until end_group(holder), and has it
        before this returns. A fixed sleep after starting flock would not say so on a loaded host."""
        ready = Path(tempfile.mkdtemp(dir=self.root)) / "ready"
        holder = subprocess.Popen(["flock", str(path), "sh", "-c", f'touch "{ready}"; sleep {seconds}'],
                                  start_new_session=True)
        self.addCleanup(self.end_group, holder)
        deadline = time.monotonic() + 60
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(ready.exists(), f"the holder never took {path}")
        return holder

    def start_archive(self, *extra, **env):
        """Starts the archive without waiting for it: a Popen with both pipes to read."""
        root = self.root
        environment = {**os.environ, "PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}",
                       "FAKE_LOG": str(root / "log"), "FAKE_TIMER": str(root / "timer"),
                       "FAKE_LEFT": str(root / "left"), "USNM_HELD_ARCHIVE_LOCK": str(root / "lock"), **env}
        run = subprocess.Popen(
            ["bash", str(SCRIPT), "--config", str(root / "config.json"), "--state-dir", str(root / "state"),
             "--archive-dir", str(root / "archive"), "--tool", str(root / "tool.py"), "--wait-mins", "1", *extra],
            env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
        self.addCleanup(self.end_group, run)
        return run

    def wait_for_output(self, run, text):
        """Reads the run's stdout until a line has `text`, returns what was read so far."""
        seen = []
        # A read of the pipe blocks, so a timer ends the run if it never prints `text`: the read
        # then returns end of file and the test fails instead of hanging.
        timer = threading.Timer(60, self.end_group, [run])
        timer.start()
        try:
            while True:
                line = run.stdout.readline()
                if not line:
                    self.fail(f"the run ended or timed out without printing {text!r}: {''.join(seen)!r}")
                seen.append(line)
                if text in line:
                    return "".join(seen)
        finally:
            timer.cancel()

    def finish(self, run, head=""):
        """Waits for the run to end after wait_for_output, returns it as run_archive does."""
        returncode = run.wait(timeout=60)
        return subprocess.CompletedProcess(run.args, returncode, head + run.stdout.read(), run.stderr.read())

    @staticmethod
    def end_group(process):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()

    def test_a_tick_lock_is_waited_for_then_held_through_every_batch(self):
        # The run must wait for a tick already holding the lock, then hold it itself for
        # every dispatch. The closing dry run only reads, so it lets the lock go first.
        tick = self.root / "tick.lock"
        holder = self.hold_tick_lock(tick, 2)
        done = self.run_archive("--tick-lock", str(tick), FAKE_TICK_LOCK=str(tick))
        holder.wait()
        self.assertEqual(done.returncode, 0, done.stderr)
        log = self.log()
        first_tool = next(i for i, line in enumerate(log) if line.startswith("tool "))
        self.assertLess(log.index("holder released"), first_tool, log)
        checks = [line for line in log if line.startswith("tick lock ")]
        self.assertEqual(checks, ["tick lock held"] * 3 + ["tick lock free"], log)
        self.assertNotIn("--apply", next(log[i - 1] for i in range(len(log)) if log[i] == "tick lock free"))
        self.assertEqual(log[-2:], ["systemctl start usnm-boinc-priority-controller@main.timer",
                                    "systemctl start --no-block usnm-boinc-priority-controller@main.service"])
        self.assertEqual(subprocess.run(["flock", "-n", str(tick), "true"]).returncode, 0)

    def test_a_stop_while_waiting_for_the_tick_lock_resumes_at_once(self):
        tick = self.root / "tick.lock"
        holder = self.hold_tick_lock(tick, 30)
        root = self.root
        run = subprocess.Popen(
            ["bash", str(SCRIPT), "--config", str(root / "config.json"), "--state-dir", str(root / "state"),
             "--archive-dir", str(root / "archive"), "--tool", str(root / "tool.py"), "--wait-mins", "1",
             "--tick-lock", str(tick)],
            env={**os.environ, "PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}",
                 "FAKE_LOG": str(root / "log"), "FAKE_TIMER": str(root / "timer"),
                 "FAKE_LEFT": str(root / "left"), "USNM_HELD_ARCHIVE_LOCK": str(root / "lock")},
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            time.sleep(2)
            started = time.monotonic()
            run.send_signal(signal.SIGTERM)
            run.communicate(timeout=10)
            self.assertLess(time.monotonic() - started, 5)
            self.assertEqual(run.returncode, 143)
            self.assertFalse(any(line.startswith("tool ") for line in self.log()))
            self.assertEqual((self.root / "timer").read_text().strip(), "active")
        finally:
            if run.poll() is None:
                run.kill()
                run.wait()

    def test_without_a_tick_lock_nothing_is_held(self):
        tick = self.root / "tick.lock"
        done = self.run_archive(FAKE_TICK_LOCK=str(tick))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("tick lock held", self.log())

    def test_a_failed_restart_fails_an_otherwise_good_run(self):
        done = self.run_archive(FAKE_START_FAILS="1")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("the controller was not started again", done.stdout)

    def test_the_tool_checks_the_same_controller_unit(self):
        done = self.run_archive(USNM_CONTROLLER_UNIT="other-controller")
        self.assertEqual(done.returncode, 0, done.stderr)
        tool = [line for line in self.log() if line.startswith("tool dispatch")]
        self.assertTrue(tool and all("--controller-unit other-controller" in line for line in tool))
        self.assertIn("systemctl stop other-controller.timer", self.log())

    def test_other_plans_state_dirs_are_checked(self):
        # #1713: sibling <state dir>.* directories (the drain plans) by default, so a page
        # another plan claimed is never archived; an explicit --check-state-dir replaces them.
        root = self.root
        for name in ("state.queue-feed-10", "state.queue-feed-11", "state.empty"):
            (root / name).mkdir()
        for name in ("state.queue-feed-10", "state.queue-feed-11"):
            (root / name / "state.json").write_text("{}")
        done = self.run_archive()
        self.assertEqual(done.returncode, 0, done.stderr)
        tool = [line for line in self.log() if line.startswith("tool dispatch")]
        expected = (f"--check-state-dir {root / 'state.queue-feed-10'} "
                    f"--check-state-dir {root / 'state.queue-feed-11'}")
        self.assertTrue(tool and all(expected in line for line in tool), tool)
        self.assertFalse(any("state.empty" in line for line in tool))
        # A trailing slash on --state-dir still finds the siblings (Copilot on #1714).
        (root / "log").write_text("")
        (root / "left").write_text("1")
        done = self.run_archive("--state-dir", f"{root / 'state'}//")
        self.assertEqual(done.returncode, 0, done.stderr)
        tool = [line for line in self.log() if line.startswith("tool dispatch")]
        self.assertTrue(tool and all(expected in line for line in tool), tool)
        (root / "log").write_text("")
        (root / "left").write_text("1")
        done = self.run_archive("--check-state-dir", str(root / "state.queue-feed-11"))
        self.assertEqual(done.returncode, 0, done.stderr)
        tool = [line for line in self.log() if line.startswith("tool dispatch")]
        self.assertTrue(all(f"--check-state-dir {root / 'state.queue-feed-11'}" in line
                            and "queue-feed-10" not in line for line in tool), tool)

    def test_a_plan_that_appears_during_the_run_is_checked_from_the_next_batch(self):
        # The lock is let go between batches, so the state directories are looked for again
        # before each dispatch: the default siblings, and --check-state-family's.
        root = self.root
        (root / "main").mkdir()
        (root / "main" / "state.json").write_text("{}")
        for args, new in (([], root / "state.queue-feed-12"),
                          (["--check-state-dir", str(root / "main"), "--check-state-family", str(root / "main")],
                           root / "main.native-feed-11"),
                          # A trailing slash still names the siblings (DIR.*, not DIR/.*).
                          (["--check-state-dir", str(root / "main"), "--check-state-family", f"{root / 'main'}//"],
                           root / "main.native-feed-12")):
            with self.subTest(args=args):
                (root / "log").write_text("")
                (root / "left").write_text("5")
                done = self.run_archive("--max-batches", "2", *args, FAKE_NEW_PLAN=str(new))
                self.assertEqual(done.returncode, 0, done.stderr)
                tool = [line for line in self.log() if line.startswith("tool dispatch") and "--apply" in line]
                self.assertEqual(len(tool), 2, tool)
                self.assertNotIn(f"--check-state-dir {new}", tool[0])
                self.assertIn(f"--check-state-dir {new}", tool[1])
                # Named once, though both the given list and the family find main's.
                self.assertLessEqual(tool[1].count(f"--check-state-dir {root / 'main'} "), 1)

    def test_a_stop_interrupts_the_tool_waits_for_it_and_resumes(self):
        import signal
        import time
        (self.root / "tool.py").write_text(
            "import os, sys, time\n"
            "open(os.environ['FAKE_LOG'], 'a').write('tool ' + ' '.join(sys.argv[1:]) + '\\n')\n"
            "try:\n"
            "    time.sleep(30)\n"
            "except KeyboardInterrupt:\n"
            "    open(os.environ['FAKE_LOG'], 'a').write('tool released the lease\\n')\n"
            "    sys.exit(1)\n")
        root = self.root
        env = {**os.environ, "PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}",
               "FAKE_LOG": str(root / "log"), "FAKE_TIMER": str(root / "timer"),
               "FAKE_LEFT": str(root / "left"), "USNM_HELD_ARCHIVE_LOCK": str(root / "lock")}
        proc = subprocess.Popen(
            ["bash", str(SCRIPT), "--config", str(root / "config.json"), "--state-dir", str(root / "state"),
             "--archive-dir", str(root / "archive"), "--tool", str(root / "tool.py"), "--wait-mins", "1"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        deadline = time.time() + 20
        def started():
            log = root / "log"
            return log.exists() and any(line.startswith("tool dispatch") for line in log.read_text().splitlines())
        while time.time() < deadline and not started():
            time.sleep(0.1)
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 143)
        log = self.log()
        released = log.index("tool released the lease")
        self.assertLess(released, log.index("systemctl start usnm-boinc-priority-controller@main.timer"))
        self.assertEqual((root / "timer").read_text().strip(), "active")

    def test_a_stop_during_the_bridge_ends_it_and_resumes(self):
        import signal
        import time
        (self.root / "step.py").write_text(
            "import os, sys, time\n"
            "open(os.environ['FAKE_LOG'], 'a').write('step started\\n')\n"
            "time.sleep(30)\n")
        root = self.root
        env = {**os.environ, "PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}",
               "FAKE_LOG": str(root / "log"), "FAKE_TIMER": str(root / "timer"),
               "FAKE_LEFT": str(root / "left"), "USNM_HELD_ARCHIVE_LOCK": str(root / "lock")}
        start = time.time()
        proc = subprocess.Popen(
            ["bash", str(SCRIPT), "--config", str(root / "config.json"), "--state-dir", str(root / "state"),
             "--archive-dir", str(root / "archive"), "--tool", str(root / "tool.py"), "--wait-mins", "1"],
            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        log = root / "log"
        while time.time() - start < 20 and not (log.exists() and "step started" in log.read_text()):
            time.sleep(0.1)
        proc.send_signal(signal.SIGTERM)
        proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 143)
        self.assertLess(time.time() - start, 20)
        self.assertEqual((root / "timer").read_text().strip(), "active")

    def test_max_batches(self):
        (self.root / "left").write_text("5")
        done = self.run_archive("--max-batches", "2")
        self.assertEqual(done.returncode, 0, done.stderr)
        summary = self.summary(done)
        self.assertEqual((summary["batches"], summary["eligible_left"]), (["0001", "0002"], 3000))

    def test_max_minutes_starts_no_batch_after_the_budget(self):
        (self.root / "left").write_text("5")
        # bash starts SECONDS at the value in its environment: the run is 2 minutes old already,
        # so not even the first batch starts, and the controller is left running.
        done = self.run_archive("--max-batches", "5", "--max-minutes", "1", SECONDS="120")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.summary(done)["batches"], [])
        self.assertEqual((self.root / "timer").read_text().strip(), "active")

    def test_max_minutes_spent_starts_no_batch_even_with_a_zero_estimate(self):
        done = self.run_archive("--max-batches", "5", "--max-minutes", "1", "--batch-mins", "0", SECONDS="60")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.summary(done)["batches"], [])

    def test_max_minutes_starts_no_batch_the_rest_of_it_cannot_cover(self):
        (self.root / "left").write_text("5")
        # 4 minutes of 5 are used: under --batch-mins 2 a batch does not fit, though the budget is not spent.
        done = self.run_archive("--max-batches", "5", "--max-minutes", "5", "--batch-mins", "2", SECONDS="240")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.summary(done)["batches"], [])
        # With time for the estimate, the first runs; its measured 1 s then replaces the 2-minute
        # estimate, so the rest follow.
        (self.root / "left").write_text("5")
        done = self.run_archive("--max-batches", "5", "--max-minutes", "5", "--batch-mins", "2",
                                FAKE_BRIDGE_SLEEP="1", **self.controlled_clock(177))
        self.assertEqual(self.summary(done)["batches"], ["0001", "0002", "0003", "0004", "0005"])

    def test_max_minutes_checks_the_budget_after_the_first_tick(self):
        (self.root / "left").write_text("5")
        # 50 s old, a 1-minute estimate fits in 2; the tick takes 12 s, and then it no longer does.
        done = self.run_archive("--max-batches", "5", "--max-minutes", "2", "--batch-mins", "1", "--pre-batch-tick",
                                FAKE_TICK_SLEEP="12", **self.controlled_clock(50))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.summary(done)["batches"], [])

    def test_a_pre_batch_tick_still_running_when_the_budget_ends_fails_the_run_and_resumes(self):
        (self.root / "left").write_text("5")
        # 3 s of the budget are left: the tick is waited for that long, not a minute, and no batch starts.
        # The tick's own sleep is a real one, for the limit to cut short.
        done = self.run_archive("--max-batches", "5", "--max-minutes", "1", "--batch-mins", "0", "--pre-batch-tick",
                                FAKE_TICK_SLEEP="30", FAKE_TICK_SLEEP_CMD=shutil.which("sleep"),
                                **self.controlled_clock(57))
        self.assertNotEqual(done.returncode, 0)
        self.assertIn('"timed_out": true', done.stdout)
        self.assertEqual([line for line in self.log() if line.startswith("tool ") and "--apply" in line], [])
        self.assertEqual((self.root / "timer").read_text().strip(), "active")
        self.assertFalse(Path(f"{self.root / 'lock'}.gap").exists())

    def test_a_failed_gap_tick_is_logged_and_not_repeated(self):
        (self.root / "left").write_text("5")
        done = self.run_archive("--max-batches", "2", "--gap-mins", "1", "--pre-batch-tick",
                                FAKE_GAP_TICK="failed", FAKE_GAP_TICK_N=str(self.root / "n"))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.summary(done)["batches"], ["0001", "0002"])
        self.assertEqual(done.stdout.count('"ok": false, "gap_tick": true'), 1, done.stdout)
        # Only the tick before the first batch was started with a blocking start.
        self.assertEqual(self.log().count(self.TICK), 1)

    def test_max_minutes_expects_the_longest_batch_so_far(self):
        (self.root / "left").write_text("5")
        # Batch 1 takes 6 s (the bridge sleeps); at 56 s of 60 another 6 s does not fit, though 0 minutes were guessed.
        done = self.run_archive("--max-batches", "5", "--max-minutes", "1", "--batch-mins", "0",
                                FAKE_BRIDGE_SLEEP="6", **self.controlled_clock(50))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.summary(done)["batches"], ["0001"])

    def test_max_minutes_leaves_the_bridge_step_its_own_wait(self):
        done = self.run_archive("--max-batches", "1", "--max-minutes", "2", "--batch-mins", "0", "--wait-mins", "30")
        self.assertEqual(done.returncode, 0, done.stderr)
        steps = [line for line in self.log() if line.startswith("step ")]
        self.assertTrue(steps and "--wait-mins 30" in steps[0], steps)

    def test_gap_lets_the_controller_tick_between_batches(self):
        (self.root / "left").write_text("5")
        tick = self.root / "tick.lock"
        done = self.run_archive("--max-batches", "3", "--gap-mins", "1", "--tick-lock", str(tick),
                                FAKE_PROBE="1", FAKE_TICK_LOCK=str(tick), USNM_HELD_ARCHIVE_TICK_START_SECS="1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.summary(done)["batches"], ["0001", "0002", "0003"])
        log = self.log()
        timer, service = ("systemctl stop usnm-boinc-priority-controller@main.timer",
                          "systemctl start --no-block usnm-boinc-priority-controller@main.service")
        # One pause per batch, one start between two batches and one at the end.
        self.assertEqual(log.count(timer), 3, log)
        self.assertEqual(log.count(service), 3, log)
        applies = [i for i, line in enumerate(log) if line.startswith("tool ") and "--apply" in line]
        steps = [i for i, line in enumerate(log) if line.startswith("step ")]
        stops = [i for i, line in enumerate(log) if line == timer]
        starts = [i for i, line in enumerate(log) if line == service]
        # Every batch is dispatched and bridged inside its own pause, and the controller starts
        # between them.
        for n in range(3):
            self.assertLess(stops[n], applies[n], log)
            self.assertLess(applies[n], steps[n], log)
            self.assertLess(steps[n], starts[n], log)
            if n < 2:
                self.assertLess(starts[n], stops[n + 1], log)
        # While the controller ticks between batches nothing is held but the run lock, and the
        # gap file tells the plans' ticks so. The fake probes at each of a start's two commands
        # (the timer, then the tick): the two between batches see only the run lock, and so does
        # the closing pair, as the closing dry run let the locks go (the exit removed the file).
        self.assertEqual(log.count("gap file present"), 4, log)
        self.assertEqual(log.count("archive lock free"), 6, log)
        self.assertEqual(log.count("archive lock held"), 0, log)
        self.assertEqual(log.count("run lock held"), 6, log)
        # + the tool's check in the closing dry run; each dispatch's sees the lock held.
        self.assertEqual(log.count("tick lock free"), 6 + 1, log)
        self.assertEqual(log.count("tick lock held"), 3, log)
        self.assertFalse(Path(f"{self.root / 'lock'}.gap").exists())
        self.assertEqual((self.root / "timer").read_text().strip(), "active")
        self.assertEqual(subprocess.run(["flock", "-n", str(tick), "true"]).returncode, 0)

    def test_other_plans_tick_while_the_pause_waits_for_the_plans_own_tick(self):
        # 24 Dec 2026: the native plans skipped while the main plan's archive waited out a slow
        # main tick, as the archive lock was already held. That wait now lets it go with the gap
        # file written (controller-tick.sh ticks then); every dispatch still has the lock alone.
        (self.root / "left").write_text("5")
        tick = self.root / "tick.lock"
        side = self.root / "side-by-side"
        side.write_text("")
        done = self.run_archive("--max-batches", "2", "--gap-mins", "1", "--tick-lock", str(tick),
                                FAKE_OWN_TICK="1", FAKE_OWN_TICK_N=str(self.root / "own"), FAKE_LOCK_PROBE="1",
                                USNM_HELD_ARCHIVE_TICK_START_SECS="1", USNM_HELD_ARCHIVE_SIDE_BY_SIDE_FILE=str(side),
                                FAKE_SHARED_TICK=str(tick))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.summary(done)["batches"], ["0001", "0002"])
        log = self.log()
        # The other plan's tick took the tick lock shared in the wait, and the first dispatch
        # only started once the exclusive tick lock had drained it.
        self.assertIn("other tick holds the tick lock shared", log)
        self.assertLess(log.index("other tick ends"),
                        next(i for i, line in enumerate(log) if line.startswith("tool dispatch")), log)
        self.assertEqual([line for line in log if line.startswith("own tick running")],
                         ["own tick running: archive lock free, gap file present"], log)
        self.assertEqual([line for line in log if line.startswith("dispatch sees: ")],
                         ["dispatch sees: archive lock held, gap file absent"] * 2, log)
        # The tick lock is only waited for once the plan's tick has ended.
        own = log.index("own tick running: archive lock free, gap file present")
        self.assertLess(own, next(i for i, line in enumerate(log) if line.startswith("tool ")), log)
        self.assertFalse(Path(f"{self.root / 'lock'}.gap").exists())

    def test_the_own_tick_wait_keeps_the_archive_lock_without_a_shared_tick_lock(self):
        # Without a tick lock nothing would drain a tick that started in the wait; with plans not
        # side by side they take the tick lock exclusively and would only queue behind this one.
        tick = self.root / "tick.lock"
        side = self.root / "side-by-side"
        # Nor with a fixed --check-state-dir list, which a plan new in the wait would be missing from.
        (self.root / "other").mkdir(exist_ok=True)
        for args, env in ((["--tick-lock", ""], {"USNM_HELD_ARCHIVE_SIDE_BY_SIDE_FILE": str(side)}),
                          (["--tick-lock", str(tick)], {"USNM_HELD_ARCHIVE_SIDE_BY_SIDE_FILE": str(side) + ".absent"}),
                          (["--tick-lock", str(tick), "--check-state-dir", str(self.root / "other")],
                           {"USNM_HELD_ARCHIVE_SIDE_BY_SIDE_FILE": str(side)})):
            with self.subTest(args=args):
                side.write_text("")
                (self.root / "log").write_text("")
                (self.root / "own").unlink(missing_ok=True)
                done = self.run_archive("--max-batches", "1", *args, FAKE_OWN_TICK="1",
                                        FAKE_OWN_TICK_N=str(self.root / "own"), USNM_HELD_ARCHIVE_TICK_START_SECS="1",
                                        **env)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertIn("own tick running: archive lock held, gap file absent", self.log())

    def test_a_tick_that_outlasts_the_gap_is_waited_out_with_the_archive_lock_held(self):
        # The gap lets the lock go; without OWN_TICK_LETS_GO the pause after it takes the lock
        # back before waiting for a tick still running, so other plans skip through that wait.
        (self.root / "left").write_text("5")
        done = self.run_archive("--max-batches", "2", "--gap-mins", "1", "--tick-lock", "", FAKE_OWN_TICK="2",
                                FAKE_OWN_TICK_N=str(self.root / "own"), FAKE_OWN_TICK_AFTER_APPLY="1",
                                USNM_HELD_ARCHIVE_TICK_START_SECS="1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.summary(done)["batches"], ["0001", "0002"])
        log = self.log()
        own = [line for line in log if line.startswith("own tick running")]
        self.assertEqual(own, ["own tick running: archive lock held, gap file absent"] * 2, log)
        # Both are in the pause after the gap, before the second batch.
        applies = [i for i, line in enumerate(log) if line.startswith("tool dispatch") and "--apply" in line]
        ticks = [i for i, line in enumerate(log) if line.startswith("own tick running")]
        self.assertTrue(applies[0] < ticks[0] and ticks[-1] < applies[1], log)

    def test_the_closing_dry_run_lets_the_locks_go_and_the_batches_do_not(self):
        # The closing dry run only reads: other plans tick while it does. A batch never runs so.
        tick = self.root / "tick.lock"
        done = self.run_archive("--tick-lock", str(tick), FAKE_LOCK_PROBE="1", FAKE_TICK_LOCK=str(tick))
        self.assertEqual(done.returncode, 0, done.stderr)
        log = self.log()
        self.assertEqual([line for line in log if " sees: " in line],
                         ["dispatch sees: archive lock held, gap file absent"] * 3
                         + ["dry run sees: archive lock free, gap file present"], log)
        self.assertEqual([line for line in log if line.startswith("tick lock ")],
                         ["tick lock held"] * 3 + ["tick lock free"], log)
        # The plan's own timer stays stopped until the dry run has ended.
        dry = next(i for i, line in enumerate(log) if line.startswith("dry run sees"))
        self.assertLess(dry, log.index("systemctl start usnm-boinc-priority-controller@main.timer"), log)
        self.assertFalse(Path(f"{self.root / 'lock'}.gap").exists())

    def test_a_failed_closing_dry_run_still_clears_the_gap_file_and_resumes(self):
        # A tick can change a journal while the dry run reads it: the batches stand, only the
        # closing counts are left out.
        done = self.run_archive(FAKE_DRY_ONCE="1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("warning: the closing dry run failed", done.stderr)
        summary = self.summary(done)
        self.assertEqual(summary["closing_dry_run"], "failed")
        self.assertIsNone(summary["journals"])
        self.assertIsNone(summary["eligible_left"])
        self.assertTrue(summary["batches"])
        self.assertFalse(Path(f"{self.root / 'lock'}.gap").exists())
        self.assertEqual((self.root / "timer").read_text().strip(), "active")

    TICK = "systemctl start usnm-boinc-priority-controller@main.service"
    STOP = "systemctl stop usnm-boinc-priority-controller@main.timer"

    def test_pre_batch_tick_is_off_by_default(self):
        done = self.run_archive("--max-batches", "2")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn(self.TICK, self.log())
        self.assertNotIn("boinc_held_archive_pre_batch_tick", done.stdout)

    def test_pre_batch_tick_runs_before_each_batch_with_the_locks_let_go(self):
        (self.root / "left").write_text("5")
        tick = self.root / "tick.lock"
        done = self.run_archive("--max-batches", "2", "--pre-batch-tick", "--tick-lock", str(tick),
                                FAKE_PROBE="1", FAKE_TICK_LOCK=str(tick))
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.summary(done)["batches"], ["0001", "0002"])
        log = self.log()
        ticks = [i for i, line in enumerate(log) if line == self.TICK]
        stops = [i for i, line in enumerate(log) if line == self.STOP]
        applies = [i for i, line in enumerate(log) if line.startswith("tool ") and "--apply" in line]
        self.assertEqual(len(ticks), 2, log)
        for n in range(2):
            # The tick comes after the first pause (the run's own) or the last batch, and the pause
            # that dispatches the batch comes after the tick.
            self.assertLess(ticks[n], stops[n + 1], log)
            self.assertLess(stops[n + 1], applies[n], log)
            # Only the run lock is held while it ticks, and the gap file says so.
            self.assertEqual(log[ticks[n] + 1:ticks[n] + 5],
                             ["gap file present", "archive lock free", "run lock held", "tick lock free"], log)
        self.assertEqual(done.stdout.count('"boinc_held_archive_pre_batch_tick", "ok": true'), 2)
        self.assertFalse(Path(f"{self.root / 'lock'}.gap").exists())
        self.assertEqual((self.root / "timer").read_text().strip(), "active")
        self.assertEqual(subprocess.run(["flock", "-n", str(tick), "true"]).returncode, 0)

    def test_pre_batch_tick_with_a_gap_ticks_before_every_batch(self):
        (self.root / "left").write_text("5")
        done = self.run_archive("--max-batches", "3", "--gap-mins", "1", "--pre-batch-tick",
                                USNM_HELD_ARCHIVE_TICK_START_SECS="1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.summary(done)["batches"], ["0001", "0002", "0003"])
        log = self.log()
        self.assertEqual(log.count(self.TICK), 3, log)
        applies = [i for i, line in enumerate(log) if line.startswith("tool ") and "--apply" in line]
        ticks = [i for i, line in enumerate(log) if line == self.TICK]
        for n in range(3):
            self.assertLess(ticks[n], applies[n], log)

    def test_pre_batch_tick_does_not_double_the_gap_tick(self):
        (self.root / "left").write_text("5")
        # The fake service is never active, so the gap sees no tick of its own: one blocking tick
        # per batch. When it does see one end, none is added (covered by the real unit's state).
        done = self.run_archive("--max-batches", "2", "--gap-mins", "1", "--pre-batch-tick",
                                USNM_HELD_ARCHIVE_TICK_START_SECS="1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.log().count(self.TICK), 2)

    def test_a_gap_that_uses_the_budget_up_ends_the_run_without_pausing_again(self):
        (self.root / "left").write_text("5")
        # The gap's tick is running on the first look and ends 12 s into the gap, past the minute (50 s old
        # at the start), so no batch follows and the run ends well, with the controller running.
        done = self.run_archive("--max-batches", "5", "--max-minutes", "1", "--gap-mins", "1", "--batch-mins", "0",
                                FAKE_GAP_TICK="inactive", FAKE_GAP_TICK_N=str(self.root / "n"),
                                FAKE_GAP_TICK_SLEEP="12", USNM_HELD_ARCHIVE_TICK_START_SECS="1",
                                **self.controlled_clock(50))
        self.assertEqual(done.returncode, 0, done.stderr)
        summary = json.loads([line for line in done.stdout.splitlines() if line.startswith("{")][-1])
        self.assertEqual((summary["batches"], summary["budget_ended"]), (["0001"], True))
        self.assertEqual((self.root / "timer").read_text().strip(), "active")
        self.assertFalse(Path(f"{self.root / 'lock'}.gap").exists())
        # No second pause: the controller was stopped once, for the one batch.
        self.assertEqual(self.log().count(self.STOP), 1)

    def test_a_failed_pre_batch_tick_is_logged_and_the_batch_goes_on(self):
        (self.root / "left").write_text("5")
        done = self.run_archive("--max-batches", "2", "--pre-batch-tick", FAKE_TICK_FAILS="1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.summary(done)["batches"], ["0001", "0002"])
        self.assertEqual(done.stdout.count('"boinc_held_archive_pre_batch_tick", "ok": false'), 2)
        self.assertIn("the batch goes on", done.stderr)
        self.assertEqual((self.root / "timer").read_text().strip(), "active")

    def test_a_pre_batch_tick_does_not_skip_the_archive_checks(self):
        # The tool still runs once per batch with the same arguments as without the tick.
        (self.root / "left").write_text("1")
        done = self.run_archive("--max-batches", "1", "--pre-batch-tick")
        self.assertEqual(done.returncode, 0, done.stderr)
        applies = [line for line in self.log() if line.startswith("tool ") and "--apply" in line]
        self.assertEqual(len(applies), 1)
        self.assertIn("--confirm-controller-paused", applies[0])
        self.assertIn("--include-held", applies[0])

    def test_a_gap_batch_failure_resumes_and_clears_the_gap(self):
        (self.root / "left").write_text("5")
        done = self.run_archive("--max-batches", "3", "--gap-mins", "1", USNM_HELD_ARCHIVE_TICK_START_SECS="1",
                                FAKE_DISPATCH_FAILS="1")
        self.assertNotEqual(done.returncode, 0)
        self.assertFalse(Path(f"{self.root / 'lock'}.gap").exists())
        self.assertEqual((self.root / "timer").read_text().strip(), "active")

    def asked_pages(self):
        return [int(line.split("--pages ")[1].split()[0]) for line in self.log()
                if line.startswith("tool dispatch") and "--apply" in line]

    def test_max_pause_mins_grows_batches_to_fill_the_pause_and_ticks_between_them(self):
        (self.root / "left").write_text("3")
        # 0.002 s a page and a 20 s pause: each batch takes a second or two, so the next may double.
        done = self.run_archive("--pages", "1000", "--max-batches", "3", "--gap-mins", "1", "--max-pause-mins", "1",
                                USNM_HELD_ARCHIVE_MAX_PAUSE_SECS="20", FAKE_SECS_PER_PAGE="0.002",
                                USNM_HELD_ARCHIVE_TICK_START_SECS="1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.asked_pages(), [100, 200, 400])
        self.assertEqual(int((self.root / "archive/held-archive.pages").read_text()), 800)
        # The controller is started in each of the two gaps, then once more at the end.
        log = self.log()
        self.assertEqual(log.count("systemctl start --no-block usnm-boinc-priority-controller@main.service"), 3)
        sizes = [json.loads(line) for line in done.stdout.splitlines() if "boinc_held_archive_batch_size" in line]
        self.assertEqual([size["next_pages"] for size in sizes], [200, 400, 800])
        self.assertEqual((self.root / "timer").read_text().strip(), "active")

    def test_max_pause_mins_shrinks_a_batch_that_overran_the_pause(self):
        (self.root / "left").write_text("2")
        # 100 pages at 0.03 s are about 3 s against a 1 s pause: the next asks for about a third.
        done = self.run_archive("--pages", "1000", "--max-batches", "2", "--gap-mins", "1", "--max-pause-mins", "1",
                                USNM_HELD_ARCHIVE_MAX_PAUSE_SECS="1", FAKE_SECS_PER_PAGE="0.03",
                                USNM_HELD_ARCHIVE_TICK_START_SECS="1")
        self.assertEqual(done.returncode, 0, done.stderr)
        first, second = self.asked_pages()
        self.assertEqual(first, 100)
        self.assertTrue(25 <= second <= 50, second)

    def test_max_pause_mins_ignores_the_pace_of_a_resumed_batch(self):
        # Batch 0001 was planned (manifest) by a run that stopped before its dispatch receipt.
        batch = self.root / "archive/batches/0001"
        batch.mkdir(parents=True)
        (batch / "manifest.json").write_text(json.dumps({"pages": []}))
        (self.root / "archive/held-archive.pages").write_text("60\n")
        fake = (self.root / "tool.py").read_text().replace(
            'existing = sorted(p.name for p in (archive / "batches").iterdir())\nname = "%04d" % (int(existing[-1]) + 1 if existing else 1)',
            'existing = sorted(p.name for p in (archive / "batches").iterdir())\n'
            'unfinished = existing and not (archive / "batches" / existing[-1] / "receipts/dispatch.json").exists()\n'
            'name = existing[-1] if unfinished else "%04d" % (int(existing[-1]) + 1 if existing else 1)')
        fake = fake.replace('(batch / "receipts").mkdir(parents=True)', '(batch / "receipts").mkdir(parents=True, exist_ok=True)')
        self.assertIn("unfinished", fake)
        (self.root / "tool.py").write_text(fake)
        (self.root / "left").write_text("2")
        # The resumed batch reports its whole 60 pages after almost no time: no resize from it.
        done = self.run_archive("--pages", "1000", "--max-batches", "2", "--gap-mins", "1", "--max-pause-mins", "1",
                                USNM_HELD_ARCHIVE_MAX_PAUSE_SECS="20", FAKE_SECS_PER_PAGE="0.002",
                                USNM_HELD_ARCHIVE_TICK_START_SECS="1")
        self.assertEqual(done.returncode, 0, done.stderr)
        sizes = [json.loads(line) for line in done.stdout.splitlines() if "boinc_held_archive_batch_size" in line]
        self.assertEqual(sizes[0], {"event": "boinc_held_archive_batch_size", "pages": 60, "resumed": True,
                                    "next_pages": 60})
        self.assertEqual(self.asked_pages(), [60, 60])
        self.assertNotIn("resumed", sizes[1])

    def test_max_pause_mins_starts_from_the_last_runs_size_within_pages(self):
        (self.root / "archive/held-archive.pages").write_text("700\n")
        (self.root / "left").write_text("1")
        done = self.run_archive("--pages", "300", "--max-batches", "1", "--gap-mins", "1", "--max-pause-mins", "10")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.asked_pages(), [300])

    def test_without_max_pause_mins_every_batch_asks_for_pages(self):
        (self.root / "archive/held-archive.pages").write_text("40\n")
        done = self.run_archive("--pages", "300", "--max-batches", "2")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.asked_pages(), [300, 300])

    def test_max_pause_mins_needs_a_gap(self):
        done = self.run_archive("--max-pause-mins", "10")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("--max-pause-mins needs --gap-mins", done.stderr)
        self.assertFalse((self.root / "log").exists() and any(l.startswith("systemctl stop") for l in self.log()))

    def test_two_archives_never_overlap_even_in_a_gap(self):
        lock = self.root / "lock"
        holder = self.hold_lock(f"{lock}.run")
        done = self.run_archive("--lock-wait-mins", "0")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("another held-page archive is running", done.stderr)
        self.assertNotIn("systemctl stop", "\n".join(self.log()) if (self.root / "log").exists() else "")

    def test_a_busy_archive_lock_is_waited_for_and_the_wait_logged(self):
        lock = self.root / "lock"
        holder = self.hold_lock(f"{lock}.run")
        run = self.start_archive("--lock-wait-mins", "1")
        head = self.wait_for_output(run, '"waiting": true')
        # The holder lets go once the run has waited a full second, so waited_seconds is at least 1.
        time.sleep(1.1)
        self.end_group(holder)
        done = self.finish(run, head)
        self.assertEqual(done.returncode, 0, done.stderr)
        events = [json.loads(line) for line in done.stdout.splitlines() if "boinc_held_archive_lock_wait" in line]
        self.assertEqual([e["waiting"] for e in events], [True, False])
        self.assertGreaterEqual(events[1]["waited_seconds"], 1)
        self.assertEqual(self.summary(done)["batches"], ["0001", "0002"])

    def test_a_queued_run_marks_its_invocation_while_it_waits_and_clears_it(self):
        # controller-tick.sh doesn't skip other plans for a run that is only queued (#2131).
        lock = self.root / "lock"
        queued = Path(f"{lock}.queued.d")
        invocation = "0123456789abcdef0123456789abcdef"
        holder = self.hold_lock(f"{lock}.run")
        run = self.start_archive("--lock-wait-mins", "1", INVOCATION_ID=invocation)
        head = self.wait_for_output(run, '"waiting": true')
        # The run writes the marker just after the wait event, so wait for it.
        for _ in range(1000):
            if (queued / invocation).exists():
                break
            time.sleep(0.01)
        self.assertTrue((queued / invocation).exists(), "the queued run left no marker")
        self.end_group(holder)
        done = self.finish(run, head)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("boinc_held_archive_lock_wait", done.stdout)
        self.assertEqual(list(queued.iterdir()), [])

    def test_a_queued_run_that_times_out_clears_its_marker(self):
        lock = self.root / "lock"
        holder = self.hold_lock(f"{lock}.run")
        done = self.run_archive("--lock-wait-mins", "1", USNM_HELD_ARCHIVE_LOCK_WAIT_SECS="1",
                                INVOCATION_ID="fedcba9876543210fedcba9876543210")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("another held-page archive is running", done.stderr)
        # On a busy machine the 1 s can pass before the run reaches the lock: it then never
        # waits, so it never makes the marker directory. Either way no marker is left.
        queued = Path(f"{lock}.queued.d")
        self.assertEqual(list(queued.iterdir()) if queued.exists() else [], [])

    def test_a_run_outside_systemd_marks_nothing(self):
        lock = self.root / "lock"
        holder = self.hold_lock(f"{lock}.run")
        environment = {k: v for k, v in os.environ.items() if k != "INVOCATION_ID"}
        with unittest.mock.patch.dict(os.environ, environment, clear=True):
            run = self.start_archive("--lock-wait-mins", "1")
        head = self.wait_for_output(run, '"waiting": true')
        self.end_group(holder)
        done = self.finish(run, head)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse(Path(f"{lock}.queued.d").exists())

    def test_skip_if_busy_skips_the_slot_when_another_archive_runs(self):
        lock = self.root / "lock"
        holder = self.hold_lock(f"{lock}.run")
        started = time.monotonic()
        done = self.run_archive("--skip-if-busy", "--lock-wait-mins", "90")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn("busy, next slot", done.stdout)
        self.assertNotIn("boinc_held_archive_lock_wait", done.stdout)
        self.assertNotIn("systemctl stop", "\n".join(self.log()) if (self.root / "log").exists() else "")

    def test_skip_if_busy_skips_at_most_one_slot_in_a_row(self):
        lock = self.root / "lock"
        holder = self.hold_lock(f"{lock}.run")
        first = self.run_archive("--skip-if-busy")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("busy, next slot", first.stdout)
        # The next run after a skip waits for the lock instead of skipping again.
        # It prints the wait event when it starts to wait, however long the host takes to get there,
        # so the test stops it then and does not time a short wait out.
        run = self.start_archive("--skip-if-busy", "--lock-wait-mins", "5")
        head = self.wait_for_output(run, "boinc_held_archive_lock_wait")
        # The wait event is printed just before the flock waiter starts, so the whole group is
        # stopped: a SIGTERM to the script alone could miss a waiter that is not recorded yet.
        os.killpg(run.pid, signal.SIGTERM)
        second = self.finish(run, head)
        self.assertEqual(second.returncode, 143)
        self.assertNotIn("busy, next slot", second.stdout)
        self.end_group(holder)
        # Once it has the lock the marker is gone, so a later busy slot can be skipped again.
        third = self.run_archive("--skip-if-busy")
        self.assertEqual(third.returncode, 0, third.stderr)
        self.assertNotIn("busy, next slot", third.stdout)
        holder = self.hold_lock(f"{lock}.run")
        fourth = self.run_archive("--skip-if-busy")
        self.assertEqual(fourth.returncode, 0, fourth.stderr)
        self.assertIn("busy, next slot", fourth.stdout)

    def test_skip_if_busy_still_fails_when_a_tick_holds_the_archive_lock_too_long(self):
        lock = self.root / "lock"
        holder = self.hold_lock(f"{lock}")
        done = self.run_archive("--skip-if-busy", "--lock-wait-mins", "1", USNM_HELD_ARCHIVE_LOCK_WAIT_SECS="1")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("another held-page archive is running", done.stderr)

    def test_skip_if_busy_runs_normally_when_nothing_else_does(self):
        done = self.run_archive("--skip-if-busy")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn("busy, next slot", done.stdout)
        self.assertEqual(self.summary(done)["batches"], ["0001", "0002"])

    PAUSING = ("systemctl stop", "systemctl start", "step ")

    def test_skip_if_idle_ends_a_run_with_nothing_to_archive_before_it_pauses_anything(self):
        # #2131: on 24 Nov 2026 a run held the pause for 45 minutes and archived nothing.
        (self.root / "left").write_text("0")
        invocation = "0123456789abcdef0123456789abcdef"
        done = self.run_archive("--skip-if-idle", FAKE_DRY_PROBE="1", INVOCATION_ID=invocation)
        self.assertEqual(done.returncode, 0, done.stderr)
        summary = self.summary(done)
        self.assertEqual((summary["skipped"], summary["eligible_left"], summary["journals"], summary["batches"]),
                         ("nothing to archive", 0, 15, []))
        log = self.log()
        self.assertFalse([line for line in log if line.startswith(self.PAUSING) or "--apply" in line], log)
        # Meanwhile the controller ticks, the archive lock is free and the run counts as queued.
        self.assertEqual([line for line in log if line.startswith("dry run")],
                         [f"dry run: archive lock free, queued {invocation}, timer active"])
        self.assertEqual(list(Path(f"{self.root / 'lock'}.queued.d").iterdir()), [])
        self.assertEqual(list(self.root.glob("archive/batches/*")), [])
        # Monitoring reads this to leave the run out of the pauses (feed_collect.archive_runs).
        self.assertEqual([path.name for path in Path(f"{self.root / 'lock'}.no-pause.d").iterdir()], [invocation])

    def test_skip_if_idle_runs_as_usual_when_there_is_work(self):
        done = self.run_archive("--skip-if-idle")
        self.assertEqual(done.returncode, 0, done.stderr)
        summary = self.summary(done)
        self.assertEqual((summary["batches"], summary["pages"]), (["0001", "0002"], 10))
        self.assertNotIn("skipped", summary)
        log = self.log()
        dry = next(i for i, line in enumerate(log) if line.startswith("tool dispatch") and "--apply" not in line)
        self.assertLess(dry, log.index("systemctl stop usnm-boinc-priority-controller@main.timer"))

    def test_skip_if_idle_trusts_only_a_complete_answer_of_nothing(self):
        (self.root / "left").write_text("0")
        cases = ({"FAKE_RESUME": '{"batch": "0003", "pages": 5, "jobs": 5}'},
                 {"FAKE_DRY_PAGES": "{}"}, {"FAKE_DRY_PAGES": '{"pages": {"eligible": null}}'},
                 {"FAKE_DRY_PAGES": '{"pages": {"eligible": "0"}}'}, {"FAKE_DRY_PAGES": '{"pages": {"eligible": 3}}'},
                 # The journals and the state disagree, or no check came back: dispatch --apply
                 # refuses these, so the run must reach it.
                 {"FAKE_DRY_CHECK": '{"before": null, "after": null, "unchanged": false, "error": "another plan"}'},
                 {"FAKE_DRY_CHECK": '{"before": 2, "after": 1, "unchanged": false, "error": null}'},
                 {"FAKE_DRY_CHECK": '{"before": 1, "after": 1, "unchanged": true, "error": "another plan"}'},
                 {"FAKE_DRY_CHECK": '{"before": 1, "after": 1, "unchanged": true}'},
                 {"FAKE_DRY_CHECK": "null"},
                 {"FAKE_DRY_ONCE": "fail"}, {"FAKE_DRY_ONCE": "sleep", "USNM_HELD_ARCHIVE_IDLE_CHECK_SECS": "1"})
        for env in cases:
            with self.subTest(env=env):
                (self.root / "log").unlink(missing_ok=True)
                (self.root / "dry-once").unlink(missing_ok=True)
                done = self.run_archive("--skip-if-idle", **env)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertNotIn("nothing to archive", done.stdout)
                self.assertIn("systemctl stop usnm-boinc-priority-controller@main.timer", self.log())
                self.assertEqual("FAKE_DRY_ONCE" in env, "running as without it" in done.stderr)
                self.assertEqual((self.root / "timer").read_text().strip(), "active")

    def test_skip_if_idle_still_bridges_a_batch_dispatched_earlier(self):
        self.assertEqual(self.run_archive(FAKE_BRIDGE_FAILS="1").returncode, 1)
        (self.root / "left").write_text("0")
        (self.root / "log").unlink()
        done = self.run_archive("--skip-if-idle")
        self.assertEqual(done.returncode, 0, done.stderr)
        log = self.log()
        self.assertTrue((self.root / "archive/batches/0001/receipts/bridge.json").is_file())
        # No dry run before the pause: the batch is work whatever it would say.
        self.assertEqual(log[0], "systemctl is-active usnm-boinc-priority-controller@main.timer")
        self.assertNotIn("skipped", self.summary(done))

    def test_without_skip_if_idle_an_idle_run_still_pauses(self):
        (self.root / "left").write_text("0")
        done = self.run_archive()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("systemctl stop usnm-boinc-priority-controller@main.timer", self.log())

    def test_a_stop_during_the_skip_if_idle_dry_run_ends_it_and_pauses_nothing(self):
        (self.root / "left").write_text("0")
        root = self.root
        environment = {**os.environ, "PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}",
                       "FAKE_LOG": str(root / "log"), "FAKE_TIMER": str(root / "timer"),
                       "FAKE_LEFT": str(root / "left"), "USNM_HELD_ARCHIVE_LOCK": str(root / "lock"),
                       "FAKE_DRY_ONCE": "sleep", "INVOCATION_ID": "0123456789abcdef0123456789abcdef"}
        run = subprocess.Popen(
            ["bash", str(SCRIPT), "--config", str(root / "config.json"), "--state-dir", str(root / "state"),
             "--archive-dir", str(root / "archive"), "--tool", str(root / "tool.py"), "--skip-if-idle"],
            env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(100):
            if (root / "dry-once").exists():
                break
            time.sleep(0.05)
        self.assertTrue((root / "dry-once").exists(), "the dry run never started")
        started = time.monotonic()
        run.send_signal(signal.SIGTERM)
        run.communicate(timeout=20)
        self.assertEqual(run.returncode, 143)
        self.assertLess(time.monotonic() - started, 10)
        self.assertFalse([line for line in self.log() if line.startswith(self.PAUSING)])
        self.assertEqual(list(Path(f"{root / 'lock'}.queued.d").iterdir()), [])
        self.assertTrue(subprocess.run(["flock", "-n", f"{root / 'lock'}.run", "true"]).returncode == 0)

    def test_a_stop_while_waiting_for_the_archive_lock_ends_the_waiter_too(self):
        lock = self.root / "lock"
        holder = self.hold_lock(f"{lock}.run")
        root = self.root
        environment = {**os.environ, "PATH": f"{root / 'bin'}{os.pathsep}{os.environ['PATH']}",
                       "FAKE_LOG": str(root / "log"), "FAKE_TIMER": str(root / "timer"),
                       "FAKE_LEFT": str(root / "left"), "USNM_HELD_ARCHIVE_LOCK": str(lock)}
        run = subprocess.Popen(
            ["bash", str(SCRIPT), "--config", str(root / "config.json"), "--state-dir", str(root / "state"),
             "--archive-dir", str(root / "archive"), "--tool", str(root / "tool.py"), "--lock-wait-mins", "5"],
            env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(run.kill)
        waiters = []
        for _ in range(200):
            waiters = subprocess.run(["pgrep", "-x", "-P", str(run.pid), "flock"], capture_output=True, text=True).stdout.split()
            if waiters:
                break
            time.sleep(0.05)
        self.assertTrue(waiters, "the run never started waiting")
        run.send_signal(signal.SIGTERM)
        out, _ = run.communicate(timeout=20)
        self.assertEqual(run.returncode, 143)
        self.assertIn('"waiting": true', out)
        time.sleep(0.2)
        for pid in waiters:
            self.assertFalse(Path(f"/proc/{pid}").exists(), f"the flock waiter {pid} is still alive")
        self.assertNotIn("systemctl stop", "\n".join(self.log()) if (self.root / "log").exists() else "")

    def test_the_wait_for_the_archive_lock_times_out_without_pausing_the_controller(self):
        lock = self.root / "lock"
        holder = self.hold_lock(f"{lock}")
        started = time.monotonic()
        done = self.run_archive("--lock-wait-mins", "1", USNM_HELD_ARCHIVE_LOCK_WAIT_SECS="1")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("another held-page archive is running", done.stderr)
        self.assertLess(time.monotonic() - started, 20)
        self.assertNotIn("systemctl stop", "\n".join(self.log()) if (self.root / "log").exists() else "")

    def test_the_budget_starts_once_the_locks_are_held(self):
        lock = self.root / "lock"
        holder = self.hold_lock(f"{lock}.run")
        # A 1 minute budget the 2 second wait does not touch: both batches still run.
        run = self.start_archive("--lock-wait-mins", "1", "--max-minutes", "1", "--batch-mins", "0")
        head = self.wait_for_output(run, '"waiting": true')
        time.sleep(2)
        self.end_group(holder)
        done = self.finish(run, head)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.summary(done)["batches"], ["0001", "0002"])

    LOCK_WAIT = "step -- --env prod --target archive --step lock-wait --var ARCHIVE_LOCK_WAIT_MINS="

    def test_bridge_lock_wait_asks_the_host_before_the_pause_and_shortens_the_wait_under_it(self):
        # #2118: the bridge step's wait for the host's locks happens with the controller ticking.
        invocation = "0123456789abcdef0123456789abcdef"
        done = self.run_archive("--bridge-lock-wait-mins", "2", INVOCATION_ID=invocation)
        self.assertEqual(done.returncode, 0, done.stderr)
        log = self.log()
        # --wait-mins 1 bounds the wait; the step itself gets a minute more.
        self.assertEqual(log.count(self.LOCK_WAIT + "1 --wait-mins 2"), 1, log)
        asked = log.index(self.LOCK_WAIT + "1 --wait-mins 2")
        # Nothing is paused or held meanwhile, and the plans' ticks see a queued run.
        self.assertEqual(log[asked + 1], f"lock-wait: timer active, archive lock free, gap file absent, queued {invocation}")
        self.assertLess(asked, log.index(self.STOP), log)
        bridges = [line for line in log if line.startswith("step ") and "--step bridge" in line]
        self.assertEqual(bridges, [f"step -- --env prod --target archive --step bridge --var ARCHIVE_BATCH={n} "
                                   "--var ARCHIVE_LOCK_WAIT_MINS=2 --wait-mins 1" for n in ("0001", "0002")])
        self.assertIn('"boinc_held_archive_bridge_lock_wait", "free": true', done.stdout)
        self.assertEqual(self.summary(done)["batches"], ["0001", "0002"])
        self.assertEqual(list(Path(f"{self.root / 'lock'}.queued.d").iterdir()), [])

    def test_bridge_lock_wait_is_at_most_the_tools_thirty_minutes(self):
        done = self.run_archive("--bridge-lock-wait-mins", "1", "--wait-mins", "60", "--max-batches", "1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(self.LOCK_WAIT + "30 --wait-mins 31", self.log())
        refused = self.run_archive("--bridge-lock-wait-mins", "31")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("--bridge-lock-wait-mins is at most 30", refused.stderr)

    def test_bridge_lock_wait_is_off_by_default(self):
        done = self.run_archive()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse([line for line in self.log() if "lock-wait" in line or "ARCHIVE_LOCK_WAIT_MINS" in line])
        self.assertNotIn("boinc_held_archive_bridge_lock_wait", done.stdout)

    def test_bridge_locks_that_stay_held_fail_the_run_with_nothing_paused(self):
        # Also what an older step script or archive tool on the BOINC host answers.
        done = self.run_archive("--bridge-lock-wait-mins", "2", FAKE_LOCK_WAIT_FAILS="1")
        self.assertEqual(done.returncode, 1)
        self.assertIn("nothing was paused", done.stderr)
        self.assertIn("boinc_held_archive_failure", done.stdout)
        self.assertIn('"boinc_held_archive_bridge_lock_wait", "free": false', done.stdout)
        self.assertFalse([line for line in self.log() if line.startswith(("tool", "systemctl stop", "systemctl start"))],
                         self.log())
        self.assertEqual((self.root / "timer").read_text().strip(), "active")
        self.assertEqual(subprocess.run(["flock", "-n", str(self.root / "lock"), "true"]).returncode, 0)

    def test_bridge_lock_wait_is_asked_again_in_each_gap_with_the_controller_started(self):
        (self.root / "left").write_text("5")
        done = self.run_archive("--bridge-lock-wait-mins", "2", "--max-batches", "2", "--gap-mins", "1",
                                USNM_HELD_ARCHIVE_TICK_START_SECS="1")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.summary(done)["batches"], ["0001", "0002"])
        log = self.log()
        asked = [i for i, line in enumerate(log) if line.startswith(self.LOCK_WAIT)]
        stops = [i for i, line in enumerate(log) if line == self.STOP]
        self.assertEqual((len(asked), len(stops)), (2, 2), log)
        for n in range(2):
            self.assertLess(asked[n], stops[n], log)
        # The second comes after the gap started the controller, with the archive lock let go.
        started = log.index("systemctl start --no-block usnm-boinc-priority-controller@main.service")
        self.assertLess(stops[0], started, log)
        self.assertLess(started, asked[1], log)
        self.assertEqual(log[asked[1] + 1], "lock-wait: timer active, archive lock free, gap file present, queued ")

    def test_bridge_locks_held_through_a_gap_fail_the_run_with_the_controller_running(self):
        (self.root / "left").write_text("5")
        flag = self.root / "fail-later"
        (self.root / "step.py").write_text(FAKE_STEP.replace(
            'os.environ.get("FAKE_LOCK_WAIT_FAILS")', f'os.path.exists({str(flag)!r})'))
        # The first wait answers; the flag is set by the first bridge, so the gap's wait is refused.
        (self.root / "step.py").write_text((self.root / "step.py").read_text().replace(
            "assert sorted(files)", f"open({str(flag)!r}, 'w').close()\nassert sorted(files)"))
        done = self.run_archive("--bridge-lock-wait-mins", "2", "--max-batches", "2", "--gap-mins", "1",
                                USNM_HELD_ARCHIVE_TICK_START_SECS="1")
        self.assertEqual(done.returncode, 1)
        self.assertIn("nothing was paused", done.stderr)
        log = self.log()
        self.assertEqual(log.count(self.STOP), 1, log)
        self.assertEqual(len([line for line in log if "--step bridge" in line]), 1, log)
        self.assertEqual((self.root / "timer").read_text().strip(), "active")
        self.assertFalse(Path(f"{self.root / 'lock'}.gap").exists())

    def test_bridge_lock_wait_is_not_asked_when_an_operator_has_paused_the_controller(self):
        (self.root / "timer").write_text("inactive\n")
        done = self.run_archive("--bridge-lock-wait-mins", "2")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("an operator has paused the controller", done.stdout)
        self.assertFalse([line for line in self.log() if line.startswith(("tool", "step", "systemctl stop"))])

    def test_a_stop_during_the_bridge_lock_wait_ends_it_and_pauses_nothing(self):
        run = self.start_archive("--bridge-lock-wait-mins", "2", FAKE_LOCK_WAIT_SLEEP="30")
        for _ in range(400):
            if (self.root / "log").exists() and any(line.startswith("lock-wait:") for line in self.log()):
                break
            time.sleep(0.05)
        else:
            self.fail("the run never asked the host")
        started = time.monotonic()
        run.send_signal(signal.SIGTERM)
        out, _ = run.communicate(timeout=20)
        self.assertEqual(run.returncode, 143)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual(subprocess.run(["pgrep", "-f", str(self.root / "step.py")], capture_output=True).returncode, 1)
        self.assertNotIn("systemctl stop", "\n".join(self.log()))
        self.assertEqual((self.root / "timer").read_text().strip(), "active")

    def test_the_bridge_lock_wait_counts_toward_the_budget(self):
        # A 2 minute budget and batches expected to take none of it: the 2 s wait still leaves room.
        done = self.run_archive("--bridge-lock-wait-mins", "2", "--max-minutes", "2", "--batch-mins", "0",
                                FAKE_LOCK_WAIT_SLEEP="2")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(self.summary(done)["batches"], ["0001", "0002"])
        waited = json.loads([line for line in done.stdout.splitlines() if "bridge_lock_wait" in line][0])
        self.assertGreaterEqual(waited["waited_seconds"], 1)
        self.assertEqual(waited["wait_mins"], 1)

    def test_under_a_minute_of_budget_asks_the_host_for_one_try_without_a_wait(self):
        # 30 s of a 1 minute budget are left: 0 whole minutes, so the host tries the locks once
        # (it is not asked to wait a minute the budget does not have).
        done = self.run_archive("--bridge-lock-wait-mins", "2", "--max-minutes", "1", "--batch-mins", "0",
                                **self.controlled_clock(30))
        self.assertEqual(done.returncode, 0, done.stderr)
        log = self.log()
        self.assertEqual(log.count(self.LOCK_WAIT + "0 --wait-mins 1"), 1, log)
        self.assertEqual(self.summary(done)["batches"], ["0001", "0002"])
        # Under the pause the bridge steps keep the option's own value.
        bridges = [line for line in log if "--step bridge" in line]
        self.assertTrue(bridges and all("ARCHIVE_LOCK_WAIT_MINS=2" in line for line in bridges), log)

    def test_time_queued_behind_another_archive_does_not_shorten_the_bridge_lock_wait(self):
        lock = self.root / "lock"
        holder = self.hold_lock(f"{lock}.run")
        run = self.start_archive("--lock-wait-mins", "1", "--bridge-lock-wait-mins", "2", "--wait-mins", "2",
                                 "--max-minutes", "2", "--batch-mins", "0", **self.controlled_clock(0))
        head = self.wait_for_output(run, '"waiting": true')
        self.move_clock(4)  # in the queue
        self.end_group(holder)
        done = self.finish(run, head)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn('"waiting": false, "waited_seconds": 4}', head + done.stdout)
        # The run's budget has not started: the whole 2 minutes, not what the queue left of them.
        log = self.log()
        self.assertEqual(log.count(self.LOCK_WAIT + "2 --wait-mins 3"), 1, log)
        self.assertEqual(self.summary(done)["batches"], ["0001", "0002"])

    def test_a_bridge_lock_wait_that_uses_the_budget_up_before_the_first_pause_ends_the_run_unpaused(self):
        invocation = "0123456789abcdef0123456789abcdef"
        # 2 s of the budget are left and the host answers after 3.
        done = self.run_archive("--bridge-lock-wait-mins", "2", "--max-minutes", "1", "--batch-mins", "0",
                                FAKE_LOCK_WAIT_SLEEP="3", INVOCATION_ID=invocation, **self.controlled_clock(58))
        self.assertEqual(done.returncode, 0, done.stderr)
        summary = self.summary(done)
        self.assertEqual((summary["batches"], summary["budget_ended"]), ([], True))
        self.assertIn("used up --max-minutes", summary["skipped"])
        log = "\n".join(self.log())
        self.assertNotIn("systemctl stop", log)
        self.assertNotIn("--step bridge", log)
        self.assertEqual((self.root / "timer").read_text().strip(), "active")
        # Monitoring does not count the run as a pause, and no queued marker is left.
        self.assertTrue((Path(f"{self.root / 'lock'}.no-pause.d") / invocation).exists())
        self.assertEqual(os.listdir(f"{self.root / 'lock'}.queued.d"), [])

    def test_a_bridge_lock_wait_that_uses_the_budget_up_in_a_gap_ends_the_run_without_pausing_again(self):
        (self.root / "left").write_text("5")
        # 12 s of the budget are left at the start; the host answers at once before the first pause
        # and after 12 s in the gap, past the minute.
        done = self.run_archive("--bridge-lock-wait-mins", "2", "--max-batches", "5", "--max-minutes", "1",
                                "--gap-mins", "1", "--batch-mins", "0", FAKE_LOCK_WAIT_GAP_SLEEP="12",
                                USNM_HELD_ARCHIVE_TICK_START_SECS="1", **self.controlled_clock(48))
        self.assertEqual(done.returncode, 0, done.stderr)
        summary = self.summary(done)
        self.assertEqual((summary["batches"], summary["budget_ended"]), (["0001"], True))
        log = self.log()
        self.assertEqual(len([line for line in log if line.startswith(self.LOCK_WAIT)]), 2, log)
        self.assertEqual(log.count(self.STOP), 1, log)
        self.assertEqual((self.root / "timer").read_text().strip(), "active")
        self.assertFalse(Path(f"{self.root / 'lock'}.gap").exists())

if __name__ == "__main__":
    unittest.main()
