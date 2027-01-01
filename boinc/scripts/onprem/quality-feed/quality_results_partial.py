#!/usr/bin/env python3
"""Certificate-upsert one verified QUALITY unit without replacing a complete campaign snapshot."""
import argparse
import contextlib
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
import threading
import time
import uuid

# This file is also piped to `python -` inside containers, where no sibling module exists, so the
# batch-container helpers live here too (the same ones as ct_exec.py).
LOCAL_CT = "local"


def ctid_arg(value):
    text = str(value)
    if text == LOCAL_CT:
        return LOCAL_CT
    if text.isascii() and text.isdigit() and int(text) >= 1:
        return int(text)
    raise argparse.ArgumentTypeError("expected a positive container id or 'local'")


def default_ctid():
    value = os.environ.get("CTID")
    return ctid_arg(value) if value else None


def ct_argv(ctid, argv):
    return list(argv) if str(ctid) == LOCAL_CT else ["pct", "exec", str(ctid), "--", *argv]


def ct_run(ctid, argv, **kwargs):
    return subprocess.run(ct_argv(ctid, argv), **kwargs)

FILES = ("pages.parquet", "crops.parquet", "summary.md")
UNIT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,255}")
SNAPSHOT = re.compile(r"[a-f0-9]{32}")
LOCK_ACQUIRED = "USNM_QUALITY_PARTIAL_STEP_LOCK_ACQUIRED"
LOCK_RELEASED = "USNM_QUALITY_PARTIAL_STEP_LOCK_RELEASED"
FRONTIER_LIMIT = 10_000
REMOTE_WORK_SECONDS = 220  # Leave 20 seconds before the outer TERM for durable failure progress.
# Each native call within a pass. A large bundle's re-check over NFS can pass 120 s (#1655);
# a whole pass still holds the step lock for less than the bridge's 300 s wait.
CALL_SECONDS = 150
INVENTORY_FILE = "inventory.json"
# The full scheduling inventory reads every unit over NFS, which took over 15 minutes for about
# 2,800 wave10 units (#1655). It runs outside the step lock with its own budget; passes reuse it.
INVENTORY_BUDGET_SECONDS = 3600
INVENTORY_REFRESH_SECONDS = 3600
# Each unit costs a fixed lock, transfer and load round of about two minutes, so one service
# run loads several in a row while time allows. The step lock is released between units.
UNITS_PER_RUN = 5
RUN_BUDGET_SECONDS = 600
UNIT_GAP_SECONDS = 5
# How long a pass queues for the step lock. Without a wait it only got in when the lock happened to
# be free at that instant, and on a busy server a finished unit stayed unloaded for an hour.
STEP_LOCK_WAIT_SECONDS = 60
# A unit whose collection runs out of time is retried on a later visit (its finished digest
# receipts make the retry cheaper), so one timeout defers the pass. This many in a row for one
# unit fail the run instead: a unit that never fits its budget is a fault to look at.
OUT_OF_TIME_PASSES = 3
OUT_OF_TIME_FILE = "out-of-time.json"
# With --warm-without-lock, the unit a pass will select is collected first without the step lock
# (`quality collect --warm-only`), for at most this long; the locked collection then finds its
# part and only re-checks the inputs' identities. Its digests are kept every 15 s, so a warm that
# runs out of time resumes where it stopped.
WARM_SECONDS = 600
# A warm that stored no part because an input changed is retried after this pause.
WARM_RETRY_SECONDS = 5
DIGESTS_DIR = "input-digests"


class OutOfTime(Exception):
    """A native call inside a pass hit its time limit. Nothing was published, and the step lock is
    let go; the host retries on a later tick. Collector errors are not this: they fail the pass."""

    def __init__(self, step, unit, budget):
        super().__init__(f"{step} for {unit or 'unselected unit'} ran out of time after {budget:.0f} s")
        self.step, self.unit, self.budget = step, unit, budget


def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def text_of(output):
    if isinstance(output, bytes):
        return output.decode("utf-8", errors="replace")
    return output or ""


def call_collector(command, budget, step, log=None):
    """One native collector call, its start recorded before it runs: on stderr, which the host
    journals, and in `log` when given. A call that runs out of time leaves that line and whatever
    the collector had printed, rather than nothing."""
    start = {"phase": "collector_call", "step": step, "budget_seconds": round(budget, 1), "at": utc_now()}
    print(json.dumps(start), file=sys.stderr, flush=True)
    if log is not None:
        with log.open("a") as stream:
            stream.write(json.dumps({**start, "argv": command}) + "\n")
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=budget)
    except subprocess.TimeoutExpired as error:
        printed = text_of(error.stdout) + text_of(error.stderr)
        if log is not None:
            with log.open("a") as stream:
                stream.write(printed)
                stream.write(json.dumps({"phase": "collector_timeout", "step": step, "at": utc_now()}) + "\n")
        elif printed:
            # No file log: replay it on stderr, which the host journals, ending the line so the
            # deferral event that follows stays on its own.
            sys.stderr.write(printed if printed.endswith("\n") else printed + "\n")
            sys.stderr.flush()
        raise
    if log is not None:
        with log.open("a") as stream:
            stream.write(result.stdout + result.stderr)
    return result


def stamp(lines, receipt):
    """The UTC time on a receipt line, or None (a bare receipt line has none)."""
    for line in lines:
        if line.startswith(receipt + " "):
            try:
                return datetime.datetime.strptime(line.split()[1], "%Y-%m-%dT%H:%M:%SZ").replace(
                    tzinfo=datetime.timezone.utc)
            except (IndexError, ValueError):
                return None
    return None


def replay_collection_diagnostics(stderr):
    stderr = stderr or b""
    if stderr:
        print(stderr.decode("utf-8", errors="replace"), file=sys.stderr, end="", flush=True)
    lines = stderr.decode("utf-8", errors="replace").splitlines()
    taken, released = stamp(lines, LOCK_ACQUIRED), stamp(lines, LOCK_RELEASED)
    if taken and released:
        # What the other steps waited behind, to the second.
        print(json.dumps({"phase": "step_lock_held", "seconds": (released - taken).total_seconds()}),
              file=sys.stderr, flush=True)
    return any(line == LOCK_ACQUIRED or line.startswith(LOCK_ACQUIRED + " ") for line in lines)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@contextlib.contextmanager
