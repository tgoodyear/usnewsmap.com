#!/usr/bin/env python3
"""Collect canonical QUALITY results, pull a fresh snapshot and upsert it over certificate auth.

Runs on the preparation host, never on a workstation. Collection holds the BOINC server container's bridge
lock; a separate host lock serializes the whole collect/pull/load pass. Failed or timed
out phases never advance to loading an old snapshot. The existing summary refresh timer
continues to publish ranking updates.

With --warm-without-lock the lock is held only to publish. The row parts are computed first,
without it, by `quality collect --warm-only` (parts are keyed on the hashes of their inputs, so
nothing needs keeping still), and the locked collection then finds them cached: it re-keys the
units, checks nothing changed and writes the tables, under a compute budget and a hard timeout
that bound how long the lock is held (#1817).

With --skip-unchanged-secs N as well, a root whose warming computed nothing and whose last
publication was loaded less than N seconds ago, by the same collector with the same inputs
named, is not published again: its tables would hold the same rows, so the lock is not taken.
"""
import argparse
import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import time
import uuid

from ct_exec import ct_run, ctid_arg, default_ctid

HERE = Path(__file__).resolve().parent
LOCK_ACQUIRED = "USNM_QUALITY_STEP_LOCK_ACQUIRED"
LOCK_RELEASED = "USNM_QUALITY_STEP_LOCK_RELEASED"
# coreutils `timeout` exits 124 when it ended the command at its limit.
TIMED_OUT = 124
# A root out of time this many runs in a row fails the run instead of deferring.
OUT_OF_TIME_RUNS = 3


class OutOfTime(subprocess.CalledProcessError):
    """A remote step that `timeout` ended at its own limit: a warm round, the locked collection or
    the load. Nothing new was published or loaded (stored parts stay, and a load is idempotent), so
    the root is retried next tick. A step that exits with an error of its own is not this."""

    def __init__(self, step, command):
        super().__init__(75, command)
        self.step = step

    def __str__(self):
        return f"{self.step} ran out of time"


def stamp(lines, receipt):
    """The UTC time on a receipt line, or None."""
    for line in lines:
        if line.startswith(receipt + " "):
            try:
                return datetime.datetime.strptime(line.split()[1], "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=datetime.timezone.utc)
            except (IndexError, ValueError):
                return None
    return None


def replay_collection_diagnostics(stderr):
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    if stderr:
        print(stderr, file=sys.stderr, end="", flush=True)
    lines = (stderr or "").splitlines()
    taken, released = stamp(lines, LOCK_ACQUIRED), stamp(lines, LOCK_RELEASED)
    if taken and released:
        # What the other steps waited behind, to the second.
        print(json.dumps({"phase": "step_lock_held", "seconds": (released - taken).total_seconds()}),
              file=sys.stderr, flush=True)
    return any(line.startswith(LOCK_ACQUIRED + " ") for line in lines)


def progress_of(stderr):
    """The collector's own progress line (`quality collect` prints one to stderr), or None."""
    if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", errors="replace")
    for line in reversed((stderr or "").splitlines()):
        if line.startswith('{"phase":'):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event.get("progress"), dict):
                return event["progress"]
    return None


