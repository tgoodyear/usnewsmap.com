#!/usr/bin/env python3
"""Run one real bundle through a Linux `usnm_ocr` wrapper on this computer's own Podman, without BOINC.

    check_old_podman.py --wrapper W --dockerfile D --job-toml J --pages P --bundle B --work EMPTY_DIR [--pause] [--restart]

Meant for a computer whose Podman is old (Ubuntu 22.04 has 3.4.4), before a version gets test jobs.
The script stands in for the client: it writes init_data.xml and sends the heartbeat, without which
the wrapper waits and never builds its image. Nothing is fetched from or reported to the project.
The files are the ones the released version and the workunit name.

--pause    suspends the task for 30 s once its container is up, and checks the container is paused.
--restart  tells the wrapper to quit once a page is done, and starts it again.

The wrapper also finishes with 0 when a page of the bundle failed, so each page's outcome is checked.

Run it as a user with a lingering systemd session (`loginctl enable-linger USER`), and not under
sudo: without that session Podman has no cgroup to pause. Exit status 0 when the wrapper finished
with 0 and every check passed. Then compare the outputs in EMPTY_DIR/slots/0 with the baseline
(compare_ocr_version.py).
"""
import argparse
import json
import mmap
from pathlib import Path
import shutil
import subprocess
import sys
import time

CHANNEL = 1024
CONTROL, HEARTBEAT = 0, 4  # process_control_request and heartbeat in BOINC's SHARED_MEM
PODMAN = 2
PODMAN_COMMAND = "podman"


def podman(*args):
    return subprocess.run([PODMAN_COMMAND, *args], capture_output=True, text=True).stdout.strip()