def inventory_lock(base):
    """Held only while the inventory file is read and rewritten, never while an inventory is computed:
    a refresh (no step lock) and a pass's update of its one selected unit (under it) both rewrite the
    file, and neither may overwrite the other's."""
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (base / "inventory.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    staged = path.with_name(path.name + "." + uuid.uuid4().hex)
    with staged.open("x") as stream:
        json.dump(value, stream, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(staged, path)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def select_unit(units, after, through=""):
    names = sorted(units)
    if not names:
        raise ValueError("no submitted QUALITY units")
    through = through or names[-1]
    selected = next((name for name in names if after < name <= through), None)
    if selected is None:
        selected, through = names[0], names[-1]
    return selected, through


def validate_inventory(inventory):
    names = sorted(inventory)
    if not names or len(names) > FRONTIER_LIMIT or any(not UNIT.fullmatch(n) for n in names):
        raise ValueError("invalid or oversized completion inventory")
    for item in inventory.values():
        if (not isinstance(item, dict)
                or item.get("status") not in {"pending", "failed", "canonical-present"}
                or (item.get("status") != "canonical-present" and item.get("fingerprint") is not None)
                or ((item.get("status") == "canonical-present")
                    != bool(re.fullmatch(r"[a-f0-9]{64}", item.get("fingerprint") or "")))):
            raise ValueError("invalid canonical inventory entry")
    return names


def select_frontier(inventory, state):
    """Three changed/unloaded visits per fair visit, with finite lexical fences."""
    names = validate_inventory(inventory)
    loaded = state.get("loaded", {})
    if (not isinstance(loaded, dict) or len(loaded) > FRONTIER_LIMIT
            or state.get("turns", 0) not in range(4)
            or any(not UNIT.fullmatch(n) or not re.fullmatch(r"[a-f0-9]{64}", v)
                   for n, v in loaded.items())
            or any(state.get(key) and not UNIT.fullmatch(state[key])
                   for key in ("priority_after", "priority_through", "reload_after",
                               "reload_through", "fair_after", "fair_through"))):
        raise ValueError("invalid completion frontier progress")
    dirty = [n for n in names if inventory[n]["fingerprint"]
             and inventory[n]["fingerprint"] != loaded.get(n)]
    # Two passes in four go to units never loaded, when there are any, so a collector change
    # that makes every unit dirty at once doesn't hold back first loads. The third goes to a
    # unit loaded before at another fingerprint, when there is one, so a unit that keeps
    # failing its first load can't stop the reloads either. The fourth is the fair visit. Each
    # cohort has its own cursor ("priority" for first loads, "reload" for reloads), so a unit
    # that keeps failing in one cohort is retried in turn with the rest of that cohort only.
    turn = state.get("turns", 0) % 4
    fresh = [n for n in dirty if n not in loaded]
    changed = [n for n in dirty if n in loaded]
    if not dirty or turn == 3:
        lane, cursor, pool = "fair", "fair", names
    elif (turn in (0, 1) and fresh) or not changed:
        lane, cursor, pool = "priority", "priority", fresh
    else:
        lane, cursor, pool = "priority", "reload", changed
    selected, through = select_unit(
        pool, state.get(cursor + "_after", ""), state.get(cursor + "_through", ""))
    updated = {**state, "schema": 1, "loaded": {n: v for n, v in loaded.items() if n in inventory},
               "turns": (state.get("turns", 0) + 1) % 4,
               cursor + "_after": selected, cursor + "_through": through}
    return selected, names[-1], lane, updated


def digest_args(args, base):
    """With --warm-without-lock, every collector call of the campaign (the inventory, each scope's
    warm and locked collection) keeps its input digests in one directory, so each staged file,
    canonical result and Qwen input is hashed once between changes. Needs a collector that knows
    `--digest-cache`."""
    if not getattr(args, "warm_without_lock", False):
        return []
    return ["--digest-cache", str(base / DIGESTS_DIR)]


def submit_batch(qwen_root):
    """The batch recorded in a Qwen root's `submit-batch`, or None without one."""
    try:
        return (Path(qwen_root) / "submit-batch").read_text().strip()
    except FileNotFoundError:
        return None


def qwen_spool(project, qwen_root):
    """The batch spool a Qwen root's canonical 8B results arrive in: batch 9 when qwen_submit
    recorded that the root submits there (`submit-batch`, a full-resolution 8B root, #2168),
    batch 8 otherwise. A root's crop-res alone doesn't say it: a full-resolution Xiaomi-OCR-0
    root still submits to batch 108, read through --qwen-xiaomi-spool, and a root that went to
    batch 8 before keeps its results there."""
    return project / ("usnmocr/results/9" if submit_batch(qwen_root) == "9" else "usnmocr/results/8")


def xiaomi_spool(project, qwen_root):
    """The batch spool a Qwen root's Xiaomi-OCR-0 results arrive in: batch 110 when the root's
    `submit-batch` says its units went to the CPU class, batch 108 otherwise (#1776). The
    collector takes one such spool, so a root's units all go to one of the two."""
    return project / ("usnmocr/results/110" if submit_batch(qwen_root) == "110" else "usnmocr/results/108")


def completion_inventory(args, project, base, selected=None, deadline=None, limit=CALL_SECONDS,
                         log=None):
    qwen_root = project / "qwen" / args.qwen_campaign if args.qwen_campaign else base / "no-qwen"
    if args.qwen_campaign:
        # An unavailable configured reading source is not an empty reading campaign.
        with os.scandir(qwen_root / "units"):
            pass
        with os.scandir(qwen_spool(project, qwen_root)):
            pass
        # Likewise the batch its Xiaomi-OCR-0 results arrive in, 108 or 110 (#1776).
        with os.scandir(xiaomi_spool(project, qwen_root)):
            pass
    command = [
        args.collector, "quality", "collect", "--campaign", args.campaign,
        "--root", str(project / "quality" / args.campaign),
        "--spool", str(project / "usnmocr/results/0"),
        "--qwen-root", str(qwen_root),
        "--qwen-spool", str(qwen_spool(project, qwen_root)) if args.qwen_campaign else str(qwen_root),
        "--out-dir", str(base / "unused-inventory-out"),
        "--cache", str(base / "frontier-parts"), "--inventory-only", *digest_args(args, base),
    ]
    if args.qwen_campaign:
        # Xiaomi-OCR-0 units are batch 108 or 110 (#1776); their jobs read only this spool.
        command += ["--qwen-xiaomi-spool", str(xiaomi_spool(project, qwen_root))]
    if selected:
        command += ["--inventory-unit", selected]
    budget = min(limit, deadline - time.monotonic()) if deadline is not None else limit
    if budget <= 0:
        raise subprocess.TimeoutExpired(command, 0)
    result = call_collector(command, budget, "inventory-unit" if selected else "inventory", log)
    if result.returncode:
        print(result.stderr, file=sys.stderr, end="", flush=True)
    result.check_returncode()
    return json.loads(result.stdout)


def submitted_units(root, frontier):
    names = []
    for index, path in enumerate((root / "units").iterdir()):
        if frontier and index >= FRONTIER_LIMIT:
            raise ValueError("completion inventory exceeds 10000 unit entries")
        if (UNIT.fullmatch(path.name) and (path / "submitted").is_file()
                and (path / "quality.json").is_file()):
            names.append(path.name)
    return names


def refresh_inventory(args, project=Path("/project")):
    """Write the full scheduling inventory without the step lock: it only reads unit and spool
    files, and every pass still re-inventories and validates the unit it selects under the lock."""
    started = time.monotonic()
    base = project / "ops/quality-results/scoped" / args.campaign
    inventory = completion_inventory(args, project, base, deadline=started + args.inventory_budget_secs,
                                     limit=args.inventory_budget_secs)
    validate_inventory(inventory)
    with inventory_lock(base):
        atomic_json(base / INVENTORY_FILE, {"schema": 1, "generated_at": time.time(), "units": inventory})
    counts = {}
    for item in inventory.values():
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {"campaign": args.campaign, "phase": "inventory_refreshed", "units": len(inventory),
            "statuses": counts, "inventory_seconds": round(time.monotonic() - started, 1)}


def cached_inventory(base, names):
    """The last full inventory, a scheduling hint only. Units submitted since it was written wait
    for the next refresh; a unit it lists that is no longer submitted fails closed."""
    path = base / INVENTORY_FILE
    if not path.exists():
        raise ValueError("no scheduling inventory yet; the next inventory refresh writes it")
    cached = json.loads(path.read_bytes())
    if cached.get("schema") != 1 or not isinstance(cached.get("units"), dict):
        raise ValueError("invalid scheduling inventory")
    inventory = cached["units"]
    validate_inventory(inventory)
    if not set(inventory) <= set(names):
        raise ValueError("submitted inventory changed or unavailable")
    return cached, inventory


def run_loader(command, timeout=120):
    with subprocess.Popen(command, start_new_session=True, stdout=sys.stderr) as process:
        try:
            code = process.wait(timeout=timeout)
            if code:
                raise subprocess.CalledProcessError(code, command)
        except BaseException:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(process.pid, sig)
                except ProcessLookupError:
                    pass
                if sig == signal.SIGTERM:
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        pass
            process.wait()
            raise


def frontier_selection(args, base, names):
    """The unit a frontier pass collects, from the saved inventory and progress: (selected,
    through, lane, the progress to write, the inventory). Nothing is written."""
    frontier_path = base / "frontier.json"
    state = json.loads(frontier_path.read_bytes()) if frontier_path.exists() else {"schema": 1}
    if state.get("schema") != 1 or len(state.get("loaded", {})) > FRONTIER_LIMIT:
        raise ValueError("invalid completion frontier state")
    _, inventory = cached_inventory(base, names)
    state["loaded"] = {n: v for n, v in state.get("loaded", {}).items() if n in inventory}
    ack = getattr(args, "frontier_ack", None)
    if ack:
        ack = json.loads(ack)
        if (not UNIT.fullmatch(ack.get("unit", ""))
                or not re.fullmatch(r"[a-f0-9]{64}", ack.get("fingerprint", ""))):
            raise ValueError("invalid verified frontier acknowledgement")
        if ack["unit"] in inventory:
            state["loaded"][ack["unit"]] = ack["fingerprint"]
    selected, through, lane, frontier_state = select_frontier(inventory, state)
    return selected, through, lane, frontier_state, inventory


def prepare_scope(base, root, selected):
    """The selected unit's scope, its `quality/units/selected` linked to the unit (made once)."""
    source = root / "units" / selected
    scope = base / hashlib.sha256(selected.encode()).hexdigest()
    scope_units = scope / "quality/units"
    scope_units.mkdir(parents=True, exist_ok=True, mode=0o700)
    link = scope_units / "selected"
    if link.is_symlink():
        if link.readlink() != source:
            raise ValueError("scope source changed")
    elif link.exists():
        raise ValueError("scope source is not an isolated symlink")
    else:
        link.symlink_to(source, target_is_directory=True)
    return scope


def scope_command(args, project, base, scope):
    """The scope's collector call, without its output: the warm and the locked collection
    share it, so they key the unit alike."""
    qwen_root = (str(project / "qwen" / args.qwen_campaign) if args.qwen_campaign
                 else str(scope / "no-qwen"))
    command = [
        args.collector, "quality", "collect", "--campaign", args.campaign,
        "--root", str(scope / "quality"), "--spool", str(project / "usnmocr/results/0"),
        "--qwen-root", qwen_root,
        "--qwen-spool", str(qwen_spool(project, qwen_root)) if args.qwen_campaign else qwen_root,
        "--cache", str(scope / "parts"), "--max-dirty-units", "1", *digest_args(args, base),
    ]
    if args.qwen_campaign:
        command += ["--qwen-xiaomi-spool", str(xiaomi_spool(project, qwen_root))]
    return command


def warm_deferred(stderr):
    """Whether the warm collector's progress record says a unit was left for another round: an
    input changed while it was hashed and no part was stored, though the exit code is 0."""
    for line in reversed(text_of(stderr).splitlines()):
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("phase") == "warm":
            progress = event.get("progress")
            return not isinstance(progress, dict) or progress.get("deferred") is not False
    return False


def scoped_warm(args, project=Path("/project")):
    """Without the step lock: compute and store the part of the unit the next pass will select,
    so the pass, under the lock, finds it cached. A pass that selects another unit (the inventory
    or progress changed meanwhile) computes that one as before; the stored part is kept.
    A warm that stores no part (an input changed while it was hashed) is retried within its
    budget, then defers the pass. A warm that runs out of time, or is stopped by the caller's
    limit, advances the completion frontier past its unit, as a failed collection does, so the
    next pass visits another unit; that is scheduling progress, not a load acknowledgement."""
    started = time.monotonic()
    root = project / "quality" / args.campaign
    frontier = getattr(args, "completion_frontier", False)
    names = submitted_units(root, frontier)
    base = project / "ops/quality-results/scoped" / args.campaign
    frontier_state = None
    if frontier:
        selected, _, _, frontier_state, _ = frontier_selection(args, base, names)
    else:
        selected = select_unit(names, args.after, args.through)[0]
    print(json.dumps({"phase": "warm_selected", "unit": selected}), file=sys.stderr, flush=True)
    scope = prepare_scope(base, root, selected)
    command = [*scope_command(args, project, base, scope), "--warm-only"]
    budget = WARM_SECONDS - 20

    def stop(_signum, _frame):
        raise subprocess.TimeoutExpired(command, WARM_SECONDS)

    previous = None
    if threading.current_thread() is threading.main_thread():
        previous = signal.signal(signal.SIGTERM, stop)
    try:
        while True:
            remaining = budget - (time.monotonic() - started)
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, budget)
            result = call_collector(command, remaining, "warm")
            sys.stderr.write(result.stderr)
            result.check_returncode()
            if not warm_deferred(result.stderr):
                break
            print(json.dumps({"phase": "warm_retry", "unit": selected}), file=sys.stderr, flush=True)
            time.sleep(WARM_RETRY_SECONDS)
    except subprocess.TimeoutExpired as error:
        if frontier_state is not None:
            atomic_json(base / "frontier.json", frontier_state)
        raise OutOfTime("warm", selected, error.timeout) from error
    finally:
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)
    return {"campaign": args.campaign, "phase": "warmed", "unit": selected}


