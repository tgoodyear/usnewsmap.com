#!/usr/bin/env python3
"""Check that a real Linux docker_wrapper with a real Podman stops all work when BOINC says so (#2796).

    check_wrapper_suspend.py --wrapper W --expect paused|frozen|killed [--runtime crun|runc] --work EMPTY_DIR

A volunteer who suspends BOINC, or quits it, must get the CPU back at once. The script stands in for
the client and runs a small container that keeps starting processes that use the CPU, as the OCR
worker does with Tesseract. It looks at the processes themselves, not only at what Podman says:
after each message none may use CPU time, and none may start.

--expect says how this computer lets the wrapper stop the work, so a run that didn't meet the
condition it was meant for fails:

paused  Podman pauses the container (a user with a systemd session).
frozen  Podman can't, so the wrapper stops the processes. That is the packaged Linux BOINC service:
        sudo systemd-run --wait --pipe -p User=boinc -p ProtectControlGroups=true ...
killed  neither works, so the wrapper kills the container and starts it again later. For this
        `podman inspect` doesn't give the process ids, as if Podman were a client of another machine.

The container has the options of a real task. Where Podman can pause it they must hold, except the
CPU limit in a session that systemd gives no `cpu` controller. Without a cgroup, crun ignores them and runc refuses to start the container, and the wrapper must then start
it without them (#2748). --runtime picks one of the two instead of Podman's default. The security
options must hold everywhere.

Only one run at a time for each user. Nothing is fetched from or reported to the project.
"""
import argparse
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_old_podman  # noqa: E402
from check_old_podman import CHANNEL, CONTROL, Task, container, podman  # noqa: E402

BASE = "ghcr.io/tgoodyear/mirror/debian:bookworm-slim@sha256:7c7b2c966bc9ee8cedfeef67e0e279108992c77681fa595db4a9d65c06ccc587"
MARK = f"usnm-suspend-check-{os.getuid()}."
APP_STATUS = 5  # app_status in BOINC's SHARED_MEM
# Each turn is a new process, and writes a checkpoint and the CPU time used so far. The file `finish`
# ends it, with `long` a turn doesn't end, and with `slow` it rests between turns.
BUSY = (f': {MARK}; echo run >> runs; n=$(cat turns 2>/dev/null || echo 0); '
        f'while [ ! -e finish ]; do sh -c ": {MARK}; i=0; while [ \\$i -lt 300000 ] || [ -e long ]; do i=\\$((i+1)); done"; '
        'n=$((n+1)); echo $n > turns; times > used.new; mv used.new used; [ ! -e slow ] || sleep 1; done')
JOB = ('workdir = "/work"\ncreate_args = "--network=none --read-only --cap-drop=ALL --cap-add=DAC_OVERRIDE --security-opt=no-new-privileges '
       '--cpus=1 --memory=1536m --memory-swap=1536m --pids-limit=64 --tmpfs=/tmp:rw,size=512m"\n')
LIMITS = {"cpu.max": "100000 100000", "memory.max": str(1536 << 20), "memory.swap.max": "0", "pids.max": "64"}
NO_LIMITS = "no CPU, memory or process limit is possible here"
NO_CPU_LIMIT = "no CPU limit is possible here"
QUIET_SECS = 12  # longer than the 10 s between the wrapper's looks at the container


def processes():
    """The state and CPU time of each of the container's processes, by process id."""
    found = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            command = (entry / "cmdline").read_bytes().split(b"\0")
            stat = (entry / "stat").read_text().rpartition(")")[2].split()
        except OSError:
            continue
        if command[0] == b"sh" and MARK.encode() in b" ".join(command):
            found[int(entry.name)] = (stat[0], int(stat[11]) + int(stat[12]))
    return found


def limits(pid):
    """The limits on a process, each from the nearest cgroup that sets one."""
    path = Path(f"/proc/{pid}/cgroup").read_text().strip().rpartition("::")[2]
    found = {}
    for folder in (Path("/sys/fs/cgroup" + path), *Path("/sys/fs/cgroup" + path).parents):
        for name in LIMITS:
            file = folder / name
            if name not in found and file.exists() and not (value := file.read_text().strip()).startswith("max"):
                found[name] = value
    return found


