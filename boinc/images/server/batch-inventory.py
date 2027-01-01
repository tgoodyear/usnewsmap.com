#!/usr/bin/env python3
"""Read-only, bounded inventory for the opt-in OCR batch controller."""

import argparse
import concurrent.futures
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path


ID = re.compile(r"[0-9a-f]{64}")
STAGES = {"prepared", "reserved", "submitting", "submitted", "published", "failed"}
# The batch of every trial reading (docs/boinc/apps/trial-models.md), and of nothing else. Trials run
# in the app usnm_ocr but aren't production's, so the inventory counts none of their workunits and
# never opens results/7301: not in an app's share, nor as units assigned to a host with no result.
# `usnm_ocr_contract::trial::BATCH` is the same number.
TRIAL_BATCH = 7301
# Dispatch journals (one a page) and pending single-page or bundle workunits the inventory reads.
# USNM_MAX_JOURNALS in bridge.env overrides it, within 1..MAX_JOURNALS_CEILING; the controller's
# --max-journals should match.
DEFAULT_MAX_JOBS = 10000
MAX_JOBS = DEFAULT_MAX_JOBS
MAX_JOURNALS_CEILING = 500000
# Journals read at a time, and journals to a read.
READERS = 16
READ_PART = 250
# The journal cache (USNM_JOURNAL_CACHE in bridge.env, an absolute path; unset, every journal is
# read each time). Safe to delete at any time. It is written again once more than one journal in
# CACHE_REWRITE_SHARE had to be opened.
JOURNAL_CACHE_VERSION = 1
CACHE_SETTLE_SECS = 5
CACHE_REWRITE_SHARE = 100
# Entries the spool lookup may visit before the inventory fails closed (#1483). USNM_MAX_SPOOL_ENTRIES
# in bridge.env overrides it, within 1..MAX_SPOOL_ENTRIES_CEILING (#1864).
DEFAULT_MAX_SPOOL_ENTRIES = 100000
MAX_SPOOL_ENTRIES_CEILING = 1000000
# Directories the spool lookup searches: `results` and its batch directories (#2008).
MAX_SPOOL_DIRS = 1000
# File names the lookup may list in all of those directories. Listing reads names only: 255,000 of
# them took 0.2 s on the BOINC host, where one lstat for each name a job could have took 142 s.
MAX_LISTED = 5000000
# Workunits stay in the database for BOINC's delete_delay_hours (168) after they finish, so the
# existing-workunit count runs well ahead of the journals and needs its own, larger cap (#1483).
# The cap covers pages as well as rows: every page of a bundle that still has a job folder counts,
# so the ceiling stays above MAX_JOURNALS_CEILING plus the finished single-page workunits.
# USNM_MAX_EXISTING_WORKUNITS in bridge.env overrides it, within 1..MAX_EXISTING_WORKUNITS_CEILING.
DEFAULT_MAX_EXISTING_WORKUNITS = 50000
MAX_EXISTING_WORKUNITS_CEILING = 600000


def max_existing_workunits(environ=None):
    environ = os.environ if environ is None else environ
    value = environ.get("USNM_MAX_EXISTING_WORKUNITS", "").strip()
    if not value:
        return DEFAULT_MAX_EXISTING_WORKUNITS
    if not value.isdecimal() or not 1 <= int(value) <= MAX_EXISTING_WORKUNITS_CEILING:
        raise ValueError("invalid USNM_MAX_EXISTING_WORKUNITS")
    return int(value)


def max_journals(environ=None):
    environ = os.environ if environ is None else environ
    value = environ.get("USNM_MAX_JOURNALS", "").strip()
    if not value:
        return DEFAULT_MAX_JOBS
    if not value.isdecimal() or not 1 <= int(value) <= MAX_JOURNALS_CEILING:
        raise ValueError("invalid USNM_MAX_JOURNALS")
    return int(value)


def journal_cache(environ=None):
    environ = os.environ if environ is None else environ
    value = environ.get("USNM_JOURNAL_CACHE", "").strip()
    if not value:
        return None
    if not os.path.isabs(value):
        raise ValueError("invalid USNM_JOURNAL_CACHE")
    return value


