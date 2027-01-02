#!/usr/bin/env python3
"""Native Qwen feed gate, run inside the server container under the host bridge lock.

Inventory includes every retained Qwen campaign (single-page and bundled). Submission
uses the existing Rust stage/submit commands and shared pinned models, never a new recipe,
quorum, retry identity or manually generated BOINC result.
"""
import argparse
from collections import deque
from concurrent.futures import Future
import contextlib
import fcntl
import hashlib
import json
import os
import logging
from pathlib import Path
import queue
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

# The first app version that reads each request version (qwen-auto-cohort.py keeps the same table
# for versions 1 to 4; it never admits Xiaomi-OCR-0).
REQUEST_MIN_APP = {1: 0, 2: 115, 3: 117, 4: 117, 5: 120}
# Requests with the loop guard. A server image from before #1437 refuses to submit them, so
# without --submit-binary they go with the stage binary (#1449).
GUARDED_VERSIONS = (3, 4)
# Request version 5 is Xiaomi-OCR-0's (#1776): every job pinned to it, sent to the `_x08` plan
# classes as batch 108. Every other version reads with the plan class's Qwen model, batch 8, or
# batch 9 for a root staged with --crop-res full: every 8B class but nvidia_vulkan_6gb_8b takes
# it, so a 6 GB card stays on half-resolution work (#968 A/B, #2168).
XIAOMI_VERSION = 5
XIAOMI_MODEL = "xiaomi-ocr-0-q8"
NATIVE_BATCHES = (8, 9, 108)


SUBMIT_BATCH_FILE = "submit-batch"


def claim_submit_batch(root, batch):
    """Records that a root's units go to `batch` 9 (#2168), so the collectors read its results
    from results/9; a root without the record keeps batch 8 (or 108 for Xiaomi-OCR-0). A root
    that already sent units to batch 8 can't move: its earlier results would be split from the
    rest."""
    if batch != 9:
        return
    path = root / SUBMIT_BATCH_FILE
    if path.exists():
        if path.read_text().strip() != "9":
            raise RuntimeError(f"{root}: recorded submit batch {path.read_text().strip()!r}, not 9")
        return
    if any((root / "units").glob("*/submitted")):
        raise RuntimeError(f"{root}: units already went to batch 8; stage full-resolution 8B work "
                           "into a new root")
    tmp = root / (SUBMIT_BATCH_FILE + ".tmp")
    tmp.write_text("9\n")
    try:
        os.link(tmp, path)
    except FileExistsError:
        pass
    finally:
        tmp.unlink(missing_ok=True)
    if path.read_text().strip() != "9":
        raise RuntimeError(f"{root}: another run recorded a different submit batch")


def route(prompt_version, crop_res="half"):
    """The submit target and workunit batch of a root at `prompt_version` and `crop_res`."""
    if prompt_version == XIAOMI_VERSION:
        return ("native-xiaomi", 108)
    return ("native-8b-full", 9) if crop_res == "full" else ("native-8b", 8)


def model_args(prompt_version):
    """`qwen stage`'s model pin: Xiaomi-OCR-0 for version 5, none otherwise, as before."""
    return ["--model", XIAOMI_MODEL] if prompt_version == XIAOMI_VERSION else []
YIDDISH = "yid"
# `qwen stage --bundle-size` above 1 names each bundle unit bundle-<index>-<first doc>, the index
# at least five digits.
BUNDLE_UNIT = re.compile(r"bundle-\d{5,}-.+")


def jobs(root):
    for path in sorted(root.glob("**/qwen.json")):
        yield path, json.loads(path.read_text())


# The roots are on a network share where each small-file operation is a round trip: read one after
# another, 50,000 jobs took over 35 minutes on 1 Jan 2027.
READ_THREADS = 16
READ_AHEAD = 4 * READ_THREADS  # items handed to the threads beyond the results already taken


def in_threads(call, items):
    """`[call(item) for item in items]`, up to READ_THREADS at a time: the same order, and on
    failure the error of the first item in that order that failed. Once one fails, or a signal
    ends this run, no item after it begins, and calls still running are left behind: `call` must
    only read.

    Not a ThreadPoolExecutor: the interpreter joins that one's threads when it exits, whatever
    `shutdown` was told. A read stalled on the share would keep the process, and with it the step
    lock that its parent holds until it ends. Daemon threads are not joined."""
    items = list(items)
    failures, work = [], queue.SimpleQueue()

    def worker():
        while (job := work.get()) is not None:
            n, future = job
            if failures and n > min(failures):
                continue  # nobody waits for it: the failure before it is raised
            try:
                result = call(items[n])
            except BaseException as error:
                failures.append(n)
                future.set_exception(error)
            else:
                future.set_result(result)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(min(READ_THREADS, len(items)))]
    results, ahead = [], deque()
    try:
        for thread in threads:
            thread.start()
        for n in range(len(items)):
            if len(ahead) == READ_AHEAD:
                results.append(ahead.popleft().result())
            ahead.append(Future())
            work.put((n, ahead[-1]))
        while ahead:
            results.append(ahead.popleft().result())
    except BaseException:
        failures.append(-1)  # before every item
        raise
    finally:
        for _ in threads:
            work.put(None)
    for thread in threads:
        thread.join()
    return results


# What permissions hide is skipped, and so is a directory removed or replaced since it was listed.
SKIPPED = (PermissionError, FileNotFoundError, NotADirectoryError)


def look_in(directory):
    """One directory of `find_jobs`: whether it holds a qwen.json, the directories in it, and
    whether permissions hide any of that. Errors other than SKIPPED are raised: a list cut short
    by a failing share must not pass for a whole one."""
    job, folders, hidden = False, [], False
    try:
        job = (directory / "qwen.json").exists()
    except PermissionError:
        hidden = True
    try:
        with os.scandir(directory) as listing:
            entries = list(listing)
    except SKIPPED as error:
        return job, folders, hidden or isinstance(error, PermissionError)
    for entry in entries:
        try:
            folder = entry.is_dir(follow_symlinks=False)
        except PermissionError:
            try:
                folder = not entry.is_symlink()  # unknown: look in it, unless it is a link
            except SKIPPED:
                folder, hidden = False, True
        except (FileNotFoundError, NotADirectoryError):
            folder = False  # gone, or `directory` itself was replaced by a file
        if folder:
            folders.append(directory / entry.name)
    return job, folders, hidden


def find_jobs(root):
    """The paths of `sorted(root.glob("**/qwen.json"))`. Each directory is listed in a thread of
    its own, a level at a time. As Python 3.11's glob does, `**` enters no symlinked directory and
    skips what permissions hide, but here with a warning."""
    paths, hidden = [], []
    level = [root] if root.is_dir() else []
    while level:
        below = []
        for directory, (job, folders, unread) in zip(level, in_threads(look_in, level)):
            if job:
                paths.append(directory / "qwen.json")
            if unread:
                hidden.append(directory)
            below += folders
        level = below
    if hidden:
        logging.warning("No permission to read all of %d directories: Qwen jobs in them may be missed; the first is %s",
                        len(hidden), min(hidden))
    return sorted(paths)


def entries_of(directory):
    """The paths of `directory.glob("*")`, which enters a symlinked directory. SKIPPED errors are
    not raised."""
    with contextlib.suppress(*SKIPPED):
        if directory.is_dir():
            return [directory / name for name in os.listdir(directory)]
    return []


def read_job(path):
    raw = path.read_bytes()
    return path, raw, json.loads(raw.decode())


def read_jobs(paths):
    """(path, bytes, job) of each job file: one open and one read a job, for a caller that would
    otherwise read the same file again to check or hash it (#2387)."""
    return in_threads(read_job, paths)


def jobs_once(root):
    return read_jobs(find_jobs(root))


def submitted_jobs(root):
    """`read_jobs` of the root's submitted units. Each must have a readable qwen.json."""
    def read(marker):
        unit = marker.parent
        try:
            return read_job(unit / "qwen.json")
        except FileNotFoundError as error:
            raise RuntimeError(f"Submitted unit {unit.name} has no qwen.json") from error
        except ValueError as error:
            raise RuntimeError(f"Submitted unit {unit.name} has an unreadable qwen.json: {error}") from error
    return in_threads(read, sorted((root / "units").glob("*/submitted")))


def documents(job):
    return {p["doc_id"] for p in job.get("pages", [])} or {job["doc_id"]}


def root_crop_res(root):
    """The resolution a Qwen root's crops were cut at, from its `crop-res` (qwen stage
    --crop-res); `half` without it, as every root staged before the change."""
    try:
        value = (root / "crop-res").read_text().strip()
    except FileNotFoundError:
        return "half"
    if value not in ("half", "full"):
        raise ValueError(f"{root}: unknown crop resolution {value!r}")
    return value


def root_of(qwen, path):
    """The Qwen root a job or marker under `qwen` (<share>/qwen) belongs to."""
    return qwen / path.relative_to(qwen).parts[0]


# Each root's held pages, cached beside it: walking every root's jobs over the share took 9 to
# 34 minutes on 28 Nov 2026 (30,000 jobs on NFS), on every staging pass and feed inventory.
# Staging and submitting a root change its generation (a random token) before and after they run;
# an index counts only while it carries the generation that was current before its walk began,
# so one built while a run changed the root is never trusted. A root whose subdirectories have
# changed, or whose index is older than HELD_INDEX_MAX_AGE, is walked again too. When in doubt,
# walk: a duplicate check that misses a held page is worse than a slow one.
HELD_INDEX = ".held-index.json"
HELD_GENERATION = ".held-generation"
HELD_INDEX_VERSION = 2
HELD_INDEX_MAX_AGE = 6 * 3600


def qwen_roots(qwen):
    """The Qwen roots under `qwen` (<share>/qwen), in name order."""
    try:
        return sorted(p for p in qwen.iterdir() if p.is_dir() and not p.name.startswith("."))
    except FileNotFoundError:
        return []


def held_signature(root):
    """What a change to the pages `root` holds changes: each subdirectory's name and mtime.
    Staging a page or a unit adds an entry to units/ or pages/, which moves that directory's
    mtime; the index file itself sits in the root, so writing it doesn't."""
    return sorted([entry.name, entry.stat().st_mtime_ns] for entry in os.scandir(root)
                  if entry.is_dir(follow_symlinks=False))


def walk_held(root):
    """The pages `root` holds, read from its jobs, and those it rejected as too large."""
    def held(path):
        return documents(json.loads(path.read_text()))

    def rejected(directory):
        try:
            marked = (directory / "too_large").exists()
        except PermissionError:
            marked = False
        evidence = directory / "rejected-qwen.json"
        return held(evidence) if marked and evidence.exists() else set()

    docs = set().union(*in_threads(held, find_jobs(root)))
    # Listed and checked only now: staging may have rejected a page, in a new directory or in one
    # whose job was read, while the jobs were read.
    candidates = [path for found in in_threads(entries_of, entries_of(root)) for path in found]
    return docs, set().union(*in_threads(rejected, candidates))


UNREADABLE = object()  # a generation that exists but can't be read, or is empty: never cache
HELD_ACTIVE = ".held-active"  # <share>/qwen/.held-active/<root>.<pid>.<token>.json, one per run
RUNNING = set()  # this process's markers whose held_run hasn't ended