def scoped_collect(args, project=Path("/project")):
    pass_started = time.monotonic()
    root = project / "quality" / args.campaign
    frontier = getattr(args, "completion_frontier", False)
    deadline = pass_started + REMOTE_WORK_SECONDS if frontier else None
    names = submitted_units(root, frontier)
    base = project / "ops/quality-results/scoped" / args.campaign
    frontier_receipt = None
    if frontier:
        frontier_path = base / "frontier.json"
        selected, through, lane, frontier_state, inventory = frontier_selection(args, base, names)
        # The cached entry only chose the unit. Its current dependency key, read under the lock,
        # is the baseline the collection must match, and replaces the cached entry.
        try:
            current = completion_inventory(args, project, base, selected, deadline=deadline)
        except subprocess.TimeoutExpired as error:
            # Nothing written yet: the next pass selects this unit again.
            raise OutOfTime("inventory-unit", selected, error.timeout) from error
        if selected not in current:
            raise ValueError("selected unit missing from its completion inventory")
        validate_inventory({selected: current[selected]})
        inventory[selected] = current[selected]
        with inventory_lock(base):
            # A refresh may have written a newer file since this pass read it: update only the
            # selected entry in that one.
            latest, _ = cached_inventory(base, names)
            latest["units"][selected] = current[selected]
            atomic_json(base / INVENTORY_FILE, latest)
        frontier_receipt = {"schema": 1, "lane": lane, **inventory[selected],
                            "inventory_seconds": time.monotonic() - pass_started}
    else:
        selected, through = select_unit(names, args.after, args.through)
    job = json.loads((root / "units" / selected / "quality.json").read_bytes())
    scope = prepare_scope(base, root, selected)
    out = scope / "snapshots" / args.snapshot / "out"
    if out.parent.exists():
        raise ValueError("snapshot already exists")
    out.mkdir(parents=True, mode=0o700)
    command = [*scope_command(args, project, base, scope), "--out-dir", str(out)]
    # Hashed before the collection, so the time it takes counts against the pass's deadline.
    collector_sha256 = digest(Path(args.collector))
    started = time.time()
    log = out.parent / "collector.log"
    try:
        budget = min(CALL_SECONDS, deadline - time.monotonic()) if deadline is not None else CALL_SECONDS
        if budget <= 0:
            raise subprocess.TimeoutExpired(command, 0)
        result = call_collector(command, budget, "collect", log)
        result.check_returncode()
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        if frontier:
            # A poison canonical result must not pin either lane. This is not a load ack.
            atomic_json(frontier_path, frontier_state)
        if isinstance(error, subprocess.TimeoutExpired):
            raise OutOfTime("collect", selected, error.timeout) from error
        raise
    if frontier:
        # Reuse the canonical dependency key, not mtimes or a guessed completion filename.
        try:
            current = completion_inventory(args, project, base, selected, deadline=deadline, log=log)
        except subprocess.TimeoutExpired as error:
            # The collection stored its part, so the next visit finds it cached. No progress was
            # written: the next pass selects this unit again.
            raise OutOfTime("inventory-recheck", selected, error.timeout) from error
        if current.get(selected) != inventory[selected]:
            raise ValueError("selected completion dependencies changed during collection")
    docs = [p["doc_id"] for p in job.get("pages", [])] or [job["doc_id"]]
    receipt = {
        "schema": 1, "kind": "verified-quality-unit-partial",
        "campaign": args.campaign, "snapshot": args.snapshot,
        "campaign_complete": False, "coverage": "selected-unit-only-at-collection",
        "submitted_units_observed": len(names), "unvisited_units": len(names) - 1,
        "selected_unit": selected, "selected_job": job["id"], "selected_doc_ids": docs,
        "cycle_through": through,
        "qwen_campaign": args.qwen_campaign, "collector_sha256": collector_sha256,
        "started_at": started, "finished_at": time.time(),
        "files": {name: digest(out / name) for name in FILES},
        "snapshot_dir": str(out.parent),
        "prior_science_policy": "upsert-present-rows-only; never delete absent or unvisited rows",
    }
    if frontier:
        receipt["frontier"] = frontier_receipt
        frontier_receipt["remote_seconds"] = time.monotonic() - pass_started
    atomic_json(out.parent / "coverage.json", receipt)
    if frontier:
        # Scheduling progress is not load acknowledgement. Failed loads stay priority-eligible.
        atomic_json(frontier_path, frontier_state)
    return receipt