def max_spool_entries(environ=None):
    environ = os.environ if environ is None else environ
    value = environ.get("USNM_MAX_SPOOL_ENTRIES", "").strip()
    if not value:
        return DEFAULT_MAX_SPOOL_ENTRIES
    if not value.isdecimal() or not 1 <= int(value) <= MAX_SPOOL_ENTRIES_CEILING:
        raise ValueError("invalid USNM_MAX_SPOOL_ENTRIES")
    return int(value)


# Unassimilated workunits are counted once, per app, so the total and each app's share are one
# read: a submission between two counts can't make other apps' work look larger than all of it
# (#1474). Workunits of no known app have an empty name and count only in the total. Trials count
# in neither.
# Each active host's CPU count (`p_ncpus`, as its client last reported it) follows the count, so
# a native OCR plan can give a host one unit per CPU (#1780).
QUERY = """
SELECT COUNT(*) FROM host WHERE rpc_time > UNIX_TIMESTAMP() - 86400;
SELECT 'host', id, p_ncpus FROM host WHERE rpc_time > UNIX_TIMESTAMP() - 86400
 ORDER BY id
 LIMIT {host_limit};
SELECT 'minver', min_version FROM app WHERE name = 'usnm_ocr';
SELECT 'version', platform.name, app_version.plan_class, app_version.version_num
 FROM app_version JOIN app ON app.id = app_version.appid
 JOIN platform ON platform.id = app_version.platformid
 WHERE app.name = 'usnm_ocr' AND app_version.deprecated = 0
 ORDER BY platform.name, app_version.plan_class, app_version.version_num
 LIMIT {version_limit};
SELECT 'app', COALESCE(app.name, ''), COUNT(*) FROM workunit LEFT JOIN app ON app.id = workunit.appid
 WHERE workunit.assimilate_state != 2 AND workunit.batch != {trial_batch}
 GROUP BY app.name
 ORDER BY app.name;
SELECT 'native', assignment.target_id, workunit.name FROM workunit
 JOIN app ON app.id = workunit.appid
 JOIN assignment ON assignment.workunitid = workunit.id AND assignment.target_type = 1
 WHERE app.name = 'usnm_ocr_native' AND workunit.assimilate_state != 2
 ORDER BY assignment.target_id, workunit.name
 LIMIT {native_limit};
SELECT 'nplat', platform.name, COUNT(*) FROM result
 JOIN app ON app.id = result.appid
 JOIN app_version ON app_version.id = result.app_version_id
 JOIN platform ON platform.id = app_version.platformid
 WHERE app.name = 'usnm_ocr_native' AND result.server_state = 4
 GROUP BY platform.name
 ORDER BY platform.name;
SELECT name, assimilate_state FROM workunit
 WHERE name REGEXP '^usnm_(ocrb_)?[0-9a-f]{64}$'
 ORDER BY name
 LIMIT {limit}
"""


# Workunits targeted at one host (TRANSITION_NO_NEW_RESULTS and a host assignment) that have no
# result at all after their deadline, creation plus delay_bound, by app (#1944). The transitioner
# never replaces such a unit, so each stays open until `native-stranded.py` (native OCR) or
# `targeted-stranded.py` (every other app) settles it. It runs after QUERY, in the same read.
# Trials aren't in it; that tool's preview lists theirs.
STALE_ASSIGNED_QUERY = f"""SELECT 'stale', COALESCE(app.name, ''), COUNT(DISTINCT workunit.id) FROM assignment
 JOIN workunit ON workunit.id = assignment.workunitid
 LEFT JOIN app ON app.id = workunit.appid
 WHERE assignment.target_type = 1 AND workunit.transitioner_flags = 2 AND workunit.error_mask = 0
 AND workunit.canonical_resultid = 0 AND workunit.create_time + workunit.delay_bound < UNIX_TIMESTAMP()
 AND workunit.batch != {TRIAL_BATCH}
 AND NOT EXISTS (SELECT 1 FROM result WHERE result.workunitid = workunit.id)
 GROUP BY app.name
 ORDER BY app.name"""
STALE_ROW = re.compile(r"stale\t([A-Za-z0-9_.-]{1,254})?\t([0-9]+)")


def stale_assigned(rows):
    """{app: units assigned to a host with no result after their deadline} from the stale rows,
    apps with none left out. Units of no known app are dropped. Raises on anything malformed, a
    repeated app, or more apps than an inventory can hold."""
    matches = [STALE_ROW.fullmatch(row) for row in rows]
    if not all(matches) or len(matches) > MAX_APPS or len({m[1] for m in matches}) != len(matches):
        raise ValueError("invalid stale assignment inventory")
    return {m[1]: int(m[2]) for m in matches if m[1] and int(m[2])}