def held_generation(root):
    """`root`'s generation token; None only when the root has none yet (never invalidated), and
    UNREADABLE when the file exists but can't be read or is empty."""
    try:
        token = (root / HELD_GENERATION).read_text().strip()
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError):
        return UNREADABLE
    return token or UNREADABLE


def proc_start(pid):
    """A process's start time in clock ticks since boot, or None once it is gone."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    return int(stat.rsplit(")", 1)[1].split()[19])


def held_runs(root):
    """The run markers for `root`: (path, record). An unreadable marker directory counts as one
    unreadable marker, so the cache is bypassed."""
    try:
        entries = list(os.scandir(root.parent / HELD_ACTIVE))
    except FileNotFoundError:
        return []
    except OSError:
        return [(None, None)]
    runs = []
    for entry in entries:
        name = entry.name
        if not name.endswith(".json") or name.count(".") < 3:
            continue
        if name[:-5].rsplit(".", 2)[0] != root.name:
            continue
        try:
            runs.append((Path(entry.path), json.loads(Path(entry.path).read_text())))
        except (OSError, ValueError):
            runs.append((Path(entry.path), None))
    return runs


def begin_held_run(root):
    """Mark a run that may change `root` as active. Raises if it can't, so the run doesn't start
    unmarked."""
    directory = root.parent / HELD_ACTIVE
    directory.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    marker = directory / f"{root.name}.{pid}.{os.urandom(4).hex()}.json"
    tmp = marker.with_suffix(".tmp")
    tmp.write_text(json.dumps({"root": root.name, "pid": pid, "start": proc_start(pid),
                               "started_at": time.time()}))
    os.replace(tmp, marker)
    return marker


def end_held_run(root, marker):
    """After a clean finish: drop this run's marker and those of runs that are provably gone (a
    readable marker whose pid is dead or was reused, or an ended run of this process). A live
    run's marker stays, and so does any other marker that can't be read or is malformed: it may
    belong to a live run, so it keeps forcing walks until someone looks at it. Best-effort: a
    marker left behind only forces walks."""
    for path, record in held_runs(root):
        if path is None:
            continue
        if path == marker:
            gone = True
        elif not isinstance(record, dict) or not isinstance(record.get("pid"), int) \
                or isinstance(record.get("pid"), bool) or record.get("root") != root.name:
            gone = False
        else:
            gone = (proc_start(record["pid"]) != record.get("start")
                    or (record["pid"] == os.getpid() and path not in RUNNING))
        if gone:
            try:
                path.unlink()
            except OSError:
                pass


@contextlib.contextmanager
def held_run(root):
    """Around anything that may change what `root` holds (a stage or a submit). While the run's
    marker exists no reader reads or writes `root`'s index. A run that fails, or is killed and
    never reaches this code again, leaves its marker, so readers walk until a later run on the
    root finishes cleanly and clears it."""
    marker = begin_held_run(root)
    RUNNING.add(marker)
    clean = False
    try:
        invalidate_held(root)
        yield
        clean = True
    finally:
        RUNNING.discard(marker)
        invalidate_held(root)
        if clean:
            end_held_run(root, marker)


def root_held(root, now=None):
    """`walk_held(root)`, from the root's index while it is current. Walks, and caches nothing,
    while any run on the root is marked active (or a killed one left its marker) or the root's
    generation is unreadable."""
    now = time.time() if now is None else now
    path = root / HELD_INDEX
    generation = held_generation(root)
    active = bool(held_runs(root))
    signature = held_signature(root)
    if not active and generation is not UNREADABLE:
        try:
            index = json.loads(path.read_text())
            if (index["v"] == HELD_INDEX_VERSION and index["generation"] == generation
                    and index["signature"] == signature and 0 <= now - index["built_at"] < HELD_INDEX_MAX_AGE):
                return set(index["docs"]), set(index["too_large"])
        except (OSError, ValueError, KeyError, TypeError):
            pass
    docs, too_large = walk_held(root)
    # The index records the generation read before the walk. If a run started or changed the root
    # during the walk, the generation has moved on and no reader trusts this index.
    after = held_generation(root)
    if (not active and generation is not UNREADABLE and after is not UNREADABLE and after == generation
            and not held_runs(root) and held_signature(root) == signature):
        tmp = root / f"{HELD_INDEX}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
        try:
            tmp.write_text(json.dumps({"v": HELD_INDEX_VERSION, "built_at": now, "generation": generation,
                                       "signature": signature, "docs": sorted(docs),
                                       "too_large": sorted(too_large)}))
            os.replace(tmp, path)
        except OSError:
            # An unwritable root, or a failed write: the walk's answer stands, uncached.
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
    return docs, too_large


def invalidate_held(root):
    """Move `root` to a new generation, before and after a run changes what it holds, so no index
    built before or during the run is used. Raises if the root can't be marked, so a run that
    can't invalidate doesn't go on. A root that doesn't exist yet has no index to distrust; its
    run's active marker covers it until the run ends."""
    if not root.is_dir():
        return
    tmp = root / f"{HELD_GENERATION}.{os.getpid()}.{os.urandom(4).hex()}.tmp"
    tmp.write_text(os.urandom(16).hex() + "\n")
    os.replace(tmp, root / HELD_GENERATION)
    try:
        (root / HELD_INDEX).unlink()
    except FileNotFoundError:
        pass


def held_elsewhere(share, root, reread_half=False):
    """The pages another Qwen root than `root` already holds, which a run never stages again.
    With `reread_half` (a full-resolution re-read, #968 A/B), pages held only by roots that cut
    their crops at half resolution don't count: those are the pages being read again. Pages in
    any full-resolution root still do, so the ordinary duplicate protection stands."""
    elsewhere = set()
    for other in qwen_roots(share / "qwen"):
        if other == root:
            continue
        if reread_half and root_crop_res(other) == "half":
            continue
        elsewhere.update(root_held(other)[0])
    return elsewhere


def inventory(share, project, batch=8, documents_held=False):
    """The queue counts, app versions and free space that admission reads, and with
    `documents_held` the pages every Qwen root holds (`--inventory`, for the feed's picker).

    Only `--inventory` walks the roots: reading every root's jobs over the share took about nine
    minutes on 28 Nov 2026 (30,000 jobs), and a publication or a transaction does it while it
    holds the bridge step lock, which kept every other step on the server waiting."""
    qwen = share / "qwen"
    seen, full = set(), set()
    for root in (qwen_roots(qwen) if documents_held else ()):
        docs, too_large = root_held(root)
        seen.update(docs | too_large)
        if root_crop_res(root) == "full":
            full.update(docs | too_large)
    php = """
chdir(%s);
require_once("boinc_db.inc");
$app = BoincApp::lookup("name='usnm_qwen'");
if (!$app) throw new RuntimeException("Qwen app missing");
$native = "appid=".intval($app->id)." AND batch=%d AND canonical_resultid=0 AND error_mask=0";
$db = BoincDb::get();
// Counted, not loaded: this runs under the step lock, and the queue can be thousands of results deep.
$ready = $db->count("result", "appid=".intval($app->id)." AND server_state=2");
$running = $db->count("result", "appid=".intval($app->id)." AND server_state=4");
$unresolved = $db->count("workunit", $native);
$fresh = $db->count("workunit", $native." AND min_quorum=2 AND target_nresults=2"
    ." AND (SELECT COUNT(*) FROM result r WHERE r.workunitid=workunit.id)=2"
    ." AND (SELECT COUNT(*) FROM result r WHERE r.workunitid=workunit.id"
    ." AND r.server_state=2 AND r.hostid=0 AND r.outcome=0 AND r.validate_state=0"
    ." AND r.sent_time=0 AND r.received_time=0)=2"
    ." AND NOT EXISTS (SELECT 1 FROM assignment a WHERE a.workunitid=workunit.id)");
$versions = [];
foreach (BoincAppVersion::enum("appid=".intval($app->id)." AND deprecated=0") as $v)
    $versions[] = ["plan_class"=>$v->plan_class, "platformid"=>intval($v->platformid),
                   "version_num"=>intval($v->version_num)];
echo json_encode(["ready"=>intval($ready), "dispatched"=>intval($running),
    "fresh_pairs"=>intval($fresh), "unresolved_native"=>intval($unresolved),
    "app_versions"=>$versions, "min_version"=>intval($app->min_version)]);
""" % (json.dumps(str(project / "html/inc")), batch)
    counts = json.loads(subprocess.check_output(["php", "-r", php], text=True))
    free = min(shutil.disk_usage(path).free
               for path in (share, share / "quality", project / "download"))
    if not documents_held:
        return {**counts, "free_bytes": free}
    # full_documents: the pages a full-resolution root holds, all a --reread-half feed skips.
    return {**counts, "documents": sorted(seen), "full_documents": sorted(full), "free_bytes": free}


def assert_submitted(root):
    uncertain = sorted(root.glob("units/*/submitting"))
    # Only the job files' names are needed here; the audit reads them next, after a publication in
    # --phase verify.
    pending = [p for p in sorted((root / "units").glob("**/qwen.json")) if not (p.parent / "submitted").exists()]
    if uncertain or pending:
        raise RuntimeError(f"Qwen submission incomplete: {len(uncertain)} uncertain, {len(pending)} without receipts")


def source_fingerprint(page):
    if (not isinstance(page, dict)
            or not re.fullmatch(r"[a-z0-9]{1,16}_\d{4}-\d{2}-\d{2}_ed-\d+_seq-\d+", page.get("doc_id", ""))
            or not re.fullmatch(r"[a-z]+_[a-zA-Z0-9]+", page.get("batch", ""))
            or type(page.get("batch_version")) is not int or not 1 <= page["batch_version"] <= 99
            or type(page.get("bytes")) is not int or page["bytes"] < 1
            or not re.fullmatch(r"[a-f0-9]{64}", page.get("sha256", ""))):
        raise ValueError("invalid bounded source-status membership")
    return {k: page[k] for k in ("doc_id", "batch", "batch_version", "bytes", "sha256")}


def source_bindings(root, job):
    bindings = {}
    for member in job.get("pages") or [job]:
        path = root.parent.parent / "quality" / root.name / "texts" / (
            member["doc_id"] + ".image-provenance.json")
        if not path.exists():
            logging.warning("Native source provenance unavailable: %s", path)
            continue
        binding = json.loads(path.read_text())
        image = member["input"]
        source = source_fingerprint(binding["source"])
        if (binding["schema"] != 1 or source != binding["source"] or source["doc_id"] != member["doc_id"]
                or binding["jpeg"] != {k: image[k] for k in ("bytes", "sha256")}):
            raise ValueError("native image provenance does not bind to job: " + str(path))
        bindings[member["doc_id"]] = binding
    return bindings


