#!/usr/bin/env python3
"""Bounded read-only BOINC observations. No admission, dispatch, or feed ownership.

Run source collectors beside their existing services. The evaluator reads their
atomic files (or existing private HTTP mirrors), never invokes a remote shell.
"""
import argparse
import contextlib
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import re
import selectors
import signal
import socket
import subprocess
import sys
import time
import urllib.request
import urllib.error
import xml.etree.ElementTree as ET

from feed_status import APP_NAMES, MAX_AGE, NO_PROVEN_CLIENTS, NO_SUCCESS_S, TICK_FAILURE_SAME_S, atomic_json

MAX_BYTES = 8 * 1024 * 1024
# Unsent workunits in the server inventory. The queue is kept near 10,000 jobs (workunits), so
# the limit that suited a queue of a few hundred stopped the monitor below the target.
MAX_UNIT_ROWS = 24000
MAX_MATCH_EDGES = 100000
MAX_PROFILE_CHECKS = 1000000
TIMEOUT = 15
# When set (plan_ticks), a time after which no read starts and every running one ends, so the
# plans can't keep the source past its unit's limit (TimeoutStartSec=75 in usnm-boinc-feed-source@.service).
READ_DEADLINE = None
# The server source's database inventory: four reads of at most 5 s each (the MAX_EXECUTION_TIME
# hints in PHP), plus the container exec and PHP start-up. Under memory pressure on the server
# host the old 2 s statement limit failed many minutes (11 Nov 2026), so the inventory gets its
# own deadline.
INVENTORY_TIMEOUT = 25
NAME = re.compile(r"[a-zA-Z0-9_-]{1,80}")
SOURCE_UNKNOWN_REASONS = ("task_resource_usage_unavailable", "active_task_resource_usage_unavailable")
# An own client reporting another BOINC host than its configured binding.
BINDING_MISMATCH = "host_binding_mismatch"
# A well-formed source document whose observed_at is older than MAX_AGE (or in the future): the
# source's publisher has stopped or its clock is off, which differs from a source that can't be
# read or isn't valid. The reason is this fixed code; the document's observed_at rides beside it.
STALE_SOURCE = "stale"
# feeder-slot-guard.py prints one aggregate report and exits 0 (match, maintenance), 1 (drift) or 2 (#1462).
GUARD_STATUSES = ("match", "maintenance", "drift", "unknown")
# The hand-off root's optional R2 copy (#1898): its last run, from the status file the copy
# script leaves. "unknown" is a status file that is missing, unreadable or not the script's.
HANDOFF_R2_STATUSES = ("ok", "failed", "unknown", "off")
HANDOFF_R2_TIMER = "usnm-handoff-r2-copy.timer"
# The copy timer runs every 30 minutes (usnm-handoff-r2-copy.timer). The evaluator's
# "handoff_r2_interval_s" setting names that interval; its thresholds are multiples of it.
HANDOFF_R2_INTERVAL_S = 1800
HANDOFF_R2_STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")
# The server's root filesystem (#2508): the space left on the filesystem that holds --root-disk,
# from statvfs. "unknown" is a path that can't be measured.
ROOT_DISK_STATUSES = ("ok", "unknown")
# The evaluator's "server_root_disk_min_free_gb" setting: the check fires under this much free.
# 50 GB is the floor the Qwen feed already holds shipments at (qwen_feed.py --min-free-gb).
ROOT_DISK_MIN_FREE_GB = 50
# Tasks whose container docker_wrapper couldn't stop (#2796), from the daily `wrapper-stops` scan of
# the task output. The first version of each app built with patch-wrapper-suspend.py: in an older
# one a failed pause is the known bug, counted and never a fault. An app that isn't listed counts
# as having the patch, so a new one is watched from its first version.
WRAPPER_FIXED_FROM = {"usnm_ocr": 114, "usnm_gold": 110, "usnm_ndlocr": 102, "usnm_surya": 107,
                      "usnm_iris": 103, "usnm_qwen_train": 101}
# With the patch a failed pause is followed by a line that says how the work was stopped instead.
# One without is normal when the task finished just then. As many as this in one version mean that
# it was built without the patch, whose absence showed in a quarter of the results of 1.06.
WRAPPER_UNHANDLED_MIN, WRAPPER_UNHANDLED_SHARE = 5, 0.01
WRAPPER_STOPS_REASONS = ("container_not_stopped", "container_not_removed", "pause_failure_unhandled")
WRAPPER_STOPS_STATUSES = ("ok", "fault", "unknown")
# What a scan reads when no earlier one says where to start, and at most (after days without a scan).
WRAPPER_STOPS_WINDOW_S, WRAPPER_STOPS_MAX_WINDOW_S = 86400, 7 * 86400
# A result is stamped a moment before its transaction ends, so the newest few minutes wait for the next scan.
WRAPPER_STOPS_SETTLE_S = 300
WRAPPER_STOPS_TIMEOUT = 1500
WRAPPER_VERSION = re.compile(r"[a-z0-9_]{1,60} [0-9]{1,6}")
# Unsent work that no live app version can take, whatever the computer. 121 workunits sat unsent for
# up to five weeks outside every workunit range while the queue totals counted them. A range is opened
# after the submit, which can take about an hour, so a workunit counts only once it is this old.
UNSENDABLE_GRACE_S = 6 * 3600
UNSENDABLE_STATUSES = ("ok", "unknown")
MAX_UNSENDABLE_GROUPS = 16
GUARD_UNAVAILABLE = {"status": "unknown", "reason": "guard_unavailable", "app_ids": []}
# The plan policy against the newest native cohort journal (#1715): native-qwen-cohort.php writes a
# record to <project>/ops-issue-559/native-cohort before each policy change, with the classes the
# change leaves generally admitted.
ADMISSION_JOURNAL = "ops-issue-559/native-cohort"
ADMISSION_STATUSES = ("match", "closed", "unknown")
MAX_ADMISSION_JOURNALS = 200000
MAX_ADMISSION_CLASSES = 16
SYSTEMD_FAILURE_FIELDS = {
    # UNIT_FAILURE_RESULT and UNIT_FAILED (failed start job), not free-text messages.
    "d9b373ed55a64feb8242e02dbe79a49c": "UNIT_RESULT",
    "be02cf6855d2428ba40df7e9d022f03d": "JOB_RESULT",
}


class SupplyUnknown(ValueError):
    """A bounded model cannot prove a feasible concurrent allocation."""


class StaleSource(ValueError):
    """A valid source document outside MAX_AGE; `observed_at` is its own (past or future) time."""

    def __init__(self, observed_at):
        super().__init__(STALE_SOURCE)
        self.observed_at = observed_at


# Why the server source failed, as one fixed code naming the stage, never error text. The
# PHP inventory reports its own failures (PHP_FAILURES) on its last output line and exits 3.
PHP_FAILURES = ("scheduler_config_invalid", "one_result_per_host_missing", "database_unavailable",
                "database_query_timeout", "database_query_failed", "database_row_limit", "config_changed",
                "inventory_php_error")
PHP_FAILURE_EXIT = 3
SERVER_FAILURES = PHP_FAILURES + (
    "policy_unreadable",         # plan_class_spec.xml can't be read
    "policy_invalid",            # duplicate, nested or unnamed plan classes
    "policy_changed",            # plan_class_spec.xml changed during the observation
    "inventory_timeout",         # the container exec or PHP ran past INVENTORY_TIMEOUT
    "inventory_command_failed",  # podman or php failed without a report
    "inventory_invalid",         # output that isn't the expected inventory
    "preferences_invalid",       # an account's project preferences can't be read
    "window_invalid",            # no single ENABLED_UNTIL in the cohort env file
)


class SourceFailed(ValueError):
    """A source failure with a fixed reason code from SERVER_FAILURES."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


@contextlib.contextmanager
def stage(reason):
    """Any failure inside is `reason`; one already classified keeps its own."""
    try:
        yield
    except SourceFailed:
        raise
    except Exception:
        raise SourceFailed(reason) from None


# The BOINC database's backups and replica (db-backup.md, db-replica.md): each part of the
# dbbackup source reports its own failure as one fixed code, so one part down makes only its
# own check unknown.
DBBACKUP_FAILURES = (
    "replica_unavailable",   # the replica's MySQL can't be reached or queried
    "replica_not_replica",   # it answers but has no replication channel (promoted, or never set up)
    "r2_unavailable",        # the bucket can't be listed
    "drill_missing",         # no drill result yet
    "drill_unreadable",      # a drill result that isn't the expected record
)
# The R2 listing is cached this long, so a source run each minute lists the bucket every five.
R2_CHECK_EVERY_S = 300
# About 9,000 binlogs at 32 days' retention: a listing of 10 pages.
R2_LIST_TIMEOUT = 30
# An R2 observation older than this is not evidence.
R2_MAX_AGE_S = 900
DUMP_KEY = re.compile(r"dump/[0-9]{4}/[0-9]{8}T[0-9]{6}Z\.json")
BINLOG_KEY = re.compile(r"[A-Za-z0-9_-]+\.[0-9]{6}\.gz")


# The controller source's only error a planned rotation may excuse (#1687): no tick finished in
# the last 15 minutes, its timer stopped or a tick running by hand. Every other controller
# failure (transport, a malformed or stale document) keeps its own reason.
NO_RECENT_TICK = "no_recent_controller_tick"


# A failed tick's error as one fixed class (#1698), first match wins. The health output carries
# the class and how many runs in a row failed with the same error, never the text: errors can
# name pages and jobs (the health output carries no transcripts).
FAILURE_CLASSES = (
    ("ownership_conflict", r"already allocated to another plan|another plan's journal"
                           r"|already in this plan with a different message"),
    ("cap_reached", r"dispatch inventory limit|too many claimed pages|spool entries"),
    ("uncertain_submission", r"uncertain (BOINC|server) submission"),
    ("terminal_failure", r"terminal BOINC failure"),
    ("held_result", r"\bheld\b"),
    ("lock_busy", r"^BlockingIOError$|another controller may be active"),
    ("status_fetch", r"server status|BOINC status|server_status"),
    ("handoff_failed", r"hand-off storage|hand-off JSON"),
    ("step_failed", r"^(bridge|handoff)/[a-z0-9-]+ failed|cached scan push failed|batch journal inventory failed"),
)
FAILURE_REASONS = tuple(name for name, _ in FAILURE_CLASSES) + ("other",)
# Which step a step_failed run stopped at (#1698): the scheduler's own "<target>/<step>" label, or
# one of its two other transports, from a fixed list. An unlisted label is "other", never the text.
FAILURE_STEPS = tuple(f"{target}/{step}" for target, steps in (
    ("bridge", ("batch-inventory", "container-spot", "native-spot", "spool-out", "submit-remote")),
    ("handoff", ("claim", "collect", "dead-letter", "export", "lock-acquire", "lock-release", "lock-status",
                 "read-journals", "read-object", "release", "write-held-pages"))) for step in steps
) + ("scan-push", "journal-inventory", "other")
# The controller's own warnings and tick fields (#1698), reported beside the tick.
SIGNAL_FIELDS = ("caps", "ownership_conflicts", "progress", "tick_p90_s")
PROGRESS_FIELDS = ("published_at", "first_tick_at", "pending")
TICK_TREND_WINDOW_S = 3600
MAX_CAPS = 16
# A cap's rate of growth needs its first and last warning this far apart (a one-minute span is noise).
CAP_RATE_MIN_SPAN_S = 600

# Plans other than the live one (#1690): each ticks in a unit of its own, found by pattern.
# Before the per-plan template the native plans tick in usnm-boinc-native-feed@PLAN.service and
# the draining plans in one usnm-boinc-drain.service; after it every plan, native and draining
# ones too, ticks in usnm-boinc-priority-controller@PLAN.service.
PLAN_UNIT_GLOBS = ("usnm-boinc-priority-controller@*", "usnm-boinc-native-feed@*", "usnm-boinc-drain.*")
# An instance is a plan name as batch_scheduler.load_config accepts it: [A-Za-z0-9-]{1,64}.
PLAN_UNIT = re.compile(r"(?P<base>usnm-boinc-(?:priority-controller@|native-feed@)[A-Za-z0-9-]{1,64}"
                       r"|usnm-boinc-drain)\.(?P<type>service|timer)")
MAX_PLANS = 32
# The plans' share of one source run: the unit's limit is 75 s and the live plan's read comes first.
PLAN_BUDGET_S = 25
# A tick counts while it is younger than twice its timer's cadence plus five minutes, at least
# 15 minutes (the live plan's window when its cadence can't be read) and at most 6900 s (the journal
# read covers two hours). The cadence is the timer's OnUnitInactiveSec or OnUnitActiveSec; with
# neither readable (an OnCalendar timer, no timer) another plan's window is PLAN_FALLBACK_WINDOW_S,
# 65 minutes: long enough for a 30-minute timer, at the cost of an all-clear that comes up to an hour
# late on a faster one.
PLAN_MIN_WINDOW_S = 900
PLAN_MAX_WINDOW_S = 6900
PLAN_FALLBACK_WINDOW_S = 3900
TIMESPAN_UNITS = {"us": 1e-6, "ms": 1e-3, "s": 1, "sec": 1, "min": 60, "h": 3600, "hr": 3600, "d": 86400,
                  "w": 604800}
# What a plan is, from its unit or its last tick; and the state its last tick shows. Only these
# fixed words leave the host: a plan's name never does, and neither does a paused plan's reason.
# A tick's summary line: a queue or native plan's, and a Surya plan's (batch_scheduler.py).
TICK_EVENTS = ("boinc_batch_tick", "boinc_surya_tick")
PLAN_KINDS = ("queue", "native", "drain")
PLAN_STATES = ("active", "paused", "draining", "drained", "idle", "unknown")
PLANS_ERROR = "plans_unavailable"
# Held-page archive runs (#835), reported with --archive-runs for usnm_ocr_no_work (feed_status
# ARCHIVE_*): every archive unit, the main plan's and each native plan's, holds the host's tick lock
# while it dispatches and bridges a batch, so the main plan's tick waits and the drain plans skip, and
# the main plan's own archive stops its timer. Only each run's start and end leave the host, never a
# unit's name. The scheduled units are usnm-boinc-held-archive*.service, the hand-run ones
# usnm-held-archive-*.service (controller-tick.sh's skip_reason).
ARCHIVE_UNIT_GLOBS = ("usnm-boinc-held-archive*.service", "usnm-held-archive-*.service")
# A maintenance unit paused_by() may name: a --maintenance-unit or an archive unit.
PAUSE_UNIT = re.compile(r"[A-Za-z0-9@_.:-]{1,200}\.service")
ARCHIVE_UNIT = re.compile(r"usnm-(?:boinc-held-archive|held-archive-)[A-Za-z0-9@_.-]*\.service")
MAX_ARCHIVE_RUNS = 16
# The archive timers (#2052), reported with --archive-timer-state: the main plan's, each plan's
# template instance and the older per-plan units. systemctl list-unit-files leaves out the enabled
# instances of a template, so the enabled ones are read from the links `systemctl enable` makes.
TIMER_WANTS = Path("/etc/systemd/system/timers.target.wants")
ARCHIVE_TIMER = re.compile(r"usnm-boinc-held-archive[A-Za-z0-9@_.-]*\.timer")
MAX_ARCHIVE_TIMERS = 64


def failure_reason(error):
    """The fixed class of a boinc_batch_failure error; anything unmatched is "other"."""
    if not isinstance(error, str):
        return "other"
    for name, pattern in FAILURE_CLASSES:
        if re.search(pattern, error):
            return name
    return "other"


def failure_step(error):
    """The FAILURE_STEPS entry of a step_failed error; None for any other class."""
    if failure_reason(error) != "step_failed":
        return None
    if error.startswith("cached scan push failed"):
        return "scan-push"
    if error.startswith("batch journal inventory failed"):
        return "journal-inventory"
    label = error.split(" ", 1)[0]
    return label if label in FAILURE_STEPS else "other"


def same_error(error):
    """An error with its numbers and ids masked, so a repeat naming another page still matches."""
    return re.sub(r"[0-9a-f]{8,}|\d+", "#", error)[:500] if isinstance(error, str) else None


def percentile(values, fraction):
    """Nearest-rank percentile of a non-empty list."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


class NoRecentTick(SupplyUnknown):
    def __init__(self):
        super().__init__("no recent completed controller tick")


def read_file(path, limit=MAX_BYTES):
    with Path(path).open("rb") as stream:
        value = stream.read(limit + 1)
    if len(value) > limit:
        raise ValueError("source size limit")
    return value