def split_stale(output):
    """The query's output without its stale rows, and those rows."""
    return ([value for value in output if not value.startswith("stale\t")],
            [value for value in output if value.startswith("stale\t")])


def query(limit=DEFAULT_MAX_EXISTING_WORKUNITS):
    """QUERY reading one existing workunit past `limit`, so an oversized inventory is seen."""
    return (QUERY.replace("{limit}", str(limit + 1)).replace("{version_limit}", str(MAX_VERSIONS + 1))
            .replace("{host_limit}", str(MAX_HOSTS + 1)).replace("{native_limit}", str(MAX_NATIVE_UNITS + 1))
            .replace("{trial_batch}", str(TRIAL_BATCH)))


# Active hosts whose CPU count is reported, read one past so an oversized list is seen.
MAX_HOSTS = 2000
HOST_ROW = re.compile(r"host\t([1-9][0-9]{0,9})\t(-?[0-9]{1,9})")


def host_cpus(rows):
    """{host id: CPUs} from the host rows. A negative count (no report yet) is 0. Raises on
    anything malformed, a repeated host, or more than MAX_HOSTS."""
    matches = [HOST_ROW.fullmatch(row) for row in rows]
    if not all(matches) or len(matches) > MAX_HOSTS or len({m[1] for m in matches}) != len(matches):
        raise ValueError("invalid host inventory")
    return {m[1]: max(0, int(m[2])) for m in matches}


# Native OCR units not yet assimilated, by the host each is assigned to (#1780): every native
# plan's, its spot replays' and retries' alike, so a plan counts the units other plans have on a
# host against that host's room. Read one past; more than this leaves the key out, and a native
# plan that needs it then sends nothing.
MAX_NATIVE_UNITS = 20000
NATIVE_ROW = re.compile(r"native\t([1-9][0-9]{0,9})\t(usnm_[A-Za-z0-9_.-]{1,250})")
JOB_WORKUNIT = re.compile(r"usnm_([0-9a-f]{64})")


def native_host_units(rows):
    """{host id: {"units": n, "jobs": [job ids]}} from the native rows: each host's unassimilated
    usnm_ocr_native units, and the job ids of those named usnm_<job id>. None past
    MAX_NATIVE_UNITS. Raises on anything malformed or a repeated unit."""
    matches = [NATIVE_ROW.fullmatch(row) for row in rows]
    if not all(matches) or len({m[2] for m in matches}) != len(matches):
        raise ValueError("invalid native unit inventory")
    if len(matches) > MAX_NATIVE_UNITS:
        return None
    hosts = {}
    for m in matches:
        entry = hosts.setdefault(m[1], {"units": 0, "jobs": []})
        entry["units"] += 1
        job = JOB_WORKUNIT.fullmatch(m[2])
        if job:
            entry["jobs"].append(job[1])
    return hosts


# Native OCR results in progress, by the platform of the app version each was sent with (#1971):
# the status page counts an app's results across every platform, so a Linux plan's report showed
# the Windows hosts' units as its own. One row per platform that has any.
MAX_PLATFORMS = 32
PLATFORM_ROW = re.compile(r"nplat\t([A-Za-z0-9_.-]{1,254})\t([0-9]{1,9})")


def native_in_progress(rows):
    """{platform: usnm_ocr_native results in progress} from the nplat rows. Raises on anything
    malformed, a repeated platform, or more than MAX_PLATFORMS."""
    matches = [PLATFORM_ROW.fullmatch(row) for row in rows]
    if not all(matches) or len(matches) > MAX_PLATFORMS or len({m[1] for m in matches}) != len(matches):
        raise ValueError("invalid native platform inventory")
    return {m[1]: int(m[2]) for m in matches}


# The hosts the trust list admits for native OCR (#1780), as `usnm-boinc host-trust
# native-trusted` prints them from the BOINC host's gold/trust.json: build digest -> page
# language -> host ids. Submission refuses any other host (Trust::refuse_native_job).
MAX_TRUSTED_BUILDS = 64
MAX_TRUSTED_HOSTS = 100000
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
LANGUAGE = re.compile(r"[a-z]{3}")