def terminal_source(unit):
    receipt = unit / "source-provenance.json"
    if not receipt.exists():
        logging.warning("Terminal source provenance unavailable: %s", unit)
        return None
    record = json.loads(receipt.read_text())
    raw = (unit / "quality.json").read_bytes()
    quality = json.loads(raw)
    binding = record["binding"]
    source = source_fingerprint(binding["source"])
    if (type(record["schema"]) is not int or record["schema"] != 1
            or record["quality_sha256"] != hashlib.sha256(raw).hexdigest()
            or type(binding["schema"]) is not int or binding["schema"] != 1
            or source != binding["source"]
            or source["doc_id"] != unit.name or quality["doc_id"] != unit.name
            or binding["jpeg"] != {k: quality["inputs"]["page"][k] for k in ("bytes", "sha256")}):
        raise ValueError("changed or unbound terminal source provenance: " + str(receipt))
    return source


def source_status(share, project, sample):
    frozen = [source_fingerprint(json.loads(line)) for line in sample.splitlines() if line.strip()]
    pages = [page["doc_id"] for page in frozen]
    if not pages or len(pages) > 10000 or len(set(pages)) != len(pages):
        raise ValueError("invalid bounded source-status membership")
    expected = {p["doc_id"]: p for p in frozen}
    wanted = set(pages)
    states = {doc: {"status": "pending", "workunit_ids": []} for doc in pages}
    audited = {}
    terminals = []
    for campaign in sorted((share / "qwen").glob("*")):
        if not campaign.is_dir():
            continue
        receipt = campaign / "audit.json"
        audit_rows = json.loads(receipt.read_text()) if receipt.exists() else {}
        for path, job in jobs(campaign):
            members = documents(job) & wanted
            if not members:
                continue
            row = audit_rows.get(job["id"])
            if row:
                if (row["job_sha256"] != hashlib.sha256(path.read_bytes()).hexdigest()
                        or not (path.parent / "submitted").is_file()
                        or row["batch"] not in NATIVE_BATCHES or row["min_quorum"] != 2
                        or row["target_nresults"] != 2
                        or type(row["workunit_id"]) is not int or row["workunit_id"] < 1):
                    raise ValueError("changed or unbound native source audit: " + str(path))
            for doc in members:
                if not row:
                    if (not states[doc]["workunit_ids"]
                            and states[doc]["status"] not in (
                                "source_conflict", "source_provenance_unavailable")):
                        states[doc]["status"] = "pending_audit"
                    continue
                states[doc]["workunit_ids"].append(row["workunit_id"])
                binding = row.get("source_bindings", {}).get(doc)
                member = next(p for p in job.get("pages") or [job] if p["doc_id"] == doc)
                if doc not in row.get("source_bindings", {}) and (campaign / "recovered-provenance").is_dir():
                    from qwen_provenance import recovered_binding
                    binding = recovered_binding(campaign, job, row, member, path.parent / "submitted")
                if binding is None:
                    states[doc]["status"] = "source_provenance_unavailable"
                elif (not isinstance(binding, dict) or binding.get("schema") != 1
                      or binding.get("source") != expected[doc]
                      or binding.get("jpeg") != {k: member["input"][k] for k in ("bytes", "sha256")}):
                    states[doc]["status"] = "source_conflict"
                else:
                    if states[doc]["status"] not in ("source_conflict", "source_provenance_unavailable"):
                        states[doc]["status"] = "published"
                        if "reconstructed_at" in binding:
                            states[doc]["provenance"] = "verified_reconstruction"
                    audited[row["workunit_id"]] = row
        for layout in ("units", "pages"):
            for disposition in ("no_crops", "too_large"):
                for marker in (campaign / layout).glob("*/" + disposition):
                    doc = marker.parent.name
                    if doc in wanted:
                        terminals.append((doc, marker, disposition))
    # Inspect all retained bindings; publication takes precedence only over matching
    # dispositions and unbound legacy markers, never over conflicting evidence.
    for doc, marker, disposition in terminals:
        binding = terminal_source(marker.parent)
        if binding is not None and binding != expected[doc]:
            states[doc]["status"] = "source_conflict"
        elif not states[doc]["workunit_ids"]:
            if binding is None and states[doc]["status"] != "source_conflict":
                states[doc]["status"] = "source_provenance_unavailable"
            elif states[doc]["status"] not in (
                    "source_conflict", "source_provenance_unavailable"):
                states[doc]["status"] = disposition
    ids = sorted(audited)
    totals = {"published_workunits": len(ids), "agreed_workunits": 0, "unsent_replicas": 0,
              "running_replicas": 0, "returned_replicas": 0, "invalid_replicas": 0,
              "error_workunits": 0, "history_unavailable_workunits": 0,
              "source_conflict_pages": sum(state["status"] in (
                  "source_conflict", "source_provenance_unavailable") for state in states.values())}
    if ids:
        php = """
chdir(%s);
require_once("boinc_db.inc");
$rows = BoincDb::get()->enum_general('stdClass',
    "SELECT w.id,w.canonical_resultid,w.error_mask,"
    ."SUM(r.server_state=2) AS unsent,SUM(r.server_state=4) AS running,"
    ."SUM(r.received_time>0) AS returned,SUM(r.validate_state=2) AS invalid "
    ."FROM workunit w LEFT JOIN result r ON r.workunitid=w.id "
    ."WHERE w.id IN (%s) GROUP BY w.id,w.canonical_resultid,w.error_mask");
echo json_encode($rows);
""" % (json.dumps(str(project / "html/inc")), ",".join(map(str, ids)))
        rows = json.loads(subprocess.check_output(["php", "-r", php], text=True))
        observed = {int(row["id"]) for row in rows}
        if not observed <= set(ids):
            raise ValueError("native source report returned unexpected workunits")
        missing = set(ids) - observed
        totals["history_unavailable_workunits"] = len(missing)
        for state in states.values():
            if (missing.intersection(state["workunit_ids"])
                    and state["status"] not in ("source_conflict", "source_provenance_unavailable")):
                state["status"] = "native_history_unavailable"
        for row in rows:
            totals["agreed_workunits"] += int(row["canonical_resultid"]) > 0
            totals["error_workunits"] += int(row["error_mask"]) != 0
            for name in ("unsent", "running", "returned", "invalid"):
                totals[name + "_replicas"] += int(row[name] or 0)
    return {"pages": states, **totals}


def assert_processed(root, sample, found=None):
    """`found` is the root's submitted units as `submitted_jobs(root)` gave them, when the caller
    has them. Then a submitted page must be in one of those: one sent since has not been audited."""
    bundled = None
    audited = None if found is None else set().union(*(documents(job) for _, _, job in found))
    for line in sample.read_text().splitlines():
        doc = json.loads(line)["doc_id"]
        if not re.fullmatch(r"[a-z0-9]+_\d{4}-\d{2}-\d{2}_ed-\d+_seq-\d+", doc):
            raise RuntimeError("Invalid source document identity")
        unit = root / "units" / doc
        if (unit / "qwen.json").exists() and (unit / "submitted").exists() and (audited is None or doc in audited):
            continue
        if (unit / "no_crops").exists():
            continue
        if (unit / "too_large").exists() and (unit / "rejected-qwen.json").exists():
            continue
        # A bundled root (--bundle-size above 1) stages each page under pages/ and submits it
        # in a bundle under units/. A page too large for any bundle keeps its own qwen.json.
        page = root / "pages" / doc
        if (page / "no_crops").exists():
            continue
        if (page / "too_large").exists() and any((page / f).exists() for f in ("rejected-qwen.json", "qwen.json")):
            continue
        # An under-filled last bundle's pages wait under pages/ for the next chunk (qwen stage
        # --max-hold-secs, #1435): staged and marked, they are this chunk's disposition.
        if (page / "qwen.json").exists() and (page / "held").exists():
            continue
        if bundled is None:
            # Only a bundled root's submitted units' jobs are read, not every staged one. A root
            # of single pages (no pages/) reads none, as before bundles.
            if found is None:
                found = submitted_jobs(root) if (root / "pages").is_dir() else []
            bundled = set().union(*(documents(job) for _, _, job in found if job.get("pages")))
        if doc in bundled:
            continue
        raise RuntimeError(f"Chunk still has an unprocessed native source: {doc}; retain READY")


def held_pages(root):
    """Pages an earlier run held back from an under-filled last bundle (qwen stage
    --max-hold-secs, #1435): they wait under pages/ with a held marker and go out with a later
    run's bundles, so admission and submission count them with the run's own pages."""
    return sum(1 for marker in (root / "pages").glob("*/held") if (marker.parent / "qwen.json").exists())


def unsubmitted_units(root):
    """Staged units with no submission marker: a run stopped after packing them. Admission and
    submission count them, so a later run, idle or not, sends them."""
    return sum(1 for job in (root / "units").glob("*/qwen.json") if not (job.parent / "submitted").exists())


def assert_bundle_layout(root, bundle_size):
    """A bundled campaign has a root of its own. A root staged with bundles can't go back to
    single pages, and bundling a root that already holds single-page units would mix both. Any
    unit directory not named as a bundle was staged one page per unit, whatever its marker and
    whether or not pages/ exists."""
    if bundle_size == 1 and (root / "pages").is_dir():
        raise RuntimeError(f"Root {root.name} was staged with bundles; keep its --bundle-size")
    units = root / "units"
    if bundle_size > 1 and units.is_dir():
        unit = next((p.name for p in units.iterdir() if p.is_dir() and not BUNDLE_UNIT.fullmatch(p.name)), None)
        if unit is not None:
            raise RuntimeError(f"Root {root.name} holds {unit}, a unit not named as a bundle; "
                               "a bundled campaign starts in a new root")


def unreadable_versions(state, prompt_version):
    """Dispatchable app versions that can't read the request. With app.min_version 0 the feeder
    loads only the newest per platform and plan class, otherwise everything from min_version up."""
    newest = {}
    for row in state["app_versions"]:
        key = (row["plan_class"], row["platformid"])
        newest[key] = max(newest.get(key, 0), row["version_num"])
    minimum = state["min_version"]
    return sorted((row["plan_class"], row["platformid"], row["version_num"])
                  for row in state["app_versions"]
                  if (row["version_num"] >= minimum if minimum
                      else row["version_num"] == newest[(row["plan_class"], row["platformid"])])
                  and row["version_num"] < REQUEST_MIN_APP[prompt_version])


def assert_request_cohort(job, prompt_version):
    """Yiddish is read at version 4 and only Yiddish is: a guarded root never mixes them."""
    if prompt_version in GUARDED_VERSIONS and (job["language"] == YIDDISH) != (prompt_version == 4):
        raise RuntimeError(f"Language {job['language']} does not belong at request version {prompt_version}: "
                           f"{job['doc_id']}")


def assert_root_request_version(a, root, found=None):
    """`found` is the jobs to check as `read_jobs` gave them, when the caller has them."""
    for job in [job for _, job in jobs(root)] if found is None else [job for _, _, job in found]:
        if job.get("prompt_version") != a.prompt_version:
            raise RuntimeError(f"Root {a.campaign} holds request version {job.get('prompt_version')}, "
                               f"not {a.prompt_version}; a version gets its own root")