def collect(args, command, limit=1260):
    wait = args.step_lock_wait_secs
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
           f"root@{args.server_host}", shlex.join(command)]
    if not wait:
        subprocess.run(ssh, check=True, timeout=limit)
        return
    print(json.dumps({"phase": "step_lock_wait", "budget_seconds": wait}), file=sys.stderr, flush=True)
    try:
        result = subprocess.run(ssh, stderr=subprocess.PIPE, text=True, timeout=limit + wait)
    except subprocess.TimeoutExpired as error:
        acquired = replay_collection_diagnostics(error.stderr)
        print(json.dumps({"phase": "collection_transport_timeout",
                          "budget_seconds": limit + wait, "step_lock_acquired": acquired}),
              file=sys.stderr, flush=True)
        raise
    acquired = replay_collection_diagnostics(result.stderr)
    if result.returncode == 75 and not acquired:
        print(json.dumps({"phase": "step_lock_timeout", "budget_seconds": wait}),
              file=sys.stderr, flush=True)
    elif result.returncode == TIMED_OUT and acquired:
        # The locked collection reached --locked-timeout-secs (or 20 minutes) and was ended, so
        # the lock was held no longer than that and nothing was published.
        print(json.dumps({"phase": "collection_out_of_time", "budget_seconds": limit - 60}),
              file=sys.stderr, flush=True)
        raise OutOfTime("locked collection", result.args)
    elif result.returncode:
        progress = progress_of(result.stderr) if acquired else None
        if progress and progress.get("deferred"):
            # More arrived since the parts were warmed than the locked run may compute. Nothing
            # was published or loaded; the next run warms them without the lock.
            print(json.dumps({"phase": "collection_deferred", "dirty": progress.get("dirty")}),
                  file=sys.stderr, flush=True)
            raise subprocess.CalledProcessError(75, result.args, stderr=result.stderr)
        print(json.dumps({"phase": "collection_failed" if acquired else "remote_admission_failed",
                          "exit": result.returncode}), file=sys.stderr, flush=True)
    result.check_returncode()
    if not acquired:
        raise RuntimeError("Missing step-lock acquisition receipt; refusing snapshot transfer")


def transfer(command, timeout=300):
    with subprocess.Popen(command, start_new_session=True) as process:
        try:
            code = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(process.pid, sig)
                except ProcessLookupError:
                    pass
                if sig == signal.SIGTERM:
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        pass
            process.wait()
            raise
        if code:
            raise subprocess.CalledProcessError(code, command)


def warm_parts(args, collect_args):
    """Compute and cache the row parts without the step lock, as many rounds as the budget allows.

    Each round is `quality collect --warm-only`, niced, which computes dirty units for up to
    --warm-round-secs and prints a progress line saying whether any were left. The step lock is
    for the publication that follows. A failed round fails the root, so the lock is never taken
    for a collection already known to fail.

    Returns how many units the rounds computed, or None when the budget ended them with units
    still to compute."""
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", f"root@{args.server_host}"]
    deadline = time.monotonic() + args.warm_budget_secs
    rounds = computed = 0
    while True:
        remaining = deadline - time.monotonic()
        if rounds and remaining < 60:
            print(json.dumps({"phase": "warm_budget_spent", "rounds": rounds}), file=sys.stderr, flush=True)
            return None
        compute = max(30, int(min(args.warm_round_secs, remaining - 30)))
        # A unit started before the compute budget finishes, so the kill waits well past it.
        kill_after = compute + 300
        command = [
            "pct", "exec", str(args.server_ct), "--", "podman", "exec", "usnm-boinc-server",
            "nice", "-n", "15", "timeout", "--signal=TERM", "--kill-after=30s", f"{kill_after}s",
            *collect_args, "--warm-only", "--max-dirty-units", "100000",
            "--max-compute-secs", str(compute),
        ]
        print(json.dumps({"phase": "warm_round", "round": rounds + 1, "compute_secs": compute}),
              file=sys.stderr, flush=True)
        result = subprocess.run([*ssh, shlex.join(command)], stderr=subprocess.PIPE, text=True,
                                timeout=kill_after + 60)
        if result.stderr:
            print(result.stderr, file=sys.stderr, end="", flush=True)
        if result.returncode == TIMED_OUT:
            # The parts the round finished are stored; the next run's warm resumes from them.
            print(json.dumps({"phase": "warm_out_of_time", "round": rounds + 1,
                              "kill_after_seconds": kill_after}), file=sys.stderr, flush=True)
            raise OutOfTime("warm round", result.args)
        result.check_returncode()
        rounds += 1
        progress = progress_of(result.stderr)
        if progress is None:
            raise RuntimeError("warm round reported no progress; refusing to publish")
        computed += int(progress.get("dirty") or 0)
        if not progress.get("deferred"):
            return computed


def published_path(args):
    return args.state_dir / f"{args.campaign}.published.json"


def inputs_digest(args, collect_args):
    """Names what a publication was made from and loaded with: the collector and every input
    directory, the server it ran on, and the container and engine image the load used."""
    made_from = [collect_args, args.server_host, str(args.server_ct), str(args.ctid), args.engine_image]
    return hashlib.sha256(json.dumps(made_from).encode()).hexdigest()