def native_trusted_hosts(document):
    """The checked native-trusted document. Raises on anything malformed or oversized."""
    if not isinstance(document, dict) or len(document) > MAX_TRUSTED_BUILDS:
        raise ValueError("invalid native trusted hosts")
    total = 0
    for digest, languages in document.items():
        if not DIGEST.fullmatch(digest) or not isinstance(languages, dict) or len(languages) > 64:
            raise ValueError("invalid native trusted hosts")
        for language, hosts in languages.items():
            if not LANGUAGE.fullmatch(language) or not isinstance(hosts, list) or \
                    any(type(h) is not int or not 1 <= h <= 9999999999 for h in hosts) or \
                    len(set(hosts)) != len(hosts):
                raise ValueError("invalid native trusted hosts")
            total += len(hosts)
    if total > MAX_TRUSTED_HOSTS:
        raise ValueError("invalid native trusted hosts")
    return document


# The usnm_ocr versions the feeder can load (#1687): its app's min_version and every version not
# deprecated in the database. The controller checks a bundle's pinned version against them.
MAX_VERSIONS = 200
MINVER_ROW = re.compile(r"minver\t([0-9]+)")
VERSION_ROW = re.compile(r"version\t([A-Za-z0-9_.-]{1,254})\t([A-Za-z0-9_.-]{0,254})\t([1-9][0-9]{0,8})")


def ocr_app_versions(rows):
    """{"min_version", "versions"} from the minver and version rows, or None without the app's
    row (no usnm_ocr registered). Raises on anything malformed or over the limit."""
    minver = [MINVER_ROW.fullmatch(row) for row in rows if row.startswith("minver\t")]
    versions = [VERSION_ROW.fullmatch(row) for row in rows if row.startswith("version\t")]
    if len(minver) > 1 or not all(minver) or not all(versions) or len(versions) > MAX_VERSIONS:
        raise ValueError("invalid app version inventory")
    if not minver:
        if versions:
            raise ValueError("invalid app version inventory")
        return None
    entries = [{"platform": m[1], "plan_class": m[2], "version_num": int(m[3])} for m in versions]
    if len({(e["platform"], e["plan_class"], e["version_num"]) for e in entries}) != len(entries):
        raise ValueError("invalid app version inventory")
    return {"min_version": int(minver[0][1]), "versions": entries}


def job_gates(env):
    """How the submit step's checks are set (docs/boinc/server/job-gate.md), from the same
    bridge.env: "1" refuses, "preview" only reports, "0" is off. The refill worker of
    usnm-controller sends nothing unless both are "1"."""
    return {"untested_kinds": env.get("USNM_REFUSE_UNTESTED_KINDS") or "0",
            "pairings": env.get("USNM_PAIRING_GATE") or "0"}


SPOOL_FILE = re.compile(
    r"usnm_([0-9a-f]{64})(__file_(result\.json|text\.txt|layout\.xml)|_error|_no_output_files)")
# An OCR bundle's result (#1059): one workunit, usnm_ocrb_<bundle>, for several pages.
BUNDLE_SPOOL_FILE = re.compile(
    r"usnm_ocrb_([0-9a-f]{64})(__file_(results\.json|texts|layouts)|_error|_no_output_files)")
BUNDLE_PREFIX = "ocrb_"
APP_NAME = r"[A-Za-z0-9_.-]{1,254}"
APP_ROW = re.compile(rf"app\t({APP_NAME})?\t([0-9]+)")
MAX_APPS = 100