def run(argv, cwd=None, limit=MAX_BYTES, exits=(0,), timeout=None, env=None):
    """Bound reads and clean up the owned local process group before reaping."""
    if READ_DEADLINE is not None and time.monotonic() >= READ_DEADLINE:
        raise TimeoutError("source timeout")
    process = subprocess.Popen(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                               start_new_session=True, env=env)
    output = bytearray()
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            deadline = time.monotonic() + (TIMEOUT if timeout is None else timeout)
            if READ_DEADLINE is not None:
                deadline = min(deadline, READ_DEADLINE)
            while True:
                left = deadline - time.monotonic()
                if left <= 0 or not selector.select(left):
                    raise TimeoutError("source timeout")
                chunk = os.read(process.stdout.fileno(), min(65536, limit + 1 - len(output)))
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > limit:
                    raise ValueError("source size limit")
        # Keep the leader waitable until group cleanup; reaping it first can hide
        # surviving descendants and release its process-group identity for reuse.
        while (status := os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)) is None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("source timeout")
            time.sleep(min(.01, left))
        if status.si_code != os.CLD_EXITED or status.si_status not in exits:
            raise ValueError("source command failed")
        return bytes(output)
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        except PermissionError:
            # Darwin reports EPERM for zombie-only groups. The leader stays
            # waitable; no UID-changing/privileged descendants are supported.
            if sys.platform != "darwin" or os.waitid(
                    os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
                raise
        finally:
            process.wait()
            process.stdout.close()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("source redirects are not accepted")


def read_source(location):
    if not isinstance(location, str) or not location:
        raise ValueError("invalid source location")
    if location.startswith(("http://", "https://")):
        request = urllib.request.Request(location, headers={"Accept": "application/json"})
        try:
            response = urllib.request.build_opener(NoRedirect).open(request, timeout=TIMEOUT)
        except urllib.error.HTTPError as error:
            error.close()
            raise ValueError("source HTTP failure") from None
        with response:
            deadline = time.monotonic() + TIMEOUT
            chunks, size = [], 0
            while True:
                chunk = response.read1(min(65536, MAX_BYTES + 1 - size))
                if time.monotonic() > deadline:
                    raise TimeoutError("source timeout")
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ValueError("source size limit")
            if response.length not in (None, 0):
                raise http.client.IncompleteRead(b"", response.length)
            return json.loads(b"".join(chunks))
    return json.loads(read_file(location))


def natural(value, maximum=2**53):
    if type(value) is not int or not 0 <= value <= maximum:
        raise ValueError("invalid integer")
    return value


def validate_cohort(record, now):
    """Shape of the server's cohort record; a bad one is a bad server source, as for any field."""
    if not isinstance(record, dict):
        raise ValueError("invalid cohort record")
    if "error" in record:
        if set(record) != {"error"} or record["error"] != "cohort_unavailable":
            raise ValueError("invalid cohort record")
        return
    if (set(record) != {"result", "timer_active", "last_completed_at", "last_failure_at", "failure_streak",
                        "failing_since", "report", "report_at"}
            or record["result"] not in ("running", "ok", "failed") or type(record["timer_active"]) is not bool):
        raise ValueError("invalid cohort record")
    natural(record["failure_streak"])
    if (record["failing_since"] is None) != (record["failure_streak"] == 0):
        raise ValueError("invalid cohort failure streak")
    for key in ("last_completed_at", "report_at", "failing_since"):
        if record[key] is not None and natural(record[key]) > now:
            raise ValueError("future cohort evidence")
    if natural(record["last_failure_at"]) > now:
        raise ValueError("future cohort evidence")
    report = record["report"]
    if report is None:
        return
    if (not isinstance(report, dict) or set(report) != {*COHORT_REPORT_FIELDS, "admissible_backlog"}
            or record["report_at"] is None):
        raise ValueError("invalid cohort report")
    if not isinstance(report["status"], str) or not NAME.fullmatch(report["status"]):
        raise ValueError("invalid cohort status")
    for key in ("admitted_unique", "limit"):
        natural(report[key])
    for key in ("fresh_pairs_in_scan", "currently_eligible_unsent_replicas", "per_host_buffer_limit",
                "admissible_backlog"):
        if report[key] is not None:
            natural(report[key])
    inflight = report["native_gpu_inflight"]
    if inflight is not None and (not isinstance(inflight, dict) or len(inflight) > 8):
        raise ValueError("invalid cohort inflight")
    for value in (inflight or {}).values():
        natural(value)


def validate_signals(tick, now):
    """The controller's own signals (#1698), all or none."""
    caps, progress, p90 = tick["caps"], tick["progress"], tick["tick_p90_s"]
    if not isinstance(caps, dict) or len(caps) > MAX_CAPS:
        raise ValueError("invalid controller caps")
    for name, cap in caps.items():
        if (not isinstance(name, str) or not NAME.fullmatch(name) or not isinstance(cap, dict)
                or set(cap) != {"count", "limit"} or natural(cap["limit"]) == 0):
            raise ValueError("invalid controller cap")
        natural(cap["count"])
    if tick["ownership_conflicts"] is not None:
        natural(tick["ownership_conflicts"])
    if not isinstance(progress, dict) or set(progress) != set(PROGRESS_FIELDS):
        raise ValueError("invalid controller progress")
    for field in PROGRESS_FIELDS:
        if progress[field] is not None and natural(progress[field]) > now and field != "pending":
            raise ValueError("future controller progress")
    if p90 is not None and (type(p90) not in (int, float) or not math.isfinite(p90) or p90 < 0):
        raise ValueError("invalid controller tick trend")


def validate_dbbackup(document, now):
    """Each part is its record or {"error": <a DBBACKUP_FAILURES code>}. An R2 observation older
    than R2_MAX_AGE_S becomes r2_unavailable: a cache that stopped refreshing proves nothing."""
    fields = {"replica": ("io_running", "sql_running", "lag_s"),
              "r2": ("newest_dump_at", "newest_binlog_at", "checked_at"),
              "drill": ("pass", "finished_at")}
    for part, keys in fields.items():
        record = document[part]
        if not isinstance(record, dict):
            raise ValueError("invalid dbbackup part")
        if "error" in record:
            if set(record) != {"error"} or record["error"] not in DBBACKUP_FAILURES:
                raise ValueError("invalid dbbackup failure")
            continue
        if set(record) != set(keys):
            raise ValueError("invalid dbbackup record")
    replica = document["replica"]
    if "error" not in replica:
        if type(replica["io_running"]) is not bool or type(replica["sql_running"]) is not bool:
            raise ValueError("invalid replica threads")
        if replica["lag_s"] is not None:
            natural(replica["lag_s"])
    r2 = document["r2"]
    if "error" not in r2:
        for key in ("newest_dump_at", "newest_binlog_at"):
            if r2[key] is not None and natural(r2[key]) > now + 300:
                raise ValueError("future backup object")
        if not 0 <= now - natural(r2["checked_at"]) <= R2_MAX_AGE_S:
            document["r2"] = {"error": "r2_unavailable"}
    drill = document["drill"]
    if "error" not in drill:
        if type(drill["pass"]) is not bool or natural(drill["finished_at"]) > now + 300:
            raise ValueError("invalid drill record")


def validate_tick(tick, now, fresh_s=900):
    """One tick record: the live plan's, or a plan's in plans (#1690)."""
    if not isinstance(tick, dict):
        raise ValueError("invalid tick")
    if tick["ok"] is not None and type(tick["ok"]) is not bool:
        raise ValueError("invalid tick outcome")
    if type(tick["seconds"]) not in (int, float) or not math.isfinite(tick["seconds"]) or tick["seconds"] < 0:
        raise ValueError("invalid tick duration")
    if not 0 <= now - natural(tick["finished_at"]) <= fresh_s:
        raise ValueError("stale controller evidence")
    if any(natural(tick.get(key, 0)) > now for key in (
            "last_failure_at", "controller_failure_at", "maintenance_failure_at")):
        raise ValueError("future controller failure")
    if "failed_in_a_row" in tick:
        # The evaluator reads both together.
        natural(tick["failed_in_a_row"])
        natural(tick.get("maintenance_failure_at"))
    if tick.get("last_ok_at") is not None and natural(tick["last_ok_at"]) > now:
        raise ValueError("future controller success")
    if tick.get("skipped_at") is not None and natural(tick["skipped_at"]) > now:
        raise ValueError("future controller skip")
    if tick.get("recovery_s") is not None and not 60 <= natural(tick["recovery_s"]) <= PLAN_MAX_WINDOW_S:
        raise ValueError("invalid plan recovery")
    rates = tick.get("cap_rates", {})
    if not isinstance(rates, dict) or len(rates) > MAX_CAPS or any(
            not isinstance(name, str) or not NAME.fullmatch(name) or type(rate) not in (int, float)
            or not math.isfinite(rate) for name, rate in rates.items()):
        raise ValueError("invalid controller cap rates")
    latest = tick.get("cap_latest", {})
    if not isinstance(latest, dict) or len(latest) > MAX_CAPS or any(
            not isinstance(name, str) or not NAME.fullmatch(name) or natural(count) > 10**9
            for name, count in latest.items()):
        raise ValueError("invalid controller cap counts")
    if tick.get("paused_by") is not None:
        # A pause hides controller_progress (feed_status), so only paused_by()'s own forms count,
        # and only on the paused tick's shape: nothing ran.
        paused = tick["paused_by"]
        if (not isinstance(paused, str)
                or not (paused in (PAUSED_TIMERS, PAUSED_MARKER) or PAUSE_UNIT.fullmatch(paused))
                or tick["ok"] is not None or tick["seconds"] != 0):
            raise ValueError("invalid controller pause")
    if tick.get("tick_n") is not None:
        natural(tick["tick_n"])
    if tick.get("dead_letters_last_day") is not None:
        natural(tick["dead_letters_last_day"])
    if tick.get("tick_p50_s") is not None and (
            type(tick["tick_p50_s"]) not in (int, float) or not math.isfinite(tick["tick_p50_s"])
            or tick["tick_p50_s"] < 0):
        raise ValueError("invalid tick median")
    if "failed_last_hour" in tick:
        natural(tick["failed_last_hour"])
        if tick.get("last_hour_reason") is not None and tick["last_hour_reason"] not in FAILURE_REASONS:
            raise ValueError("invalid controller failure reason")
    # The failing step beside each reason (absent from an older collector): a listed step, never text.
    if any(tick.get(key) is not None and tick[key] not in FAILURE_STEPS for key in ("step", "last_hour_step")):
        raise ValueError("invalid controller failure step")
    if "reason" in tick or "same_error_in_a_row" in tick:
        # Read together (#1698): a class from the fixed list, never error text.
        if tick.get("reason") is not None and tick.get("reason") not in FAILURE_REASONS:
            raise ValueError("invalid controller failure reason")
        natural(tick.get("same_error_in_a_row"))
    if any(field in tick for field in SIGNAL_FIELDS):
        validate_signals(tick, now)


def validate_plans(plans, now):
    """The per-plan ticks (#1690): ids and fixed words only, one entry per plan."""
    if not isinstance(plans, list) or len(plans) > MAX_PLANS:
        raise ValueError("invalid plans")
    seen = set()
    for plan in plans:
        if (not isinstance(plan, dict) or set(plan) != {"id", "kind", "state", "paused_at", "tick", "error", "window_s"}
                or type(plan["window_s"]) is not int or not PLAN_MIN_WINDOW_S <= plan["window_s"] <= PLAN_MAX_WINDOW_S
                or not isinstance(plan["id"], str) or not re.fullmatch(r"[0-9a-f]{8}|[0-9a-f]{16}", plan["id"])
                or plan["id"] in seen or plan["kind"] not in PLAN_KINDS or plan["state"] not in PLAN_STATES):
            raise ValueError("invalid plan")
        seen.add(plan["id"])
        # Paused is exactly the state with a time it began.
        if (plan["state"] == "paused") != (plan["paused_at"] is not None):
            raise ValueError("invalid plan pause")
        if plan["paused_at"] is not None and natural(plan["paused_at"]) > now:
            raise ValueError("future plan pause")
        if plan["error"] not in (None, PLANS_ERROR) or (plan["error"] is not None) != (plan["state"] == "unknown"):
            raise ValueError("invalid plan error")
        if plan["tick"] is not None:
            validate_tick(plan["tick"], now, plan["window_s"] + MAX_AGE)  # the document ages too
            if "failed_in_a_row" not in plan["tick"] or "failed_last_hour" not in plan["tick"] \
                    or "same_error_in_a_row" not in plan["tick"]:
                raise ValueError("invalid plan tick")


def fresh(document, now, kind):
    if not isinstance(document, dict):
        raise ValueError("source must be an object")
    if (type(document.get("schema_version")) is not int or document.get("schema_version") != 1
            or document.get("source") != kind):
        raise ValueError("source unavailable")
    observed = natural(document.get("observed_at"))
    if 0 <= now - observed <= MAX_AGE:
        return valid(document, now, kind)
    # Too old or future-dated: stale only if the evaluator would have taken it at some moment
    # it was fresh, at its own time (an older tick) or as it expired (a tick finished after the
    # envelope); a malformed payload is invalid at both and stays unavailable_or_invalid.
    for at in (observed, observed + MAX_AGE):
        try:
            valid(document, at, kind)
            break
        except (SupplyUnknown, SourceFailed):  # a known error envelope, only too old
            break
        except ValueError:
            if at != observed:
                raise
    raise StaleSource(observed)


def error_archive_runs(document, now):
    """The archive_runs of a fresh controller no_recent_controller_tick envelope (#835), else None. The
    tick stays unknown; only the runs ride along, validated on their own, so a bad block is dropped
    without changing the source's reason."""
    try:
        if (document.get("source") == "controller" and document.get("error") == NO_RECENT_TICK
                and 0 <= now - natural(document.get("observed_at")) <= MAX_AGE
                and "archive_runs" in document):
            validate_archive_runs(document["archive_runs"], now)
            return document["archive_runs"]
    except (ValueError, TypeError, KeyError, AttributeError):
        pass
    return None


def error_timer_active(document, now):
    """The timer_active of a fresh controller no_recent_controller_tick envelope (#2118), else None.
    A stopped timer is why the tick is unknown, so the flag rides along like archive_runs."""
    if (isinstance(document, dict) and document.get("source") == "controller"
            and document.get("error") == NO_RECENT_TICK and type(document.get("timer_active")) is bool
            and type(document.get("observed_at")) is int and 0 <= now - document["observed_at"] <= MAX_AGE):
        return document["timer_active"]
    return None


def error_archive_timers(document, now):
    """The archive_timers of a fresh controller no_recent_controller_tick envelope (#2052), else None.
    A pause that stops the archive timers stops the ticks too."""
    try:
        if (document.get("source") == "controller" and document.get("error") == NO_RECENT_TICK
                and type(document.get("observed_at")) is int
                and 0 <= now - document["observed_at"] <= MAX_AGE):
            validate_archive_timers(document["archive_timers"], now)
            return document["archive_timers"]
    except (ValueError, TypeError, KeyError, AttributeError):
        pass
    return None


def valid(document, now, kind):
    if document.get("error"):
        if kind == "client" and document["error"] in SOURCE_UNKNOWN_REASONS:
            raise SupplyUnknown(document["error"])
        if kind == "controller" and document["error"] == NO_RECENT_TICK:
            raise SupplyUnknown(NO_RECENT_TICK)
        if kind == "server" and document["error"] in SERVER_FAILURES:
            raise SourceFailed(document["error"])
        raise ValueError("source unavailable")
    if kind == "controller":
        # Absent from a source older than #1698: the fixed 15 minutes.
        window = PLAN_MIN_WINDOW_S
        if "tick_window_s" in document:
            window = document["tick_window_s"]
            if type(window) is not int or not PLAN_MIN_WINDOW_S <= window <= PLAN_MAX_WINDOW_S:
                raise ValueError("invalid tick window")
            window += MAX_AGE  # the document ages too
        validate_tick(document["tick"], now, window)
        if "plans" in document:
            validate_plans(document["plans"], now)
        if "plans_error" in document and document["plans_error"] != PLANS_ERROR:
            raise ValueError("invalid plan discovery failure")
        if "archive_runs" in document:
            validate_archive_runs(document["archive_runs"], now)
        if "timer_active" in document and type(document["timer_active"]) is not bool:
            raise ValueError("invalid timer state")
        if "archive_timers" in document:
            validate_archive_timers(document["archive_timers"], now)
    if kind == "dbbackup":
        validate_dbbackup(document, now)
    if kind == "backlog":
        if not isinstance(document["backlogs"], dict):
            raise ValueError("invalid backlogs")
        for app in APP_NAMES:
            if document["backlogs"][app] is not None:
                natural(document["backlogs"][app])
    if kind == "server":
        if any(not isinstance(document[key], dict) for key in (
                "last_workunits", "minimum_versions", "host_preferences", "plans")):
            raise ValueError("invalid server mappings")
        natural(document["enabled_until"])
        for app in APP_NAMES:
            if natural(document["last_workunits"][app]) > now:
                raise ValueError("future workunit")
            natural(document["minimum_versions"][app])
        if (len(document["plans"]) > 256 or any(not isinstance(plan, dict)
                or any(not isinstance(value, str) for value in plan.values())
                for plan in document["plans"].values())):
            raise ValueError("invalid scheduler policies")
        for prefs in document["host_preferences"].values():
            if (not isinstance(prefs, dict)
                    or not isinstance(prefs["apps"], list) or not set(prefs["apps"]) <= set(APP_NAMES)
                    or not isinstance(prefs["blocked"], list)
                    or not set(prefs["blocked"]) <= {"CPU", "NVIDIA", "ATI", "intel_gpu", "apple_gpu"}
                    or type(prefs.get("fallback", False)) is not bool):
                raise ValueError("invalid host preferences")
        if (not isinstance(document["units"], list) or not isinstance(document["versions"], list)
                or len(document["units"]) > MAX_UNIT_ROWS or len(document["versions"]) > 256
                or any(not isinstance(row, dict) for row in document["units"] + document["versions"])):
            raise ValueError("inventory limit")
        for unit in document["units"]:
            if unit["app"] not in APP_NAMES or not isinstance(unit["hosts"], list):
                raise ValueError("invalid workunit")
            for key in ("id", "batch", "app_version_num", "hr_class", "unsent", "assignments"):
                natural(unit[key])
            for host in unit["hosts"]:
                natural(host)
            for key in ("rsc_memory_bound", "rsc_disk_bound"):
                if type(unit[key]) not in (int, float) or not math.isfinite(unit[key]) or unit[key] < 0:
                    raise ValueError("invalid workunit resource bound")
        if len({u["id"] for u in document["units"]}) != len(document["units"]):
            raise ValueError("duplicate workunits")
        for version in document["versions"]:
            natural(version["version_num"])
            if (version["app"] not in APP_NAMES or not isinstance(version["platform"], str)
                    or version["plan_class"] and version["plan_class"] not in document["plans"]):
                raise ValueError("invalid dispatchable version")
        if "cohort" in document:
            # An unusable cohort record makes only the Qwen check unknown, never the server source.
            try:
                validate_cohort(document["cohort"], now)
            except (ValueError, KeyError, TypeError):
                document["cohort"] = {"error": "cohort_unavailable"}
        if "feeder_allocation" in document:
            guard = document["feeder_allocation"]
            if (not isinstance(guard, dict) or set(guard) != {"status", "reason", "app_ids"}
                    or guard["status"] not in GUARD_STATUSES
                    or not isinstance(guard["reason"], str) or not NAME.fullmatch(guard["reason"])
                    or not isinstance(guard["app_ids"], list) or len(guard["app_ids"]) > 768):
                raise ValueError("invalid feeder allocation")
            for app_id in guard["app_ids"]:
                natural(app_id)
        if "handoff_r2_copy" in document:
            copy = document["handoff_r2_copy"]
            if (not isinstance(copy, dict) or set(copy) != {"status", "reason", "finished_at"}
                    or copy["status"] not in HANDOFF_R2_STATUSES
                    or not isinstance(copy["reason"], str) or not NAME.fullmatch(copy["reason"])
                    or (copy["finished_at"] is None) != (copy["status"] in ("unknown", "off"))):
                raise ValueError("invalid handoff R2 copy")
            if copy["finished_at"] is not None and natural(copy["finished_at"]) > now:
                raise ValueError("handoff R2 copy from the future")
        if "root_disk" in document:
            disk = document["root_disk"]
            if (not isinstance(disk, dict) or set(disk) != {"status", "reason", "free_bytes", "total_bytes"}
                    or disk["status"] not in ROOT_DISK_STATUSES
                    or not isinstance(disk["reason"], str) or not NAME.fullmatch(disk["reason"])
                    or (disk["free_bytes"] is None) != (disk["status"] == "unknown")
                    or (disk["total_bytes"] is None) != (disk["status"] == "unknown")):
                raise ValueError("invalid root disk")
            if disk["status"] == "ok" and not 0 <= natural(disk["free_bytes"]) <= natural(disk["total_bytes"]):
                raise ValueError("root disk free space over its size")
        if "wrapper_stops" in document:
            validate_wrapper_stops(document["wrapper_stops"], now)
        if "unsendable_work" in document:
            validate_unsendable(document["unsendable_work"], now)
        if "general_admission" in document:
            record = document["general_admission"]
            if (not isinstance(record, dict) or set(record) != {"status", "reason", "plan_classes"}
                    or record["status"] not in ADMISSION_STATUSES
                    or not isinstance(record["reason"], str) or not NAME.fullmatch(record["reason"])
                    or not isinstance(record["plan_classes"], list)
                    or len(record["plan_classes"]) > MAX_ADMISSION_CLASSES
                    or any(not isinstance(name, str) or not NAME.fullmatch(name)
                           for name in record["plan_classes"])
                    or (record["status"] == "closed") != bool(record["plan_classes"])):
                raise ValueError("invalid general admission")
    if kind == "client":
        if (natural(document["host_id"]) == 0 or not isinstance(document["versions"], list)
                or len(document["versions"]) > 256
                or any(not isinstance(version, dict) for version in document["versions"])):
            raise ValueError("invalid own host")
        if ("capacity_unproven" in document or "unproven" in document) and (
                document.get("capacity_unproven") is not True or document.get("unproven") not in SOURCE_UNKNOWN_REASONS):
            # Both or neither (#1698): a host whose running tasks can't be counted.
            raise ValueError("invalid unproven capacity")
        if (not isinstance(document.get("gpu_memory", {}), dict)
                or not isinstance(document.get("gpu_capabilities", {}), dict)
                or any(not isinstance(caps, dict) for caps in document.get("gpu_capabilities", {}).values())):
            raise ValueError("invalid GPU capabilities")
        for field in ("idle_cpu", "available_cpu", "memory_bytes", "disk_bytes"):
            value = document.get(field, document["idle_cpu"]) if field == "available_cpu" else document[field]
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError("invalid capacity")
        if not isinstance(document["idle_gpu"], dict) or len(document["idle_gpu"]) > 8:
            raise ValueError("invalid devices")
        for field in ("idle_gpu", "gpu_devices", "used_gpu"):
            devices = document.get(field, {})
            if not isinstance(devices, dict) or len(devices) > 8:
                raise ValueError("invalid devices")
            for value in devices.values():
                if type(value) not in (int, float) or not math.isfinite(value) or not 0 <= value <= 64:
                    raise ValueError("invalid GPU capacity")
        for version in document["versions"]:
            if (version["app"] not in APP_NAMES or not isinstance(version["platform"], str)
                    or version["gpu"] is not None and not isinstance(version["gpu"], str)):
                raise ValueError("invalid client application")
            natural(version["version_num"])
            for key in ("cpus", "gpu_count"):
                value = version[key]
                if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                    raise ValueError("invalid resource profile")
            if version["cpus"] <= 0 or bool(version["gpu"]) != (version["gpu_count"] > 0):
                raise ValueError("invalid slot profile")
    return document


def xml(raw):
    if b"<!DOCTYPE" in raw.upper() or b"<!ENTITY" in raw.upper():
        raise ValueError("unsafe XML")
    return ET.fromstring(raw)


def window(path):
    values = re.findall(r"^ENABLED_UNTIL=([0-9]+)\s*$",
                        read_file(path, 65536).decode(), re.MULTILINE)
    if len(values) != 1:
        raise ValueError("missing or duplicate ENABLED_UNTIL")
    return int(values[0])


# The BOINC connection and TLS settings remain in boinc_db.inc/config.xml.
# No result text, project credentials, user names or host addresses are exported.
PHP = r"""
// A failure is one fixed code on the last output line (feed_collect.PHP_FAILURES), never its text.
function feed_fail($code) {
    echo "\n", json_encode(['feed_failure' => $code]), "\n";
    exit(3);
}
// ER_QUERY_TIMEOUT (3024): a statement ran past its MAX_EXECUTION_TIME hint.
function feed_db_code($errno) {
    return intval($errno) === 3024 ? 'database_query_timeout' : 'database_query_failed';
}
// php -r never calls set_exception_handler for a top-level throw, so the body is one try.
try {
function feed_config() {
    $raw = @file_get_contents('../../config.xml', false, null, 0, 8388609);
    if ($raw === false || strlen($raw) > 8388608 || preg_match('/<!DOCTYPE|<!ENTITY/i', $raw)) {
        throw new Exception('scheduler_config_invalid');
    }
    return $raw;
}
$feed_config_before = feed_config();
libxml_use_internal_errors(true);
$feed_config_xml = simplexml_load_string($feed_config_before, 'SimpleXMLElement', LIBXML_NONET);
libxml_clear_errors();
if ($feed_config_xml === false) throw new Exception('scheduler_config_invalid');
// Match native_qwen_one_result_per_host's raw tokens without deploying that operator helper.
$feed_flags = $feed_config_xml->xpath('/boinc/config/one_result_per_host_per_wu');
if (count($feed_flags) !== 1 ||
    count($feed_config_xml->xpath('//one_result_per_host_per_wu')) !== 1 ||
    preg_match_all('/<one_result_per_host_per_wu[\s>\/]/', $feed_config_before) !== 1 ||
    preg_match_all('/<config[\s>\/]/', $feed_config_before) !== 1 ||
    preg_match('/<config>(?:(?!<\/config>).)*(?:<one_result_per_host_per_wu\s*\/>|'
        .'<one_result_per_host_per_wu>\s*1\s*<\/one_result_per_host_per_wu>)/s', $feed_config_before) !== 1) {
    throw new Exception('one_result_per_host_missing');
}
require_once 'boinc_db.inc';
// get() prints an error page and exits when it can't connect; get_aux() leaves a null instance.
BoincDb::get_aux(1);
$db = BoincDb::$instance;
if (!$db) throw new Exception('database_unavailable');
function rows($sql, $limit = 8000) {
    global $db;
    $r = $db->do_query($sql);
    if (!$r) throw new Exception(feed_db_code(method_exists($db, 'base_errno') ? $db->base_errno() : 0));
    $out = [];
    while ($row = $r->fetch_assoc()) {
        if (count($out) >= $limit) throw new Exception('database_row_limit');
        $out[] = $row;
    }
    return $out;
}
if (!$db->do_query('SET SESSION TRANSACTION READ ONLY') ||
    !$db->do_query('START TRANSACTION WITH CONSISTENT SNAPSHOT')) throw new Exception('database_unavailable');
// Batch 7301 holds the trials of new Tesseract models (docs/boinc/apps/trial-models.md). They are
// sent by hand, so they are neither production's queue nor a sign that production submits work.
$apps = rows("SELECT /*+ MAX_EXECUTION_TIME(5000) */ a.name,a.id,a.min_version,
    COALESCE(MAX(w.create_time),0) AS last_workunit
    FROM app a LEFT JOIN workunit w ON a.id=w.appid AND w.batch<>7301
    WHERE a.name IN ('usnm_ocr','usnm_qwen') GROUP BY a.id");
$versions = rows("SELECT /*+ MAX_EXECUTION_TIME(5000) */ a.name AS app,
    av.id,av.version_num,av.plan_class,p.name AS platform
    FROM app_version av JOIN app a ON a.id=av.appid JOIN platform p ON p.id=av.platformid
    WHERE av.deprecated=0 AND a.deprecated=0 AND p.deprecated=0 AND a.name IN ('usnm_ocr','usnm_qwen')");
$preferences = rows("SELECT /*+ MAX_EXECUTION_TIME(5000) */ h.id,h.venue,u.project_prefs
    FROM host h JOIN user u ON u.id=h.userid LIMIT 8001");
// assignment has no index on workunitid, so its rows are counted in one pass and joined. A
// subquery per unsent workunit read the whole table each time and passed 5 s at about 3,600
// unsent workunits and 11,000 assignments (8 Dec 2026).
// The join read 4,175 unsent workunits and 11,049 assignments in 0.05 s on the production
// database (three runs, 8 Dec 2026), so the 24,000-row ceiling is far inside the 5 s limit.
$units = rows("SELECT /*+ MAX_EXECUTION_TIME(5000) */ a.name AS app,w.id,w.batch,
    w.create_time,w.app_version_num,w.hr_class,w.rsc_memory_bound,w.rsc_disk_bound,
    COUNT(*) AS unsent,
    IFNULL(MAX(x.n),0) AS assignments,
    (SELECT JSON_ARRAYAGG(r2.hostid) FROM result r2 WHERE r2.workunitid=w.id
        AND r2.hostid>0) AS hosts
    FROM workunit w JOIN app a ON a.id=w.appid JOIN result r ON r.workunitid=w.id
    LEFT JOIN (SELECT workunitid,COUNT(*) AS n FROM assignment GROUP BY workunitid) x
        ON x.workunitid=w.id
    WHERE a.name IN ('usnm_ocr','usnm_qwen') AND r.server_state=2
        AND r.hostid=0 AND r.sent_time=0 AND r.outcome=0
        AND w.canonical_resultid=0 AND w.error_mask=0 AND w.batch<>7301
    GROUP BY w.id LIMIT 24001", 24000);
$db->do_query('ROLLBACK');
if ($feed_config_before !== feed_config()) throw new Exception('config_changed');
echo json_encode(['apps'=>$apps,'versions'=>$versions,'units'=>$units,'preferences'=>$preferences], JSON_THROW_ON_ERROR);
} catch (Throwable $e) {
    // PHP 8.1+ mysqli throws on a failed query (its code is the MySQL error number) rather
    // than do_query() returning false.
    if ($e instanceof mysqli_sql_exception) feed_fail(feed_db_code($e->getCode()));
    $codes = ['scheduler_config_invalid', 'one_result_per_host_missing', 'database_unavailable',
              'database_query_timeout', 'database_query_failed', 'database_row_limit', 'config_changed'];
    feed_fail(in_array($e->getMessage(), $codes, true) ? $e->getMessage() : 'inventory_php_error');
}
"""


def host_preferences(rows, apps):
    """Reduce authoritative server account/venue preferences; never export their raw XML."""
    preferences = {}
    for row in rows:
        raw = (row["project_prefs"] or "").encode()
        root = xml(raw) if raw.strip().startswith(b"<project_preferences") else xml(b"<project_preferences>" + raw + b"</project_preferences>")
        venues = [v for v in root.findall("venue") if v.get("name") == row["venue"]]
        if len(venues) > 1:
            raise ValueError("ambiguous venue preferences")
        node = venues[0] if venues else root
        specific = node.findall("project_specific")
        if len(specific) > 1 or specific and any(node.find(tag) is not None for tag in (
                "apps_selected", "app_id", "allow_non_preferred_apps")):
            raise ValueError("ambiguous project-specific preferences")
        app_prefs = specific[0] if specific else node
        selection = app_prefs.find("apps_selected")
        ids = app_prefs.findall("app_id") if selection is None else selection.findall("app_id")
        selected = {int(n.text) for n in ids}
        allowed = [app["name"] for app in apps if int(app["id"]) in selected] if ids or selection is not None else list(APP_NAMES)
        fallback = app_prefs.findtext("allow_non_preferred_apps", "0").strip() == "1" and set(allowed) != set(APP_NAMES)
        blocked = []
        for resource, tag in (("CPU", "no_cpu"), ("NVIDIA", "no_cuda"), ("ATI", "no_ati"),
                              ("intel_gpu", "no_intel_gpu"), ("apple_gpu", "no_apple_gpu")):
            if node.findtext(tag, "0").strip() == "1":
                blocked.append(resource)
        preferences[str(int(row["id"]))] = {"apps": allowed, "blocked": blocked, "fallback": fallback}
    return preferences


def guard_report(raw):
    """Keep the guard's status, reason and drifted app IDs; anything else is unavailable."""
    report = json.loads(raw)
    if (not isinstance(report, dict) or report.get("event") != "boinc_feeder_slot_guard"
            or type(report.get("schema_version")) is not int or report["schema_version"] != 1
            or report.get("status") not in GUARD_STATUSES
            or not isinstance(report.get("reason"), str) or not NAME.fullmatch(report["reason"])):
        raise ValueError("invalid guard report")
    ids = []
    for key in ("added_app_ids", "removed_app_ids", "weight_changed_app_ids"):
        values = report.get(key, [])
        if not isinstance(values, list) or len(values) > 256:
            raise ValueError("invalid guard app IDs")
        ids += [natural(value) for value in values]
    return {"status": report["status"], "reason": report["reason"], "app_ids": sorted(set(ids))}


def feeder_allocation(guard, project, container=None, container_project="/project/usnmocr"):
    """The server image's read-only slot guard. Its failure is unknown, not the source's."""
    command = [sys.executable, guard, "--project", str(project)]
    if container:
        command = ["podman", "exec", "--user", "boincadm", container,
                   "/usr/bin/python3", guard, "--project", container_project]
    try:
        return guard_report(run(command, limit=65536, exits=(0, 1, 2)))
    except (OSError, ValueError, TypeError, RecursionError):
        return dict(GUARD_UNAVAILABLE)


def general_admission(project, plans):
    """A class the cohort journal means to be generally admitted that `plans` (the policy just
    read) bounds or lacks: a closure nothing journalled (#1715), as when a policy refresh from an
    older image dropped Intel's admission. The newest record's `general_intent` carries every
    class a journalled change opened and no journalled change has closed since, so an unrelated
    later window (the refill journals them all day) does not hide the closure, and a journalled
    window or stop that itself closes a class takes it off the list. A record from before the
    field has only `general_admission`, the classes its own change left admitted. No journal yet
    is a match. A journal that can't be listed, read or understood is unknown, never the server
    source's failure."""
    def unknown(reason):
        return {"status": "unknown", "reason": reason, "plan_classes": []}

    directory = Path(project) / ADMISSION_JOURNAL
    newest = None
    try:
        with os.scandir(directory) as entries:
            for count, entry in enumerate(entries, 1):
                if count > MAX_ADMISSION_JOURNALS:
                    return unknown("journal_too_large")
                if not entry.name.endswith(".json") or not entry.is_file(follow_symlinks=False):
                    continue
                key = (entry.stat(follow_symlinks=False).st_mtime_ns, entry.name)
                if newest is None or key > newest:
                    newest = key
    except FileNotFoundError:
        return {"status": "match", "reason": "no_journal", "plan_classes": []}
    except OSError:
        return unknown("journal_unreadable")
    if newest is None:
        return {"status": "match", "reason": "no_journal", "plan_classes": []}
    try:
        record = json.loads(read_file(directory / newest[1]))
        admitted = record["general_intent"] if "general_intent" in record else record["general_admission"]
        if (not isinstance(admitted, list) or len(admitted) > MAX_ADMISSION_CLASSES
                or any(not isinstance(name, str) or not NAME.fullmatch(name) for name in admitted)):
            raise ValueError("invalid journal record")
    except OSError:
        return unknown("journal_unreadable")
    except (ValueError, KeyError, TypeError, RecursionError):
        return unknown("journal_invalid")
    closed = sorted(name for name in set(admitted)
                    if name not in plans or "min_wu_id" in plans[name] or "max_wu_id" in plans[name])
    if closed:
        return {"status": "closed", "reason": "closed_without_journal", "plan_classes": closed}
    return {"status": "match", "reason": "policy_matches_journal", "plan_classes": []}


WRAPPER_STOPS_PHP = r"""
// Reads the output of the tasks received from $argv[1] up to $argv[2] and prints one JSON object:
// counts for each app, version and host. A failure is one fixed code, as in PHP above.
function stops_fail($code) {
    echo "\n", json_encode(['feed_failure' => $code]), "\n";
    exit(3);
}
try {
require_once 'boinc_db.inc';
BoincDb::get_aux(1);
$db = BoincDb::$instance;
if (!$db || !$db->do_query('SET SESSION TRANSACTION READ ONLY')) stops_fail('database_unavailable');
function read($sql) {
    global $db;
    $r = $db->do_query($sql);
    if (!$r) {
        $errno = method_exists($db, 'base_errno') ? intval($db->base_errno()) : 0;
        stops_fail($errno === 3024 ? 'database_query_timeout' : 'database_query_failed');
    }
    while ($row = $r->fetch_assoc()) yield $row;
}
$since = intval($argv[1]);
$until = intval($argv[2]);
$ids = [];
foreach (read("SELECT /*+ MAX_EXECUTION_TIME(60000) */ id FROM result
    WHERE received_time >= $since AND received_time < $until ORDER BY id LIMIT 1000001") as $row)
    $ids[] = intval($row['id']);
if (count($ids) > 1000000) stops_fail('database_row_limit');
$counts = [];
$ends = "/stopped the container's processes instead|killed the container; it will start again" .
    "|running docker command: (?:unpause|start) |docker_wrapper \\d+ starting/";
// The output is up to 64 KB a task, so it is read in small groups by key, with a rest between them.
foreach (array_chunk($ids, 200) as $i => $chunk) {
    if ($i) usleep(50000);
    $list = implode(',', $chunk);
    foreach (read("SELECT /*+ MAX_EXECUTION_TIME(60000) */ a.name AS app,r.app_version_num,r.hostid,r.stderr_out
            FROM result r JOIN app a ON a.id=r.appid WHERE r.id IN ($list)") as $row) {
        $text = (string)$row['stderr_out'];
        $key = $row['app'].' '.intval($row['app_version_num']).' '.intval($row['hostid']);
        if (!isset($counts[$key])) {
            $counts[$key] = ['app' => $row['app'], 'version' => intval($row['app_version_num']),
                'host' => intval($row['hostid']), 'results' => 0, 'pause_failed' => 0, 'unhandled' => 0,
                'brief' => 0, 'not_stopped' => 0, 'not_removed' => 0];
        }
        $c = &$counts[$key];
        $c['results']++;
        $failed = strrpos($text, 'pause command failed');
        // "unpause command failed" is a failed resume.
        while ($failed !== false && $failed >= 2 && substr($text, $failed - 2, 2) === 'un') {
            $failed = $failed >= 3 ? strrpos(substr($text, 0, $failed - 2), 'pause command failed') : false;
        }
        // One line for each failed try: every 5 seconds for a suspend, and every second at first for an exit.
        // A few are a moment when Podman didn't answer, and the next try worked. So count the tries in a
        // row: they end where the output says that the work was stopped, resumed or started again.
        // The wrapper reports only the first time it stops the processes itself, and never that they go on.
        // Failed tries after that add up over the task: rather a false alarm than a miss.
        $suspend = $exit = 0;
        foreach (preg_split($ends, $text) as $part) {
            $suspend = max($suspend, substr_count($part, "can't stop the container; trying again"));
            $exit = max($exit, substr_count($part, "can't stop the container; not exiting yet"));
        }
        if ($failed !== false) {
            $c['pause_failed']++;
            $after = substr($text, $failed);
            if (!$suspend && !$exit && strpos($after, "stopped the container's processes instead") === false &&
                strpos($after, 'killed the container; it will start again') === false) $c['unhandled']++;
        }
        if ($suspend >= 5 || $exit >= 10) $c['not_stopped']++;
        elseif ($suspend || $exit) $c['brief']++;
        if (substr_count($text, "can't remove the container; trying again") >= 5) $c['not_removed']++;
        unset($c);
    }
}
echo json_encode(['rows' => array_values($counts)]), "\n";
} catch (Throwable $e) {
    // PHP 8.1+ mysqli throws on a failed query, as in PHP above.
    if ($e instanceof mysqli_sql_exception) {
        stops_fail($e->getCode() === 3024 ? 'database_query_timeout' : 'database_query_failed');
    }
    stops_fail('inventory_php_error');
}
"""


def inventory(project, container=None, container_project="/project/usnmocr"):
    """The PHP database inventory, or SourceFailed with the stage that failed."""
    data = php(PHP, project, container, container_project, INVENTORY_TIMEOUT)
    with stage("inventory_invalid"):
        if not isinstance(data, dict) or not all(isinstance(data.get(key), list)
                                                 for key in ("apps", "versions", "units", "preferences")):
            raise ValueError("invalid inventory")
    return data


def php(code, project, container, container_project, timeout, *arguments):
    """Run PHP in the project's html/inc and return the JSON it prints, or SourceFailed."""
    command = ["php", "-r", code, *(("--", *arguments) if arguments else ())]
    if container:
        command = ["podman", "exec", "--workdir", container_project + "/html/inc", container, *command]
    try:
        output = run(command, cwd=None if container else project / "html/inc",
                     exits=(0, PHP_FAILURE_EXIT), timeout=timeout)
    except TimeoutError:
        raise SourceFailed("inventory_timeout") from None
    except Exception:
        raise SourceFailed("inventory_command_failed") from None
    # BOINC's do_query echoes a line of its own before a failure report, so read the last line.
    lines = output.strip().splitlines()
    try:
        report = json.loads(lines[-1]) if lines else None
    except ValueError:
        report = None
    if isinstance(report, dict) and set(report) == {"feed_failure"}:
        raise SourceFailed(report["feed_failure"] if report["feed_failure"] in PHP_FAILURES
                           else "inventory_php_error")
    with stage("inventory_invalid"):
        return json.loads(output)


def handoff_r2_timer(timer):
    """Whether the copy's timer is "on" (active or enabled), "off" (installed, neither) or
    "not_installed", from `systemctl show`; None when systemd can't say. Read-only."""
    try:
        shown = dict(item.split("=", 1) for item in run(
            ["systemctl", "show", timer, "-p", "LoadState", "-p", "ActiveState", "-p", "UnitFileState"]
        ).decode().splitlines() if "=" in item)
    except Exception:
        return None
    if shown.get("LoadState") == "not-found":
        return "not_installed"
    # A masked timer is installed and deliberately off; systemd reports it as LoadState=masked.
    if shown.get("LoadState") not in ("loaded", "masked"):
        return None
    if shown.get("ActiveState") == "active" or shown.get("UnitFileState", "").startswith("enabled"):
        return "on"
    return "off"


def handoff_r2_copy(status_file, timer=None):
    """The hand-off root's R2 copy (#1898): the one JSON line its last run left in the status
    file. Read-only, and never fails the server source: a file that can't be used is "unknown"
    with a fixed reason. A run that found no token or a busy lock writes nothing, so the age
    of the line is the age of the last copy that ran to its end. With a timer unit name, a copy
    whose timer is not installed or not on is "off" (not configured, whatever the file holds),
    and a timer systemd can't report on is unknown."""
    unknown = {"status": "unknown", "finished_at": None}
    if timer:
        state = handoff_r2_timer(timer)
        if state is None:
            return unknown | {"reason": "timer_unreadable"}
        if state != "on":
            return {"status": "off", "reason": "timer_" + state, "finished_at": None}
    try:
        raw = read_file(status_file, 4096)
    except FileNotFoundError:
        return unknown | {"reason": "status_missing"}
    except (OSError, ValueError):
        return unknown | {"reason": "status_unreadable"}
    try:
        line = json.loads(raw)
        if (line.get("event") != "boinc_handoff_r2_copy" or line["result"] not in ("ok", "failed")
                or not HANDOFF_R2_STAMP.fullmatch(line["finished"])):
            raise ValueError("not a copy status")
        finished = int(datetime.fromisoformat(line["finished"].replace("Z", "+00:00")).timestamp())
        # A time before 1970 would fail the whole server source, and a future one would keep a
        # copy that has stopped looking fresh until that time passed.
        if not 0 <= finished <= time.time():
            raise ValueError("finished outside the valid range")
    except (ValueError, KeyError, TypeError, AttributeError):
        return unknown | {"reason": "status_invalid"}
    return {"status": line["result"], "reason": "copy_" + line["result"], "finished_at": finished}


def root_disk(path):
    """The server's root filesystem (#2508): what statvfs says is left for an unprivileged writer
    on the filesystem that holds `path`, and that filesystem's size. Read-only, and never fails
    the server source: a path that can't be measured is "unknown" with a fixed reason."""
    try:
        usage = os.statvfs(path)
        free, total = usage.f_bavail * usage.f_frsize, usage.f_blocks * usage.f_frsize
        if not 0 <= free <= total <= 2**53:
            raise ValueError("free space outside the valid range")
    except (OSError, ValueError):
        return {"status": "unknown", "reason": "disk_unreadable", "free_bytes": None, "total_bytes": None}
    return {"status": "ok", "reason": "measured", "free_bytes": free, "total_bytes": total}


def wrapper_stops_scan(project, previous, container=None, container_project="/project/usnmocr"):
    """The tasks received since the last scan whose output says that docker_wrapper couldn't stop the
    container (#2796): counts by app and version, and the fault to report, if any. Read-only."""
    now = int(time.time())
    until, since = now - WRAPPER_STOPS_SETTLE_S, now - WRAPPER_STOPS_SETTLE_S - WRAPPER_STOPS_WINDOW_S
    try:
        last = json.loads(read_file(previous, 1024 * 1024))["until"]
        if type(last) is int and last < until:
            since = max(last, until - WRAPPER_STOPS_MAX_WINDOW_S)
    except (OSError, ValueError, KeyError, TypeError):
        pass
    report = php(WRAPPER_STOPS_PHP, project, container, container_project, WRAPPER_STOPS_TIMEOUT,
                 str(since), str(until))
    with stage("inventory_invalid"):
        versions, fault = wrapper_faults(report["rows"])
    return {"since": since, "until": until, "versions": versions, "fault": fault}


def wrapper_faults(rows):
    """The scan's per-host counts by app and version, and the worst fault with its hosts."""
    counted = ("results", "pause_failed", "unhandled", "brief", "not_stopped", "not_removed")
    versions = {}
    for row in rows:
        total = versions.setdefault((row["app"], row["version"]), dict.fromkeys(counted, 0) | {"hosts": 0})
        total["hosts"] += 1
        for field in counted:
            total[field] += natural(row[field])

    def without_patch(key):
        total = versions[key]
        return (key[1] >= WRAPPER_FIXED_FROM.get(key[0], 0) and total["unhandled"] >= WRAPPER_UNHANDLED_MIN
                and total["unhandled"] >= WRAPPER_UNHANDLED_SHARE * total["results"])

    fault = None
    for reason, field in zip(WRAPPER_STOPS_REASONS, ("not_stopped", "not_removed", "unhandled")):
        found = [row for row in rows if row[field]
                 and (field != "unhandled" or without_patch((row["app"], row["version"])))]
        if found:
            fault = {"reason": reason, "results": sum(row[field] for row in found),
                     "hosts": sorted({row["host"] for row in found}),
                     "versions": [f"{app} {version}" for app, version
                                  in sorted({(row["app"], row["version"]) for row in found})]}
            break
    return [{"app": app, "version": version} | versions[app, version] for app, version in sorted(versions)], fault


def wrapper_stops(path):
    """The last scan's outcome for the server source: counts and versions, no host. Never fails the
    server source: a file that can't be used is "unknown" with a fixed reason."""
    unknown = {"status": "unknown", "until": None, "results": 0, "hosts": 0, "versions": []}
    try:
        scan = json.loads(read_file(path, 1024 * 1024))
        if scan["source"] != "wrapper-stops" or not 0 < natural(scan["until"]) <= time.time():
            raise ValueError("not a scan")
        fault = scan["fault"]
        record = ({"status": "ok", "reason": "no_fault", "until": scan["until"], "results": 0, "hosts": 0,
                   "versions": []} if fault is None else
                  {"status": "fault", "reason": fault["reason"], "until": scan["until"], "results": fault["results"],
                   "hosts": len(fault["hosts"]), "versions": fault["versions"][:20]})
        validate_wrapper_stops(record, time.time())
        return record
    except FileNotFoundError:
        return unknown | {"reason": "scan_missing"}
    except OSError:
        return unknown | {"reason": "scan_unreadable"}
    except (ValueError, KeyError, TypeError):
        return unknown | {"reason": "scan_invalid"}


def validate_wrapper_stops(record, now):
    if (not isinstance(record, dict)
            or set(record) != {"status", "reason", "until", "results", "hosts", "versions"}
            or record["status"] not in WRAPPER_STOPS_STATUSES
            or not isinstance(record["reason"], str) or not NAME.fullmatch(record["reason"])
            or (record["status"] == "fault") != (record["reason"] in WRAPPER_STOPS_REASONS)
            or (record["until"] is None) != (record["status"] == "unknown")
            or not isinstance(record["versions"], list) or len(record["versions"]) > 20
            or not all(isinstance(v, str) and WRAPPER_VERSION.fullmatch(v) for v in record["versions"])):
        raise ValueError("invalid wrapper stops")
    if (natural(record["results"]) > 0) != (record["status"] == "fault") or natural(record["hosts"]) > record["results"]:
        raise ValueError("invalid wrapper stop counts")
    if record["until"] is not None and natural(record["until"]) > now:
        raise ValueError("wrapper stops from the future")


def batch_ranges(name, plan):
    """The batches a plan class takes, as (first, last) ranges. A class that sets neither bound follows
    the patched scheduler's own table (patch-server-apple-gpu.py), which never refuses batch 0.
    batch-rule-cases.json tests it here and in every other copy."""
    first, last = int(plan.get("min_batch") or 0), int(plan.get("max_batch") or 0)
    if not first and not last:
        if plan.get("docker", "0").strip() in ("", "1"):
            expected = {"docker_mt_2b": 12, "docker_nvidia_cuda_8b": 18, "docker_intel_opencl_4b": 104}.get(name, 1)
        else:
            expected = 8 if "_8b" in name else 2 if "_2b" in name or name == "mt" else 0
        if expected:
            # The plain class also takes the trial readings' batch.
            return ((0, 0), (expected, expected)) + (((7301, 7301),) if name == "docker" and expected == 1 else ())
    return (first, last or 2**63),


def version_windows(database):
    """What each loaded app version takes by workunit: {app: {(version number, first and last
    workunit, first and last batch)}}. Loaded as host_profile reads it: every live version at or above
    the app's min_version when that is set, otherwise the highest of each platform and plan class."""
    loaded, windows = {}, {}
    for version in database["versions"]:
        key = version["app"], version["platform"], version["plan_class"]
        loaded.setdefault(key, set()).add(version["version_num"])
    for (app, _, name), numbers in loaded.items():
        if name and name not in database["plans"]:
            continue  # the scheduler sends nothing for a class the policy doesn't have
        plan = database["plans"][name] if name else {}
        low, high = (int(plan.get(key) or 0) for key in ("min_wu_id", "max_wu_id"))
        minimum = database["minimum_versions"][app]
        for number in (n for n in numbers if n >= minimum) if minimum else (max(numbers),):
            windows.setdefault(app, set()).update(
                (number, low, high or 2**63, first, last) for first, last in batch_ranges(name, plan))
    return windows


def unsendable_work(database, created, now):
    """Unsent workunits that no loaded app version can take, whatever the computer: outside every
    version's workunit and batch range, or pinned to a version number that isn't loaded. Targeted
    (assigned) work is in neither count. Only workunits older than UNSENDABLE_GRACE_S are counted as the fault.
    `sendable` is each app's unsent results without the ones that can't be sent, of any age."""
    record = {"status": "ok", "reason": None, "workunits": 0, "results": 0, "oldest_created_at": None,
              "groups": [], "sendable": {app: 0 for app in APP_NAMES}}
    try:
        windows = version_windows(database)
    except (ValueError, KeyError, TypeError):
        return record | {"status": "unknown", "reason": "policy_unsupported", "sendable": None}
    groups = {}
    for unit in database["units"]:
        app, number = unit["app"], unit["app_version_num"]
        if unit["assignments"]:
            continue
        if any(
                number in (0, version) and low <= unit["id"] <= high and first <= unit["batch"] <= last
                for version, low, high, first, last in windows.get(app, ())):
            record["sendable"][app] += unit["unsent"]
        elif now - created[unit["id"]] > UNSENDABLE_GRACE_S:
            group = groups.setdefault((app, unit["batch"]), {
                "app": app, "batch": unit["batch"], "workunits": 0, "results": 0,
                "oldest_created_at": created[unit["id"]]})
            group["workunits"] += 1
            group["results"] += unit["unsent"]
            group["oldest_created_at"] = min(group["oldest_created_at"], created[unit["id"]])
    if groups:
        record["workunits"] = sum(g["workunits"] for g in groups.values())
        record["results"] = sum(g["results"] for g in groups.values())
        record["oldest_created_at"] = min(g["oldest_created_at"] for g in groups.values())
        record["groups"] = sorted(groups.values(), key=lambda g: (-g["workunits"], g["app"], g["batch"]))[
            :MAX_UNSENDABLE_GROUPS]
    return record


def validate_unsendable(record, now):
    if (not isinstance(record, dict) or set(record) != {
            "status", "reason", "workunits", "results", "oldest_created_at", "groups", "sendable"}
            or record["status"] not in UNSENDABLE_STATUSES
            or not isinstance(record["groups"], list) or len(record["groups"]) > MAX_UNSENDABLE_GROUPS
            or any(not isinstance(group, dict) or group.get("app") not in APP_NAMES or set(group) != {
                "app", "batch", "workunits", "results", "oldest_created_at"} for group in record["groups"])):
        raise ValueError("invalid unsendable work")
    if record["status"] == "unknown":
        if (not isinstance(record["reason"], str) or not NAME.fullmatch(record["reason"])
                or record["sendable"] is not None or record["groups"]):
            raise ValueError("invalid unsendable work")
        return
    if (record["reason"] is not None or not isinstance(record["sendable"], dict)
            or set(record["sendable"]) != set(APP_NAMES)
            or (natural(record["workunits"]) > 0) != bool(record["groups"])
            or (record["oldest_created_at"] is None) != (record["workunits"] == 0)
            or natural(record["results"]) < record["workunits"]
            or sum(natural(group["workunits"]) for group in record["groups"]) > record["workunits"]):
        raise ValueError("invalid unsendable work counts")
    for value in record["sendable"].values():
        natural(value)
    for group in record["groups"]:
        natural(group["batch"])
        natural(group["results"])
    if any(natural(row["oldest_created_at"]) > now for row in (record, *record["groups"])
           if row["oldest_created_at"] is not None):
        raise ValueError("unsendable work from the future")


def server(project, env_file, container=None, container_project="/project/usnmocr", feeder_guard=None,
           cohort_unit=None, cohort_timer=None, handoff_r2_status=None, handoff_r2_timer_unit=None,
           admission_journal=False, root_disk_path=None, wrapper_stops_file=None):
    # PHP validates config in its own namespace; only inventory crosses the container boundary.
    # Each stage's failure is its own fixed code (SERVER_FAILURES), so a failing minute says where.
    with stage("policy_unreadable"):
        before = read_file(project / "plan_class_spec.xml")
    data = inventory(project, container, container_project)
    with stage("policy_unreadable"):
        after = read_file(project / "plan_class_spec.xml")
    if before != after:
        raise SourceFailed("policy_changed")
    plans = {}
    with stage("policy_invalid"):
        for node in xml(before).findall("plan_class"):
            name = node.findtext("name")
            if not name or name in plans:
                raise ValueError("invalid plan classes")
            plans[name] = {child.tag: child.text or "" for child in node}
            if len(plans[name]) != len(node) or any(len(child) for child in node):
                raise ValueError("ambiguous or unsupported policy")
    created = {}
    with stage("inventory_invalid"):
        for row in data["units"]:
            row["hosts"] = list(set(map(int, json.loads(row["hosts"])))) if row["hosts"] else []
            for field in ("id", "batch", "app_version_num", "hr_class", "unsent", "assignments"):
                row[field] = int(row[field])
            created[row["id"]] = int(row.pop("create_time"))  # not exported: the document is near its limit
            for field in ("rsc_memory_bound", "rsc_disk_bound"):
                row[field] = float(row[field])
        for row in data["versions"]:
            row["id"], row["version_num"] = int(row["id"]), int(row["version_num"])
        preferences, apps = data.pop("preferences"), data["apps"]
    with stage("preferences_invalid"):
        data["host_preferences"] = host_preferences(preferences, apps)
    with stage("inventory_invalid"):
        data["last_workunits"] = {r["name"]: int(r["last_workunit"]) for r in data["apps"]}
        data["minimum_versions"] = {r["name"]: int(r["min_version"]) for r in data.pop("apps")}
    with stage("window_invalid"):
        enabled_until = window(env_file)
    data |= {"plans": plans, "enabled_until": enabled_until}
    data["unsendable_work"] = unsendable_work(data, created, int(time.time()))
    # Such a version can be sent to nobody, and fresh() refuses a document that has one.
    data["versions"] = [v for v in data["versions"] if not v["plan_class"] or v["plan_class"] in plans]
    if feeder_guard:
        data["feeder_allocation"] = feeder_allocation(feeder_guard, project, container, container_project)
    if admission_journal:
        data["general_admission"] = general_admission(project, plans)
    if cohort_unit:
        data["cohort"] = cohort(cohort_unit, cohort_timer or cohort_unit.rsplit(".", 1)[0] + ".timer")
    if handoff_r2_status:
        data["handoff_r2_copy"] = handoff_r2_copy(handoff_r2_status, handoff_r2_timer_unit)
    if root_disk_path:
        data["root_disk"] = root_disk(root_disk_path)
    if wrapper_stops_file:
        data["wrapper_stops"] = wrapper_stops(wrapper_stops_file)
    return data


COHORT_REPORT_FIELDS = ("status", "admitted_unique", "limit", "fresh_pairs_in_scan",
                        "currently_eligible_unsent_replicas", "native_gpu_inflight", "per_host_buffer_limit")
COHORT_BACKLOG_WINDOW_S = 30 * 60
SYSTEMD_FINISHED = ("39f53479d3a045ac8e11786248231fbf", "7ad2d189f7e94e70a38c781354912448")


def cohort(unit, timer):
    """The native Qwen cohort controller (#1441): its last runs and its last report.

    The oneshot unit runs every minute and prints one JSON report a run (indented, so one
    journal line per output line, grouped here by invocation); a run that found the step
    lock busy exits 75 and prints none. Read-only: the journal, systemctl show and nothing
    else. Errors go in the record, so the server source still reports."""
    try:
        if not all(re.fullmatch(r"[a-zA-Z0-9@_.-]+\.(service|timer)", name) for name in (unit, timer)):
            raise ValueError("invalid unit")
        raw = run(["journalctl", "--no-pager", "--quiet", "--all", "-u", unit, "-o", "json",
                   "--since=-45min", "-n", "20000"])
        # outcomes: invocation -> (time, failed), from systemd's own terminal messages for the unit.
        runs, outcomes = {}, {}
        for line in raw.splitlines():
            entry = json.loads(line)
            if not isinstance(entry, dict):
                continue
            at = int(entry["__REALTIME_TIMESTAMP"]) // 1000000
            invocation = entry.get("_SYSTEMD_INVOCATION_ID") or entry.get("INVOCATION_ID")
            message_id = entry.get("MESSAGE_ID")
            field = SYSTEMD_FAILURE_FIELDS.get(message_id) if isinstance(message_id, str) else None
            if (field or message_id in SYSTEMD_FINISHED) and entry.get("UNIT") == unit:
                key = invocation or "at-%d" % at
                failed = bool(field) or outcomes.get(key, (0, False))[1]
                outcomes[key] = (max(at, outcomes.get(key, (0, False))[0]), failed)
                continue
            message = entry.get("MESSAGE")
            if (not invocation or not isinstance(message, str) or entry.get("_TRANSPORT") != "stdout"
                    or entry.get("SYSLOG_IDENTIFIER") in ("systemd", "podman")):
                continue
            runs.setdefault(invocation, []).append((at, message))
        report, report_at, admissible = None, None, None
        now = time.time()
        for lines in runs.values():
            text = [message for _, message in lines]
            if "{" not in text:
                continue
            try:
                document = json.loads("\n".join(text[text.index("{"):]))
            except ValueError:
                continue
            if not isinstance(document, dict):
                continue
            # A report without the admitted count and budget (a reconciled publication)
            # is not a full report; the next run's is.
            if (type(document.get("admitted_unique")) is int and type(document.get("limit")) is int
                    and (report_at is None or lines[-1][0] >= report_at)):
                report, report_at = document, lines[-1][0]
            # Each run scans one page of the audited candidates (the page moves on), so the
            # backlog is the most admissible fresh units any run saw in the last half hour:
            # fresh pairs less those passed over as out of cohort.
            fresh_pairs = document.get("fresh_pairs_in_scan")
            if type(fresh_pairs) is int and now - lines[-1][0] <= COHORT_BACKLOG_WINDOW_S:
                skipped = document.get("out_of_cohort_skipped") or []
                count = max(0, fresh_pairs - (len(skipped) if isinstance(skipped, list) else fresh_pairs))
                admissible = max(admissible or 0, count)
        if report is not None:
            report = {key: report.get(key) for key in COHORT_REPORT_FIELDS} | {"admissible_backlog": admissible}
        status = dict(item.split("=", 1) for item in run([
            "systemctl", "show", unit, "-p", "LoadState", "-p", "SubState", "-p", "Result",
        ]).decode().splitlines() if "=" in item)
        timer_state = dict(item.split("=", 1) for item in run(
            ["systemctl", "show", timer, "-p", "ActiveState"]).decode().splitlines() if "=" in item)
        if status.get("LoadState") != "loaded":
            raise ValueError("cohort controller not loaded")
        running = status.get("SubState") in ("start", "running")
        # Distinct finished runs, oldest first: the failures since the last success are the streak.
        finished = sorted(outcomes.values())
        streak = []
        for at, failed in reversed(finished):
            if not failed:
                break
            streak.append(at)
        record = {"result": "running" if running else "ok" if status.get("Result") == "success" else "failed",
                  "timer_active": timer_state.get("ActiveState") == "active",
                  "last_completed_at": max((at for at, failed in finished if not failed), default=None),
                  "last_failure_at": max((at for at, failed in finished if failed), default=0),
                  "failure_streak": len(streak), "failing_since": min(streak, default=None),
                  "report": report, "report_at": report_at}
        validate_cohort(record, int(time.time()))
        return record
    except Exception:
        return {"error": "cohort_unavailable"}


def client_resource_usage(node, default_cpu):
    """Read one complete client resource record, never merge WU and version fields."""
    try:
        coprocs = node.findall("coproc")
        if len(node.findall("avg_ncpus")) > 1 or len(coprocs) > 1:
            raise ValueError("ambiguous resource record")
        cpu = float(node.findtext("avg_ncpus", str(default_cpu)))
        gpu, count = None, 0
        if coprocs:
            coproc = coprocs[0]
            if len(coproc.findall("type")) != 1 or len(coproc.findall("count")) != 1:
                raise ValueError("incomplete GPU resource record")
            gpu = coproc.findtext("type", "").strip()
            count = float(coproc.findtext("count"))
            if not gpu or not math.isfinite(count) or count <= 0:
                raise ValueError("invalid GPU demand")
        if not math.isfinite(cpu) or cpu < 0 or not gpu and cpu == 0:
            raise ValueError("invalid CPU demand")
        return {"cpus": cpu, "gpu": gpu, "gpu_count": count}
    except (ValueError, TypeError):
        raise SupplyUnknown("task_resource_usage_unavailable") from None


def config_fingerprint(data_dir):
    """Every app_config.xml under projects/, as (project, mtime_ns, size); None when
    the directory can't be listed or a config can't be read. Explicit listing, so
    permission errors aren't hidden (Path.glob hides them)."""
    root = Path(data_dir) / "projects"
    try:
        entries = sorted(root.iterdir())
    except FileNotFoundError:
        return [] if not root.exists() else None
    except OSError:
        return None
    found = []
    for project in entries:
        try:
            if not project.is_dir():
                continue
            info = (project / "app_config.xml").stat()
        except FileNotFoundError:
            continue
        except OSError:
            return None
        found.append([project.name, info.st_mtime_ns, info.st_size])
    return found


def session_record(session):
    try:
        record = json.loads(read_file(session, 65536))
    except (OSError, ValueError):
        return {}
    return record if isinstance(record, dict) else {}


def reservations_proven(session, client_start, fingerprint, messages):
    """Whether started tasks still hold their current records, kept per client session.

    A started task keeps the reservation it started with; the client gives a new usage
    only to unstarted tasks, at startup and when it rereads its config files. So within
    one client session (client_start_time), started tasks match their records while the
    client has not reread a config since startup. The source reads the client's message
    log every poll from a saved cursor: a session is trusted when first seen only if the
    log still starts at its first message, every app_config.xml predates the start, and
    no "Re-reading" line appears; afterwards any reread, any gap in the log (messages
    rotated out between polls) or any change to the configs (edit, new file, deletion)
    ends the trust until the client restarts. Without a record, nothing is trusted."""
    try:
        start = float(client_start)
    except (TypeError, ValueError):
        return False
    if session is None or not math.isfinite(start) or start <= 0:
        return False
    record = session_record(session)
    same = record.get("client_start") == start
    cursor = record.get("cursor", 0) if same else 0
    seqnos, reread = [], False
    if messages is not None:
        for message in messages.findall(".//msg"):
            try:
                seqnos.append(int(message.findtext("seqno", "")))
            except ValueError:
                messages = None
                break
            reread |= "Re-reading" in message.findtext("body", "")
    held = record.get("proven")
    if messages is None or type(cursor) is not int:
        proven, last = False, cursor if type(cursor) is int else 0
    else:
        contiguous = not seqnos or min(seqnos) == cursor + 1
        proven = (fingerprint is not None and contiguous and not reread
                  and (held is True and record.get("fingerprint") == fingerprint if same
                       else all(mtime / 1e9 < start for _, mtime, _ in fingerprint)))
        last = max(seqnos, default=cursor)
    atomic_json(session, {"client_start": start, "cursor": last, "fingerprint": fingerprint,
                          "proven": proven})
    return proven


# The feed-source unit's start limit (TimeoutStartSec=75 in usnm-boinc-feed-source@.service) less
# the time publication needs: both client attempts share this budget, and a retry that would leave
# less than CLIENT_RETRY_MIN_S of it is skipped.
CLIENT_BUDGET_S = 60
CLIENT_RETRY_MIN_S = 30


def client(data_dir, port, session=None):
    from client_account import MASTER, RPC, flag

    password = read_file(data_dir / "gui_rpc_auth.cfg", 1024).decode().strip()
    rpc = RPC(port, password)
    try:
        state = rpc.call("get_state")
        status = rpc.call("get_cc_status")
        prefs = rpc.call("get_global_prefs_working")
        disk = rpc.call("get_disk_usage")
        client_start = state.findtext(".//time_stats/client_start_time")
        messages = None
        if session is not None:
            record = session_record(session)
            try:
                same = record.get("client_start") == float(client_start)
            except (TypeError, ValueError):
                same = False
            cursor = record.get("cursor", 0) if same else 0
            if type(cursor) is int and cursor >= 0:
                messages = rpc.call("get_messages", {"seqno": str(cursor)})
    finally:
        rpc.close()
    proven = reservations_proven(session, client_start, config_fingerprint(data_dir), messages)
    projects = [p for p in state.findall(".//project")
                if p.findtext("master_url", "").rstrip("/") == MASTER.rstrip("/")]
    if len(projects) != 1:
        raise ValueError("project not attached uniquely")
    project = projects[0]
    host_id = int(project.findtext("hostid", "0"))
    if host_id <= 0:
        raise ValueError("client is not attached")
    reasons = {tag: int(status.findtext(".//" + tag, "-1")) for tag in ("task_suspend_reason", "gpu_suspend_reason")}
    if any(reason < 0 for reason in reasons.values()):
        raise ValueError("client status unavailable")
    # A client that is suspended, or set to fetch no more work, has no idle slot for
    # the feed to fill: zero capacity, not unknown. GPU suspension alone zeroes the GPUs.
    paused = (flag(project, "suspended_via_gui") or flag(project, "dont_request_more_work")
              or reasons["task_suspend_reason"] != 0)
    gpu_paused = paused or reasons["gpu_suspend_reason"] != 0
    ncpus = int(state.findtext(".//host_info/p_ncpus", "0"))
    percent = float(prefs.findtext(".//max_ncpus_pct", "100")) or 100
    cpus = max(1, math.floor(ncpus * min(percent, 100) / 100)) if ncpus else 0
    # get_state groups app/version/workunit/result siblings after each project.
    # Names are only unique within a project, not across the whole client.
    scoped, current = [], None
    for node in state.find(".//client_state"):
        if node.tag == "project":
            current = node.findtext("master_url", "").rstrip("/")
        elif node.tag in ("app_version", "workunit", "result"):
            scoped.append((current, node))
    versions = []
    for owner, v in scoped:
        if v.tag != "app_version":
            continue
        app = v.findtext("app_name")
        versions.append({"project": owner, "app": app, "version_num": int(v.findtext("version_num")),
                         "plan_class": v.findtext("plan_class", ""),
                         "platform": v.findtext("platform", state.findtext(".//platform_name")),
                         **client_resource_usage(v, 1)})
    # Count queued/download-pending work as occupied: it already feeds this device.
    used_cpu, used_memory, used_gpu = 0, 0, {}
    # The first task whose reservation can't be counted (#1698). The host is busy with it, so
    # the source still publishes what it proves (host, devices, versions) with no idle capacity
    # and `capacity_unproven`, and the evaluator leaves the host out of the shortage checks.
    unproven = None
    units = {(owner, w.findtext("name")): w for owner, w in scoped if w.tag == "workunit"}
    for owner, result in ([] if paused else scoped):
        if result.tag != "result":
            continue
        # Stock RESULT_COMPUTE_ERROR=3, FILES_UPLOADING=4: neither occupies execution.
        if int(result.findtext("state", "0")) >= 3 or flag(result, "ready_to_report"):
            continue
        if flag(result, "suspended_via_gui"):
            raise ValueError("suspended queued task")
        active = result.findall("active_task")
        if active and (len(active) != 1 or active[0].findtext("active_task_state") != "0") and not (
                len(active) == 1 and proven and owner == MASTER.rstrip("/")):
            # Running jobs retain old reservations after app_config/scheduler
            # updates; get_state exposes only a rounded display string for them.
            # They count at their records only in a trusted session, and only for
            # this project, whose scheduler-side changes the profile checks cover.
            unproven = unproven or "active_task_resource_usage_unavailable"
            continue
        if flag(result, "coproc_missing"):
            unproven = unproven or "task_resource_usage_unavailable"
            continue
        unit = units.get((owner, result.findtext("wu_name")))
        app = unit.findtext("app_name") if unit is not None else None
        match = [v for v in versions if v["project"] == owner and v["app"] == app
                 and v["version_num"] == int(result.findtext("version_num", "0"))
                 and v["plan_class"] == result.findtext("plan_class", "")
                 and v["platform"] == result.findtext("platform", state.findtext(".//platform_name"))]
        if len(match) != 1:
            # Unknown or other-project work must not inflate idle capacity.
            raise ValueError("unaccounted client task")
        usage = match[0]
        if unit is not None and (unit.find("avg_ncpus") is not None or unit.find("coproc") is not None):
            try:
                usage = client_resource_usage(unit, 0)
            except SupplyUnknown as error:
                unproven = unproven or str(error)
                continue
        memory_bound = unit.findtext("rsc_memory_bound") if unit is not None else None
        if memory_bound is None or not math.isfinite(float(memory_bound)) or float(memory_bound) < 0:
            raise ValueError("occupied task memory unavailable")
        used_memory += float(memory_bound)
        used_cpu += usage["cpus"]
        if usage["gpu"]:
            used_gpu[usage["gpu"]] = used_gpu.get(usage["gpu"], 0) + usage["gpu_count"]
    gpus, gpu_devices, gpu_memory, capabilities = {}, {}, {}, {}
    for node in state.findall(".//coprocs/*"):
        vendor = {"coproc_cuda": "NVIDIA", "coproc_ati": "ATI",
                  "coproc_intel_gpu": "intel_gpu", "coproc_apple_gpu": "apple_gpu"}.get(node.tag)
        if vendor:
            gpu_devices[vendor] = float(node.findtext("count", "0"))
            gpus[vendor] = max(0, gpu_devices[vendor] - used_gpu.get(vendor, 0))
            gpu_memory[vendor] = max([float(n.text or 0) for tag in
                ("available_ram", "totalGlobalMem", "global_mem_size")
                for n in node.findall(".//" + tag)] or [0])
            properties = node.findall("coproc_opencl")
            prop = properties[0] if len(properties) == 1 else None
            opencl = re.search(r"OpenCL\s+(\d+)\.(\d+)",
                               prop.findtext("opencl_device_version", "") if prop is not None else "")
            flags = node.findall("have_opencl")
            support = flags[0].text if len(flags) == 1 else None
            try:
                opencl_memory = float(prop.findtext("global_mem_size")) if prop is not None else None
            except (TypeError, ValueError):
                opencl_memory = None
            capabilities[vendor] = {
                "min_cuda_version": int(node.findtext(".//cudaVersion", "0")),
                "min_nvidia_compcap": int(node.findtext(".//major", "0")) * 100 + int(node.findtext(".//minor", "0")),
                "min_opencl_version": int(opencl[1]) * 100 + int(opencl[2]) if opencl else 0,
                "have_opencl": support == "1" if support in ("0", "1") else None,
                "opencl_memory_bytes": opencl_memory if opencl_memory is not None and math.isfinite(opencl_memory)
                and opencl_memory > 0 else None,
            }
    if any(device not in gpu_devices or gpu_devices[device] <= 0 for device in used_gpu):
        unproven = unproven or "task_resource_usage_unavailable"
    if gpu_paused:
        gpus = {vendor: 0 for vendor in gpus}
    blocked = {node.text for tag in ("no_rsc_pref", "no_rsc_apps", "no_rsc_ams", "no_rsc_config")
               for node in project.findall(tag)}
    for vendor, tag in (("NVIDIA", "no_cuda"), ("ATI", "no_ati"), ("intel_gpu", "no_intel_gpu"),
                        ("apple_gpu", "no_apple_gpu")):
        if vendor in blocked or flag(project, tag) or flag(project, tag + "_pref"):
            gpus[vendor] = 0
    memory = float(state.findtext(".//host_info/m_nbytes", "0"))
    fraction = min(float(prefs.findtext(".//ram_max_used_busy_pct", "50")),
                   float(prefs.findtext(".//ram_max_used_idle_pct", "90"))) / 100
    allowance = disk.findtext(".//d_allowed")
    free = disk.findtext(".//d_free")
    if allowance is None or free is None or not cpus or not versions:
        raise ValueError("client capacities or application versions unavailable")
    used = float(disk.findtext(".//d_boinc", "0")) + sum(
        float(node.findtext("disk_usage", "0")) for node in disk.findall(".//project"))
    from acceptance_client import container_runtime
    monitored = [{k: value for k, value in v.items() if k != "project"} for v in versions
                 if v["project"] == MASTER.rstrip("/") and v["app"] in APP_NAMES]
    available = 0 if paused else max(0, cpus - used_cpu)
    document = {"host_id": host_id, "versions": monitored, "paused": paused,
                "idle_cpu": 0 if "CPU" in blocked or flag(project, "no_cpu_pref") or flag(project, "no_cpu")
                else available,
                "available_cpu": available,
                "cpus": cpus, "idle_gpu": gpus, "gpu_memory": gpu_memory, "gpu_capabilities": capabilities,
                "gpu_devices": gpu_devices, "used_gpu": used_gpu,
                "client_version": sum(int(state.findtext(".//" + tag, "0")) * factor for tag, factor in (
                    ("core_client_major_version", 10000), ("core_client_minor_version", 100),
                    ("core_client_release", 1))),
                "docker": container_runtime(read_command=run)
                if any(v["plan_class"].startswith("docker") for v in monitored) else False,
                "memory_bytes": 0 if paused else max(0, memory * fraction - used_memory),
                "disk_bytes": 0 if paused else max(0, min(float(free), float(allowance) - used))}
    if unproven:
        # No idle capacity is claimed, so an evaluator from before #1698 reads a full host, not a
        # healthy one with spare slots, and a newer one excludes it (feed_collect.collect).
        document.update(idle_cpu=0, available_cpu=0, memory_bytes=0, disk_bytes=0,
                        idle_gpu={vendor: 0 for vendor in gpus}, capacity_unproven=True, unproven=unproven)
        del document["used_gpu"]
    return document


def controller(unit, maintenance=(), fresh_s=900):
    """The controller's last tick and last failure, from its unit's journal and systemd.

    `unit` is one plan's unit (usnm-boinc-priority-controller@main.service for the live plan,
    #1690): every plan ticks in a unit of its own, so a draining or native plan's failed ticks
    never count towards the live plan's failed_in_a_row.

    `fresh_s` is how old a tick may be and still count (tick_window: a plan on a slow timer, #1690).
    A finished tick is a good run however long it took: a slow one is tick_trend's, and plans queue
    behind each other for the tick lock for up to 30 minutes.

    `maintenance` are units that pause the controller to do its upkeep, such as the daily
    held-page archive (#835): their failures count as the controller's, and while one runs (for up
    to MAINTENANCE_PAUSE_MAX_S), or for 15 minutes after it ends, a tick that is overdue because of
    the pause isn't unknown."""
    units = (unit, *maintenance)
    if not all(re.fullmatch(r"[a-zA-Z0-9@_.-]+\.service", u) for u in units) or len(set(units)) != len(units):
        raise ValueError("invalid unit")
    # --all: without it, journalctl's JSON output nulls any field over 4096 bytes, and a
    # successful tick's line (its timings) is longer, so only failures were ever seen.
    raw = run(["journalctl", "--no-pager", "--quiet", "--all", *(a for u in units for a in ("-u", u)),
               "-o", "json", "--since=-2h", "-n", "2000"])
    # The controller's own failures and its maintenance units' are kept apart: one failed tick
    # waits for a second (feed_status), a maintenance failure doesn't.
    latest, controller_failure, maintenance_failure = None, 0, 0
    # The controller's finished runs, each one's lines grouped by invocation: key -> [time, failed].
    # A run's JSON line and systemd's failure lines for it are one run. Each JSON line ends a
    # run; a systemd line without an invocation id joins the run that ended under a minute before.
    runs = {}
    # The error each run failed with, by the same key (a run's last failure line).
    errors = {}
    # The controller's own signals (#1698): the largest share of each lifetime cap it warned
    # about in the window, each plan's latest tick, when a live plan last published, and the
    # tick durations of the last hour.
    caps, plans, published_at, first_live, recent = {}, {}, None, None, []
    # Each cap's warnings in the window, (time, count), for its rate of growth (CAP_RATE_MIN_SPAN_S).
    cap_points = {}
    reported = False
    dead_letters = None  # the newest tick's dead_letters_last_day (#1698)
    # The newest run that skipped on purpose (controller-tick.sh's boinc_batch_skipped: a held-page
    # archive runs): nothing ran, so it is neither a failure nor a success. feed_status.no_success
    # doesn't count a plan skipped since its newest failure as having had no success.
    skipped_at = None

    def record(at, failed, invocation, joins=False, error=None):
        key = invocation
        if not key and not joins:
            key = "at-%d" % at
            while key in runs:
                key += "+"
        elif not key:
            near = [k for k, (t, _) in runs.items() if 0 <= at - t <= TICK_FAILURE_SAME_S]
            key = max(near, key=lambda k: runs[k][0]) if near else "at-%d" % at
        elif key not in runs:
            # A run seen first without its id (an anonymous line under a minute before) is this one.
            near = [k for k, (t, _) in runs.items() if k.startswith("at-") and 0 <= at - t <= TICK_FAILURE_SAME_S]
            if near:
                moved = max(near, key=lambda k: runs[k][0])
                runs[key] = runs.pop(moved)
                if moved in errors:
                    errors[key] = errors.pop(moved)
        t, was = runs.get(key, (at, False))
        runs[key] = [max(t, at), was or failed]
        if error is not None:
            errors[key] = error

    for line in raw.splitlines():
        entry = json.loads(line)
        if not isinstance(entry, dict):
            continue
        message_id = entry.get("MESSAGE_ID")
        field = SYSTEMD_FAILURE_FIELDS.get(message_id) if isinstance(message_id, str) else None
        if field and entry.get("UNIT") in units:
            outcome = entry.get(field)
            if not isinstance(outcome, str) or not outcome or outcome in ("success", "done"):
                raise ValueError("invalid native controller failure evidence")
            at = int(entry["__REALTIME_TIMESTAMP"]) // 1000000
            if entry["UNIT"] == unit:
                controller_failure = max(controller_failure, at)
                record(at, True, entry.get("INVOCATION_ID") or entry.get("_SYSTEMD_INVOCATION_ID"), joins=True)
            else:
                maintenance_failure = max(maintenance_failure, at)
            continue
        try:
            event = json.loads(entry.get("MESSAGE", ""))
        except (ValueError, TypeError):
            continue
        if (isinstance(event, dict) and event.get("event") == "boinc_batch_skipped"
                and entry.get("_SYSTEMD_UNIT", unit) == unit):
            at = int(entry["__REALTIME_TIMESTAMP"]) // 1000000
            skipped_at = at if skipped_at is None else max(skipped_at, at)
            continue
        if not isinstance(event, dict) or event.get("event") not in (
                *TICK_EVENTS, "boinc_batch_failure", "boinc_batch_cap_warning"):
            continue
        # Only the controller's own ticks: a maintenance unit's lines are read for its failures.
        if maintenance and entry.get("_SYSTEMD_UNIT", unit) != unit:
            continue
        finished = int(entry["__REALTIME_TIMESTAMP"]) // 1000000
        if event["event"] == "boinc_batch_cap_warning":
            cap, count, limit = event.get("cap"), event.get("count"), event.get("limit")
            if (isinstance(cap, str) and NAME.fullmatch(cap) and type(count) is int and type(limit) is int
                    and count >= 0 and limit > 0 and (cap in caps or len(caps) < MAX_CAPS)):
                worst = caps.get(cap)
                if worst is None or count * worst["limit"] > worst["count"] * limit:
                    caps[cap] = {"count": count, "limit": limit}
                cap_points.setdefault(cap, []).append((finished, count))
            continue
        ok = event["event"] in TICK_EVENTS
        if ok:  # a tick that doesn't report it makes it unknown, rather than leave an older tick's
            letters = event.get("dead_letters_last_day")
            dead_letters = letters if type(letters) is int and letters >= 0 else None
        invocation = entry.get("_SYSTEMD_INVOCATION_ID") or entry.get("INVOCATION_ID")
        if not ok:
            controller_failure = max(controller_failure, finished)
            record(finished, True, invocation, error=event.get("error"))
        elif isinstance(event.get("plan"), str) and "ownership_conflicts" in event:
            reported = True
            draining = event.get("draining") is True
            pending = sum(value for value in (event.get("observed_pending"), event.get("collection_backlog"))
                          if type(value) is int and value >= 0)
            conflicts = event["ownership_conflicts"]
            plans[event["plan"][:64]] = {"draining": draining, "pending": pending,
                                         "conflicts": conflicts if type(conflicts) is int and conflicts >= 0 else 0}
            if not draining:
                first_live = finished if first_live is None else min(first_live, finished)
                published = event.get("newly_published")
                if type(published) is int and published > 0:
                    published_at = finished
        timings = event.get("timings")
        if not isinstance(timings, dict):
            continue
        try:
            seconds = float(timings["tick_seconds"])
        except (KeyError, TypeError, ValueError):
            continue
        if not math.isfinite(seconds) or seconds < 0:
            continue
        # A tick that finished slow is not a failure (the alert fires on failed ticks in a row, or
        # none succeeding for 30 minutes): its duration is in `recent`, which tick_trend judges.
        if ok:  # a failure's line was recorded above
            record(finished, False, invocation)
        # Every tick's duration, failed ones too: a failure that runs long is part of the trend.
        if time.time() - finished <= TICK_TREND_WINDOW_S:
            recent.append(seconds)
        latest = {"ok": ok, "seconds": seconds, "finished_at": finished}
    # Failed or slow runs since the last good one, newest first: feed_status fires on two. The
    # newest error among them names the reason, and the runs that failed with that same error
    # (numbers masked), newest first until another error, are same_error_in_a_row: three is a
    # sticky failure (#1698). A slow run or one killed without a line has no error and is skipped.
    streak, reason, step, repeats, first, counting = 0, None, None, 0, None, True
    for key in sorted(runs, key=lambda k: runs[k][0], reverse=True):
        if not runs[key][1]:
            break
        streak += 1
        error = same_error(errors.get(key))
        if error is None or not counting:
            continue
        if first is None:
            first, reason, step = error, failure_reason(errors[key]), failure_step(errors[key])
        counting = error == first
        repeats += counting
    # Failed or slow runs in the last hour, good runs between them or not: failures that alternate
    # with good ticks never make a streak (#1698).
    failed_last_hour = sum(failed and time.time() - at <= TICK_TREND_WINDOW_S for at, failed in runs.values())
    # The newest error in that hour, good runs between or not: the reason the hourly count fires
    # with, so a success between failures doesn't change the alert's name.
    hour = [key for key in errors if runs[key][1] and time.time() - runs[key][0] <= TICK_TREND_WINDOW_S]
    newest = errors[max(hour, key=lambda k: runs[k][0])] if hour else None
    last_hour_reason, last_hour_step = failure_reason(newest) if hour else None, failure_step(newest)
    # The newest run that did not fail: feed_status fires on no success for NO_SUCCESS_S while the
    # newest runs failed. None when no run in the window succeeded.
    ok_runs = [at for at, failed in runs.values() if not failed]
    # Each cap's growth over the window in journals an hour, from its first warning to its last, when
    # they are CAP_RATE_MIN_SPAN_S apart (a net rate: a held-page archive lowers it). Warnings come only
    # past the controller's 80%, so a cap with one has no rate until a second.
    # In a field of their own: an evaluator from before it reads the caps as they were.
    cap_rates, cap_latest = {}, {}
    for cap, points in cap_points.items():
        points.sort()
        span = points[-1][0] - points[0][0]
        if span >= CAP_RATE_MIN_SPAN_S and cap in caps:
            cap_rates[cap] = round((points[-1][1] - points[0][1]) * 3600 / span, 1)
            cap_latest[cap] = points[-1][1]  # the rate ends here, which the peak in `caps` may not
    live = [plan for plan in plans.values() if not plan["draining"]]
    failures = {"last_failure_at": max(controller_failure, maintenance_failure),
                "controller_failure_at": controller_failure, "maintenance_failure_at": maintenance_failure,
                "failed_in_a_row": streak, "failed_last_hour": failed_last_hour,
                "last_hour_reason": last_hour_reason, "step": step, "last_hour_step": last_hour_step,
                "last_ok_at": max(ok_runs, default=None), "skipped_at": skipped_at,
                "reason": reason, "same_error_in_a_row": repeats,
                "caps": caps, "cap_rates": cap_rates, "cap_latest": cap_latest,
                # None: no tick line in the window reports it (a scheduler from before #1685).
                "ownership_conflicts": max((p["conflicts"] for p in live), default=0) if reported else None,
                "dead_letters_last_day": dead_letters,
                "progress": {"published_at": published_at, "first_tick_at": first_live,
                             "pending": max((p["pending"] for p in live), default=0) if reported else None},
                "tick_p90_s": round(percentile(recent, 0.9), 3) if recent else None,
                "tick_p50_s": round(percentile(recent, 0.5), 3) if recent else None,
                "tick_n": len(recent)}
    status = dict(line.split("=", 1) for line in run([
        "systemctl", "show", unit, "-p", "LoadState", "-p", "SubState", "-p", "Result",
        "-p", "ExecMainStartTimestampMonotonic", "-p", "ExecMainExitTimestampMonotonic",
    ]).decode().splitlines() if "=" in line)
    if status.get("LoadState") != "loaded":
        raise ValueError("controller not loaded")
    start = int(status.get("ExecMainStartTimestampMonotonic", "0")) / 1e6
    end = int(status.get("ExecMainExitTimestampMonotonic", "0")) / 1e6
    # This is the existing oneshot OCR controller, NOT a long-running Temporal worker.
    running = status.get("SubState") in ("start", "running") and start > end
    if running:
        return {"ok": None, "seconds": max(0, time.clock_gettime(time.CLOCK_MONOTONIC) - start),
                "finished_at": int(time.time())} | failures
    # A failed unit counts only from fresh runs: a controller that failed and stopped would see its
    # failures leave the journal window and its count fall, so stale history is unknown, not healthy.
    last_run = max((t for t, _ in runs.values()), default=None)
    failed = status.get("Result") != "success"
    # A failed newest run stays evidence through the evaluator's recovery wait (feed_status.
    # failed_and_waited: NO_SUCCESS_S from the failure) and a quarter of an hour past it, so a
    # failure nothing follows fires controller_tick rather than going unknown at fresh_s.
    if failed and last_run is not None and time.time() - last_run <= max(fresh_s, FAILURE_EVIDENCE_S):
        return {"ok": False, "seconds": max(0, end - start), "finished_at": int(time.time())} | failures
    if failed or latest is None or time.time() - latest["finished_at"] > fresh_s:
        paused = paused_by(maintenance, unit)
        if paused:
            # Paused on purpose: nothing ran, so nothing ran long or failed.
            return {"ok": None, "seconds": 0, "finished_at": int(time.time()), **failures,
                    "paused_by": paused}
        raise NoRecentTick()
    return latest | failures


FAILURE_EVIDENCE_S = NO_SUCCESS_S + 900
# A file here pauses the controller checks on purpose (a deploy, a hand-run upkeep). /run is cleared
# on reboot, so a forgotten marker cannot pause them for good; it counts for MAINTENANCE_MARKER_S.
MAINTENANCE_MARKER = Path("/run/usnm-controller-maintenance")
MAINTENANCE_MARKER_S = 4 * 3600
# How long one unfinished pause by a maintenance or archive unit counts (#1698): a unit that hangs must
# not silence the checks for as long as it runs. The archive units' own limit (TimeoutStartSec) is the
# same four hours; a unit started by hand has none.
MAINTENANCE_PAUSE_MAX_S = 4 * 3600
CONTROLLER_TIMER_GLOB = "usnm-boinc-priority-controller@*.timer"
PAUSED_TIMERS = "controller_timers_stopped"
PAUSED_MARKER = "maintenance_marker"


def _unit_status(unit):
    return dict(line.split("=", 1) for line in run([
        "systemctl", "show", unit, "-p", "LoadState", "-p", "SubState",
        "-p", "ExecMainStartTimestampMonotonic", "-p", "ExecMainExitTimestampMonotonic",
        "-p", "Result", "-p", "InvocationID",
    ]).decode().splitlines() if "=" in line)


def _pausing(unit):
    """Whether the unit's latest run pauses the controller, by the pauses it recorded or, without a
    valid record, by the whole run (_unit_runs): "paused" when it does now or did under 15 minutes
    ago, "overlong" when it has for more than MAINTENANCE_PAUSE_MAX_S without an end, else None."""
    runs, _ = _unit_runs(unit)
    now = int(time.time())
    if any(end is None and now - start > MAINTENANCE_PAUSE_MAX_S for start, end, *_ in runs):
        return "overlong"
    return "paused" if any(end is None or 0 <= now - end <= 900 for _, end, *_ in runs) else None


def _controller_timers_stopped(unit):
    """True when the controller's tick timers are loaded and every one is inactive: stopped on
    purpose, as a deploy does. Unreadable systemd is not a pause."""
    timers = set()
    if unit:
        timers.add(unit.removesuffix(".service") + ".timer")
    for line in run(["systemctl", "list-units", "--all", "--plain", "--no-legend", "--full", "--no-pager",
                     CONTROLLER_TIMER_GLOB]).decode().splitlines():
        fields = line.split()
        if fields and re.fullmatch(r"usnm-boinc-priority-controller@[A-Za-z0-9_.-]+\.timer", fields[0]):
            timers.add(fields[0])
    states = []
    for timer in sorted(timers):
        status = dict(line.split("=", 1) for line in run(
            ["systemctl", "show", timer, "-p", "LoadState", "-p", "ActiveState"]).decode().splitlines()
            if "=" in line)
        if status.get("LoadState") == "loaded":
            states.append(status.get("ActiveState"))
    return bool(states) and all(state == "inactive" for state in states)


def timer_active(unit):
    """Whether the tick unit's own timer is active (#2118): True or False, or None when the timer is
    not loaded or systemd gives no state for it."""
    status = dict(line.split("=", 1) for line in run(
        ["systemctl", "show", unit.removesuffix(".service") + ".timer", "-p", "LoadState", "-p",
         "ActiveState"]).decode().splitlines() if "=" in line)
    if status.get("LoadState") != "loaded" or not status.get("ActiveState"):
        return None
    return status["ActiveState"] == "active"


def archive_timers():
    """The enabled held-page archive timers (#2052): how many there are, how many are not active, and
    since when the one stopped longest has been, in Unix seconds (None when all are active). A timer
    that has not been active since boot counts from boot. Counts and a time only: no unit name
    leaves the host."""
    names = sorted(link.name for link in TIMER_WANTS.iterdir() if ARCHIVE_TIMER.fullmatch(link.name))
    if len(names) > MAX_ARCHIVE_TIMERS:
        raise ValueError("too many archive timers")
    stopped = []
    for name in names:
        status = dict(line.split("=", 1) for line in run(
            ["systemctl", "show", name, "-p", "ActiveState", "-p", "InactiveEnterTimestampMonotonic"]
        ).decode().splitlines() if "=" in line)
        if not status.get("ActiveState"):
            raise ValueError("no timer state")
        if status["ActiveState"] != "active":
            left = int(status.get("InactiveEnterTimestampMonotonic") or 0) / 1e6
            stopped.append(int(time.time() - max(0, time.clock_gettime(time.CLOCK_MONOTONIC) - left)))
    return {"enabled": len(names), "stopped": len(stopped), "stopped_since": min(stopped, default=None)}


def validate_archive_timers(record, now):
    if not isinstance(record, dict) or set(record) != {"enabled", "stopped", "stopped_since"}:
        raise ValueError("invalid archive timers")
    if not natural(record["stopped"]) <= natural(record["enabled"]) <= MAX_ARCHIVE_TIMERS:
        raise ValueError("invalid archive timer count")
    if (record["stopped"] == 0) != (record["stopped_since"] is None):
        raise ValueError("invalid archive timer stop")
    if record["stopped_since"] is not None and natural(record["stopped_since"]) > now:
        raise ValueError("future archive timer stop")


def paused_by(maintenance, unit=None):
    """What pauses the controller on purpose, else None: the first maintenance unit that is running,
    or ended under 15 minutes ago (for a run that recorded its pauses, one of those: _unit_runs); a
    per-plan held-archive unit (usnm-boinc-held-archive@<plan>) in the same state; a maintenance
    marker file (MAINTENANCE_MARKER); or every controller tick timer stopped (a deploy).

    A unit that has paused the controller for over MAINTENANCE_PAUSE_MAX_S no longer counts, and
    while one is in that state stopped timers don't either: such a unit is what stopped them."""
    overlong = False
    for name in maintenance:
        pausing = _pausing(name)
        if pausing == "paused":
            return name
        overlong |= pausing == "overlong"
    try:
        listed = run(["systemctl", "list-units", "--all", "--plain", "--no-legend", "--full", "--no-pager",
                      *ARCHIVE_UNIT_GLOBS]).decode().splitlines()
        for line in listed:
            fields = line.split()
            if fields and ARCHIVE_UNIT.fullmatch(fields[0]) and fields[0] not in maintenance:
                pausing = _pausing(fields[0])
                if pausing == "paused":
                    return fields[0]
                overlong |= pausing == "overlong"
    except Exception:
        pass
    try:
        if time.time() - MAINTENANCE_MARKER.stat().st_mtime <= MAINTENANCE_MARKER_S:
            return PAUSED_MARKER
    except OSError:
        pass
    try:
        if not overlong and _controller_timers_stopped(unit):
            return PAUSED_TIMERS
    except Exception:
        pass
    return None


# held-archive.sh names a run's systemd invocation in one of these while the run pauses nothing: in
# the first while it waits for another archive's locks or reads its --skip-if-idle dry run, in the
# second once that dry run ended it with "nothing to archive" (#2131).
ARCHIVE_QUEUED_DIR = Path("/run/usnm-boinc-held-archive.lock.queued.d")
ARCHIVE_NO_PAUSE_DIR = Path("/run/usnm-boinc-held-archive.lock.no-pause.d")
# A held-archive.sh --alongside run pauses the controller only while it dispatches a batch. It keeps
# its pauses here, under its invocation, one a line, oldest first: "<start> <end>" in Unix seconds,
# "<start>" while the last one lasts, and an empty file before the first.
ARCHIVE_PAUSES_DIR = Path("/run/usnm-boinc-held-archive.lock.pauses.d")
INVOCATION_ID = re.compile(r"[0-9a-f]{32}")
# The third item of an archive_runs entry that is a pause the run recorded, not a whole run
# (feed_status.ARCHIVE_PAUSE): however short, it stopped the controller.
ARCHIVE_PAUSE = "pause"


def _archive_run_paused_nothing(invocation):
    return bool(INVOCATION_ID.fullmatch(invocation)) and any(
        (folder / invocation).exists() for folder in (ARCHIVE_QUEUED_DIR, ARCHIVE_NO_PAUSE_DIR))


def _archive_pauses(invocation, entry, now):
    """The pauses the run recorded, each as [start, end, ARCHIVE_PAUSE], or [start, end, True] when
    `entry`, the run as archive_runs reports it, failed: [] when it has paused nothing yet, and None
    when it recorded nothing that can be read."""
    try:
        if not INVOCATION_ID.fullmatch(invocation):
            return None
        lines = [[int(word) for word in line.split()]
                 for line in (ARCHIVE_PAUSES_DIR / invocation).read_text().splitlines()]
    except (OSError, ValueError):
        return None
    pauses, after = [], 0
    for n, times in enumerate(lines):
        if len(times) == 2:
            start, end = times
        elif len(times) == 1 and n == len(lines) - 1:
            # A run that ended in a pause (it failed, or was killed) ended the pause with it at the latest.
            start, end = times[0], entry[1]
        else:
            return None
        if end is not None:
            end = min(end, int(now))
        if not after <= start <= (int(now) if end is None else end):
            return None
        pauses.append([start, end, *(entry[2:] or [ARCHIVE_PAUSE])])
        after = end
    return pauses


# A unit's states while its main process can still run. A stop can take as long as TimeoutStopSec (15
# minutes for an archive), and the run, with its pause, lasts until the process exits.
UNFINISHED_STATES = ("start", "running", "stop", "stop-watchdog", "stop-sigterm", "stop-sigkill",
                     "final-sigterm", "final-sigkill")


def _unit_runs(unit):
    """When the unit's latest run paused the controller, as archive_runs entries, and whether the run
    recorded that itself. ([], False) for a unit that isn't loaded, never ran, or paused nothing."""
    status = _unit_status(unit)
    invocation = status.get("InvocationID", "")
    if status.get("LoadState") != "loaded" or _archive_run_paused_nothing(invocation):
        return [], False
    start = int(status.get("ExecMainStartTimestampMonotonic", "0")) / 1e6
    end = int(status.get("ExecMainExitTimestampMonotonic", "0")) / 1e6
    if not start:
        return [], False
    # Monotonic times to wall-clock ones, as of now.
    now, mono = time.time(), time.clock_gettime(time.CLOCK_MONOTONIC)
    started = int(now - (mono - start))
    if status.get("SubState") in UNFINISHED_STATES and start > end:
        entry = [started, None]
    elif end >= start:
        entry = [started, max(started, int(now - (mono - end)))]
        if status.get("Result", "success") != "success":
            entry.append(True)  # failed: it excuses no gap (feed_status.archive_excuse)
    else:
        return [], False
    recorded = _archive_pauses(invocation, entry, now)
    return ([entry], False) if recorded is None else (recorded, True)


def archive_runs(maintenance=()):
    """Each held-page archive unit's latest run as [started_at, ended_at], Unix seconds, oldest first;
    ended_at is None while it runs. A third item is True for a run that failed, and ARCHIVE_PAUSE for
    a pause the run recorded. The units are the --maintenance-unit ones and every loaded unit named like an archive (ARCHIVE_UNIT_GLOBS). systemd keeps only a unit's latest run, so the
    evaluator remembers the earlier ones (feed_status.archive_runs). A unit that never ran is left out,
    and so is a run that is only queued or that ended with nothing to archive (ARCHIVE_QUEUED_DIR,
    ARCHIVE_NO_PAUSE_DIR): it paused nothing, so it must not excuse usnm_ocr_no_work, however long it
    took. A run that recorded its pauses (--alongside, ARCHIVE_PAUSES_DIR) is reported as those
    pauses, not as the whole run, for the same reason: the controller ticks beside its bridge steps. At
    most MAX_ARCHIVE_RUNS entries in all: every one still open, then the ones that ended last (the
    evaluator has seen the others)."""
    raw = run(["systemctl", "list-units", "--all", "--plain", "--no-legend", "--full", "--no-pager",
               *ARCHIVE_UNIT_GLOBS]).decode()
    units = set(maintenance)
    for line in raw.splitlines():
        fields = line.split()
        if fields and ARCHIVE_UNIT.fullmatch(fields[0]):
            units.add(fields[0])
    runs, pauses = [], []
    for unit in sorted(units):
        entries, recorded = _unit_runs(unit)
        if recorded:
            pauses += entries
        else:
            runs += entries
    # One run is one entry: two units that report the same start and end (a parent and its child
    # pass) are the same run.
    runs = [list(r) for r in dict.fromkeys(tuple(r) for r in runs)] + pauses
    under_way = [r for r in runs if r[1] is None]
    if len(under_way) > MAX_ARCHIVE_RUNS:
        raise ValueError("too many archive units")
    ended = sorted((r for r in runs if r[1] is not None), key=lambda r: (r[1], r[0]), reverse=True)
    return sorted(under_way + ended[:MAX_ARCHIVE_RUNS - len(under_way)], key=lambda r: r[0])


def validate_archive_runs(runs, now):
    if not isinstance(runs, list) or len(runs) > MAX_ARCHIVE_RUNS:
        raise ValueError("invalid archive runs")
    for entry in runs:
        if (not isinstance(entry, list) or len(entry) not in (2, 3) or natural(entry[0]) > now
                or (len(entry) == 3 and entry[2] is not True and entry[2] != ARCHIVE_PAUSE)
                or entry[1] is not None and not entry[0] <= natural(entry[1]) <= now):
            raise ValueError("invalid archive run")


def discover_plans(main_unit):
    """The other plans' tick units, from systemd (#1690): every loaded service or timer named like
    a plan's, whichever layout the host is in. Nothing is configured: a plan added with its timer
    shows up on the next run, and one retired (its timer disabled and its unit gone from systemd)
    drops out, taking its state with it. Returns the sorted service units."""
    raw = run(["systemctl", "list-units", "--all", "--plain", "--no-legend", "--full", "--no-pager",
               *PLAN_UNIT_GLOBS]).decode()
    found = set()
    for line in raw.splitlines():
        fields = line.split()
        match = PLAN_UNIT.fullmatch(fields[0]) if fields else None
        if match and match["base"] + ".service" != main_unit:
            found.add(match["base"] + ".service")
    return sorted(found)


def timer_cadence(unit):
    """Seconds between a plan's ticks, from its timer's systemd properties (TimersMonotonic, as
    `systemctl show` prints OnUnitInactiveUSec=30min), or None when it can't be read."""
    try:
        timer = unit.removesuffix(".service") + ".timer"
        shown = run(["systemctl", "show", timer, "-p", "TimersMonotonic"]).decode()
        spans = [sum(float(n) * TIMESPAN_UNITS[u] for n, u in re.findall(r"(\d+(?:\.\d+)?)([a-z]+)", text))
                 for text in re.findall(r"OnUnit(?:Inactive|Active)USec=([^;}]+)", shown)]
    except Exception:
        return None
    spans = [span for span in spans if span > 0]
    return min(spans) if spans else None


def plan_recovery(unit, window):
    """How long one failed run of a plan waits for its next run to succeed before plan_tick fires
    (feed_status.tick_fires): the timer's cadence and five minutes, from the timer itself, not
    from the capped window. Never past the window, by a minute, so the failure is still in the
    plan's tick when the wait ends; without a cadence, half the window and five minutes."""
    cadence = timer_cadence(unit)
    recovery = cadence + 300 if cadence is not None else (window - 300) // 2 + 300
    return int(max(60, min(recovery, window - 60)))


def tick_window(unit, fallback):
    """How old a tick of `unit` may be and still count: twice its timer's cadence plus five minutes,
    from PLAN_MIN_WINDOW_S to PLAN_MAX_WINDOW_S, or `fallback` when the cadence can't be read."""
    cadence = timer_cadence(unit)
    if cadence is None:
        return fallback
    return int(min(PLAN_MAX_WINDOW_S, max(PLAN_MIN_WINDOW_S, 2 * cadence + 300)))


def plan_window(unit):
    """How old a plan's tick may be and still count (see PLAN_FALLBACK_WINDOW_S)."""
    return tick_window(unit, PLAN_FALLBACK_WINDOW_S)


def plan_journal(unit, now):
    """What a plan's newest tick line says about the plan: (kind or None, state, paused_at).

    A native plan with a held result is paused (`native.paused` in its tick line, with the time
    it began) and still ticks and succeeds: a state, not a failure. A drain is `draining`, and
    `drained` once it has nothing pending or uncollected (`observed_pending` and
    `collection_backlog` are 0), which is how a finished drain looks until its timer is disabled.
    No tick line in the window gives `idle`."""
    raw = run(["journalctl", "--no-pager", "--quiet", "--all", "-u", unit, "-o", "json", "--since=-2h",
               "-n", "300"])
    newest, newest_at = None, -1
    for line in raw.splitlines():
        entry = json.loads(line)
        try:
            event = json.loads(entry.get("MESSAGE", ""))
        except (ValueError, TypeError):
            continue
        at = int(entry["__REALTIME_TIMESTAMP"]) // 1000000
        if isinstance(event, dict) and event.get("event") in TICK_EVENTS and at >= newest_at:
            newest, newest_at = event, at
    if newest is None:
        return None, "idle", None
    if newest["event"] == "boinc_surya_tick":
        # No pending counts in a Surya tick: a draining one can't be told from a finished drain.
        drain = newest.get("draining") is True
        return ("drain" if drain else None), ("draining" if drain else "active"), None
    kind = "native" if isinstance(newest.get("native"), dict) else "drain" if newest.get("draining") is True else None
    paused = (newest.get("native") or {}).get("paused") if kind == "native" else None
    if isinstance(paused, dict):
        since = paused.get("at")
        return kind, "paused", since if type(since) is int and 0 <= since <= now else now
    pending = sum(value for value in (newest.get("observed_pending"), newest.get("collection_backlog"))
                  if type(value) is int and value >= 0)
    if newest.get("draining") is True:
        return kind, "drained" if pending == 0 else "draining", None
    return kind, "active", None


PLAN_TICK_FIELDS = ("ok", "seconds", "finished_at", "failed_in_a_row", "failed_last_hour", "last_hour_reason",
                    "reason", "same_error_in_a_row", "last_failure_at", "controller_failure_at",
                    "maintenance_failure_at", "last_ok_at", "skipped_at", "step", "last_hour_step")


def plan_ticks(main_unit):
    """Each other plan's tick health (#1690), in a stable order, as {id, kind, state, paused_at,
    tick, error, window_s}. A plan's tick is controller()'s read of its own unit, so its failed runs, the
    same error in a row and the hourly count are its own and never another plan's. `id` is the
    first 8 hex digits of the sha256 of the unit's name (16 if two collide), so a plan in both
    layouts is two entries and no plan name leaves the host.
    A plan with no tick within its window (plan_window) has tick None and is not judged; its state
    is what its newest tick line in the last two hours showed, or `idle` when there is none. A plan
    that can't be read, or isn't reached within PLAN_BUDGET_S, is `unknown` with `error`; it never
    stops the others being read."""
    global READ_DEADLINE
    now = int(time.time())
    plans, seen = [], set()
    READ_DEADLINE = time.monotonic() + PLAN_BUDGET_S
    try:
        for unit in discover_plans(main_unit):
            # The unit's whole name, so a plan in both layouts during a migration is two entries.
            digest = hashlib.sha256(unit.removesuffix(".service").encode()).hexdigest()
            plan_id = digest[:8] if digest[:8] not in seen else digest[:16]
            seen.add(plan_id)
            entry = {"id": plan_id,
                     "kind": "native" if "native-feed@" in unit else "drain" if "boinc-drain" in unit else "queue",
                     "state": "unknown", "paused_at": None, "tick": None, "error": PLANS_ERROR,
                     "window_s": PLAN_FALLBACK_WINDOW_S}
            try:
                if time.monotonic() >= READ_DEADLINE:
                    raise TimeoutError("source timeout")
                kind, state, paused_at = plan_journal(unit, now)
                entry["window_s"] = window = plan_window(unit)
                try:
                    tick = controller(unit, fresh_s=window)
                except NoRecentTick:
                    tick = None
                entry.update(kind=kind or entry["kind"], state=state, paused_at=paused_at, error=None,
                             tick=None if tick is None else {
                                 **{key: tick[key] for key in PLAN_TICK_FIELDS},
                                 "recovery_s": plan_recovery(unit, window)})
            except Exception:
                pass
            plans.append(entry)
    finally:
        READ_DEADLINE = None
    if len(plans) > MAX_PLANS:
        raise ValueError("too many plans")
    return plans


def backlog(dashboard, requests, outbox, selection=None):
    view = read_source(dashboard)
    azure = view["azure"]
    q = azure["queues"]
    checked = datetime.fromisoformat(q["checked_at"].replace("Z", "+00:00")).timestamp()
    if azure["queues_stale"] or q.get("error") or not 0 <= time.time() - checked <= MAX_AGE:
        raise ValueError("queue evidence unavailable")
    result = {"usnm_ocr": sum(natural(q["counts"][key]) for key in ("ocr-priority", "ocr-bulk"))}
    # Inspect the existing immutable source requests and their inspector receipts.
    # Missing progress is not 'no backlog'; stale progress cannot close a backlog.
    pending, unknown = 0, False
    if not requests.is_dir():
        raise ValueError("source requests unavailable")
    for index, path in enumerate(requests.glob("*.json")):
        if index >= 1000:
            raise ValueError("request inventory limit")
        record = json.loads(read_file(path, 2 * 1024 * 1024))
        receipt_path = path.with_suffix(".progress")
        if not receipt_path.exists():
            unknown = True
            continue
        receipt = json.loads(read_file(receipt_path))
        if (not 0 <= time.time() - receipt_path.stat().st_mtime <= MAX_AGE
                or receipt["request_id"] != record["request_id"]
                or receipt["pages_sha256"] != record["pages_sha256"]):
            unknown = True
            continue
        counts = receipt["source_dispositions"]
        pending += sum(natural(counts.get(k, 0)) for k in (
            "pending_audit", "awaiting_preparation", "awaiting_publication", "preparation_quarantined"))
    if not outbox.is_dir():
        raise ValueError("Qwen campaign outbox unavailable")
    for index, path in enumerate(outbox.glob("c*/READY")):
        if index >= 1000:
            raise ValueError("outbox inventory limit")
        if path.is_file():
            pending += 1
    # The existing selector's actual output covers automatic replenishment as
    # well as explicit requests. Without fresh selection, an empty request list
    # does not prove that the app has no backlog.
    if selection is None or not selection.is_file() or not 0 <= time.time() - selection.stat().st_mtime <= MAX_AGE:
        unknown = True
    else:
        pending += sum(1 for line in read_file(selection).splitlines() if json.loads(line))
    result["usnm_qwen"] = pending if pending else None if unknown else 0
    return {"backlogs": result}


def gpu_task_memory(plan):
    return (float(plan.get("gpu_ram_used_mb", 0)) or float(plan.get("min_gpu_ram_mb", 0))) * 1e6


def host_profile(host, version, database):
    """Validate policy and live resource demand independently of workunit inventory."""
    plan = database["plans"][version["plan_class"]] if version["plan_class"] else {}
    if plan.get("project_prefs_tag"):
        raise ValueError("account-gated plan requires evidence")
    known = {"name", "project_prefs_tag", "min_wu_id", "max_wu_id", "min_batch", "max_batch",
             "docker", "gpu_type", "cuda", "opencl", "min_core_client_version",
             "min_ncpus", "max_threads", "avg_ncpus", "min_gpu_ram_mb", "max_gpu_ram_mb",
             "gpu_ram_used_mb", "ngpus", "min_cuda_version", "min_nvidia_compcap", "min_opencl_version"}
    if set(plan) - known:
        raise ValueError("unsupported scheduler eligibility gate")
    for flag in ("docker", "cuda", "opencl"):
        if flag in plan and plan[flag].strip() not in ("", "1"):
            raise ValueError("unsupported scheduler flag")
    integers = {key: int(plan.get(key, "1" if key == "max_threads" else "0")) for key in (
        "min_wu_id", "max_wu_id", "min_batch", "max_batch", "max_threads",
        "min_core_client_version", "min_cuda_version", "min_nvidia_compcap", "min_opencl_version")}
    numbers = {key: float(plan.get(key, "1" if key == "ngpus" else "0")) for key in (
        "min_ncpus", "avg_ncpus", "min_gpu_ram_mb", "max_gpu_ram_mb", "gpu_ram_used_mb", "ngpus")}
    if (any(value < 0 for value in integers.values())
            or any(not math.isfinite(value) or value < 0 for value in numbers.values())):
        raise ValueError("unmodeled scheduler resource policy")
    # The installed version stands for its platform and plan class (#1687): the scheduler sends
    # whichever loaded version a unit needs and the client downloads it, so a host with only an
    # older version installed still takes work. Loaded as stock sched_shmem.cpp does: every
    # undeprecated version at or above min_version when it is set, otherwise only the highest.
    available = [v["version_num"] for v in database["versions"] if v["app"] == version["app"]
                 and v["plan_class"] == version["plan_class"] and v["platform"] == version["platform"]]
    minimum = database["minimum_versions"][version["app"]]
    served = frozenset(n for n in available if n >= minimum) if minimum else frozenset(available and [max(available)])
    if not served:
        return None
    effective = host.get("cpus")
    if numbers["min_ncpus"] or not version["gpu"] and not numbers["avg_ncpus"]:
        if type(effective) not in (int, float) or not math.isfinite(effective) or effective <= 0:
            raise ValueError("effective host CPU capacity unavailable")
    if (integers["min_core_client_version"] > host.get("client_version", 0)
            or numbers["min_ncpus"] and numbers["min_ncpus"] > effective
            or "docker" in plan and not host.get("docker")):
        return None
    if version["gpu"]:
        gpu = version["gpu"]
        capabilities = host.get("gpu_capabilities", {}).get(gpu, {})
        expected = {"nvidia": "NVIDIA", "ati": "ATI", "amd": "ATI", "intel": "intel_gpu", "apple": "apple_gpu"}
        if not plan.get("gpu_type"):
            raise SupplyUnknown("live_resource_type_mismatch")
        if expected.get(plan["gpu_type"]) != gpu:
            return None
        if "opencl" in plan:
            if capabilities.get("have_opencl") is not True:
                raise SupplyUnknown("opencl_support_unavailable")
            memory = capabilities.get("opencl_memory_bytes")
            if type(memory) not in (int, float) or not math.isfinite(memory) or memory <= 0:
                raise SupplyUnknown("opencl_memory_unavailable")
            if numbers["min_gpu_ram_mb"] * 1e6 > memory:
                return None
            if gpu_task_memory(numbers) and memory < host.get("gpu_memory", {}).get(gpu, 0):
                raise SupplyUnknown("opencl_memory_profile_unavailable")
        if (numbers["ngpus"] or 1) != version["gpu_count"]:
            raise ValueError("live GPU policy differs from installed resource profile")
        # Without an explicit CPU demand the GPU profile depends on host performance
        # data this collector does not model; a cached value is not current evidence.
        if not numbers["avg_ncpus"]:
            raise ValueError("unmodeled GPU CPU demand")
        if numbers["min_gpu_ram_mb"] * 1e6 > host.get("gpu_memory", {}).get(gpu, 0):
            return None
        # The patched scheduler's ceiling (patch-server-gpu-ram-cap.py), in BOINC's MEGA (MiB):
        # nvidia_vulkan_6gb_8b stays off cards the full 8B class admits.
        if numbers["max_gpu_ram_mb"] and host.get("gpu_memory", {}).get(gpu, 0) > numbers["max_gpu_ram_mb"] * 1048576:
            return None
        if gpu_task_memory(numbers) and (
                host.get("gpu_devices", {}).get(gpu) != 1
                or host.get("used_gpu", {}).get(gpu, 0) != 0
                or not math.isfinite(host.get("gpu_memory", {}).get(gpu, 0))
                or host.get("gpu_memory", {}).get(gpu, 0) <= 0):
            raise SupplyUnknown("gpu_memory_packing")
        for gate in ("min_cuda_version", "min_nvidia_compcap", "min_opencl_version"):
            if integers[gate] > capabilities.get(gate, 0):
                return None
        demand = numbers["avg_ncpus"]
    else:
        if any(key in plan for key in ("gpu_type", "cuda", "opencl", "ngpus")):
            raise ValueError("CPU profile has an unmodeled GPU policy")
        demand = numbers["avg_ncpus"] or min(integers["max_threads"], effective)
    if demand <= 0 or demand != version["cpus"]:
        raise ValueError("live CPU demand differs from installed resource profile")
    return (integers["min_wu_id"], integers["max_wu_id"] or 2**63,
            integers["min_batch"], integers["max_batch"] or 2**63, served)


def eligible(unit, host, version, bounds):
    """`bounds` is host_profile's: workunit and batch bounds, then the version numbers loaded
    for the version's platform and plan class. An unpinned unit gets the newest of them, a
    pinned one only its own number."""
    return (unit["app"] == version["app"] and host["host_id"] not in unit["hosts"]
            and not unit["assignments"] and not unit["hr_class"]
            and unit["rsc_memory_bound"] <= host["memory_bytes"]
            and unit["rsc_disk_bound"] <= host["disk_bytes"]
            and (unit["app_version_num"] == 0 or unit["app_version_num"] in bounds[4])
            and bounds[0] <= unit["id"] <= bounds[1] and bounds[2] <= unit["batch"] <= bounds[3])


def cpu_work_ruled_out(host, app, database):
    """Whether no CPU version of `app` the server has loaded can go to `host`: each platform the
    host has an installed CPU version of the app on has a loaded version, and every plan class
    loaded for that app and platform is gated off the host (host_profile returns None). Anything
    host_profile can't decide, a platform with nothing loaded, or a host with no installed version
    to name its platform, is not ruled out."""
    platforms = {v["platform"] for v in host["versions"] if v["app"] == app and not v["gpu"]}
    if not platforms:
        return False
    # Only loaded versions (at or above the app's minimum, as host_profile serves them), and every
    # platform must have one: a platform with none says nothing about what the host can take.
    minimum = database["minimum_versions"][app]
    classes = {(v["platform"], v["plan_class"]) for v in database["versions"]
               if v["app"] == app and v["platform"] in platforms and v["version_num"] >= minimum}
    if {platform for platform, _ in classes} != platforms:
        return False
    for platform, plan_class in classes:
        probe = {"app": app, "platform": platform, "plan_class": plan_class, "gpu": None, "cpus": 0}
        try:
            # A class the host passes reaches the CPU demand check, which a probe of 0 CPUs never
            # passes: it raises, so the host is not ruled out.
            if host_profile(host, probe, database) is not None:
                return False
        except (ValueError, KeyError, TypeError, SupplyUnknown):
            return False
    return True


def distinct_stock(units, prepared):
    """The unsent units the match needs. Two units that no host and version can tell apart (same
    application, pin, bounds, hosts already holding a replica, and the same side of every profile's
    workunit and batch range) are interchangeable, and a match fills each idle slot once, so as
    many of each kind as there are slots give the same maximum as all of them. A queue of 10,000
    workunits is then a few kinds, and the candidate budgets are spent on hosts, not on copies."""
    total = sum(sum(capacities.values()) for _, _, capacities in prepared)
    ranges = sorted({tuple(bounds[:4]) for _, profiles, _ in prepared for _, bounds in profiles})
    kinds, stock = {}, []
    for unit in units:
        kind = (unit["app"], unit["app_version_num"], bool(unit["assignments"]), bool(unit["hr_class"]),
                unit["rsc_memory_bound"], unit["rsc_disk_bound"], min(unit["unsent"], total),
                frozenset(unit["hosts"]),
                tuple(lo <= unit["id"] <= hi and first <= unit["batch"] <= last
                      for lo, hi, first, last in ranges))
        kinds[kind] = kinds.get(kind, 0) + 1
        if kinds[kind] <= total:
            stock.append(unit)
    return stock


def supply(database, hosts, resource, resource_usage=None):
    """Maximum matching: a replica and a host/workunit pair can each be used once.

    Work offered to two classes is not two results, and two replicas of a unit
    cannot fill two slots on the same host.
    """
    prepared, host_limits, host_costs = [], {}, {}
    for host in hosts:
        prefs = database["host_preferences"][str(host["host_id"])]
        # No idle slot (a paused client, or a full one) can't make a shortage, whatever its preferences.
        if resource == "gpu" and not any(host["idle_gpu"].values()):
            continue
        if resource == "cpu" and host["idle_cpu"] == 0:
            continue
        if prefs.get("fallback"):
            raise ValueError("non-preferred fallback needs all-application inventory")
        app = "usnm_ocr" if resource == "cpu" else "usnm_qwen"
        if app not in prefs["apps"] or resource == "cpu" and "CPU" in prefs["blocked"]:
            continue
        devices = {gpu for gpu, count in host["idle_gpu"].items()
                   if count > 0 and gpu not in prefs["blocked"]} if resource == "gpu" else {"cpu"}
        if not devices:
            continue
        profiles = []
        for version in host["versions"]:
            if version["app"] != app or (version["gpu"] or "cpu") not in devices:
                continue
            bounds = host_profile(host, version, database)
            if bounds is not None:
                profiles.append((version, bounds))
        if devices - {v["gpu"] or "cpu" for v, _ in profiles}:
            if resource == "cpu" and not profiles and cpu_work_ruled_out(host, app, database):
                # Every CPU version the server sends this host's platforms is gated off it (no
                # Docker on a host where every usnm_ocr plan class needs it, 28 Nov): its idle CPU
                # takes no work, so it has no slot to fill. Not unknown.
                continue
            raise ValueError("host application eligibility unavailable for idle device")
        versions = [v for v, _ in profiles]
        if len({v["cpus"] for v in versions}) > 1 and resource == "cpu":
            raise ValueError("mixed CPU resource profiles require scheduler evidence")
        if resource == "gpu" and any(
                len({v["gpu_count"] for v in versions if v["gpu"] == device}) > 1
                for device in {v["gpu"] for v in versions}):
            raise ValueError("mixed GPU resource profiles require weighted matching")
        capacities = {}
        for v in versions:
            device = v["gpu"] or "cpu"
            capacity = (host["idle_gpu"].get(device, 0) / v["gpu_count"] if v["gpu"]
                        else host["idle_cpu"] / v["cpus"])
            capacities[device] = max(capacities.get(device, 0), math.floor(capacity))
        if any(count > 1024 for count in capacities.values()):
            raise ValueError("slot limit")
        for device, count in capacities.items():
            demands = {gpu_task_memory(database["plans"].get(v["plan_class"], {}))
                       for v in versions if v["gpu"] == device}
            # Versions on one device can differ in GPU memory (several plan classes for one
            # card). Count slots at the largest demand: a lower bound on capacity, so the
            # check can under-count idle slots but never claims ones the card can't hold.
            if demands and (demand := max(demands)):
                capacities[device] = min(count, math.floor(host["gpu_memory"][device] / demand))
        limit = sum(capacities.values())
        demands = {v["cpus"] for v in versions}
        cpu = host.get("available_cpu", host["idle_cpu"])
        if len(demands) == 1:
            limit = min(limit, math.floor(cpu / next(iter(demands))))
        elif sum(count * max(v["cpus"] for v in versions if (v["gpu"] or "cpu") == device)
                 for device, count in capacities.items()) > cpu:
            raise SupplyUnknown("mixed_resource_packing")
        host_limits[host["host_id"]] = limit
        host_costs[host["host_id"]] = {"cpu": next(iter(demands)) if len(demands) == 1 else None}
        prepared.append((host, profiles, capacities))
    # No stock-dependent branch can bypass the host/profile validation above.
    stock = distinct_stock(database["units"], prepared)
    slots, candidates = [], {}
    edges, profile_checks = 0, 0
    for host, profiles, capacities in prepared:
        for device, count in capacities.items():
            for n in range(count):
                if len(slots) >= MAX_MATCH_EDGES:
                    raise SupplyUnknown("candidate_slot_budget")
                slot = (host["host_id"], device, n)
                slots.append(slot)
                candidates[slot] = {}
                for unit in stock:
                    demands = []
                    for v, bounds in profiles:
                        if (v["gpu"] or "cpu") != device:
                            continue
                        if profile_checks >= MAX_PROFILE_CHECKS:
                            raise SupplyUnknown("candidate_scan_budget")
                        profile_checks += 1
                        if eligible(unit, host, v, bounds):
                            plan = database["plans"].get(v["plan_class"], {})
                            demands.append((v["cpus"], gpu_task_memory(plan) if v["gpu"] else 0))
                    if demands:
                        if edges >= MAX_MATCH_EDGES:
                            raise SupplyUnknown("candidate_edge_budget")
                        edges += 1
                        # Several eligible versions with different demands: take the most
                        # demanding of each (CPUs, GPU memory), as above.
                        candidates[slot][unit["id"]] = (max(d[0] for d in demands), max(d[1] for d in demands))
    # Capacitated network flow, including host/unit nodes (one replica per host).
    graph, host_capacity = {}, {}
    units = {u["id"]: u for u in database["units"]}
    def edge(a, b, count):
        graph.setdefault(a, {})[b] = count
        graph.setdefault(b, {}).setdefault(a, 0)
    for host in hosts:
        host_slots = [slot for slot in slots if slot[0] == host["host_id"]]
        limit = host_limits.get(host["host_id"], 0)
        costs = host_costs.setdefault(host["host_id"], {"cpu": None})
        for field, budget in (("rsc_disk_bound", "disk_bytes"), ("rsc_memory_bound", "memory_bytes")):
            weights = {units[uid][field] for slot in host_slots for uid in candidates[slot]}
            costs["disk" if field == "rsc_disk_bound" else "memory"] = next(iter(weights)) if len(weights) == 1 else None
            if len(weights) == 1 and (weight := next(iter(weights))):
                limit = min(limit, math.floor(host[budget] / weight))
        demands = {cost[0] for slot in host_slots for cost in candidates[slot].values()}
        if len(demands) == 1:
            limit = min(limit, math.floor(host.get("available_cpu", host["idle_cpu"]) / next(iter(demands))))
        host_capacity[host["host_id"]] = limit
        edge("source", ("host", host["host_id"]), limit)
        for device in {slot[1] for slot in host_slots}:
            device_slots = [slot for slot in host_slots if slot[1] == device]
            limit = len(device_slots)
            demands = {cost[1] for slot in device_slots for cost in candidates[slot].values()}
            if len(demands) == 1 and (demand := next(iter(demands))):
                limit = min(limit, math.floor(host["gpu_memory"][device] / demand))
            edge(("host", host["host_id"]), ("device", host["host_id"], device), limit)
    for slot in slots:
        edge(("device", slot[0], slot[1]), slot, 1)
        for uid in candidates[slot]:
            pair = ("pair", slot[0], uid)
            edge(slot, pair, 1)
            edge(pair, ("unit", uid), 1)
    for unit in stock:
        edge(("unit", unit["id"]), "sink", unit["unsent"])
    flow = 0
    while slots:
        parent, queue = {"source": None}, ["source"]
        for node in queue:
            for other, capacity in graph.get(node, {}).items():
                if capacity > 0 and other not in parent:
                    parent[other] = node
                    queue.append(other)
            if "sink" in parent:
                break
        if "sink" not in parent:
            break
        node = "sink"
        while parent[node] is not None:
            prev = parent[node]
            graph[prev][node] -= 1
            graph[node][prev] += 1
            node = prev
        flow += 1
    used = {h["host_id"]: {"cpu": 0, "memory": 0, "disk": 0, "gpu_memory": {},
                          "capacity": host_capacity[h["host_id"]], "costs": host_costs[h["host_id"]],
                          "allocated": 0} for h in hosts}
    for slot in slots:
        usage = used[slot[0]]
        for uid, (cpu, gpu_memory) in candidates[slot].items():
            if graph[("pair", slot[0], uid)][slot]:
                usage["allocated"] += 1
                usage["cpu"] += cpu
                usage["memory"] += units[uid]["rsc_memory_bound"]
                usage["disk"] += units[uid]["rsc_disk_bound"]
                usage["gpu_memory"][slot[1]] = usage["gpu_memory"].get(slot[1], 0) + gpu_memory
    # A weighted optimum needs a different solver. Never label an infeasible
    # maximum match healthy, or report a greedy lower bound as a real shortage.
    if any(used[h["host_id"]]["disk"] > h["disk_bytes"] for h in hosts):
        raise ValueError("maximum match exceeds cumulative host disk budget")
    for host in hosts:
        usage = used[host["host_id"]]
        if usage["cpu"] > host.get("available_cpu", host["idle_cpu"]) or usage["memory"] > host["memory_bytes"]:
            raise SupplyUnknown("mixed_resource_packing")
        if any(amount > host.get("gpu_memory", {}).get(device, 0)
               for device, amount in usage["gpu_memory"].items()):
            raise SupplyUnknown("mixed_gpu_memory_packing")
    if resource_usage is not None:
        resource_usage.update(used)
    return {"idle": sum(host_capacity.values()), "eligible": flow}


def replica_status(cnf):
    """SHOW REPLICA STATUS on the local replica, as the monitor user: thread states and lag only."""
    import pymysql  # python3-pymysql, only on the replica host

    with stage("replica_unavailable"):
        connection = pymysql.connect(read_default_file=str(cnf), connect_timeout=10, read_timeout=10,
                                     write_timeout=10, cursorclass=pymysql.cursors.DictCursor)
        try:
            with connection.cursor() as cursor:
                cursor.execute("SHOW REPLICA STATUS")
                rows = cursor.fetchall()
        finally:
            connection.close()
    if len(rows) != 1:
        raise SourceFailed("replica_not_replica")
    row = rows[0]
    lag = row.get("Seconds_Behind_Source")
    return {"io_running": row.get("Replica_IO_Running") == "Yes",
            "sql_running": row.get("Replica_SQL_Running") == "Yes",
            "lag_s": None if lag is None else natural(int(lag))}


def r2_listing(rclone, bucket, r2_env, now):
    """The newest dump manifest and the newest shipped binlog in the bucket, as Unix times."""
    values = {}
    for line in read_file(r2_env, 4096).decode().splitlines():
        key, _, value = line.partition("=")
        if key in ("R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_ENDPOINT") and value:
            values[key] = value
    if len(values) != 3:
        raise SourceFailed("r2_unavailable")
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "RCLONE_CONFIG_R2_TYPE": "s3",
           "RCLONE_CONFIG_R2_PROVIDER": "Cloudflare", "RCLONE_CONFIG_R2_NO_CHECK_BUCKET": "true",
           "RCLONE_CONFIG_R2_ACCESS_KEY_ID": values["R2_ACCESS_KEY_ID"],
           "RCLONE_CONFIG_R2_SECRET_ACCESS_KEY": values["R2_SECRET_ACCESS_KEY"],
           "RCLONE_CONFIG_R2_ENDPOINT": values["R2_ENDPOINT"]}

    def newest(prefix, pattern, recursive):
        # A Go time layout with its offset: rclone 1.68 has no "unix" name for it. The upload time
        # from the listing itself (--use-server-modtime), not a HEAD request per object.
        argv = [str(rclone), "--config", "/dev/null", "lsf", "--files-only", "--format", "tp", "--use-server-modtime",
                "--time-format", "2006-01-02T15:04:05Z07:00"] + (["-R"] if recursive else []) + [
                    "r2:%s/%s" % (bucket, prefix)]
        with stage("r2_unavailable"):
            # rclone exits 3 for a prefix with nothing under it yet.
            output = run(argv, env=env, exits=(0, 3), timeout=R2_LIST_TIMEOUT).decode()
        times = []
        for line in output.splitlines():
            stamp, _, name = line.partition(";")
            if pattern.fullmatch(prefix + name if recursive else name):
                times.append(int(datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()))
        latest = max(times, default=None)
        if latest is not None and latest > now + 300:
            raise SourceFailed("r2_unavailable")
        return latest

    dump = newest("dump/", DUMP_KEY, True)
    uuids = set()
    with stage("r2_unavailable"):
        for line in run([str(rclone), "--config", "/dev/null", "lsf", "--dirs-only", "r2:%s/binlog/" % bucket],
                        env=env, exits=(0, 3)).decode().splitlines():
            if re.fullmatch(r"[0-9a-f-]{36}/", line):
                uuids.add(line[:-1])
    # A rebuilt primary ships under its new server UUID; the newest binlog of any is the one that counts.
    binlogs = [newest("binlog/%s/" % uuid, BINLOG_KEY, False) for uuid in sorted(uuids)]
    binlog = max((t for t in binlogs if t is not None), default=None)
    return {"newest_dump_at": dump, "newest_binlog_at": binlog, "checked_at": now}