def publication_stands(args, collect_args, record):
    """Whether a record of a loaded publication can stand for a root whose warming computed
    nothing: recent enough, and made from and loaded with the same things."""
    limit = getattr(args, "skip_unchanged_secs", 0)
    try:
        age = time.time() - float(record["at"])
        return bool(limit) and record["inputs"] == inputs_digest(args, collect_args) and 0 <= age < limit
    except (KeyError, TypeError, ValueError):
        return False


def take_publication_record(args, collect_args):
    """Sets aside this root's record of its last loaded publication, before anything is cached,
    and returns where it is held, or None when there is none that can stand. A run that caches
    rows and then fails, is deferred or runs without --skip-unchanged-secs so leaves no record.
    A record another run set aside goes too: that run then finds nothing to put back, so rows
    this run caches without loading are not passed over."""
    if getattr(args, "state_dir", None) is None:
        return None
    path = published_path(args)
    for other in path.parent.glob(path.name + ".held.*"):
        other.unlink(missing_ok=True)
    held = path.with_name(f"{path.name}.held.{uuid.uuid4().hex}")
    try:
        os.replace(path, held)
    except FileNotFoundError:
        return None
    except OSError as error:
        # Collecting with the record still in place could leave it standing for rows this run
        # caches and never loads.
        raise RuntimeError(f"cannot set aside {path}: {error}") from error
    try:
        if publication_stands(args, collect_args, json.loads(held.read_bytes())):
            return held
    except (OSError, ValueError):
        pass
    held.unlink(missing_ok=True)
    return None


def put_back_publication_record(args, collect_args, held):
    """After a warm that computed nothing: the record goes back as it was (its age counts from
    the load) if it still stands now and no other run took it. Whether it did."""
    try:
        if held is None or not publication_stands(args, collect_args, json.loads(held.read_bytes())):
            return False
        os.replace(held, published_path(args))
        return True
    except (OSError, ValueError):
        return False
    finally:
        if held is not None:
            held.unlink(missing_ok=True)


def record_publication(args, record):
    path = published_path(args)
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(path.name + "." + uuid.uuid4().hex)
    staged.write_text(json.dumps(record) + "\n")
    os.replace(staged, path)


def run(args):
    """One root, alone: with a --state-dir, a second run of the same root is deferred (exit 75)
    while this one may still cache rows, so neither can put back a record of a publication that
    the other's rows are not in."""
    state_dir = getattr(args, "state_dir", None)
    if state_dir is None:
        return run_root(args)
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / f"{args.campaign}.run.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"phase": "root_busy", "exit": 75}), file=sys.stderr, flush=True)
            raise subprocess.CalledProcessError(75, ["root-lock"]) from None
        return run_root(args)