class Task:
    def __init__(self, a, version, app="usnm_ocr", inputs=None):
        """`inputs`: the workunit's files by their names in the slot, for another app than the default."""
        inputs = inputs or {"pages": a.pages, "ocr_bundle.json": a.bundle}
        self.dir = a.work.resolve() / "slots/0"
        project = a.work.resolve() / "projects/check"
        self.dir.mkdir(parents=True)
        project.mkdir(parents=True)
        files = {"docker_wrapper": a.wrapper, "Dockerfile": a.dockerfile, "job.toml": a.job_toml, **inputs}
        for name, src in files.items():
            shutil.copy(src, self.dir / name)
        (self.dir / "docker_wrapper").chmod(0o755)
        (self.dir / "init_data.xml").write_text(f"""<app_init_data>
<major_version>8</major_version>
<minor_version>2</minor_version>
<release>0</release>
<app_version>1</app_version>
<app_name>{app}</app_name>
<project_dir>{project}</project_dir>
<boinc_dir>{a.work.resolve()}</boinc_dir>
<wu_name>check</wu_name>
<result_name>check_0</result_name>
<slot>0</slot>
<ncpus>1.000000</ncpus>
<checkpoint_period>60</checkpoint_period>
<shm_key>-1</shm_key>
<wu_cpu_time>0</wu_cpu_time>
<host_info>
    <docker_version>{version}</docker_version>
    <docker_type>{PODMAN}</docker_type>
</host_info>
</app_init_data>
""")
        shared = self.dir / "boinc_mmap_file"
        shared.write_bytes(bytes(8 * CHANNEL))
        self.file = open(shared, "r+b")
        self.shared = mmap.mmap(self.file.fileno(), 0)
        self.wrapper = None

    def start(self):
        self.wrapper = subprocess.Popen(["./docker_wrapper"], cwd=self.dir)

    def send(self, channel, message):
        at = channel * CHANNEL
        self.shared[at + 1:at + 2 + len(message)] = message.encode() + b"\0"
        self.shared[at] = 1

    def wait(self, until, seconds):
        """Sends the heartbeat every second until `until()` holds; False when the time is up."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if until():
                return True
            self.send(HEARTBEAT, "<heartbeat/>")
            time.sleep(1)
        return False

    def exited(self):
        return self.wrapper.poll() is not None

    def stop(self):
        """Kills a wrapper that is still running, and waits until it is gone."""
        if self.wrapper and not self.exited():
            self.wrapper.kill()
            self.wrapper.wait()


def container():
    """The task's container. One that the wrapper set aside because Podman can't remove it isn't the task's."""
    found = podman("ps", "--all", "--filter", "name=check_0", "--format", "{{.Names}}|{{.Status}}")
    return "\n".join(line for line in found.splitlines() if not line.startswith("boinc__dead_"))


def unread(folder, bundle):
    """The pages of `bundle` without one good reading in the finished task's results, each with why."""
    wanted = [page["job"]["id"] for page in json.loads(bundle.read_text())["pages"]]
    if not wanted:
        return ["the bundle has no page"]
    try:
        pages = json.loads((folder / "results.json").read_text())["pages"]
        found = [page["job_id"] for page in pages]
    except (OSError, ValueError, KeyError, TypeError) as error:
        return [f"results.json: {error!r}"]
    failed = [f"page {str(page['job_id'])[:12]}: {page.get('error') or page.get('outcome')}"
              for page in pages if page.get("outcome") != "ok"]
    failed += [f"page {job[:12]}: {found.count(job)} results" for job in wanted if found.count(job) != 1]
    return failed + [f"page {str(job)[:12]}: not in the bundle" for job in found if job not in wanted]


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    for name in ("wrapper", "dockerfile", "job-toml", "pages", "bundle", "work"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    parser.add_argument("--pause", action="store_true")
    parser.add_argument("--restart", action="store_true")
    parser.add_argument("--timeout-secs", type=int, default=3600)
    a = parser.parse_args()
    if container():
        sys.exit("a container of an earlier check is still here")
    # An image an earlier check left would be used as it is, and the build never tried.
    podman("untag", "localhost/boinc__check__check:latest")
    version = podman("--version")
    print(version, flush=True)
    task, failed = Task(a, version.split()[-1]), []

    def check(ok, what):
        print("ok  " if ok else "FAIL", what, flush=True)
        if not ok:
            failed.append(what)

    try:
        exercise(a, task, check)
    finally:
        # After a timeout or an error, nothing of the check stays behind.
        task.stop()
        left = container()
        if left:
            podman("rm", "--force", left.split("|")[0])
    log = (task.dir / "stderr.txt").read_text() if (task.dir / "stderr.txt").exists() else ""
    check("build succeeded" in log, "the image was built in this run")
    print(log)
    print(json.dumps({"podman": version, "failed": failed}))
    return 1 if failed else 0


def exercise(a, task, check):
    task.start()
    up = task.wait(lambda: task.exited() or "Up" in container(), 600)
    check(up and not task.exited(), "the container started")
    if a.pause and task.exited():
        check(False, "the wrapper ended before the pause was tried")
    elif a.pause:
        task.wait(lambda: False, 5)
        task.send(CONTROL, "<suspend/>")
        check(task.wait(lambda: "paused" in container().lower(), 30), "suspend pauses the container")
        task.wait(lambda: False, 30)
        check("paused" in container().lower() and not task.exited(), "it stays paused, and the wrapper stays")
        task.send(CONTROL, "<resume/>")
        check(task.wait(lambda: "Up" in container() and "paused" not in container().lower(), 30), "resume unpauses it")
    if a.restart and task.exited():
        check(False, "the wrapper ended before the restart was tried")
    elif a.restart:
        # The worker writes its checkpoint after each page; the output files come only at the end.
        done = (task.dir / "ocr_checkpoint.json").exists
        check(task.wait(lambda: task.exited() or done(), a.timeout_secs) and not task.exited(), "a page was done before the restart")
        task.send(CONTROL, "<quit/>")
        stopped = task.wait(task.exited, 60)
        check(stopped, "the wrapper quits when asked")
        if not stopped:  # A second wrapper must not start beside this one.
            task.stop()
        print("     container after the quit:", container(), flush=True)
        task.shared[:] = bytes(8 * CHANNEL)
        task.start()
    check(task.wait(task.exited, a.timeout_secs), "the wrapper finished in time")
    finish = task.dir / "boinc_finish_called"
    code = finish.read_text().split()[0] if finish.exists() else "none"
    check(code == "0", f"the wrapper finished with {code}")
    if code == "0":
        failed = unread(task.dir, a.bundle)
        check(not failed, "; ".join(["every page was read", *failed]))
    check(not container(), "the container was removed")


if __name__ == "__main__":
    sys.exit(main())