def drill_result(path, now):
    """The last restore drill's outcome, from the record restore-drill.sh leaves on the replica."""
    try:
        record = json.loads(read_file(path, 65536))
    except FileNotFoundError:
        raise SourceFailed("drill_missing") from None
    except (OSError, ValueError):
        raise SourceFailed("drill_unreadable") from None
    if (not isinstance(record, dict) or type(record.get("pass")) is not bool
            or type(record.get("finished_at")) is not int or not 0 < record["finished_at"] <= now + 300):
        raise SourceFailed("drill_unreadable")
    return {"pass": record["pass"], "finished_at": record["finished_at"]}


def dbbackup(replica_cnf, rclone, bucket, r2_env, drill_file, cache, now):
    """The dbbackup source: each part is its record, or {"error": <code>} on its own."""
    def part(read, default):
        try:
            return read()
        except SourceFailed as error:
            return {"error": error.reason if error.reason in DBBACKUP_FAILURES else default}
        except Exception:
            return {"error": default}

    def r2():
        # Cached for R2_CHECK_EVERY_S, so the bucket is listed every five minutes, not each run.
        try:
            cached = json.loads(read_file(cache, 4096))
            if (isinstance(cached, dict) and type(cached.get("checked_at")) is int
                    and 0 <= now - cached["checked_at"] < R2_CHECK_EVERY_S):
                return cached
        except (OSError, ValueError):
            pass
        result = r2_listing(rclone, bucket, r2_env, now)
        atomic_json(cache, result)
        return result

    return {"replica": part(lambda: replica_status(replica_cnf), "replica_unavailable"),
            "r2": part(r2, "r2_unavailable"),
            "drill": part(lambda: drill_result(drill_file, now), "drill_unreadable")}