def validate_receipt(receipt, campaign, snapshot):
    if (receipt.get("schema") != 1 or receipt.get("kind") != "verified-quality-unit-partial"
            or receipt.get("campaign") != campaign or receipt.get("snapshot") != snapshot
            or receipt.get("campaign_complete") is not False
            or receipt.get("coverage") != "selected-unit-only-at-collection"
            or not UNIT.fullmatch(receipt.get("selected_unit", ""))
            or not UNIT.fullmatch(receipt.get("cycle_through", ""))
            or receipt["selected_unit"] > receipt["cycle_through"]
            or not re.fullmatch(r"[a-f0-9]{64}", receipt.get("selected_job", ""))
            or not re.fullmatch(r"[a-f0-9]{64}", receipt.get("collector_sha256", ""))
            or not isinstance(receipt.get("selected_doc_ids"), list)
            or not receipt["selected_doc_ids"]
            or not all(isinstance(d, str) for d in receipt["selected_doc_ids"])
            or receipt.get("submitted_units_observed", 0) < 1
            or receipt.get("unvisited_units") != receipt["submitted_units_observed"] - 1
            or set(receipt.get("files", {})) != set(FILES)
            or not all(re.fullmatch(r"[a-f0-9]{64}", d) for d in receipt["files"].values())):
        raise ValueError("invalid or nonpartial coverage receipt")
    base = f"/project/ops/quality-results/scoped/{campaign}/"
    key = hashlib.sha256(receipt["selected_unit"].encode()).hexdigest()
    if receipt.get("snapshot_dir") != f"{base}{key}/snapshots/{snapshot}":
        raise ValueError("invalid snapshot location")
    if "frontier" in receipt:
        frontier = receipt["frontier"]
        if (frontier.get("schema") != 1 or frontier.get("lane") not in {"priority", "fair"}
                or frontier.get("status") not in {"canonical-present", "pending", "failed"}
                or (frontier["status"] != "canonical-present" and frontier.get("fingerprint") is not None)
                or ((frontier["status"] == "canonical-present")
                    != bool(re.fullmatch(r"[a-f0-9]{64}", frontier.get("fingerprint") or "")))):
            raise ValueError("invalid completion frontier receipt")


