#!/usr/bin/env python3
"""Check that a real Linux docker_wrapper with a real Podman stops all work when BOINC says so (#2796).

    check_wrapper_suspend.py --wrapper W --expect paused|frozen|killed --work EMPTY_DIR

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

Only one run at a time for each user. Nothing is fetched from or reported to the project.
"""
import argparse
import os
from pathlib import Path
import shlex
import shutil
import signal
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_old_podman import CONTROL, Task, container, podman  # noqa: E402

BASE = ("ghcr.io/tgoodyear/mirror/debian:bookworm-slim"
        "@sha256:7c7b2c966bc9ee8cedfeef67e0e279108992c77681fa595db4a9d65c06ccc587")
MARK = f"usnm-suspend-check-{os.getuid()}."
# Each turn is a new process, and writes a checkpoint. It ends when the file `finish` is there.
BUSY = (f': {MARK}; echo run >> runs; n=$(cat turns 2>/dev/null || echo 0); '
        f'while [ ! -e finish ]; do sh -c ": {MARK}; i=0; while [ \\$i -lt 300000 ]; do i=\\$((i+1)); done"; '
        'n=$((n+1)); echo $n > turns; done')
JOB = 'workdir = "/work"\ncreate_args = "--network=none --cap-drop=ALL --cap-add=DAC_OVERRIDE --security-opt=no-new-privileges"\n'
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


def podman_stand_in(folder, hide_process_ids):
    """Put a podman first on the PATH that runs the real one.

    It can hide the process ids of a container, and it holds up one command whose arguments
    match the pattern in the file `hold`: it renames that file to `held` and waits 5 s.
    """
    folder.mkdir(parents=True)
    stand_in = folder / "podman"
    hide = 'case "$*" in *State.ConmonPid*) echo "no process ids here" >&2; exit 125;; esac' if hide_process_ids else ":"
    stand_in.write_text(f"""#!/bin/sh
{hide}
if [ -e {folder}/hold ] && echo "$*" | grep -q -e "$(cat {folder}/hold)"; then
  mv {folder}/hold {folder}/held
  sleep 5
fi
exec {shlex.quote(shutil.which("podman"))} "$@"
""")
    stand_in.chmod(0o755)
    os.environ["PATH"] = f"{folder}:{os.environ['PATH']}"


class Scenario:
    def __init__(self, a, name, failed):
        self.name, self.expect, self.failed, self.bin = name, a.expect, failed, a.work / "bin"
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
        self.task.stop()
        left = container()
        if left:
            podman("rm", "--force", left.split("|")[0])
        log = self.task.dir / "stderr.txt"
        print("\n".join(f"     | {line}" for line in (log.read_text() if log.exists() else "").splitlines()), flush=True)


def suspend(s):
    s.task.start()
    s.works()
    for turn in ("suspend", "second suspend"):
        s.send("suspend")
        s.is_stopped(turn)
        s.check(not s.task.exited(), "the wrapper stays")
        s.send("resume")
        s.works(f"the container works again after the {turn}")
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


def hold(s, command):
    """Hold up the wrapper's next `podman command`."""
    (s.bin / "held").unlink(missing_ok=True)
    (s.bin / "hold.new").write_text(command)
    (s.bin / "hold.new").rename(s.bin / "hold")


def signal_during_command(s):
    """The signal reaches the wrapper and the Podman command it waits for, as when a service stops."""
    s.task.start()
    s.works()
    hold(s, "^ps ")
    s.check(s.task.wait((s.bin / "held").exists, 60), "the wrapper looks at the container")
    s.task.wrapper.send_signal(signal.SIGTERM)
    for child in Path(f"/proc/{s.task.wrapper.pid}/task/{s.task.wrapper.pid}/children").read_text().split():
        os.kill(int(child), signal.SIGTERM)
    s.exits()
    s.is_stopped("SIGTERM")
    s.start_again()
    s.works("the container works after a restart of the client")
    s.finishes()


def signal_during_start(s):
    hold(s, "^start ")
    s.task.start()
    s.check(s.task.wait((s.bin / "held").exists, 300), "the wrapper starts the container")
    s.task.wrapper.send_signal(signal.SIGTERM)
    s.exits()
    s.is_stopped("SIGTERM")
    s.start_again()
    s.works("the container works after a restart of the client")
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
    suspend, suspend_before_start, quit_, quit_while_suspended, client_dies, signal_, signal_during_command,
    signal_during_start, wrapper_dies, abort, abort_while_suspended)}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--wrapper", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--expect", choices=("paused", "frozen", "killed"), required=True)
    parser.add_argument("--only", choices=SCENARIOS, action="append")
    a = parser.parse_args()
    a.work = a.work.resolve()
    if container() or processes():
        sys.exit("a container of an earlier check is still here")
    version = podman("--version")
    a.version = version.split()[-1]
    print(version, "uid", os.getuid(), flush=True)
    podman_stand_in(a.work / "bin", hide_process_ids=a.expect == "killed")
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