def own_clients(config):
    """The allowlist of own-client observations: {source name: (location, expected host id or None)}.

    Empty by default. An entry is a location, or {"location": ..., "host_id": N} once its
    binding to that BOINC host has been verified; volunteer hosts never belong here.
    """
    clients = config.get("clients", [])
    if not isinstance(clients, list) or len(clients) > 32:
        raise ValueError("configure at most 32 project-owned client observations")
    allowed = {}
    for i, entry in enumerate(clients):
        if isinstance(entry, dict) and set(entry) == {"location", "host_id"}:
            location, host_id = entry["location"], natural(entry["host_id"])
            if host_id == 0:
                raise ValueError("invalid client binding")
        else:
            location, host_id = entry, None
        if not isinstance(location, str) or not location:
            raise ValueError("invalid client location")
        allowed[f"client_{i}"] = (location, host_id)
    bound = [host_id for _, host_id in allowed.values() if host_id is not None]
    if (len({location for location, _ in allowed.values()}) != len(allowed)
            or len(set(bound)) != len(bound)):
        raise ValueError("configure only distinct project-owned client observations")
    return allowed


GPU_VENDORS = ("NVIDIA", "ATI", "intel_gpu", "apple_gpu")  # the names client() gives gpu_devices


def expected_gpus(config, allowed):
    """The GPUs own clients must report (#1698): {source name: (host id, [vendor, ...])}, or None.

    Opt-in, as {"<host id>": ["NVIDIA"]}. Only a client with a verified host binding can be listed.
    """
    if "expected_gpus" not in config:
        return None
    wanted = config["expected_gpus"]
    sources = {str(host_id): (name, host_id) for name, (_, host_id) in allowed.items() if host_id is not None}
    if not isinstance(wanted, dict) or not wanted or not set(wanted) <= set(sources):
        raise ValueError("expected_gpus must name own clients by their bound host id")
    for gpus in wanted.values():
        if (not isinstance(gpus, list) or not gpus or any(gpu not in GPU_VENDORS for gpu in gpus)
                or len(set(gpus)) != len(gpus)):
            raise ValueError("expected_gpus must list distinct GPU vendors for each host")
    return {sources[host][0]: (sources[host][1], gpus) for host, gpus in wanted.items()}