def verified_load(args):
    import pyarrow.parquet as pq

    root = args.snapshot_dir
    receipt = json.loads((root / "coverage.json").read_bytes())
    validate_receipt(receipt, args.campaign, args.snapshot)
    for name in FILES:
        path = root / "out" / name
        if path.is_symlink() or not path.is_file() or digest(path) != receipt["files"][name]:
            raise ValueError("partial snapshot checksum mismatch")
    rows = pq.read_table(root / "out/pages.parquet").to_pylist()
    allowed = set(receipt["selected_doc_ids"])
    docs = {r["doc_id"] for r in rows}
    if docs and (docs != allowed or any(r["job_id"] != receipt["selected_job"] for r in rows)):
        raise ValueError("partial rows do not belong to selected unit")
    if rows:
        run_loader(
            ["/opt/usnm-quality-feed/venv/bin/python", "/opt/usnm-quality-feed/load.py",
             "results", "--campaign", args.campaign, "--engine", args.engine_image,
             "--file", str(root / "out/pages.parquet"),
             "--dsn", Path("/etc/usnm/quality-db/dsn").read_text().strip()],
        )
    return {"snapshot": args.snapshot, "campaign": args.campaign, "campaign_complete": False,
            "pages": len(docs), "reader_rows": len(rows), "selected_unit": receipt["selected_unit"]}


def host_refresh_inventory(args):
    """Refresh the scheduling inventory at most once per interval, without the BOINC server container's step lock.
    A failed refresh is reported and retried after the interval; passes keep the last one."""
    marker = args.state_dir / args.campaign / "inventory-refresh.json"
    last = json.loads(marker.read_bytes()) if marker.exists() else {}
    if time.time() - last.get("attempted_at", 0) < args.inventory_refresh_secs:
        return None
    atomic_json(marker, {**last, "attempted_at": time.time()})
    budget = args.inventory_budget_secs
    remote = [
        "pct", "exec", str(args.server_ct), "--", "podman", "exec", "-i", "usnm-boinc-server",
        "timeout", "--signal=TERM", "--kill-after=10s", f"{budget + 60}s",
        "nice", "-n", "10", "python3", "-", "--remote-inventory", "--campaign", args.campaign,
        "--collector", args.collector, "--inventory-budget-secs", str(budget),
    ]
    if args.qwen_campaign:
        remote += ["--qwen-campaign", args.qwen_campaign]
    if getattr(args, "warm_without_lock", False):
        remote += ["--warm-without-lock"]
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", f"root@{args.server_host}"]
    try:
        response = subprocess.run([*ssh, shlex.join(remote)], input=Path(__file__).read_bytes(),
                                  capture_output=True, timeout=budget + 120)
    except subprocess.TimeoutExpired:
        # The interval counts from the end of an attempt, so a refresh that used its whole
        # budget doesn't start again on the next tick. The last good report stays.
        atomic_json(marker, {**last, "attempted_at": time.time()})
        print(json.dumps({"phase": "inventory_refresh_timeout", "budget_seconds": budget}),
              file=sys.stderr, flush=True)
        return None
    if response.returncode:
        atomic_json(marker, {**last, "attempted_at": time.time()})
        print((response.stderr or b"").decode("utf-8", errors="replace"), file=sys.stderr, end="")
        print(json.dumps({"phase": "inventory_refresh_failed", "exit": response.returncode}),
              file=sys.stderr, flush=True)
        return None
    report = json.loads(response.stdout)
    atomic_json(marker, {"attempted_at": time.time(), "refreshed_at": time.time(), "report": report})
    print(json.dumps(report, sort_keys=True), file=sys.stderr, flush=True)
    return report