def publication_jobs(root, receipted):
    """The units' jobs a publication must read, and whether they are all of them. It holds the
    bridge step lock and the root is on the share, so it reads only the unsent units' jobs while
    every submitted unit has a receipt: the preparation before it read them all with no lock held,
    and --phase verify reads the submitted ones after it. When the counts differ (a run stopped
    before its verify, a receipt or a unit is gone) and there is something to send, it reads all
    the units, to compare the unsent ones with those that went out."""
    paths = sorted((root / "units").glob("*/qwen.json"))
    unsent = [path for path in paths if not (path.parent / "submitted").exists()]
    whole = bool(unsent) and len(paths) - len(unsent) != receipted
    return read_jobs(paths if whole else unsent), whole


def read_receipt(root):
    """audit.json's rows by job id, and its bytes (None without one)."""
    receipt = root / "audit.json"
    raw = receipt.read_bytes() if receipt.exists() else None
    return (json.loads(raw) if raw is not None else {}), raw


def check_units(a, root, found, verified, whole=True):
    """Checks the jobs in `found` against each other and the audit receipt's rows, and gives the
    directories of the pending units. Raises on anything to reconcile. Without `whole`, units are
    missing from `found`, so a receipt with no unit there is no error."""
    assert_root_request_version(a, root, found)
    # A verify takes no step lock, so the marker may be that of a publication still running. The
    # unit counts as unsent there, and the next admission or publication stops on a marker left over.
    if a.phase != "verify" and list(root.glob("units/*/submitting")):
        raise RuntimeError("Uncertain Qwen submission: reconcile existing markers against BOINC, never replay")
    pending = []
    seen = set()
    units = root / "units"
    for path, job_bytes, job in found:
        if units not in path.parents:
            continue
        if job["id"] in seen:
            raise RuntimeError(f"Duplicate staged Qwen identity: {job['id']}; reconcile, never replay")
        seen.add(job["id"])
        previous = verified.get(job["id"])
        if previous is not None and previous["job_sha256"] != hashlib.sha256(job_bytes).hexdigest():
            raise RuntimeError(f"Previously audited Qwen job changed: {path}; reconcile, never replay")
        if not (path.parent / "submitted").exists():
            if previous is not None and a.phase == "publish":
                # The same identity as a submitted unit, or a submitted unit that lost its marker.
                raise RuntimeError(f"Previously audited Qwen job is unsent: {path}; reconcile, never replay")
            pending.append(path.parent)
    if whole and set(verified) - seen:
        raise RuntimeError("Previously audited Qwen job missing or identity changed; reconcile, never replay")
    return pending


def staged_units(a, root):
    """Checks the root's staged jobs against each other and the audit receipt: the pending units'
    directories, the audited jobs and the receipt's bytes. Raises on anything to reconcile."""
    # The receipt is read before the units are listed: a --phase verify that adds rows meanwhile
    # must not make a unit sent after the listing look like a missing one.
    verified, raw = read_receipt(root)
    # One read of every job in the root serves the version check, the identity check and the
    # comparison with the audit receipt. A publication leaves out the pages the units were packed
    # from too: a campaign keeps every page it ever staged (33,000 in one on 26 Dec 2026).
    found, whole = publication_jobs(root, len(verified)) if a.phase == "publish" else (jobs_once(root), True)
    return check_units(a, root, found, verified, whole), verified, raw


def admission(a, state, root):
    pending, verified, raw = staged_units(a, root)
    # The host's thin pool has the same floor as the filesystems but can't be read in here, so the
    # shipper passes what it read. Without it, only the filesystems count.
    pool_free = getattr(a, "pool_free_bytes", None)
    free = state["free_bytes"] if pool_free is None else min(state["free_bytes"], pool_free)
    reserve = a.max_pages * a.reserve_mib * 1024**2
    if a.phase == "publish":
        # The submission copies each unit's files, and a bundle's strip can be far larger than one
        # page's reserve. The unit count still sets the queue limits below.
        reserve = max(reserve, sum(f.stat().st_size for unit in pending for f in unit.iterdir()))
    reason = None
    unreadable = unreadable_versions(state, a.prompt_version)
    if unreadable:
        reason = "dispatchable_app_cannot_read_request"
    elif 2 * (state["fresh_pairs"] + a.max_pages) > a.max_ready:
        reason = "fresh_original_watermark"
    elif state["unresolved_native"] + a.max_pages > a.max_unresolved:
        reason = "unresolved_native_ceiling"
    elif free - reserve < a.min_free_gb * 1024**3:
        reason = "reserved_input_free_space"
    decision = {
        "status": "deferred" if reason else "admitted",
        "phase": "preflight" if a.preflight else "locked_recheck",
        "campaign": a.campaign, "reason": reason, "reserve_pages": a.max_pages,
        "fresh_pairs": state["fresh_pairs"], "max_ready_replicas": a.max_ready,
        "unresolved_native": state["unresolved_native"], "max_unresolved": a.max_unresolved,
        "free_bytes": state["free_bytes"], "pool_free_bytes": pool_free, "reserve_mib_per_page": a.reserve_mib,
        "reserve_bytes": reserve,
        "min_free_gb": a.min_free_gb, "pending_staged_units": len(pending),
        "audit_total": len(verified), "prompt_version": a.prompt_version,
        "unreadable_app_versions": unreadable,
        "audit_sha256": hashlib.sha256(raw).hexdigest() if raw is not None else None,
        "ready_retained": True, "publication_attempted": False,
    }
    if a.preflight:
        decision["transferred_pages"] = 0
    if reason or a.preflight:
        print(json.dumps(decision, sort_keys=True), flush=True)
    if reason:
        raise SystemExit(75)