def unusable_gpus(expected, documents):
    """What the client documents say about expected_gpus: the hosts that miss one, or what isn't known.

    `gpu_devices` is what BOINC detected at start, so a paused client, a suspended GPU or a
    preference against GPU work doesn't change it, and it needs no queued GPU task.
    """
    missing, hosts, unknown = [], 0, None
    for name, (host_id, gpus) in expected.items():
        if name not in documents:
            unknown = "client_unavailable"
        elif "gpu_devices" not in documents[name]:
            unknown = unknown or "not_reported"
        else:
            absent = [gpu for gpu in gpus if not documents[name]["gpu_devices"].get(gpu)]
            missing += [f"host {host_id}: {gpu}" for gpu in absent]
            hosts += bool(absent)
    return {"missing": missing, "hosts": hosts, "unknown": unknown}


def collect(config):
    # The feeder allocation check is opt-in, so a config without it keeps today's checks.
    guarded = config.get("feeder_allocation", False)
    if type(guarded) is not bool:
        raise ValueError("feeder_allocation must be true or false")
    # Opt-in (#1715): a class the newest cohort journal left generally admitted and the policy bounds.
    journalled = config.get("general_admission", False)
    if type(journalled) is not bool:
        raise ValueError("general_admission must be true or false")
    # Opt-in (#1441): judge usnm_qwen by the native cohort controller's admissions,
    # from the server source's cohort record, instead of by workunit creation.
    admission = config.get("qwen_admission", False)
    if type(admission) is not bool:
        raise ValueError("qwen_admission must be true or false")
    # Opt-in (#1698): controller_cap, ownership_conflict, controller_progress and tick_trend from the
    # controller source's signals. Turn it on only once the dashboard accepts those checks.
    signals = config.get("controller_signals", False)
    if type(signals) is not bool:
        raise ValueError("controller_signals must be true or false")
    # Opt-in (#1698): dead_letter_growth fires over this many dead-lettered pages in 24 hours. Set it
    # only once the dashboard accepts the check.
    letter_limit = config.get("dead_letters_a_day")
    if letter_limit is not None and (type(letter_limit) is not int or not 1 <= letter_limit <= 1000000):
        raise ValueError("dead_letters_a_day must be a number of pages from 1 to 1000000")
    # Opt-in (#1898): the hand-off root's R2 copy, from the server source's handoff_r2_copy record.
    # Set it only once the dashboard accepts the check and the copy's timer is enabled.
    r2_copy = config.get("handoff_r2_copy", False)
    if type(r2_copy) is not bool:
        raise ValueError("handoff_r2_copy must be true or false")
    # The copy timer's interval, which its alert thresholds are multiples of: no finished copy
    # for four intervals (two hours at the timer's 30 minutes) is stale, and a failed copy that
    # no later run has replaced for one and a half (45 minutes) fires.
    # Opt-in (#2118): the main controller timer left stopped with no usnm_ocr work unsent, from the
    # controller source's timer_active (--timer-state) and the server source's unsent workunits.
    # Set it only once the dashboard accepts the check.
    timer_check = config.get("main_timer_stopped", False)
    if type(timer_check) is not bool:
        raise ValueError("main_timer_stopped must be true or false")
    # Opt-in (#2052): an enabled archive timer left stopped, from the controller source's
    # archive_timers (--archive-timer-state). Set it only once the dashboard accepts the check.
    archive_timer_check = config.get("archive_timer_stopped", False)
    if type(archive_timer_check) is not bool:
        raise ValueError("archive_timer_stopped must be true or false")
    # Opt-in (#2508): free space on the server's root filesystem, from the server source's
    # root_disk record (--root-disk). Set it only once the dashboard accepts the check.
    disk_check = config.get("server_root_disk", False)
    if type(disk_check) is not bool:
        raise ValueError("server_root_disk must be true or false")
    min_free_gb = config.get("server_root_disk_min_free_gb", ROOT_DISK_MIN_FREE_GB)
    if type(min_free_gb) is not int or not 1 <= min_free_gb <= 1000000:
        raise ValueError("server_root_disk_min_free_gb must be a number of GB from 1 to 1000000")
    # Opt-in (#2796): tasks whose container couldn't be stopped, from the server source's
    # wrapper_stops record (--wrapper-stops). Set it only once the dashboard accepts the check.
    stops_check = config.get("wrapper_stops", False)
    if type(stops_check) is not bool:
        raise ValueError("wrapper_stops must be true or false")
    # Opt-in: old unsent work that no live app version can take, from the server source's
    # unsendable_work record. Set it only once the dashboard accepts the check.
    unsendable_check = config.get("unsendable_work", False)
    if type(unsendable_check) is not bool:
        raise ValueError("unsendable_work must be true or false")
    interval = config.get("handoff_r2_interval_s", HANDOFF_R2_INTERVAL_S)
    if type(interval) is not int or not 60 <= interval <= 86400:
        raise ValueError("handoff_r2_interval_s must be a number of seconds from 60 to 86400")
    locations = {"server": config["server"], "controller": config["controller"]}
    # The backlog source is optional until it is deployed: unknown, never healthy.
    if config.get("backlog") is not None:
        locations["backlog"] = config["backlog"]
    # Opt-in: the BOINC database's backups and replica (db_replica, db_dump, db_binlog, db_drill).
    # Set it only once the dashboard accepts the dbbackup source and those checks.
    if config.get("dbbackup") is not None:
        locations["dbbackup"] = config["dbbackup"]
    allowed = own_clients(config)
    # Opt-in (#1698): the GPUs own clients must report. Set it only once the dashboard accepts
    # gpu_unusable.
    gpus_check = expected_gpus(config, allowed)
    clients = list(allowed)
    locations.update({name: location for name, (location, _) in allowed.items()})
    envelope = paused = None
    facts, documents = {"sources": {}, "errors": [], "qwen_admission": admission,
                        "controller_signals": signals, "dead_letters_a_day": letter_limit,
                        "dbbackup_checks": "dbbackup" in locations}, {}
    if "backlog" not in locations:
        facts["sources"]["backlog"] = {"observed_at": None, "state": "unknown", "reason": "not_configured"}
        facts["errors"].append("backlog")
    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = {name: executor.submit(read_source, url) for name, url in locations.items()}
        wait(futures.values())
        completed = int(time.time())
        for name, future in futures.items():
            try:
                document = fresh(future.result(), completed, name.split("_")[0])
                expected = allowed.get(name, (None, None))[1]
                if expected is not None and document["host_id"] != expected:
                    # The reason code stays BINDING_MISMATCH (the alerts match it); the ids go to stderr.
                    print(f"feed-source collect: {BINDING_MISMATCH} source={name} expected={expected} "
                          f"reported={document['host_id']}", file=sys.stderr)
                    raise SupplyUnknown(BINDING_MISMATCH)
                facts["sources"][name] = {"observed_at": document["observed_at"], "state": "fresh"}
                if document.get("capacity_unproven"):
                    # Fresh, so it never counts towards collection; the shortage checks leave it out.
                    facts["sources"][name]["unproven"] = document["unproven"]
                documents[name] = document
            except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as error:
                if isinstance(error, SupplyUnknown) and str(error) in (*SOURCE_UNKNOWN_REASONS, BINDING_MISMATCH,
                                                                     NO_RECENT_TICK):
                    reason = str(error)
                elif isinstance(error, SourceFailed) and error.reason in SERVER_FAILURES:
                    # The server's own fixed code for the stage that failed, as in its document.
                    reason = error.reason
                elif isinstance(error, StaleSource):
                    reason = STALE_SOURCE
                else:
                    reason = "http_protocol_error" if isinstance(error, http.client.HTTPException) else "unavailable_or_invalid"
                facts["sources"][name] = {"observed_at": None, "state": "unknown", "reason": reason}
                if name == "controller" and reason == NO_RECENT_TICK:
                    # An archive pauses the controller: its runs still count, though the tick is unknown.
                    # Kept apart from documents, so the completion check below can drop its runs
                    # once they expire without touching the source's reason.
                    if error_archive_runs(future.result(), completed) is not None:
                        envelope = future.result()
                    # The timer's state rides in the same envelope (#2118).
                    paused = future.result()
                if isinstance(error, StaleSource):
                    # How old the document is: observed_at stays None, as for every unknown source.
                    facts["sources"][name]["last_observed_at"] = error.observed_at
                facts["errors"].append(name)
    database = documents.get("server")
    hosts = [documents.get(name) for name in clients]
    # A host whose running tasks can't be counted (capacity_unproven) is busy: leaving it out can
    # only under-count idle slots, so it can hide a shortage on that host but never make one up.
    # Both lanes and the shared budgets below see the same proven hosts, as the shared-capacity
    # rule keeps only proven allocation (#1698).
    proven = [h for h in hosts if h and not h.get("capacity_unproven")]
    excluded = [{"source": name, "host_id": documents[name]["host_id"], "reason": documents[name]["unproven"]}
                for name in clients if documents.get(name, {}).get("capacity_unproven")]
    if excluded:
        facts["excluded_hosts"] = excluded
    if not clients:
        # No own capacity to judge is unknown, not zero idle slots.
        facts["supply_errors"] = {resource: "no_own_clients_configured" for resource in ("cpu", "gpu")}
        facts["errors"] += ["cpu_no_own_clients_configured", "gpu_no_own_clients_configured"]
    elif database and all(hosts) and not proven:
        # Every own client fresh but unproven: nothing to judge, as with none configured.
        facts["supply_errors"] = {resource: NO_PROVEN_CLIENTS for resource in ("cpu", "gpu")}
        facts["errors"] += ["cpu_" + NO_PROVEN_CLIENTS, "gpu_" + NO_PROVEN_CLIENTS]
    elif database and all(hosts):
        every, hosts = hosts, proven
        facts["supply"] = {}
        usage = {"cpu": {}, "gpu": {}}
        for resource in ("cpu", "gpu"):
            try:
                if len({h["host_id"] for h in every}) != len(every):
                    raise ValueError("duplicate host")
                facts["supply"][resource] = supply(database, hosts, resource, usage[resource])
            except SupplyUnknown as error:
                facts.setdefault("supply_errors", {})[resource] = str(error)
                facts["errors"].append(resource + "_" + str(error))
            except (ValueError, TypeError, KeyError, ZeroDivisionError):
                facts["errors"].append(resource + "_eligibility")
        for field, budget in (("disk", "disk_bytes"), ("cpu", "idle_cpu"), ("memory", "memory_bytes")):
            if any(sum(u.get(h["host_id"], {}).get(field, 0) for u in usage.values()) >
                   (h.get("available_cpu", h[budget]) if field == "cpu" else h[budget]) for h in hosts):
                for resource in tuple(facts["supply"]):
                    del facts["supply"][resource]
                    reason = "shared_" + field + "_budget"
                    facts.setdefault("supply_errors", {})[resource] = reason
                    facts["errors"].append(resource + "_" + reason)
        for resource, other in (("cpu", "gpu"), ("gpu", "cpu")):
            current = facts["supply"].get(resource)
            if not current:
                continue
            capacity, unknown = 0, False
            for host in hosts:
                used = usage[resource][host["host_id"]]
                other_used = usage[other].get(host["host_id"], {})
                limit, missing = used["capacity"], False
                for field, budget in (("cpu", "idle_cpu"), ("memory", "memory_bytes"), ("disk", "disk_bytes")):
                    consumed = other_used.get(field, 0)
                    if not consumed:
                        continue
                    cost = used["costs"][field]
                    available = host.get("available_cpu", host[budget]) if field == "cpu" else host[budget]
                    if cost is None:
                        missing = True
                    elif cost:
                        limit = min(limit, math.floor(max(0, available - consumed) / cost))
                # Preserve the already-proven allocation; unknown applies only
                # to unproven extra headroom, not to independent healthy lanes.
                unknown |= limit < used["allocated"] or missing and limit > used["allocated"]
                capacity += limit
            if unknown:
                del facts["supply"][resource]
                reason = "shared_capacity_unproven"
                facts.setdefault("supply_errors", {})[resource] = reason
                facts["errors"].append(resource + "_" + reason)
            else:
                current["idle"] = capacity
    # Allocation can take time too. Publish one completion timestamp, after a
    # final freshness check, rather than renewing earlier evidence's age.
    completed = int(time.time())
    for name, document in list(documents.items()):
        try:
            fresh(document, completed, name.split("_")[0])
        except ValueError:
            del documents[name]
            facts["sources"][name] = {"observed_at": None, "state": "unknown", "reason": "stale_at_completion"}
            facts["errors"].append(name)
    if envelope is not None:
        carried = error_archive_runs(envelope, completed)
        if carried is not None:
            facts["archive_runs"] = carried
    if "server" in documents:
        facts.update(enabled_until=documents["server"]["enabled_until"],
                     last_workunits=documents["server"]["last_workunits"])
        if "cohort" in documents["server"]:
            facts["cohort"] = documents["server"]["cohort"]
    if guarded:
        reason = "not_reported" if "server" in documents else "server_unavailable"
        facts["feeder_allocation"] = documents.get("server", {}).get(
            "feeder_allocation", {"status": "unknown", "reason": reason, "app_ids": []})
    if r2_copy:
        reason = "not_reported" if "server" in documents else "server_unavailable"
        facts["handoff_r2_copy"] = documents.get("server", {}).get(
            "handoff_r2_copy", {"status": "unknown", "reason": reason, "finished_at": None})
        facts["handoff_r2_limits"] = {"max_age_s": 4 * interval, "failed_hold_s": interval * 3 // 2}
    if disk_check:
        reason = "not_reported" if "server" in documents else "server_unavailable"
        facts["server_root_disk"] = documents.get("server", {}).get(
            "root_disk", {"status": "unknown", "reason": reason, "free_bytes": None, "total_bytes": None})
        facts["server_root_disk_limits"] = {"min_free_bytes": min_free_gb * 1024**3}
    if stops_check:
        reason = "not_reported" if "server" in documents else "server_unavailable"
        facts["wrapper_stops"] = documents.get("server", {}).get(
            "wrapper_stops", {"status": "unknown", "reason": reason, "until": None, "results": 0, "hosts": 0,
                              "versions": []})
    if unsendable_check:
        reason = "not_reported" if "server" in documents else "server_unavailable"
        facts["unsendable_work"] = documents.get("server", {}).get(
            "unsendable_work", {"status": "unknown", "reason": reason, "workunits": 0, "results": 0,
                                "oldest_created_at": None, "groups": [], "sendable": None})
    if gpus_check is not None:
        facts["gpu_unusable"] = unusable_gpus(gpus_check, documents)
    if timer_check:
        # The timer's state comes with a tick or with the no-recent-tick envelope a stopped timer
        # leaves. Unsent counts every usnm_ocr result the server source lists as not yet sent.
        active = (documents["controller"].get("timer_active") if "controller" in documents
                  else error_timer_active(paused, completed))
        facts["main_timer_stopped"] = {
            "timer_active": active,
            "unsent": sum(unit["unsent"] for unit in documents["server"]["units"] if unit["app"] == "usnm_ocr")
            if "server" in documents else None}
        # Beside that total, how much of it some live version can take. Absent from an older source.
        sendable = documents.get("server", {}).get("unsendable_work", {}).get("sendable")
        if sendable is not None:
            facts["main_timer_stopped"]["sendable"] = sendable["usnm_ocr"]
    if archive_timer_check:
        # None when the source does not report it, or is down for more than a missing tick.
        facts["archive_timer_stopped"] = {
            "timers": (documents["controller"].get("archive_timers") if "controller" in documents
                       else error_archive_timers(paused, completed))}
    if journalled:
        reason = "not_reported" if "server" in documents else "server_unavailable"
        facts["general_admission"] = documents.get("server", {}).get(
            "general_admission", {"status": "unknown", "reason": reason, "plan_classes": []})
    if "controller" in documents:
        facts["tick"] = documents["controller"]["tick"]
        # Present only when the controller source runs with --discover-plans (#1690), and
        # archive_runs with --archive-runs (#835).
        for key in ("plans", "plans_error", "archive_runs"):
            if key in documents["controller"]:
                facts[key] = documents["controller"][key]
    if "backlog" in documents:
        facts["backlogs"] = documents["backlog"]["backlogs"]
    if "dbbackup" in documents:
        facts["dbbackup"] = {part: documents["dbbackup"][part] for part in ("replica", "r2", "drill")}
    if "server" not in documents or not clients or any(name not in documents for name in clients):
        facts.pop("supply", None)
    facts["observed_at"] = completed
    return facts


def client_failure(error):
    """A fixed, secret-free description of a client RPC failure: the exception class and a category."""
    if isinstance(error, (TimeoutError, socket.timeout)):
        category = "rpc_timeout"
    elif isinstance(error, ConnectionError):
        category = "rpc_connection"
    elif isinstance(error, (OSError, http.client.HTTPException)):
        category = "rpc_io"
    elif isinstance(error, (ValueError, KeyError, TypeError, ET.ParseError)):
        category = "rpc_invalid"
    else:
        category = "rpc_error"
    return f"{type(error).__name__} {category}"


def reported_tick_age(unit):
    """Seconds since the controller unit last ended, for the stderr reason line; None if unknown."""
    try:
        end = int(_unit_status(unit).get("ExecMainExitTimestampMonotonic", "0")) / 1e6
        return int(time.clock_gettime(time.CLOCK_MONOTONIC) - end) if end else None
    except Exception:
        return None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="source", required=True)
    p = sub.add_parser("server")
    p.add_argument("--project", type=Path, required=True)
    p.add_argument("--window-env", type=Path, required=True)
    p.add_argument("--container", help="Existing local BOINC container; PHP config and database reads run inside it")
    p.add_argument("--container-project", default="/project/usnmocr")
    p.add_argument("--feeder-guard", help="The image's feeder-slot-guard.py, run read-only (as boincadm in "
                   "--container) and reported as feeder_allocation")
    p.add_argument("--admission-journal", action="store_true",
                   help="Compare the plan policy with the newest native cohort journal under --project "
                   "(ops-issue-559/native-cohort), reported as general_admission")
    p.add_argument("--cohort-unit", help="The native Qwen cohort controller's oneshot unit, read-only "
                   "(journal and systemctl show), reported as cohort for usnm_qwen_no_work")
    p.add_argument("--handoff-r2-status", type=Path, help="The hand-off R2 copy's status file (such as "
                   "/var/lib/usnm-handoff-r2/status.json), read-only and reported as handoff_r2_copy")
    p.add_argument("--handoff-r2-timer", default=HANDOFF_R2_TIMER, help="The copy's timer unit (default "
                   "%(default)s); a copy whose timer is not installed or not on is reported as off")
    p.add_argument("--root-disk", type=Path, help="A path on the server's root filesystem (such as /), "
                   "read-only (statvfs) and reported as root_disk for the optional server_root_disk check")
    p.add_argument("--wrapper-stops", type=Path, help="The file the daily wrapper-stops scan leaves, read-only "
                   "and reported as wrapper_stops for the optional check of that name (#2796)")
    p = sub.add_parser("wrapper-stops", help="Daily: read the output of the tasks received since the last scan for "
                       "containers that docker_wrapper couldn't stop (#2796). A scan that fails leaves the "
                       "last one's file as it was")
    p.add_argument("--project", type=Path, required=True)
    p.add_argument("--container", help="Existing local BOINC container; the database reads run inside it")
    p.add_argument("--container-project", default="/project/usnmocr")
    p = sub.add_parser("client")
    p.add_argument("--data-dir", type=Path, required=True)
    p.add_argument("--port", type=int, default=31416)
    p = sub.add_parser("controller")
    p.add_argument("--unit", default="usnm-boinc-priority-controller@main.service",
                   help="The live plan's tick unit; each plan ticks in its own "
                        "usnm-boinc-priority-controller@PLAN.service (#1690), so another plan's failures "
                        "don't count as this one's")
    p.add_argument("--discover-plans", action="store_true",
                   help="Also report every other plan's tick health (#1690), found by unit name in either "
                        "layout: usnm-boinc-priority-controller@PLAN, usnm-boinc-native-feed@PLAN and "
                        "usnm-boinc-drain. Without it the document is what it was")
    p.add_argument("--maintenance-unit", action="append", default=[],
                   help="A unit that pauses the controller for upkeep, such as the held-page archive (#835): "
                        "its failures count as the controller's, and its pause isn't a missing tick")
    p.add_argument("--archive-runs", action="store_true",
                   help="Also report each held-page archive unit's latest run (start and end only), so "
                        "usnm_ocr_no_work waits for the pause it makes (#835). Without it the document is "
                        "what it was")
    p.add_argument("--timer-state", action="store_true",
                   help="Also report whether --unit's timer is active, as timer_active, for the "
                        "main_timer_stopped check (#2118). Without it the document is what it was")
    p.add_argument("--archive-timer-state", action="store_true",
                   help="Also report how many enabled held-page archive timers there are, how many are not "
                        "active and since when, as archive_timers, for the archive_timer_stopped check "
                        "(#2052). Without it the document is what it was")
    p = sub.add_parser("backlog")
    p.add_argument("--dashboard", required=True)
    p.add_argument("--requests", type=Path, required=True)
    p.add_argument("--outbox", type=Path, required=True, help="Existing Qwen campaign directory (not all apps)")
    p.add_argument("--selection", type=Path, help="Read-only mirror of the current Qwen selector's selected.jsonl")
    p = sub.add_parser("dbbackup", help="The BOINC database's replica, R2 backups and restore drill, on the replica host")
    p.add_argument("--replica-cnf", type=Path, required=True,
                   help="MySQL option file for the monitor user on the local replica (REPLICATION CLIENT only)")
    p.add_argument("--r2-env", type=Path, required=True, help="The bucket's reader key: R2_ACCESS_KEY_ID, "
                   "R2_SECRET_ACCESS_KEY, R2_ENDPOINT")
    p.add_argument("--rclone", type=Path, default=Path("/usr/local/lib/usnm-db-backup/rclone"))
    p.add_argument("--bucket", default="usnm-boinc-db-backup")
    p.add_argument("--drill-file", type=Path, default=Path("/var/lib/usnm-db-backup/last-drill.json"),
                   help="The record restore-drill.sh leaves here after each drill")
    for name, p in sub.choices.items():
        p.add_argument("--output", type=Path, required=True)
        if name != "wrapper-stops":
            p.add_argument("--push-url", help="Existing private OCR dashboard /api/feed-source/<name>")
    args = parser.parse_args(argv)
    result = {"schema_version": 1, "source": args.source, "observed_at": int(time.time())}
    if args.source == "wrapper-stops":
        try:
            result.update(wrapper_stops_scan(args.project, args.output, args.container, args.container_project))
        except Exception as error:
            reason = error.reason if isinstance(error, SourceFailed) else "scan_failed"
            print(f"wrapper-stops: {reason}", file=sys.stderr)
            return 1
        atomic_json(args.output, result)
        # The journal has more readers than the file, so it gets how many computers, not which.
        fault = result["fault"] and result["fault"] | {"hosts": len(result["fault"]["hosts"])}
        print(json.dumps({"event": "boinc_wrapper_stops", "since": result["since"], "until": result["until"],
                          "versions": result["versions"], "fault": fault}, separators=(",", ":")))
        return 0
    try:
        if args.source == "server":
            result.update(server(args.project, args.window_env, args.container, args.container_project,
                                 args.feeder_guard, args.cohort_unit,
                                 handoff_r2_status=args.handoff_r2_status,
                                 handoff_r2_timer_unit=args.handoff_r2_timer,
                                 admission_journal=args.admission_journal,
                                 root_disk_path=args.root_disk,
                                 wrapper_stops_file=args.wrapper_stops))
        elif args.source == "client":
            session = args.output.with_name(args.output.stem + ".session.json")
            client_deadline = time.monotonic() + CLIENT_BUDGET_S
            try:
                result.update(client(args.data_dir, args.port, session))
            except Exception as first:
                # One retry: a single RPC timeout is not a reason to report the source down, but
                # not past the unit's start limit: skip it when too little of the budget is left.
                if client_deadline - time.monotonic() < CLIENT_RETRY_MIN_S:
                    print(f"feed-source client: {client_failure(first)}", file=sys.stderr)
                    raise
                print(f"feed-source client: {client_failure(first)} retrying", file=sys.stderr)
                time.sleep(1)
                try:
                    result.update(client(args.data_dir, args.port, session))
                except Exception as second:
                    print(f"feed-source client: {client_failure(second)}", file=sys.stderr)
                    raise
        elif args.source == "controller":
            if args.archive_runs:
                # Read before the tick: an archive pauses the controller, so the tick is often unknown
                # (no_recent_controller_tick) exactly while a run needs reporting. Left out when it
                # can't be read: usnm_ocr_no_work then waits for nothing.
                try:
                    result["archive_runs"] = archive_runs(tuple(args.maintenance_unit))
                except Exception:
                    pass
            if args.timer_state:
                # Read before the tick for the same reason: a stopped timer leaves no recent tick.
                # Left out when it can't be read: main_timer_stopped is then unknown.
                try:
                    active = timer_active(args.unit)
                    if active is not None:
                        result["timer_active"] = active
                except Exception:
                    pass
            if args.archive_timer_state:
                # Read before the tick too. Left out when it can't be read: archive_timer_stopped is
                # then unknown.
                try:
                    result["archive_timers"] = archive_timers()
                except Exception:
                    pass
            # The live plan's ticks may be set further apart than its 15-minute window (#1698), so the
            # limit follows its timer. The evaluator judges the tick by the same limit.
            window = tick_window(args.unit, PLAN_MIN_WINDOW_S)
            result["tick"] = controller(args.unit, tuple(args.maintenance_unit), fresh_s=window)
            result["tick_window_s"] = window
            if args.discover_plans:
                # Their own try: no plan's trouble may replace the live plan's observation.
                try:
                    result["plans"] = plan_ticks(args.unit)
                except Exception:
                    result["plans_error"] = PLANS_ERROR
        elif args.source == "dbbackup":
            result.update(dbbackup(args.replica_cnf, args.rclone, args.bucket, args.r2_env, args.drill_file,
                                   args.output.with_name(args.output.stem + ".r2.json"), result["observed_at"]))
        else:
            result.update(backlog(args.dashboard, args.requests, args.outbox, args.selection))
    except NoRecentTick:
        result["error"] = NO_RECENT_TICK
    except SupplyUnknown as error:
        result["error"] = str(error) if str(error) in SOURCE_UNKNOWN_REASONS else "source unavailable"
    except SourceFailed as error:
        result["error"] = error.reason if error.reason in SERVER_FAILURES else "source unavailable"
    except Exception:
        # Source errors must replace the last success; never publish stderr, paths or credentials.
        result["error"] = "source unavailable"
    atomic_json(args.output, result)
    if "error" in result:
        # Fixed reason only: never the exception text, paths or credentials.
        age = reported_tick_age(args.unit) if result["error"] == NO_RECENT_TICK else None
        print(f"feed-source {args.source}: {result['error'].replace(' ', '_')}"
              + (f" age={age}" if age is not None else ""), file=sys.stderr)
    if args.push_url:
        request = urllib.request.Request(args.push_url, data=json.dumps(result).encode(),
                                         headers={"Content-Type": "application/json"}, method="PUT")
        try:
            with urllib.request.build_opener(NoRedirect).open(request, timeout=TIMEOUT) as response:
                if response.status != 204:
                    raise ValueError("source push rejected")
        except (OSError, ValueError, http.client.HTTPException):
            print("feed observation push unavailable", file=sys.stderr)
            print(f"feed-source {args.source}: push_unavailable", file=sys.stderr)
            return 1
    return int("error" in result)


if __name__ == "__main__":
    sys.exit(main())