def out_of_time_report(stderr):
    """The remote's out-of-time line, or None."""
    for line in reversed(text_of(stderr).splitlines()):
        if line.startswith('{"phase": "collection_out_of_time"'):
            try:
                event = json.loads(line)
            except ValueError:
                return None
            unit = event.get("unit")
            return event if unit is None or (isinstance(unit, str) and UNIT.fullmatch(unit)) else None
    return None


def count_out_of_time(args, unit, clear=False):
    """Consecutive out-of-time passes per unit, kept on the host. Returns the new count."""
    path = args.state_dir / args.campaign / OUT_OF_TIME_FILE
    counts = json.loads(path.read_bytes()).get("units", {}) if path.exists() else {}
    if clear:
        if unit not in counts:
            return 0
        counts.pop(unit)
    else:
        counts[unit] = counts.get(unit, 0) + 1
    atomic_json(path, {"schema": 1, "units": counts})
    return counts.get(unit, 0)


def warm_selected(stderr):
    """The unit a remote warm said it selected, or ""."""
    for line in text_of(stderr).splitlines():
        if line.startswith('{"phase": "warm_selected"'):
            try:
                unit = json.loads(line).get("unit")
            except ValueError:
                return ""
            return unit if isinstance(unit, str) and UNIT.fullmatch(unit) else ""
    return ""


def host_warm(args, ssh, selection):
    """With --warm-without-lock, before the pass takes the step lock: the remote computes the part
    of the unit the pass will select (`scoped_warm`), niced and without the lock. A warm that fails
    lets the pass go on, which reports the collector's error under the lock. One that runs out of
    time defers the pass without the lock, and counts as an out-of-time pass of its unit."""
    remote = [
        "pct", "exec", str(args.server_ct), "--", "podman", "exec", "-i", "usnm-boinc-server",
        "timeout", "--signal=TERM", "--kill-after=10s", f"{WARM_SECONDS}s",
        "nice", "-n", "15", "python3", "-", "--remote-warm", "--campaign", args.campaign,
        "--collector", args.collector, *selection,
    ]
    try:
        response = subprocess.run([*ssh, shlex.join(remote)], input=Path(__file__).read_bytes(),
                                  capture_output=True, timeout=WARM_SECONDS + 60)
        stderr, code = response.stderr, response.returncode
    except subprocess.TimeoutExpired as error:
        stderr, code = error.stderr, None
    if stderr:
        sys.stderr.write(text_of(stderr))
        sys.stderr.flush()
    late = out_of_time_report(stderr) if code == 75 else None
    if code == 0:
        print(json.dumps({"phase": "warm_done", "unit": warm_selected(stderr)}), file=sys.stderr, flush=True)
        return
    if late is None and code not in (None, 124):
        print(json.dumps({"phase": "warm_failed", "exit": code}), file=sys.stderr, flush=True)
        return
    unit = (late or {}).get("unit") or warm_selected(stderr)
    passes = count_out_of_time(args, unit)
    print(json.dumps({"phase": "warm_deferred", "unit": unit, "consecutive": passes, "exit": 75}),
          file=sys.stderr, flush=True)
    if passes >= getattr(args, "out_of_time_passes", OUT_OF_TIME_PASSES):
        raise SystemExit(f"{unit or 'warm'}: out of time in {passes} passes in a row")
    raise SystemExit(75)