def run_root(args):
    root = f"/project/quality/{args.campaign}"
    qwen_root = f"/project/qwen/{args.qwen_campaign}" if args.qwen_campaign else root + "/no-qwen"
    warm = bool(getattr(args, "warm_without_lock", False))
    if warm and not args.incremental:
        raise ValueError("--warm-without-lock needs --incremental: parts are what it warms")
    # The locked collection's whole life: its compute budget, then the remote kill, so the lock
    # is held for at most about locked_timeout seconds however the collector behaves.
    locked_timeout = getattr(args, "locked_timeout_secs", 150) if warm else 20 * 60
    collect_args = [
        args.collector, "quality", "collect", "--campaign", args.campaign,
        "--root", root, "--spool", "/project/usnmocr/results/0",
        "--qwen-root", qwen_root,
        # A full-resolution 8B root recorded as submitting to batch 9 (native-8b-full, #2168) has
        # its results there; every other root's 8B results are batch 8.
        "--qwen-spool", (f"/project/usnmocr/results/{getattr(args, 'qwen_batch', 8)}"
                         if args.qwen_campaign else root + "/no-qwen"),
    ]
    if args.qwen_campaign and getattr(args, "hold", False):
        # Xiaomi-OCR-0 units are batch 108, or 110 for a root sent to the CPU class (#1776); their
        # jobs read only this spool. Only a held (Xiaomi-OCR-0) root passes it: the loaded roots
        # never read either batch, and their collectors (older than #1849) reject the flag.
        collect_args.extend(["--qwen-xiaomi-spool",
                             f"/project/usnmocr/results/{getattr(args, 'qwen_xiaomi_batch', 108)}"])
    crop_states = getattr(args, "qwen_crop_states", None)
    if args.qwen_campaign and crop_states:
        # Only the crops an agreeing crop-consensus-v2 pair vouched for join (#1434).
        collect_args.extend(["--qwen-crop-states", crop_states])
    pages = getattr(args, "qwen_pages", None)
    if args.qwen_campaign and pages:
        # A bundle with no canonical result joins the pages a pair agreed on (#1435).
        collect_args.extend(["--qwen-pages", pages])
    if args.incremental:
        collect_args.extend(["--cache", root + "/collected-parts"])
    held = take_publication_record(args, collect_args)
    skipping = warm and bool(getattr(args, "skip_unchanged_secs", 0)) and not getattr(args, "hold", False)
    if not warm:
        if held is not None:
            held.unlink(missing_ok=True)
        return publish(args, root, collect_args, warm, locked_timeout)
    try:
        computed = warm_parts(args, collect_args)
    except BaseException:
        if held is not None:
            held.unlink(missing_ok=True)
        raise
    if not (skipping and computed == 0) and held is not None:
        held.unlink(missing_ok=True)
        held = None
    if put_back_publication_record(args, collect_args, held):
        print(json.dumps({"phase": "publication_skipped", "reason": "nothing computed since the last one"}),
              file=sys.stderr, flush=True)
        return {"campaign": args.campaign, "unchanged": True, "qwen_campaign": args.qwen_campaign}
    # Warming took no host lock, so the partial loader keeps running while it does. Publishing
    # needs it, and the loader's runs are minutes long with gaps of a couple between them, so wait
    # for a gap rather than lose the warm to a busy tick; still busy after the wait defers the root.
    with args.lock.open("a") as lock:
        give_up = time.monotonic() + getattr(args, "host_lock_wait_secs", 300)
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= give_up:
                    print(json.dumps({"phase": "host_lock_busy", "exit": 75}), file=sys.stderr, flush=True)
                    raise subprocess.CalledProcessError(75, ["host-lock"]) from None
                time.sleep(1)
        result = publish(args, root, collect_args, warm, locked_timeout)
        if skipping:
            record_publication(args, {"at": time.time(), "inputs": inputs_digest(args, collect_args)})
        return result