def sync_receipts(root):
    """Puts audit.json's last rename on disk: the shipper forgets that a root owes a verify once
    the verify reports success, so a crash after that must not bring the older file back."""
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def add_receipts(root, new):
    """Adds `new` rows to the root's audit.json and gives all its rows. Two verifies, or a verify
    and a subset transaction, can run at once: each reads the file again under a lock of its own,
    adds its rows and replaces the file whole, so neither loses the other's. A row that is there
    already stays as it is, and one that disagrees is an error."""
    receipt = root / "audit.json"
    with (root / ".audit.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        verified, _ = read_receipt(root)
        for identity, row in new.items():
            previous = verified.setdefault(identity, row)
            if any(previous.get(key) != value for key, value in row.items() if key != "audited_at"):
                raise RuntimeError(f"Previously audited Qwen job has another receipt: {identity}; "
                                   "reconcile, never replay")
        tmp = receipt.with_suffix(".tmp")
        with tmp.open("w") as f:
            json.dump(verified, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        tmp.replace(receipt)
        sync_receipts(root)
    return verified


def audit(root, project, batch=8, found=None):
    """`found` is the units to audit as `read_jobs` gave them, when the caller has them."""
    verified, _ = read_receipt(root)
    pending = {}
    expected = {}
    bindings = {}
    for path, job_bytes, job in jobs_once(root / "units") if found is None else found:
        digest = hashlib.sha256(job_bytes).hexdigest()
        if verified.get(job["id"], {}).get("job_sha256") != digest:
            pending[str(path)] = digest
            expected[job["id"]] = digest
            bindings[job["id"]] = source_bindings(root, job)
    if not pending:
        sync_receipts(root)  # a verify that died after its rename may have left these rows unsynced
        return {"verified_new": 0, "verified_total": len(verified)}
    php = """
chdir(%s);
require_once("boinc_db.inc");
$verified = [];
foreach (json_decode(stream_get_contents(STDIN), true, 512, JSON_THROW_ON_ERROR) as $path => $sha) {
    if (hash_file("sha256", $path) !== $sha) throw new RuntimeException("Job changed during audit");
    $job = json_decode(file_get_contents($path), true, 512, JSON_THROW_ON_ERROR);
    if (!preg_match('/^[a-f0-9]{64}$/D', $job["id"])) throw new RuntimeException("Bad identity");
    $rows = BoincWorkunit::enum("name='usnm_qwen_".$job["id"]."'");
    if (count($rows) !== 1) throw new RuntimeException("Missing or duplicate scientific identity");
    $wu = $rows[0];
    if (intval($wu->batch) !== %d || intval($wu->min_quorum) !== 2 || intval($wu->target_nresults) !== 2)
        throw new RuntimeException("Unexpected native routing or quorum");
    $verified[$job["id"]] = ["job_sha256"=>$sha, "workunit_id"=>intval($wu->id), "batch"=>%d,
                             "min_quorum"=>2, "target_nresults"=>2];
}
echo json_encode($verified);
""" % (json.dumps(str(project / "html/inc")), batch, batch)
    new = json.loads(subprocess.check_output(["php", "-r", php], input=json.dumps(pending), text=True))
    if set(new) != set(expected) or any(row["job_sha256"] != expected[job] for job, row in new.items()):
        raise RuntimeError("Incomplete or changed scientific audit receipt")
    for identity, result in new.items():
        result["audited_at"] = time.time()
        if bindings[identity]:
            result["source_bindings"] = bindings[identity]
    verified = add_receipts(root, new)
    return {"verified_new": len(new), "verified_total": len(verified),
            "workunit_ids": [v["workunit_id"] for v in new.values()]}


def verify(a):
    """--phase verify: the whole root's check after a publication, with no step lock held. It
    audits every submitted unit, and with --sample checks that each page of the chunk has its
    outcome. Units still unsent are the next publication's: another preparation may be staging.
    It prints how many there are, because a publication that is still running may send them after
    this has listed the submitted ones: the shipper then verifies the root once more."""
    root = a.share / "qwen" / a.campaign
    if not root.is_dir():
        raise RuntimeError(f"Root {a.campaign} does not exist; nothing to verify")
    _, batch = route(a.prompt_version, root_crop_res(root))
    verified, _ = read_receipt(root)  # before the units are listed, as in staged_units
    # Counted before the submitted ones are listed, so a unit sent in between is counted here.
    unsent = unsubmitted_units(root)
    found = submitted_jobs(root)
    check_units(a, root, found, verified)
    print(json.dumps({"campaign": a.campaign, "phase": "verified", "unsent_units": unsent,
                      **audit(root, a.project, batch, found)}, sort_keys=True))
    if a.sample:
        assert_processed(root, a.sample, found)


def selected_jobs(root, file, wanted):
    selected = []
    for path in sorted((root / "units").glob("*/" + file)):
        job = json.loads(path.read_text())
        members = documents(job)
        if not members.intersection(wanted):
            continue
        if not members <= set(wanted) and not (path.parent / "submitted").is_file():
            raise RuntimeError("pending unit crosses shipment membership: " + str(path))
        selected.append((path, job))
    selected.sort(key=lambda item: min(wanted.index(doc) for doc in documents(item[1]) if doc in wanted))
    return selected


def publication_rows(project, selected, app, batch=8):
    """Reconcile by exact scientific identity, not command exit or a marker alone."""
    import qwen_shipment as shipment
    expected = {str(path): shipment.file_hash(path) for path, _ in selected}
    php = """
chdir(%s);
require_once("boinc_db.inc");
$appname = %s;
$app = BoincApp::lookup("name='".$appname."'");
if (!$app) throw new RuntimeException("Application missing");
$out = [];
foreach (json_decode(stream_get_contents(STDIN), true, 512, JSON_THROW_ON_ERROR) as $path => $sha) {
    if (hash_file("sha256", $path) !== $sha) throw new RuntimeException("Job changed during reconciliation");
    $job = json_decode(file_get_contents($path), true, 512, JSON_THROW_ON_ERROR);
    if (!preg_match('/^[a-f0-9]{64}$/D', $job["id"])) throw new RuntimeException("Bad identity");
    $name = $appname."_".$job["id"];
    $rows = BoincWorkunit::enum("name='".$name."'");
    if (count($rows) > 1) throw new RuntimeException("Duplicate scientific identity");
    if (!$rows) continue;
    $wu = $rows[0];
    if (intval($wu->appid) !== intval($app->id) || intval($wu->min_quorum) !== 2 ||
        intval($wu->target_nresults) !== 2 || ($appname === "usnm_qwen" && intval($wu->batch) !== %d) ||
        strpos($wu->xml_doc, $job["id"]."_".($appname === "usnm_qwen" ? "qwen" : "quality")."_json") === false)
        throw new RuntimeException("Unexpected scientific input, routing or quorum");
    $out[$job["id"]] = ["job_sha256"=>$sha, "workunit_id"=>intval($wu->id),
        "batch"=>intval($wu->batch), "min_quorum"=>2, "target_nresults"=>2];
}
echo json_encode((object)$out);
""" % (json.dumps(str(project / "html/inc")), json.dumps(app), batch)
    rows = json.loads(subprocess.check_output(["php", "-r", php], input=json.dumps(expected), text=True))
    known = {job["id"]: shipment.file_hash(path) for path, job in selected}
    if not isinstance(rows, dict) or not set(rows) <= known.keys() or any(
            row["job_sha256"] != known[identity] or type(row["workunit_id"]) is not int
            or row["workunit_id"] < 1 or row["min_quorum"] != 2 or row["target_nresults"] != 2
            or (app == "usnm_qwen" and row["batch"] != batch) for identity, row in rows.items()):
        raise RuntimeError("changed publication reconciliation")
    return rows


def reconcile(project, selected, app, batch=8):
    import qwen_shipment as shipment
    rows = publication_rows(project, selected, app, batch)
    for path, job in selected:
        unit = path.parent
        name = app + "_" + job["id"]
        for marker in ("submitting", "submitted"):
            if (unit / marker).exists() and (unit / marker).read_text() != name:
                raise RuntimeError("changed submission journal: " + str(unit))
        if job["id"] in rows:
            if not (unit / "submitted").exists() or (unit / "submitting").exists():
                # Positive authoritative evidence repairs an interrupted publication.
                # Absence never licenses deleting a submitting marker.
                marker = unit / "submitting"
                if not marker.exists():
                    marker.write_text(name)
                with marker.open("rb") as stream:
                    import os
                    os.fsync(stream.fileno())
                marker.replace(unit / "submitted")
            else:
                with (unit / "submitted").open("rb") as stream:
                    import os
                    os.fsync(stream.fileno())
            shipment.sync_dir(unit)
        elif any((unit / marker).exists() for marker in ("submitting", "submitted")):
            raise RuntimeError("publication history unavailable/uncertain; retain journals, never replay")
    return rows


def recipe_inputs(a):
    import qwen_shipment as shipment
    binary = Path(shutil.which(a.stage_binary) or a.stage_binary)
    places = a.share / "quality" / a.campaign / "places.txt"
    if not places.exists():
        places = a.share / "quality/v1-wave9/places.txt"
    return {"native_engine": json.loads(a.engine_plan.read_bytes())["engine"],
            "stage_binary": {"bytes": binary.stat().st_size, "sha256": shipment.file_hash(binary)},
            "places": {"bytes": places.stat().st_size, "sha256": shipment.file_hash(places)}}


def quality_source_binding(quality, member, recipe, *, create=False):
    """Only newly staged jobs may acquire an export/reader binding."""
    import qwen_shipment as shipment
    doc = member["source"]["doc_id"]
    receipt = quality / "shipment-quality" / (doc + ".json")
    if not create and not receipt.is_file():
        raise RuntimeError("unbound retained quality reader/text inputs; explicit reconciliation required")
    existing = json.loads(receipt.read_text()) if receipt.is_file() else None
    layout = existing["layout"] if existing else next(
        (name for name in ("pages", "units") if (quality / name / doc / "quality.json").is_file()), None)
    if layout not in ("pages", "units"):
        raise RuntimeError("bound quality source job unavailable")
    path = quality / layout / doc / "quality.json"
    expected = {"schema": 1, "member": member, "recipe": recipe, "layout": layout,
                "quality_sha256": shipment.file_hash(path)}
    if existing is not None and existing != expected:
        raise RuntimeError("changed retained quality reader/text binding; explicit reconciliation required")
    job = json.loads(path.read_text())
    if job["doc_id"] != doc or job.get("pages"):
        raise RuntimeError("invalid bound quality source job")
    if (job["engine"]["image"] != recipe["engine_image"]
            or {key: job["inputs"]["places"][key] for key in ("bytes", "sha256")} != recipe["places"]):
        raise RuntimeError("quality source job recipe changed")
    if create:
        shipment.check_file(path.parent / "texts.json",
                            {key: job["inputs"]["texts"][key] for key in ("bytes", "sha256")})
        shipment.freeze(receipt, expected)
    return job


def archive_provenance(quality, member, input_dir=None):
    import qwen_shipment as shipment
    doc = member["source"]["doc_id"]
    rel = f"texts/{doc}.loc-provenance.json"
    expected = member["files"].get(rel)
    if expected is None:
        raise RuntimeError("missing frozen archive provenance; explicit reconciliation required")
    path = (input_dir if input_dir is not None else quality) / rel
    shipment.check_file(path, expected)
    provenance = json.loads(path.read_bytes())
    if (provenance.get("doc_id") != doc
            or provenance.get("sha256") != member["files"][f"scans/{doc}.xml"]["sha256"]
            or not provenance.get("archive") or not provenance.get("member")
            or int(provenance.get("archive_bytes", 0)) <= 0):
        raise RuntimeError("archive provenance does not bind source ALTO")
    if provenance["sha256"] != member["quality_alto"]["sha256"]:
        raise RuntimeError("archive provenance does not bind prepared ALTO; explicit reconciliation required")
    if input_dir is not None:
        shipment.freeze_file(quality / rel, path, expected)


def transaction_quality(a, value, input_dir, quality):
    import qwen_shipment as shipment
    docs = [member["source"]["doc_id"] for member in value["members"]]
    # Refuse a pre-existing, unsubmitted bundle spanning the reservation before
    # quality stage could repack it. Completed bundles remain immutable.
    staged = selected_jobs(quality, "quality.json", docs)
    staged_docs = set().union(*(documents(job) for _, job in staged))
    for member in value["members"]:
        doc = member["source"]["doc_id"]
        archive_provenance(quality, member, input_dir)
        binding_path = quality / "texts" / (doc + ".image-provenance.json")
        incoming = json.loads((input_dir / "texts" / binding_path.name).read_text())
        existing = [quality / layout / doc / "quality.json" for layout in ("pages", "units")]
        retained = (doc in staged_docs or any(path.exists() for path in existing)
                    or any((path.parent / marker).exists() for path in existing
                           for marker in ("submitting", "submitted")))
        if retained or (quality / "shipment-quality" / (doc + ".json")).exists():
            quality_source_binding(quality, member, value["recipe"])
        if retained and not binding_path.exists():
            raise RuntimeError("legacy/unbound quality source; retain transaction")
        shipment.freeze(binding_path, incoming)
        shipment.freeze(quality / "shipment-sources" / (doc + ".json"), member)
        for path in existing:
            if path.exists():
                job = json.loads(path.read_text())
                for field, expected in (("page", member["files"][f"scans/{doc}.jpg"]), ("alto", member["quality_alto"])):
                    if {k: job["inputs"][field][k] for k in ("bytes", "sha256")} != expected:
                        raise RuntimeError("changed retained quality input")
    recipe = value["recipe"]
    places = quality / "places.txt"
    shipment.freeze_file(places, places if places.exists() else a.share / "quality/v1-wave9/places.txt",
                         recipe["places"])
    langs = sorted({member["sample"]["lang"] for member in value["members"]})
    subprocess.run([a.stage_binary, "quality", "function-words", "--out-dir", str(quality / "function-words"),
                    *[arg for lang in langs for arg in ("--lang", lang)]], check=True)
    subprocess.run([
        a.stage_binary, "quality", "stage", "--sample", str(input_dir / "sample.jsonl"),
        "--root", str(quality), "--group", a.campaign, "--texts-dir", str(input_dir / "texts"),
        "--scans-dir", str(input_dir / "scans"), "--places", str(quality / "places.txt"),
        "--function-words-dir", str(quality / "function-words"), "--readers", recipe["readers"],
        "--engine-image", recipe["engine_image"], "--max-pages", str(len(docs)),
        "--bundle-size", str(recipe["bundle_size"])], check=True)
    for member in value["members"]:
        quality_source_binding(quality, member, recipe, create=True)


def transaction_native_sources(root, value):
    states = {}
    for member in value["members"]:
        doc = member["source"]["doc_id"]
        unit = root / "units" / doc
        if terminal_source(unit) != member["source"]:
            raise RuntimeError("legacy/unbound native source: " + doc)
        if (unit / "qwen.json").exists():
            job = json.loads((unit / "qwen.json").read_text())
            if (job.get("pages") or job["doc_id"] != doc
                    or job["prompt_version"] != value["recipe"]["prompt_version"]
                    or job["language"] != member["sample"]["lang"]
                    or {key: job["input"][key] for key in ("bytes", "sha256")} != member["files"][f"scans/{doc}.jpg"]):
                raise RuntimeError("transaction requires bound single-page native jobs at its request version")
            states[doc] = "pending"
        elif (unit / "no_crops").exists():
            states[doc] = "no_crops"
        elif (unit / "too_large").exists() and (unit / "rejected-qwen.json").exists():
            states[doc] = "too_large"
        else:
            raise RuntimeError("native source has no bound disposition: " + doc)
    return states


def check_transaction_jobs(value, native, quality_jobs, engine):
    expected = {member["source"]["doc_id"]: member for member in value["members"]}
    counts = {doc: 0 for doc in expected}
    for _, job in native:
        if job["engine"] != engine or engine != value["recipe"]["native_engine"]:
            raise RuntimeError("native job engine changed")
        if (job["v"] != 1 or job["group"] != value["recipe"]["campaign"]
                or job["gpu_timeout_secs"] != 14400 or job["cpu_timeout_secs"] != 7200
                or job["max_tokens_per_1000px2"] != 4):
            raise RuntimeError("native job staging parameters changed")
    for path, job in quality_jobs:
        if job["engine"]["image"] != value["recipe"]["engine_image"]:
            raise RuntimeError("quality job engine changed")
        if {key: job["inputs"]["places"][key] for key in ("bytes", "sha256")} != value["recipe"]["places"]:
            raise RuntimeError("quality job places changed")
        for page in job.get("pages") or [job]:
            doc = page["doc_id"]
            if doc not in expected:
                continue
            member = expected[doc]
            archive_provenance(path.parent.parent.parent, member)
            counts[doc] += 1
            if page["language"] != member["sample"]["lang"] or page["group"] != value["recipe"]["campaign"]:
                raise RuntimeError("quality job recipe changed")
            retained = quality_source_binding(path.parent.parent.parent, member, value["recipe"])
            if (page["readers"] != retained["readers"]
                    or any(page["inputs"]["texts"][key] != retained["inputs"]["texts"][key]
                           for key in ("bytes", "sha256"))):
                raise RuntimeError("quality job reader/text inputs changed")
            words = page.get("function_words", [])
            if (not isinstance(words, list)
                    or (words or job["function_words"]) != retained["function_words"]
                    or any(page[key] != retained[key] for key in ("crop_seed", "k_crops"))):
                raise RuntimeError("quality job staging parameters changed")
            for name, expected_input in (("page", member["files"][f"scans/{doc}.jpg"]), ("alto", member["quality_alto"])):
                if {key: page["inputs"][name][key] for key in ("bytes", "sha256")} != expected_input:
                    raise RuntimeError("quality job is not bound to shipment inputs")
    if any(count != 1 for count in counts.values()):
        raise RuntimeError("quality source is missing or duplicated; retain parent")


def verify_acknowledgement(a, tx, value, receipt):
    """Durable positive receipts survive BOINC history purging; unbound markers do not."""
    import qwen_shipment as shipment
    docs = [member["source"]["doc_id"] for member in value["members"]]
    root = a.share / "qwen" / a.campaign
    states = transaction_native_sources(root, value)
    native = selected_jobs(root, "qwen.json", docs)
    quality_jobs = selected_jobs(a.share / "quality" / a.campaign, "quality.json", docs)
    engine = json.loads((tx / "engine.json").read_text())
    if engine != value["recipe"]["native_engine"]:
        raise RuntimeError("changed frozen native engine")
    check_transaction_jobs(value, native, quality_jobs, engine)
    audited = json.loads((root / "audit.json").read_text()) if native else {}
    for kind, selected, app in (("native", native, "usnm_qwen"), ("quality", quality_jobs, "usnm_quality")):
        intent = {job["id"]: shipment.file_hash(path) for path, job in selected}
        if json.loads((tx / (kind + "-intent.json")).read_text()) != intent:
            raise RuntimeError("acknowledged job changed")
        rows = receipt.get(kind + "_workunits", {})
        if set(rows) != set(intent):
            raise RuntimeError("unbound publication acknowledgement")
        for path, job in selected:
            row = rows[job["id"]]
            if (row["job_sha256"] != intent[job["id"]] or row["min_quorum"] != 2 or row["target_nresults"] != 2
                    or type(row["workunit_id"]) is not int or row["workunit_id"] < 1
                    or (path.parent / "submitting").exists()
                    or (path.parent / "submitted").read_text() != app + "_" + job["id"]):
                raise RuntimeError("publication acknowledgement changed")
            if kind == "native":
                audit_row = audited.get(job["id"], {})
                if (row["batch"] != route(value["recipe"]["prompt_version"], root_crop_res(root))[1]
                        or row.get("source_bindings") != source_bindings(root, job)
                        or any(audit_row.get(key) != item for key, item in row.items())):
                    raise RuntimeError("native acknowledgement lost bound audit")
                states[job["doc_id"]] = "published"
    if (receipt.get("schema") != 1 or receipt.get("transaction_id") != value["id"]
            or receipt.get("parent_id") != value["parent"]["id"] or receipt.get("status") != "acknowledged"
            or not receipt.get("native_acknowledged") or not receipt.get("quality_acknowledged")
            or receipt["members"] != {doc: {"native": states[doc], "quality": "published"} for doc in docs}):
        raise RuntimeError("incomplete transaction acknowledgement")


def run_transaction(a):
    """Called only by the shipper under /run/usnm-boinc-step.lock."""
    import qwen_shipment as shipment
    if not re.fullmatch(r"[a-f0-9]{64}", a.transaction):
        raise ValueError("invalid transaction identity")
    tx = a.share / "qwen-shipments" / a.campaign / a.transaction
    input_dir = tx / "input"
    if a.upload and not re.fullmatch(r"upload-[a-f0-9]{32}", a.upload):
        raise ValueError("invalid shipment upload")
    upload = tx / a.upload if a.upload else None
    if not input_dir.exists():
        if upload is None:
            raise RuntimeError("transaction upload missing; retain parent")
        value = shipment.validate(json.loads((upload / "manifest.json").read_text()))
        if value["id"] != a.transaction:
            raise ValueError("upload transaction identity changed")
        shipment.verify_payload(upload, value)
        shipment.sync_payload(upload)
        upload.rename(input_dir)
        shipment.sync_dir(tx)
    value = shipment.validate(json.loads((input_dir / "manifest.json").read_text()))
    if value["id"] != a.transaction or value["recipe"]["campaign"] != a.campaign:
        raise ValueError("transaction route changed")
    if a.prompt_version != value["recipe"]["prompt_version"]:
        raise ValueError("transaction request version changed")
    shipment.verify_payload(input_dir, value)
    shipment.freeze(tx / "manifest.json", value)
    docs = [member["source"]["doc_id"] for member in value["members"]]
    a.max_pages = len(docs)
    members_path = tx / "members.json"
    shipment.freeze(members_path, docs)
    root = a.share / "qwen" / a.campaign
    quality = a.share / "quality" / a.campaign
    record_path = tx / "receipt.json"
    receipt = json.loads(record_path.read_text()) if record_path.exists() else {
        "schema": 1, "transaction_id": value["id"], "parent_id": value["parent"]["id"],
        "members": {doc: {"native": "pending", "quality": "pending"} for doc in docs},
        "publication_attempted": False, "native_acknowledged": False, "quality_acknowledged": False}
    if (receipt.get("transaction_id") != value["id"] or receipt.get("parent_id") != value["parent"]["id"]
            or set(receipt["members"]) != set(docs)):
        raise ValueError("receipt membership changed")
    assert_root_request_version(a, root)
    if receipt.get("status") == "acknowledged":
        verify_acknowledgement(a, tx, value, receipt)
        print(json.dumps({"transaction_receipt": receipt}, sort_keys=True), flush=True)
        return
    receipt.update(status="in_progress", phase="locked_preflight")
    shipment.save(record_path, receipt)
    try:
        if any(value["recipe"][key] != item for key, item in recipe_inputs(a).items()):
            raise RuntimeError("changed frozen staging recipe")
        state = inventory(a.share, a.project, route(a.prompt_version, root_crop_res(root))[1])
        if state["free_bytes"] - len(docs) * a.reserve_mib * 1024**2 < a.min_free_gb * 1024**3:
            receipt.update(shipment.publication_evidence(receipt),
                           phase="locked_storage", reason="reserved_input_free_space", reserve_pages=len(docs))
            raise SystemExit(75)
        elsewhere = held_elsewhere(a.share, root, getattr(a, "reread_half", False))
        for member in value["members"]:
            row = member["sample"]
            if (row["lang"] in ("", "und") or (row["lang"] == "eng" and not getattr(a, "allow_english", False))
                    or row["doc_id"] in elsewhere):
                raise RuntimeError("English, unclassified or duplicate transaction source")
            assert_request_cohort({"language": row["lang"], "doc_id": row["doc_id"]}, a.prompt_version)
        engine = value["recipe"]["native_engine"]
        shipment.freeze(tx / "engine.json", engine)
        transaction_quality(a, value, input_dir, quality)
        with held_run(root):
            subprocess.run([
                a.stage_binary, "qwen", "stage", "--quality-root", str(quality), "--root", str(root),
                "--engine-image", engine["image"], "--engine-llama", engine["llama"],
                "--engine-weights", engine["weights"], "--max-pages", str(len(docs)),
                "--gpu-timeout-secs", "14400", "--cpu-timeout-secs", "7200", "--bundle-size", "1",
                "--prompt-version", str(a.prompt_version), *model_args(a.prompt_version),
                *crop_args(a), "--members", str(members_path)], check=True)
        states = transaction_native_sources(root, value)
        native = selected_jobs(root, "qwen.json", docs)
        quality_jobs = selected_jobs(quality, "quality.json", docs)
        check_transaction_jobs(value, native, quality_jobs, engine)
        for kind, selected in (("native", native), ("quality", quality_jobs)):
            shipment.freeze(tx / (kind + "-intent.json"),
                            {job["id"]: shipment.file_hash(path) for path, job in selected})
        audited, _ = read_receipt(root)
        for path, job in native:
            previous = audited.get(job["id"])
            if previous and (previous.get("job_sha256") != shipment.file_hash(path)
                             or previous.get("source_bindings") != source_bindings(root, job)):
                raise RuntimeError("legacy/unbound or changed native audit; explicit reconciliation required")
        target, batch = route(a.prompt_version, root_crop_res(root))
        native_rows = reconcile(a.project, native, "usnm_qwen", batch)
        reconcile(a.project, quality_jobs, "usnm_quality")
        # Published replays do not consume new queue capacity; disk reservation
        # remains the exact transferred subset, including terminal dispositions.
        state = inventory(a.share, a.project, batch)
        pending = sum(job["id"] not in native_rows for _, job in native)
        reason = None
        if unreadable_versions(state, a.prompt_version) and pending:
            reason = "dispatchable_app_cannot_read_request"
        elif 2 * (state["fresh_pairs"] + pending) > a.max_ready and pending:
            reason = "fresh_original_watermark"
        elif state["unresolved_native"] + pending > a.max_unresolved and pending:
            reason = "unresolved_native_ceiling"
        elif state["free_bytes"] - len(docs) * a.reserve_mib * 1024**2 < a.min_free_gb * 1024**3:
            reason = "reserved_input_free_space"
        receipt.update(reserve_pages=len(docs), pending_native=pending, reason=reason,
                       phase="locked_recheck")
        if reason:
            receipt.update(shipment.publication_evidence(receipt))
            if native_rows:
                receipt["status"] = "partial"
            raise SystemExit(75)
        receipt.update(phase="native_submit", publication_attempted=True)
        shipment.save(record_path, receipt)
        with held_run(root):
            subprocess.run([a.stage_binary, "qwen", "submit", "--root", str(root), "--project", str(a.project),
                            "--target", target, "--model-dir", str(a.models), "--max-units", str(len(docs)),
                            "--members", str(members_path),
                            *(["--before-opening"] if a.before_opening else [])], check=True)
        native_rows = reconcile(a.project, native, "usnm_qwen", batch)
        if set(native_rows) != {job["id"] for _, job in native}:
            raise RuntimeError("native publication incomplete")
        for path, job in native:
            row = native_rows[job["id"]]
            row["source_bindings"] = source_bindings(root, job)
            previous = audited.get(job["id"])
            if previous and any(previous.get(k) != row[k] for k in row):
                raise RuntimeError("legacy/unbound or changed native audit; explicit reconciliation required")
            states[job["doc_id"]] = "published"
        add_receipts(root, {identity: {**row, "audited_at": time.time()} for identity, row in native_rows.items()})
        shipment.sync_dir(root)
        for doc, state in states.items():
            receipt["members"][doc]["native"] = state
        receipt["native_workunits"] = native_rows
        receipt.update(native_acknowledged=True, phase="quality_submit")
        shipment.save(record_path, receipt)
        subprocess.run([a.stage_binary, "quality", "submit", "--root", str(quality),
                        "--project", str(a.project), "--max-units", str(len(docs)),
                        "--members", str(members_path)], check=True)
        quality_rows = reconcile(a.project, quality_jobs, "usnm_quality")
        if set(quality_rows) != {job["id"] for _, job in quality_jobs}:
            raise RuntimeError("quality publication incomplete")
        receipt["quality_workunits"] = quality_rows
        for doc in docs:
            receipt["members"][doc]["quality"] = "published"
        receipt.update(quality_acknowledged=True, status="acknowledged", phase="complete")
    except BaseException:
        if receipt["status"] == "in_progress":
            receipt["status"] = ("partial" if receipt["native_acknowledged"]
                                 else "uncertain" if receipt["publication_attempted"] else "failed")
        raise
    finally:
        shipment.save(record_path, receipt)
        print(json.dumps({"transaction_receipt": receipt}, sort_keys=True), flush=True)


def retire_parent(a):
    import qwen_shipment as shipment
    base = a.share / "qwen-shipments" / a.campaign
    records = []
    parent = None
    covered = []
    for path in base.glob("*/manifest.json"):
        value = shipment.validate(json.loads(path.read_text()))
        if value["parent"]["id"] != a.retire_parent:
            continue
        if parent is not None and value["parent"] != parent:
            raise RuntimeError("conflicting parent retirement")
        parent = value["parent"]
        receipt = json.loads((path.parent / "receipt.json").read_text())
        if (receipt.get("transaction_id") != value["id"] or receipt.get("parent_id") != a.retire_parent
                or receipt.get("status") != "acknowledged" or not receipt.get("native_acknowledged")
                or not receipt.get("quality_acknowledged")
                or set(receipt["members"]) != {m["source"]["doc_id"] for m in value["members"]}
                or any(row["native"] not in ("published", "no_crops", "too_large")
                       or row["quality"] != "published" for row in receipt["members"].values())):
            raise RuntimeError("parent still has unacknowledged members")
        verify_acknowledgement(a, path.parent, value, receipt)
        records.append(path.parent)
        covered.extend(member["source"] for member in value["members"])
    if not parent or covered != parent["sources"]:
        # Directory iteration has no semantic order; compare fingerprints and
        # require a disjoint, complete cover, not merely equal page counts.
        if (not parent or len(covered) != len(parent["sources"])
                or sorted(covered, key=lambda p: p["doc_id"]) != sorted(parent["sources"], key=lambda p: p["doc_id"])):
            raise RuntimeError("incomplete or overlapping parent acknowledgement")
    shipment.freeze(base / ("retired-" + a.retire_parent + ".json"), {
        "schema": 1, "parent": parent, "transactions": sorted(path.name for path in records)})
    for path in records:
        if (path / "input").exists():
            shutil.rmtree(path / "input")
            shipment.sync_dir(path)
        for upload in path.glob("upload-*"):
            if upload.is_dir() and re.fullmatch(r"upload-[a-f0-9]{32}", upload.name):
                shutil.rmtree(upload)
        shipment.sync_dir(path)
    print(json.dumps({"retired_parent": a.retire_parent}))


@contextlib.contextmanager
def stage_roots_lock(share, wait_secs=None):
    """One lock for every root's duplicate-page check and staging, taken by `--phase prepare` and by
    a subset transaction (the step lock no longer orders them). With `wait_secs`, a lock still held
    after that long exits 75 (deferred) instead of waiting: a transaction holds the step lock, and a
    preparation can stage for minutes."""
    (share / "qwen").mkdir(parents=True, exist_ok=True)
    with (share / "qwen" / ".stage-roots.lock").open("a") as lock:
        if wait_secs is None:
            fcntl.flock(lock, fcntl.LOCK_EX)
        else:
            deadline = time.monotonic() + wait_secs
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        print(json.dumps({"status": "deferred", "reason": "staging_in_progress"}), flush=True)
                        raise SystemExit(75) from None
                    time.sleep(1)
        yield


def chunk_jobs(a, quality):
    """The quality.json of each page this run may stage: with --sample the chunk's own, none with
    --held-only, otherwise the whole campaign's. A campaign grows to tens of thousands of pages on
    the share, and reading them all kept the staging lock from every other root. A page with no
    quality.json (LoC had no scan of it) is left out here; publication checks each page's outcome."""
    if getattr(a, "held_only", False):
        return []
    if getattr(a, "sample", None) is None:
        return [*quality.glob("pages/*/quality.json"), *quality.glob("units/*/quality.json")]
    paths = []
    for doc in dict.fromkeys(json.loads(line)["doc_id"] for line in a.sample.read_text().splitlines()):
        if not re.fullmatch(r"[a-z0-9]+_\d{4}-\d{2}-\d{2}_ed-\d+_seq-\d+", doc):
            raise RuntimeError("Invalid source document identity")
        # As in qwen stage --members: a page not under pages/ may be an older one under units/.
        path = next((p for p in (quality / layout / doc / "quality.json" for layout in ("pages", "units"))
                     if p.exists()), None)
        if path is not None:
            paths.append(path)
    return paths


def stage_root(a, root, quality, new_pages):
    """The pages this run stages into `root`, after the checks that no page is English, unclassified
    or already in another root. The checks and the staging hold one lock for every root: the bridge
    step lock used to keep two campaigns' shippers from staging one page into two roots, and
    `--phase prepare` no longer holds it."""
    with stage_roots_lock(a.share):
        _stage_root(a, root, quality, new_pages)


def _stage_root(a, root, quality, new_pages):
    elsewhere = held_elsewhere(a.share, root, getattr(a, "reread_half", False))
    paths = chunk_jobs(a, quality)
    for path in paths:
        job = json.loads(path.read_text())
        if (job["language"] in ("", "und") or (job["language"] == "eng" and not getattr(a, "allow_english", False))
                or job["doc_id"] in elsewhere):
            raise RuntimeError(f"Refusing English, unclassified or duplicate page: {path}")
        assert_request_cohort(job, a.prompt_version)
    # A chunk with no page to stage names none, and stages none: only held pages can be packed.
    sampled = getattr(a, "sample", None) is not None
    chunked = [path.parent.name for path in paths] if sampled else []
    engine = json.loads(a.engine_plan.read_text())["engine"]
    stage = [a.stage_binary, "qwen", "stage", "--quality-root", str(quality), "--root", str(root),
             "--engine-image", engine["image"], "--engine-llama", engine["llama"],
             "--engine-weights", engine["weights"], "--max-pages", str(new_pages if chunked or not sampled else 0),
             "--gpu-timeout-secs", "14400", "--cpu-timeout-secs", "7200", "--bundle-size", str(a.bundle_size),
             "--prompt-version", str(a.prompt_version), *model_args(a.prompt_version), *crop_args(a)]
    if a.page_records is not None:
        stage += ["--page-records", str(a.page_records)]
    with tempfile.NamedTemporaryFile("w", prefix="qwen-members-", suffix=".json") as members:
        if chunked:
            json.dump(chunked, members)
            members.flush()
            stage += ["--members", members.name]
            if a.bundle_size > 1:
                # This feed publishes the whole root, so a bundle may mix chunks (held pages do).
                stage.append("--pack-whole-root")
        with whole_step(), held_run(root):
            subprocess.run(stage, check=True)


def crop_args(a):
    """`qwen stage`'s --crop-rule and --crop-res, only when set: a stage binary from before
    #2164 knows neither, and a root without them is a fixed-600, half-resolution root."""
    args = []
    if getattr(a, "crop_rule", None):
        args += ["--crop-rule", a.crop_rule]
    if getattr(a, "crop_res", None):
        args += ["--crop-res", a.crop_res]
    return args


# This preparation's client: whether it is gone, and whether a step runs that must finish first.
CLIENT = {"gone": False, "in_step": False}


@contextlib.contextmanager
def whole_step():
    """Around a child that must not be killed half-way (staging, the shared models' copy): if the
    client goes away meanwhile, the preparation stops when the step has ended."""
    CLIENT["in_step"] = True
    try:
        yield
    finally:
        CLIENT["in_step"] = False
    if CLIENT["gone"]:
        raise SystemExit(CLIENT_GONE)


CLIENT_GONE = "the shipper went away; preparation stopped"


def stop_with_client(fd=0):
    """Ends this preparation when the shipper that asked for it goes away. `podman exec` leaves
    the process running after its client dies, and an orphan would wait for the staging lock and
    then keep it from every later preparation. The shipper writes `hold` to stdin, a pipe
    (`podman exec -i`), and keeps it open. A pipe that closes before the whole line came counts as
    gone too. A stdin that is no pipe (/dev/null: a shipper from before this) or that says
    something else is not watched, nor is a closed one. A step that has begun finishes first
    (whole_step)."""
    try:
        mode = os.fstat(fd).st_mode
    except OSError:
        return
    if not (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)):
        return
    main_thread = threading.main_thread().ident

    def gone(signum, frame):
        CLIENT["gone"] = True
        if not CLIENT["in_step"]:
            signal.signal(signal.SIGUSR1, signal.SIG_IGN)
            raise SystemExit(CLIENT_GONE)

    def watch():
        try:
            line = b""
            while line != b"hold\n":
                byte = os.read(fd, 1)
                if not byte:
                    break
                line += byte
                if not b"hold\n".startswith(line):
                    return
            while byte:
                byte = os.read(fd, 4096)
        except OSError:
            return
        # To the main thread by name: that interrupts a wait for the lock.
        signal.pthread_kill(main_thread, signal.SIGUSR1)

    signal.signal(signal.SIGUSR1, gone)
    threading.Thread(target=watch, daemon=True).start()


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--share", type=Path, default=Path("/project"))
    ap.add_argument("--project", type=Path, default=Path("/project/usnmocr"))
    ap.add_argument("--inventory", action="store_true")
    ap.add_argument("--recipe-inputs", action="store_true", help="Read-only staging input fingerprints")
    ap.add_argument("--source-status", action="store_true")
    ap.add_argument("--preflight", action="store_true",
                    help="Read-only admission before transferring a READY chunk; exit 75 on capacity deferral")
    ap.add_argument("--transaction", help="Frozen subset identity; run under the existing host bridge mutex")
    ap.add_argument("--upload", help="Unique, completed transfer directory to adopt under the bridge mutex")
    ap.add_argument("--retire-parent", help="Retire input copies only after a complete two-application acknowledgement")
    ap.add_argument("--campaign")
    ap.add_argument("--engine-plan", type=Path)
    ap.add_argument("--models", type=Path)
    ap.add_argument("--sample", type=Path, help="READY chunk; every source needs a terminal native disposition")
    isolated_stage = Path(__file__).with_name("usnm-boinc-stage")
    ap.add_argument("--stage-binary", default=str(isolated_stage) if isolated_stage.is_file() else "usnm-boinc")
    ap.add_argument("--submit-binary",
                    help="submit every request version with this binary (the image's usnm-boinc once it is "
                         "from #1437 on); without it, versions 3 and 4 submit with --stage-binary")
    ap.add_argument("--phase", choices=("all", "prepare", "publish", "verify"), default="all",
                    help="all (the default): admit, stage, submit and audit in one run, as the bridge step "
                         "lock holder. prepare: admit, stage and stage the shared models, which needs no "
                         "step lock. publish: admit again and submit what is staged, the part that takes "
                         "it. verify: after each publish, with no step lock and no admission, audit what "
                         "was submitted and check the --sample pages; until it succeeds the chunk isn't done")
    ap.add_argument("--max-pages", type=int, default=100)
    ap.add_argument("--bundle-size", type=int, default=1,
                    help="Pages per native unit, 1 to 32 (#1435). Above 1 the root keeps bundling for good, "
                         "so a bundled campaign starts in a new root; never with --transaction")
    ap.add_argument("--page-records", type=Path,
                    help="With --bundle-size above 1, the directory `qwen compare --pages` writes: stage "
                         "packs each page a page-v1 verdict settled as disagreed into one new bundle (#1435)")
    ap.add_argument("--crop-rule", choices=("fixed-600", "block-share-60"),
                    help="qwen stage's crop width rule (#2164); the root records it. Needs a stage "
                         "binary from #2164 on")
    ap.add_argument("--crop-res", choices=("half", "full"),
                    help="the resolution the feed staged the page images at (its --full-res is "
                         "full); the root records it and collectors tag every reading with it. "
                         "Needs a stage binary from this change on")
    ap.add_argument("--reread-half", action="store_true",
                    help="with --crop-res full: a re-read root may stage pages that only "
                         "half-resolution roots hold (#968 A/B); pages any full-resolution root "
                         "holds stay refused")
    ap.add_argument("--held-only", action="store_true",
                    help="With --bundle-size above 1 and no chunk: stage and submit only the held pages "
                         "whose hold has run out (#1435); admission counts every held page")
    ap.add_argument("--prompt-version", type=int, choices=(1, 2, 3, 4, 5), default=1,
                    help="Request version to stage; every dispatchable app version must read it. 5 is "
                         "Xiaomi-OCR-0 (#1776): jobs pinned to it, sent to the _x08 classes as batch 108")
    ap.add_argument("--allow-english", action="store_true",
                    help="With --prompt-version 5 only: stage English pages too (the Xiaomi-OCR-0 English "
                         "pilot, #1867). Every other root refuses English, as before")
    ap.add_argument("--before-opening", action="store_true",
                    help="submit although every plan class for these units is closed; only for a "
                         "set whose range is opened straight after (the binary must know the flag)")
    ap.add_argument("--max-ready", type=int, default=1000,
                    help="Fresh native original replicas, not host-ineligible retry replicas")
    ap.add_argument("--max-unresolved", type=int, default=2000)
    ap.add_argument("--reserve-mib", type=int, default=64,
                    help="Conservative incremental bytes per new page on every backing filesystem")
    ap.add_argument("--min-free-gb", type=int, default=50)
    ap.add_argument("--pool-free-bytes", type=int,
                    help="Free bytes of the host's thin pool, which only the host can read: admission "
                         "uses the lower of this and the filesystems' free space. Without it, the "
                         "filesystems' alone. Never with --transaction, whose caller checks the pool "
                         "under the lock")
    a = ap.parse_args()
    if a.pool_free_bytes is not None and (
            a.pool_free_bytes < 0 or a.transaction or a.inventory or a.phase == "verify"):
        ap.error("--pool-free-bytes: 0 or more bytes, for a native admission only, "
                 "not --transaction, --inventory or --phase verify")
    if a.phase == "verify" and (a.recipe_inputs or a.source_status or a.retire_parent or a.inventory
                                or a.preflight or a.transaction or a.held_only):
        ap.error("--phase verify only audits what was submitted: no --recipe-inputs, --source-status, "
                 "--retire-parent, --inventory, --preflight, --transaction or --held-only")
    if a.reread_half and a.crop_res != "full":
        ap.error("--reread-half is a full-resolution re-read: it needs --crop-res full")
    if a.recipe_inputs:
        if not a.campaign or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", a.campaign) or not a.engine_plan:
            ap.error("--recipe-inputs needs a campaign and engine plan")
        print(json.dumps(recipe_inputs(a)))
        return
    if a.source_status:
        if not a.sample:
            ap.error("--source-status needs --sample FILE or -")
        sample = sys.stdin.read(16 * 1024**2 + 1) if str(a.sample) == "-" else a.sample.read_text()
        if len(sample.encode()) > 16 * 1024**2:
            raise ValueError("source-status sample exceeds bound")
        print(json.dumps(source_status(a.share, a.project, sample), sort_keys=True))
        return
    if a.retire_parent:
        if (not a.campaign or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", a.campaign)
                or not re.fullmatch(r"[a-f0-9]{64}", a.retire_parent)):
            ap.error("invalid retirement identity")
        retire_parent(a)
        return
    if a.allow_english and a.prompt_version != XIAOMI_VERSION:
        ap.error("--allow-english is for a Xiaomi-OCR-0 root (--prompt-version 5) only")
    if a.phase == "verify":
        if not a.campaign or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", a.campaign):
            ap.error("--phase verify needs --campaign")
        verify(a)
        return
    if a.phase == "prepare":
        stop_with_client()
    target, batch = route(a.prompt_version, getattr(a, "crop_res", None) or "half")
    state = inventory(a.share, a.project, batch, documents_held=a.inventory)
    if a.inventory:
        print(json.dumps(state))
        return
    if (not a.campaign or not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", a.campaign)
            or a.engine_plan is None or a.models is None or not 1 <= a.max_pages <= 500
            or a.max_ready < 2 or not 1 <= a.max_unresolved <= 10000
            or a.reserve_mib < 64 or a.min_free_gb < 1):
        ap.error("need --campaign, --engine-plan, --models and positive bounded limits")
    if not 1 <= a.bundle_size <= 32:
        ap.error("--bundle-size takes 1 to 32 pages a unit")
    if a.phase != "all" and (a.preflight or a.transaction):
        ap.error("--phase is for a native submission, not --preflight or --transaction")
    if a.held_only and (a.bundle_size == 1 or a.sample or a.transaction or a.preflight):
        ap.error("--held-only needs --bundle-size above 1, and no --sample, --transaction or --preflight")
    if a.page_records is not None and (a.bundle_size == 1 or not a.page_records.is_absolute()):
        ap.error("--page-records takes an absolute directory and needs --bundle-size above 1")
    root = a.share / "qwen" / a.campaign
    quality = a.share / "quality" / a.campaign
    # The root's own crop-res decides the batch once it exists (#2168): a full root's units go
    # as batch 9, which a 6 GB card never takes, whatever this run's --crop-res says.
    if (root / "crop-res").exists() and route(a.prompt_version, root_crop_res(root)) != (target, batch):
        target, batch = route(a.prompt_version, root_crop_res(root))
        state = inventory(a.share, a.project, batch)
    if root.exists() and not (a.inventory or a.preflight):
        claim_submit_batch(root, batch)
    if a.transaction:
        if a.preflight:
            ap.error("transaction publication is not a read-only preflight")
        if a.bundle_size != 1:
            ap.error("subset transactions stage one page per unit")
        if a.submit_binary:
            ap.error("transactions submit with --stage-binary")
        import qwen_shipment as shipment
        if (a.max_ready > shipment.READY_CEILING or a.max_unresolved > shipment.UNRESOLVED_CEILING
                or a.min_free_gb < 50):
            ap.error(f"subset transactions take at most {shipment.READY_CEILING} ready results and "
                     f"{shipment.UNRESOLVED_CEILING} unresolved units, and keep the 50 GiB floor")
        try:
            with stage_roots_lock(a.share, wait_secs=30):
                run_transaction(a)
        except subprocess.CalledProcessError as error:
            raise SystemExit(error.returncode) from error
        return
    assert_bundle_layout(root, a.bundle_size)
    # New pages this run stages; admission and submission also count the held pages that the
    # packing may publish with them.
    # A publish run has nothing to stage: with bundles the staged units are counted as unsent, and
    # without them each of the --max-pages pages is a unit.
    new_pages = 0 if a.held_only or (a.phase == "publish" and a.bundle_size > 1) else a.max_pages
    # It packs nothing either, so held pages can't go out with it, and looking for them opens
    # every page directory under the step lock.
    held = held_pages(root) if a.bundle_size > 1 and a.phase != "publish" else 0
    unsent = unsubmitted_units(root) if a.bundle_size > 1 else 0
    if a.phase == "publish" and a.bundle_size > 1 and not unsent:
        # Nothing to submit. A run that submitted its last unit and then stopped left that unit
        # without a receipt: the --phase verify after this one makes it up.
        staged_units(a, root)
        assert_submitted(root)
        print(json.dumps({"campaign": a.campaign, "status": "nothing_unsent"}, sort_keys=True))
        return
    if a.held_only and not held and not unsent:
        print(json.dumps({"campaign": a.campaign, "held_pages": 0, "status": "nothing_held"}, sort_keys=True))
        return
    a.max_pages = new_pages + held + unsent
    admission(a, state, root)
    if a.preflight:
        return
    if a.phase != "publish":
        stage_root(a, root, quality, new_pages)
    if a.phase == "prepare":
        # The shared model files are hashed here, outside the step lock; publication only checks
        # that they have not changed since.
        with whole_step():
            subprocess.run([a.stage_binary, "qwen", "submit", "--root", str(root), "--project", str(a.project),
                            "--target", target, "--model-dir", str(a.models), "--models-only"], check=True)
        print(json.dumps({"campaign": a.campaign, "phase": "prepared", "staged_unsent_units": unsubmitted_units(root),
                          "held_pages": held_pages(root) if a.bundle_size > 1 else 0}, sort_keys=True))
        return
    submit_binary = a.submit_binary or (
        a.stage_binary if a.prompt_version in (*GUARDED_VERSIONS, XIAOMI_VERSION) else "usnm-boinc")
    submit = [submit_binary, "qwen", "submit", "--root", str(root), "--project", str(a.project),
              "--target", target, "--model-dir", str(a.models), "--max-units", str(a.max_pages)]
    if a.phase == "publish" and submit_binary == a.stage_binary:
        # Only the stage binary knows the flag; the image's usnm-boinc hashes the models again.
        submit.append("--models-prechecked")
    if a.before_opening:
        submit.append("--before-opening")
    with held_run(root):
        subprocess.run(submit, check=True)
    assert_submitted(root)
    if a.phase == "publish":
        # The markers say that it all went out. The audit reads every unit of the root, minutes over
        # the share, so it waits for --phase verify, when the step lock is free again.
        print(json.dumps({"campaign": a.campaign, "phase": "published"}, sort_keys=True))
        return
    print(json.dumps(audit(root, a.project, batch), sort_keys=True))
    if a.sample:
        assert_processed(root, a.sample)


if __name__ == "__main__":
    main()