def spool_candidates(results, jobs, bundles=(), limit=None):
    """The regular files under `results` named as a known job's assimilator output, with their
    name match. It lists the names in `results` and in its batch directories (the assimilator
    writes one directory per BOINC batch, results/<batch>/) except the trials', and looks at a file
    only when its name is an output of a journalled job or bundle. Other apps' results (usnm_quality's, mostly)
    are named in the listing but never statted. A spool nested deeper than results/<batch>/ isn't
    looked for. Symlinks are neither followed nor returned. Returns the matches and the number of
    entries counted: the entries of `results` and the output files found. More than `limit` of them
    (DEFAULT_MAX_SPOOL_ENTRIES when None), more than MAX_SPOOL_DIRS directories or more than
    MAX_LISTED names fail closed.
    The inventory reports the count (#1483)."""
    limit = DEFAULT_MAX_SPOOL_ENTRIES if limit is None else limit
    count = 0
    directories = [results]
    with os.scandir(results) as entries:
        for entry in entries:
            count += 1
            if count > limit:
                raise ValueError("inventory spool limit reached; archive drained results")
            if entry.is_dir(follow_symlinks=False) and entry.name != str(TRIAL_BATCH):
                directories.append(Path(entry.path))
    if len(directories) > MAX_SPOOL_DIRS:
        raise ValueError("inventory spool limit reached; too many results directories")
    found = []
    listed = 0
    for directory in directories:
        try:
            names = os.listdir(directory)
        except FileNotFoundError:
            continue  # an empty batch directory removed since `results` was listed
        listed += len(names)
        if listed > MAX_LISTED:
            raise ValueError("inventory spool limit reached; too many files in the results directories")
        for name in sorted(names):
            match = SPOOL_FILE.fullmatch(name)
            if match is None or match[1] not in jobs:
                match = BUNDLE_SPOOL_FILE.fullmatch(name)
                if match is None or match[1] not in bundles:
                    continue
            path = directory / name
            try:
                mode = os.lstat(path).st_mode
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(mode):
                continue
            count += 1
            if count > limit:
                raise ValueError("inventory spool limit reached; archive drained results")
            found.append((path, match))
    return found, count


def refusal(root, job_id, stamp):
    """What the inventory says of the server's checks last refusing the job a workunit: when, and
    for a reason that trying again can't change, that it lasts, what it is and the `stamp`. Empty without one:
    the mark goes away when a submit takes the job, so it may be gone by the time it is read. One
    with another `stamp` than the job's record is of an earlier reservation under the same id."""
    path = root / "gate" / "refused" / f"{job_id}.json"
    try:
        refused = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    if refused.get("stamp") not in (None, stamp):
        return {}
    said = {"refused_at": refused["at"]}
    if refused.get("lasting") is True:
        said.update(refused_lasting=True, refused_reason=refused["reason"], refused_stamp=stamp or "")
    if any(not isinstance(said.get(key, ""), str) for key in ("refused_at", "refused_reason", "refused_stamp")):
        raise ValueError("invalid refused job")
    return said


def _ids(values, message, limit=None):
    limit = MAX_JOBS if limit is None else limit
    if len(values) > limit or len(set(values)) != len(values) or \
            any(not ID.fullmatch(value) for value in values):
        raise ValueError(message)


def load_journal_cache(path):
    """What the last run read from each journal, or nothing if the file is missing or not what this
    version writes. It never says which jobs exist: read_journals lists those itself."""
    try:
        with open(path, encoding="utf-8") as file:
            document = json.load(file)
        if document["version"] != JOURNAL_CACHE_VERSION or not isinstance(document["journals"], dict):
            return {}
        return document["journals"]
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return {}


def save_journal_cache(path, journals):
    """Written beside `path` and renamed over it, so a reader sees a whole file. Two runs at once
    each write their own; the last one stays. A failure costs only the next run's time."""
    temporary = None
    try:
        descriptor, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".journal-cache-")
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            json.dump({"version": JOURNAL_CACHE_VERSION, "journals": journals}, file, separators=(",", ":"))
        os.replace(temporary, path)
    except OSError as error:
        print(f"journal cache not written: {error}", file=sys.stderr)
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass


def read_journals(root, cache_path=None):
    """(job id, stage, bundle, stamp) of every journal, sorted by job id. They are read READERS at a
    time: a journal that isn't in memory waits for the disk, and one after another 290,000 of them
    took more than five minutes, in which no step that needs the hand-off lock alone could start.
    With `cache_path`, a journal whose inode, size and change time are those of the last run isn't
    opened again. Every write replaces the journal, and any write moves its change time. One
    changed in the last CACHE_SETTLE_SECS isn't kept, so a second write within the clock's
    resolution can't be missed."""
    cached = {} if cache_path is None else load_journal_cache(cache_path)
    settled = time.time_ns() - CACHE_SETTLE_SECS * 10**9

    def read(paths):
        out = []
        for path in paths:
            job_id = path.parent.name
            status = os.lstat(path)
            if not ID.fullmatch(job_id) or not stat.S_ISREG(status.st_mode) or path.parent.is_symlink() or \
                    status.st_size > 131072:
                raise ValueError("invalid inventory journal")
            key = [status.st_ino, status.st_size, status.st_ctime_ns]
            kept = cached.get(job_id)
            if isinstance(kept, list) and len(kept) == 6 and kept[:3] == key and \
                    isinstance(kept[3], str) and kept[3] in STAGES and \
                    (kept[4] is None or isinstance(kept[4], str) and ID.fullmatch(kept[4])) and \
                    (kept[5] is None or isinstance(kept[5], str)):
                out.append(((job_id, *kept[3:]), key, False))
                continue
            record = json.loads(path.read_text())
            if record["job"]["id"] != job_id or record["stage"] not in STAGES:
                raise ValueError("invalid inventory record")
            bundle = record.get("bundle")
            if bundle is not None and (not isinstance(bundle, str) or not ID.fullmatch(bundle)):
                raise ValueError("invalid inventory record bundle")
            out.append(((job_id, record["stage"], bundle, record.get("stamp")), key, True))
        return out

    paths = sorted((root / "jobs").glob("*/record.json"))
    if len(paths) > MAX_JOBS:
        raise ValueError("inventory job limit reached; archive drained journals")
    parts = [paths[at:at + READ_PART] for at in range(0, len(paths), READ_PART)]
    pool = concurrent.futures.ThreadPoolExecutor(READERS)
    try:
        journals = [journal for part in pool.map(read, parts) for journal in part]
    finally:
        pool.shutdown(cancel_futures=True)
    if cache_path is not None:
        opened = sum(fresh for _, _, fresh in journals)
        # Writing it takes about a second and 80 MB at 370,000 journals, so not for a few changes.
        if opened > len(journals) // CACHE_REWRITE_SHARE:
            save_journal_cache(cache_path, {values[0]: [*key, *values[1:]]
                                            for values, key, _ in journals if key[2] < settled})
    return [values for values, _, _ in journals]