def publish(args, root, collect_args, warm, locked_timeout):
    command = [
        "pct", "exec", str(args.server_ct), "--",
        "flock",
    ]
    if args.step_lock_wait_secs:
        command += [
            "-w", str(args.step_lock_wait_secs), "-E", "75", "/run/usnm-boinc-step.lock",
            "sh", "-c",
            # Not exec: the shell stays to say when the lock is let go, so the hold is on record.
            'printf "%s %s\\n" ' + LOCK_ACQUIRED + ' "$(date -u +%FT%TZ)" >&2; "$@"; code=$?; '
            'printf "%s %s\\n" ' + LOCK_RELEASED + ' "$(date -u +%FT%TZ)" >&2; exit $code',
            "sh",
        ]
    else:
        command += ["-n", "/run/usnm-boinc-step.lock"]
    command += [
        "podman", "exec", "usnm-boinc-server",
        "timeout", "--signal=TERM", "--kill-after=30s", f"{locked_timeout}s" if warm else "20m",
        *collect_args, "--out-dir", root + "/out",
    ]
    if args.incremental:
        command.extend(["--max-dirty-units", str(args.max_dirty_units)])
        if warm:
            command.extend(["--max-compute-secs", str(args.locked_compute_secs)])
    collect(args, command, limit=locked_timeout + 60 if warm else 1260)
    snapshot = uuid.uuid4().hex
    transfer(["bash", str(HERE / "quality-results-pull.sh"),
              "--campaign", args.campaign, "--server-host", args.server_host,
              "--server-ct", str(args.server_ct), "--ctid", str(args.ctid),
              "--snapshot-only", "--snapshot-id", snapshot])
    if getattr(args, "hold", False):
        # A held root (the Xiaomi-OCR-0 campaigns, #1867) is collected and pulled, never loaded:
        # its readings stay out of the quality database until their gain is scored. The newest
        # snapshot is kept as held/latest; an older one is replaced.
        base = f"/var/lib/usnm-quality-feed/results/{args.campaign}"
        script = ('set -eu; mkdir -p "$1/held"; rm -rf "$1/held/latest.new"; '
                  'mv "$1/snapshots/$2" "$1/held/latest.new"; rm -rf "$1/held/latest"; '
                  'mv "$1/held/latest.new" "$1/held/latest"')
        ct_run(args.ctid, ["sh", "-c", script, "sh", base, snapshot], check=True, timeout=60)
        return {"campaign": args.campaign, "held": f"{base}/held/latest/out/pages.parquet",
                "loaded": False, "qwen_campaign": args.qwen_campaign}
    # Read the existing certificate-auth DSN only inside the preparation container.
    # A failed load is retried in full next tick; load.py's keys make this idempotent.
    load = [
        "/opt/usnm-quality-feed/venv/bin/python", "/opt/usnm-quality-feed/load.py",
        "results", "--campaign", args.campaign, "--engine", args.engine_image,
        "--file", f"/var/lib/usnm-quality-feed/results/{args.campaign}/snapshots/{snapshot}/out/pages.parquet",
    ]
    script = ('set -eu; exec ' + shlex.join(load) +
              ' --dsn "$(cat /etc/usnm/quality-db/dsn)"')
    try:
        ct_run(args.ctid, ["timeout", "--signal=TERM", "--kill-after=30s", "10m", "sh", "-c", script],
               check=True, timeout=660)
    except subprocess.CalledProcessError as error:
        if error.returncode != TIMED_OUT:
            raise
        print(json.dumps({"phase": "load_out_of_time", "budget_seconds": 600}), file=sys.stderr, flush=True)
        raise OutOfTime("load", error.cmd) from error
    ct_run(args.ctid, ["rm", "-rf", f"/var/lib/usnm-quality-feed/results/{args.campaign}/snapshots/{snapshot}"],
           check=True, timeout=30)
    return {"campaign": args.campaign, "loaded_at": time.time(),
            "snapshot": f"{root}/out/pages.parquet", "qwen_campaign": args.qwen_campaign}


def native_campaign(value):
    name, _, collector = value.partition("=")
    if (not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", name)
            or (collector and not re.fullmatch(r"/[A-Za-z0-9._/-]+", collector))):
        raise argparse.ArgumentTypeError("expected NAME or NAME=/absolute/collector")
    return name, collector


def out_of_time_runs(state_dir, name, clear=False):
    """Consecutive runs in which root `name` ran out of time; counts one more unless `clear`."""
    path = state_dir / f"{name}.out-of-time.json"
    if clear:
        path.unlink(missing_ok=True)
        return 0
    runs = json.loads(path.read_bytes()).get("runs", 0) + 1 if path.exists() else 1
    path.parent.mkdir(parents=True, exist_ok=True)
    staged = path.with_name(path.name + "." + uuid.uuid4().hex)
    staged.write_text(json.dumps({"runs": runs}) + "\n")
    os.replace(staged, path)
    return runs