def host_pass(args):
    state_path = args.state_dir / args.campaign / "cursor.json"
    state = json.loads(state_path.read_bytes()) if state_path.exists() else {}
    after = state.get("after", "")
    through = state.get("through", "")
    if (after and not UNIT.fullmatch(after)) or (through and not UNIT.fullmatch(through)):
        raise ValueError("invalid persisted cursor")
    snapshot = uuid.uuid4().hex
    common = ["--campaign", args.campaign, "--snapshot", snapshot]
    # What chooses the unit, so a warm before the lock chooses the one the pass will.
    selection = []
    if after:
        selection += ["--after", after]
    if through:
        selection += ["--through", through]
    if args.qwen_campaign:
        selection += ["--qwen-campaign", args.qwen_campaign]
    frontier = getattr(args, "completion_frontier", False)
    if frontier:
        if not getattr(args, "no_inline_inventory", False):
            host_refresh_inventory(args)
        selection += ["--completion-frontier"]
        if state.get("frontier_ack"):
            selection += ["--frontier-ack", json.dumps(state["frontier_ack"], separators=(",", ":"))]
    warm = getattr(args, "warm_without_lock", False)
    if warm:
        selection += ["--warm-without-lock"]
    lock_wait = getattr(args, "step_lock_wait_secs", STEP_LOCK_WAIT_SECONDS)
    remote = [
        "pct", "exec", str(args.server_ct), "--", "flock", "-w", str(lock_wait), "-E", "75",
        "/run/usnm-boinc-step.lock", "sh", "-c",
        # Not exec: the shell stays to say when the lock is let go, so the hold is on record.
        'printf "%s %s\\n" ' + LOCK_ACQUIRED + ' "$(date -u +%FT%TZ)" >&2; "$@"; code=$?; '
        'printf "%s %s\\n" ' + LOCK_RELEASED + ' "$(date -u +%FT%TZ)" >&2; exit $code', "sh",
        "podman", "exec", "-i", "usnm-boinc-server",
        "timeout", "--signal=TERM", "--kill-after=10s", "240s", "python3", "-", "--remote",
        *common, "--collector", args.collector, *selection,
    ]
    ssh = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=15", f"root@{args.server_host}"]
    if warm:
        host_warm(args, ssh, selection)
    try:
        response = subprocess.run(
            [*ssh, shlex.join(remote)], input=Path(__file__).read_bytes(),
            capture_output=True, timeout=270 + lock_wait,
        )
    except subprocess.TimeoutExpired as error:
        acquired = replay_collection_diagnostics(error.stderr)
        print(json.dumps({"phase": "collection_transport_timeout", "step_lock_acquired": acquired}),
              file=sys.stderr, flush=True)
        raise
    acquired = replay_collection_diagnostics(response.stderr)
    if response.returncode:
        late = out_of_time_report(response.stderr) if response.returncode == 75 and acquired else None
        if late:
            # The remote ran out of time and let the lock go; nothing was published. Retry next
            # tick, unless this unit keeps running out of time.
            unit = late.get("unit") or ""
            passes = count_out_of_time(args, unit)
            limit = getattr(args, "out_of_time_passes", OUT_OF_TIME_PASSES)
            print(json.dumps({"phase": "collection_deferred", "unit": unit, "step": late.get("step"),
                              "consecutive": passes, "exit": 75}), file=sys.stderr, flush=True)
            if passes >= limit:
                raise SystemExit(f"{unit or 'inventory'}: out of time in {passes} passes in a row")
            raise SystemExit(75)
        phase = ("step_lock_busy" if response.returncode == 75 and not acquired
                 else "collection_failed" if acquired else "remote_admission_failed")
        print(json.dumps({"phase": phase, "exit": response.returncode}),
              file=sys.stderr, flush=True)
        if phase == "step_lock_busy":
            raise SystemExit(75)
    response.check_returncode()
    if not acquired:
        raise RuntimeError("Missing step-lock acquisition receipt; refusing snapshot transfer")
    receipt = json.loads(response.stdout)
    validate_receipt(receipt, args.campaign, snapshot)
    if frontier != ("frontier" in receipt):
        raise ValueError("completion frontier mode does not match receipt")
    host_receipt = args.state_dir / args.campaign / "receipts" / (snapshot + ".json")
    atomic_json(host_receipt, {"coverage": receipt, "verified": False, "loaded": False})
    dest = f"/var/lib/usnm-quality-feed/results/{args.campaign}/partial/{snapshot}"
    ct_run(args.ctid, ["install", "-d", "-m", "700", dest], check=True, timeout=30)
    remote_source = "/srv/usnm-boinc/project/" + receipt["snapshot_dir"].removeprefix("/project/")
    archive = subprocess.run(
        [*ssh, shlex.join(["pct", "exec", str(args.server_ct), "--",
                          "timeout", "--signal=TERM", "--kill-after=5s", "45s",
                          "tar", "-C", remote_source,
                          "-cf", "-", "coverage.json", *("out/" + name for name in FILES)])],
        capture_output=True, check=True, timeout=60,
    ).stdout
    ct_run(args.ctid, ["timeout", "--signal=TERM", "--kill-after=5s", "45s",
                       "tar", "-x", "--no-same-owner", "-C", dest],
           input=archive, check=True, timeout=60)
    load = ["timeout", "--signal=TERM", "--kill-after=10s", "150s",
            "/opt/usnm-quality-feed/venv/bin/python", "-", "--load", *common,
            "--snapshot-dir", dest, "--engine-image", args.engine_image]
    result = ct_run(args.ctid, load, input=Path(__file__).read_bytes(),
                            capture_output=True, check=True, timeout=180)
    loaded = json.loads(result.stdout)
    if (loaded.get("snapshot") != snapshot or loaded.get("campaign") != args.campaign
            or loaded.get("campaign_complete") is not False
            or loaded.get("selected_unit") != receipt["selected_unit"]):
        raise ValueError("loader receipt does not match partial snapshot")
    atomic_json(host_receipt, {"coverage": receipt, "verified": True,
                               "loaded": loaded["pages"] > 0, "load": loaded})
    count_out_of_time(args, receipt["selected_unit"], clear=True)
    cursor = {"after": receipt["selected_unit"], "through": receipt["cycle_through"],
              "last_snapshot": snapshot, "coverage": "cursor-only; no campaign freshness assertion"}
    if frontier and loaded["pages"] > 0 and receipt["frontier"]["fingerprint"]:
        cursor["frontier_ack"] = {"unit": receipt["selected_unit"],
                                  "fingerprint": receipt["frontier"]["fingerprint"]}
    atomic_json(state_path, cursor)
    return loaded


