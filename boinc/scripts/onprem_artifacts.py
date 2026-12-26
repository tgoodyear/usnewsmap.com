#!/usr/bin/env python3
"""Root-local immutable BOINC artifact builder/installer (invoked by the pipeline)."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time

LOCK_FD = None
# EX_TEMPFAIL: another step held the production step lock, so the operation did not start.
BUSY = 75
# What install reports about the Qwen cohort controller's config.xml pin (#551).
# The four image builds of one build operation share this many seconds (#2493). The pipeline waits
# BUILD_WAIT_SECS for the operation, so the stage ends, and frees the step lock it holds, before
# the pipeline stops waiting. A full rebuild that needs longer fails and needs both raised.
BUILD_STAGE_SECS = 13800
# What the pipeline waits past the stage's limit for the operation to report.
BUILD_WAIT_MARGIN_SECS = 600
# The build operation's exit status when the stage passed its limit: the running build's process
# group was ended and the images already built are kept. A process that left the group is not
# ended, so this status alone does not show that the lock is free.
BUILD_TIMED_OUT = 76
COHORT_PINS = ("absent", "unchanged", "updated", "updated-renew-pin-left", "updated-controller-unseen", "left-unread",
               "left-pin-mismatch", "left-config-differs", "left-write-failed")


def image_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"(sha256:)?[0-9a-f]{64}", value):
        raise ValueError("invalid local image identity")
    return value if value.startswith("sha256:") else "sha256:" + value


def call(*argv, timeout=30):
    return subprocess.check_output(argv, text=True, timeout=timeout, start_new_session=True,
                                   pass_fds=() if LOCK_FD is None else (LOCK_FD,)).strip()


def inspect(image, source=None):
    value = json.loads(call("podman", "image", "inspect", image))[0]
    if image_id(value["Id"]) != image_id(image):
        raise ValueError("local image changed")
    if source and value.get("Labels", {}).get("org.usnewsmap.source") != source:
        raise ValueError("local image source differs from manifest")
    return image_id(value["Id"])


def validate(value):
    required = {"schema", "env", "host", "ct", "source_commit", "release", "images", "worker"}
    if set(value) not in (required, required | {"signing_source"}):
        raise ValueError("invalid on-prem manifest fields")
    if value["schema"] != 1 or value["env"] not in ("prod", "dev"):
        raise ValueError("invalid on-prem manifest schema/environment")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]*", value["host"]):
        raise ValueError("invalid manifest host")
    if not re.fullmatch(r"[1-9][0-9]{2,8}", value["ct"]):
        raise ValueError("invalid manifest container")
    if not re.fullmatch(r"[0-9a-f]{40}", value["source_commit"]):
        raise ValueError("invalid manifest source")
    images = value["images"]
    keys = {"base", "bin", "server", "bridge", "worker"}
    if set(images) not in (keys, keys | {"appver"}):
        raise ValueError("invalid manifest images")
    for key in ("base", "bin", "server", "bridge"):
        image_id(images[key])
    release = value["release"]
    if set(release) != {"app", "version", "platform", "plan_class", "kind"}:
        raise ValueError("invalid manifest release")
    if release["kind"] == "container":
        if not re.fullmatch(r"ghcr\.io/tgoodyear/usnm-boinc-worker@sha256:[0-9a-f]{64}", images["worker"]):
            raise ValueError("invalid public worker")
        worker = value["worker"]
        if (set(worker) != {"source_commit", "run", "attempt", "receipt_sha256"}
                or not re.fullmatch(r"[0-9a-f]{40}", worker["source_commit"])
                or not re.fullmatch(r"[0-9a-f]{64}", worker["receipt_sha256"])
                or any(type(worker[k]) is not int or worker[k] < 1 for k in ("run", "attempt"))):
            raise ValueError("invalid public worker provenance")
    elif release["kind"] == "native":
        if images["worker"] is not None or not isinstance(value["worker"], dict):
            raise ValueError("native release cannot consume a container worker")
        worker = value["worker"]
        if set(worker) != {"sha256", "source_commit", "extra_files"} or any(
                not re.fullmatch(pattern, worker[key]) for key, pattern in
                (("sha256", r"[0-9a-f]{64}"), ("source_commit", r"[0-9a-f]{40}"))):
            raise ValueError("invalid native worker provenance")
        if not isinstance(worker["extra_files"], dict):
            raise ValueError("invalid native extra-file provenance")
        for logical, entry in worker["extra_files"].items():
            if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", logical)
                    or not isinstance(entry, dict) or set(entry) != {"sha256", "source_commit"}
                    or not re.fullmatch(r"[0-9a-f]{64}", entry["sha256"])
                    or not re.fullmatch(r"[0-9a-f]{40}", entry["source_commit"])):
                raise ValueError("invalid native extra-file provenance")
    else:
        raise ValueError("unsupported release kind")
    if "appver" in images:
        image_id(images["appver"])
        if not re.fullmatch(r"[0-9a-f]{40}", value.get("signing_source", "")):
            raise ValueError("missing signing source")
    return value


def host_image(conf):
    lines = (conf / "server.env").read_text().splitlines()
    pins = [line.partition("=")[2] for line in lines if line.startswith("SERVER_IMAGE=")]
    if len(pins) != 1:
        raise ValueError("server.env must have exactly one SERVER_IMAGE")
    return image_id(pins[0]), lines


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def verify_runtime(value, conf=Path("/etc/usnm-boinc")):
    validate(value)
    for key in ("base", "bin", "server", "bridge"):
        inspect(value["images"][key], value["source_commit"])
    if "appver" in value["images"]:
        inspect(value["images"]["appver"], value["signing_source"])
    current, _ = host_image(conf)
    if current != value["images"]["bridge"]:
        raise ValueError("server.env differs from reviewed bridge image")
    running = json.loads(call("podman", "container", "inspect", "usnm-boinc-server"))[0]
    if image_id(running["Image"]) != current or not running["State"]["Running"]:
        raise ValueError("running server differs from reviewed bridge image")


def rendered_config():
    # config.xml holds the database password: its bytes stay in memory and are never logged.
    return subprocess.check_output(
        ("podman", "exec", "usnm-boinc-server", "cat", "/project/usnmocr/config.xml"),
        timeout=30, stderr=subprocess.DEVNULL, start_new_session=True,
        pass_fds=() if LOCK_FD is None else (LOCK_FD,))


def read_config():
    try:
        return rendered_config()
    except (OSError, subprocess.SubprocessError):
        return None


RENDER_WAIT, CONTROLLER_WAIT = 180, 60


def wait_until(ready, timeout):
    deadline = time.monotonic() + timeout
    while True:
        try:
            if ready():
                return True
        except (OSError, subprocess.SubprocessError):
            pass
        if time.monotonic() >= deadline:
            return False
        time.sleep(1)


def serving():
    # entrypoint.sh fetches secrets, renders config.xml and only then replaces itself with
    # supervisord. Until then the share can still hold the file the previous container rendered.
    return any("/usr/bin/supervisord" in line.split()
               for line in call("podman", "top", "usnm-boinc-server", "args").splitlines())


def controller_idle():
    # systemd reads the controller's env file as it starts the unit, before flock runs. A start
    # that read the old pin is still "activating", and it ends at the step lock held here.
    return call("systemctl", "show", "usnm-qwen-cohort-auto.service",
                "--property=ActiveState", "--value") != "activating"


def without_host(config):
    # render_config writes the container's host name twice: <host> and the log directory under it.
    hosts = re.findall(rb"<host>([A-Za-z0-9][A-Za-z0-9.-]*)</host>", config)
    if len(hosts) != 1 or config.count(b"<host>") != 1:
        raise ValueError("config.xml must have exactly one host field")
    # Both must be there once and name the same host, or a file without the name in one of them
    # (a log directory changed to "log_/", say) would compare equal to one that has it.
    log = b"/log_" + hosts[0] + b"/</log_dir>"
    if config.count(log) != 1 or config.count(b"</log_dir>") != 1:
        raise ValueError("config.xml must have exactly one log directory, named for its host")
    return config.replace(b"<host>" + hosts[0] + b"</host>", b"<host></host>").replace(log, b"/log_/</log_dir>")


def settings_hash(env):
    # The hash usnm-qwen-window-renew pins: every line of the env file but ENABLED_UNTIL.
    lines = env.split(b"\n")
    if lines[-1] == b"":
        lines.pop()
    return hashlib.sha256(b"".join(line + b"\n" for line in lines
                                   if not line.startswith(b"ENABLED_UNTIL="))).hexdigest()


def replace_file(path, payload, mode):
    staged = path.with_name(path.name + ".bootstrap-new")
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "wb") as stream:
        os.fchmod(stream.fileno(), mode)
        stream.write(payload)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(staged, path)
    sync_directory(path.parent)


def repin_cohort(before, after, conf):
    """Moves the cohort controller's config.xml pin across a restart that changed only the host name.

    The caller holds the step lock, which the controller and the window renewer also take, so
    neither reads the env file between the restart and this rewrite. Any other difference in
    config.xml leaves the pin alone: the controller then stops its window until someone has
    read the difference and pinned the new hash by hand.
    """
    path = conf / "qwen-cohort-auto.env"
    if not path.exists():
        return "absent"
    if before is None or after is None:
        return "left-unread"
    old, new = (hashlib.sha256(config).hexdigest().encode() for config in (before, after))
    try:
        env = path.read_bytes()
    except OSError:
        return "left-unread"
    lines = env.split(b"\n")
    # Checked before anything else, so a retry after an earlier restart reports the stale pin.
    if [line for line in lines if line.startswith(b"CONFIG_SHA256=")] != [b"CONFIG_SHA256=" + old]:
        return "left-pin-mismatch"
    if old == new:
        return "unchanged"
    try:
        if without_host(before) != without_host(after):
            return "left-config-differs"
    except ValueError:
        return "left-config-differs"
    renewed = b"\n".join(b"CONFIG_SHA256=" + new if line.startswith(b"CONFIG_SHA256=") else line
                         for line in lines)
    renew = conf / "qwen-window-renew.sha256"
    try:
        # The renewer's pin covers CONFIG_SHA256. Move it only if it named the settings as they were.
        renew_follows = renew.exists() and b"".join(renew.read_bytes().split()) == settings_hash(env).encode()
        replace_file(conf / "qwen-cohort-auto.env.pre-repin", env, 0o600)
        replace_file(path, renewed, os.stat(path).st_mode & 0o777)
    except OSError:
        return "left-write-failed"
    renew_left = False
    try:
        if renew_follows:
            replace_file(renew, settings_hash(renewed).encode() + b"\n", os.stat(renew).st_mode & 0o777)
    except OSError:
        renew_left = True
    # Only now, with the new pin in place: a start seen idle from here on reads the new pin.
    idle = wait_until(controller_idle, CONTROLLER_WAIT)
    return "updated-renew-pin-left" if renew_left else "updated" if idle else "updated-controller-unseen"


def install(value, conf=Path("/etc/usnm-boinc")):
    validate(value)
    for key in ("base", "bin", "server", "bridge"):
        inspect(value["images"][key], value["source_commit"])
    cohort = (conf / "qwen-cohort-auto.env").exists()
    before = read_config() if cohort else None
    current, lines = host_image(conf)
    desired = value["images"]["bridge"]
    if current != desired:
        # Keep the old pin as an operator rollback receipt; never auto-rollback on failure.
        backup = conf / ("server.env.before-" + value["source_commit"])
        original = (conf / "server.env").read_bytes()
        if backup.exists() and backup.read_bytes() != original:
            raise ValueError("rollback receipt already exists with different contents")
        if not backup.exists():
            fd = os.open(backup, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as stream:
                stream.write(original)
                stream.flush()
                os.fsync(stream.fileno())
            sync_directory(conf)
        staged = conf / "server.env.bootstrap-new"
        fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write("\n".join("SERVER_IMAGE=" + desired if line.startswith("SERVER_IMAGE=")
                                   else line for line in lines) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, conf / "server.env")
        sync_directory(conf)
    # Also reconciles interruption after env replacement but before restart.
    call("systemctl", "restart", "usnm-boinc-server.service", timeout=300)
    wait_for_runtime(value, conf)
    return repin_cohort(before, read_config() if cohort and wait_until(serving, RENDER_WAIT) else None, conf)


def wait_for_runtime(value, conf, timeout=180):
    deadline = time.monotonic() + timeout
    while True:
        try:
            verify_runtime(value, conf)
            return
        except (ValueError, subprocess.SubprocessError):
            if time.monotonic() >= deadline:
                raise
            time.sleep(1)


def wait_for_jobs():
    # A timed-out systemctl client does not cancel the submitted systemd job.
    # Keep the independent supervisor's lock if its completion cannot be observed.
    while True:
        try:
            if not call("systemctl", "show", "usnm-boinc-server.service", "--property=Job", "--value"):
                return
        except (OSError, subprocess.SubprocessError):
            pass
        time.sleep(1)


def run_build(argv, timeout):
    """Runs one image build in its own process group and ends the whole group when the time runs
    out, so nothing in the group keeps the inherited step lock open after it. A process that
    moved to a session of its own is outside the group and is not ended."""
    process = subprocess.Popen(argv, stdout=sys.stderr, start_new_session=True,
                               pass_fds=() if LOCK_FD is None else (LOCK_FD,))
    try:
        code = process.wait(timeout=timeout)
    except BaseException:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()
        raise
    if code:
        raise subprocess.CalledProcessError(code, argv)


def build(source, commit, stage_secs=BUILD_STAGE_SECS):
    if not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError("invalid build source")
    deadline = time.monotonic() + stage_secs
    images = {}
    for key, directory, args in (
            ("base", "base", []), ("bin", "bridge-bin", []),
            ("server", "server", ["BASE_IMAGE"]),
            ("bridge", "bridge", ["SERVER_IMAGE", "BIN_IMAGE"])):
        iid = source.parent / (key + ".iid")
        if iid.exists():
            images[key] = inspect(image_id(iid.read_text().strip()), commit)
            continue
        argv = ["podman", "build", "--network", "host", "--platform", "linux/amd64", "--label",
                "org.usnewsmap.source=" + commit, "--iidfile", str(iid),
                "--file", str(source / "boinc/images" / directory / "Containerfile")]
        for name in args:
            argv += ["--build-arg", name + "=" + images[{"BASE_IMAGE": "base", "SERVER_IMAGE": "server", "BIN_IMAGE": "bin"}[name]]]
        if key == "bin":
            # The exporter build a job's record carries (docs/boinc/server/job-gate.md).
            argv += ["--build-arg", "USNM_GIT_SHA=" + commit]
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError(f"the image builds passed their shared {stage_secs} s before the {key} "
                               "build started; finished images are kept, rerun to resume")
        try:
            run_build([*argv, str(source)], left)
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(f"the image builds passed their shared {stage_secs} s during the {key} "
                               "build; finished images are kept, rerun to resume") from exc
        images[key] = inspect(image_id(iid.read_text().strip()), commit)
    return images


def supervise(args, lock, program=None):
    process = subprocess.Popen(
        [sys.executable, str(program or Path(__file__).resolve()), "--operation", args.operation,
         "--payload", args.payload, "--lock-fd", str(lock.fileno())],
        start_new_session=True, pass_fds=(lock.fileno(),))
    return process.wait()


def main():
    global LOCK_FD
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation", choices=("build", "install", "verify"), required=True)
    parser.add_argument("--payload", required=True)
    parser.add_argument("--lock-fd", type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    value = json.loads(args.payload)
    if args.lock_fd is None:
        with open("/run/usnm-boinc-step.lock", "a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print("another step holds the production step lock; " + args.operation + " did not start",
                      file=sys.stderr)
                return BUSY
            return supervise(args, lock)
    with os.fdopen(args.lock_fd, "a") as lock:
        inherited, expected = os.fstat(lock.fileno()), os.stat("/run/usnm-boinc-step.lock")
        if (inherited.st_dev, inherited.st_ino) != (expected.st_dev, expected.st_ino):
            raise ValueError("supervisor did not inherit the installed runner's lock")
        LOCK_FD = lock.fileno()
        try:
            if args.operation == "build":
                try:
                    result = build(Path(value["source"]), value["commit"])
                except TimeoutError as exc:
                    print(exc, file=sys.stderr)
                    return BUILD_TIMED_OUT
            elif args.operation == "install":
                result = {"installed": value["images"]["bridge"], "cohort_pin": install(value)}
            elif args.operation == "verify":
                verify_runtime(value)
                result = {"verified": value["images"]["bridge"]}
        finally:
            if args.operation == "install":
                wait_for_jobs()
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