def run_native(args):
    """One pass over each root. A root that fails, or is still warming its cache, doesn't stop
    the next, and the run reports it at the end."""
    failed = []
    for name, collector in args.native_campaign:
        one = argparse.Namespace(**vars(args))
        one.campaign = one.qwen_campaign = name
        one.collector = collector or args.collector
        try:
            print(json.dumps(run(one)), flush=True)
            out_of_time_runs(args.state_dir, name, clear=True)
        except OutOfTime as error:
            # Out of time is retried next tick like a held lock, until it happens too often.
            runs = out_of_time_runs(args.state_dir, name)
            status = "deferred" if runs < args.out_of_time_runs else "failed"
            print(json.dumps({"campaign": name, "status": status, "error": str(error),
                              "out_of_time_runs": runs}), flush=True)
            if status == "failed":
                failed.append(name)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError) as error:
            # 75 is the step lock staying held: the next tick reads this root.
            status = "deferred" if getattr(error, "returncode", None) == 75 else "failed"
            print(json.dumps({"campaign": name, "status": status, "error": str(error)[:300]}), flush=True)
            if status == "failed":
                failed.append(name)
    if failed:
        raise SystemExit("native campaigns failed: " + ", ".join(failed))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", help="one QUALITY campaign; needs --qwen-campaign to join readings")
    parser.add_argument("--native-campaign", type=native_campaign, action="append", default=[],
                        metavar="NAME[=COLLECTOR]",
                        help="repeatable in place of --campaign: a root whose QUALITY and native Qwen "
                             "results share its name, with its own collector if named")
    parser.add_argument("--engine-image", required=True)
    parser.add_argument("--qwen-campaign", help="join this native Qwen campaign's canonical batch-8 readings")
    parser.add_argument("--qwen-batch", type=int, choices=(8, 9), default=8,
                        help="the batch the Qwen root's 8B units went to: 9 for a root qwen_submit "
                             "recorded in its submit-batch (full-resolution 8B, #2168), 8 otherwise. "
                             "Xiaomi-OCR-0 results have their own (--qwen-xiaomi-batch)")
    parser.add_argument("--qwen-xiaomi-batch", type=int, choices=(108, 110), default=108,
                        help="with --hold: the batch every root of this run sent its Xiaomi-OCR-0 units "
                             "to: 110 for `qwen submit --target native-xiaomi-cpu`, 108 otherwise (#1776)")
    parser.add_argument("--qwen-crop-states", metavar="DIR",
                        help="the server's `qwen compare --crop-states` directory, passed to collectors "
                             "joining Qwen readings so only vouched crops join (needs a collector from #1434 on)")
    parser.add_argument("--qwen-pages", metavar="DIR",
                        help="the server's `qwen compare --pages` directory, passed to collectors joining Qwen "
                             "readings so a bundle with no canonical result joins its agreed pages (#1435)")
    parser.add_argument("--hold", action="store_true",
                        help="collect and pull each root's snapshot but never load it: it is kept as "
                             "held/latest under the preparation host's results directory until its gain "
                             "is scored (Xiaomi-OCR-0 roots, #1867)")
    parser.add_argument("--incremental", action="store_true",
                        help="reuse native content-addressed rows; incomplete warming never loads")
    parser.add_argument("--max-dirty-units", type=int, default=8)
    parser.add_argument("--step-lock-wait-secs", type=int, default=0,
                        help="bounded collection-only step-lock admission, 0 (nonblocking) to 300 seconds")
    parser.add_argument("--warm-without-lock", action="store_true",
                        help="compute row parts first without the step lock (`quality collect "
                             "--warm-only`, so the collector must be from #1817 on); the lock is then "
                             "held only to publish. Needs --incremental")
    parser.add_argument("--warm-budget-secs", type=int, default=1500,
                        help="most seconds of warming rounds per root before the locked collection")
    parser.add_argument("--warm-round-secs", type=int, default=600,
                        help="compute budget of one warming round; each round also reads every input once")
    parser.add_argument("--locked-compute-secs", type=int, default=20,
                        help="with --warm-without-lock: start no dirty unit under the lock after this long")
    parser.add_argument("--locked-timeout-secs", type=int, default=150,
                        help="with --warm-without-lock: TERM for the collection under the lock, "
                             "and so the longest it holds it (KILL follows 30 s later)")
    parser.add_argument("--skip-unchanged-secs", type=int, default=0,
                        help="with --warm-without-lock: a root whose warming computed nothing is not "
                             "published again for this long after its last loaded publication (kept "
                             "under --state-dir), so an idle root takes no step lock. 0 (the default) "
                             "publishes every run; at most 604800. Not with --hold. After warming a "
                             "root by hand, remove its <root>.published.json")
    parser.add_argument("--collector", default="usnm-boinc",
                        help="native collector executable inside the server (dedicated persistent path in services)")
    parser.add_argument("--server-host", default=os.environ.get("SERVER_HOST") or None,
                        help="ssh host of the BOINC server container (else SERVER_HOST)")
    parser.add_argument("--server-ct", type=int, default=os.environ.get("SERVER_CT") or None,
                        help="the BOINC server container's id (else SERVER_CT)")
    parser.add_argument("--ctid", type=ctid_arg, default=default_ctid(),
                        help="batch container id, or 'local' when running inside it")
    parser.add_argument("--lock", type=Path, default=Path("/run/usnm-quality-results.lock"),
                        help="the host lock shared with the partial loader, around collect, pull and load")
    parser.add_argument("--host-lock-wait-secs", type=int, default=300,
                        help="with --warm-without-lock: how long a publication waits for the host lock")
    parser.add_argument("--state-dir", type=Path, default=Path("/var/lib/usnm-quality-feed/native-results"),
                        help="where each --native-campaign root's run of out-of-time results is counted, "
                             "and each root's last publication for --skip-unchanged-secs")
    parser.add_argument("--out-of-time-runs", type=int, default=OUT_OF_TIME_RUNS,
                        help="a root whose warm, locked collection or load is ended by its time limit is "
                             "deferred; this many runs in a row fail the run")
    parser.add_argument("--warm-lock", type=Path, default=Path("/run/usnm-quality-results-warm.lock"),
                        help="with --warm-without-lock: held for the whole run instead, since warming "
                             "needs no host lock and must not keep the partial loader from running")
    args = parser.parse_args(argv)
    if args.ctid is None:
        parser.error("set CTID or pass --ctid")
    if not args.server_host:
        parser.error("the BOINC server's host is not set: pass --server-host or set SERVER_HOST")
    if args.server_ct is None:
        parser.error("the BOINC server container's id is not set: pass --server-ct or set SERVER_CT")
    if bool(args.campaign) == bool(args.native_campaign):
        parser.error("give --campaign or --native-campaign")
    if (not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", args.campaign or args.native_campaign[0][0])
            or not re.fullmatch(r"sha256:[a-f0-9]{64}", args.engine_image)
            or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", args.server_host)
            or min(args.server_ct, args.max_dirty_units) < 1
            or not 0 <= args.step_lock_wait_secs <= 300):
        parser.error("invalid campaign, engine image, server host, container id, dirty-unit or lock-wait bound")
    if args.warm_without_lock and not (args.incremental and args.step_lock_wait_secs):
        parser.error("--warm-without-lock needs --incremental and --step-lock-wait-secs")
    if (not 60 <= args.warm_budget_secs <= 6 * 3600 or not 30 <= args.warm_round_secs <= 3600
            or not 10 <= args.locked_compute_secs <= 600 or not 30 <= args.locked_timeout_secs <= 600
            or not 1 <= args.out_of_time_runs <= 100):
        parser.error("invalid warm or locked time bound")
    if not 0 <= args.skip_unchanged_secs <= 7 * 86400 or (args.skip_unchanged_secs and not args.warm_without_lock):
        parser.error("--skip-unchanged-secs: 0 to 604800, and only with --warm-without-lock")
    if args.skip_unchanged_secs and args.hold:
        parser.error("--skip-unchanged-secs is for loaded roots: a held root (--hold) loads nothing")
    if args.qwen_xiaomi_batch != 108 and not (args.hold and (args.native_campaign or args.qwen_campaign)):
        parser.error("--qwen-xiaomi-batch 110 needs --hold and a Qwen root: no other run reads Xiaomi-OCR-0 results")
    if args.qwen_campaign and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", args.qwen_campaign):
        parser.error("invalid native Qwen campaign")
    if args.qwen_crop_states and not re.fullmatch(r"/[A-Za-z0-9._/-]+", args.qwen_crop_states):
        parser.error("--qwen-crop-states must be an absolute path")
    if args.qwen_pages and not re.fullmatch(r"/[A-Za-z0-9._/-]+", args.qwen_pages):
        parser.error("--qwen-pages must be an absolute path")
    with (args.warm_lock if args.warm_without_lock else args.lock).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.native_campaign:
            run_native(args)
        else:
            print(json.dumps(run(args)), flush=True)


if __name__ == "__main__":
    main()