def host_passes(args, sleep=time.sleep):
    """Up to --units-per-run passes, each under its own step-lock acquisition. Another starts only
    while the run's budget has time for one; the pause between them lets a waiting bridge step
    take the lock first. A later pass finding the lock busy ends the run without an error."""
    started = time.monotonic()
    reports = []
    for index in range(args.units_per_run):
        if index:
            sleep(UNIT_GAP_SECONDS)
            # Checked after the pause, right before the pass starts.
            if time.monotonic() - started >= args.run_budget_secs:
                break
        try:
            report = host_pass(args)
        except SystemExit as error:
            if error.code == 75 and reports:
                print(json.dumps({"phase": "step_lock_busy_after_units", "units": len(reports)}),
                      file=sys.stderr, flush=True)
                break
            raise
        print(json.dumps(report, sort_keys=True), flush=True)
        reports.append(report)
    return {"campaign": args.campaign, "units": len(reports),
            "pages": sum(r.get("pages", 0) for r in reports),
            "seconds": round(time.monotonic() - started, 1)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--remote", action="store_true")
    mode.add_argument("--load", action="store_true")
    mode.add_argument("--remote-inventory", action="store_true", help=argparse.SUPPRESS)
    mode.add_argument("--remote-warm", action="store_true", help=argparse.SUPPRESS)
    mode.add_argument("--refresh-inventory-only", action="store_true",
                      help="host side: refresh the full scheduling inventory when it is due, under its own lock "
                           "(usnm-quality-inventory.service), and load nothing")
    parser.add_argument("--no-inline-inventory", action="store_true",
                        help="a loading run never refreshes the inventory itself: its own service does, so the "
                             "refresh's 13 minutes or more neither stop loading nor hold the host lock")
    parser.add_argument("--warm-without-lock", action="store_true",
                        help="collect the unit a pass will select first without the step lock "
                             "(`quality collect --warm-only`), so the pass under the lock only re-checks "
                             "its inputs; and keep one input digest directory for the campaign "
                             "(`--digest-cache`, so the collector must know that flag)")
    parser.add_argument("--inventory-lock", type=Path, default=None,
                        help="host lock of --refresh-inventory-only (default /run/usnm-quality-inventory-CAMPAIGN.lock)")
    parser.add_argument("--campaign", required=True)
    parser.add_argument("--engine-image")
    parser.add_argument("--qwen-campaign")
    parser.add_argument("--collector", default="/project/ops/quality-results/usnm-boinc")
    parser.add_argument("--snapshot")
    parser.add_argument("--snapshot-dir", type=Path)
    parser.add_argument("--after", default="")
    parser.add_argument("--through", default="")
    parser.add_argument("--completion-frontier", action="store_true",
                        help="opt in to canonical change priority with one fair visit every four passes")
    parser.add_argument("--frontier-ack", help=argparse.SUPPRESS)
    parser.add_argument("--inventory-budget-secs", type=int, default=INVENTORY_BUDGET_SECONDS,
                        help="time limit for the full scheduling inventory, run without the step lock")
    parser.add_argument("--inventory-refresh-secs", type=int, default=INVENTORY_REFRESH_SECONDS,
                        help="minimum seconds between full scheduling inventory refreshes")
    parser.add_argument("--units-per-run", type=int, default=UNITS_PER_RUN,
                        help="most units one service run collects and loads, each under its own step lock")
    parser.add_argument("--step-lock-wait-secs", type=int, default=STEP_LOCK_WAIT_SECONDS,
                        help="seconds a pass waits for the server's step lock before it ends as busy")
    parser.add_argument("--run-budget-secs", type=int, default=RUN_BUDGET_SECONDS,
                        help="no further unit starts once a run has used this many seconds")
    parser.add_argument("--out-of-time-passes", type=int, default=OUT_OF_TIME_PASSES,
                        help="a unit whose collection runs out of time defers its pass; this many in a "
                             "row for one unit fail the run")
    parser.add_argument("--server-host", default=os.environ.get("SERVER_HOST") or None,
                        help="ssh host of the BOINC server container (else SERVER_HOST)")
    parser.add_argument("--server-ct", type=int, default=os.environ.get("SERVER_CT") or None,
                        help="the BOINC server container's id (else SERVER_CT)")
    parser.add_argument("--ctid", type=ctid_arg, default=default_ctid(),
                        help="batch container id, or 'local' when running inside it")
    parser.add_argument("--state-dir", type=Path, default=Path("/var/lib/usnm-quality-feed/partial-results"))
    parser.add_argument("--lock", type=Path, default=Path("/run/usnm-quality-results.lock"))
    args = parser.parse_args(argv)
    if (not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", args.campaign)
            or (args.qwen_campaign and not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", args.qwen_campaign))
            or (args.server_host is not None and not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", args.server_host))
            or (args.server_ct is not None and args.server_ct < 1)
            or (args.after and not UNIT.fullmatch(args.after))
            or (args.through and not UNIT.fullmatch(args.through))
            or not re.fullmatch(r"/project/[A-Za-z0-9_./-]+", args.collector)
            or ".." in Path(args.collector).parts
            or (args.snapshot and not SNAPSHOT.fullmatch(args.snapshot))
            or ((args.remote or args.load) and not args.snapshot)
            or (not (args.remote or args.remote_inventory or args.remote_warm
                     or args.refresh_inventory_only)
                and not re.fullmatch(r"sha256:[a-f0-9]{64}", args.engine_image or ""))
            or not 60 <= args.inventory_budget_secs <= 7200
            or args.inventory_refresh_secs < 60
            or not 1 <= args.units_per_run <= 50
            or not 1 <= args.step_lock_wait_secs <= 300
            or not 0 <= args.run_budget_secs <= 3600
            or not 1 <= args.out_of_time_passes <= 100
            or (args.load and args.snapshot_dir is None)):
        parser.error("invalid partial collection arguments")
    os.umask(0o077)
    if args.refresh_inventory_only or not (args.remote_inventory or args.remote or args.remote_warm or args.load):
        # The host-side modes reach the BOINC server container over ssh; the modes that run
        # inside it or the batch container never use these.
        if not args.server_host:
            parser.error("the BOINC server's host is not set: pass --server-host or set SERVER_HOST")
        if args.server_ct is None:
            parser.error("the BOINC server container's id is not set: pass --server-ct or set SERVER_CT")
    if args.remote_inventory:
        report = refresh_inventory(args)
    elif args.refresh_inventory_only:
        lock_path = args.inventory_lock or Path(f"/run/usnm-quality-inventory-{args.campaign}.lock")
        with lock_path.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print(json.dumps({"phase": "inventory_lock_busy", "exit": 75}), file=sys.stderr, flush=True)
                raise SystemExit(75) from None
            report = host_refresh_inventory(args) or {"campaign": args.campaign, "phase": "inventory_not_due"}
    elif args.remote or args.remote_warm:
        try:
            report = scoped_warm(args) if args.remote_warm else scoped_collect(args)
        except OutOfTime as error:
            # Exit 75 after the lock receipt: the host defers instead of failing (see host_pass).
            print(json.dumps({"phase": "collection_out_of_time", "step": error.step, "unit": error.unit,
                              "budget_seconds": round(error.budget, 1)}), file=sys.stderr, flush=True)
            raise SystemExit(75) from None
    elif args.load:
        def terminate(signum, _frame):
            raise SystemExit(128 + signum)

        signal.signal(signal.SIGTERM, terminate)
        report = verified_load(args)
    else:
        if args.ctid is None:
            parser.error("set CTID or pass --ctid")
        with args.lock.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                print(json.dumps({"phase": "host_lock_busy", "exit": 75}),
                      file=sys.stderr, flush=True)
                raise SystemExit(75) from None
            report = host_passes(args)
    print(json.dumps(report, sort_keys=True), flush=True)


if __name__ == "__main__":
    main()