def session_has_cpu_controller():
    """Whether systemd lets this user's session limit the CPU, which some distributions don't."""
    uid = os.getuid()
    session = Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service")
    return "cpu" in (session / "cgroup.controllers").read_text().split()


def podman_stand_in(folder, hide_process_ids, runtime):
    """Put a podman first on the PATH, for the wrapper, that runs the real one.

    It can hide the process ids of a container. Files beside it hold a pattern for a command's arguments:
    hold        holds up one such command for 5 s before it runs: renames the file to `held` and waits.
    hold-after  the same, but the command has done its work by then.
    broken      all such commands fail.
    mend        Podman works again right after the next kill that fails.
    """
    folder.mkdir(parents=True)
    stand_in = folder / "podman"
    real = shlex.quote(shutil.which("podman")) + (f" --runtime {runtime}" if runtime else "")
    check_old_podman.PODMAN_COMMAND = shutil.which("podman")
    hide = 'case "$*" in *State.ConmonPid*) echo "no process ids here" >&2; exit 125;; esac' if hide_process_ids else ":"
    stand_in.write_text(f"""#!/bin/sh
{hide}
matches() {{ [ -e {folder}/$1 ] && echo "$command" | grep -q -e "$(cat {folder}/$1)"; }}
command=$*
if matches broken; then
  if [ "$1" = kill ] && [ -e {folder}/mend ]; then rm {folder}/broken {folder}/mend; fi
  echo "Error: broken for the check" >&2; exit 125
fi
if matches hold; then mv {folder}/hold {folder}/held; sleep 5; fi
if matches hold-after; then
  {real} "$@"
  mv {folder}/hold-after {folder}/held; sleep 5; exit
fi
exec {real} "$@"
""")
    stand_in.chmod(0o755)
    os.environ["PATH"] = f"{folder}:{os.environ['PATH']}"