def inventory(root, results, counts, nonce, pending_ids=(), existing_ids=None,
              pending_bundles=(), existing_bundles=None, pending_by_app=None,
              existing_limit=DEFAULT_MAX_EXISTING_WORKUNITS, app_versions=None, cpus=None,
              native_units=None, native_trusted=None, native_platforms=None, spool_limit=None,
              journal_cache=None):
    """pending_ids/existing_ids are single-page workunits' job ids; pending_bundles and
    existing_bundles are OCR bundle workunits' bundle ids (#1059), reported as their pages,
    which the server's journals name (record["bundle"]). pending_by_app is each app's
    unassimilated workunits, so the controller can tell other apps' work from OCR's (#1474)."""
    if not re.fullmatch(r"[0-9a-f]{32}", nonce):
        raise ValueError("invalid inventory nonce")
    if len(counts) != 2 or any(type(n) is not int or n < 0 for n in counts):
        raise ValueError("invalid inventory counts")
    if pending_by_app is not None and (
            not isinstance(pending_by_app, dict) or len(pending_by_app) > MAX_APPS or
            any(not isinstance(name, str) or not re.fullmatch(APP_NAME, name) or
                type(n) is not int or n < 0 for name, n in pending_by_app.items())):
        raise ValueError("invalid per-app inventory counts")
    if len(pending_ids) > MAX_JOBS or len(set(pending_ids)) != len(pending_ids) or \
            any(not ID.fullmatch(job_id) for job_id in pending_ids):
        raise ValueError("invalid/oversized pending job inventory")
    existing_ids = pending_ids if existing_ids is None else existing_ids
    existing_bundles = pending_bundles if existing_bundles is None else existing_bundles
    spool_limit = DEFAULT_MAX_SPOOL_ENTRIES if spool_limit is None else spool_limit
    if type(spool_limit) is not int or not 0 <= spool_limit <= MAX_SPOOL_ENTRIES_CEILING:
        raise ValueError("invalid spool entry limit")
    if type(existing_limit) is not int or not 1 <= existing_limit <= MAX_EXISTING_WORKUNITS_CEILING:
        raise ValueError("invalid existing workunit limit")
    _ids(pending_bundles, "invalid/oversized pending bundle inventory")
    # Existing bundles include assimilated ones that db_purge hasn't removed yet, so they are
    # bounded by the existing-workunit cap below, not the pending cap: at about 1,100 bundles a
    # day, a month of purge retention outgrew MAX_JOBS and stopped every inventory.
    _ids(existing_bundles, "invalid/oversized existing bundle inventory", existing_limit)
    if not set(pending_bundles) <= set(existing_bundles):
        raise ValueError("invalid/oversized existing bundle inventory")
    if len(existing_ids) > existing_limit or len(set(existing_ids)) != len(existing_ids) or \
            any(not ID.fullmatch(job_id) for job_id in existing_ids) or \
            not set(pending_ids) <= set(existing_ids):
        raise ValueError("invalid/oversized existing workunit inventory")
    if not root.is_dir() or not results.is_dir() or (root / "jobs").is_symlink():
        raise ValueError("missing/unsafe inventory directories")
    jobs = {}
    members = {}
    for job_id, stage, bundle, stamp in read_journals(root, journal_cache):
        if bundle is not None:
            members.setdefault(bundle, []).append(job_id)
        jobs[job_id] = {"stage": stage, "spool": None}
        # When the server's checks last refused it a workunit (docs/boinc/server/job-gate.md).
        if stage == "reserved":
            jobs[job_id].update(refusal(root, job_id, stamp))
    # A bundle workunit counts as its pages, so the controller sees every page as it does a
    # single-page unit's.
    pending = list(pending_ids) + [j for b in pending_bundles for j in sorted(members.get(b, ()))]
    existing = list(existing_ids) + [j for b in existing_bundles for j in sorted(members.get(b, ()))]
    if len(set(pending)) != len(pending) or len(set(existing)) != len(existing):
        raise ValueError("a page is in more than one workunit")
    if len(existing) > existing_limit or len(existing_ids) + len(existing_bundles) > existing_limit:
        raise ValueError("invalid/oversized existing workunit inventory")
    seen = {}
    locations = {}
    candidates, spool_entries = spool_candidates(results, jobs, members, spool_limit)
    for path, match in candidates:
        if not path.resolve().is_relative_to(results.resolve()):
            raise ValueError("spool escapes results directory")
        key = (match.re is BUNDLE_SPOOL_FILE, match[1])
        locations.setdefault(key, set()).add(str(path.parent))
        if len(locations[key]) > 1:
            raise ValueError("multiple assimilator spools for one job, including partial outputs")
        seen.setdefault((key, str(path.parent)), set()).add(match[2])
    for ((bundled, name), directory), names in seen.items():
        if bundled:
            complete = {"__file_results.json", "__file_texts", "__file_layouts"} <= names
            owners = members[name]
        else:
            complete = {"__file_result.json", "__file_text.txt", "__file_layout.xml"} <= names
            owners = [name]
        terminal = bool(names & {"_error", "_no_output_files"})
        if complete or terminal:
            for job_id in owners:
                if jobs[job_id]["spool"] not in (None, directory):
                    raise ValueError("multiple assimilator spools for one job")
                jobs[job_id]["spool"] = directory
            if terminal and not bundled:
                # The page's own unit failed for good (#2340): collect reads these markers before
                # any output, so this spool can only mark the job failed, never publish it. Not
                # for a bundle's marker: its pages go back to reserved, not to failed (#1059).
                jobs[name]["spool_failed"] = True
    payload = {
        "schema_version": 1,
        "nonce": nonce,
        "created_at": int(time.time()),
        "pending_workunits": counts[0],
        "pending_jobs": pending,
        # Pending OCR workunits, single-page and bundles: pending_jobs counts pages (#1059).
        "pending_ocr_workunits": len(pending_ids) + sum(bool(members.get(b)) for b in pending_bundles),
        "existing_jobs": existing,
        # Workunit rows, single-page and bundles, before bundles become pages. Bundles whose
        # journals are gone add no pages but still count towards the cap, so the controller warns
        # on the larger of this and existing_jobs (#1483).
        "existing_workunits": len(existing_ids) + len(existing_bundles),
        # Towards the existing-workunit cap, so the controller checks and warns against it (#1483).
        "existing_jobs_limit": existing_limit,
        "active_hosts": counts[1],
        "jobs": jobs,
        # Entries visited by the spool lookup, towards the spool cap, so the controller can warn
        # before the limit stops it (#1483): the entries of the results directory and the
        # job output files found. Other apps' results under the batch directories aren't visited
        # and aren't counted (#2008).
        "spool_entries": spool_entries,
        "spool_entries_limit": spool_limit,
    }
    if pending_by_app is not None:
        payload["pending_workunits_by_app"] = pending_by_app
    if app_versions is not None:
        payload["ocr_app_versions"] = app_versions
    if cpus is not None:
        # Host id (a string, as JSON keys are) -> its CPU count, active hosts only (#1780).
        payload["host_cpus"] = cpus
    if native_units is not None:
        # Host id -> its unassimilated usnm_ocr_native units and their job ids (#1780).
        payload["native_host_units"] = native_units
    if native_platforms is not None:
        # Platform -> usnm_ocr_native results in progress on it (#1971).
        payload["native_in_progress_by_platform"] = native_platforms
    if native_trusted is not None:
        # Build digest -> page language -> the hosts submission would admit (#1780). Without
        # it, a native plan with "native_hosts": "trusted" has no hosts.
        payload["native_trusted_hosts"] = native_trusted
    return payload


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--results", type=Path, required=True)
    parser.add_argument("--mysql-defaults-file", required=True)
    parser.add_argument("--database", required=True)
    parser.add_argument("--nonce", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--native-trusted", type=Path,
                        help="usnm-boinc host-trust native-trusted's output (#1780)")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9_]+", args.database):
        parser.error("invalid database name")
    global MAX_JOBS
    MAX_JOBS = max_journals()
    existing_limit = max_existing_workunits()
    spool_limit = max_spool_entries()
    cache = journal_cache()
    output = subprocess.run(
        ["mysql", f"--defaults-extra-file={args.mysql_defaults_file}", "--ssl",
         "--ssl-verify-server-cert", "--ssl-ca=/usr/local/share/usnm/mysql-ca.pem",
         "--batch", "--raw", "--skip-column-names", f"--database={args.database}",
         "--execute", query(existing_limit) + ";\n" + STALE_ASSIGNED_QUERY],
        check=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60,
    ).stdout.strip().splitlines()
    output, stale = split_stale(output)
    hosts = output[0] if output else ""
    apps = [APP_ROW.fullmatch(value) for value in output[1:] if value.startswith("app\t")]
    versioned = [value for value in output[1:] if value.startswith(("minver\t", "version\t"))]
    cpus = host_cpus([value for value in output[1:] if value.startswith("host\t")])
    native_units = native_host_units([value for value in output[1:] if value.startswith("native\t")])
    native_platforms = native_in_progress([value for value in output[1:] if value.startswith("nplat\t")])
    names = [value for value in output[1:]
             if not value.startswith(("app\t", "minver\t", "version\t", "host\t", "native\t", "nplat\t"))]
    native_trusted = None
    if args.native_trusted is not None:
        if args.native_trusted.stat().st_size > 16 << 20:
            raise ValueError("invalid native trusted hosts")
        native_trusted = native_trusted_hosts(json.loads(args.native_trusted.read_text()))
    if not hosts.isdecimal() or not all(apps) or len({app[1] for app in apps}) != len(apps) or \
            any(not re.fullmatch(r"usnm_(ocrb_)?[0-9a-f]{64}\t-?[0-9]+", value) for value in names):
        raise ValueError("invalid database inventory")
    rows = [value.split("\t") for value in names]
    # The query reads one row past the cap. Check the rows before bundles become their pages:
    # bundles whose journals are gone add no pages, so a full LIMIT of them would otherwise pass
    # with later workunits cut off.
    if len(rows) > existing_limit:
        raise ValueError("invalid/oversized existing workunit inventory")
    pages = [(name.removeprefix("usnm_"), int(state)) for name, state in rows
             if not name.startswith("usnm_" + BUNDLE_PREFIX)]
    bundles = [(name.removeprefix("usnm_" + BUNDLE_PREFIX), int(state)) for name, state in rows
               if name.startswith("usnm_" + BUNDLE_PREFIX)]
    counts = [sum(int(app[2]) for app in apps), int(hosts)]
    payload = inventory(args.root, args.results, counts, args.nonce,
                        [name for name, state in pages if state != 2],
                        [name for name, _ in pages],
                        [name for name, state in bundles if state != 2],
                        [name for name, _ in bundles],
                        pending_by_app={app[1]: int(app[2]) for app in apps if app[1]},
                        existing_limit=existing_limit, app_versions=ocr_app_versions(versioned),
                        cpus=cpus, native_units=native_units, native_trusted=native_trusted,
                        native_platforms=native_platforms, spool_limit=spool_limit,
                        journal_cache=cache)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    # App -> its units assigned to one host with no result after their deadline (#1944).
    payload["assigned_no_result_by_app"] = stale_assigned(stale)
    payload["job_gates"] = job_gates(os.environ)
    args.out.write_text(json.dumps(payload, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