class Scenario:
    def __init__(self, a, name, failed):
        self.name, self.expect, self.failed, self.bin = name, a.expect, failed, a.work / "bin"
        self.runtime = a.runtime
        work = a.work / name
        inputs = work / "inputs"
        inputs.mkdir(parents=True)
        script = BUSY.replace("\\", "\\\\").replace('"', '\\"')
        (inputs / "Dockerfile").write_text(f'FROM {BASE}\nWORKDIR /work\nCMD ["sh", "-c", "{script}"]\n')
        (inputs / "job.toml").write_text(JOB)
        (inputs / "none").write_text("")
        self.task = Task(SimpleNamespace(work=work, wrapper=a.wrapper, dockerfile=inputs / "Dockerfile",
                                         job_toml=inputs / "job.toml", pages=inputs / "none", bundle=inputs / "none"),
                         a.version)

    def check(self, ok, what):
        print("ok  " if ok else "FAIL", f"{self.name}: {what}", flush=True)
        if not ok:
            self.failed.append(f"{self.name}: {what}")

    def lines(self, name):
        path = self.task.dir / name
        return path.read_text().split() if path.exists() else []

    def works(self, what="the container works"):
        before = self.lines("turns")
        self.check(self.task.wait(lambda: self.lines("turns") != before and processes(), 300), what)

    def has_its_options(self):
        """The security options, and the limits of a real task where they are possible."""
        runtime = podman("inspect", "--format", "{{.OCIRuntime}}", container().split("|")[0])
        self.check(not self.runtime or Path(runtime).name == self.runtime, f"the container runs with {runtime}")
        pid = min(processes())
        status = dict(line.split(":", 1) for line in Path(f"/proc/{pid}/status").read_text().splitlines())
        self.check(int(status["CapBnd"], 16) == 1 << 1 and status["NoNewPrivs"].strip() == "1",
                   "it has only the DAC_OVERRIDE capability and can't get more")
        mounts = {}
        for line in Path(f"/proc/{pid}/mountinfo").read_text().splitlines():
            before, after = line.split(" - ")
            mounts[before.split()[4]] = (before.split()[5].split(","), after.split()[0], after.split()[2])
        self.check("ro" in mounts["/"][0], "its root filesystem is read-only")
        tmp = mounts.get("/tmp", ((), "", ""))
        self.check(tmp[1] == "tmpfs" and "size=524288k" in tmp[2].split(","), "/tmp is a tmpfs of 512 MiB")
        interfaces = {line.split(":")[0].strip() for line in Path(f"/proc/{pid}/net/dev").read_text().splitlines()[2:]}
        self.check(interfaces == {"lo"}, f"it has no network: {interfaces}")
        log = (self.task.dir / "stderr.txt").read_text()
        dropped = NO_LIMITS in log
        if self.expect == "paused":
            found, possible = limits(pid), dict(LIMITS)
            has_cpu = session_has_cpu_controller()
            if not has_cpu:
                # What is left to find is a limit of the user's own slice, not the container's.
                del possible["cpu.max"]
                found.pop("cpu.max", None)
            self.check(found == possible and not dropped, f"it has all the limits possible here: {found}")
            self.check((NO_CPU_LIMIT in log) != has_cpu, "the CPU limit is left out only without the cpu controller")
        else:
            self.check(dropped == (Path(runtime).name == "runc"), "limits are left out only for runc, which refuses them")

    def reported(self, seconds=40):
        """The CPU time and memory in the wrapper's next message to the client."""
        at = APP_STATUS * CHANNEL
        self.task.shared[at] = 0
        self.check(self.task.wait(lambda: self.task.shared[at], seconds), "the wrapper reports the use")
        message = bytes(self.task.shared[at + 1:at + CHANNEL]).split(b"\0")[0].decode()
        return [float(re.search(f"<{name}>([^<]+)<", message)[1]) for name in ("current_cpu_time", "wss")]

    def used(self):
        """The container's CPU time by its own shell: for itself and for its children, user and system."""
        return sum(60 * int(m) + float(s) for m, s in re.findall(r"(\d+)m([\d.]+)s", (self.task.dir / "used").read_text()))

    def send(self, message):
        self.task.send(CONTROL, f"<{message}/>")

    def is_stopped(self, after, seconds=30, heartbeat=True):
        """Within `seconds` all processes have stopped, as expected here, and they stay that way."""
        def stopped():
            now = processes()
            if self.expect == "paused":
                return "paused" in container().lower()
            if self.expect == "frozen":
                return bool(now) and all(state == "T" for state, _ in now.values())
            return not now and "Exited" in container()

        wait = self.task.wait if heartbeat else self.wait_silently
        self.check(wait(stopped, seconds), f"{after}: the container is {self.expect}")
        wait(lambda: False, 2)  # the kernel may still be freezing the last process of a paused container
        before = processes(), self.lines("turns")
        wait(lambda: False, QUIET_SECS)
        now = processes(), self.lines("turns")
        self.check(now == before and stopped(), f"{after}: no CPU use and no new process")
        if self.expect == "killed":
            self.check((self.task.dir / "usnm_wrapper_suspended").exists(), "the worker can tell why it was killed")
        if now != before:
            print(f"     before {before}\n     after  {now}", flush=True)

    @staticmethod
    def wait_silently(until, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if until():
                return True
            time.sleep(1)
        return False

    def exits(self, seconds=60, heartbeat=True):
        wait = self.task.wait if heartbeat else self.wait_silently
        self.check(wait(self.task.exited, seconds), "the wrapper exits")
        self.check(not (self.task.dir / "boinc_finish_called").exists(), "the task isn't finished")

    def start_again(self):
        self.task.stop()
        self.task.shared[:] = bytes(len(self.task.shared))
        self.task.start()

    def finishes(self, runs=None):
        (self.task.dir / "finish").touch()
        self.check(self.task.wait(self.task.exited, 60), "the wrapper finishes")
        finish = self.task.dir / "boinc_finish_called"
        self.check(finish.exists() and finish.read_text().split()[0] == "0", "the task finishes with 0")
        self.is_gone()
        if runs is None:
            runs = 1
        if self.expect != "killed":
            self.check(len(self.lines("runs")) == runs, f"the container ran {runs} time(s), so no work was lost")

    def is_gone(self):
        self.check(self.task.wait(lambda: not processes() and not container(), 30), "the container is gone")

    def clean_up(self):
        for name in ("hold", "hold-after", "broken", "mend"):
            (self.bin / name).unlink(missing_ok=True)
        self.task.stop()
        left = container()
        if left:
            podman("rm", "--force", left.split("|")[0])
        log = self.task.dir / "stderr.txt"
        print("\n".join(f"     | {line}" for line in (log.read_text() if log.exists() else "").splitlines()), flush=True)


def suspend(s):
    s.task.start()
    s.works()
    s.has_its_options()
    for turn in ("suspend", "second suspend"):
        s.send("suspend")
        s.is_stopped(turn)
        s.check(not s.task.exited(), "the wrapper stays")
        s.send("resume")
        s.works(f"the container works again after the {turn}")
    s.finishes()


def usage(s):
    """What the client is told is what the container used, not what all of the service did."""
    s.task.start()
    s.works()
    (s.task.dir / "slow").touch()
    other = subprocess.Popen([sys.executable, "-c", "while True: pass"])  # another task of this service
    try:
        start, (first, _) = s.used(), s.reported()
        s.task.wait(lambda: False, 40)
        # The client looks every 10 seconds, and takes what isn't reported by then for other programs' use.
        since = time.monotonic()
        for _ in range(8):
            cpu, wss = s.reported()
        took = time.monotonic() - since
        s.check(took < 18, f"a report comes about every second: 8 in {took:.1f} s")
        if s.expect == "killed":
            s.check(wss == 1e8 and cpu - first >= 30, f"one busy CPU is assumed: {cpu - first:.1f} s, {wss:.0f} bytes")
        else:
            used = s.used()
            s.check(abs(cpu - used) < 3, f"the CPU time is the container's: {cpu:.1f} s, it used {used:.1f} s")
            s.check(used - start > 1, "the container worked meanwhile")
            s.check(1e5 < wss < 5e7, f"the memory is the container's: {wss:.0f} bytes")
            # The next wrapper reports only its own time, as the client adds what it had before.
            s.send("quit")
            s.exits()
            before = s.used()
            s.start_again()
            s.reported()
            cpu, _ = s.reported()
            extra = s.used() - before
            s.check(0 < cpu < extra + 3, f"a new wrapper doesn't report it again: {cpu:.1f} s, {extra:.1f} s more used")
    finally:
        other.kill()
        other.wait()
    (s.task.dir / "slow").unlink()
    s.works()
    s.finishes()


def suspend_before_start(s):
    s.task.start()
    s.send("suspend")
    s.check(s.task.wait(lambda: "Created" in container(), 300), "the container is created")
    s.task.wait(lambda: False, QUIET_SECS)
    s.check("Created" in container() and not s.lines("runs"), "it isn't started while suspended")
    s.send("resume")
    s.works("it starts on resume")
    s.finishes()


def quit_(s):
    s.task.start()
    s.works()
    s.send("quit")
    s.exits()
    s.is_stopped("quit")
    s.start_again()
    s.works("the container works after a restart of the client")
    s.finishes()


def quit_while_suspended(s):
    s.task.start()
    s.works()
    s.send("suspend")
    s.is_stopped("suspend")
    s.send("quit")
    s.exits()
    s.is_stopped("quit")
    s.start_again()
    s.works("the container works after a restart of the client")
    s.finishes()


def client_dies(s):
    s.task.start()
    s.works()
    s.exits(90, heartbeat=False)
    s.is_stopped("no heartbeat", heartbeat=False)
    s.start_again()
    s.works("the container works after a restart of the client")
    s.finishes()


def signal_(s):
    s.task.start()
    s.works()
    s.task.wrapper.send_signal(signal.SIGTERM)
    s.exits()
    s.is_stopped("SIGTERM")
    s.start_again()
    s.works("the container works after a restart of the client")
    s.finishes()


def tell_podman(s, what, pattern):
    """See podman_stand_in."""
    (s.bin / "held").unlink(missing_ok=True)
    (s.bin / "new").write_text(pattern)
    (s.bin / "new").rename(s.bin / what)


def mend_podman(s):
    """Not in the middle of an attempt to stop the container, or a later way than the expected one may work."""
    (s.bin / "mend").touch()
    s.check(s.task.wait(lambda: not (s.bin / "broken").exists(), 90), "the wrapper keeps trying")


def signal_all(s):
    """The signal reaches the wrapper and the Podman command it waits for, as when a service stops."""
    children = Path(f"/proc/{s.task.wrapper.pid}/task/{s.task.wrapper.pid}/children").read_text().split()
    s.task.wrapper.send_signal(signal.SIGTERM)
    for child in children:
        os.kill(int(child), signal.SIGTERM)


def signal_during_command(s):
    s.task.start()
    s.works()
    tell_podman(s, "hold", "^ps ")
    s.check(s.task.wait((s.bin / "held").exists, 60), "the wrapper looks at the container")
    signal_all(s)
    s.exits()
    s.is_stopped("SIGTERM")
    s.start_again()
    s.works("the container works after a restart of the client")
    s.finishes()


def signal_during_start(s):
    tell_podman(s, "hold", "^start ")
    s.task.start()
    s.check(s.task.wait((s.bin / "held").exists, 300), "the wrapper starts the container")
    s.task.wrapper.send_signal(signal.SIGTERM)
    s.exits()
    s.is_stopped("SIGTERM")
    s.start_again()
    s.works("the container works after a restart of the client")
    s.finishes()


def signal_during_resume(s):
    """The command has let the container carry on, but the signal makes it look failed."""
    s.task.start()
    s.works()
    s.send("suspend")
    s.is_stopped("suspend")
    # A freeze ends without a Podman command, so there the signal comes just before that.
    tell_podman(s, "hold-after", {"paused": "^unpause ", "frozen": "^inspect ", "killed": "^start "}[s.expect])
    s.send("resume")
    s.check(s.task.wait((s.bin / "held").exists, 60), "the wrapper resumes the container")
    signal_all(s)
    s.exits()
    s.is_stopped("SIGTERM")
    s.start_again()
    s.works("the container works after a restart of the client")
    s.finishes()


def suspend_before_takeover(s):
    """The client starts the wrapper again, and suspends the task before the wrapper has resumed it."""
    s.task.start()
    s.works()
    s.send("quit")
    s.exits()
    s.is_stopped("quit")
    turns = s.lines("turns")
    s.start_again()
    s.send("suspend")
    s.is_stopped("suspend")
    s.check(s.lines("turns") == turns, "the container did nothing in between")
    s.send("resume")
    s.works("it works on resume")
    s.finishes()


def broken_podman_at_suspend(s):
    """No way to stop the work helps for a while, nor does Podman tell its state. The task must survive."""
    s.task.start()
    s.works()
    for turn, message in ((1, "suspend"), (2, "resume")):
        tell_podman(s, "broken", ".")
        s.send(message)
        s.task.wait(lambda: False, 25)
        s.check(not s.task.exited(), f"the wrapper stays while Podman fails after the {message}")
        if turn == 1:
            mend_podman(s)
            s.is_stopped("suspend", 60)
        else:
            (s.bin / "broken").unlink()
            s.works("the container works after Podman does")
    # Resumed before it could be stopped: the work goes on.
    tell_podman(s, "broken", ".")
    s.send("suspend")
    s.task.wait(lambda: False, 15)
    s.send("resume")
    s.task.wait(lambda: False, 15)
    s.check(not s.task.exited(), "the wrapper stays")
    (s.bin / "broken").unlink()
    s.works("the container still works")
    s.send("suspend")
    s.is_stopped("last suspend")
    s.send("resume")
    s.works("the container works again")
    s.finishes()


def broken_podman_while_running(s):
    """The wrapper asks for the container's state every 10 s. Podman's failure must not end the task."""
    s.task.start()
    s.works()
    tell_podman(s, "broken", ".")
    s.task.wait(lambda: False, 25)
    s.check(not s.task.exited(), "the wrapper stays while Podman fails")
    (s.bin / "broken").unlink()
    s.works("the container still works")
    s.finishes()


def broken_podman_at_quit(s):
    s.task.start()
    s.works()
    tell_podman(s, "broken", ".")
    s.send("quit")
    s.task.wait(lambda: False, 25)
    s.check(not s.task.exited(), "the wrapper stays until the container has stopped")
    mend_podman(s)
    s.exits()
    s.is_stopped("quit")
    s.start_again()
    s.works("the container works after a restart of the client")
    s.finishes()


def broken_podman_at_abort(s):
    s.task.start()
    s.works()
    tell_podman(s, "broken", ".")
    s.send("abort")
    s.task.wait(lambda: False, 10)
    (s.bin / "broken").unlink()
    s.check(s.task.wait(s.task.exited, 60), "the wrapper exits")
    s.is_gone()


def abort_while_suspended_and_broken(s):
    s.task.start()
    s.works()
    s.send("suspend")
    s.is_stopped("suspend")
    tell_podman(s, "broken", ".")
    s.send("abort")
    s.task.wait(lambda: False, 10)
    (s.bin / "broken").unlink()
    s.check(s.task.wait(s.task.exited, 60), "the wrapper exits")
    s.is_gone()


def resume_fails(s):
    """Podman can't resume the container for a while. No work may be lost, and a suspend still holds."""
    s.task.start()
    s.works()
    s.send("suspend")
    s.is_stopped("suspend")
    for broken in (".", "^unpause \\|^start \\|^inspect "):
        tell_podman(s, "broken", broken)
        s.send("resume")
        s.task.wait(lambda: False, 8)
        s.check(not s.task.exited(), "the wrapper stays")
        s.send("suspend")
        tell_podman(s, "broken", "^unpause \\|^start ")
        s.is_stopped("suspend after a failed resume")
    s.send("resume")
    s.task.wait(lambda: False, 8)
    (s.bin / "broken").unlink()
    s.works("the container works after Podman does")
    if s.expect != "killed":  # there a new wrapper starts it anew, and the task fails if that does
        s.send("quit")
        s.exits()
        tell_podman(s, "broken", "^unpause \\|^start ")
        s.start_again()
        s.task.wait(lambda: False, 8)
        s.check(not s.task.exited(), "the new wrapper stays")
        (s.bin / "broken").unlink()
        s.works("the container works with the new wrapper")
    s.finishes()


def mark_is_removed_during_kill(s):
    """The worker removes the mark at each read, so also while Podman is about to kill it."""
    if s.expect != "killed":
        return
    s.task.start()
    s.works()
    tell_podman(s, "hold", "^kill ")
    s.send("suspend")
    s.check(s.task.wait((s.bin / "held").exists, 60), "the wrapper kills the container")
    (s.task.dir / "usnm_wrapper_suspended").unlink()
    s.is_stopped("suspend")  # looks for the mark
    s.send("resume")
    s.works("the container works again")
    s.finishes()


def signal_at_takeover(s):
    """A wrapper was killed, and the next one gets a signal while it looks at what that one left."""
    s.task.start()
    s.works()
    for send in (signal_all, lambda s: s.task.wrapper.send_signal(signal.SIGTERM)):
        s.task.stop()
        tell_podman(s, "hold", "^ps ")
        s.start_again()
        s.check(s.task.wait((s.bin / "held").exists, 60), "the new wrapper looks at the container")
        send(s)
        s.exits()
        s.is_stopped("SIGTERM")
        s.start_again()
        s.works("the container works after a restart of the client")
    s.finishes()


def broken_podman_at_takeover(s):
    """A wrapper was killed, and Podman fails when the next one asks it for the container."""
    s.task.start()
    s.works()
    tell_podman(s, "broken", ".")
    s.start_again()
    s.send("quit")
    s.task.wait(lambda: False, 15)
    s.check(not s.task.exited(), "the wrapper stays until the container has stopped")
    mend_podman(s)
    s.exits()
    s.is_stopped("quit")
    tell_podman(s, "broken", ".")
    s.start_again()
    s.task.wait(lambda: False, 15)
    s.check(not s.task.exited(), "the wrapper stays while Podman fails")
    (s.bin / "broken").unlink()
    s.works("the container works after Podman does")
    s.finishes()


def half_frozen_at_takeover(s):
    """A wrapper was killed when it had stopped only the first of the container's processes."""
    if s.expect != "frozen":
        return
    s.task.start()
    s.works()
    (s.task.dir / "long").touch()
    s.task.wait(lambda: False, 2)
    s.check(len(processes()) == 2, "a second process is at work")
    s.task.stop()
    first = int(podman("inspect", "--format", "{{.State.Pid}}", container().split("|")[0]))
    os.kill(first, signal.SIGSTOP)
    s.start_again()
    s.send("suspend")
    s.is_stopped("suspend")
    (s.task.dir / "long").unlink()
    s.send("resume")
    s.works("the container works on resume")
    s.finishes()


def wrapper_dies(s):
    """A killed wrapper can stop nothing. The next one must take over what it left."""
    s.task.start()
    s.works()
    s.start_again()
    s.works("the container works with the new wrapper")
    s.send("suspend")
    s.is_stopped("suspend")
    s.send("resume")
    s.works("the container works again")
    s.finishes(runs=2)


def service_stops(s):
    """The service is stopped, which kills the container too, and Podman doesn't notice."""
    s.task.start()
    s.works()
    # Where a wrapper that quits has to kill the container itself, Podman knows that it ended.
    for quits_first in (False,) if s.expect == "killed" else (True, False):
        if quits_first:
            s.send("quit")
            s.exits()
        left = processes()
        conmon = int(Path(f"/proc/{min(left)}/stat").read_text().rpartition(")")[2].split()[1])
        s.check(Path(f"/proc/{conmon}/comm").read_text().strip() == "conmon", "the container has a monitor")
        if not quits_first:
            s.task.wrapper.kill()
        # The monitor first, or it would record the end of the container
        for pid in (conmon, *left):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        s.check(s.task.wait(lambda: not processes(), 10), "the container's processes are dead")
        s.start_again()
        s.works("the container works after the service was stopped" + (" in order" if quits_first else ""))
    s.send("suspend")
    s.is_stopped("suspend")
    s.send("resume")
    s.works("the container works again")
    s.finishes(runs=3)


def abort(s):
    s.task.start()
    s.works()
    s.send("abort")
    s.check(s.task.wait(s.task.exited, 60), "the wrapper exits")
    s.is_gone()


def abort_while_suspended(s):
    s.task.start()
    s.works()
    s.send("suspend")
    s.is_stopped("suspend")
    s.send("abort")
    s.check(s.task.wait(s.task.exited, 60), "the wrapper exits")
    s.is_gone()


SCENARIOS = {f.__name__.strip("_"): f for f in (
    suspend, usage, suspend_before_start, quit_, quit_while_suspended, client_dies, signal_, signal_during_command,
    signal_during_start, signal_during_resume, suspend_before_takeover, broken_podman_at_suspend,
    broken_podman_while_running, broken_podman_at_quit, broken_podman_at_abort, abort_while_suspended_and_broken,
    resume_fails, mark_is_removed_during_kill, signal_at_takeover, broken_podman_at_takeover,
    half_frozen_at_takeover, wrapper_dies, service_stops, abort, abort_while_suspended)}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--wrapper", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--expect", choices=("paused", "frozen", "killed"), required=True)
    parser.add_argument("--runtime", choices=("crun", "runc"))
    parser.add_argument("--only", choices=SCENARIOS, action="append")
    a = parser.parse_args()
    a.work = a.work.resolve()
    if container() or processes():
        sys.exit("a container of an earlier check is still here")
    version = podman("--version")
    a.version = version.split()[-1]
    print(version, "uid", os.getuid(), flush=True)
    podman_stand_in(a.work / "bin", hide_process_ids=a.expect == "killed", runtime=a.runtime)
    failed = []
    for name in a.only or SCENARIOS:
        s = Scenario(a, name, failed)
        try:
            SCENARIOS[name](s)
        finally:
            s.clean_up()
    print(f"{len(failed)} failed", *failed, sep="\n  ", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
