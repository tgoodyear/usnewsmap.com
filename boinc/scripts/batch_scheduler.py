#!/usr/bin/env python3
"""One bounded BOINC OCR tick; offline validation unless explicitly --apply."""

import argparse
import base64
import concurrent.futures
import contextlib
import collections
import copy
import datetime
import fcntl
import stat
import functools
import hashlib
import importlib.util
import json
import math
import os
import random
import re
import shutil
import signal
import subprocess
import socket
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path


REPO = Path(__file__).resolve().parents[2]
ID = re.compile(r"[0-9a-f]{64}")
STAGES = {"prepared", "reserved", "submitting", "submitted", "published", "failed"}
# The most dispatch journals (one a page), claims, pending pages and the bridge's journals a tick
# accepts, and the most a plan's max_pending or watermarks may be. 10,000 unless USNM_MAX_JOURNALS
# (read on import, so archive_history.py follows it) or --max-journals raises it, to at most
# MAX_JOURNALS_CEILING. A larger value is sent to read-object and read-journals on the host
# (handoff_read.py --max-journals); the bridge's batch-inventory takes USNM_MAX_JOURNALS from
# bridge.env, which should match.
DEFAULT_MAX_JOBS = 10000
MAX_JOURNALS_CEILING = 500000
# The smallest cap whose default soft-cap marks are valid (90% and 85% of it, low below high,
# both at least 1): 3 gives 2 and 1.
MIN_MAX_JOURNALS = 3


def max_journals(environ=None):
    environ = os.environ if environ is None else environ
    value = environ.get("USNM_MAX_JOURNALS", "").strip()
    if not value:
        return DEFAULT_MAX_JOBS
    if not value.isdecimal() or not MIN_MAX_JOURNALS <= int(value) <= MAX_JOURNALS_CEILING:
        raise ValueError(f"USNM_MAX_JOURNALS is {MIN_MAX_JOURNALS} to {MAX_JOURNALS_CEILING}")
    return int(value)


MAX_JOBS = max_journals()


def handoff_object_limit():
    """The largest hand-off JSON object read: 16 MiB for each 10,000 journals MAX_JOBS allows or
    part of them (as handoff_read.py's read-object), since the inventory names each journal."""
    return 16 * 1024 * 1024 * max(1, -(-MAX_JOBS // DEFAULT_MAX_JOBS))


# The journal soft cap (#2131): at JOURNAL_HIGH dispatch journals every plan stops claiming and
# exporting new pages, and resumes below JOURNAL_LOW, so the count never reaches MAX_JOBS, where
# read-journals fails and no plan can even collect. Collect, publish, renew, gold and submit go on.
JOURNAL_HIGH_PERCENT = 90
JOURNAL_LOW_PERCENT = 85


def journal_marks(high=None, low=None):
    """The soft cap's marks: the flags', or 90% and 85% of MAX_JOBS (read when called)."""
    high = MAX_JOBS * JOURNAL_HIGH_PERCENT // 100 if high is None else high
    low = min(MAX_JOBS * JOURNAL_LOW_PERCENT // 100, high - 1) if low is None else low
    return high, low
# Pages whose held result (#835) archive_history.py archived (state `archived_held`): one small
# entry each, so a re-claim of the page's message keeps the archived job instead of starting
# another. Kept until the page is restored for publishing, so the cap is generous.
MAX_ARCHIVED_HELD = 200000
# The bridge reports its existing-workunit cap (batch-inventory.py, #1483); an older bridge that
# doesn't report one keeps MAX_JOBS. The controller accepts no report above this ceiling.
MAX_EXISTING_WORKUNITS_CEILING = 600000
MAX_GLOBAL_PENDING = 300000
DEFAULT_MAX_GLOBAL_PENDING = 1000
# The sanity bound on a counter in BOINC's server status (parse_server_status). The counters are
# observations, not limits: a large backlog in another app (a Qwen or quality wave) is still a
# good status, and capping its counters at MAX_GLOBAL_PENDING failed every OCR tick (#1698). A
# counter above this is garbage, not a backlog.
MAX_STATUS_COUNT = 10_000_000
# The feeder's shared-memory work slots (shmem_work_items in boinc/project/config.xml.template).
# With --other-app-budget, every app's unassimilated work, counted in full, stays under it (#1474),
# or under --global-hard-cap when the operator raises that bound: the feeder holds a window of the
# unsent results, not all of them, so more work than slots waits in the database.
FEEDER_SHMEM_SLOTS = 4096
MAX_STATUS_BYTES = 1024 * 1024
MAX_FAILURE_OUTPUT_CHARS = 16384
MAX_COLLECT_PARALLEL = 8  # handoff-job.sh's COLLECT_PARALLEL
# Jobs of one batched collect execution fetched and collected together (handoff-job.sh's
# COLLECT_GROUP_JOBS, 1 to 100; the script's default is 10, sized for the Azure job's 2 GiB of
# scratch). Each group is one collect process, and each process decodes the whole ledger before
# its first job: about 5 s from the execution's cache and 18 s for an execution's first group
# (24 Dec 2026, about 12,800 ledger files), against about 0.1 s a job after that. At the default a
# STEP_IDS execution pays for ten loads.
MAX_COLLECT_GROUP_JOBS = 100
OCR_APP_NAME = "usnm_ocr"
# The native OCR build's app (#1780, docs/boinc/apps/native-ocr.md): a plan whose `app` it is
# sends every unit to one of its `native_hosts`, as the trust list admits.
NATIVE_APP_NAME = "usnm_ocr_native"
SUPPORTED_COHORT_APPS = (OCR_APP_NAME, NATIVE_APP_NAME)
MAX_NATIVE_HOSTS = 100
# `"native_hosts": "trusted"` (#1780): the plan's hosts are the ones the inventory's
# native_trusted_hosts admits for its build in every language it claims, of those that asked for
# work in the last day (host_cpus), at most MAX_NATIVE_HOSTS of them, lowest ids first.
NATIVE_HOSTS_FROM_TRUST = "trusted"
SURYA_APP_NAME = "usnm_surya"
SURYA_DEFAULTS = {"timeout_secs": 600, "stage_pages": 50, "submit_units": 200}
SURYA_REPLICAS = 2  # results per unit: --target_nresults in crates/usnm-boinc/src/surya/submit.rs
# A native plan may name the platform its build is for (#1971), one of the four a native build
# can be bound on (crates/usnm-boinc/src/submit.rs): its report then counts the results in
# progress on that platform only. A container plan's accounting is across all platforms.
NATIVE_COHORT_PLATFORMS = ("x86_64-pc-linux-gnu", "windows_x86_64", "arm64-apple-darwin",
                           "x86_64-apple-darwin")
SUPPORTED_COHORT_PLATFORMS = ("all",) + NATIVE_COHORT_PLATFORMS
SUPPORTED_COHORT_RESOURCES = ("cpu",)
APP_NAME = re.compile(r"[A-Za-z0-9_-]{1,80}")
ZERO_WORK_LINE = re.compile(r"(?:No tasks sent|Got 0 new tasks|Sending reply to \[HOST#\d+\]: 0 results)")


class ConfigError(ValueError):
    """Invalid scheduler or cohort configuration."""


class FailureReceiptError(RuntimeError):
    """A failed command's private evidence could not be persisted."""


def raise_transport_errors(errors):
    receipt_errors = [error for error in errors if isinstance(error, FailureReceiptError)]
    if receipt_errors:
        combined = FailureReceiptError("; ".join(dict.fromkeys(
            str(error) for error in [errors[0], *receipt_errors]
        )))
        if hasattr(errors[0], "tried"):  # a budgeted collect's (Transport.collect_budgeted)
            combined.tried = errors[0].tried
        if hasattr(errors[0], "uncollected"):  # jobs left for want of the trust list (collect_batch)
            combined.uncollected = errors[0].uncollected
        raise combined
    errors[0].errors = list(errors)
    raise errors[0]


def collect_failed_jobs(error):
    """The jobs a failed collect step says it failed on, or None when its output doesn't prove
    which: every command that failed must be a batch collect whose output holds its
    count ("collect failed for N of M jobs") and exactly N "collect failed for <job>" lines."""
    failed = set()
    for each in getattr(error, "errors", [error]):
        text = getattr(each, "collect_failed_lines", None)
        if not isinstance(text, str):
            return None
        counts = re.findall(r"collect failed for (\d+) of \d+ jobs", text)
        jobs = set(re.findall(r"collect failed for ([0-9a-f]{64})\b", text))
        if len(counts) != 1 or len(jobs) != int(counts[0]):
            return None
        failed |= jobs
    return failed


# The percentage of a lifetime cap past which a tick warns that history needs archiving (#1483).
CAP_WARNING_PERCENT = 80


def warn_near_cap(cap, count, limit, now=None):
    """One event on stderr while a count that stops the tick at `limit` is past 80% of it, so
    the cap is a warning before it is an outage (#1483). The tick itself is unchanged. Each cap
    is checked once a tick, so it repeats each tick until history is archived."""
    if count * 100 <= limit * CAP_WARNING_PERCENT:
        return
    try:
        print(json.dumps({
            "event": "boinc_batch_cap_warning", "schema_version": 1,
            "at": int(time.time() if now is None else now),
            "cap": cap, "count": count, "limit": limit,
            "message": f"{cap} at {count} of {limit}: archive drained history (#1483) before it stops the tick",
        }, sort_keys=True), file=sys.stderr, flush=True)
    except (OSError, ValueError):
        # A closed or broken log stream never stops a tick.
        pass


def require(ok, message):
    if not ok:
        raise ValueError(message)


COMMON = {"schema_version", "env", "account", "plan", "manifest", "image", "push_command",
          "scans_root", "manifests_root", "batch_size", "max_pending", "pages_per_host"}
PAGES_FIELDS = COMMON | {"batch", "pages"}
QUEUE_FIELDS = COMMON | {"source", "claim_queues", "lease_hours"}
# A Surya plan (#968) keeps usnm_surya topped up from a quality campaign's staged pages: it has
# no page list, manifest or scan push, and takes nothing off the OCR work queues.
SURYA_FIELDS = {"schema_version", "env", "plan", "app", "surya", "low_watermark", "high_watermark"}
SURYA_OPTIONAL = {"step_command", "server_status_url"}
SURYA_REQUIRED = {"campaign", "quality_campaign", "engine_image", "engine_llama", "engine_weights"}
OPTIONAL_FIELDS = {
    "app", "platform", "resource", "cohort", "cohorts",
    "low_watermark", "high_watermark", "max_global_pending", "server_status_url", "step_command",
    "gold_onboarding", "pages_per_unit", "unit_pages_now", "bundle_app_version", "handoff_root", "native_hosts",
    "units_per_cpu", "native_spot_check", "spot_check", "pages_per_host_max",
    "page_deadline_secs", "scan_stage", "scan_in_place", "column_cut", "column_cut_app_version",
    "reread_list", "reread_list_sha256", "earlier_workers",
}
# The workers a plan may have, the present one and its `earlier_workers`, at most.
WORKERS_MAX = 8
# A re-read list (#2122) is at most this many bytes: one page key a line.
REREAD_LIST_MAX_BYTES = 4 << 20
# A plan's own page deadline: the CPU seconds the engine gets for one page (the job's
# `engine.timeout_secs`), passed to export as HANDOFF_TIMEOUT_SECS. Without it export keeps its
# default, PAGE_DEADLINE_DEFAULT. A plan may only raise it, to at most the most any job may
# have (`usnm-boinc`'s MAX_TIMEOUT_SECS): dense pages on a slow host run past the default.
PAGE_DEADLINE_DEFAULT = 1800
PAGE_DEADLINE_MAX = 3600
# The most units one host may hold (#2029). A plan's pages_per_host is at most 100 unless its
# config raises the ceiling with pages_per_host_max, which is itself at most 1,000 and at most
# the plan's max_pending.
PAGES_PER_HOST_MAX = 100
PAGES_PER_HOST_HARD_MAX = 1000
# OCR bundles (#1059): at most this many pages of one queue in one usnm_ocr workunit
# (crates/usnm-ocr-contract/src/boinc.rs, bundle::MAX_PAGES), 1 (a page alone) by default.
MAX_PAGES_PER_UNIT = 32
QUEUE_OF_REASON = {"user": "ocr-priority", "bulk": "ocr-bulk"}
# Gold onboarding (#901): each tick, when due, the controller runs the bridge's gold-onboard
# step (a gold unit for every untrusted host without one outstanding) and gold-promote (admit
# the hosts whose complete native evidence passes the scope's existing calibration), so a new
# host is calibrated before its first priority result is held at collection. Not part of the
# allocation: its settings stay out of the config digest.
GOLD_REQUIRED = {"campaign", "language", "profile", "engine_base"}
# `image`: the worker digest to onboard hosts onto, when it isn't the plan's own (#1687): a
# plan rotating onto a new worker first calibrates its hosts on it, still feeding the old one.
GOLD_OPTIONAL = {"engine_version", "max_hosts", "interval_minutes", "image"}
GOLD_DEFAULT_INTERVAL_MINUTES = 60
# While results are held at collection, a scope's wait is cut to at most this. An hour, not ten
# minutes: a gold run takes about 12 minutes in the BOINC server container, so a shorter wait ran it on every tick and
# kept ticks past controller_tick's 15-minute limit. Held results from hosts gold can't calibrate
# never clear, so the shorter wait never ended.
GOLD_HELD_INTERVAL_SECONDS = 60 * 60
GOLD_STEPS = ("gold-onboard", "gold-promote")
GOLD_SKIPPED_AT_CAP = "skipped: global safety cap"
QUEUES = ("ocr-bulk", "ocr-priority")
PAGE_KEY = re.compile(r"[A-Za-z0-9_-]+/[0-9]{4}-[0-9]{2}-[0-9]{2}/ed-[0-9]+/seq-[0-9]+")
# The ed and seq of a page key as it is written: no leading zero (#2122).
CANONICAL_ED_SEQ = re.compile(r"/ed-(?:0|[1-9][0-9]*)/seq-(?:0|[1-9][0-9]*)$")


def _nonneg_int(value, maximum=MAX_GLOBAL_PENDING, message="invalid integer counter"):
    require(type(value) is int and 0 <= value <= maximum, message)
    return value


def _validate_status_url(url):
    require(isinstance(url, str) and len(url) <= 512, "invalid server_status_url")
    parsed = urllib.parse.urlsplit(url)
    require(parsed.scheme == "https" and bool(parsed.hostname) and
            parsed.username is None and parsed.password is None,
            "server_status_url must be credential-free https")
    return url


def normalize_cohort_apps(app):
    if not isinstance(app, str) or app not in SUPPORTED_COHORT_APPS:
        raise ConfigError(
            f"unsupported cohort app; Transport only dispatches {OCR_APP_NAME} (and, for a native "
            f"plan, {NATIVE_APP_NAME}) workunits"
        )
    return app


def _validate_native_plan(config):
    """A native OCR plan (#1780): queue-fed, single pages only, its `native_hosts` the only hosts
    its units may go to (none, by default: no units), or "trusted" (NATIVE_HOSTS_FROM_TRUST): every
    host the BOINC host's trust list admits for its build and languages that asked for work in
    the last day. Nothing that would make a unit any host could get. Every other plan names no
    native hosts."""
    native = config.get("app") == NATIVE_APP_NAME
    if not native:
        require("native_hosts" not in config, f"native_hosts is for {NATIVE_APP_NAME} plans")
        require("units_per_cpu" not in config, f"units_per_cpu is for {NATIVE_APP_NAME} plans")
        for spec in (config, *(config.get("cohorts") or {}).values()):
            normalize_cohort_platform(spec.get("platform", "all"), OCR_APP_NAME)
        for spec in (config.get("cohorts") or {}).values():
            require(spec.get("app", OCR_APP_NAME) == OCR_APP_NAME,
                    f"a {NATIVE_APP_NAME} cohort needs a {NATIVE_APP_NAME} plan")
        return
    require(type(config.get("units_per_cpu", 1)) is int and 1 <= config.get("units_per_cpu", 1) <= 16,
            "units_per_cpu: 1 to 16")
    hosts = config.get("native_hosts")
    require(hosts == NATIVE_HOSTS_FROM_TRUST or (
                isinstance(hosts, list) and len(hosts) <= MAX_NATIVE_HOSTS and
                all(type(host) is int and 1 <= host <= 9999999999 for host in hosts) and
                len(set(hosts)) == len(hosts)),
            f"a {NATIVE_APP_NAME} plan needs native_hosts, up to {MAX_NATIVE_HOSTS} distinct host ids "
            f"(an empty list sends nothing), or \"{NATIVE_HOSTS_FROM_TRUST}\"")
    require(config.get("source") == "queue" and config.get("claim_languages"),
            f"a {NATIVE_APP_NAME} plan is queue-fed with claim_languages, the scopes its hosts are trusted for")
    # gold_onboarding is allowed (#1780): a native plan's gold-onboard is a native campaign for
    # every able host (GOLD_NATIVE), and trust stays the gate.
    for key in ("cohort", "cohorts", "bundle_app_version"):
        require(key not in config, f"a {NATIVE_APP_NAME} plan takes no {key}")
    require(max(config.get("pages_per_unit", {}).values(), default=1) == 1,
            f"a {NATIVE_APP_NAME} unit is one page")


def normalize_cohort_platform(platform, app=None):
    """A supported `platform`. With `app`, the plan's app, also one that app may name: "all", or
    for a native plan one of NATIVE_COHORT_PLATFORMS."""
    if not isinstance(platform, str) or platform not in SUPPORTED_COHORT_PLATFORMS or \
            (platform != "all" and app not in (None, NATIVE_APP_NAME)):
        raise ConfigError(
            f"unsupported cohort platform; {OCR_APP_NAME} queue accounting is application-scoped across all platforms"
            f" (a {NATIVE_APP_NAME} plan may name one of {', '.join(NATIVE_COHORT_PLATFORMS)})"
        )
    return platform


def native_in_progress_by_platform(snapshot):
    """{platform: usnm_ocr_native results in progress} from the inventory (#1971), or None from
    an inventory without the count."""
    counts = snapshot.get("native_in_progress_by_platform")
    if counts is None:
        return None
    require(isinstance(counts, dict) and len(counts) <= 32 and all(
        isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,254}", name)
        and type(n) is int and 0 <= n <= MAX_STATUS_COUNT
        for name, n in counts.items()), "invalid native platform inventory")
    return counts


def normalize_cohort_resource(resource):
    if not isinstance(resource, str) or resource not in SUPPORTED_COHORT_RESOURCES:
        raise ConfigError(
            f"unsupported cohort resource; {OCR_APP_NAME} queue accounting is CPU-only"
        )
    return resource


def pages_per_host_ceiling(config):
    return config.get("pages_per_host_max", PAGES_PER_HOST_MAX)


def _validate_cohort_spec(spec, pages_per_host_max=PAGES_PER_HOST_MAX):
    require(isinstance(spec, dict) and set(spec) <= {
        "app", "platform", "resource", "low_watermark", "high_watermark", "pages_per_host",
    }, "invalid cohort configuration")
    if "app" in spec:
        normalize_cohort_apps(spec["app"])
    if "platform" in spec:
        normalize_cohort_platform(spec["platform"])
    if "resource" in spec:
        normalize_cohort_resource(spec["resource"])
    if "pages_per_host" in spec:
        require(type(spec["pages_per_host"]) is int and
                1 <= spec["pages_per_host"] <= pages_per_host_max,
                "invalid cohort pages_per_host")
    if "high_watermark" in spec:
        require(type(spec["high_watermark"]) is int and 1 <= spec["high_watermark"] <= MAX_JOBS,
                "invalid cohort high_watermark")
    if "low_watermark" in spec:
        require(type(spec["low_watermark"]) is int and 0 <= spec["low_watermark"] <= MAX_JOBS,
                "invalid cohort low_watermark")
    if "low_watermark" in spec and "high_watermark" in spec:
        require(spec["low_watermark"] <= spec["high_watermark"],
                "low_watermark cannot exceed high_watermark")


def parse_zero_work_replies(raw):
    """Count zero-work ('No tasks sent') scheduler replies from an int, host list, or log text."""
    if raw is None:
        return 0
    if type(raw) is int:
        return _nonneg_int(raw, MAX_STATUS_COUNT, "invalid zero_work_requests count")
    if isinstance(raw, list):
        require(len(raw) <= MAX_JOBS, "oversized zero_work_hosts list")
        return len(raw)
    if isinstance(raw, str):
        require(len(raw) <= MAX_STATUS_BYTES, "oversized scheduler log")
        return len(ZERO_WORK_LINE.findall(raw))
    raise ValueError("invalid zero_work_requests input")


def parse_server_status(raw):
    """Parse per-app queue counts from BOINC server_status.php?xml=1 or structured status."""
    if isinstance(raw, (bytes, bytearray)):
        require(len(raw) <= MAX_STATUS_BYTES, "oversized BOINC status XML")
        try:
            text = bytes(raw).decode("utf-8")
        except UnicodeDecodeError as error:
            raise ValueError("invalid BOINC status encoding") from error
        return parse_server_status(text)
    if isinstance(raw, str):
        require(len(raw.encode("utf-8")) <= MAX_STATUS_BYTES, "oversized BOINC status payload")
        stripped = raw.strip()
        if stripped.startswith("{"):
            return parse_server_status(json.loads(stripped))
        upper = stripped.upper()
        require("<!DOCTYPE" not in upper and "<!ENTITY" not in upper, "unsafe BOINC status XML")
        try:
            root = ET.fromstring(stripped)
        except ET.ParseError as error:
            raise ValueError("invalid BOINC status XML") from error
        require(root.tag == "server_status", "expected server_status XML root")
        database = root.find("database_file_states")
        container = database if database is not None else root

        def xml_int(element, tag, required=True):
            value = element.findtext(tag)
            if value is None:
                require(not required, f"missing BOINC status <{tag}>")
                return None
            require(value.isascii() and value.isdecimal(), f"invalid BOINC status <{tag}>")
            return _nonneg_int(int(value), MAX_STATUS_COUNT, f"out-of-range BOINC status <{tag}>")

        apps_nodes = container.findall("tasks_by_app/app")
        if not apps_nodes and container is not root:
            apps_nodes = root.findall(".//tasks_by_app/app")
        require(len(apps_nodes) <= 100, "oversized BOINC app inventory")
        apps = {}
        for app_node in apps_nodes:
            name = app_node.findtext("name", "")
            require(APP_NAME.fullmatch(name) and name not in apps, "invalid/duplicate BOINC app")
            unsent = xml_int(app_node, "unsent")
            in_progress = xml_int(app_node, "in_progress")
            apps[name] = {
                "unsent": unsent,
                "in_progress": in_progress,
                "runnable": unsent + in_progress,
            }
        ready = xml_int(container, "results_ready_to_send", required=False)
        in_prog = xml_int(container, "results_in_progress", required=False)
        zero_work = xml_int(container, "zero_work_requests", required=False)
        if zero_work is None:
            zero_work = xml_int(container, "no_tasks_sent", required=False) or 0
        return {
            "apps": apps,
            "results_ready_to_send": sum(a["unsent"] for a in apps.values()) if ready is None else ready,
            "results_in_progress": sum(a["in_progress"] for a in apps.values()) if in_prog is None else in_prog,
            "zero_work_requests": zero_work,
            "cohorts": {},
        }
    require(isinstance(raw, dict), "invalid server_status payload")
    raw_apps = raw.get("apps")
    if raw_apps is None:
        raw_apps = raw.get("tasks_by_app")
    if raw_apps is None:
        reserved_keys = {
            "results_ready_to_send", "results_in_progress", "zero_work_requests",
            "no_tasks_sent", "zero_work_hosts", "scheduler_log", "cohorts",
        }
        raw_apps = {k: v for k, v in raw.items() if k not in reserved_keys and isinstance(v, dict)}
    apps = {}
    if isinstance(raw_apps, list):
        require(len(raw_apps) <= 100, "oversized BOINC app inventory")
        for item in raw_apps:
            require(isinstance(item, dict) and isinstance(item.get("name"), str), "invalid BOINC app item")
            name = item["name"]
            require(APP_NAME.fullmatch(name) and name not in apps, "invalid/duplicate BOINC app")
            require("unsent" in item and "in_progress" in item, "missing BOINC app queue counters")
            unsent = _nonneg_int(item["unsent"], MAX_STATUS_COUNT, "invalid app unsent count")
            in_progress = _nonneg_int(item["in_progress"], MAX_STATUS_COUNT,
                                      "invalid app in_progress count")
            apps[name] = {"unsent": unsent, "in_progress": in_progress, "runnable": unsent + in_progress}
    elif isinstance(raw_apps, dict):
        require(len(raw_apps) <= 100, "oversized BOINC app inventory")
        for name, item in raw_apps.items():
            require(isinstance(name, str) and APP_NAME.fullmatch(name) and isinstance(item, dict),
                    "invalid BOINC app entry")
            require("unsent" in item and "in_progress" in item, "missing BOINC app queue counters")
            unsent = _nonneg_int(item["unsent"], MAX_STATUS_COUNT, "invalid app unsent count")
            in_progress = _nonneg_int(item["in_progress"], MAX_STATUS_COUNT,
                                      "invalid app in_progress count")
            apps[name] = {"unsent": unsent, "in_progress": in_progress, "runnable": unsent + in_progress}
    else:
        raise ValueError("invalid BOINC apps structure")
    ready = raw.get("results_ready_to_send")
    in_prog = raw.get("results_in_progress")
    zero_work = parse_zero_work_replies(
        raw.get("zero_work_requests")
        if "zero_work_requests" in raw
        else raw.get("no_tasks_sent", raw.get("zero_work_hosts", raw.get("scheduler_log")))
    )
    cohorts = raw.get("cohorts") or {}
    require(isinstance(cohorts, dict) and len(cohorts) <= 32, "invalid status cohorts")
    return {
        "apps": apps,
        "results_ready_to_send": (sum(a["unsent"] for a in apps.values())
                                  if ready is None else _nonneg_int(ready, MAX_STATUS_COUNT)),
        "results_in_progress": (sum(a["in_progress"] for a in apps.values())
                                if in_prog is None else _nonneg_int(in_prog, MAX_STATUS_COUNT)),
        "zero_work_requests": zero_work,
        "cohorts": cohorts,
    }


parse_server_status_xml = parse_server_status


def _validate_commands(config, keys):
    for key in keys:
        if key not in config:
            continue
        command = config[key]
        require(isinstance(command, list) and command and
                all(isinstance(arg, str) and re.fullmatch(r"[A-Za-z0-9_/@=.:+-]+", arg)
                    for arg in command), f"{key} must be a trusted, literal argv prefix")


def _load_surya_config(config):
    require(SURYA_FIELDS <= set(config) <= (SURYA_FIELDS | SURYA_OPTIONAL)
            and config["schema_version"] == 1, "invalid surya config fields/version")
    for key, pattern in (("env", r"[a-z][a-z0-9-]{0,30}"), ("plan", r"[A-Za-z0-9-]{1,64}")):
        require(isinstance(config[key], str) and re.fullmatch(pattern, config[key]), f"invalid {key}")
    # Both marks are required: the tick tops the queue up to the high one.
    _validate_cohort_spec({k: config[k] for k in ("low_watermark", "high_watermark")})
    surya = config["surya"]
    require(isinstance(surya, dict) and SURYA_REQUIRED <= set(surya) <= (SURYA_REQUIRED | set(SURYA_DEFAULTS)),
            "invalid surya fields")
    for key in ("campaign", "quality_campaign"):
        require(isinstance(surya[key], str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,40}", surya[key]),
                f"invalid surya {key}")
    for key in ("engine_image", "engine_llama", "engine_weights"):
        require(isinstance(surya[key], str) and re.fullmatch(r"sha256:[0-9a-f]{64}", surya[key]),
                f"invalid surya {key}")
    for key, low, high in (("timeout_secs", 60, 14400), ("stage_pages", 1, 500), ("submit_units", 1, 2000)):
        if key in surya:
            require(type(surya[key]) is int and low <= surya[key] <= high, f"invalid surya {key}")
    if "server_status_url" in config:
        _validate_status_url(config["server_status_url"])
    _validate_commands(config, ("step_command",))
    return config


def _validate_gold_onboarding(entries):
    require(isinstance(entries, list) and 1 <= len(entries) <= 4, "gold_onboarding is a list of 1 to 4 scopes")
    seen = set()
    for entry in entries:
        require(isinstance(entry, dict) and GOLD_REQUIRED <= set(entry) <= (GOLD_REQUIRED | GOLD_OPTIONAL),
                "invalid gold_onboarding fields")
        for key, pattern in (("campaign", r"[a-z0-9][a-z0-9-]{0,40}"), ("language", r"[a-z]{3}"),
                             ("profile", r"[A-Za-z0-9_+-]{1,64}"),
                             # The worker's TESSERACT_IMAGE as the gold reports record it: a bare
                             # digest (what calibration and bridge-job use) or name@digest.
                             ("engine_base", r"(?:[A-Za-z0-9._/:-]{1,180}@)?sha256:[0-9a-f]{64}"),
                             ("engine_version", r"[0-9]{1,3}(\.[0-9]{1,3}){1,3}"),
                             # A pinned worker digest, as the plan's own `image`.
                             ("image", r"sha256:[0-9a-f]{64}")):
            if key in entry:
                require(isinstance(entry[key], str) and re.fullmatch(pattern, entry[key]),
                        f"invalid gold_onboarding {key}")
        for key, low, high in (("max_hosts", 1, 100), ("interval_minutes", 10, 1440)):
            if key in entry:
                require(type(entry[key]) is int and low <= entry[key] <= high,
                        f"gold_onboarding {key} is {low} to {high}")
        scope = (entry["language"], entry["profile"])
        require(scope not in seen, "one gold_onboarding entry per language and profile")
        seen.add(scope)


def _validate_earlier_workers(config):
    """`earlier_workers` lists the workers the plan has had, the one it began with first: each an
    engine image and the usnm_ocr version that carries it. The plan's present worker may be among
    them, after going back to an earlier one, and then has the version it had. Only a plan that
    sends bundles pins its units, and a version carries one image, so no unit mixes two."""
    workers = config["earlier_workers"]
    require("bundle_app_version" in config
            and any(size > 1 for size in config.get("pages_per_unit", {}).values())
            and isinstance(workers, list) and workers,
            "earlier_workers lists the workers of a plan that sends bundles")
    for worker in workers:
        require(isinstance(worker, dict) and set(worker) == {"image", "bundle_app_version"}
                and isinstance(worker["image"], str)
                and re.fullmatch(r"sha256:[0-9a-f]{64}", worker["image"])
                and type(worker["bundle_app_version"]) is int
                and 1 <= worker["bundle_app_version"] <= 999999999,
                "an earlier worker is an image and its bundle_app_version")
    pins = {worker["image"]: worker["bundle_app_version"] for worker in workers}
    require(len(pins) == len(workers), "earlier_workers names an image twice")
    require(pins.get(config["image"], config["bundle_app_version"]) == config["bundle_app_version"],
            "the plan's image is among earlier_workers with another bundle_app_version")
    pins[config["image"]] = config["bundle_app_version"]
    # With the present one, so that going back, which lists it too, always stays possible.
    require(len(pins) <= WORKERS_MAX,
            f"earlier_workers and the present worker are more than {WORKERS_MAX} workers")
    require(len(set(pins.values())) == len(pins), "earlier_workers has two images with one bundle_app_version")


def worker_pins(config):
    """The images the plan's own jobs may have, each with the version its units are pinned to."""
    pins = {worker["image"]: worker["bundle_app_version"] for worker in config.get("earlier_workers", ())}
    return {**pins, config.get("image"): config.get("bundle_app_version")}


def load_config(path):
    config = json.loads(path.read_text())
    if isinstance(config, dict) and config.get("app") == SURYA_APP_NAME:
        return _load_surya_config(config)
    queue = config.get("source") == "queue"
    required = QUEUE_FIELDS if queue else PAGES_FIELDS
    optional = OPTIONAL_FIELDS | ({"claim_languages", "retire_settled"} if queue else set())
    require(required <= set(config) <= (required | optional) and config["schema_version"] == 1,
            "invalid config fields/version")
    for key, pattern in (
        ("env", r"[a-z][a-z0-9-]{0,30}"), ("account", r"[a-z0-9]{3,24}"),
        ("plan", r"[A-Za-z0-9-]{1,64}"),
        ("image", r"sha256:[0-9a-f]{64}"),
        ("manifest", r"[A-Za-z0-9][A-Za-z0-9._/-]*"),
        ("scans_root", r"/[A-Za-z0-9_./-]+"), ("manifests_root", r"/[A-Za-z0-9_./-]+"),
    ):
        require(isinstance(config[key], str) and re.fullmatch(pattern, config[key])
                and ".." not in config[key], f"invalid {key}")
    require(not config["manifest"].startswith("/") and
            config["manifest"].endswith("/manifest.parquet"), "invalid manifest snapshot path")
    for key, maximum in (("batch_size", MAX_TICK_PAGES), ("max_pending", MAX_JOBS)):
        require(type(config[key]) is int and 1 <= config[key] <= maximum, f"invalid {key}")
    if "pages_per_host_max" in config:
        ceiling = config["pages_per_host_max"]
        require(type(ceiling) is int and
                PAGES_PER_HOST_MAX <= ceiling <= min(PAGES_PER_HOST_HARD_MAX, config["max_pending"]),
                f"pages_per_host_max: {PAGES_PER_HOST_MAX} to {PAGES_PER_HOST_HARD_MAX}, "
                "at most max_pending")
    ceiling = pages_per_host_ceiling(config)
    require(type(config["pages_per_host"]) is int and 1 <= config["pages_per_host"] <= ceiling,
            "invalid pages_per_host")
    if "page_deadline_secs" in config:
        deadline = config["page_deadline_secs"]
        require(type(deadline) is int and PAGE_DEADLINE_DEFAULT <= deadline <= PAGE_DEADLINE_MAX,
                f"page_deadline_secs: {PAGE_DEADLINE_DEFAULT} to {PAGE_DEADLINE_MAX}")
    if "app" in config or "platform" in config or "resource" in config or \
            "low_watermark" in config or "high_watermark" in config:
        _validate_cohort_spec({
            k: config[k] for k in ("app", "platform", "resource", "low_watermark", "high_watermark")
            if k in config
        })
    if "cohort" in config:
        require(isinstance(config["cohort"], str) and
                re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", config["cohort"]), "invalid cohort")
    if "cohorts" in config:
        require(isinstance(config["cohorts"], dict) and 1 <= len(config["cohorts"]) <= 32,
                "invalid cohorts")
        for cohort_key, cohort_spec in config["cohorts"].items():
            require(isinstance(cohort_key, str) and
                    re.fullmatch(r"[A-Za-z0-9_.:-]{1,96}", cohort_key), "invalid cohort key")
            _validate_cohort_spec(cohort_spec, ceiling)
    if "max_global_pending" in config:
        require(type(config["max_global_pending"]) is int and
                1 <= config["max_global_pending"] <= MAX_GLOBAL_PENDING, "invalid max_global_pending")
    if "server_status_url" in config:
        _validate_status_url(config["server_status_url"])
    _validate_commands(config, ("push_command", "step_command"))
    if "handoff_root" in config:
        require(queue and isinstance(config["handoff_root"], str) and
                re.fullmatch(r"/[A-Za-z0-9_./-]+", config["handoff_root"]) and
                ".." not in config["handoff_root"] and config["handoff_root"] != "/",
                "local handoff_root requires a queue plan and an absolute directory")
    if "scan_stage" in config:
        # The BOINC host's staging tree (onprem-step.sh, USNM_BOINC_SCAN_STAGE) as a directory
        # on the controller: a queue-fed page's scan is copied there, not sent over ssh.
        require(queue and isinstance(config["scan_stage"], str) and
                re.fullmatch(r"/[A-Za-z0-9_./-]+", config["scan_stage"]) and
                ".." not in config["scan_stage"] and config["scan_stage"] != "/",
                "scan_stage requires a queue plan and an absolute directory")
    if "scan_in_place" in config:
        # The scan directories the BOINC host's kept-scans file lists, as directories on the
        # controller: a scan in one of them is read there and not staged (#2653).
        roots = config["scan_in_place"]
        require("scan_stage" in config and isinstance(roots, list) and 1 <= len(roots) <= 8 and
                all(isinstance(root, str) and re.fullmatch(r"/[A-Za-z0-9_./-]+", root) and
                    ".." not in root and root.strip("/.") for root in roots),
                "scan_in_place requires scan_stage and is a list of 1 to 8 absolute directories")
    if "gold_onboarding" in config:
        _validate_gold_onboarding(config["gold_onboarding"])
    if "column_cut" in config:
        # Every page job reads its page in column strips cut at its gutters (#2467), passed to
        # export as HANDOFF_COLUMN_CUT. Allocation: it changes what the plan reads. Only `true`
        # (leave the key out for off), and a queue-fed plan names its languages, since a page
        # routed to another engine than Tesseract fails the export.
        require(config["column_cut"] is True, "column_cut is true or left out")
        require(not queue or bool(config.get("claim_languages")),
                "a queue-fed column_cut plan names its claim_languages")
        # The native worker refuses the cut: its CPU limit is per engine process, one per strip.
        require(config.get("app") != NATIVE_APP_NAME,
                f"column_cut is not for {NATIVE_APP_NAME} plans")
        # A worker older than the field refuses the job, and a single-page unit is not pinned:
        # the plan names the first usnm_ocr version whose worker reads it, and submits nothing
        # while the scheduler could send an older one (column_cut_version_problem).
        version = config.get("column_cut_app_version")
        require(type(version) is int and 1 <= version <= 999999999,
                "a column_cut plan needs column_cut_app_version, the first usnm_ocr version_num "
                "whose worker reads engine.column_cut")
    else:
        require("column_cut_app_version" not in config, "column_cut_app_version goes with column_cut")
    if "reread_list" in config or "reread_list_sha256" in config:
        # A pinned re-read list (#2122): pages to read again with the cut although another plan
        # read them whole. `reread_list` is where the file is (not allocation);
        # `reread_list_sha256` pins its bytes (allocation). A listed page's journals of other
        # plans without the cut don't make it theirs (owned_records), and each export marks the
        # listed pages it exports (HANDOFF_REREAD_PAGES), so the release serves their reads.
        # Queue-fed only: the pages come back as messages queued again by hand, while a fixed
        # page list reserves its pages in the ledger, which refuses a page with prior OCR work.
        require(config.get("column_cut") is True, "a re-read list is for a column_cut plan")
        require(queue, "a re-read list is for a queue-fed plan")
        config["reread_pages"] = load_reread_list(config.get("reread_list"), config.get("reread_list_sha256"))
    _validate_native_plan(config)
    _validate_native_spot(config)
    _validate_container_spot(config)
    if "pages_per_unit" in config:
        units = config["pages_per_unit"]
        require(isinstance(units, dict) and units and set(units) <= set(QUEUES) and
                all(type(n) is int and 1 <= n <= MAX_PAGES_PER_UNIT for n in units.values()),
                f"pages_per_unit maps ocr-bulk and/or ocr-priority to 1 to {MAX_PAGES_PER_UNIT}")
    if "unit_pages_now" in config:
        now_sizes, planned = config["unit_pages_now"], config.get("pages_per_unit", {})
        require(isinstance(now_sizes, dict) and now_sizes and
                all(type(n) is int and 1 <= n <= MAX_PAGES_PER_UNIT for n in now_sizes.values()) and
                all(planned.get(name, 1) > 1 for name in now_sizes),
                f"unit_pages_now maps a queue the plan already bundles to 1 to {MAX_PAGES_PER_UNIT}")
    if "bundle_app_version" in config:
        require(type(config["bundle_app_version"]) is int and
                1 <= config["bundle_app_version"] <= 999999999, "invalid bundle_app_version")
    require(max(config.get("pages_per_unit", {}).values(), default=1) == 1 or
            "bundle_app_version" in config,
            "bundles need bundle_app_version, the usnm_ocr version_num whose worker reads them")
    if "earlier_workers" in config:
        _validate_earlier_workers(config)
    if queue:
        # BOINC is a second consumer of the work queues, beside the on-prem nodes
        # (docs/boinc/server/batch-scheduler.md#queue-fed-work). The page list is whatever it claims.
        require(config["source"] == "queue", "invalid source")
        queues = config["claim_queues"]
        require(isinstance(queues, list) and queues and len(set(queues)) == len(queues)
                and all(q in QUEUES for q in queues), "claim_queues is ocr-bulk and/or ocr-priority")
        require(type(config["lease_hours"]) is int and 1 <= config["lease_hours"] <= 168,
                "lease_hours is 1 to 168")
        # Optional: only pages in these source languages, the trust calibration's scope (#866).
        languages = config.get("claim_languages")
        require(languages is None or (
            isinstance(languages, list) and languages and len(set(languages)) == len(languages)
            and all(isinstance(l, str) and re.fullmatch(r"[a-z]{3}", l) for l in languages)),
            "claim_languages is a non-empty list of three-letter codes")
        # Optional: retire settled claims (stale-claim design, 13 Dec 2026). Off unless set.
        require(config.get("retire_settled", "off") in RETIRE_MODES,
                "retire_settled is off, dry-run or confirm")
        config["pages"] = []
        return config
    for key, pattern in (("batch", r"[a-z]{2,10}_[A-Za-z0-9_]+"),):
        require(isinstance(config[key], str) and re.fullmatch(pattern, config[key])
                and ".." not in config[key], f"invalid {key}")
    require(len(config["batch"]) <= 128 and not re.search(r"_ver[0-9]+$", config["batch"]),
            "batch must be an unversioned base batch of at most 128 bytes")
    require(isinstance(config["pages"], list) and 1 <= len(config["pages"]) <= MAX_JOBS,
            f"allocate 1-{MAX_JOBS} explicit pages")
    seen = set()
    for page in config["pages"]:
        require(set(page) == {"page", "scan"}, "invalid page fields")
        require(isinstance(page["page"], str) and PAGE_KEY.fullmatch(page["page"]),
                "invalid page key")
        require(page["page"] not in seen, "duplicate page allocation")
        seen.add(page["page"])
        scan = page["scan"]
        require(isinstance(scan, str) and re.fullmatch(r"/[A-Za-z0-9_./-]+", scan)
                and ".." not in scan and scan.startswith(config["scans_root"].rstrip("/") + "/keep/")
                and scan.endswith((".jp2", ".jpg", ".jpeg", ".png")), "invalid cached scan path")
    return config


def is_rust_page_key(key):
    """Whether usnm-core's PageKey reads `key`, a PAGE_KEY: an LCCN of 1-16 lowercase ASCII
    letters or digits, a calendar date, and an edition and sequence in 1-65535."""
    lccn, day, ed, seq = key.split("/")
    if not (1 <= len(lccn) <= 16 and re.fullmatch(r"[a-z0-9]+", lccn)):
        return False
    try:
        datetime.date.fromisoformat(day)
    except ValueError:
        return False
    return all(1 <= int(n) <= 65535 for n in (ed[3:], seq[4:]))


def load_reread_list(path, sha256):
    """The page keys of a pinned re-read list (#2122): the file at the absolute `path`, at most
    REREAD_LIST_MAX_BYTES, whose sha256 is `sha256`, holding one page key a line, none twice."""
    require(isinstance(path, str) and re.fullmatch(r"/[A-Za-z0-9_./-]+", path) and ".." not in path,
            "reread_list is the list file's absolute path")
    require(isinstance(sha256, str) and ID.fullmatch(sha256),
            "reread_list_sha256 is the list's sha256, 64 lowercase hex digits")
    try:
        with open(path, "rb") as f:
            data = f.read(REREAD_LIST_MAX_BYTES + 1)
    except OSError as error:
        raise ValueError(f"can't read the re-read list: {error}") from None
    require(len(data) <= REREAD_LIST_MAX_BYTES, f"the re-read list is at most {REREAD_LIST_MAX_BYTES} bytes")
    require(hashlib.sha256(data).hexdigest() == sha256, "the re-read list does not hash to reread_list_sha256")
    pages = set()
    for line in data.decode("utf-8").splitlines():
        require(PAGE_KEY.fullmatch(line) is not None, "the re-read list holds one page key a line")
        # Canonical keys only, as the export reads them: a zero-padded ed-01 or seq-007 names
        # no page the plan journals, so the plan would read past nothing.
        require(CANONICAL_ED_SEQ.search(line) is not None,
                "the re-read list holds canonical page keys (no zero-padded ed or seq)")
        require(is_rust_page_key(line), "the re-read list holds page keys the export reads: a lowercase "
                "LCCN of at most 16 bytes, a real date, and ed and seq in 1-65535")
        require(line not in pages, "the re-read list names a page twice")
        pages.add(line)
    require(pages, "the re-read list is empty")
    return frozenset(pages)


# Not allocation: turning these on or changing them needs no migration. A native plan's hosts
# (#1780) are widened one at a time, by hand. pages_per_host_max (#2029) only bounds what
# pages_per_host may be, and pages_per_host is allocation. page_deadline_secs is the deadline of
# the pages exported from now on: a page the plan journaled already keeps its own (#1159).
# scan_stage is how a scan reaches the BOINC host's staging tree, which holds the same files
# under the same names either way, and scan_in_place is which of them are read where the fetcher
# put them instead. reread_list is where the re-read list is: its sha256 pins
# what it holds, and reread_pages is load_config's reading of it. unit_pages_now is the size of
# the units made from now on: units already sent keep theirs, and admission counts pages.
# earlier_workers lets a plan change its worker: the digest keeps the worker it began with, so the
# state, the archive's batches and the journals made before stay the plan's.
UNALLOCATED = ("gold_onboarding", "native_hosts", "native_spot_check", "spot_check",
               "pages_per_host_max", "page_deadline_secs", "scan_stage", "scan_in_place", "retire_settled",
               "reread_list", "reread_pages", "unit_pages_now", "earlier_workers")


def digest(config):
    if config.get("earlier_workers"):
        config = {**config, **config["earlier_workers"][0]}
    allocation = {key: value for key, value in config.items() if key not in UNALLOCATED}
    return hashlib.sha256(json.dumps(allocation, sort_keys=True).encode()).hexdigest()


def save(path, state):
    staging = path.with_suffix(".new")
    with staging.open("w") as out:
        json.dump(state, out, sort_keys=True)
        out.write("\n")
        out.flush()
        os.fsync(out.fileno())
    os.replace(staging, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class Timings:
    """Where a tick's time goes (#902): wall and CPU seconds for each phase (inventory,
    journals, collect, claim, push, export, submit, ...) and for each kind of command the
    transport runs (one bridge or hand-off step, one storage call, one scan push), with how
    many ran and how many failed. CPU counts this process and the commands it waited for,
    such as the az CLI under each step. Each phase is reported as it ends, so a long tick
    shows its progress in the journal before its summary line."""

    def __init__(self, report=None, clock=time.monotonic, cpu=None):
        self.report = report
        self.clock = clock
        self.cpu = cpu or (lambda: sum(os.times()[:4]))
        self.started = clock()
        self.cpu_started = self.cpu()
        self.phases = {}
        self.commands = {}
        self.execution_routes = {}
        self.scan_pages = {}
        self.current = None

    @staticmethod
    def _add(table, key, seconds, cpu, ok):
        entry = table.setdefault(key, {"count": 0, "failed": 0, "seconds": 0.0, "cpu_seconds": 0.0})
        entry["count"] += 1
        entry["failed"] += not ok
        entry["seconds"] = round(entry["seconds"] + seconds, 3)
        entry["cpu_seconds"] = round(entry["cpu_seconds"] + cpu, 3)

    @contextlib.contextmanager
    def phase(self, name):
        if self.current is not None:
            # Inside another phase (collect_batch calling collect): that one holds the time.
            yield
            return
        self.current = name
        start, cpu = self.clock(), self.cpu()
        ran = sum(entry["count"] for entry in self.commands.values())
        ok = False
        try:
            yield
            ok = True
        finally:
            self.current = None
            seconds, cpu = self.clock() - start, self.cpu() - cpu
            self._add(self.phases, name, seconds, cpu, ok)
            if self.report:
                try:
                    self.report({
                        "event": "boinc_batch_phase", "schema_version": 1, "at": int(time.time()),
                        "phase": name, "ok": ok, "seconds": round(seconds, 3),
                        "cpu_seconds": round(cpu, 3),
                        "commands": sum(entry["count"] for entry in self.commands.values()) - ran,
                    })
                except (OSError, ValueError):
                    # A closed or broken log stream never stops a tick or strands its lease.
                    pass

    def command(self, key, seconds, cpu, ok, execution_route=None):
        self._add(self.commands, key, seconds, cpu, ok)
        if execution_route is not None:
            self._add(self.execution_routes, execution_route, seconds, cpu, ok)

    def summary(self):
        tick_seconds = self.clock() - self.started
        # What no phase holds: the controller's own work between steps (reading and writing
        # state, planning, sorting). A phase still open when this is read is not yet counted.
        phased = sum(entry["seconds"] for entry in self.phases.values())
        return {
            "tick_seconds": round(tick_seconds, 3),
            "unphased_seconds": round(max(0.0, tick_seconds - phased), 3),
            "cpu_seconds": round(self.cpu() - self.cpu_started, 3),
            "phases": copy.deepcopy(self.phases),
            "commands": copy.deepcopy(self.commands),
            "execution_routes": copy.deepcopy(self.execution_routes),
            "scan_pages": copy.deepcopy(self.scan_pages),
        }


def timed(phase):
    """Run a Transport method as one phase of its Timings."""
    def wrap(method):
        @functools.wraps(method)
        def run(self, *args, **kwargs):
            with self.timings.phase(phase):
                return method(self, *args, **kwargs)
        return run
    return wrap


def refill_needs_admission(config, refill_worker):
    """Whether the tick takes the admission lock for its refill part. With a refill worker it claims,
    exports and submits nothing, and the worker stands still while the tick holds the lock and reads
    the inventory and journals again (about 10 minutes on 29 Dec 2026). Only spot replays still
    need it then. Gold onboarding takes the lock for itself, earlier in the tick."""
    return refill_worker is None or NATIVE_SPOT_KEY in config or CONTAINER_SPOT_KEY in config


def acquire_admission(admission, transport):
    """Take the admission lock as the tick's `admission_wait` phase, so the time a plan spends
    behind another plan's refill shows in the tick's timings and as a phase line when it ends."""
    timings = getattr(transport, "timings", None)
    with timings.phase("admission_wait") if timings is not None else contextlib.nullcontext():
        return admission.acquire()


class Terminated(BaseException):
    """SIGTERM reached the tick (a unit stop, a timer's timeout, a shutdown). Not an Exception, so
    no step's own error handling takes it for a failed step and carries on: it unwinds the tick
    like Ctrl-C does, and the locks are released on the way out (#1698)."""


# SIGTERM while the controller lease is being given back: `deferred` counts the teardowns under
# way, `pending` says a SIGTERM arrived during one and has not been raised yet. `received` says
# one arrived at all during this run, whatever became of the exception: an error raised while
# the tick unwinds can take the place of Terminated, and the tick still ends as terminated.
SIGTERM_STATE = {"deferred": 0, "pending": False, "received": False}


@contextlib.contextmanager
def terminated_on_sigterm():
    """Raise Terminated in the main thread on the first SIGTERM, and ignore the later ones so the
    release of the locks is not cut short. A first SIGTERM that arrives while the release itself
    runs (sigterm_deferred) is held until the release has ended. The earlier handler is restored
    on the way out. Off the main thread, where no handler can be set, this does nothing."""
    SIGTERM_STATE.update(deferred=0, pending=False, received=False)
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def handler(signum, frame):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        SIGTERM_STATE["received"] = True
        if SIGTERM_STATE["deferred"]:
            SIGTERM_STATE["pending"] = True
            return
        raise Terminated()

    earlier = signal.signal(signal.SIGTERM, handler)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, earlier)
        SIGTERM_STATE.update(deferred=0, pending=False, received=False)


@contextlib.contextmanager
def sigterm_deferred():
    """Hold a first SIGTERM back while the body runs: the release of the controller lease, which
    an exception raised in the middle would leave half done with nothing to retry it (#1698).
    When the body has ended normally, a SIGTERM held back is raised as Terminated. When the body
    failed, its own error goes on and run_main() still reports the termination."""
    SIGTERM_STATE["deferred"] += 1
    try:
        yield
    finally:
        SIGTERM_STATE["deferred"] -= 1
        held = SIGTERM_STATE["pending"] and not SIGTERM_STATE["deferred"]
        if held:
            SIGTERM_STATE["pending"] = False
    if held:
        raise Terminated()


class StepLockTimeout(RuntimeError):
    """A step that never started: the BOINC host's step lock stayed held for the whole lock wait
    (`onprem-step.sh` refused before running anything)."""


# Steps that take the host's shared step lock (usnm-boinc-step.lock), where a Qwen ship or collect
# holds it for 5 to 17 minutes. With --step-lock-wait-secs they ask for a longer wait than the
# host's own default (300 s), per step, so the other steps keep the host's setting.
# write-held-pages waits for the hand-off lock exclusively, and another plan's collect holds it
# shared for many minutes at --collect-parallel 4 (26-27 Nov 2026: native plans' ticks failed on
# the host's 100 s default every time main collected), so it waits as long as these do.
# spool-out and batch-inventory take the same hand-off lock shared, and another plan's renew or
# retire-settled holds it exclusively for a minute or more under load (14 Dec 2026: native ticks
# failed at inventory after the 100 s default), so they wait as long too.
# The hand-off collect step waits for that lock as well, and a collect step ahead of it holds the
# lock for as long as it runs: about 200 s for 100 jobs, but 876 s on slow storage (19 Dec 2026,
# when the next collect gave up after the 100 s default and failed the tick), so it waits as
# long too. The fence is checked again after the wait, so a wait that outlasts the controller's
# lock ends the step unrun.
# The other hand-off steps that write (claim, renew, export, release, retire-settled and
# dead-letter) wait for the same lock. On 27 Dec 2026 an archive's bridge step and the collect
# worker's inventory held it in turn for about 107 s: export gave up after the 100 s default and
# ended the round with nothing submitted, and retire-settled failed in the next one. The host's
# default can't be raised for them: it must stay under every step's --wait-mins, 2 minutes for the
# lock steps and read-object.
LONG_LOCK_STEPS = {("bridge", "submit-remote"), ("bridge", "gold-onboard"), ("bridge", "gold-promote"),
                   ("bridge", "spool-out"), ("bridge", "batch-inventory"),
                   ("handoff", "write-held-pages"), ("handoff", "collect"),
                   ("handoff", "claim"), ("handoff", "renew"), ("handoff", "export"), ("handoff", "release"),
                   ("handoff", "retire-settled"), ("handoff", "dead-letter")}
# The native spot-check step (#1919) is never one of them: it always asks for its plan's short
# wait (native_spot_check.lock_wait_secs), and a busy lock skips it for the tick.
NATIVE_SPOT_STEP = ("bridge", "native-spot")
# The container spot-check step (#1934) is run the same way: after submit, a short lock wait that
# skips the tick when the lock stays held, and a time budget of its own.
CONTAINER_SPOT_STEP = ("bridge", "container-spot")
MAX_STEP_LOCK_WAIT_SECS = 1200
# The round's own cleanups (retire_sweep and settle_claims) also run retire-settled, but a failure
# there is logged and the next round asks again, so they shorten --step-lock-wait-secs to this (at
# 0 the host's own wait applies, as for every step). On 27 Dec 2026 one waited 682 s behind another
# worker's slow spool-out, with the round's claims behind it.
CLEANUP_LOCK_WAIT_SECS = 60
# A renew step waits for the hand-off lock at its gate, and every later step waits behind it there.
# On 30 Dec 2026 one waited 343 s for the collect worker's inventory to end, and the refill's claim
# and export, which could have run beside that inventory, stood still for as long. So it gives up
# after this and the tick leaves its renewals to the next one, except those of claims near the end
# of their lease (renew_lock_wait). Like CLEANUP_LOCK_WAIT_SECS it only shortens
# --step-lock-wait-secs: without that flag the wait is the host's own setting.
RENEW_LOCK_WAIT_SECS = 150
# Plans that tick side by side (#1836, --plan-scope): the BOINC host's steps that take the plan's
# scope (onprem-step.sh PLAN_SCOPE). Its hand-off steps, spool-out and batch-inventory then share
# the host's hand-off lock with other plans' and take one of the plan's own; batch-inventory, renew,
# native-spot and container-spot write their report under scheduler/plans/<plan>/.
# read-journals carries the plan so the host's read can take other plans' moving journals as
# read (handoff_read.py --plan), as the REST read does (#2051); the host's onprem-step.sh and
# handoff_read.py must accept PLAN_SCOPE for it before a controller that sends it is rolled.
SCOPED_STEPS = frozenset({("handoff", step) for step in ("claim", "renew", "retire-settled", "release", "dead-letter", "collect",
                                                         "export", "read-journals")}
                         | {("bridge", step) for step in ("spool-out", "batch-inventory", "submit-remote",
                                                          "native-spot", "container-spot")})
PLAN_SCOPE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
# How long a scoped tick waits for the admission lock before it skips its claims, exports,
# submits and spot replays for this tick (--admission-wait-secs).
DEFAULT_ADMISSION_WAIT_SECS = 900
MAX_ADMISSION_WAIT_SECS = 3600
# A native plan retries a submit that only timed out on the step lock this many ticks in a row
# before it pauses like any other failed submit.
NATIVE_LOCK_RETRY_LIMIT = 6
# onprem-step.sh's take_lock ends both lines with the holders it knows of, in brackets.
LOCK_TIMEOUT_LINE = re.compile(
    r"error: another bridge step (still holds the lock after \d+s( \(.*\))?|is running on this host\b.*)")


SSH_NOTICE_LINE = re.compile(r"Warning: Permanently added .*|Connection to .* closed\.?")


def step_lock_timeout(returncode, stderr):
    """True when a failed step's stderr says only that onprem-step.sh gave up on the lock, before
    it started a container: that one line, alone or with ssh's own notices."""
    if returncode != 1 or not isinstance(stderr, str):
        return False
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    # Besides that line, only ssh's own notices: any other line (flock's "No locks available",
    # a step's output) means something else went wrong.
    others = [line for line in lines if not LOCK_TIMEOUT_LINE.fullmatch(line)]
    return (len(others) == len(lines) - 1
            and all(SSH_NOTICE_LINE.fullmatch(line) for line in others))


class ClaimFailed(RuntimeError):
    """The claim step failed after taking messages: `claims` are the ones it did take."""

    def __init__(self, message, claims):
        super().__init__(message)
        self.claims = claims


def log_event(event):
    """One JSON event line on stderr; a closed or broken stream never stops the tick."""
    try:
        print(json.dumps(event, sort_keys=True), file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


# What the job checks (docs/boinc/server/job-gate.md) say on a submit's stderr about one job or bundle.
JOB_GATE_LINE = re.compile(r"^\S+(?: [0-9a-f]{64})? (would be refused \(preview\)|refused, no workunit made and still reserved): (.*)$",
                           re.M)


def log_job_gate(label, stderr):
    """Log how many jobs the job checks refused, or in preview would refuse, by reason. The step passes
    either way, and a passed step's stderr is not kept."""
    counts = collections.Counter(
        ("preview" if verdict.startswith("would") else "refused", re.sub(r"[0-9a-f]{64}", "<id>", reason)[:300])
        for verdict, reason in JOB_GATE_LINE.findall(stderr or ""))
    if counts:
        log_event({"event": "boinc_batch_job_gate", "schema_version": 1, "step": label,
                   "reasons": [{"verdict": verdict, "reason": reason, "count": count}
                               for (verdict, reason), count in counts.most_common(20)],
                   "total": sum(counts.values())})


RFC3339 = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?(Z|[+-]\d{2}:\d{2})")


def rfc3339_seconds(value):
    """Unix seconds of an RFC 3339 time as claim pull writes it (2026-11-25T01:02:03.456789Z),
    or None for anything else."""
    if not isinstance(value, str) or not RFC3339.fullmatch(value):
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    head, _, rest = text.partition(".")
    if rest:
        # Python before 3.11 reads six fractional digits at most.
        digits = re.match(r"\d+", rest).group()
        text = f"{head}.{digits[:6].ljust(6, '0')}{rest[len(digits):]}"
    try:
        return datetime.datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def chunks(items, size=None):
    """`items` in order, in lists of at most `size` (STEP_IDS by default)."""
    size = STEP_IDS if size is None else size
    items = list(items)
    return [items[i:i + size] for i in range(0, len(items), size)]


def unit_steps(units):
    """Workunits (lists of job ids) in order, grouped so no group holds more than UNIT_STEP_IDS ids.
    A unit is never split: JOB_UNITS keeps each bundle whole."""
    groups, current, size = [], [], 0
    for unit in units:
        if current and size + len(unit) > UNIT_STEP_IDS:
            groups.append(current)
            current, size = [], 0
        current.append(unit)
        size += len(unit)
    if current:
        groups.append(current)
    return groups


# --onprem-handoff choices and the hand-off steps each one moves to the on-prem host. A claim's
# release and its lease renewal go with it: they take pages off, hold them and put them back.
# Most base batches one batched export execution takes (--batch-export): each is about half a
# minute of the hand-off job's 30-minute timeout.
EXPORT_BATCHES = 20
# Most base batches one execution takes with --export-together (#2387), where one export run
# takes them all. If that run fails the job exports each batch on its own, 3.6 s a batch
# (8 Dec 2026), so 300 batches take 18 of its 30 minutes. A 500-page slice comes
# in up to about 280 batches, and a second step for the last few took 20 s (29 Dec 2026).
EXPORT_TOGETHER_BATCHES = 300
# Most characters the lists of one export execution take: the whole command reaches the server
# as one string, which Linux limits to 128 KiB.
EXPORT_LIST_CHARS = 100_000
# Every bridge and hand-off step takes at most STEP_IDS pages, jobs or doc ids per execution.
# A tick may handle up to MAX_TICK_PAGES; the transport splits each list into steps of STEP_IDS.
STEP_IDS = 100
# Pages in one bundle submit step (JOB_UNITS): eight bundles of 32. The bridge creates up to
# USNM_SUBMIT_PARALLEL bundles at once, and a step of 100 pages gives it only three. The bridge
# job must accept as many ids (bridge-job.sh), so it is deployed before this scheduler is.
UNIT_STEP_IDS = 256
# --collect-budget-secs: the longest budget, and the flags its group-by-group collect needs.
MAX_COLLECT_BUDGET_SECS = 7200
COLLECT_BUDGET_NEEDS = "--collect-budget-secs needs --batch-spool-out and --batch-collect"
# A queue-fed plan's `retire_settled` (stale-claim design, 13 Dec 2026): `off` (the default)
# leaves settled claims as they were; `dry-run` runs the retire-settled step without its
# confirmation, which only reports; `confirm` writes the receipts and takes the newer messages.
RETIRE_MODES = ("off", "dry-run", "confirm")
# A claim the dry run found retirable, or refused, isn't asked about again for this long.
RETIRE_RECHECK_SECS = 86400
# Why a retire-settled step refuses a claim or a re-read (crates/usnm-boinc/src/claim.rs): a
# verdict on the page. Any other `why` is a storage or queue error, which the tick reports.
RETIRE_REFUSALS = re.compile(
    r"^job \S+ is not \S+'s$|^job \S+ is not published$|^job \S+ has no ledger row\b|^no journal for job "
    r"|^the ledger has no outcome for |^the ledger's latest outcome for \S+ is not an import"
    r"|^\S+ was queued again before its import\b|^its page's claim isn't retired in this run$"
    r"|^the ledger's latest reservation for \S+ is not this message's$"
    r"|^no claim for |^the claim for \S+ (is another claim|has ended)$"
    r"|^\S+'s latest reservation is a column-cut re-read "
    r"|^job \S+ is neither published nor ")
# A page whose newer message still comes back this long after it was first passed over counts in
# the tick's `ownership_conflicts`, until it hasn't been seen for the plan's lease and
# CLAIM_CONFLICT_SEEN_SECS more: a message passed over stays hidden for its whole lease, and
# then waits for a claim step to reach it.
CLAIM_CONFLICT_ALERT_SECS = 86400
CLAIM_CONFLICT_SEEN_SECS = 86400
CLAIM_CONFLICT_KEEP_SECS = 30 * 86400


def retire_failures(entries):
    """The error for a retire-settled summary's entries that failed rather than were refused, as
    a list of one, or an empty list."""
    failed = [str(entry.get("why")) for entry in entries
              if not entry.get("done") and not RETIRE_REFUSALS.search(str(entry.get("why")))]
    return [RuntimeError(f"retire-settled failed for {len(failed)} pages: {failed[0][:300]}")] if failed else []


def lasting_claim_conflicts(state, now, lease_hours):
    """How many pages have had a newer message passed over for a day and still do."""
    unseen = lease_hours * 3600 + CLAIM_CONFLICT_SEEN_SECS
    return sum(entry["last"] - entry["first"] >= CLAIM_CONFLICT_ALERT_SECS
               and now - entry["last"] < unseen
               for entry in state.get("claim_conflicts", {}).values())
# Claim and export steps take up to WIDE_STEP_IDS (29 Nov 2026): each execution costs its ssh,
# podman and start-up (15-20 s) whatever it takes, and these two dominate a tick's steps. The
# hand-off job and usnm-boinc accept as many (claim's CLAIM_MAX, export's HANDOFF_PAGES/SCANS/
# JOBS and its per-batch page list). An export of 500 pages runs about 8 minutes of the job's 30.
WIDE_STEP_IDS = 500
# A tick's claim goes on past a step that took fewer pages than it asked for when that step read
# a queue to its receive budget (the queue may hold usable pages further back: settled held pages
# and unusable ones are read past, not claimed), but starts no new step after this many seconds
# of claiming. 2,000 pages took 298 s on 25 Dec 2026, so 1200 s is room for MAX_TICK_PAGES with
# some to spare; at 300 s a tick never claimed much past 450 (29 Nov), whatever its refill cap.
CLAIM_SECONDS = 1200
# A claim step that found ocr-sync holding its lock took nothing. The tick asks again after this
# pause, with no hand-off lock held in between, until this many seconds of its claim have gone to
# waiting. A sync holds the lock for 5 to 8 minutes; before 26 Dec 2026 a tick that met one put
# off its whole export, 3,500 freshly claimed pages in the last case. A tick whose earlier steps
# took pages does not wait at all: on 28 Dec 2026 one held 4,500 pages for 12 minutes while BOINC
# had nothing queued.
SYNC_LOCK_PAUSE_SECONDS = 30
SYNC_LOCK_WAIT_SECONDS = 900
# The most of one such step that counts as waiting for the sync: claim pull's own wait (30 s)
# and the step's start-up. A longer step was waiting for the hand-off lock (--step-lock-wait-secs), and
# that part counts toward CLAIM_SECONDS instead.
SYNC_BUSY_STEP_SECONDS = 120
# The most a refill-first tick's collect takes after a claim that gave up on that lock. BOINC is
# short of work and got none, so the next tick should claim again soon: on 26 Dec 2026 a sync held
# the lock for 32 minutes, and the 30-minute collect after the claim put the next one off long past its release.
SYNC_BUSY_COLLECT_SECONDS = 300
# Held claims one renew step takes (#2146), unless --renew-batch says more. The step takes the
# BOINC host's hand-off lock on its own, so each one waits for every step in flight and holds the
# others up meanwhile: fewer, larger steps leave more of the lock to refill and collect.
RENEW_BATCH = STEP_IDS
# The most the renew step takes (handoff-job.sh and `usnm-boinc claim renew`).
MAX_RENEW_BATCH = 500
# Most characters one renew step's list takes. The step's settings reach podman in an env file, and
# podman refuses a file with a line of 64 KiB or more: the step would renew nothing.
RENEW_LIST_CHARS = 65_000
# A tick renews as many steps as its plan's held claims need (renew_quota): a claim is due once
# half its lease has gone, so every held claim must be renewed within that half-lease. With
# about 115,000 claims on 36-hour leases and one step a tick, about half the leases lapsed
# (13 Dec 2026). The quota spreads the held claims over the ticks expected in a quarter of the
# lease, measured from the time between this plan's ticks, so a slow or missed tick still
# leaves room before any lease ends.
# The tick interval assumed before a plan has a measured one, and the bounds on a measured one.
RENEW_DEFAULT_INTERVAL_SECS = 3600
RENEW_MIN_INTERVAL_SECS = 300
# Renew steps above which a tick logs that renewal is a large part of it. The quota itself has
# no cap: every held claim is renewed before its lease ends, however many steps that takes.
RENEW_LONG_TICK_STEPS = 200
# A claim whose renewal failed waits this long before it is tried again (#2146), so claims that
# keep failing can't take every tick's batch and leave the others to run out.
RENEW_RETRY_SECS = 900
# A failed job whose dead letter failed on its own waits this long before the next try, twice as
# long after each further failure, up to the maximum. A tick stops looking for the job at fault
# after DEAD_LETTER_FAILED_STEPS failed steps: finding one among STEP_IDS takes 8, and jobs due for
# another try take every second step. Once a step has failed, none starts after the tick's
# dead-letter steps have taken DEAD_LETTER_BUDGET_SECS, so slow failures can't hold up the refill.
# The same goes while jobs that failed before are due, since they go one step each.
DEAD_LETTER_RETRY_SECS = 900
DEAD_LETTER_RETRY_MAX_SECS = 6 * 3600
DEAD_LETTER_FAILED_STEPS = 16
DEAD_LETTER_BUDGET_SECS = 600
# onprem-step.sh's last line for a step whose container ran and ended by itself with an error. A
# step refused before its launch, a lost ssh connection and a timeout don't have it. Nor does a
# container podman could not start (125 to 127) or that a signal ended (above 128) count. The Azure
# job route never has it: an execution that `ended Failed` may never have started its container, so
# a dead letter that fails there stops the tick.
STEP_ENDED_LINE = re.compile(r"^error: \S+ ended with status (\d+); its log is in ", re.M)
# The private receipts of dead letters that failed, one per job, the newest of them kept.
DEAD_LETTER_RECEIPTS = "dead-letter-failures"
DEAD_LETTER_RECEIPTS_KEPT = 50
# Each plan's list of pages whose held result is settled (archived_held, its own and the
# --check-state-dir plans'), each with its job's message sha256, as <prefix><plan>.<NNNN>.json: the claim
# step reads every plan's list and deletes such a message when it comes back instead of claiming
# it again (usnm-boinc claim::HELD_PAGES_PREFIX). One file per plan, so no plan's list replaces
# another's.
HELD_PAGES_PREFIX = "scheduler/held-pages/"
# Pages in one part of a plan's held-pages list: about 7 MB, well inside the reader's 64 MiB a
# part, so the 200,000 archived pages of each of several plans never make a part it refuses.
HELD_PAGES_PER_PART = 50000
# 2000 (8 Dec 2026): a tick costs about 4 minutes whatever it refills (inventory, journals,
# collect, the claim's start-up and the wait for the next tick) and about 0.32 s a page on top
# (push, export, submit; 1000 (29 Nov) was set at about 2 s a page). 2000 pages make a tick of
# about 15 minutes: under tick_trend's 22-minute median and well inside controller_tick's hour
# for a running tick. A tick's fixed cost is then a fifth of it, not a third.
# 6000 (25 Dec 2026): a tick now also waits for the admission lock and archive runs, and collects
# up to its --collect-budget-secs. One 2000-page tick took 69 minutes and published 848 jobs,
# about what the hosts returned in that time, so the queue stayed empty. A larger refill spreads
# the fixed part over more pages. Such a tick can run past tick_trend's median and
# controller_tick's hour; an empty queue is worse.
# 10000 (29 Dec 2026): a refill turn of 6,000 pages took 15 minutes, and the next began 7 to 13 minutes
# later: a pause, then an inventory and a read of 300,000 journals beside the other steps. 10,000 is
# 20 slices of 500 pages, the most that one hold takes.
MAX_TICK_PAGES = 10000
# The journal soft cap sits 1000 journals under the default MAX_JOBS, which holds one refill of
# this many pages. A larger refill needs the margin its own marks leave (main()).
MARGIN_TICK_PAGES = 1000
# --rest-journals: requests at once, and the most changed journals a tick fetches one by one
# before it takes one az download-batch of all of them (at this rate, a minute's work).
JOURNAL_REQUESTS = 16
JOURNAL_DELTA_REST = 2000
# Plans side by side (#1836): how many times a tick fetches the journals that changed while it
# downloaded (another plan's collect or export) and lists again, before it fails.
JOURNAL_SETTLE_TRIES = 5
JOURNAL_CHANGED_MESSAGE = "journal ETags changed during download; retry under the owner lock"
# --rest-journals lists each digit's journals with this delimiter (#308). A job's directory
# holds record.json, request.json and accepted/*, and only record.json is read. Each listed
# blob costs about 760 bytes of the account's egress, a grouped prefix about 110. A name
# after the prefix is the rest of the hex job id and then the file, so with "t" the first
# "t" falls in "accepted/" or "request.json" and those group into one prefix each per job,
# while record.json has no "t" and is listed whole, with its ETag. On 6 November 2026 one
# digit's listing went from 1,079,496 bytes to 314,199, with the same records and ETags.
JOURNAL_LIST_DELIMITER = "t"
# Every journal name must reach the listing as a blob, never inside a prefix.
assert not set(JOURNAL_LIST_DELIMITER) & set("0123456789abcdef/record.json")

ONPREM_HANDOFF = {"claim": ("claim", "renew", "retire-settled", "release", "dead-letter"), "collect": ("collect",),
                  "export": ("export",)}
# The local expiring lock (--local-lock, #1367): the BOINC host holds the record, the controller
# renews it every LOCK_HEARTBEAT_SECS, and a record unrenewed for LOCK_TTL_SECS is free.
LOCK_HEARTBEAT_SECS = 30
# The Azure controller lease this state directory's tick holds, kept while it is held (#1698).
OWN_LEASE_RECORD = "controller-lease.json"
# How long an acquire request whose release was refused stays in the record while the lock blob
# shows no lease: longer than a killed tick's orphaned `az` child keeps retrying its request.
OWN_LEASE_REQUEST_SETTLE_SECS = 3600
# The most a tick spends releasing recorded requests before it reads the lock's lease state, and
# the most one of those storage calls may take. Requests not reached stay for the next tick.
OWN_LEASE_RECOVERY_SECS = 300
OWN_LEASE_CALL_TIMEOUT_SECS = 60
# Most requests the record holds; the oldest go first. A tick adds one, and one failing every
# minute for the settle time stays under it.
OWN_LEASE_REQUESTS_KEPT = 100
# How long the end of a tick waits for a renewal in flight before giving the lock up anyway.
LOCK_HEARTBEAT_JOIN_SECS = 5
LOCK_TTL_SECS = 300
# The controller stops dispatching this long before the lease could lapse, covering a step
# already in flight and clock rounding; the host's clock decides, this one is conservative.
LOCK_DISPATCH_MARGIN_SECS = 150
# Read steps that run on the BOINC host without a container (--ssh-reads).
HOST_READ_STEPS = frozenset(("read-object", "read-journals", "write-held-pages"))
# How long one read-journals call may take (the host's --wait-mins and this side's timeout).
JOURNAL_READ_WAIT_MINS = 10
# The hand-off steps that change state; with the local lock each carries the holder and
# generation, and the host refuses it if the record has moved on.
FENCED_HANDOFF_STEPS = frozenset(("claim", "renew", "retire-settled", "release", "dead-letter", "collect", "export",
                                  "write-held-pages"))
# The bridge steps that write the hand-off root (spool-out, the inventory) or dispatch work.
FENCED_BRIDGE_STEPS = frozenset(("spool-out", "submit-remote", "batch-inventory"))


def held_pages_stem(plan):
    """The file name stem of a plan's held-pages lists. A store lists only names whose segments
    start with a letter or digit, so a plan such as -q goes under p_-q; plans hold no underscore,
    so this cannot equal any other plan's stem. handoff_write.py has the same rule."""
    return plan if plan[:1].isalnum() else f"p_{plan}"


class Admission:
    """The controller host's admission lock (#1836, --admission-lock): one plan at a time
    publishes its held pages, claims, exports, submits, runs gold and makes spot replays, while
    the rest of every plan's tick (inventory, collect, spool-out, reports) runs side by side.

    Each of those reads every plan's journals, claims or workunits and adds to them: under this
    lock a plan sees every other plan's claims and exports as they stand (no page exported by
    two plans) and every workunit they created (no cap passed by two plans each filling the same
    room). acquire() waits up to `wait_secs` and returns whether it holds the lock; a plan that
    doesn't get it does none of those things this tick, which is always safe.

    Priority: flock queues nobody in order, so a plan whose tick waits behind eight or ten others
    can wait its whole `wait_secs` and publish nothing. A `priority` plan (the main OCR plan by
    default, --admission-priority-plan) therefore holds a shared flock on `<path>.waiting` while it
    waits; any other plan takes the admission lock only when it can take that marker exclusively,
    that is, while no priority plan waits, and otherwise keeps polling within its own wait. A
    holder is never preempted, so a priority plan waits for at most the one tick holding the lock.
    The marker is a flock, so it goes with a crashed process."""

    def __init__(self, path, wait_secs=DEFAULT_ADMISSION_WAIT_SECS, *, poll_secs=1.0, clock=time.monotonic,
                 sleep=time.sleep, priority=False):
        require(0 <= wait_secs <= MAX_ADMISSION_WAIT_SECS, "invalid --admission-wait-secs")
        self.path = Path(path)
        self.marker_path = self.path.with_name(self.path.name + ".waiting")
        self.priority = priority
        self.wait_secs = wait_secs
        self.poll_secs = poll_secs
        self.clock = clock
        self.sleep = sleep
        self._file = None
        # Seconds the last acquire() waited, for the tick's event.
        self.waited = 0.0

    @property
    def held(self):
        return self._file is not None

    def _try_admission(self, handle, marker):
        """One nonblocking attempt at the admission lock. A non-priority plan holds the marker
        exclusively through the attempt, so no priority plan can mark itself waiting between the
        check and the admission (it blocks for that instant); while a priority plan waits the
        exclusive take fails and the plan is not admitted. The marker is released before the
        caller sleeps or, once admitted, returns."""
        if not self.priority:
            try:
                fcntl.flock(marker, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            return False
        finally:
            if not self.priority:
                fcntl.flock(marker, fcntl.LOCK_UN)

    def acquire(self):
        require(self._file is None, "the admission lock is already held")
        handle = self.path.open("a")
        marker = self.marker_path.open("a")
        started = self.clock()
        try:
            if self.priority:
                fcntl.flock(marker, fcntl.LOCK_SH)
            while True:
                if self._try_admission(handle, marker):
                    break
                if self.clock() - started >= self.wait_secs:
                    handle.close()
                    marker.close()
                    self.waited = self.clock() - started
                    return False
                self.sleep(self.poll_secs)
        except BaseException:
            handle.close()
            marker.close()
            raise
        marker.close()  # drops the waiting marker, if this plan held it
        self.waited = self.clock() - started
        self._file = handle
        return True

    def release(self):
        if self._file is not None:
            try:
                fcntl.flock(self._file, fcntl.LOCK_UN)
            finally:
                self._file.close()
                self._file = None


def renew_entry(doc_id, message, claimed_at):
    """One claim in the list a renew step takes."""
    return f"{doc_id}:{message}" + (f":{claimed_at}" if claimed_at else "")


class Transport:
    def __init__(self, config, directory, *, status_url=None, status_file=None,
                 batch_submit=False, batch_spool_out=False, batch_collect=False, batch_export=False,
                 export_together=False, onprem_handoff=(), timings=None, rest_journals=False, collect_parallel=1,
                 collect_group_jobs=None, skip_truncated=False, extra_claim_languages=(), skip_claim_languages=(),
                 step_lock_wait_secs=0, local_lock=False, ssh_reads=False, plan_scope=False, refill_worker=False,
                 renew_batch=None,
                 collect_worker=False):
        self.config = config
        # --refill-worker: this plan's journals may move while the host reads them too.
        self.refill_worker = refill_worker
        # --collect-worker: so may they while the collect worker publishes.
        self.collect_worker = collect_worker
        # --plan-scope (#1836): the plan's own controller lease and reports, and PLAN_SCOPE on
        # its BOINC host steps, so plans tick side by side. Only for a hand-off plan whose
        # hand-off steps all run on-prem; the admission lock in main() goes with it. With
        # --local-lock (and --ssh-reads) the lease is the plan's own record on the BOINC host,
        # scheduler/plans/<plan>/controller.lock.json (LOCK_PLAN), not an Azure blob lease; it
        # does not go with a local handoff_root, which has no plan-scoped steps to run.
        require(not plan_scope or (
            config.get("step_command") and set(onprem_handoff) == set(ONPREM_HANDOFF)
            and "handoff_root" not in config
            and config.get("app") != SURYA_APP_NAME
            and isinstance(config.get("plan"), str) and PLAN_SCOPE_NAME.fullmatch(config["plan"])),
            "--plan-scope needs a hand-off plan named in lower-case letters, digits and dashes, with "
            "step_command, every hand-off step on-prem and no local handoff_root")
        require(not plan_scope or not config["plan"].endswith(WORKER_SCOPES),
                f"--plan-scope: a plan's name does not end in {', '.join(WORKER_SCOPES)}, which are the "
                "lock names of the controller's workers")
        self.plan_scope = plan_scope
        # --local-lock: the controller lock is a record on the BOINC host with a heartbeat, not
        # an Azure lease or a local flock. Off by default.
        require(not local_lock or (config.get("step_command") and set(onprem_handoff) == set(ONPREM_HANDOFF)),
                "--local-lock needs the config's step_command and every hand-off step on-prem (claim, collect, export)")
        # It replaces the Azure lease that archive, restore and reconcile still take, so it is
        # only for a plan whose hand-off root is not in Azure.
        require(not local_lock or "handoff_root" in config or ssh_reads,
                "--local-lock is for a plan with a local handoff_root or --ssh-reads, not one backed by Azure")
        self.local_lock = local_lock
        # --ssh-reads: the hand-off root is on the BOINC host and this controller reads inventory,
        # journals and objects through read steps over step_command, not from a directory.
        require(not ssh_reads or (config.get("step_command") and local_lock
                                  and "handoff_root" not in config
                                  and set(onprem_handoff) == set(ONPREM_HANDOFF)),
                "--ssh-reads needs step_command, --local-lock, every hand-off step on-prem and no handoff_root")
        self.ssh_reads = ssh_reads
        self._ssh_journals = None
        self.lock_fence = None
        self.lock_lost = None
        self.lock_deadline = None
        self.lock_unsure = False
        # --step-lock-wait-secs: how long LONG_LOCK_STEPS wait for the host's step lock (0: the host's own).
        require(0 <= step_lock_wait_secs <= MAX_STEP_LOCK_WAIT_SECS, "invalid --step-lock-wait-secs")
        self.step_lock_wait_secs = step_lock_wait_secs
        require(renew_batch is None or STEP_IDS <= renew_batch <= MAX_RENEW_BATCH, "invalid --renew-batch")
        self.renew_batch = renew_batch
        # Languages the claim takes beside the configuration's claim_languages (--claim-language):
        # a flag, so adding one doesn't change the allocation digest. It can only widen an
        # explicit list; without claim_languages the claim takes every routable language anyway.
        extra = list(extra_claim_languages)
        listed = config.get("claim_languages")
        require(not extra or (
            listed and len(set(extra)) == len(extra) and not set(extra) & set(listed)
            and all(isinstance(l, str) and re.fullmatch(r"[a-z]{3}", l) for l in extra)),
            "--claim-language adds new three-letter codes to the configuration's claim_languages")
        self.extra_claim_languages = extra
        # Languages the claim no longer takes (--skip-claim-language): also a flag, so narrowing
        # doesn't change the allocation digest either. It only stops new claims: pages already
        # claimed in that language are exported, collected and published as before. It can only
        # name languages the claim would take, and must leave at least one.
        skip = list(skip_claim_languages)
        require(not skip or (
            listed and len(set(skip)) == len(skip) and set(skip) <= set(listed) | set(extra)
            and (set(listed) | set(extra)) - set(skip)),
            "--skip-claim-language names languages of claim_languages (or --claim-language), leaving at least one")
        self.skip_claim_languages = skip
        self.directory = directory
        self.status_url = status_url
        self.status_file = status_file
        # One job execution for a whole tick's submissions, spool-outs or collects (#932),
        # instead of one per page. Each needs the image whose step takes JOB_IDS: off until
        # that image is live.
        self.batch_submit = batch_submit
        self.batch_spool_out = batch_spool_out
        self.batch_collect = batch_collect
        # Jobs the batched collect runs at once (COLLECT_PARALLEL, #1447): one by default.
        require(1 <= collect_parallel <= MAX_COLLECT_PARALLEL and (collect_parallel == 1 or batch_collect),
                f"collect_parallel is 1 to {MAX_COLLECT_PARALLEL}, and above 1 only with batch_collect")
        self.collect_parallel = collect_parallel
        # Jobs a batched collect fetches and collects together (COLLECT_GROUP_JOBS): the
        # script's own default when None.
        require(collect_group_jobs is None
                or (1 <= collect_group_jobs <= MAX_COLLECT_GROUP_JOBS and batch_collect),
                f"collect_group_jobs is 1 to {MAX_COLLECT_GROUP_JOBS}, and only with batch_collect")
        self.collect_group_jobs = collect_group_jobs
        # One hand-off execution for all of a tick's export batches (HANDOFF_BATCHES), instead of
        # one per base batch: queued pages come from many batches.
        self.batch_export = batch_export
        # With batch_export, on a queue plan: one export run for all of an execution's batches
        # (EXPORT_TOGETHER, #2387), not one run per base batch.
        require(not export_together or (batch_export and config.get("source") == "queue"),
                "export_together needs batch_export and a queue plan")
        self.export_together = export_together
        # List and fetch journals over the storage REST API, not one az process per list or file
        # (--rest-journals): a list of the dispatch prefix costs az half a minute of CPU.
        self.rest_journals = rest_journals
        # Check each claimed page's JP2 headers before it is pushed, and dead-letter one LoC holds
        # cut short instead (push-boinc-scan.sh --skip-truncated, #1457). Off until the hand-off
        # image whose dead-letter step takes SOURCE_TRUNCATED_DOCS is live.
        self.skip_truncated = skip_truncated
        self._storage_token = None
        # The hand-off steps that run on the on-prem BOINC host through step_command
        # (usnm-boinc-step --target handoff, #967 phase 3) instead of the Azure hand-off job:
        # "claim" (with its release), "collect" and/or "export". Off by default.
        unknown = set(onprem_handoff) - set(ONPREM_HANDOFF)
        require(not unknown, "onprem_handoff is claim, collect and/or export")
        require(not onprem_handoff or config.get("step_command"),
                "on-prem hand-off steps need the config's step_command")
        self.onprem_steps = {step for choice in onprem_handoff for step in ONPREM_HANDOFF[choice]}
        self.handoff_root = Path(config["handoff_root"]) if "handoff_root" in config else None
        if self.handoff_root is not None:
            require(set(onprem_handoff) == set(ONPREM_HANDOFF),
                    "local handoff needs every hand-off step on-prem")
            require(self.handoff_root.is_dir() and
                    self.handoff_root.resolve() == self.handoff_root,
                    "local handoff root must exist and contain no symlinks")
            info = self.handoff_root.stat()
            require(info.st_uid == os.geteuid() and info.st_mode & 0o777 == 0o700,
                    "local handoff root must be owned by the controller user with mode 0700")
        self.timings = timings or Timings()
        # The last claim step's summary: whether it stopped at its receive budget.
        self.last_claim_summary = None
        # Whether the last claim() stopped at an ocr-sync lock that stayed held (#2640).
        self.sync_lock_busy = False
        self._journal_snapshot = None
        self._journal_records = None

    def report_name(self, name):
        """A scheduler blob of this plan's: scheduler/plans/<plan>/<name> with --plan-scope, where
        the bridge's scoped steps write it, otherwise scheduler/<name>."""
        if self.plan_scope:
            return f"scheduler/plans/{self.config['plan']}/{name}"
        return f"scheduler/{name}"

    @property
    def handoff_url(self):
        if self.handoff_root is not None or self.ssh_reads:
            return "/handoff-state"
        return f"https://{self.config['account']}.blob.core.windows.net/boinc-handoff"

    def retain_failure(self, label, *, returncode=None, error=None, stdout=None, stderr=None):
        def tail(value):
            if isinstance(value, bytes):
                value = value.decode("utf-8", errors="replace")
            return (value or "")[-MAX_FAILURE_OUTPUT_CHARS:]

        receipt = {
            "schema_version": 1, "at": int(time.time()), "label": label,
            "returncode": returncode, "exception": type(error).__name__ if error else None,
            "stdout_tail": tail(stdout), "stderr_tail": tail(stderr),
        }
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", dir=self.directory, prefix=".command-failure-", delete=False
            ) as output:
                temporary = Path(output.name)
                json.dump(receipt, output, sort_keys=True)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, self.directory / "last-command-failure.json")
            fd = os.open(self.directory, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError as failure:
            raise FailureReceiptError(f"{label} failed; private command failure receipt could not be saved") from failure
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError as failure:
                    raise FailureReceiptError(
                        f"{label} failed; private command failure receipt cleanup failed"
                    ) from failure

    def keep_dead_letter_receipt(self, job_id):
        """Keep the last failure's receipt as this job's: the next failed command replaces
        last-command-failure.json. The newest DEAD_LETTER_RECEIPTS_KEPT jobs' are kept."""
        require(ID.fullmatch(job_id), "invalid dead-letter receipt job")
        kept = self.directory / DEAD_LETTER_RECEIPTS
        try:
            kept.mkdir(mode=0o700, exist_ok=True)
            temporary = kept / f".{job_id}.tmp"
            temporary.unlink(missing_ok=True)
            # A link, not a copy: the receipt is replaced whole, never written again.
            os.link(self.directory / "last-command-failure.json", temporary)
            os.replace(temporary, kept / f"{job_id}.json")
            temporary.unlink(missing_ok=True)  # still there when both names were already one file
            receipts = sorted(kept.glob("*.json"), key=lambda path: (path.stat().st_mtime_ns, path.name))
            for path in receipts[:-DEAD_LETTER_RECEIPTS_KEPT]:
                path.unlink()
        except OSError as failure:
            raise FailureReceiptError("handoff/dead-letter failed; its job's private receipt could not be "
                                      "kept") from failure

    def run(self, argv, label, timeout=2100, ok=(0,), *, execution_route=None, stdin=None):
        # In the tick's timings a storage call goes by its az verb (list, download, lease, ...).
        kind = f"storage {argv[3]}" if argv[:3] == ["az", "storage", "blob"] and len(argv) > 3 else label
        start, cpu, passed = self.timings.clock(), self.timings.cpu(), False
        try:
            done = subprocess.run(argv, check=False, text=True, encoding="utf-8", errors="replace", stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, timeout=timeout, cwd=REPO, input=stdin)
            passed = done.returncode in ok
        except (OSError, subprocess.SubprocessError) as error:
            self.retain_failure(
                label, error=error, stdout=getattr(error, "stdout", None),
                stderr=getattr(error, "stderr", None),
            )
            raise RuntimeError(f"{label} failed; inspect the execution privately before retrying") from error
        finally:
            seconds, used = self.timings.clock() - start, self.timings.cpu() - cpu
            self.timings.command(kind, seconds, used, passed, execution_route)
        if not passed:
            text = done.stderr.decode("utf-8", errors="replace") if isinstance(done.stderr, bytes) else done.stderr or ""
            # Whether a spool-out with failed jobs still sent the trust list after the others.
            trust_current = re.findall(r"^(?:.*\s)?trust list current ([0-9a-f]{32})\s*$", text, re.M)
            try:
                self.retain_failure(label, returncode=done.returncode, stdout=done.stdout, stderr=done.stderr)
            except FailureReceiptError as failure:
                failure.trust_current = trust_current
                raise
            if step_lock_timeout(done.returncode, done.stderr):
                raise StepLockTimeout(f"{label} failed: the BOINC host's step lock stayed held; "
                                      "nothing ran")
            failure = RuntimeError(f"{label} failed; inspect the execution privately before retrying")
            # Kept off the message, which is logged: the tick reads which jobs a collect failed on.
            # Those lines only, from all of its output: the receipt's tail can start after them.
            failure.trust_current = trust_current
            ended = STEP_ENDED_LINE.findall(text)
            failure.step_ended = bool(ended) and 0 < int(ended[-1]) < 125
            failure.collect_failed_lines = "\n".join(re.findall(r"collect failed for (?:[0-9a-f]{64}\b|\d+ of \d+ jobs)", text))
            raise failure
        log_job_gate(label, done.stderr)
        return done.stdout

    def az(self, *args, timeout=2100):
        require(self.handoff_root is None and not self.ssh_reads, "Azure handoff access forbidden in local mode")
        return self.run(["az", "storage", "blob", *args, "--auth-mode", "login",
                         "--account-name", self.config["account"], "--container-name",
                         "boinc-handoff", "--only-show-errors"], "hand-off storage", timeout=timeout)

    def _ssh_object(self, name, optional=False):
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*", name)
                and all(part not in (".", "..") for part in name.split("/")),
                "invalid local handoff object path")
        variables = {"OBJECT": name}
        if optional:
            variables["OBJECT_OPTIONAL"] = 1
        return json.loads(self.step("handoff", "read-object", **variables))

    def blob(self, name):
        if self.ssh_reads:
            value = self._ssh_object(name)
            require(value is not None, "missing hand-off object")
            return value
        if self.handoff_root is not None:
            path = self._local_object(name)
            require(path.stat().st_size <= handoff_object_limit(), "hand-off JSON exceeds limit")
            return json.loads(path.read_text())
        path = self.directory / "read.json"
        self.az("download", "--name", name, "--file", str(path), "--overwrite", "true", "-o", "none")
        require(path.stat().st_size <= handoff_object_limit(), "hand-off JSON exceeds limit")
        return json.loads(path.read_text())

    def deadline_retry(self, job_id, message_sha256):
        """The operator's deadline retry of a dead-lettered job's page for its newer message
        (`usnm-boinc claim deadline-retry`, #1417), or None. Only a claim conflict asks."""
        require(ID.fullmatch(job_id) and ID.fullmatch(message_sha256), "invalid deadline retry lookup")
        name = f"dispatch/jobs/{job_id}/deadline-retry/{message_sha256}.json"
        if self.ssh_reads:
            return self._ssh_object(name, optional=True)
        if self.handoff_root is not None:
            path = self.handoff_root / name
            if not path.exists():
                return None
            return self.blob(name)
        if self.az("exists", "--name", name, "--query", "exists", "-o", "tsv").strip() != "true":
            return None
        return self.blob(name)

    def _local_object(self, name):
        require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*(/[A-Za-z0-9][A-Za-z0-9._-]*)*", name)
                and all(part not in (".", "..") for part in name.split("/")),
                "invalid local handoff object path")
        path = self.handoff_root / name
        require(path.resolve() == path and stat.S_ISREG(path.stat().st_mode),
                "missing or unsafe local handoff object")
        return path

    def _step_argv(self, target, step, variables, lock_wait_secs=None):
        # step_command runs the bridge steps somewhere other than the Azure bridge job, such as
        # the on-prem BOINC host's boinc/scripts/onprem-step.sh over ssh (#942), with the same
        # arguments. Hand-off steps stay on the Azure launcher unless chosen with
        # onprem_handoff (--onprem-handoff), which sends them there too as --target handoff.
        # The lock steps (--local-lock) always run there.
        command = ["bash", str(REPO / "boinc/scripts/start-boinc-bridge.sh")]
        lock_step = target == "handoff" and (step.startswith("lock-") or step in HOST_READ_STEPS)
        onprem = target == "bridge" or (target == "handoff" and (step in self.onprem_steps or lock_step))
        if onprem and self.config.get("step_command"):
            command = self.config["step_command"]
        variables = dict(variables)
        if self.plan_scope and onprem and self.config.get("step_command") and (target, step) in SCOPED_STEPS:
            variables["PLAN_SCOPE"] = self.config["plan"]
            if self.refill_worker and step == "read-journals":
                variables["PLAN_SCOPE"] += "-refill"
            elif self.collect_worker and step == "read-journals":
                variables["PLAN_SCOPE"] += "-collect"
        if target == "handoff" and onprem and (not lock_step or step == "write-held-pages"):
            variables["EXPECTED_HANDOFF_URL"] = self.handoff_url
        if target == "handoff" and step in ("read-object", "read-journals") and MAX_JOBS != DEFAULT_MAX_JOBS:
            # Only when raised (or lowered), so a host whose onprem-step.sh predates it still
            # serves a controller on the default.
            variables["MAX_JOURNALS"] = MAX_JOBS
        if self.plan_scope and self.local_lock and onprem and self.config.get("step_command") and (
                lock_step and step.startswith("lock-")
                or (target == "handoff" and step in FENCED_HANDOFF_STEPS)
                or (target == "bridge" and step in FENCED_BRIDGE_STEPS)):
            # Each plan has its own lock record on the host.
            variables["LOCK_PLAN"] = self.config["plan"]
        if (((target == "handoff" and step in FENCED_HANDOFF_STEPS)
             or (target == "bridge" and step in FENCED_BRIDGE_STEPS)) and onprem
                and self.lock_fence is not None):
            variables["LOCK_HOLDER"], variables["LOCK_GENERATION"] = self.lock_fence
        wait_mins, timeout, extra = (2, 120, []) if lock_step else (30, 2100, [])
        if lock_step and step == "read-journals":
            # One read of every dispatch journal. Two minutes suited 10,000 journals; at the
            # raised cap (--max-journals, over 100,000) the read takes up to 40 s on a quiet host
            # and passed 120 s on a busy one, which failed the whole tick before its refill.
            wait_mins, timeout = JOURNAL_READ_WAIT_MINS, JOURNAL_READ_WAIT_MINS * 60
        if onprem and self.config.get("step_command") and (target, step) == NATIVE_SPOT_STEP:
            # Seconds, in place of the host's setting and of --step-lock-wait-secs: the spot
            # check runs after submit and is skipped for the tick when the lock stays held.
            spec = self.config.get(NATIVE_SPOT_KEY) or {}
            extra = ["--lock-wait-secs", str(spec.get("lock_wait_secs", NATIVE_SPOT_LOCK_WAIT_SECS))]
        elif onprem and self.config.get("step_command") and (target, step) == CONTAINER_SPOT_STEP:
            spec = self.config.get(CONTAINER_SPOT_KEY) or {}
            lock_wait = spec.get("lock_wait_secs", CONTAINER_SPOT_LOCK_WAIT_SECS)
            budget = spec.get("budget_secs", CONTAINER_SPOT_BUDGET_SECS)
            # The step's own time is its budget and the one item it may be in when that runs out,
            # after the short lock wait: --wait-mins stops the run past that, never earlier.
            wait_mins = -(-(lock_wait + budget) // 60) + CONTAINER_SPOT_HEADROOM_MINS
            timeout = wait_mins * 60 + 60
            extra = ["--lock-wait-secs", str(lock_wait)]
        elif (onprem and self.config.get("step_command") and self.step_lock_wait_secs
                and (target, step) in LONG_LOCK_STEPS):
            # The wait comes out of --wait-mins, so it is added to it: the step keeps its 30
            # minutes after the lock is won. The command's own timeout follows.
            # A caller that can do without the step asks for a shorter wait (lock_wait_secs).
            lock_wait = min(self.step_lock_wait_secs, lock_wait_secs or self.step_lock_wait_secs)
            wait_mins += -(-lock_wait // 60)
            timeout += lock_wait + 60
            extra = ["--lock-wait-secs", str(lock_wait)]
        argv = command + ["--env", self.config["env"],
                          "--target", target, "--step", step, "--wait-mins", str(wait_mins)] + extra
        for key, value in variables.items():
            argv += ["--var", f"{key}={value}"]
        route = "onprem" if onprem and self.config.get("step_command") else "azure"
        return argv, timeout, f"{route}/{target}/{step}"

    @contextlib.contextmanager
    def _local_lock(self):
        plan = re.sub(r"[^A-Za-z0-9._-]", "-", str(self.config.get("plan", "controller")))[:60]
        holder = f"{plan}-{uuid.uuid4().hex[:12]}"
        acquire_started = time.monotonic()
        with self.timings.phase("lock"):
            out = self.step("handoff", "lock-acquire", LOCK_HOLDER=holder,
                            LOCK_HOST=re.sub(r"[^A-Za-z0-9._-]", "-", socket.gethostname()) or "controller",
                            LOCK_PID=os.getpid(), LOCK_TTL=LOCK_TTL_SECS)
        try:
            generation = int(json.loads(out.strip().splitlines()[-1])["generation"])
        except (ValueError, KeyError, IndexError, TypeError) as error:
            raise RuntimeError("lock-acquire returned no generation") from error
        self.lock_fence = (holder, generation)
        self.lock_lost = None
        self.lock_unsure = False
        # No dispatch after this (monotonic) time unless a renewal moved it on. It is measured
        # from when the acquire or renewal was sent, so a slow reply never lengthens it.
        self.lock_deadline = acquire_started + LOCK_TTL_SECS - LOCK_DISPATCH_MARGIN_SECS
        stop = threading.Event()
        # Guards lock_deadline between the heartbeat and the tick's teardown (29 Nov: a renewal that
        # outlasted the join read the deadline after the teardown cleared it). The renew step
        # itself runs outside it.
        guard = threading.Lock()

        def heartbeat():
            while not stop.wait(LOCK_HEARTBEAT_SECS):
                started = time.monotonic()
                argv, timeout, _ = self._step_argv(
                    "handoff", "lock-renew",
                    {"LOCK_HOLDER": holder, "LOCK_GENERATION": generation, "LOCK_TTL": LOCK_TTL_SECS})
                # An attempt may not outlast the lease: cap it by the time left on it.
                # None once the tick has given the lock up: a renewal that ran past the tick's
                # join must not touch it again.
                with guard:
                    deadline = self.lock_deadline
                if deadline is None:
                    return
                lease_end = deadline + LOCK_DISPATCH_MARGIN_SECS
                timeout = max(1, min(timeout, int(lease_end - started)))
                try:
                    done = subprocess.run(argv, check=False, text=True, stdout=subprocess.PIPE,
                                          stderr=subprocess.PIPE, timeout=timeout, cwd=REPO)
                    ok, why = done.returncode == 0, done.stderr
                except (OSError, subprocess.SubprocessError) as error:
                    ok, why = False, str(error)
                with guard:
                    if self.lock_deadline is None:
                        return
                    if ok:
                        self.lock_deadline = started + LOCK_TTL_SECS - LOCK_DISPATCH_MARGIN_SECS
                    elif "lock moved on" in why or "lock expired" in why:
                        self.lock_lost = "the controller lock was taken or expired"
                        return
                    elif time.monotonic() >= self.lock_deadline + LOCK_DISPATCH_MARGIN_SECS:
                        self.lock_lost = f"no lock renewal for {LOCK_TTL_SECS} s"
                        return

        thread = threading.Thread(target=heartbeat, name="lock-heartbeat", daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=LOCK_HEARTBEAT_JOIN_SECS)
            with guard:
                self.lock_fence = None
                self.lock_deadline = None
            try:
                with self.timings.phase("unlock"):
                    # LOCK_CLEAN only when every fenced step is known to have ended: the next acquire
                    # then has nothing to drain. Otherwise it drains, as after a lapsed lease.
                    extra = {} if self.lock_unsure or self.lock_lost is not None else {"LOCK_CLEAN": 1}
                    self.step("handoff", "lock-release", LOCK_HOLDER=holder, LOCK_GENERATION=generation,
                              **extra)
            except RuntimeError as error:
                # A killed or failed release expires by itself within the TTL.
                print(f"warning: lock-release failed ({error}); it expires in {LOCK_TTL_SECS} s",
                      file=sys.stderr)

    def lock_status(self):
        return self.step("handoff", "lock-status")

    @contextlib.contextmanager
    def lock(self):
        if self.local_lock:
            with self._local_lock():
                yield
            return
        if self.handoff_root is not None:
            with (self.handoff_root / ".controller.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                yield
            return
        if self.config.get("app") == SURYA_APP_NAME:
            # A Surya plan touches no hand-off container: the host lock in main() and the
            # one-step-at-a-time lock of the bridge host are its guards.
            yield
            return
        # A scoped plan's own lease (#1836): two plans' ticks run side by side, and a second tick of
        # the same plan still fails it at once.
        name = self.report_name("controller.lock")
        record = self.directory / OWN_LEASE_RECORD
        lease = None
        failure = None
        try:
            with self.timings.phase("lock"):
                self._release_own_stale_lease(name, record)
                lease = self._acquire(name, record)
            yield
        except RuntimeError as error:
            failure = error
            raise
        finally:
            # Released whenever it was taken, even if something after the acquire failed. A first
            # SIGTERM that arrives now waits for the release and the record: raised in the middle,
            # it would leave the infinite lease held with nothing here to try again.
            if lease is not None:
                begun = []
                try:
                    self._release_own_lease(name, record, lease, failure, begun)
                except Terminated:
                    if begun:
                        raise  # held back until the release had ended
                    # It arrived after the tick's work and before the deferral began, so nothing
                    # was released. Later SIGTERMs are ignored by now: the release runs whole.
                    self._release_own_lease(name, record, lease, failure, begun)
                    raise

    def _release_own_lease(self, name, record, lease, failure, begun):
        """Give this tick's lease back and take its request out of the record, with a first
        SIGTERM held back until both are done. `begun` gets an entry once the deferral holds."""
        with sigterm_deferred():
            begun.append(lease)
            try:
                with self.timings.phase("unlock"):
                    self.az("lease", "release", "--blob-name", name, "--lease-id", lease, "-o", "none")
            except RuntimeError as error:
                # The record stays: the next tick releases this lease before it takes its own.
                if failure is not None:
                    raise_transport_errors([error, failure])
                raise
            # This tick's request is done: its acquire was answered, so nothing of it can
            # still arrive. Earlier ones that may stay.
            self._record_own_leases(record, name, [
                row for row in self._own_lease_requests(record, name) or [] if row["lease"] != lease])

    def _own_lease_requests(self, record, name):
        """The acquire requests the record still holds for `name`, oldest first, as
        `{"lease": id, "asked_at": epoch}`, with `"tried_at": epoch` once a recovery has tried to
        release the id; None for a record that can't be read as one."""
        try:
            saved = json.loads(record.read_text())
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            return None
        if not isinstance(saved, dict) or saved.get("blob") != name:
            return None
        rows = saved.get("requests")
        if rows is None and "lease" in saved:
            # The first form of the record: one id and no time. It counts as asked for just now.
            rows = [{"lease": saved["lease"], "asked_at": int(time.time())}]
        if not isinstance(rows, list):
            return None
        for row in rows:
            if not (isinstance(row, dict) and isinstance(row.get("lease"), str)
                    and re.fullmatch(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", row["lease"])
                    and type(row.get("asked_at")) is int
                    and type(row.get("tried_at", 0)) is int):
                return None
        return rows

    def _record_own_leases(self, record, name, requests):
        """Keep the lease ids this state directory's ticks asked for in it, so a tick that dies
        holding one (a kill, the OOM killer, a power loss) is followed by one that can give it
        back (#1698). The lease is infinite; without the record only a break by hand frees it.
        The record is on disk (file and directory synced) before an acquire is sent. With no
        request left the file is removed. A record that can't be written never fails the tick."""
        try:
            if requests:
                save(record, {"schema_version": 2, "blob": name, "requests": requests})
            else:
                with contextlib.suppress(FileNotFoundError):
                    record.unlink()
        except OSError:
            print("warning: the controller lease record could not be written", file=sys.stderr)

    def _release_own_stale_lease(self, name, record):
        """Release the lease an earlier tick of this state directory left on `name`, or may have
        left: a request also stays in the record after an acquire or a release that failed.
        main() holds the state directory's lock for the whole run, so a request found here is no
        live tick's. Only recorded lease ids are released, and the storage service refuses one if
        the lease is another holder's by now, so nobody else's lease is touched.

        A request stays in the record, released or not, until it is OWN_LEASE_REQUEST_SETTLE_SECS
        old: a tick killed outright can leave its `az` child running, and that child can retry
        its acquire and take the lease after this tick released the id or saw the blob unleased.
        A kept id is tried again by the next tick and does not stop this one. A release that
        failed while the blob is still leased, or while its lease state can't be read, proves
        nothing about the recorded lease (a timeout looks the same as a refusal here), so every
        request stays and the tick stops: with the blob leased its own acquire could not succeed
        either.

        The releases are bounded: each call at most OWN_LEASE_CALL_TIMEOUT_SECS, all of them at
        most OWN_LEASE_RECOVERY_SECS, and none after one that timed out or could not be started.
        The requests not reached stay, whatever their age, for the next tick. The order makes
        sure that tick reaches them: requests no recovery has tried come first, then the ones
        tried longest ago (`tried_at` in the record, written when a request is tried), and among
        equals the newest, the likeliest holder. So a tick whose time went on newer requests
        leaves the older ones at the front of the next tick's order, and each tick that gets an
        answer for at least one id moves on. A tick stopped by a signal in the middle still
        writes what it tried; one killed outright does not, and the next starts from the order
        before it."""
        requests = self._own_lease_requests(record, name)
        if requests == []:
            return
        if requests is None:
            print(json.dumps({"event": "boinc_batch_stale_lease", "schema_version": 1, "at": int(time.time()),
                              "released": False, "record_kept": False, "requests_kept": 0}), file=sys.stderr)
            with contextlib.suppress(OSError):
                record.unlink()
            return
        released, refused, tried = False, False, set()
        deadline = time.monotonic() + OWN_LEASE_RECOVERY_SECS
        # A stable sort of the record from its newest end: equals stay newest first.
        order = sorted(reversed(requests), key=lambda row: row.get("tried_at", 0))
        try:
            for row in order:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                tried.add(row["lease"])
                row["tried_at"] = int(time.time())
                try:
                    self.az("lease", "release", "--blob-name", name, "--lease-id", row["lease"], "-o", "none",
                            timeout=max(1, min(OWN_LEASE_CALL_TIMEOUT_SECS, int(left))))
                    released = True
                except RuntimeError as error:
                    refused = True
                    if isinstance(error.__cause__, (OSError, subprocess.SubprocessError)):
                        break  # no answer: the next call would likely wait as long
        except BaseException:
            # Stopped in the middle (SIGTERM, Ctrl-C): what was tried is kept for the next tick.
            self._record_own_leases(record, name, requests)
            raise
        stop = False
        if refused and not released:
            try:
                state = self.az("show", "--name", name, "--query", "properties.lease.state",
                                "-o", "tsv", timeout=OWN_LEASE_CALL_TIMEOUT_SECS).strip()
            except RuntimeError:
                state = None
            stop = state is None or state == "leased"
        kept = requests
        if not stop:
            # The blob held no lease, or the one it held was just given back: a request this old
            # that was tried has ended one way or the other.
            limit = int(time.time()) - OWN_LEASE_REQUEST_SETTLE_SECS
            kept = [row for row in requests if row["lease"] not in tried or row["asked_at"] > limit]
        print(json.dumps({"event": "boinc_batch_stale_lease", "schema_version": 1, "at": int(time.time()),
                          "released": released, "record_kept": stop, "requests_kept": len(kept),
                          "requests_tried": len(tried)}),
              file=sys.stderr)
        self._record_own_leases(record, name, kept)
        if stop:
            raise RuntimeError("the controller lease an earlier tick recorded could not be released "
                               "and the lock is still leased or unreadable; the record is kept")

    def _acquire(self, name, record=None):
        if self.az("exists", "--name", name, "--query", "exists", "-o", "tsv").strip() != "true":
            marker = self.directory / "lease-marker.json"
            marker.write_text('{"schema_version":1}\n')
            self.az("upload", "--name", name, "--file", str(marker), "--overwrite", "false", "-o", "none")
        lease = uuid.uuid4().hex
        lease = str(uuid.UUID(lease))
        if record is not None:
            # Before the request, so a tick killed while it is in flight is covered too. The
            # request stays when the acquire fails: the storage service may have granted the lease
            # before the failure reached this process, and the next tick releases only this id.
            # Earlier requests that are still unresolved stay beside it.
            earlier = (self._own_lease_requests(record, name) or [])[-(OWN_LEASE_REQUESTS_KEPT - 1):]
            self._record_own_leases(record, name, earlier + [{"lease": lease, "asked_at": int(time.time())}])
        self.az("lease", "acquire", "--blob-name", name, "--lease-duration", "-1",
                "--proposed-lease-id", lease, "-o", "none")
        return lease

    def step(self, target, step, *, _stdin=None, _lock_wait_secs=None, **variables):
        if self.lock_lost is not None and step not in ("lock-release", "lock-status"):
            raise RuntimeError(f"controller lock lost: {self.lock_lost}; the tick stops")
        if (self.lock_deadline is not None and step not in ("lock-release", "lock-status", "lock-renew")
                and time.monotonic() >= self.lock_deadline):
            self.lock_lost = f"no lock renewal inside {LOCK_TTL_SECS - LOCK_DISPATCH_MARGIN_SECS} s"
            raise RuntimeError(f"controller lock lost: {self.lock_lost}; the tick stops")
        argv, timeout, route = self._step_argv(target, step, variables, _lock_wait_secs)
        try:
            return self.run(argv, f"{target}/{step}", timeout=timeout, execution_route=route, stdin=_stdin)
        except StepLockTimeout:
            raise
        except BaseException as error:
            # A fenced step that failed, timed out, lost its ssh or was interrupted (Ctrl-C) may still be running on the
            # host: the release says so, and the next acquire drains before it proceeds (#1897).
            # One whose container the host saw end is not running, and leaves nothing to drain.
            if not getattr(error, "step_ended", False) and self.lock_fence is not None and "LOCK_HOLDER" in " ".join(argv):
                self.lock_unsure = True
            raise

    @timed("inventory")
    def inventory(self):
        nonce = uuid.uuid4().hex
        self.step("bridge", "batch-inventory", BATCH_NONCE=nonce,
                  HANDOFF_URL=self.handoff_url)
        result = self.blob(self.report_name("inventory.json"))
        require(result.get("nonce") == nonce, "stale/concurrent inventory; another controller may be active")
        return result

    @timed("native-spot")
    def native_spot(self, submit, check):
        """The bridge's native-spot step (#1863): create the `submit` replays and compare the
        `check` ones (usnm-boinc host-trust native-spot's item lists), and return its report."""
        nonce = uuid.uuid4().hex
        variables = {"BATCH_NONCE": nonce, "HANDOFF_URL": self.handoff_url}
        if submit:
            variables["NATIVE_SPOT_SUBMIT"] = submit
        if check:
            variables["NATIVE_SPOT_CHECK"] = check
        self.step("bridge", "native-spot", **variables)
        result = self.blob(self.report_name("native-spot.json"))
        require(result.get("nonce") == nonce and result.get("schema_version") == 1,
                "stale native-spot report; another controller may be active")
        return result

    @timed("container-spot")
    def container_spot(self, submit, check, active, budget_secs):
        """The bridge's container-spot step (#1934): replay the `submit` pages (job ids) and
        compare the `check` replays (usnm-boinc host-trust container-spot's item lists), starting
        no item after `budget_secs`, with `active` (host ids, or None) the only peers. Returns
        its report."""
        nonce = uuid.uuid4().hex
        variables = {"BATCH_NONCE": nonce, "HANDOFF_URL": self.handoff_url,
                     "CONTAINER_SPOT_BUDGET_SECS": str(budget_secs)}
        if submit:
            variables["CONTAINER_SPOT_SUBMIT"] = submit
        if check:
            variables["CONTAINER_SPOT_CHECK"] = check
        if active is not None:
            variables["CONTAINER_SPOT_ACTIVE"] = active
        self.step("bridge", "container-spot", **variables)
        result = self.blob(self.report_name("container-spot.json"))
        require(result.get("nonce") == nonce and result.get("schema_version") == 1,
                "stale container-spot report; another controller may be active")
        return result

    def storage_token(self):
        """A token for the storage REST API, from the identity az logged in with."""
        # az hands back its cached token, which may be near its end: go by the token's own expiry.
        if self._storage_token is None or self._storage_token[1] < time.time() + 600:
            token = json.loads(self.run(["az", "account", "get-access-token", "--resource",
                                         "https://storage.azure.com/", "--query",
                                         "{token:accessToken,expires:expires_on}", "-o", "json"], "storage token"))
            self._storage_token = (token["token"], int(token["expires"]))
        return self._storage_token[0]

    def storage_get(self, query):
        """GET a path and query of the hand-off container, retrying transient failures. The token
        goes in a header and never into an error."""
        require(self.handoff_root is None, "Azure handoff access forbidden in local mode")
        url = f"https://{self.config['account']}.blob.core.windows.net/boinc-handoff{query}"
        headers = {"Authorization": f"Bearer {self.storage_token()}", "x-ms-version": "2023-11-03"}
        for attempt in range(3):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as response:
                    return response.read()
            except OSError as error:  # URLError and HTTPError are OSErrors
                if attempt == 2:
                    raise RuntimeError(f"hand-off storage read failed: {type(error).__name__}") from None
                time.sleep(1 + attempt)
        raise AssertionError("unreachable")

    def list_journal_prefix(self, digit):
        """The name and ETag of every journal (and any other blob without the delimiter in its
        name) of the job ids that start with `digit`."""
        entries, marker = [], ""
        while True:
            query = urllib.parse.urlencode({"restype": "container", "comp": "list", "maxresults": 5000,
                                            "prefix": f"dispatch/jobs/{digit}",
                                            "delimiter": JOURNAL_LIST_DELIMITER, "marker": marker})
            root = ET.fromstring(self.storage_get(f"?{query}"))
            # The grouped prefixes (Blobs/BlobPrefix) name no journal and are skipped.
            for blob in root.iterfind("./Blobs/Blob"):
                entries.append({"name": blob.findtext("Name"), "etag": blob.findtext("Properties/Etag")})
            marker = root.findtext("NextMarker") or ""
            if not marker:
                return entries

    def journal_listing(self):
        if not self.rest_journals:
            return json.loads(self.az("list", "--prefix", "dispatch/jobs/", "--num-results", "*", "--query",
                                      "[].{name:name,etag:properties.etag}", "-o", "json"))
        # A job id starts with a hex digit, so one list per digit fetches the prefix in parallel.
        self.storage_token()  # before the threads, so they share one
        start, cpu = self.timings.clock(), self.timings.cpu()
        passed = False
        try:
            with concurrent.futures.ThreadPoolExecutor(JOURNAL_REQUESTS) as pool:
                listed = list(pool.map(self.list_journal_prefix, "0123456789abcdef"))
            passed = True
        finally:
            self.timings.command("storage rest list", self.timings.clock() - start,
                                 self.timings.cpu() - cpu, passed)
        return [entry for entries in listed for entry in entries]

    def download_journals(self, cache, names):
        """Fetch these journals into the cache, each one replaced whole."""
        if not self.rest_journals:
            for name in names:
                path = cache / name
                path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
                self.az("download", "--name", name, "--file", str(path),
                        "--overwrite", "true", "-o", "none")
            return

        def fetch(name):
            data = self.storage_get("/" + urllib.parse.quote(name))
            path = cache / name
            path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            partial = path.with_name(path.name + ".partial")
            partial.write_bytes(data)
            partial.replace(path)

        self.storage_token()
        start, cpu = self.timings.clock(), self.timings.cpu()
        passed = False
        try:
            with concurrent.futures.ThreadPoolExecutor(JOURNAL_REQUESTS) as pool:
                list(pool.map(fetch, names))
            passed = True
        finally:
            self.timings.command("storage rest download", self.timings.clock() - start,
                                 self.timings.cpu() - cpu, passed)

    def journal_inventory(self):
        if self.ssh_reads:
            read = json.loads(self.step("handoff", "read-journals"))
            self._ssh_journals = read["journals"]
            if read.get("tolerated"):
                # The host took other plans' moving journals as read (handoff_read.py --plan).
                print(json.dumps({"event": "boinc_journal_settle_tolerated", "plan": self.config.get("plan"),
                                  "moved": read["tolerated"], "source": "host"}, sort_keys=True),
                      file=sys.stderr, flush=True)
            require(isinstance(self._ssh_journals, dict) and len(self._ssh_journals) <= MAX_JOBS,
                    "dispatch inventory limit; reconcile drained journals")
            return {name: item["sha256"] for name, item in self._ssh_journals.items()}
        if self.handoff_root is not None:
            listing = {}
            jobs = self.handoff_root / "dispatch/jobs"
            require(jobs.is_dir() and jobs.resolve() == jobs, "local dispatch inventory is missing or unsafe")
            for entry in jobs.iterdir():
                if not re.fullmatch(r"[0-9a-f]{64}", entry.name):
                    continue
                require(entry.resolve() == entry and stat.S_ISDIR(entry.stat().st_mode),
                        "unsafe local job directory")
                path = entry / "record.json"
                try:
                    info = path.lstat()
                except FileNotFoundError:
                    continue
                require(stat.S_ISREG(info.st_mode), "unsafe local journal")
                name = str(path.relative_to(self.handoff_root))
                path = self._local_object(name)
                require(path.stat().st_size <= 131072, "invalid/oversized journal metadata")
                listing[name] = hashlib.sha256(path.read_bytes()).hexdigest()
            require(len(listing) <= MAX_JOBS, "dispatch inventory limit; reconcile drained journals")
            return listing
        listing = self.journal_listing()
        require(isinstance(listing, list), "invalid dispatch inventory")
        snapshot = {}
        for entry in listing:
            require(isinstance(entry, dict) and isinstance(entry.get("name"), str),
                    "invalid dispatch inventory entry")
            name = entry["name"]
            if not re.fullmatch(r"dispatch/jobs/[0-9a-f]{64}/record.json", name):
                continue
            etag = entry.get("etag")
            require(isinstance(etag, str) and bool(etag.strip()), "missing journal ETag")
            require(name not in snapshot, "duplicate journal inventory entry")
            snapshot[name] = etag
        names = list(snapshot)
        require(len(names) <= MAX_JOBS and len(set(names)) == len(names),
                "dispatch inventory limit/consistency failure; reconcile drained journals")
        return snapshot

    def read_journal_cache(self, cache, names, expected):
        require(len(names) <= MAX_JOBS and all(
            isinstance(name, str) and re.fullmatch(r"dispatch/jobs/[0-9a-f]{64}/record.json", name)
            for name in names), "invalid journal cache inventory")
        paths = list(cache.rglob("*"))
        require(not any(path.is_symlink() for path in paths), "invalid journal cache path")
        actual = {str(path.relative_to(cache)) for path in paths if path.is_file()}
        require(actual == set(names), "journal inventory changed during download; retry under the owner lock")
        records, checksums = [], {}
        for name in sorted(names):
            path = cache / name
            require(path.stat().st_size <= 131072, "invalid/oversized journal metadata")
            data = path.read_bytes()
            checksums[name] = hashlib.sha256(data).hexdigest()
            if name in expected:
                require(checksums[name] == expected[name], "journal cache content digest mismatch")
            record = json.loads(data)
            require(record["job"]["id"] == name.split("/")[2], "journal filename/identity mismatch")
            records.append(record)
        return records, checksums

    @timed("journals")
    def records(self):
        snapshot = self.journal_inventory()
        names = list(snapshot)
        if self.ssh_reads:
            # The host read, hashed and re-listed them in one step: the inventory is the read.
            records = []
            for name in sorted(names):
                record = self._ssh_journals[name]["record"]
                require(isinstance(record, dict) and record["job"]["id"] == name.split("/")[2],
                        "journal filename/identity mismatch")
                records.append(record)
            return records
        if self.handoff_root is not None:
            records = []
            for name in sorted(names):
                data = self._local_object(name).read_bytes()
                require(hashlib.sha256(data).hexdigest() == snapshot[name],
                        "local journal changed during inventory; retry under owner lock")
                record = json.loads(data)
                require(record["job"]["id"] == name.split("/")[2], "journal filename/identity mismatch")
                records.append(record)
            require(self.journal_inventory() == snapshot, "local journal inventory changed during read")
            return records
        # Re-list every time, but avoid the second full download within a tick
        # when every journal identity and ETag is unchanged.
        if self._journal_snapshot == snapshot:
            return copy.deepcopy(self._journal_records)
        self._journal_snapshot = None
        self._journal_records = None
        cache = self.directory / "journal-cache"
        manifest = self.directory / "journal-snapshot.json"
        base = {"schema_version": 1, "account": self.config["account"], "container": "boinc-handoff"}
        identity = {**base, "entries": snapshot}
        require(not cache.is_symlink() and not manifest.is_symlink(), "invalid journal cache path")
        reusable = False
        delta = None
        if manifest.exists():
            require(manifest.stat().st_size <= MAX_JOBS * 512, "oversized journal cache manifest")
            stored = json.loads(manifest.read_text())
            require(isinstance(stored, dict), "invalid journal cache manifest")
            reusable = {key: value for key, value in stored.items() if key != "files"} == identity
            if reusable:
                require(isinstance(stored.get("files"), dict) and set(stored["files"]) == set(names),
                        "invalid journal cache content inventory")
            elif {key: value for key, value in stored.items() if key not in ("entries", "files")} == base:
                previous = stored.get("entries")
                require(isinstance(previous, dict) and all(
                    isinstance(etag, str) and bool(etag.strip()) for etag in previous.values()),
                    "invalid journal cache inventory")
                require(isinstance(stored.get("files"), dict) and set(stored["files"]) == set(previous),
                        "invalid journal cache content inventory")
                changed = [name for name in names if previous.get(name) != snapshot[name]]
                # Bound CLI startups; broad changes keep the single batch download.
                if len(changed) <= (JOURNAL_DELTA_REST if self.rest_journals else 32):
                    self.read_journal_cache(cache, previous, stored["files"])
                    delta = changed
        if not reusable:
            if manifest.exists():
                manifest.unlink()
                fd = os.open(self.directory, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            if delta is not None:
                for name in set(previous) - set(names):
                    path = cache / name
                    path.unlink()
                    path.parent.rmdir()
                self.download_journals(cache, delta)
            else:
                if cache.exists():
                    shutil.rmtree(cache)
                cache.mkdir(mode=0o700)
            if names and delta is None:
                pattern = "dispatch/jobs/" + "[0-9a-f]" * 64 + "/record.json"
                self.run([
                    "az", "storage", "blob", "download-batch", "--source", "boinc-handoff",
                    "--destination", str(cache), "--pattern", pattern, "--overwrite", "true",
                    "--account-name", self.config["account"], "--auth-mode", "login",
                    "--only-show-errors", "-o", "none",
                ], "batch journal inventory")
                if self.plan_scope:
                    # A journal another plan created after the listing came down too: left for the
                    # next listing below, which fetches it.
                    for path in list(cache.rglob("record.json")):
                        if str(path.relative_to(cache)) not in snapshot and not path.is_symlink():
                            path.unlink()
                            with contextlib.suppress(OSError):
                                path.parent.rmdir()
        expected = stored["files"] if reusable else {}
        if delta is not None:
            expected = {name: stored["files"][name] for name in names if name not in delta}
        records, checksums = self.read_journal_cache(cache, names, expected)
        if not reusable:
            again = self.journal_inventory()
            settled = 0
            plans = {item["job"]["id"]: item.get("plan") for item in records}
            while again != snapshot:
                # Plans side by side (#1836): another plan's collect or export changed journals
                # while these came down. Fetch the changed ones and list again, a few times; every
                # unchanged one keeps its checked digest. A plan alone still fails at once.
                settled += 1
                require(self.plan_scope and settled <= JOURNAL_SETTLE_TRIES + 1, JOURNAL_CHANGED_MESSAGE)
                moved = [name for name in set(snapshot) | set(again) if snapshot.get(name) != again.get(name)]
                changed = [name for name in again if snapshot.get(name) != again[name]]
                for name in set(snapshot) - set(again):
                    path = cache / name
                    path.unlink(missing_ok=True)
                    with contextlib.suppress(OSError):
                        path.parent.rmdir()
                self.download_journals(cache, changed)
                kept = {name: checksums[name] for name in again if name not in changed}
                snapshot, names = again, list(again)
                identity = {**base, "entries": snapshot}
                records, checksums = self.read_journal_cache(cache, names, kept)
                known = plans
                plans = {item["job"]["id"]: item.get("plan") for item in records}
                if settled > JOURNAL_SETTLE_TRIES:
                    # Other plans' collects keep changing journals faster than a listing comes
                    # down (#2051). The last round is not listed again: the read stands if every
                    # journal that moved belongs to another plan. A plan's own journals change only
                    # in its own tick, so one moving here is a real fault and fails the tick. The
                    # admission lock (#1836) is what keeps another plan from claiming, exporting or
                    # submitting, so a read under it holds every other plan's journals as they
                    # were: a journal still moving through collect counts as it stood, which can
                    # only keep a cap fuller than it is, never emptier.
                    own = self.config["plan"]
                    foreign = all(
                        (plans.get(name.split("/")[2]) or known.get(name.split("/")[2])) not in (None, own)
                        for name in moved)
                    require(foreign, JOURNAL_CHANGED_MESSAGE)
                    print(json.dumps({"event": "boinc_journal_settle_tolerated", "plan": own,
                                      "moved": len(moved), "rounds": settled - 1}, sort_keys=True),
                          file=sys.stderr, flush=True)
                    break
                again = self.journal_inventory()
            save(manifest, {**identity, "files": checksums})
        self._journal_snapshot = snapshot
        self._journal_records = copy.deepcopy(records)
        return records

    @property
    def push_destination(self):
        """Where a queue-fed page's scan goes: the BOINC host when export runs there (#1116),
        else the hand-off container. With `scan_in_place` it may have been left where it was: a
        name with the directories' hash, so that a page pushed so is pushed again once the setting
        is gone or names other directories. The controller's `pushed_to` writes the same."""
        if "export" not in self.onprem_steps:
            return "container"
        roots = self.config.get("scan_in_place")
        if not roots:
            return "onprem"
        return "in-place:" + hashlib.sha256("\n".join(roots).encode()).hexdigest()[:8]

    def push_args(self, skip_truncated=False):
        argv = self.config["push_command"] + [
            "--account", self.config["account"], "--scans-root", self.config["scans_root"],
            "--manifests-root", self.config["manifests_root"],
            "--manifest", self.config["manifests_root"].rstrip("/") + "/" + self.config["manifest"],
        ]
        if self.push_destination != "container" and self.config.get("source") == "queue":
            # Export runs on the BOINC host, so the scans go there over the step command
            # (onprem-step.sh --target scans), not to the hand-off container (#1116).
            argv += ["--to-onprem", "--onprem-env", self.config["env"]]
            if self.config.get("scan_stage"):
                # The host's staging tree is a directory here too: the push copies each scan
                # into it and nothing goes over the step command.
                argv += ["--onprem-stage", self.config["scan_stage"]]
                for root in self.config.get("scan_in_place", ()):
                    argv += ["--in-place", root]
            else:
                for word in self.config["step_command"]:
                    argv += ["--onprem-step-arg", word]
        if skip_truncated:
            argv.append("--skip-truncated")
        return argv

    @timed("export")
    def export(self, pages, job_ids=(), image=None):
        """Export `pages`, pushing again first any whose scan is not where this export reads it.
        Returns {page: why its JP2 is cut short at LoC} for the pages that push found cut short
        (checked as the first push is, with --skip-truncated-scans, #1457): they are not exported,
        and the caller settles them like a first push's. `job_ids` may be a {job id: page} map:
        each execution then reads only its own pages' journals, and a multi-batch one names each
        journal's page (HANDOFF_JOB_PAGES) so each base batch's run reads only its own. A
        `restage` page whose scan the push no longer finds is not exported either: it is in
        `export_gone` after the call, for the caller to give back."""
        queue = self.config.get("source") == "queue"
        self.export_gone = set()
        truncated_pages = {}
        if queue:
            # A page whose scan went to another destination (the export moved on-prem, or back,
            # after it was pushed) is pushed again where this export reads it.
            # An export that reads scans in place still takes a staged one.
            dest = self.push_destination
            readable = {dest, "onprem"} if dest.startswith("in-place:") else {dest}
            # A deadline retry's page (#1417) was pushed for its failed job, days or weeks ago:
            # neither the BOINC host's staged scans (4 days) nor the hand-off container's
            # scans/ (30 days) are kept that long for sure, so it goes again, wherever export
            # reads it. Only an operator's recorded retry names `supersedes`. A page whose job
            # vanished under a submission pause (`restage`) may be as old.
            stale = sorted({page["scan_base"] for page in pages
                            if page.get("scan_base") and (page.get("pushed_to", "container") not in readable
                                                          or page.get("supersedes") or page.get("restage"))})
            if stale:
                # Checked as a first push is (#1457): a scan that was cut short, or became so
                # after its first push, is not sent again.
                found, missing, truncated = self.push_pages(stale)
                # Only a page that is claimed anew in effect, as a first push's: one with a job on
                # record (`supersedes`), or whose export moved, still waits for an operator.
                gone = {page["page"]: page["scan_base"] for page in pages if page.get("restage")
                        and not page.get("supersedes") and page.get("scan_base") in missing}
                require(not set(missing) - set(gone.values()),
                        "a claimed page's scan is gone from the scan server; release it")
                self.export_gone = set(gone)
                pages = [page for page in pages if page["page"] not in gone]
                truncated_pages = {page["page"]: truncated[page["scan_base"]] for page in pages
                                   if page.get("scan_base") in truncated}
                pages = [page for page in pages if page["page"] not in truncated_pages]
                # The push finds each scan's format again: export asks for the file it sent.
                root = self.config["scans_root"].rstrip("/")
                pages = [dict(page, scan=f"{root}/{found[page['scan_base']]}")
                         if page.get("scan_base") in found else page for page in pages]
        if not queue:
            argv = self.push_args()
            for page in pages:
                argv += ["--scan", page["scan"]]
            self.run(argv, "cached scan push", execution_route="azure/scans")
        if not pages:
            return truncated_pages
        # The exporter takes one base batch at a time; queued pages come from many.
        batches = {}
        for page in pages:
            batches.setdefault(page.get("batch") or self.config["batch"], []).append(page)
        root = len(self.config["scans_root"].rstrip("/")) + 1
        jobs_of = {}
        if isinstance(job_ids, dict):
            for job, page in job_ids.items():
                jobs_of.setdefault(page, []).append(job)
        listed = self.config.get("reread_pages", ()) if "reread_list_sha256" in self.config else ()

        def chars(batch, page):
            """What a page adds to the lists below, with a comma an item."""
            sent = [page["page"], page["scan"][root:], batch]
            if page["page"] in listed:
                sent.append(page["page"])
            if page.get("supersedes"):
                sent.append(page["supersedes"])
            for job in jobs_of.get(page["page"], ()):
                sent += [job, page["page"]]
            return sum(len(item) + 1 for item in sent)

        # Each batch with its size; one too large for an execution goes in parts.
        groups, sizes = [], []
        for batch, group in sorted(batches.items()):
            groups.append((batch, []))
            sizes.append(0)
            for page in group:
                more = chars(batch, page)
                if groups[-1][1] and sizes[-1] + more > EXPORT_LIST_CHARS:
                    groups.append((batch, []))
                    sizes.append(0)
                groups[-1][1].append(page)
                sizes[-1] += more
        if self.batch_export and len(batches) > 1:
            # One execution per EXPORT_BATCHES batches: HANDOFF_BATCHES names each page's batch,
            # in HANDOFF_PAGES' order, and the job exports each batch on its own, going on past
            # one that fails (#1055). The cap keeps an execution well inside the job's timeout.
            # With export_together the job first tries one export run for them all (#2387).
            most = EXPORT_TOGETHER_BATCHES if self.export_together else EXPORT_BATCHES
            together, count, used = [], 0, 0
            for (batch, group), more in zip(groups, sizes):
                if not together or count == most or used + more > EXPORT_LIST_CHARS:
                    together.append((None, []))
                    count, used = 0, 0
                together[-1][1].extend((batch, page) for page in group)
                count, used = count + 1, used + more
            groups = together
        else:
            groups = [(batch, [(batch, page) for page in group]) for batch, group in groups]
        job_pages = job_ids if isinstance(job_ids, dict) else None
        for batch, group in groups:
            ids = list(job_ids)
            if job_pages is not None:
                in_group = {page["page"] for _, page in group}
                ids = [job for job in ids if job_pages[job] in in_group]
            variables = dict(
                HANDOFF_PAGES=",".join(page["page"] for _, page in group),
                HANDOFF_PLAN=self.config["plan"],
                HANDOFF_MANIFEST=self.config["manifest"], ENGINE_IMAGE=image or self.config["image"],
                HANDOFF_SCANS=",".join(page["scan"][root:] for _, page in group),
                HANDOFF_JOBS=",".join(ids))
            if batch is None:
                variables["HANDOFF_BATCHES"] = ",".join(b for b, _ in group)
                if self.export_together:
                    variables["EXPORT_TOGETHER"] = "1"
                if job_pages is not None and ids:
                    variables["HANDOFF_JOB_PAGES"] = ",".join(job_pages[job] for job in ids)
            else:
                variables["HANDOFF_BATCH"] = batch
            if queue:
                variables["HANDOFF_CLAIMS"] = "1"
                if self.push_destination.startswith("in-place:"):
                    variables["HANDOFF_SCANS_IN_PLACE"] = "1"
            retried = sorted({page["supersedes"] for _, page in group if page.get("supersedes")})
            if retried:
                variables["HANDOFF_DEADLINE_RETRIES"] = ",".join(retried)
            if "page_deadline_secs" in self.config:
                variables["HANDOFF_TIMEOUT_SECS"] = str(self.config["page_deadline_secs"])
            if self.config.get("column_cut"):
                variables["HANDOFF_COLUMN_CUT"] = "1"
            if "reread_list_sha256" in self.config:
                # A plan with a re-read list (#2122) names it to every export, so the export
                # refuses a page reserved as a re-read off another list, or off none of the
                # group's own pages; it marks the group's listed pages' jobs.
                variables["HANDOFF_REREAD_LIST_SHA256"] = self.config["reread_list_sha256"]
                rereads = [page["page"] for _, page in group if page["page"] in self.config["reread_pages"]]
                if rereads:
                    variables["HANDOFF_REREAD_PAGES"] = ",".join(rereads)
            self.step("handoff", "export", **variables)
        return truncated_pages

    @timed("claim")
    def claim(self, count):
        """Take up to `count` usable pages off the work queues: one claim step per WIDE_STEP_IDS,
        stopping early once a step takes fewer than it asked for (the queues ran dry). A later
        step's failure keeps the claims the earlier ones made (ClaimFailed carries them all).
        A step that found ocr-sync's lock held ends the claim when earlier steps took pages: they
        go out now, and the next tick claims the rest. With none taken it is asked again; none
        starts once those steps and the pauses between them have taken SYNC_LOCK_WAIT_SECONDS,
        not counting a wait for the hand-off lock, or once the claim has taken CLAIM_SECONDS
        besides. A SIGTERM in a later step carries the earlier steps' claims out as `claims` on
        Terminated."""
        claims = []
        self.sync_lock_busy = False
        started = last = time.monotonic()
        waited = 0.0  # on ocr-sync's lock, those steps included: not counted as claiming
        while len(claims) < count:
            want = min(WIDE_STEP_IDS, count - len(claims))
            self.last_claim_summary = None
            try:
                got = self.claim_step(want)
            except Terminated as error:
                error.claims = claims
                raise
            except ClaimFailed as error:
                raise ClaimFailed(str(error), claims + error.claims) from error
            except (ValueError, KeyError, TypeError, OSError, RuntimeError) as error:
                if claims:
                    # As main() reports it: no paths or command output from an I/O error.
                    message = str(error) if isinstance(error, (ValueError, RuntimeError)) \
                        else type(error).__name__
                    raise ClaimFailed(message, claims) from error
                raise
            claims += got
            before, last = last, time.monotonic()
            if (self.last_claim_summary or {}).get("sync_lock_busy") is True:
                waited += min(last - before, SYNC_BUSY_STEP_SECONDS)
                if (claims or waited + SYNC_LOCK_PAUSE_SECONDS >= SYNC_LOCK_WAIT_SECONDS
                        or last - started - waited > CLAIM_SECONDS):
                    self.sync_lock_busy = True
                    break
                time.sleep(SYNC_LOCK_PAUSE_SECONDS)  # no claims to lose to a SIGTERM here
                before, last = last, time.monotonic()
                waited += last - before
                continue
            if last - started - waited > CLAIM_SECONDS:
                # Out of time: keep what was taken and start no new step.
                break
            if len(got) < want:
                # The queues ran dry, unless the step stopped at its receive budget with more
                # to read (#1751): then go on while there is time.
                summary = self.last_claim_summary or {}
                if summary.get("budget_spent") is not True:
                    break
        return claims

    def publish_held(self, pages):
        """Put this plan's held-pages list (doc id -> message sha256s) in the hand-off container
        for the claim step, when it differs from the one this state directory last put there:
        in parts of at most HELD_PAGES_PER_PART pages, <prefix><plan>.<NNNN>.json, each well
        inside the reader's 64 MiB, and then the plan's parts from a longer list go. Only this
        plan writes its own parts, under the hand-off container's controller lease."""
        plan = self.config["plan"]
        items = sorted(pages.items())
        parts = {}
        for number, start in enumerate(range(0, len(items), HELD_PAGES_PER_PART)):
            parts[f"{HELD_PAGES_PREFIX}{held_pages_stem(plan)}.{number:04d}.json"] = (json.dumps(
                {"schema_version": 1, "pages": dict(items[start:start + HELD_PAGES_PER_PART])},
                sort_keys=True, separators=(",", ":")) + "\n").encode()
        # The marker names where the list went as well as what it holds, so a state directory
        # reused after switching between Azure, a local root and --ssh-reads publishes again.
        if self.ssh_reads:
            # handoff_url is the same path on every host: the runner says which host it is.
            runner = " ".join(self.config.get("step_command") or ())
            destination = f"ssh:{runner}:{self.handoff_url}"
        elif self.handoff_root is not None:
            destination = f"root:{self.handoff_root}"
        else:
            destination = f"azure:{self.config['account']}"
        digest = hashlib.sha256(destination.encode() + b"\0" + b"".join(
            name.encode() + b"\n" + body for name, body in parts.items())).hexdigest()
        marker = self.directory / "held-pages.sha256"
        try:
            if marker.read_text().strip() == digest:
                return False
        except OSError:
            pass
        # These writes check neither holder nor generation, so a controller that lost the lock
        # could change the list a successor relies on. Until they go through a fenced host step
        # (write-held-pages, with --ssh-reads), the local lock refuses to publish.
        if self.local_lock and not self.ssh_reads:
            raise RuntimeError("--local-lock cannot publish held pages yet: the write is not fenced")
        mine = f"{HELD_PAGES_PREFIX}{held_pages_stem(plan)}."
        if self.ssh_reads:
            # The BOINC host writes them: the parts go in as JSON on stdin, which the step
            # checks and renames into place, then it removes this plan's longer-list parts.
            self.step("handoff", "write-held-pages", HELD_PLAN=plan,
                      _stdin=json.dumps({"parts": {name: body.decode() for name, body in parts.items()}}))
        elif self.handoff_root is not None:
            directory = self.handoff_root / HELD_PAGES_PREFIX
            directory.mkdir(parents=True, exist_ok=True)
            for name, body in parts.items():
                staged = directory / ".held-pages.tmp"
                staged.write_bytes(body)
                os.replace(staged, self.handoff_root / name)
            there = [f"{HELD_PAGES_PREFIX}{path.name}" for path in directory.glob(f"{held_pages_stem(plan)}.*.json")]
            for name in there:
                if name not in parts:
                    (self.handoff_root / name).unlink()
        else:
            staged = self.directory / "held-pages.json"
            for name, body in parts.items():
                staged.write_bytes(body)
                self.az("upload", "--name", name, "--file", str(staged), "--overwrite", "true",
                        "--content-type", "application/json", "-o", "none")
            there = json.loads(self.az("list", "--prefix", mine, "--num-results", "*",
                                       "--query", "[].name", "-o", "json") or "[]")
            for name in there:
                if name not in parts and name.startswith(mine) and name.endswith(".json"):
                    self.az("delete", "--name", name, "-o", "none")
        marker.write_text(digest + "\n")
        return True

    def claim_step(self, count):
        """Take up to `count` (at most WIDE_STEP_IDS) pages: one hand-off claim step."""
        nonce = uuid.uuid4().hex
        failure = None
        languages = self.config.get("claim_languages")
        languages = list(languages) + self.extra_claim_languages if languages else None
        if languages:
            languages = [language for language in languages if language not in self.skip_claim_languages]
        try:
            self.step("handoff", "claim", HANDOFF_MANIFEST=self.config["manifest"], CLAIM_NONCE=nonce,
                      CLAIM_MAX=count, CLAIM_QUEUES=",".join(self.config["claim_queues"]),
                      CLAIM_LEASE_HOURS=self.config["lease_hours"],
                      **({"CLAIM_LANGUAGES": ",".join(languages)} if languages else {}))
        except RuntimeError as error:
            # Messages taken before the failure are hidden now and their claims are written:
            # record them if the job got as far as its summary, then stop the tick.
            failure = error
        try:
            summary = self.blob("scheduler/claims.json")
            require(summary.get("schema_version") == 1 and summary.get("nonce") == nonce,
                    "stale/concurrent claim summary; another controller may be active")
        except (RuntimeError, ValueError) as error:
            if failure:
                raise_transport_errors([failure, error])
            raise
        self.last_claim_summary = summary
        if failure:
            raise ClaimFailed(str(failure), summary["claims"]) from failure
        # `sync_lock_busy`: ocr-sync held its lock past claim pull's wait, so the step took nothing
        # and the queues may not be dry. claim() stops there and the next tick asks again.
        settled = {key: summary.get(key) for key in ("received", "held", "hidden", "skipped", "budget_spent",
                                                     "sync_lock_busy")
                   if key in summary}
        if settled:
            try:
                print(json.dumps({"event": "boinc_batch_claim_step", "schema_version": 1,
                                  "asked": count, "claimed": len(summary["claims"]), **settled},
                                 sort_keys=True), file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass
        return summary["claims"]

    def push_pages(self, bases, skip_truncated=None):
        """push_page_step for each STEP_IDS of `bases`, merged: one push run stays well inside
        its timeout however many pages a tick handles."""
        found, missing, truncated = {}, [], {}
        for group in chunks(bases):
            f, m, t = self.push_page_step(group, skip_truncated)
            found.update(f)
            missing += m
            truncated.update(t)
        return found, missing, truncated

    @timed("push")
    def push_page_step(self, bases, skip_truncated=None):
        """Push the cached scans of claimed pages, finding each one's format on the scan server.
        Returns ({base: path under scans/}, [bases with no cached scan], {base: why its JP2 is
        cut short at LoC}); the last is empty unless the JP2s are checked (skip_truncated)."""
        check = self.skip_truncated if skip_truncated is None else skip_truncated
        argv = self.push_args(skip_truncated=check)
        for base in bases:
            # The script names a page by where the fetcher files it under keep/, without "keep/".
            require(base.startswith("keep/"), "claimed scan is not under keep/")
            argv += ["--keep-page", base[len("keep/"):]]
        route = "onprem" if "--to-onprem" in argv else "azure"
        output = self.run(argv, "cached scan push", ok=(0, 3), execution_route=f"{route}/scans")
        pushed, missing, truncated = {}, [], {}
        for line in output.splitlines():
            kind, _, value = line.partition(" ")
            if kind == "pushed":
                pushed[value] = value
            elif kind == "missing":
                missing.append("keep/" + value)
            elif kind == "truncated" and check:
                page, _, reason = value.partition(" ")
                truncated["keep/" + page] = reason
        found = {}
        for base in bases:
            match = [rel for rel in pushed if rel.startswith(f"{base}.")]
            if match:
                found[base] = match[0]
        require(set(found) | set(missing) | set(truncated) == set(bases)
                and len(found) + len(missing) + len(truncated) == len(bases),
                "scan push did not account for every claimed page")
        counts = self.timings.scan_pages.setdefault(route, {"pushed": 0, "missing": 0})
        counts["pushed"] += len(found)
        counts["missing"] += len(missing)
        if truncated:
            counts["source_truncated"] = counts.get("source_truncated", 0) + len(truncated)
        return found, missing, truncated

    @timed("release")
    def release(self, claims):
        """Give held claims' pages back to the queue: `claims` are (doc id, message sha256 or None,
        claimed_at or None), as `renew` takes them. The step leaves a page alone whose claim is
        another one by now (#2667); without a message it can't tell."""
        entries = [":".join(part for part in (doc_id, message, claimed_at if message else None) if part)
                   for doc_id, message, claimed_at in claims]
        for group in chunks(entries):
            self.step("handoff", "release", HANDOFF_DOCS=",".join(group))

    @timed("renew")
    def renew(self, claims, lock_wait_secs=None):
        """Extend the leases of held claims (#2146), at most `renew_batch`: `claims` are (doc id,
        message sha256, claimed_at or None). One hand-off renew step; returns its summary, which
        names the claims renewed (with their new lease_until) and those no longer held. A failed
        step raises, once its summary is read if it got that far: the claims it renewed hold new
        receipts already."""
        require(len(claims) <= (self.renew_batch or RENEW_BATCH), "too many claims for one renew step")
        nonce = uuid.uuid4().hex
        entries = [renew_entry(*claim) for claim in claims]
        require(len(",".join(entries)) <= RENEW_LIST_CHARS, "too long a list for one renew step")
        failure = None
        try:
            self.step("handoff", "renew", _lock_wait_secs=lock_wait_secs,
                      HANDOFF_RENEW=",".join(entries), RENEW_NONCE=nonce,
                      CLAIM_LEASE_HOURS=self.config["lease_hours"])
        except RuntimeError as error:
            failure = error
        # The step writes under the plan's own reports when the runner scopes it (PLAN_SCOPE).
        scoped = bool(self.plan_scope and "renew" in self.onprem_steps and self.config.get("step_command"))
        name = f"scheduler/plans/{self.config['plan']}/renew.json" if scoped else "scheduler/renew.json"
        try:
            summary = self.blob(name)
            require(isinstance(summary, dict) and summary.get("schema_version") == 1
                    and summary.get("nonce") == nonce, "stale/concurrent renew summary")
        except (RuntimeError, ValueError, OSError) as error:
            if failure:
                raise_transport_errors([failure, error])
            raise
        if failure:
            summary["step_failed"] = str(failure)
        return summary

    @timed("retire-settled")
    def retire_settled(self, claims, confirm, rereads=(), settled=(), lock_wait_secs=None):
        """Retire settled claims (stale-claim design, 13 Dec 2026), at most STEP_IDS: `claims`
        are (doc id, message sha256, job id). One hand-off retire-settled step, a dry run unless
        `confirm`; returns its summary, which lists each claim as retirable, retired or
        already_retired (`settled`) or `refused`, with why. `rereads` (confirm only), as (doc id,
        newer message sha256, its claimed_at, job id), are newer messages for those pages: each
        one whose page is retired in the step and whose claim is still that message (sha256 and
        claimed_at) gets the ledger outcome already_imported and its message deleted; the
        summary's `rereads` lists each with `done` or `why`. `settled` (confirm only), in the
        same form, are claims a journal of their page settled for good (settle_claims): each
        one the step finds so (the job published, or a first attempt; the ledger's latest
        outcome for the page an import) gets already_imported and its message deleted; the
        summary's `settled_claims` lists each. `lock_wait_secs` shortens the wait for the
        hand-off lock. A step that finds ocr-sync holding its lock changes nothing. With
        `rereads`, whose newer messages stay hidden if nothing settles them, it is asked again
        after a pause with no hand-off lock held, until those steps and pauses have taken
        SYNC_LOCK_WAIT_SECONDS, not counting a wait for the hand-off lock (as claim does); without,
        a later tick settles the same claims. A failed step, or a lock still held, raises."""
        waited = 0.0  # on ocr-sync's lock, those steps included
        while True:
            started = time.monotonic()
            summary = self.retire_settled_step(claims, confirm, rereads, settled, lock_wait_secs)
            if summary.get("sync_lock_busy") is not True:
                return summary
            waited += min(time.monotonic() - started, SYNC_BUSY_STEP_SECONDS) + SYNC_LOCK_PAUSE_SECONDS
            if not rereads or waited >= SYNC_LOCK_WAIT_SECONDS:
                raise RuntimeError("retire-settled changed nothing: another run holds the ocr-sync lock")
            time.sleep(SYNC_LOCK_PAUSE_SECONDS)

    def retire_settled_step(self, claims, confirm, rereads, settled, lock_wait_secs):
        """One step of retire_settled; returns its summary."""
        require(0 < len(claims) + len(settled) and len(claims) <= STEP_IDS,
                "retire-settled takes 1 to STEP_IDS claims a step")
        require(len(rereads) <= STEP_IDS and (confirm or not rereads), "re-reads are settled only when confirmed")
        require(len(settled) <= STEP_IDS and (confirm or not settled), "settled claims are settled only when confirmed")
        nonce = uuid.uuid4().hex
        variables = {"RETIRE_NONCE": nonce}
        if claims:
            variables["HANDOFF_RETIRE"] = ",".join(f"{doc}:{message}:{job}" for doc, message, job in claims)
        if settled:
            variables["HANDOFF_SETTLED"] = ",".join(f"{doc}:{message}:{claimed_at}:{job}"
                                                    for doc, message, claimed_at, job in settled)
        if confirm:
            variables["RETIRE_CONFIRM"] = "1"
        if rereads:
            variables["HANDOFF_REREAD"] = ",".join(f"{doc}:{message}:{claimed_at}:{job}"
                                                   for doc, message, claimed_at, job in rereads)
        self.step("handoff", "retire-settled", _lock_wait_secs=lock_wait_secs, **variables)
        scoped = bool(self.plan_scope and "retire-settled" in self.onprem_steps and self.config.get("step_command"))
        name = (f"scheduler/plans/{self.config['plan']}/retire-settled.json" if scoped
                else "scheduler/retire-settled.json")
        summary = self.blob(name)
        require(isinstance(summary, dict) and summary.get("schema_version") == 1
                and summary.get("nonce") == nonce and summary.get("confirm") is bool(confirm),
                "stale/concurrent retire-settled summary")
        return summary

    @timed("dead-letter")
    def dead_letter(self, job_ids):
        """Pages whose workunit failed for good go to ocr-deadletter (#1154), each dead letter
        saying why from its job's journal (#1159)."""
        self.step("handoff", "dead-letter", JOB_IDS=",".join(job_ids))

    @timed("dead-letter-truncated")
    def dead_letter_truncated(self, claims):
        """Claimed pages whose scan LoC holds cut short (#1457) go to ocr-deadletter unexported:
        `claims` are (doc id, sha256 of the message claimed), so a newer claim isn't taken."""
        self.step("handoff", "dead-letter",
                  SOURCE_TRUNCATED_DOCS=",".join(f"{doc_id}:{message}" for doc_id, message in claims))

    @timed("submit")
    def submit(self, job_id, **pin):
        self.step("bridge", "submit-remote", JOB_ID=job_id,
                  HANDOFF_URL=self.handoff_url, **pin)

    @timed("collect")
    def collect(self, job_id, spool):
        """One job's spool-out, then its collect if that passed. A failure that tried nothing on
        the job has it as `uncollected` (see collect_batch)."""
        errors = []
        if not self.spool_out_group([(job_id, spool)], errors):
            errors[0].uncollected = [job_id]
        if errors:
            raise errors[0]
        try:
            self.step("handoff", "collect", JOB_ID=job_id)
        except StepLockTimeout as error:
            error.uncollected = [job_id]
            raise

    @timed("submit")
    def submit_batch(self, job_ids, units=None, pin=None):
        """Submit these jobs: one bridge execution for all of them when batch_submit is on.
        The bridge stops at the first failure, as one execution per job would have. With
        `units` (lists of job ids, from units_of) holding a group of more than one, each group
        is one OCR bundle workunit (#1059): JOB_UNITS, one execution per unit, or one for all of
        them when batch_submit is on. Units of one page each go as JOB_IDS, one after another,
        so a page that can't be pulled doesn't hold back the ones before it. Both are pinned to
        `pin`, by default the plan's bundle_app_version."""
        if not job_ids:
            return
        if units:
            pin = pin or self.config["bundle_app_version"]
        if units and any(len(unit) > 1 for unit in units):
            url = self.handoff_url
            groups = unit_steps(units) if self.batch_submit else [[unit] for unit in units]
            for group in groups:
                self.step("bridge", "submit-remote",
                          JOB_UNITS=",".join("+".join(unit) for unit in group),
                          BUNDLE_APP_VERSION=pin, HANDOFF_URL=url)
            return
        pin = {"BUNDLE_APP_VERSION": pin} if units else {}
        if not self.batch_submit:
            for job_id in job_ids:
                self.submit(job_id, **pin)
            return
        for group in chunks(job_ids):
            self.step("bridge", "submit-remote", JOB_IDS=",".join(group),
                      HANDOFF_URL=self.handoff_url, **pin)

    @timed("submit")
    def submit_native(self, units):
        """Submit (job id, host id) pairs as usnm_ocr_native units, each assigned to its host
        (#1780): NATIVE_UNITS, one bridge execution a step. The bridge creates a unit only if the
        trust list admits its host, and stops at the first failure."""
        for group in chunks(units):
            self.step("bridge", "submit-remote",
                      NATIVE_UNITS=",".join(f"{job_id}={host}" for job_id, host in group),
                      HANDOFF_URL=self.handoff_url)

    @timed("collect")
    def collect_batch(self, pairs, budget_seconds=None):
        """Collect these (job, spool) pairs. `budget_seconds` (both flags on) is collect_budgeted's
        time limit; it returns the pairs tried, all of them otherwise. With both flags off, exactly the per-job flow
        (spool-out then collect, job by job, stopping at the first failure). Batched, a job
        whose spool-out failed doesn't stop collection: every job is still collected (that one
        then fails in its own collect), and the first failure is raised only after all of them
        were tried, so one held page never keeps the others unpublished. But a group is collected
        only if its spool-out sent the trust list after the group's results (#2738): with an older
        list, a result of a host held since could be published. The failure has the jobs left out
        for that, and those whose collect never got the host's step lock, as `uncollected`:
        nothing was tried on them."""
        if not pairs:
            return pairs
        if budget_seconds is not None:
            require(self.batch_spool_out and self.batch_collect, COLLECT_BUDGET_NEEDS)
            return self.collect_budgeted(pairs, budget_seconds)
        if not (self.batch_spool_out or self.batch_collect):
            attempted = []
            for job_id, spool in pairs:
                attempted.append(job_id)
                try:
                    self.collect(job_id, spool)
                except RuntimeError as error:
                    # The jobs after this one were not tried: the tick tells them by this.
                    error.attempted = attempted
                    raise
            return pairs
        errors, ready, uncollected = [], [], []
        if self.batch_spool_out:
            for group in chunks(pairs):
                if self.spool_out_group(group, errors):
                    ready += group
                else:
                    uncollected += [job_id for job_id, _ in group]
        else:
            for job_id, spool in pairs:
                failures = len(errors)
                if not self.spool_out_group([(job_id, spool)], errors):
                    uncollected.append(job_id)
                elif len(errors) == failures:
                    ready.append((job_id, spool))
        if self.batch_collect:
            for group in chunks(ready):
                if not self.collect_group(group, errors):
                    uncollected += [job_id for job_id, _ in group]
        else:
            for job_id, _ in ready:
                try:
                    self.step("handoff", "collect", JOB_ID=job_id)
                except RuntimeError as error:
                    errors.append(error)
                    if isinstance(error, StepLockTimeout):
                        uncollected.append(job_id)
        if errors:
            errors[0].uncollected = uncollected
            raise_transport_errors(errors)
        return pairs

    def spool_out_group(self, group, errors):
        """Whether the group may be collected: its trust list went up after its results. The step
        succeeds only then; one that failed says so, with this call's nonce, when only jobs did."""
        nonce = uuid.uuid4().hex
        try:
            self.step("bridge", "spool-out", BATCH_NONCE=nonce,
                      HANDOFF_SPOOLS=",".join(f"{j}={s}" for j, s in group), HANDOFF_URL=self.handoff_url)
        except RuntimeError as error:
            errors.append(error)
            return nonce in getattr(error, "trust_current", ())
        return True

    def collect_group(self, group, errors):
        """Whether the step ran: one that never got the host's step lock tried none of them."""
        parallel = {"COLLECT_PARALLEL": str(self.collect_parallel)} if self.collect_parallel > 1 else {}
        if self.collect_group_jobs is not None:
            parallel["COLLECT_GROUP_JOBS"] = str(self.collect_group_jobs)
        try:
            self.step("handoff", "collect", JOB_IDS=",".join(j for j, _ in group), **parallel)
        except RuntimeError as error:
            errors.append(error)
            return not isinstance(error, StepLockTimeout)
        return True

    def collect_budgeted(self, pairs, budget_seconds):
        """Collect group by group (spool-out, then collect), starting no new group once
        `budget_seconds` have passed. The first group always runs and a started one is finished,
        so every tick makes progress. Returns the pairs tried; a failure is raised after the last
        group, as in collect_batch, with those pairs on it as `tried`."""
        started = time.monotonic()
        tried, errors, uncollected = [], [], []
        for group in chunks(pairs):
            if tried and time.monotonic() - started >= budget_seconds:
                break
            tried += group
            if not (self.spool_out_group(group, errors) and self.collect_group(group, errors)):
                uncollected += [job_id for job_id, _ in group]
        if errors:
            errors[0].uncollected = uncollected
            for error in errors:
                error.tried = tried
            raise_transport_errors(errors)
        return tried

    @timed("status")
    def server_status(self, url=None, path=None):
        path = self.status_file if path is None else path
        if path is not None:
            try:
                raw = Path(path).read_bytes()
            except OSError as error:
                raise RuntimeError("server status file read failed; inspect the path privately") from error
            return parse_server_status(raw)
        target_url = url or self.status_url or self.config.get("server_status_url")
        if not target_url:
            return None
        _validate_status_url(target_url)
        try:
            with urllib.request.urlopen(target_url, timeout=15) as response:
                raw = response.read(MAX_STATUS_BYTES + 1)
        except OSError as error:
            raise RuntimeError("server status fetch failed; inspect the endpoint privately") from error
        return parse_server_status(raw)


def ocr_workunit_counts(snapshot, pending_jobs):
    """(pending OCR workunits, pages beyond one per workunit). An inventory that predates
    bundles has no pending_ocr_workunits: every pending page is its own workunit."""
    workunits = snapshot.get("pending_ocr_workunits", len(pending_jobs))
    require(type(workunits) is int and 0 <= workunits <= len(pending_jobs) and
            (workunits > 0 or not pending_jobs), "invalid pending OCR workunit count")
    return workunits, len(pending_jobs) - workunits


def served_versions(app_versions):
    """{(platform, plan class): (published, loaded)} for usnm_ocr, from the inventory's
    ocr_app_versions (#1687): the version numbers not deprecated in the database, and those of
    them BOINC's feeder loads. As stock sched_shmem.cpp does, that is every one at or above the
    app's min_version when it is set, and otherwise only the highest in its platform and plan
    class. A workunit pinned with app_version_num gets only a loaded version of that number, so
    work pinned to any other one is never sent; a held (deprecated) version isn't loaded at all."""
    require(isinstance(app_versions, dict) and set(app_versions) == {"min_version", "versions"}
            and type(app_versions["min_version"]) is int and app_versions["min_version"] >= 0
            and isinstance(app_versions["versions"], list), "invalid app version inventory")
    published = {}
    for entry in app_versions["versions"]:
        require(isinstance(entry, dict) and set(entry) == {"platform", "plan_class", "version_num"}
                and isinstance(entry["platform"], str) and isinstance(entry["plan_class"], str)
                and type(entry["version_num"]) is int and entry["version_num"] > 0,
                "invalid app version inventory")
        published.setdefault((entry["platform"], entry["plan_class"]), set()).add(entry["version_num"])
    minimum = app_versions["min_version"]
    return {key: (numbers, {n for n in numbers if n >= minimum} if minimum else {max(numbers)})
            for key, numbers in published.items()}


def pinned_version_problem(snapshot, pin):
    """Why BOINC wouldn't send a unit pinned to usnm_ocr version `pin`, or None when it would
    (#1687): `pin` must be published and loaded wherever it is published. None too when the
    inventory predates the check (a server image without ocr_app_versions); the tick says so."""
    if "ocr_app_versions" not in snapshot:
        return None
    served = served_versions(snapshot["ocr_app_versions"])
    minimum = snapshot["ocr_app_versions"]["min_version"]

    def where(platform, plan):
        return platform + (f" ({plan})" if plan else "")
    if minimum and pin < minimum:
        excluded = sorted(where(*key) for key, (numbers, _) in served.items() if pin in numbers)
        return (f"bundle_app_version {pin} is below usnm_ocr's min_version {minimum}, so the feeder "
                f"loads it nowhere{' (published on ' + ', '.join(excluded) + ')' if excluded else ''}: "
                f"units pinned to it would go unsent. Lower min_version to {pin} or below "
                "(app-version-hold.php --action min-version) or rotate the plan onto a loaded version")
    outranked = sorted(f"{max(loaded)} on {where(platform, plan)}"
                       for (platform, plan), (numbers, loaded) in served.items()
                       if pin in numbers and pin not in loaded)
    if outranked:
        return (f"bundle_app_version {pin} is not the usnm_ocr version the scheduler sends: "
                f"{', '.join(outranked)} outranks it, so units pinned to {pin} would go unsent. "
                "Hold the newer version (boinc/scripts/app-version-hold.php) or rotate the plan onto it")
    if not any(pin in loaded for _, loaded in served.values()):
        return (f"bundle_app_version {pin} is not a usnm_ocr version the scheduler loads: it isn't "
                "published, or it is held (deprecated). Release it or rotate the plan")
    return None


def column_cut_version_problem(snapshot, minimum):
    """Why a column-cut plan (#2122) may not submit, or None: every usnm_ocr version the feeder
    loads for page work must be `minimum` or newer, since a worker older than engine.column_cut
    refuses the job and a single-page unit is sent with any loaded version. Line versions
    (docker_lines) serve only line jobs' batch and don't count. An inventory without
    ocr_app_versions can't show it, so it is a problem too."""
    if "ocr_app_versions" not in snapshot:
        return ("the inventory has no ocr_app_versions (a server image from before #1687), so it "
                "can't show that no usnm_ocr version older than column_cut_app_version is sent")
    older = sorted(f"{version} on {platform}" + (f" ({plan})" if plan else "")
                   for (platform, plan), (_, loaded) in served_versions(snapshot["ocr_app_versions"]).items()
                   if plan != "docker_lines"
                   for version in loaded if version < minimum)
    if older:
        return (f"usnm_ocr {', '.join(older)} is loaded and older than column_cut_app_version "
                f"{minimum}: its worker would refuse column-cut jobs. Raise min_version "
                "(app-version-hold.php --action min-version) or hold the older versions first")
    return None


def pin_of(config, record):
    """The usnm_ocr version a job's unit is pinned to: its own worker's, else the plan's present one."""
    return worker_pins(config).get(record["job"].get("engine", {}).get("image"),
                                   config.get("bundle_app_version"))


def units_of(config, records):
    """Split the records to submit into workunits (#1059): by queue, page deadline (a bundle's
    pages share one, #1159) and pinned version, in their order, into groups of at most that queue's pages_per_unit
    (1, a page alone, by default). unit_pages_now replaces that number for units made from now on."""
    sizes = {**config.get("pages_per_unit", {}), **config.get("unit_pages_now", {})}
    groups = {}
    for record in records:
        queue = QUEUE_OF_REASON.get(record["job"]["message"].get("reason"), "ocr-bulk")
        deadline = record["job"].get("engine", {}).get("timeout_secs")
        groups.setdefault(queue, {}).setdefault((deadline, pin_of(config, record)), []).append(record["job"]["id"])
    units = []
    for queue in QUEUES:
        size = sizes.get(queue, 1)
        for ids in groups.get(queue, {}).values():
            units += [ids[i:i + size] for i in range(0, len(ids), size)]
    return units


def deadline_retried(page, roots, deadline_retries):
    """A page's root journals when each after the first is an operator's deadline retry of the
    one before (#1417): the failed job names the newer message's queued_at and deadline in the
    controller's state (QueueFeed.deadline_retry), and exactly one journal has them. The last one
    may have none yet: its retry was taken but its export hasn't journaled the new job, which the
    next tick exports again. Returns the last one alone, or the roots as they are when they don't
    form that one chain."""
    def key(queued_at, timeout_secs):
        return (queued_at, timeout_secs) if isinstance(queued_at, str) and type(timeout_secs) is int else None

    by_key = {}
    for record in roots:
        job = record["job"]
        found = key(job["message"].get("queued_at"), job["engine"].get("timeout_secs"))
        if found is not None:
            by_key.setdefault(found, []).append(record)
    after = {}
    for record in roots:
        entry = deadline_retries.get(record["job"]["id"])
        if not isinstance(entry, dict):
            continue
        matching = by_key.get(key(entry.get("queued_at"), entry.get("timeout_secs")), [])
        followers = [other for other in matching if other is not record]
        if entry.get("page") != page or record["stage"] != "failed" or len(followers) > 1:
            return roots
        if followers:
            after[record["job"]["id"]] = followers[0]
    starts = [record for record in roots
              if not any(record is follower for follower in after.values())]
    if len(starts) != 1:
        return roots
    chain = [starts[0]]
    while chain[-1]["job"]["id"] in after and len(chain) <= len(roots):
        chain.append(after[chain[-1]["job"]["id"]])
    if len(chain) != len(roots) or len({record["job"]["id"] for record in chain}) != len(roots):
        return roots
    return [chain[-1]]


PSU_BATCH_PREFIX = "psu_"


def of_another_source(config, record):
    """Whether another plan's journal `record` reads a Penn State scan (#1592) for a plan whose
    own pages are LoC's. The two can share a page key, but not a scan, and a Penn State result is
    always held: it neither owns nor settles the LoC page. A plan of one Penn State batch still
    conflicts with another plan's journal of its page."""
    return (str(record["job"]["message"].get("batch", "")).startswith(PSU_BATCH_PREFIX)
            and not str(config.get("batch") or "").startswith(PSU_BATCH_PREFIX))


def rereads_past(config, record):
    """Whether this plan reads past another plan's journal `record` (#2122): the page is on
    this plan's re-read list, and that journal read it without the cut and is settled for good:
    published, kept by a held scope or in an archived run. A whole-page journal still in flight
    stays a conflict, so the old plan is drained before its pages are re-read; nothing else
    (archive_history's collisions, the other plan's own tick) has to know about the re-read."""
    job = record["job"]
    return (job["message"]["page"] in config.get("reread_pages", ())
            and job.get("engine", {}).get("column_cut") is not True
            and (record.get("stage") == "published" or kept_by_policy(record)
                 or bool(record.get("archived_run"))))


def reread_past_jobs(config, records, deadline_retries=None):
    """The (plan, job id) of each other plan's journal this plan reads past (#2122), judged by its
    retry lineage's current job: a failed whole-page journal whose reviewed retry (#1328) or
    deadline retry (#1417) is published is read past with it, and one whose retry is still in
    flight stays a conflict. A lineage is followed only while each failed journal has exactly
    one successor: a reviewed retry that names it (`retry.previous_job`, `job.retry_of`) for the
    same page at the next attempt, or the one root journal of the same plan and page that its
    deadline retry binding names by the newer message's queued_at and deadline
    (`deadline_retries`: plan -> that plan's controller state of that name, as
    deadline_retried reads it). A plan missing from `deadline_retries` was not inspected, so
    its deadline retries aren't followed. Anything else is judged as it stands. Ownership
    (`owned_records`), the tick's export filter and archive_history's collisions all use this
    set. A Penn State journal (`of_another_source`) is always read past."""
    listed = config.get("reread_pages", ())
    foreign = [record for record in records if record["plan"] != config["plan"]
               and record["job"]["message"]["page"] in listed]
    children = {}
    roots = {}
    for record in foreign:
        previous = (record.get("retry") or {}).get("previous_job")
        if previous:
            children.setdefault((record["plan"], previous), []).append(record)
        else:
            job = record["job"]
            roots.setdefault((record["plan"], job["message"]["page"], job["message"].get("queued_at"),
                              job.get("engine", {}).get("timeout_secs")), []).append(record)

    def follows(parent, child):
        job, before = child["job"], parent["job"]
        return (job.get("retry_of") == before["id"]
                and job["message"]["page"] == before["message"]["page"]
                and type(job.get("attempt")) is int
                and job["attempt"] == next_attempt(before))

    def successor(current):
        """The failed `current`'s one successor; None when it has none; False when its
        deadline retry was taken but no one journal of it is found, so the retry is still in
        flight (its export hasn't journaled it yet) and the page stays a conflict."""
        retries = children.get((current["plan"], current["job"]["id"]), [])
        if retries:
            return retries[0] if len(retries) == 1 and follows(current, retries[0]) else None
        entry = ((deadline_retries or {}).get(current["plan"]) or {}).get(current["job"]["id"])
        if entry is None:
            return None
        page = current["job"]["message"]["page"]
        if not (isinstance(entry, dict) and entry.get("page") == page
                and isinstance(entry.get("queued_at"), str) and type(entry.get("timeout_secs")) is int):
            return False
        matching = [other for other in roots.get((current["plan"], page, entry["queued_at"],
                                                  entry["timeout_secs"]), [])
                    if other is not current]
        return matching[0] if len(matching) == 1 else False

    past = {(record["plan"], record["job"]["id"]) for record in records
            if record["plan"] != config["plan"] and of_another_source(config, record)}
    for record in foreign:
        if record["job"].get("engine", {}).get("column_cut") is True:
            continue
        current, seen = record, set()
        while current is not False and current["job"]["id"] not in seen:
            seen.add(current["job"]["id"])
            following = successor(current) if current.get("stage") == "failed" else None
            if following is None:
                break
            current = following
        if current is not False and rereads_past(config, current):
            past.add((record["plan"], record["job"]["id"]))
    return past


# Pages a tick passes over for a fault in their own journals (#1698), at most. More than this
# is no fault of single pages: the tick refuses the plan's journals, as it does without `quarantine`.
JOURNAL_FAULT_PAGES = 20


class JournalFault(ValueError):
    """One page's own journals don't name one current job (#1698)."""


def next_attempt(job):
    """The attempt a reviewed retry of `job` has, counting a first job, which names none, as 0.
    None when the job's own attempt is no whole number."""
    attempt = job.get("attempt")
    attempt = 0 if attempt is None else attempt
    return attempt + 1 if type(attempt) is int else None


def current_journal(page, history, deadline_retries=None, check_roots=lambda roots: None):
    """The current job's journal among one plan's journals of a page: its one root, or the last
    reviewed retry of it. JournalFault when they don't name one. `check_roots` gets the roots,
    a deadline retry's dead-lettered ones too, once one of them is known to be the page's."""
    def one_job(found, message):
        if not found:
            raise JournalFault(message)

    roots = [record for record in history if not record.get("retry")]
    chain = roots
    if len(roots) > 1 and deadline_retries:
        roots = deadline_retried(page, roots, deadline_retries)
    one_job(len(roots) == 1, "multiple jobs for one allocated page; reconcile before feeding")
    check_roots(chain)
    current = roots[0]
    remaining = [record for record in history if record.get("retry")]
    while remaining:
        children = [record for record in remaining
                    if record["retry"].get("previous_job") == current["job"]["id"]]
        one_job(len(children) == 1 and current["stage"] == "failed",
                "invalid or branching reviewed retry lineage")
        child = children[0]
        job, parent = child["job"], current["job"]
        one_job(job.get("v") == 2 and job.get("retry_of") == parent["id"]
                and type(job.get("attempt")) is int
                and job["attempt"] == next_attempt(parent)
                and type(child["retry"].get("previous_attempt")) is int
                and child["retry"]["previous_attempt"] + 1 == job["attempt"]
                and type(child["retry"].get("app_version_num")) is int
                and child["retry"]["app_version_num"] > 0
                and job["message"].get("language") == parent["message"].get("language")
                and job["message"].get("reason") == parent["message"].get("reason")
                and job["engine"]["image"].startswith("sha256:")
                and ID.fullmatch(job["engine"]["image"][7:]),
                "invalid reviewed retry lineage")
        remaining.remove(child)
        current = child
    return current


def owned_records(config, records, deadline_retries=None, conflicts=None, abandoned=None, superseded=None,
                  sibling_deadline_retries=None, quarantine=False):
    """Each allocated page's current journal: its one root, or its last reviewed retry
    (#1328). `deadline_retries` (the controller's state of that name, #1417) lets a page's
    dead-lettered root give way to the root an operator's deadline retry exported.

    An allocated page that another plan's journal is for is refused, naming the page and the
    plan. Given a dict as `conflicts` (a queue-fed tick, #1685), such a page is left out of the
    result instead: `conflicts[page]` names the other plans and holds this plan's own current
    journal for it, or None, and says whether it is `settled_elsewhere`: this plan has no
    journal of the page, and every other plan's journal of it is published, kept by a held
    scope or an archived run (`archived_run`); `settled_by` then names one of those jobs. That page's work is done and owned there: a held page's queue message comes back
    after its lease and a live plan claims it again, which is no fault (10 Nov). The plan's own
    journals of that page are checked all the same.

    `abandoned` (#2146 part 2, with `conflicts`) is a test of another plan's journal: one it
    passes is an abandoned reservation this plan supersedes (`abandoned_reservation`), so a page
    whose every other journal passes it is no conflict and stays this plan's. `superseded`, a
    dict, gets page -> [{"plan", "job"}] of the journals superseded.

    A page on the plan's re-read list (`reread_pages`, #2122) ignores other plans' journals of
    it read without the cut and settled, each judged by its retry lineage's current job
    (`reread_past_jobs`, which follows other plans' deadline retries by
    `sibling_deadline_retries`, plan -> that plan's `deadline_retries`): neither a conflict nor
    settled elsewhere.

    With `quarantine` (a queue-fed tick, #1698; needs `conflicts`), a page whose own journals
    don't name one current job (two roots, a branching or invalid retry lineage) is left out of
    the result as a conflict is, whatever other plans' journals say of it: `conflicts[page]` then
    has the `fault` and all its own journals (`journals`), with no `own` one. An image or
    allocation other than the plan's still refuses every journal, as do more than
    JOURNAL_FAULT_PAGES such pages: that is the plan's fault, not a page's."""
    require(not quarantine or conflicts is not None, "a quarantine of pages needs `conflicts`")
    # Each allocated page's base batch: one for the whole cohort, or the claimed page's own.
    wanted = {page["page"]: page.get("batch") or config["batch"] for page in config["pages"]}
    read_past = reread_past_jobs(config, records, sibling_deadline_retries)
    by_page = {}
    foreign_records = {}
    for record in records:
        require(record["stage"] in STAGES and ID.fullmatch(record["job"]["id"]),
                "invalid dispatch journal")
        job = record["job"]
        page = job["message"]["page"]
        if record["plan"] != config["plan"]:
            if (record["plan"], job["id"]) in read_past:
                # A page on the plan's re-read list (#2122) is read again with the cut: another
                # plan's reading of it without the cut, live or archived, doesn't make it
                # theirs. Another plan's cut journal of it still does, so two cut plans never
                # read a page twice.
                continue
            if page in wanted:
                require(conflicts is not None,
                        f"page {page} is already allocated to another plan ({str(record['plan'])[:64]}); "
                        "reconcile the allocation before export (archive_history.py reconcile, #1685)")
                foreign_records.setdefault(page, []).append(record)
            continue
        require(wanted.get(page) == job["message"]["batch"],
                "plan already exists with a different allocation/image; operator migration required")
        by_page.setdefault(page, []).append(record)
    owned, images, faults = {}, worker_pins(config), {}

    def check_images(roots):
        for record in roots:
            require(record["job"]["engine"]["image"] in images,
                    "plan already exists with a different allocation/image; operator migration required")

    for page, history in by_page.items():
        try:
            owned[page] = current_journal(page, history, deadline_retries, check_images)
        except JournalFault as error:
            if not quarantine:
                raise
            check_images(record for record in history if not record.get("retry"))
            faults[page] = str(error)
    if len(faults) > JOURNAL_FAULT_PAGES:
        first = min(faults)
        raise JournalFault(f"{len(faults)} pages of the plan have faulty journals, more than the "
                           f"{JOURNAL_FAULT_PAGES} a tick passes over; the first is {first}: {faults[first]}")
    for page, fault in faults.items():
        conflicts[page] = {"plans": sorted({str(record["plan"])[:64] for record in foreign_records.pop(page, ())}),
                           "own": None, "settled_elsewhere": False, "fault": fault,
                           "journals": by_page[page]}
    for page, others in foreign_records.items():
        # Superseded only when every other plan's journal of the page is an abandoned
        # reservation: one live, submitted or published journal elsewhere keeps the conflict.
        # An archived run is never abandoned: its run is published in the history archive, so
        # the page is settled elsewhere, not superseded and exported again. A job the archive holds
        # failed (`archived_failed`) is not superseded either, as this plan would build the same
        # job, and it is no reading, so the conflict stays for an operator.
        if abandoned is not None and all(abandoned(record) and not record.get("archived_run")
                                         and not record.get("archived_failed")
                                         for record in others):
            if superseded is not None:
                superseded[page] = sorted(({"plan": str(record["plan"])[:64], "job": record["job"]["id"]}
                                           for record in others), key=lambda item: (item["plan"], item["job"]))
            continue
        own = owned.pop(page, None)
        # An archived run (`archived_run`, marked on every plan's journals when the tick reads
        # the history archive) is as done as a published one: its run is published there.
        done = all(record["stage"] == "published" or kept_by_policy(record) or bool(record.get("archived_run"))
                   for record in others)
        conflicts[page] = {"plans": sorted({str(record["plan"])[:64] for record in others}), "own": own,
                           "settled_elsewhere": own is None and done}
        if own is None and done and not faulty_pages(others, sibling_deadline_retries):
            # The job whose journal settles this plan's claim of the page (settle_claims). None while
            # another plan's own journals of it don't name one job (#1698): the message stays.
            conflicts[page]["settled_by"] = min(record["job"]["id"] for record in others)
    return owned


def abandoned_reservation(state, server_jobs, sibling_live, image=None):
    """The test owned_records' `abandoned` takes (#2146 part 2): another plan's journal is an
    abandoned reservation this plan supersedes when it is a `reserved` root (no retry, not held,
    not kept by a held scope) that never reached BOINC (no bridge journal: `server_jobs`, the
    bridge's job ids), and its queue message is the very message this plan holds a claim of now.

    The queue hides a claimed message from every other plan until its lease runs out, and a live
    plan renews its leases (#2146 part 1), so this plan holding the same message means the other
    plan's lease lapsed: the plan that holds the message now wins, deterministically. A journal
    that reached BOINC is never superseded (its workunit may still report), nor one of another
    message of the page, nor anything settled: those stay conflicts, or settled elsewhere.

    The other plan must also have let go: `sibling_live` (`sibling_live_claims`, from
    --check-state-dir) must not list that message for the page, i.e. the other plan's claim of it
    is gone or marked `lease_lost` by its renewal, after which that plan stands down
    (`stand_down`) and never submits the reservation. That evidence must come from the owner's
    own state: a plan not among the --check-state-dir states read (or one whose state doesn't
    name its plan yet) is never superseded, and without --check-state-dir (None) nothing is.

    A reservation with this plan's own `image` (the plan's engine image) is never superseded
    either: a job's identity leaves the plan out, so this plan's export would build the very
    same job id, which the hand-off refuses as another plan's. It stays a conflict, for
    `archive_history.py reconcile --kind unsubmitted` to give back."""
    claims = state.get("claims", {})

    def check(record):
        if sibling_live is None:
            return False
        if (record.get("stage") != "reserved" or record.get("retry") or record.get("held")
                or kept_by_policy(record) or record["job"]["id"] in server_jobs):
            return False
        if image is not None and record["job"].get("engine", {}).get("image") == image:
            return False
        owner = sibling_live.get(str(record.get("plan")))
        if owner is None:
            return False  # the owner's own state wasn't read: no evidence it let go
        page = record["job"]["message"]["page"]
        claim = claims.get(page)
        if not isinstance(claim, dict):
            return False
        # The claim may be lost or released since the takeover: the supersession stands, so the
        # plan's job in flight is still its own and collected; stand_down keeps new work off it.
        held = claim.get("message")
        return isinstance(held, str) and ID.fullmatch(held) is not None \
            and queue_message_sha256(record["job"]["message"]) == held \
            and held not in owner.get(page, ())
    return check


def stand_down(owned, conflicts, state, server_jobs):
    """The other side of abandoned_reservation (#2146 part 2): a page whose claim this plan's
    renewal marked `lease_lost` (another plan may hold its message now) and whose own journal
    is still an unsubmitted reservation (a reserved root, no bridge journal) is passed over
    for good, like a page settled elsewhere: never submitted, exported again or alerted on. A
    journal that reached BOINC goes on as before, and is collected. Returns the pages."""
    pages = []
    if conflicts is None:
        return pages
    for page, claim in state.get("claims", {}).items():
        # Its own journal is in `owned`, or kept in `conflicts` once another plan's journal of
        # the page showed up (the winner's export).
        record = owned.get(page)
        if record is None and page in conflicts:
            record = conflicts[page]["own"]
        if not isinstance(claim, dict) or "lease_lost" not in claim:
            continue
        if conflicts.get(page, {}).get("fault"):
            continue  # its journals are for an operator (#1698): it stays passed over, with its alert
        if record is None:
            # No journal of its own yet: a lost claim gets no new work either.
            entry = conflicts.get(page)
            conflicts[page] = {"plans": entry["plans"] if entry else [], "own": None,
                               "settled_elsewhere": True, "stood_down": True}
            pages.append(page)
            continue
        if (record["stage"] != "reserved" or record.get("retry") or record.get("held")
                or kept_by_policy(record) or record["job"]["id"] in server_jobs):
            continue
        owned.pop(page, None)
        plans = conflicts[page]["plans"] if page in conflicts else []
        conflicts[page] = {"plans": plans, "own": record, "settled_elsewhere": True, "stood_down": True}
        pages.append(page)
    return sorted(pages)


BATCH = re.compile(r"[a-z]{2,10}_[A-Za-z0-9_]+")
# A claim's lease as the controller keeps it (#2146): which claim it is, the lease's start and end,
# and why the plan no longer holds it.
LEASE_KEYS = ("claimed_at", "claimed_at_from", "lease_from", "lease_until", "lease_lost")


def refill_worker_entries(state):
    """What the plan's refill worker did that `state` lacks, in order (--refill-worker): pages it
    claimed (`item`, the claim step's), and what became of a claim's scan."""
    path = Path(state["refill_worker_file"])
    try:
        found = json.loads(path.read_text())
    except FileNotFoundError:
        return []  # the worker has claimed nothing yet
    require(isinstance(found, dict) and found.get("schema_version") == 1 and isinstance(found.get("entries"), list),
            f"{path} is not a refill worker's hand-over file")
    require(found.get("plan") == state.get("plan"), f"{path} is another plan's hand-over file")
    entries = found["entries"]
    require(all(isinstance(e, dict) and type(e.get("seq")) is int and isinstance(e.get("entry"), dict)
                and isinstance(e["entry"].get("page"), str) for e in entries)
            and all(a["seq"] < b["seq"] for a, b in zip(entries, entries[1:])),
            f"{path} has invalid entries")
    return [e for e in entries if e["seq"] > state.get("refill_worker_seq", 0)]


def refill_worker_scan(claim, entry):
    """What the worker found of the claim's scan, as QueueFeed.fill records its own push."""
    if entry.get("scan"):
        claim["scan"], claim["pushed_to"] = entry["scan"], entry.get("pushed_to", "onprem")
    if entry.get("source_truncated"):
        claim["source_truncated"] = entry["source_truncated"]
    if entry.get("release"):
        claim["release"] = True


# settled_state: a plan saves its state a few times a tick, seconds or minutes apart.
STATE_READS = 10


def with_refill_worker(state):
    """`state` with the claims its refill worker made since the last tick, for whoever reads a plan's
    claims from its state.json: the archive and the other plans' ticks. The plan's own next tick
    takes them into the state (QueueFeed.take_over); until then state.json has other claims for the
    pages in `refill_worker_pending`."""
    if not isinstance(state, dict) or not state.get("refill_worker_file"):
        return state
    claims, pending = dict(state.get("claims", {})), set()
    for numbered in refill_worker_entries(state):
        pending.add(numbered["entry"]["page"])
        entry = numbered["entry"]
        if entry.get("item"):
            page, claim = QueueFeed.checked(entry["item"])
            held, leased = claims.get(page), QueueFeed.leased(entry["item"], time.time())
            if held is None:
                if page not in state.get("archived_held", {}):
                    claims[page] = {**claim, **leased}
            elif claim["message"] and held.get("message") == claim["message"]:
                # Claimed again: the lease is the new claim's, as QueueFeed.record has it.
                claims[page] = {**{key: held[key] for key in held if key not in LEASE_KEYS}, **leased}
        elif entry["page"] in claims and claims[entry["page"]]["message"] == entry.get("message"):
            # The claim may be the state's own, which this view must not change.
            claims[entry["page"]] = dict(claims[entry["page"]])
            refill_worker_scan(claims[entry["page"]], entry)
    return {**state, "claims": claims, "refill_worker_pending": sorted(pending)}


class QueueFeed:
    """Pages claimed off the work queues, kept in the controller's state.

    The hand-off job's `claim` step takes usable messages off `ocr-bulk` (and `ocr-priority`
    when asked), as a second consumer beside the on-prem nodes. Each claimed page is recorded
    here *before* anything else is done for it, because its message is hidden from the nodes
    for the lease and only a later `collect` deletes it. A page whose scan turns out not to be
    on the scan server goes back to the queue. One whose JP2 LoC holds cut short (checked with
    --skip-truncated-scans, #1457) is dead-lettered and never exported, and kept in the state's
    `source_truncated`, a list for LoC. The record also stays after the page is
    published: its journal belongs to this plan, and `owned_records` refuses a journal for a
    page the plan doesn't know."""

    def __init__(self, config, state, transport, persist, sibling_archived=None, sibling_claimed=None):
        self.config = config
        self.transport = transport
        self.persist = persist
        self.state = state
        self.claims = state.setdefault("claims", {})
        require(len(self.claims) <= MAX_JOBS, "too many claimed pages; archive drained history first")
        # Held pages archive_history.py archived (#835): page -> {"job", "message", ...}.
        self.archived_held = state.get("archived_held", {})
        require(isinstance(self.archived_held, dict) and len(self.archived_held) <= MAX_ARCHIVED_HELD,
                "invalid or oversized archived_held state")
        # Other plans' archived held pages (--check-state-dir): a plan with the same worker
        # exports the same job id, which BOINC already has, so their messages are kept
        # hidden here too rather than claimed as new work.
        self.sibling_archived = sibling_archived or {}
        self.rereads = config.get("reread_pages") or frozenset()
        # Other plans' live claims by identity (sibling_claim_times, --check-state-dir): plan ->
        # page -> {(message sha256, claimed_at, adopted)}. A claim recorded without claimed_at can't tell
        # its own claim file from another plan's later claim of the same message, so renew_held
        # yields it to a plan that holds the very claim the step renewed.
        self.sibling_claimed = sibling_claimed or {}
        # Messages whose job, in any plan, is settled for good now: published, or kept by a held
        # scope (doc id -> message sha256s). The tick sets them from the journals before it fills.
        self.settled_messages = {}
        self.faulty = set()  # pages whose journals name no one job (faulty_pages, #1698)

    def restore(self):
        self.config["pages"] = [
            {"page": page, "batch": claim["batch"], "scan": claim["scan"],
             "scan_base": claim["scan_base"], "pushed_to": claim.get("pushed_to", "container"),
             **({"supersedes": claim["supersedes"]} if claim.get("supersedes") else {}),
             **({"restage": True} if claim.get("restage") else {}),
             **({"cut_short": True} if "export_truncated" in claim else {}),
             **({"other_message": True} if claim.get("other_message") else {})}
            for page, claim in sorted(self.claims.items()) if claim.get("scan")]

    @staticmethod
    def checked(claim):
        require(isinstance(claim, dict) and {"page", "doc_id", "batch", "scan"} <= set(claim),
                "invalid claim")
        page, batch, scan = claim["page"], claim["batch"], claim["scan"]
        require(isinstance(page, str) and PAGE_KEY.fullmatch(page) and isinstance(batch, str)
                and BATCH.fullmatch(batch) and not re.search(r"_ver[0-9]+$", batch),
                "invalid claimed page or batch")
        lccn, date, edition, seq = page.split("/")
        require(claim["doc_id"] == page.replace("/", "_")
                and scan == f"keep/{batch}/{lccn}/{date}/{edition[3:]}/{seq[4:]}",
                "claim names a different page than its scan")
        return page, {"page": page, "doc_id": claim["doc_id"], "batch": batch,
                      "scan_base": scan, "scan": None, "message": claim.get("message_sha256")}

    def held_pages(self):
        """Doc id -> the message sha256s of this plan's and the --check-state-dir plans' archived
        held pages: those messages, back after their lease, are settled work, not new work. None of
        a page in `faulty`, archived or not."""
        pages = {}
        entries = [(page, entry) for page, entry in self.archived_held.items()]
        entries += [(page, entry) for page, listed in self.sibling_archived.items() for entry in listed]
        for page, entry in entries:
            message = entry.get("message") if isinstance(entry, dict) else None
            if isinstance(page, str) and PAGE_KEY.fullmatch(page) and page not in self.faulty \
                    and isinstance(message, str) and ID.fullmatch(message):
                pages.setdefault(page.replace("/", "_"), set()).add(message)
        for doc, messages in self.settled_messages.items():
            pages.setdefault(doc, set()).update(messages)
        return {doc: sorted(messages) for doc, messages in sorted(pages.items())}

    def publish_settled(self):
        """Put the held-pages list out when it changed, whether or not this tick claims (#1754).
        `fill` publishes before a claim, but a tick that doesn't claim (the queue is full, a
        result is held at collection, the plan drains) settles pages too, and the seeder reads
        the same list to stop counting and retrying them. A failure here only leaves the list
        as it was: the tick goes on, and the next one tries again."""
        publish = getattr(self.transport, "publish_held", None)
        if publish is None:
            return
        try:
            publish(self.held_pages())
        except (RuntimeError, OSError) as error:
            print(json.dumps({"event": "boinc_batch_held_pages_unpublished", "schema_version": 1,
                              "error": str(error)[:500]}), file=sys.stderr, flush=True)

    def fill(self, count, selected, owned=None, now=None):
        """Make `count` more pages ready: claim them (less any already claimed but not yet
        started), push their scans, give back the ones with none and dead-letter the ones LoC
        holds cut short. `owned` is the tick's owned_records, for a newer claim of a
        dead-lettered page (deadline_retry)."""
        now = time.time() if now is None else now
        self.retry_releases()
        started = set(selected)
        waiting = [claim for page, claim in self.claims.items()
                   if page not in started and not claim.get("other_message")]
        need = max(0, count - len(waiting))
        if need:
            publish = getattr(self.transport, "publish_held", None)
            if publish is not None:
                publish(self.held_pages())
            try:
                fresh = self.transport.claim(need)
            except ClaimFailed as error:
                # Their messages are hidden now: keep the claims that were made, then stop.
                self.record(error.claims, need, owned, now)
                raise
            except Terminated as error:
                self.record_terminated(getattr(error, "claims", []), need, now)
                raise
            self.record(fresh, need, owned, now)
        unpushed = {page: claim for page, claim in self.claims.items()
                    if claim.get("scan") is None and not claim.get("release")
                    and "source_truncated" not in claim and not claim.get("other_message")}
        if unpushed:
            found, missing, truncated = self.transport.push_pages(
                sorted(claim["scan_base"] for claim in unpushed.values()))
            root = self.config["scans_root"].rstrip("/")
            for page, claim in unpushed.items():
                if claim["scan_base"] in found:
                    claim["scan"] = f"{root}/{found[claim['scan_base']]}"
                    claim["pushed_to"] = getattr(self.transport, "push_destination", "container")
                elif claim["scan_base"] in truncated:
                    claim["source_truncated"] = truncated[claim["scan_base"]]
                else:
                    claim["release"] = True
            self.persist()
        self.retry_releases()
        self.retry_truncated(now)
        self.restore()

    def own_journals(self, records):
        """This plan's journals in `records`, by page."""
        journals = {}
        for record in records:
            if record.get("plan") == self.config["plan"]:
                journals.setdefault(record["job"]["message"]["page"], []).append(record)
        return journals

    def drop_given_up(self, records):
        """Of the pages whose journal take_over could not trust, those without one in `records`, read
        since then, are no longer selected. A journal that is still there keeps its page selected."""
        given_up = self.state.pop("refill_worker_given_up", None)
        if given_up:
            journals = self.own_journals(records)
            for page in given_up:
                if page not in journals:
                    self.state.get("selected", {}).pop(page, None)
            self.persist()

    def take_over(self, records, now):
        """Takes in what the plan's refill worker claimed since the last tick (--refill-worker), as if
        this tick had claimed it. Taking an entry in twice changes nothing."""
        entries = refill_worker_entries(self.state)
        if not entries:
            return
        journals = self.own_journals(records)
        owned = {page: found[0] for page, found in journals.items() if len(found) == 1}
        errors, fresh = [], []

        def record_fresh():
            try:
                self.record(list(fresh), len(fresh), owned, now)
            except (RuntimeError, ValueError, OSError) as error:
                errors.append(error)  # its message comes back after its lease; the others are kept
            fresh.clear()

        for numbered in entries:
            entry = numbered["entry"]
            if entry.get("item"):
                fresh.append(entry["item"])
                continue
            if fresh:
                record_fresh()
            claim = self.claims.get(entry["page"])
            if claim is not None and claim.get("message") == entry.get("message"):
                refill_worker_scan(claim, entry)
                if entry.get("release") or entry.get("source_truncated"):
                    # The tick may have selected it before the worker had it: no job of it will come.
                    # The worker's export may have deleted a journal that `records` still has, and
                    # by which this tick can still select the page.
                    if entry["page"] in journals:
                        given_up = self.state.setdefault("refill_worker_given_up", [])
                        if entry["page"] not in given_up:
                            given_up.append(entry["page"])
                    else:
                        self.state.get("selected", {}).pop(entry["page"], None)
        if fresh:
            record_fresh()
        self.state["refill_worker_seq"] = entries[-1]["seq"]
        self.persist()
        if errors:
            raise_transport_errors(errors)

    def record_terminated(self, fresh, need, now):
        """Keep the claims made before a SIGTERM: their messages are hidden for the lease. A
        message this plan already holds takes its new lease. A page it holds under another
        message is marked as a conflict, as its claim file names the newer message now. With no
        journals given (`owned`), nothing is retired or retried: those run steps on the BOINC
        host, which a stopping tick has no time for. Never raises, so the tick still ends as
        terminated."""
        try:
            self.record(fresh, need, None, now)
        except (RuntimeError, ValueError, KeyError, TypeError, OSError) as error:
            log_event({"event": "boinc_batch_claims_not_kept", "claims": len(fresh), "error": type(error).__name__})

    def record(self, fresh, need, owned=None, now=None):
        now = time.time() if now is None else now
        require(isinstance(fresh, list) and len(fresh) <= need, "claimed more pages than asked")
        # Pages claimed again under another message while an earlier attempt stands. The earlier
        # one is kept, and the newer message stays hidden for its lease and comes back after it.
        conflicts = set()
        unnamed = False
        errors = []
        settled = []
        # Pages whose newer message was taken or deleted: it can't come back to conflict again.
        resolved = set()
        for item in fresh:
            page, claim = self.checked(item)
            archived = self.archived_held.get(page)
            # Another plan's archived held page is that plan's whole reading, unless the page is
            # on this plan's re-read list (#2122) and every such archive read it whole: the
            # re-read is new work, with another job id. An archive that read the page with the
            # cut, or predates the `column_cut` entry, keeps the page.
            if archived is None and page in self.sibling_archived and not (
                    page in self.rereads
                    and all(entry.get("column_cut") is False for entry in self.sibling_archived[page])):
                # Any other plan's archive of the page with this message stands for it; one
                # with another message is two attempts at once, as below.
                others = self.sibling_archived[page]
                archived = next((entry for entry in others if entry.get("message") == claim["message"]),
                                others[0])
            if page not in self.claims and archived is not None:
                # Its held result is archived (#835): the same message, hidden again for a fresh
                # lease, stands for the archived job, as for a claim still here. A different
                # message is two attempts at once, as below.
                unnamed = unnamed or claim["message"] is None
                if claim["message"] != archived.get("message"):
                    conflicts.add(page)
                continue
            claim.update(self.leased(item, now))
            if page in self.claims and (claim["message"] is None or self.claims[page].get("message") is None):
                unnamed = True
                self.claims[page]["other_message"] = True
                continue
            if page in self.claims:
                # Its lease ran out while the job was pending and the same message came again,
                # now hidden for a fresh lease: the existing claim, its scan and its job stand.
                # A different message for the page is two attempts at once: the existing claim
                # stands, the page is counted and the other claims go on. Unless an operator
                # retries the dead-lettered page with another deadline (#1417).
                if claim["message"] is not None and claim["message"] != self.claims[page].get("message"):
                    if self.retirable(page, owned):
                        # Its old claim's job is published: retired below once the ledger says
                        # the page was imported before this message was queued.
                        settled.append((page, claim))
                        continue
                    try:
                        if self.deadline_retry(page, claim, owned):
                            # The held message is now this one, which the claim file names too.
                            conflicts.discard(page)
                            resolved.add(page)
                            continue
                    except (RuntimeError, ValueError, OSError) as error:
                        # Its record couldn't be read or isn't valid: stop too, once the others
                        # are kept.
                        errors.append(error)
                        continue
                if claim["message"] is not None and claim["message"] == self.claims[page].get("message"):
                    # The same message under a new claim: its lease is the one held now (#2146).
                    held = self.claims[page]
                    for key in LEASE_KEYS:
                        held.pop(key, None)
                    held.update({key: claim[key] for key in LEASE_KEYS if key in claim})
                    # The hand-off's claim file names the held message again.
                    held.pop("other_message", None)
                    conflicts.discard(page)
                if claim["message"] != self.claims[page].get("message"):
                    conflicts.add(page)
                continue
            self.claims[page] = claim
        if settled:
            confirm = self.retire_mode() == "confirm"
            known = {page for page, _ in settled
                     if confirm and self.claims[page].get("retired") == owned[page]["job"]["id"]}
            asked = [(page, owned[page]) for page, _ in settled if page not in known]
            try:
                retired = known | (self.retire_claims(asked, now, errors) if asked else set())
            except (RuntimeError, ValueError, OSError) as error:
                errors.append(error)
                retired = set()
            rereads = [(page, claim) for page, claim in settled if page in retired]
            done = set()
            if rereads:
                self.persist()  # the other new claims, as this may wait for the ocr-sync lock
                try:
                    done = self.settle_rereads(rereads, owned, now, errors)
                except (RuntimeError, ValueError, OSError) as error:
                    errors.append(error)
            # A newer message not settled (not retired, or its claim isn't that message any
            # more) is a conflict, as before.
            for page, claim in settled:
                if (page, claim["message"], claim.get("claimed_at")) in done:
                    resolved.add(page)
                else:
                    conflicts.add(page)
        seen = {page: entry for page, entry in self.state.get("claim_conflicts", {}).items()
                if now - entry["last"] < CLAIM_CONFLICT_KEEP_SECS and page not in resolved - conflicts}
        for page in conflicts:
            seen[page] = {"first": seen.get(page, {"first": int(now)})["first"], "last": int(now)}
            if page in self.claims:
                # The claim step wrote the newer message in the page's hand-off claim file, which
                # an export builds its job from: none is built until the held message is back.
                self.claims[page]["other_message"] = True
        if seen:
            self.state["claim_conflicts"] = seen
        else:
            self.state.pop("claim_conflicts", None)
        self.persist()
        if conflicts:
            log_event({"event": "boinc_batch_claim_conflicts", "schema_version": 1,
                       "plan": self.config.get("plan"), "pages": len(conflicts), "claimed": len(fresh)})
        if errors:
            raise_transport_errors(errors)
        # Without a message id a claim can't be told from another attempt at its page.
        require(not unnamed, "claimed a page already in this plan with a different message")

    def retire_mode(self):
        mode = self.config.get("retire_settled", "off")
        return mode if getattr(self.transport, "retire_settled", None) is not None else "off"

    def retirable(self, page, owned):
        """Whether the page's claim may be retired: retiring is on, and this plan's journal for
        it is published, for the claim's own message."""
        record = (owned or {}).get(page)
        claim = self.claims.get(page)
        return (self.retire_mode() != "off" and record is not None and record["stage"] == "published"
                and claim is not None and isinstance(claim.get("message"), str) and ID.fullmatch(claim["message"])
                and not claim.get("release") and "source_truncated" not in claim)

    def retire_claims(self, pages, now, errors=None, lock_wait_secs=None):
        """Ask the retire-settled step about `pages` ([(page, its published journal)]) and mark
        each claim the step retired (`retired`: its job). Returns the pages retired, which is
        none in a dry run: a dry run only logs and notes when it asked (`retire_checked_at`).
        A claim the step refused is noted the same way and stays as it was. A claim it failed on
        (a storage error, not a refusal) adds to `errors`, when given."""
        confirm = self.retire_mode() == "confirm"
        retired = set()
        counts = {}
        for group in chunks(pages):
            by_doc = {self.claims[page]["doc_id"]: (page, record) for page, record in group}
            summary = self.transport.retire_settled(
                [(self.claims[page]["doc_id"], self.claims[page]["message"], record["job"]["id"])
                 for page, record in group], confirm, lock_wait_secs=lock_wait_secs)
            settled, refused = summary.get("settled"), summary.get("refused")
            require(isinstance(settled, list) and isinstance(refused, list), "invalid retire-settled summary")
            if errors is not None:
                errors += retire_failures([entry for entry in refused if isinstance(entry, dict)])
            for entry in settled + refused:
                require(isinstance(entry, dict) and entry.get("doc_id") in by_doc, "invalid retire-settled summary")
                page, record = by_doc[entry["doc_id"]]
                claim = self.claims[page]
                if entry.get("message_sha256") != claim["message"] or entry.get("job") != record["job"]["id"]:
                    continue
                done = entry.get("done")
                counts[done or "refused"] = counts.get(done or "refused", 0) + 1
                if confirm and done in ("retired", "already_retired"):
                    claim["retired"] = record["job"]["id"]
                    retired.add(page)
                else:
                    claim["retire_checked_at"] = int(now)
        self.persist()
        try:
            print(json.dumps({"event": "boinc_batch_retire_settled", "schema_version": 1,
                              "confirm": confirm, "asked": len(pages), "counts": counts},
                             sort_keys=True), file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass
        return retired

    def settle_rereads(self, rereads, owned, now, errors):
        """A newer message for a page whose claim is retired (the maintainer's decision, 13 Dec
        2026): the page was imported, so the re-read is done already. No job is made: the plan
        keeps its claim and journal, and one confirmed retire-settled step per STEP_IDS pages
        checks the newer claim is still that message (sha256 and claimed_at, as renewal does),
        records the ledger outcome already_imported, so the seeder never queues the page again,
        and deletes the message. Returns the claims settled, as (page, message sha256,
        claimed_at); a re-read the step refused (or one with no claimed_at to check) is not. One
        it failed on (a storage or queue error) adds to `errors`."""
        done, entries = set(), []
        for group in chunks([(page, claim) for page, claim in rereads if claim.get("claimed_at")]):
            # By claim, not page: two newer messages for one page each keep their own result.
            by_claim = {(claim["doc_id"], claim["message"], claim["claimed_at"]): (page, claim)
                        for page, claim in group}
            summary = self.transport.retire_settled(
                [(claim["doc_id"], self.claims[page]["message"], owned[page]["job"]["id"]) for page, claim in group],
                True,
                [(claim["doc_id"], claim["message"], claim["claimed_at"], owned[page]["job"]["id"])
                 for page, claim in group])
            listed, refused = summary.get("rereads"), summary.get("refused")
            require(isinstance(listed, list) and isinstance(refused, list), "invalid retire-settled summary")
            # A claim whose receipt couldn't be read is in `refused`; its re-read only says the
            # claim isn't retired in this run.
            errors += retire_failures([entry for entry in refused + listed if isinstance(entry, dict)])
            for entry in listed:
                key = (entry.get("doc_id"), entry.get("message_sha256"), entry.get("claimed_at")) \
                    if isinstance(entry, dict) else None
                require(key in by_claim, "invalid retire-settled summary")
                page, claim = by_claim[key]
                if entry.get("job") != owned[page]["job"]["id"]:
                    continue
                if entry.get("done") in ("deleted", "lease_lost"):
                    done.add((page, claim["message"], claim["claimed_at"]))
                entries.append({"page": page, "job": owned[page]["job"]["id"],
                                "message_sha256": self.claims[page]["message"],
                                "newer_message_sha256": claim["message"],
                                "done": entry.get("done"), "why": entry.get("why")})
        try:
            print(json.dumps({"event": "boinc_batch_reread_settled", "schema_version": 1, "pages": entries},
                             sort_keys=True), file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass
        return done

    def retire_sweep(self, journals, now):
        """Every tick, retire up to STEP_IDS held claims whose journal here (`journals`: page ->
        this plan's current journal) is published, so a newer message for one is taken at once.
        A claim retired already, or checked within RETIRE_RECHECK_SECS, is passed over. A failed
        step is logged and the tick goes on."""
        if self.retire_mode() == "off":
            return
        due = [page for page, claim in sorted(self.claims.items())
               if "retired" not in claim and self.retirable(page, journals)
               and not (type(claim.get("retire_checked_at")) is int
                        and now < claim["retire_checked_at"] + RETIRE_RECHECK_SECS)][:STEP_IDS]
        if not due:
            return
        try:
            self.retire_claims([(page, journals[page]) for page in due], now,
                               lock_wait_secs=CLEANUP_LOCK_WAIT_SECS)
        except (RuntimeError, ValueError, OSError) as error:
            try:
                print(json.dumps({"event": "boinc_batch_retire_settled_failed", "schema_version": 1,
                                  "pages": len(due), "error": str(error)[:500]}, sort_keys=True),
                      file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass

    def settle_claims(self, journals, conflicts, now, selected=None):
        """A claim whose page's work is done for good has its message deleted rather than left
        to lapse, so the queue never hands it to another plan, which would then hold a page
        this plan's journal is for (a disputed ownership conflict). Two cases: this plan's own
        journal of the page is an archived run (`archived_run`: renew_held stops renewing it,
        and nothing collects it, so nothing else deletes its message), or the page is
        `settled_elsewhere` (another plan's journal of it is published, kept by a held scope or
        an archived run, and this plan has none). With retire_settled `confirm`, up to STEP_IDS
        a tick, one retire-settled step checks each claim is still that message (sha256 and
        claimed_at) and the ledger's latest outcome for the page is an import, records
        already_imported and deletes the message. An own archived run's claim is kept, marked
        `lease_lost` (why `settled_claim`), as its journal still needs it; a claim settled
        elsewhere is dropped, so a newer message of the page is claimed afresh. A dry run only
        logs the claims; a claim the step refused is rechecked after RETIRE_RECHECK_SECS, and a
        failed step is logged and the tick goes on."""
        mode = self.retire_mode()
        if mode == "off":
            return
        due = []
        for page, claim in sorted(self.claims.items()):
            if (claim.get("release") or "lease_lost" in claim or "retired" in claim
                    or "source_truncated" in claim or not isinstance(claim.get("message"), str)
                    or not ID.fullmatch(claim["message"]) or not isinstance(claim.get("claimed_at"), str)
                    or (type(claim.get("settle_checked_at")) is int
                        and now < claim["settle_checked_at"] + RETIRE_RECHECK_SECS)):
                continue
            own, entry = journals.get(page), conflicts.get(page)
            if own is not None and own.get("archived_run"):
                due.append((page, own["job"]["id"], True))
            elif own is None and entry and entry.get("settled_elsewhere") and not entry.get("stood_down") \
                    and entry.get("settled_by"):
                due.append((page, entry["settled_by"], False))
        due = due[:STEP_IDS]
        if not due:
            return
        counts, entries = {}, []
        try:
            if mode == "confirm":
                summary = self.transport.retire_settled(
                    [], True, settled=[(self.claims[page]["doc_id"], self.claims[page]["message"],
                                        self.claims[page]["claimed_at"], job) for page, job, _ in due],
                    lock_wait_secs=CLEANUP_LOCK_WAIT_SECS)
                listed = summary.get("settled_claims")
                require(isinstance(listed, list), "invalid retire-settled summary")
                by_claim = {(self.claims[page]["doc_id"], self.claims[page]["message"],
                             self.claims[page]["claimed_at"], job): (page, own) for page, job, own in due}
                for entry in listed:
                    key = (entry.get("doc_id"), entry.get("message_sha256"), entry.get("claimed_at"),
                           entry.get("job")) if isinstance(entry, dict) else None
                    require(key in by_claim, "invalid retire-settled summary")
                    page, own = by_claim.pop(key)
                    done = entry.get("done")
                    counts[done or "refused"] = counts.get(done or "refused", 0) + 1
                    entries.append({"page": page, "job": key[3], "own": own, "done": done, "why": entry.get("why")})
                    if done in ("deleted", "lease_lost"):
                        if own:
                            self.claims[page]["lease_lost"] = {"at": int(now), "why": "settled_claim"}
                            self.claims[page]["settled_claim"] = key[3]
                        else:
                            # Settled elsewhere: the page is no longer this plan's work, so its
                            # selection goes too, or the backlog counts it as missing.
                            del self.claims[page]
                            if selected is not None:
                                selected.pop(page, None)
                    else:
                        self.claims[page]["settle_checked_at"] = int(now)
                self.persist()
            else:
                entries = [{"page": page, "job": job, "own": own} for page, job, own in due]
        except (RuntimeError, ValueError, OSError) as error:
            try:
                print(json.dumps({"event": "boinc_batch_settle_claims_failed", "schema_version": 1,
                                  "pages": len(due), "error": str(error)[:500]}, sort_keys=True),
                      file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass
            return
        try:
            print(json.dumps({"event": "boinc_batch_settle_claims", "schema_version": 1,
                              "confirm": mode == "confirm", "asked": len(due), "counts": counts,
                              "pages": entries}, sort_keys=True), file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass

    @staticmethod
    def leased(item, now):
        """The lease fields a claim keeps (#2146), from claim pull's summary entry: its
        `claimed_at`, which names the claim when it is renewed, and the lease's start and end in
        Unix seconds. An entry without them (an older hand-off image) gives what it has."""
        fields = {}
        claimed_at = item.get("claimed_at")
        start = rfc3339_seconds(claimed_at)
        if start is not None:
            fields["claimed_at"] = claimed_at
        until = rfc3339_seconds(item.get("lease_until"))
        if until is not None:
            if start is None or start > until:
                start = min(now, until)
            fields["lease_from"], fields["lease_until"] = int(start), int(until)
        return fields

    def renew_held(self, journals, now):
        """Extend the leases of the claims this plan still holds (#2146), so a page held past
        its lease (its scan is slow to come, the export waits) doesn't come back to the queue for
        another plan to claim. A claim is renewed when its page's journal here (`journals`: page
        -> this plan's current journal) isn't settled, or it has none yet, and more than half
        of its lease has gone; a claim recorded without its lease is due. At most renew_quota a
        tick, those whose lease ends first, in steps of renew_batch, or fewer when
        their list would be longer than RENEW_LIST_CHARS. A failed renewal is logged and the tick
        goes on; a claim no longer held is marked `lease_lost` and logged, and nothing is deleted."""
        renew = getattr(self.transport, "renew", None)
        if renew is None:
            return
        due = []
        for page, claim in self.claims.items():
            if claim.get("release") or "lease_lost" in claim or not isinstance(claim.get("message"), str):
                continue
            if type(claim.get("renew_retry_at")) is int and now < claim["renew_retry_at"]:
                continue
            journal = journals.get(page)
            # The message of a rebuilt failed job (`archived_failed`) has no outcome yet: its claim
            # is kept until an operator settles it, or the message would come back every lease. Nor
            # has a failed job's until its dead letter went (#1698): the step needs the claim held.
            unlettered = (journal is not None and journal["stage"] == "failed"
                          and journal["job"]["id"] not in self.state.get("dead_lettered", {}))
            if journal is not None and settled(journal) and not journal.get("archived_failed") and not unlettered:
                continue
            start, until = claim.get("lease_from"), claim.get("lease_until")
            if type(start) is int and type(until) is int and now < start + (until - start) / 2:
                continue
            due.append((until if type(until) is int else -1, page))
        quota = self.renew_quota(now)
        if not due:
            return
        ordered = [page for _, page in sorted(due)[:quota]]
        # A failed step only delays its own claims (RENEW_RETRY_SECS): the later steps still run,
        # so one bad claim can't hold back the renewal of healthy ones.
        # Each step waits for the hand-off lock, so the claims that don't fit by their length are
        # left to the next tick instead of taking a step of their own.
        batch, first, busy = self.renew_batch(), 0, False
        for _ in range(-(-len(ordered) // batch)):
            count = used = 0
            for page in ordered[first:first + batch]:
                used += len(renew_entry(*self.renew_claim(page))) + 1
                if used > RENEW_LIST_CHARS:
                    break
                count += 1
            pages = ordered[first:first + count]
            first += count
            if busy and self.renew_lock_wait(pages, now) is not None:
                continue  # the lock was held just now: these have time, so the next tick asks
            busy = self.renew_step(renew, pages, now)

    def renew_claim(self, page):
        """The held claim of `page` as a renew step names it."""
        claim = self.claims[page]
        return claim["doc_id"], claim["message"], claim.get("claimed_at")

    def renew_batch(self):
        """The claims one renew step takes: --renew-batch, or RENEW_BATCH."""
        return getattr(self.transport, "renew_batch", None) or RENEW_BATCH

    def renew_quota(self, now):
        """How many held claims this tick renews at most: the held claims spread over the ticks
        that fit in a quarter of the lease (renew_held must renew each within the half of its
        lease left once it is due), at least one step and with no upper cap, in whole
        steps of renew_batch. The interval between ticks is measured from the last tick that
        renewed (`renew_tick_at` in the state), within RENEW_MIN_INTERVAL_SECS and a quarter of
        the lease; RENEW_DEFAULT_INTERVAL_SECS before there is one."""
        lease = int(self.config.get("lease_hours") or 24) * 3600
        last = self.state.get("renew_tick_at")
        interval = now - last if type(last) in (int, float) and last < now else RENEW_DEFAULT_INTERVAL_SECS
        self.renew_interval = max(interval, RENEW_DEFAULT_INTERVAL_SECS)
        interval = min(max(interval, RENEW_MIN_INTERVAL_SECS), lease / 4)
        self.state["renew_tick_at"] = int(now)
        held = sum(1 for claim in self.claims.values()
                   if not claim.get("release") and "lease_lost" not in claim)
        ticks = max(1, int((lease / 4) // interval))
        steps = max(1, -(-held // (ticks * self.renew_batch())))
        if steps > RENEW_LONG_TICK_STEPS:
            # Not capped: a lapsed lease costs more than a long tick. Said each tick, so the
            # plan's lease_hours can be raised or its held claims cut.
            log_event({"event": "boinc_batch_renew_quota_large", "schema_version": 1,
                       "plan": self.config["plan"], "held": held, "steps": steps,
                       "interval_secs": int(interval), "lease_hours": lease // 3600})
        return self.renew_batch() * steps

    @staticmethod
    def renew_retry_at(now):
        """When a renewal that failed just now may be tried again. `now` is the tick's start: a
        step can wait for the hand-off lock longer than RENEW_RETRY_SECS after it."""
        return int(max(now, time.time())) + RENEW_RETRY_SECS

    def renew_lock_wait(self, pages, now):
        """How long the renewal of `pages` waits for the hand-off lock: RENEW_LOCK_WAIT_SECS while
        each claim has time left for later tries: a quarter of its lease, and at least this wait,
        RENEW_RETRY_SECS and two ticks, as far apart as the last two (renew_quota). None, the
        step's usual wait, when one has less or its lease isn't known. Read by the clock: earlier
        steps of the tick may have waited long."""
        now = max(now, time.time())
        spare = max(int(self.config.get("lease_hours") or 24) * 3600 / 4,
                    RENEW_LOCK_WAIT_SECS + RENEW_RETRY_SECS
                    + 2 * getattr(self, "renew_interval", RENEW_DEFAULT_INTERVAL_SECS))
        ends = [self.claims[page].get("lease_until") for page in pages]
        near = any(type(until) is not int or until - now < spare for until in ends)
        return None if near else RENEW_LOCK_WAIT_SECS

    def renew_step(self, renew, pages, now):
        """One renew step of at most renew_batch claims. A failure marks its claims to wait
        RENEW_RETRY_SECS and is logged. True when the hand-off lock stayed held."""
        try:
            summary = renew([self.renew_claim(page) for page in pages],
                            lock_wait_secs=self.renew_lock_wait(pages, now))
        except (RuntimeError, ValueError, OSError) as error:
            retry_at = self.renew_retry_at(now)
            for page in pages:
                self.claims[page]["renew_retry_at"] = retry_at
            self.persist()
            log_event({"event": "boinc_batch_claim_renew_failed", "schema_version": 1,
                       "plan": self.config["plan"], "claims": len(pages), "error": str(error)[:500]})
            return isinstance(error, StepLockTimeout)
        by_doc = {self.claims[page]["doc_id"]: page for page in pages}
        renewed, lost = [], []
        for entry in summary.get("renewed") or []:
            page = by_doc.get(entry.get("doc_id")) if isinstance(entry, dict) else None
            until = rfc3339_seconds(entry.get("lease_until")) if page else None
            if until is None:
                continue
            claim = self.claims[page]
            legacy = not isinstance(claim.get("claimed_at"), str)
            adopted = claim.get("claimed_at_from") == "renew"
            if (legacy or adopted) and self.claimed_elsewhere(
                    page, claim, entry.get("claimed_at") if legacy else claim["claimed_at"]):
                # A claim recorded without claimed_at took (or would take) its claimed_at from the
                # claim file a renewal by message alone found, and another plan holds that very
                # claim: the file is the other plan's later claim (this one's lease ran out before
                # renewals existed). Adopting it would leave two plans renewing one claim, neither
                # ever losing it, and the page an ownership conflict for good (28 Nov). This claim
                # yields, to a plan that pulled the claim, or, between two that adopted it (their
                # ticks read each other's state before either renewed), to the first by name.
                claim["lease_lost"] = {"at": int(now), "why": "claimed_elsewhere"}
                lost.append({"page": page, "why": "claimed_elsewhere"})
                continue
            claim["lease_from"], claim["lease_until"] = int(min(now, until)), int(until)
            claim.pop("renew_retry_at", None)
            # A claim recorded before claimed_at existed learns it here, so from now on it is
            # renewed as this claim only, not by its message sha256 alone.
            if legacy and isinstance(entry.get("claimed_at"), str):
                claim["claimed_at"] = entry["claimed_at"]
                claim["claimed_at_from"] = "renew"  # adopted, not pulled: checked again each renewal
            renewed.append(page)
        for entry in summary.get("lost") or []:
            page = by_doc.get(entry.get("doc_id")) if isinstance(entry, dict) else None
            if page is None:
                continue
            why = entry.get("why") if isinstance(entry.get("why"), str) else "unknown"
            self.claims[page]["lease_lost"] = {"at": int(now), "why": why[:64]}
            lost.append({"page": page, "why": why[:64]})
        failed = summary.get("failed") or []
        retry_at = self.renew_retry_at(now)
        for entry in failed if isinstance(failed, list) else []:
            page = by_doc.get(entry.get("doc_id")) if isinstance(entry, dict) else None
            if page is not None:
                self.claims[page]["renew_retry_at"] = retry_at
        self.persist()
        log_event({"event": "boinc_batch_claim_renew", "schema_version": 1, "plan": self.config["plan"],
                   "asked": len(pages), "renewed": len(renewed), "lost": lost,
                   "failed": len(failed) if isinstance(failed, list) else None,
                   **({"error": summary["step_failed"][:500]} if summary.get("step_failed") else {})})

    def claimed_elsewhere(self, page, claim, claimed_at):
        """Whether another plan's state (sibling_claimed) holds the claim of `page` with this
        claim's message and `claimed_at`, and wins it: it pulled the claim, or adopted it too and
        its plan name sorts first. Deterministic without a lock: both sides apply the same rule
        to the same states, so exactly one keeps the claim."""
        if not isinstance(claimed_at, str):
            return False
        own = self.config["plan"]
        return any(plan != own and message == claim["message"] and at == claimed_at
                   and (not adopted or plan < own)
                   for plan, pages in self.sibling_claimed.items()
                   for message, at, adopted in pages.get(page, ()))

    def deadline_retry(self, page, claim, owned):
        """A newer message for a page whose job failed for good and was dead-lettered, which an
        operator retries with another page deadline (`usnm-boinc claim deadline-retry`, #1417):
        the hand-off container holds its record, for this job and message. The claim takes the
        old one's place, naming the job it supersedes, and the next export builds its job with
        the recorded deadline. Without a record (or a transport that can't read one) it is the
        conflict it always was."""
        lookup = getattr(self.transport, "deadline_retry", None)
        record = (owned or {}).get(page)
        if lookup is None or record is None or record["stage"] != "failed" or record.get("retry") \
                or record["job"]["id"] not in self.state.get("dead_lettered", {}):
            return False
        job = record["job"]
        found = lookup(job["id"], claim["message"])
        if found is None:
            return False
        timeout = found.get("timeout_secs") if isinstance(found, dict) else None
        require(isinstance(found, dict) and found.get("v") == 1 and found.get("failed_job") == job["id"]
                and found.get("doc_id") == claim["doc_id"] and found.get("message_sha256") == claim["message"]
                and type(timeout) is int and 1 <= timeout <= 3600
                and timeout != job["engine"].get("timeout_secs")
                and isinstance(found.get("queued_at"), str)
                and found["queued_at"] != job["message"].get("queued_at"),
                f"invalid deadline retry record for job {job['id']} (page {page}, doc {claim['doc_id']}, "
                f"message {claim['message']})")
        # The retry's scan is pushed and checked again: a cut-short mark of the old attempt goes.
        # The newer message's lease is the one held now (#2146).
        self.claims[page] = {**{key: value for key, value in self.claims[page].items()
                                if key not in ("export_truncated", "other_message") and key not in LEASE_KEYS},
                             **{key: claim[key] for key in LEASE_KEYS if key in claim},
                             "message": claim["message"], "supersedes": job["id"]}
        self.state.setdefault("deadline_retries", {})[job["id"]] = {
            "page": page, "message": claim["message"], "queued_at": found["queued_at"],
            "timeout_secs": timeout}
        try:
            print(json.dumps({
                "event": "boinc_batch_deadline_retry", "schema_version": 1, "page": page,
                "failed_job": job["id"], "message_sha256": claim["message"],
                "timeout_secs": timeout}, sort_keys=True), file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass
        return True

    def retry_releases(self):
        pages = sorted(page for page, claim in self.claims.items() if claim.get("release"))
        if pages:
            # Named by claim: after a failed release the lease can run out, and the page be
            # another plan's by the time this one tries again (#2667).
            # One its renewal found lost has nothing to give back, and may carry the `claimed_at`
            # of the plan that holds the page now (`claimed_elsewhere`): it is only dropped.
            held = [(claim["doc_id"], claim.get("message"), claim.get("claimed_at"))
                    for claim in map(self.claims.get, pages) if "lease_lost" not in claim]
            if held:
                self.transport.release(held)
            for page in pages:
                del self.claims[page]
            self.persist()

    def settle_export_gone(self, gone, selected, journaled=None):
        """Pages staged again after a submission pause cleared (`restage`) whose scan the push no
        longer finds: given back as a first push's are (fill), and dropped from `selected` so
        they aren't waited for. A page with a journal keeps its claim: stop for an operator."""
        live = sorted(page for page in gone if page in (journaled or {}))
        require(not live, f"the scan of {', '.join(live)} is gone from the scan server, but the plan holds a "
                "journal for it; reconcile the journal before the next tick")
        for page in gone:
            self.claims[page]["release"] = True
            self.claims[page]["scan"] = None
            selected.pop(page, None)
        self.persist()
        self.retry_releases()
        self.restore()

    def settle_export_skipped(self, exported, records, selected, owned, conflicts):
        """Claimed pages a finished export made no job for: each was answered in the ledger after
        its claim (an `ocr-sync` pass can run meanwhile), and the export passed it over. Given back
        as a page whose scan is gone is, so its lease isn't renewed and it takes no export slot
        again; the next claim to receive the message deletes it, its page being answered. Returns
        the pages given back. A page with any journal of this plan, or another plan's, stays. One whose
        journal is still `prepared` was passed over too (an export that succeeds reserves the rest):
        the journal would count as backlog for good, so the tick stops for an operator, as for a
        prepared page found cut short, once the others are given back."""
        journaled = {record["job"]["message"]["page"] for record in records if record["plan"] == self.config["plan"]}
        skipped = sorted(page["page"] for page in exported
                         if page["page"] in self.claims and page["page"] not in journaled
                         and page["page"] not in owned and page["page"] not in conflicts)
        if skipped:
            try:
                print(json.dumps({"event": "boinc_batch_export_skipped", "schema_version": 1, "pages": skipped,
                                  "message": "answered since they were claimed: not exported, given back"},
                                 sort_keys=True), file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass
            self.settle_export_gone(skipped, selected, owned)
        prepared = sorted(page["page"] for page in exported
                          if owned.get(page["page"], {}).get("stage") == "prepared")
        require(not prepared, f"export passed over {', '.join(prepared)}, answered since the claim, but the plan "
                "holds a prepared journal for it; reconcile the journal before the next tick")
        return skipped

    def settle_export_truncated(self, truncated, selected, now, journaled=None):
        """Pages whose scan export found cut short when it pushed them again (#1457), `truncated`
        being {page: reason}: dead-lettered and listed as a first push's are, and dropped from
        `selected` so they aren't waited for. A page this plan already has a journal for (a
        deadline retry's failed job, or a prepared one) is not settled: its allocation has to stay
        for the journal's ownership check. It is left claimed, not exported, and logged."""
        journaled = journaled or {}
        kept = sorted(page for page in truncated if page in journaled)
        # A failed journal (a deadline retry's) is settled work and counts for nothing. A prepared
        # one would count as backlog for good: stop for an operator instead of holding it.
        live = [page for page in kept if journaled[page]["stage"] != "failed"]
        require(not live, f"export found {', '.join(live)} cut short, but the plan holds a live journal "
                "for it; reconcile the journal before the next tick (#1457)")
        for page in kept:
            # Kept in the state, so later ticks pass it over and it doesn't take export slots.
            self.claims[page]["export_truncated"] = truncated[page]
        if kept:
            self.persist()
            self.restore()
            try:
                print(json.dumps({"event": "boinc_batch_export_truncated_kept", "schema_version": 1,
                                  "pages": kept, "message": "cut short at LoC, but the plan holds a journal "
                                  "for them: not exported, left claimed until the lease runs out"},
                                 sort_keys=True), file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass
        truncated = {page: reason for page, reason in truncated.items() if page not in journaled}
        if not truncated:
            return
        for page, reason in truncated.items():
            claim = self.claims.get(page)
            require(claim is not None, f"export found {page} cut short, and it has no claim")
            claim["source_truncated"] = reason
            claim["scan"] = None
            selected.pop(page, None)
        self.persist()
        self.retry_truncated(now)
        self.restore()

    def retry_truncated(self, now):
        """Dead-letter the claimed pages whose JP2 LoC holds cut short (#1457): released, the
        page would be claimed again, and LoC's copy is no better to fetch again. Each claim is
        kept until its dead letter went, then listed in the state's `source_truncated`. Every
        tick tries, draining or not, so a failed step doesn't leave the lease to run out."""
        # Not a claim whose hand-off file names a newer message: the step would refuse the held one.
        pages = sorted(page for page, claim in self.claims.items()
                       if "source_truncated" in claim and not claim.get("other_message"))
        if not pages:
            return
        require(all(isinstance(self.claims[page]["message"], str) and ID.fullmatch(self.claims[page]["message"])
                    for page in pages), "a source-truncated claim has no message sha256 to settle it by")
        for group in chunks(pages):  # the step takes STEP_IDS doc ids at most
            self.transport.dead_letter_truncated(
                [(self.claims[page]["doc_id"], self.claims[page]["message"]) for page in group])
        listed = self.state.setdefault("source_truncated", {})
        for page in pages:
            claim = self.claims.pop(page)
            listed[page] = {"doc_id": claim["doc_id"], "batch": claim["batch"], "scan": claim["scan_base"],
                            "reason": claim["source_truncated"], "at": int(now)}
        self.persist()


def _select_cohort_entry(mapping, keys, *, allow_single_default=False):
    for key in keys:
        if key in mapping:
            return key, mapping[key]
    if allow_single_default and len(mapping) == 1:
        return next(iter(mapping.items()))
    return None, {}


def resolve_watermarks(config, snapshot, status=None, *,
                       low_watermark=None, high_watermark=None, max_global_pending=None,
                       other_app_budget=None, native_slots=None, global_hard_cap=None):
    cohorts = config.get("cohorts") or {}
    app = normalize_cohort_apps(config.get("app", OCR_APP_NAME))
    platform = normalize_cohort_platform(config.get("platform", "all"))
    resource = normalize_cohort_resource(config.get("resource", "cpu"))
    explicit_cohort = config.get("cohort")
    cohort_name = explicit_cohort or f"{app}:{resource}"
    matched_key, cohort_cfg = _select_cohort_entry(
        cohorts,
        (cohort_name,) if explicit_cohort is not None else (cohort_name, app, resource),
        allow_single_default=(explicit_cohort is None),
    )
    _validate_cohort_spec(cohort_cfg, pages_per_host_ceiling(config))
    app = normalize_cohort_apps(cohort_cfg.get("app", app))
    platform = normalize_cohort_platform(cohort_cfg.get("platform", platform))
    resource = normalize_cohort_resource(cohort_cfg.get("resource", resource))
    cohort_name = explicit_cohort or matched_key or f"{app}:{resource}"
    pages_per_host = cohort_cfg.get("pages_per_host", config["pages_per_host"])
    status_cohorts = (status or {}).get("cohorts") or {}
    _, status_cohort = _select_cohort_entry(
        status_cohorts,
        (cohort_name,) if explicit_cohort is not None else (cohort_name, app, resource),
    )
    require(isinstance(status_cohort, dict), "invalid status cohort entry")
    normalize_cohort_platform(platform, app)
    active_hosts = snapshot.get("cohort_active_hosts",
                                status_cohort.get("active_hosts", snapshot["active_hosts"]))
    if native_slots is not None:
        # A native plan (#1780): only its own hosts with a unit's room count.
        active_hosts = sum(slots > 0 for slots in native_slots.values())
    _nonneg_int(active_hosts, MAX_GLOBAL_PENDING, "invalid cohort active_hosts")

    explicit_high = (high_watermark if high_watermark is not None
                     else cohort_cfg.get("high_watermark", config.get("high_watermark")))
    explicit_low = (low_watermark if low_watermark is not None
                    else cohort_cfg.get("low_watermark", config.get("low_watermark")))
    explicit_global = (max_global_pending if max_global_pending is not None
                       else config.get("max_global_pending"))
    # A native plan always admits by its own work (#1780): every app's would stop it for good.
    # It refills as soon as a host has room (low watermark one under the high), to keep CPUs busy.
    cohort_mode = (status is not None or explicit_high is not None or explicit_low is not None or
                   explicit_global is not None or other_app_budget is not None or
                   "cohorts" in config or "cohort" in config or native_slots is not None)

    if explicit_high is not None:
        require(type(explicit_high) is int and 1 <= explicit_high <= MAX_JOBS,
                "invalid high_watermark")
    if explicit_low is not None:
        require(type(explicit_low) is int and 0 <= explicit_low <= MAX_JOBS,
                "invalid low_watermark")
        if explicit_high is not None:
            require(explicit_low <= explicit_high, "low_watermark cannot exceed high_watermark")
        else:
            require(explicit_low <= config["max_pending"], "low_watermark cannot exceed max_pending")
    if explicit_global is not None:
        require(type(explicit_global) is int and 1 <= explicit_global <= MAX_GLOBAL_PENDING,
                "invalid max_global_pending")

    if active_hosts == 0:
        high_target = 0
        low_target = 0
    else:
        if native_slots is not None:
            # CPU fill: each host's units, at most its CPUs and pages_per_host, within max_pending
            # (and a high watermark, when one is set).
            high_target = min(config["max_pending"], sum(native_slots.values()),
                              MAX_JOBS if explicit_high is None else explicit_high)
        elif explicit_high is not None:
            high_target = explicit_high
        else:
            high_target = min(config["max_pending"], active_hosts * pages_per_host)
        if explicit_low is not None:
            low_target = min(explicit_low, high_target)
        elif cohort_mode and native_slots is None:
            low_target = max(0, high_target // 2)
        else:
            low_target = max(0, high_target - 1)

    if explicit_global is not None:
        global_cap = explicit_global
    elif cohort_mode:
        global_cap = max(DEFAULT_MAX_GLOBAL_PENDING, high_target, config["max_pending"])
    else:
        global_cap = high_target
    # The hard cap exists only under a budget, which takes other apps' work out of the cap above.
    require(global_hard_cap is None or other_app_budget is not None,
            "--global-hard-cap needs --other-app-budget")
    hard_cap = validate_global_hard_cap(global_hard_cap)
    if other_app_budget is not None:
        # Against a cap set explicitly, as main checks it in a dry run. A budget as large as
        # the cap would leave the cohort no share of it.
        require(explicit_global is not None and type(other_app_budget) is int and
                0 <= other_app_budget < min(global_cap, hard_cap),
                "invalid other_app_budget")

    return {
        "app": app,
        "platform": platform,
        "resource": resource,
        "cohort": cohort_name,
        "active_hosts": active_hosts,
        "low_watermark": low_target,
        "high_watermark": high_target,
        "max_global_pending": global_cap,
        "other_app_budget": other_app_budget,
        "global_hard_cap": None if other_app_budget is None else hard_cap,
        "cohort_mode": cohort_mode,
    }


def validate_global_hard_cap(value):
    """The bound on every app's unassimilated work under a budget: the feeder's slots unless
    --global-hard-cap raises it, to at most MAX_GLOBAL_PENDING. It is never lowered below the
    slots: max_global_pending is the cap to lower."""
    if value is None:
        return FEEDER_SHMEM_SLOTS
    require(type(value) is int and FEEDER_SHMEM_SLOTS <= value <= MAX_GLOBAL_PENDING,
            f"--global-hard-cap is {FEEDER_SHMEM_SLOTS} to {MAX_GLOBAL_PENDING}")
    return value


def other_app_workunits(snapshot, app):
    """Other apps' unassimilated workunits, by the server's per-app count, at most all of
    `snapshot`'s. None from a server image without the count: then no work is other apps'
    for the budget, and all of it counts in full."""
    counts = snapshot.get("pending_workunits_by_app")
    if counts is None:
        return None
    require(isinstance(counts, dict) and all(isinstance(name, str) and type(n) is int and n >= 0
                                             for name, n in counts.items()),
            "invalid per-app inventory counts")
    return min(snapshot["pending_workunits"], sum(n for name, n in counts.items() if name != app))


def assigned_no_result(snapshot):
    """{app: workunits assigned to one host that have no result after their deadline}, by the
    server's count (#1944), or None from a server image without it. Nothing replaces such a unit
    until `native-stranded.py` or `targeted-stranded.py` settles it; a tick only reports them."""
    counts = snapshot.get("assigned_no_result_by_app")
    if counts is None:
        return None
    require(isinstance(counts, dict) and all(isinstance(name, str) and type(n) is int and n > 0
                                             for name, n in counts.items()),
            "invalid stale assignment inventory counts")
    return dict(sorted(counts.items()))


def counted_pending(info, pending, other):
    """The part of `pending` (unassimilated workunits of every app plus retained backlog, `other`
    of them other apps' by the server's per-app count) that max_global_pending counts. With
    other_app_budget, other apps' work counts only up to the budget, so a backlog no host can
    take can't fill the cap and starve the cohort (#1474); without it, all of it counts."""
    budget = info["other_app_budget"]
    return pending if budget is None else pending - max(0, other - budget)


def global_room(info, pending, other):
    """Room under the global caps, negative past one: max_global_pending for the counted part
    and, with a budget, the hard cap (the feeder's slots unless --global-hard-cap raises it) for
    all of it, every app's work counted in full."""
    room = info["max_global_pending"] - counted_pending(info, pending, other)
    if info["global_hard_cap"] is not None:
        room = min(room, info["global_hard_cap"] - pending)
    return room


def global_cap_reason(info, pending, other):
    """Which global cap `pending` has reached, if any. The hard one first: raising
    max_global_pending doesn't lift it."""
    if info["global_hard_cap"] is not None and pending >= info["global_hard_cap"]:
        return "global_hard_cap"
    if counted_pending(info, pending, other) >= info["max_global_pending"]:
        return "global_safety_cap"
    return None


def _extract_status(snapshot, transport, server_status=None, *, drain=False):
    try:
        raw = server_status() if callable(server_status) else server_status
        if raw is None:
            for key in ("server_status", "server_status_xml"):
                if snapshot.get(key) is not None:
                    raw = snapshot[key]
                    break
            if raw is None and ("apps" in snapshot or "tasks_by_app" in snapshot):
                raw = snapshot
        if raw is None:
            xml_attr = getattr(transport, "server_status_xml", None)
            if xml_attr is not None:
                raw = xml_attr() if callable(xml_attr) else xml_attr
        if raw is None:
            status_attr = getattr(transport, "server_status", None)
            if status_attr is not None:
                raw = status_attr() if callable(status_attr) else status_attr
        return parse_server_status(raw) if raw is not None else None
    except (ValueError, KeyError, TypeError, OSError, RuntimeError):
        if drain:
            return None
        raise


def surya_engine(config):
    """The engine pins a Surya plan stages its units with."""
    surya = config["surya"]
    return {"SURYA_ENGINE_IMAGE": surya["engine_image"], "SURYA_ENGINE_LLAMA": surya["engine_llama"],
            "SURYA_ENGINE_WEIGHTS": surya["engine_weights"]}


def surya_steps(config, room):
    """The bridge steps of one Surya tick that finds room for `room` more results: cut the crops
    of the quality campaign's staged pages, then submit units for up to `room` results (#968).
    `unsent` counts results and `surya submit` makes SURYA_REPLICAS of them per unit."""
    surya = {**SURYA_DEFAULTS, **config["surya"]}
    return [
        ("surya-stage-crops", {
            "SURYA_CAMPAIGN": surya["campaign"], "QUALITY_CAMPAIGN": surya["quality_campaign"],
            **surya_engine(config), "SURYA_MAX": surya["stage_pages"],
            "SURYA_TIMEOUT_SECS": surya["timeout_secs"]}),
        ("surya-submit", {
            "SURYA_CAMPAIGN": surya["campaign"],
            "SURYA_MAX": min(surya["submit_units"], room // SURYA_REPLICAS)}),
    ]


def surya_tick(config, state, transport, persist, now=None, *, drain=False,
               low_watermark=None, high_watermark=None, server_status=None):
    """Top up the usnm_surya queue: at or below the low watermark, stage crops and submit up to
    the high one; above it, do nothing. No inventory, journal or hand-off: the units are the
    bridge's own, and a second tick finds the queue the first one filled."""
    now = time.time() if now is None else now
    low = config["low_watermark"] if low_watermark is None else low_watermark
    high = config["high_watermark"] if high_watermark is None else high_watermark
    _validate_cohort_spec({"low_watermark": low, "high_watermark": high})
    unsent = None
    ran = []
    reason = "draining"
    campaign = config["surya"]["campaign"]
    engine = surya_engine(config)
    record = state.get("surya") or {}
    if record.get("campaign") != campaign:
        # A new campaign: nothing staged under it carries other pins.
        record = {}
    # Staged units keep the pins they were cut with (surya/crops.rs skips an existing job
    # file), so a pin change would leave a backlog the new engine's workers reject. The pins
    # are immutable within a campaign; a new engine takes a new campaign name.
    require(record.get("engine") in (None, engine),
            f"engine pins changed for campaign {campaign}; stage a new engine under a new campaign")
    record.update(campaign=campaign, engine=engine)
    state["surya"] = record
    # A failed staging step may already have written units with these pins.
    persist()
    if not drain:
        status = _extract_status({}, transport, server_status=server_status)
        require(status is not None and SURYA_APP_NAME in status["apps"],
                f"server status has no {SURYA_APP_NAME} counts; refusing to guess the queue")
        unsent = status["apps"][SURYA_APP_NAME]["unsent"]
        room = high - unsent
        if unsent > low:
            reason = "above_low_watermark"
        elif room < SURYA_REPLICAS:
            reason = "no_room"
        else:
            reason = None
            for step, variables in surya_steps(config, room):
                transport.step("bridge", step, **variables)
                ran.append({"step": step, "vars": variables})
                # What ran is on record even if the next step fails.
                record["last_run"] = {"at": int(now), "unsent": unsent, "steps": ran}
                persist()
        record.update(checked_at=int(now), unsent=unsent)
    persist()
    return with_timings({
        "event": "boinc_surya_tick", "schema_version": 1, "at": int(now), "plan": config["plan"],
        "app": SURYA_APP_NAME, "campaign": config["surya"]["campaign"], "draining": drain,
        "unsent": unsent, "low_watermark": low, "high_watermark": high,
        "ran": [item["step"] for item in ran], "steps": ran, "skipped": reason,
    }, transport)


def with_timings(event, transport):
    """The tick's line, with where its time went when the transport keeps Timings (#902)."""
    timings = getattr(transport, "timings", None)
    if isinstance(timings, Timings):
        event["timings"] = timings.summary()
    return event


def gold_scope(entry):
    return f"{entry['campaign']}/{entry['language']}/{entry['profile']}"


def gold_onboarding(config, state, transport, persist, now, *, held, room, recount=None):
    """Run each due gold_onboarding scope's gold-onboard and gold-promote bridge steps (#901).

    A scope is due when its interval has passed since its last run, or GOLD_HELD_INTERVAL_SECONDS
    (an hour) while results are held at collection, if that is shorter. The steps are timed as
    the tick's `gold` phase. The run is recorded before its steps start, so a
    crash or a failing step waits for the next due time instead of retrying every tick. A failed
    step is reported, never hidden, and doesn't stop the tick: collection then holds results
    from uncalibrated hosts exactly as before.

    Gold units count against the global safety cap: `room` is what the cap leaves, and each
    gold-onboard pass may issue at most what is left of it. With none left gold-onboard is
    skipped and gold-promote still runs. Returns the runs and the units they may have issued,
    which the tick then counts as in flight before it refills OCR.

    A native plan's pass at the cap (#1780) still runs gold-onboard once with GOLD_MAX_HOSTS=0,
    which issues nothing and only cancels unreachable and superseded-build units (recorded as the
    run's `gold-retire` step): units of a build no version packages any more could otherwise fill
    the cap for good. `recount()`, when given, is then the room a fresh inventory leaves, and the
    pass issues what that allows."""
    record = state.setdefault("gold_onboarding", {})
    runs = []
    reserved = 0
    for entry in config.get("gold_onboarding", ()):
        scope = gold_scope(entry)
        interval = entry.get("interval_minutes", GOLD_DEFAULT_INTERVAL_MINUTES) * 60
        if held:
            interval = min(interval, GOLD_HELD_INTERVAL_SECONDS)
        last = record.get(scope, {}).get("at")
        if isinstance(last, (int, float)) and 0 <= now - last < interval:
            continue
        variables = {
            "GOLD_CAMPAIGN": entry["campaign"], "GOLD_LANGUAGE": entry["language"],
            "GOLD_PROFILE": entry["profile"], "GOLD_ENGINE_IMAGE": entry.get("image", config["image"]),
            "GOLD_ENGINE_BASE": entry["engine_base"],
            "GOLD_ENGINE_VERSION": entry.get("engine_version", "5.5.0"),
        }
        if config.get("app") == NATIVE_APP_NAME:
            # A native campaign (#1780) for every host BOINC saw lately that a live
            # usnm_gold_native version of the build could be sent to and that isn't trusted for
            # it. No host is named; gold-promote's threshold is the only gate.
            variables["GOLD_NATIVE"] = 1
        issue = min(entry.get("max_hosts", 10), max(0, room - reserved))
        run = {"at": int(now), "held": held, "max_hosts": issue, "steps": {}}
        record[scope] = run
        persist()
        for step in GOLD_STEPS:
            if step == "gold-onboard" and issue < 1 and "GOLD_NATIVE" in variables:
                try:
                    timings = getattr(transport, "timings", None)
                    with timings.phase("gold") if timings is not None else contextlib.nullcontext():
                        transport.step("bridge", step, **variables, GOLD_MAX_HOSTS=0)
                    run["steps"]["gold-retire"] = "ok"
                except RuntimeError as error:
                    run["steps"]["gold-retire"] = str(error)
                persist()
                if recount is not None and run["steps"]["gold-retire"] == "ok":
                    room = recount()
                    issue = min(entry.get("max_hosts", 10), max(0, room - reserved))
                    run["max_hosts"] = issue
                    persist()
            if step == "gold-onboard":
                if issue < 1:
                    run["steps"][step] = GOLD_SKIPPED_AT_CAP
                    persist()
                    continue
                # Counted even if the step fails: it may have issued some units first.
                reserved += issue
            try:
                # Promotion issues nothing; it always takes the configured positive limit.
                limit = issue if step == "gold-onboard" else entry.get("max_hosts", 10)
                timings = getattr(transport, "timings", None)
                with timings.phase("gold") if timings is not None else contextlib.nullcontext():
                    transport.step("bridge", step, **variables, GOLD_MAX_HOSTS=limit)
                run["steps"][step] = "ok"
            except RuntimeError as error:
                run["steps"][step] = str(error)
            persist()
        runs.append({"scope": scope, **run})
    return runs, reserved


def settled_state(directory):
    """A plan's state.json with its refill worker's claims, read while the plan may tick (#2791). A
    tick that saves the claims lets the worker drop them from its file, so a state read before the
    save and a file read after it would both lack them: both are read again when state.json was
    replaced meanwhile."""
    path = directory / "state.json"

    def version():
        found = path.stat()
        return found.st_ino, found.st_mtime_ns, found.st_size

    for _ in range(STATE_READS):
        before = version()
        state = with_refill_worker(json.loads(path.read_text()))
        if version() == before:
            return state
    raise RuntimeError(f"{path} was replaced during each of {STATE_READS} reads of its claims")


def sibling_archived_held(own_dir, dirs):
    """The archived_held entries of other plans' state directories (--check-state-dir): page ->
    every entry ({"job", "message", ...}) any of them holds for it, so no plan's archive is
    dropped when two archived a page under different jobs. Each must hold a readable state.json."""
    own = Path(own_dir).resolve()
    merged = {}
    for directory in dirs:
        directory = Path(directory).resolve()
        require(directory != own, "--check-state-dir names this plan's own state directory")
        entries = json.loads((directory / "state.json").read_text()).get("archived_held", {})
        require(isinstance(entries, dict) and len(entries) <= MAX_ARCHIVED_HELD and
                all(isinstance(entry, dict) and isinstance(entry.get("job"), str) and ID.fullmatch(entry["job"])
                    and isinstance(entry.get("message"), str) and ID.fullmatch(entry["message"])
                    for entry in entries.values()),
                f"{directory}/state.json has no valid archived_held")
        for page, entry in entries.items():
            merged.setdefault(page, []).append(entry)
    return merged


def sibling_claim_messages(own_dir, dirs):
    """The message sha256s of other plans' claims (--check-state-dir): page -> every sha any of
    them recorded when `claim pull` took the page's message, as the queue held it. A claim
    that carries none is left out."""
    own = Path(own_dir).resolve()
    merged = {}
    for directory in dirs:
        directory = Path(directory).resolve()
        require(directory != own, "--check-state-dir names this plan's own state directory")
        claims = settled_state(directory).get("claims", {})
        require(isinstance(claims, dict) and len(claims) <= MAX_JOBS,
                f"{directory}/state.json has no valid claims")
        for page, claim in claims.items():
            message = claim.get("message") if isinstance(claim, dict) else None
            if isinstance(message, str) and ID.fullmatch(message):
                merged.setdefault(page, set()).add(message)
    return merged


def sibling_live_claims(own_dir, dirs):
    """Plan -> page -> the message sha256s of that plan's claims it still holds, for each
    --check-state-dir state that names its plan (`plan`, saved by every tick since #2146 part
    2): like sibling_claim_messages, without the claims a plan let go of (marked `lease_lost` by
    its renewal, or being released). What abandoned_reservation checks; a plan missing here
    was not inspected."""
    own = Path(own_dir).resolve()
    found = {}
    for directory in dirs:
        directory = Path(directory).resolve()
        require(directory != own, "--check-state-dir names this plan's own state directory")
        state = settled_state(directory)
        claims = state.get("claims", {})
        require(isinstance(claims, dict) and len(claims) <= MAX_JOBS,
                f"{directory}/state.json has no valid claims")
        plan = state.get("plan")
        if not isinstance(plan, str) or not plan:
            continue  # no evidence of whose claims these are
        require(plan not in found,
                f"two --check-state-dir states name plan {plan[:64]}: give each plan's state once")
        live = found[plan] = {}
        for page, claim in claims.items():
            if not isinstance(claim, dict) or "lease_lost" in claim or claim.get("release"):
                continue
            message = claim.get("message")
            if isinstance(message, str) and ID.fullmatch(message):
                live.setdefault(page, set()).add(message)
    return found


def sibling_deadline_retries(own_dir, dirs):
    """Plan -> that plan's `deadline_retries` (QueueFeed.deadline_retry, #1417), for each
    --check-state-dir state that names its plan: how reread_past_jobs follows another plan's
    dead-lettered journal to the deadline retry that replaced it (#2122)."""
    own = Path(own_dir).resolve()
    found = {}
    for directory in dirs:
        directory = Path(directory).resolve()
        require(directory != own, "--check-state-dir names this plan's own state directory")
        state = json.loads((directory / "state.json").read_text())
        retries = state.get("deadline_retries", {})
        require(isinstance(retries, dict), f"{directory}/state.json has no valid deadline_retries")
        plan = state.get("plan")
        if not isinstance(plan, str) or not plan:
            continue
        require(plan not in found,
                f"two --check-state-dir states name plan {plan[:64]}: give each plan's state once")
        found[plan] = retries
    return found


def sibling_claim_times(own_dir, dirs, now):
    """Plan -> page -> {(message sha256, claimed_at, adopted)}: each --check-state-dir state's claims that
    name their claim (`claimed_at`), aren't let go of (`lease_lost`, `release`) and whose recorded
    lease hasn't run out; `adopted` when the claim took its claimed_at from a renewal
    (`claimed_at_from`). What QueueFeed.renew_held checks a legacy claim's renewal against."""
    own = Path(own_dir).resolve()
    found = {}
    for directory in dirs:
        directory = Path(directory).resolve()
        require(directory != own, "--check-state-dir names this plan's own state directory")
        state = settled_state(directory)
        claims = state.get("claims", {})
        require(isinstance(claims, dict) and len(claims) <= MAX_JOBS,
                f"{directory}/state.json has no valid claims")
        plan = state.get("plan")
        if not isinstance(plan, str) or not plan:
            continue
        held = found.setdefault(plan, {})
        for page, claim in claims.items():
            if not isinstance(claim, dict) or "lease_lost" in claim or claim.get("release"):
                continue
            message, claimed_at, until = claim.get("message"), claim.get("claimed_at"), claim.get("lease_until")
            if not (isinstance(message, str) and ID.fullmatch(message) and isinstance(claimed_at, str)):
                continue
            if type(until) is int and until <= now:
                continue
            held.setdefault(page, set()).add((message, claimed_at, claim.get("claimed_at_from") == "renew"))
    return found


def queue_message_sha256(message):
    """The sha256 of a journal's queue message as the queue holds it: base64 of its compact JSON,
    fields in the journal's order, as usnm-boinc's OcrMessage::encode writes it and `claim pull`
    hashes it. A message that doesn't come out the same (a float written differently) just
    matches nothing."""
    text = base64.b64encode(json.dumps(message, separators=(",", ":"), ensure_ascii=False).encode())
    return hashlib.sha256(text).hexdigest()


def claimed_messages(claims, sibling_claims=None):
    """Page -> the message sha256s `claim pull` recorded for it, in this plan's claims and in the
    other plans' (--check-state-dir): what settled_messages checks a journal's message against."""
    found = {page: set(shas) for page, shas in (sibling_claims or {}).items()}
    for page, claim in (claims or {}).items():
        message = claim.get("message") if isinstance(claim, dict) else None
        if isinstance(message, str) and ID.fullmatch(message):
            found.setdefault(page, set()).add(message)
    return found


def faulty_pages(records, deadline_retries=None):
    """The pages of which some plan's own journals don't name one current job (#1698).
    `deadline_retries` is plan -> the controller state's entry of that name. A deadline retry of a
    plan whose state wasn't read can't be told from a second job, so its page counts too."""
    histories = {}
    for record in records:
        message = (record.get("job") or {}).get("message")
        page = message.get("page") if isinstance(message, dict) else None
        if isinstance(page, str):
            histories.setdefault((str(record.get("plan")), page), []).append(record)
    found = set()
    for (plan, page), history in histories.items():
        if len(history) == 1 and not history[0].get("retry"):
            continue
        try:
            current_journal(page, history, (deadline_retries or {}).get(plan))
        except JournalFault:
            found.add(page)
    return found


def settled_messages(records, claimed=None, deadline_retries=None):
    """Doc id -> the queue message sha256s of journals, of any plan, settled for good with a
    result: published, kept by a held scope (#835), or a reserved first attempt the history
    archive holds published (`archived_run`, whose claim renew_held no longer renews). Such a
    message, back after its lease, is
    the same message that job ran: the claim step deletes it (held-pages list) rather than claim
    it again and pass it over as settled elsewhere. A failed, pending or in-flight job's message
    is never listed.

    The journal's message is not always the queue's byte for byte: the export parses its score
    as a float and can land one ulp off the number the seeder wrote (13 % of 556 held srp pages,
    11 Nov 2026), so the sha256 written out again matches nothing. `claimed` (claimed_messages)
    holds the shas `claim pull` recorded; when the message's own sha256 isn't among a page's
    claims, a neighbouring score's is tried, and one that is among them is listed too. A sha256
    nobody claimed is never listed, so a newer message of the page stays new work.

    No message of a page in `faulty_pages` is listed, whatever plan's journals are at fault: the
    queue keeps it until an operator has put them right (#1698)."""
    claimed = claimed or {}
    faulty = faulty_pages(records, deadline_retries)
    found = {}
    for record in records:
        if not (record.get("stage") == "published" or kept_by_policy(record)
                or bool(record.get("archived_run"))):
            continue
        message = (record.get("job") or {}).get("message")
        page = message.get("page") if isinstance(message, dict) else None
        if isinstance(page, str) and PAGE_KEY.fullmatch(page) and page not in faulty:
            shas = found.setdefault(page.replace("/", "_"), set())
            own = queue_message_sha256(message)
            shas.add(own)
            wanted = claimed.get(page, set())
            score = message.get("score")
            # A message the page's claims already hold byte for byte needs no neighbour: a claim
            # of an adjacent score is then another message, and stays new work.
            if wanted and own not in wanted and type(score) is float and math.isfinite(score):
                for toward in (math.inf, -math.inf):
                    sha = queue_message_sha256({**message, "score": math.nextafter(score, toward)})
                    if sha in wanted:
                        shas.add(sha)
    return found


def kept_by_policy(record):
    """Collected and kept, not published, because the trust list holds the job's scope (#835):
    nothing is wrong with it, and collecting it again changes nothing until the hold is lifted."""
    return record["stage"] not in ("published", "failed") and bool(record.get("held"))


NATIVE_PAUSE_CLEARS = 5  # automatic clears of a native pause kept on record (#1961)
NATIVE_COLLECT_PAUSE = ("collect left a native result unpublished", "a native result is kept by a held scope")


def pause_journals(owned, conflicts):
    """This plan's own journals the native pause counts (#2326): `owned`, plus the own journal of
    each page passed over for another plan's journal (`conflicts`, #1685), which a tick never
    collects, so a result held in one keeps the pause until it is settled. Of a page passed over
    for its own journals (#1698), each counts."""
    return (list(owned.values()) + [entry["own"] for entry in conflicts.values() if entry["own"] is not None]
            + [record for entry in conflicts.values() for record in entry.get("journals", ())])


def quarantined_jobs(conflicts):
    """The jobs of the pages passed over for their own journals (#1698)."""
    return {record["job"]["id"] for entry in conflicts.values() for record in entry.get("journals", ())}


def published_passed_over(conflicts):
    """How many passed-over pages (#1685, #1698) this plan has a published journal of."""
    return sum(any(record["stage"] == "published"
                   for record in ([entry["own"]] if entry["own"] else entry.get("journals", ())))
               for entry in conflicts.values())


def native_pause_from_collect(paused):
    """Whether a native pause is the collect step's (an unpublished or kept result), the only
    kind a tick clears by itself (#1961). A failed or refused submission's pause never is: it
    waits for --resume-native. A pause written before `cause` existed is told by its reason."""
    if "cause" in paused:
        return paused["cause"] == "collect"
    return str(paused.get("reason", "")).startswith(NATIVE_COLLECT_PAUSE)


def native_submit_pause_jobs(paused, submitted, existing_jobs, existing_workunits, pending_jobs, server,
                             existing_limit):
    """Every job of a failed submission, if the server holds none of them (no BOINC workunit, no
    pending result, no bridge journal), else an empty set. Once no hand-off journal is there for
    them either, the pause has nothing left to reconcile, and --resume-native would only lift it.
    `submitted` is the state's native_pause_submitted, every job of the submission: the pause
    itself names the first five. A pause recorded without that list counts only if it names fewer
    than five. A pause with no jobs named, or a workunit inventory at its limit (counting archived
    bundles that have no journal), is never proof."""
    jobs = paused.get("jobs")
    if isinstance(submitted, dict) and submitted.get("at") == paused.get("at"):
        jobs = submitted.get("jobs")
    elif isinstance(jobs, list) and len(jobs) >= 5:
        return set()
    if not isinstance(jobs, list) or max(len(existing_jobs), existing_workunits) >= existing_limit:
        return set()
    jobs = set(jobs)
    return set() if jobs & (set(existing_jobs) | set(pending_jobs) | set(server)) else jobs


def owed_native_pause_clears(state):
    """The automatic pause clears whose alert no flushed summary has carried yet (#1961), oldest
    first. A queue: a second clear before the first was alerted is added, never written over the
    first. The first form of the marker held one clear, as an object."""
    owed = state.get("native_pause_clear_pending")
    if isinstance(owed, dict):
        return [owed]
    return [clear for clear in owed if isinstance(clear, dict)] if isinstance(owed, list) else []


def rebuilt_failed_first_attempt(record, remote):
    """A first attempt exported again under the job id of one that failed for good (#2340): the
    plan and the queue time are not in a first attempt's id, so a page given back and requested
    again can get it. The bridge's journal of the old attempt is at `failed`, and the inventory
    says its spool holds BOINC's terminal marker (`spool_failed`). Collect reads that marker
    before any output, so collecting this job can only mark it failed, and the page is
    dead-lettered like any other terminal failure. It is never submitted: submission needs a
    bridge journal that is absent or reserved. Without `spool_failed` (an older server image, a
    spool already archived, or a journal marked failed for another reason, such as a rejected
    result) this is false, and the tick stops as before."""
    return (record["stage"] == "reserved" and not record.get("retry") and bool(remote)
            and remote.get("stage") == "failed" and remote.get("spool_failed") is True
            and bool(remote.get("spool")))


def given_up_before(record, remote):
    """The server settled an earlier reservation under this job id as failed (GIVE_UP_REFUSED,
    docs/boinc/server/job-gate.md), and its entry is still there. That marker is not this record's
    result. The job is neither collected nor submitted until the archive removes the entry."""
    return (record["stage"] == "reserved" and bool(remote) and remote.get("stage") == "reserved"
            and remote.get("spool_failed") is True and bool(remote.get("refused_stamp"))
            and bool(record.get("stamp")) and remote["refused_stamp"] != record["stamp"])


def archived_published_run(archive, job_id):
    """The archive batch that holds a published run of `job_id`, or None (archived_run_of)."""
    found = archived_run_of(archive, job_id)
    return found[0] if found is not None and found[1] == "published" else None


def archived_run_of(archive, job_id):
    """The archive batch that holds a run of `job_id` that is over, and how it ended, as (batch,
    "published" or "failed"), or None (#2340 follow-up, #2725). Only the latest batch with the job
    counts: a job can run again under the same id once BOINC has purged its workunit, so an
    earlier batch says nothing about a later run whose own batch isn't proven.

    The history archive (archive_history.py, held-archive.sh) takes a published page's journal
    and spool out of the hand-off, and its bridge journal and spool out of the BOINC host. It
    has no db step, so BOINC keeps the finished workunit `usnm_<id>`. When the queue gives the
    same page again with the same batch, language, reason and score, the plan's export builds
    the same first-attempt id and writes a new journal for it at `reserved`. BOINC already has
    that workunit, so the job can't be submitted, and nothing is left on the server to collect.

    A batch counts only when `archive` is given (--archive-dir), its dispatch and bridge
    receipts are both complete for the batch's manifest, and the archived journal is the
    same job at `published` or `failed`. Anything else, or any error reading them, is None, and
    the tick stops on the mismatch as before. A page whose job failed for good is archived the same way
    (`archive_history.py dispatch --include-failed`), with its journal at `failed`."""
    if archive is None or not ID.fullmatch(job_id):
        return None
    try:
        path = max(archive.glob(f"batches/[0-9]*/handoff/dispatch/jobs/{job_id}/record.json"),
                   key=lambda found: int(found.parents[4].name), default=None)
        if path is None or path.is_symlink() or path.stat().st_size > 131072:  # read_journal_cache's journal limit
            return None
        batch = path.parents[4]
        record = json.loads(path.read_text())
        if not (isinstance(record, dict) and record.get("stage") in ("published", "failed")
                and isinstance(record.get("job"), dict) and record["job"].get("id") == job_id):
            return None
        manifest = hashlib.sha256((batch / "manifest.json").read_bytes()).hexdigest()
        receipts = [json.loads((batch / "receipts" / name).read_text())
                    for name in ("dispatch.json", "bridge.json")]
        if all(isinstance(receipt, dict) and receipt.get("complete") is True
               and receipt.get("manifest_sha256") == manifest for receipt in receipts):
            return batch.name, record["stage"]
    except (OSError, ValueError):
        return None
    return None


def settled(record):
    """Nothing more for the controller to do with this job: published, failed for good, kept
    by a held trust scope, or a run the archive holds, published or failed (archived_run_of)."""
    return (record["stage"] in ("published", "failed") or kept_by_policy(record)
            or bool(record.get("archived_run")) or bool(record.get("archived_failed")))


def retained_backlog(config, records, owned, selected, pending_jobs, passed=()):
    """Work the global cap counts beyond BOINC's pending workunits: journals of any plan that
    are neither settled nor pending on BOINC (uncollected results, recovered reservations),
    and selected pages with no journal yet, less those that can't get one until their held
    message is back (`other_message`). `passed` are pages passed over for another plan's
    journal (#1685): not missing work, though their unsettled journals still count."""
    uncollected = sum(
        not settled(record) and record["job"]["id"] not in pending_jobs
        for record in records
    )
    missing = [page for page in config["pages"] if page["page"] in selected and page["page"] not in owned
               and page["page"] not in passed and not page.get("other_message")]
    return uncollected, missing


def held_results(state, held_jobs, now):
    """Track since when each result has been held at collection (returned by BOINC, not
    published); returns the count and the oldest one's age in seconds."""
    since = state.setdefault("held_since", {})
    for job_id in [job_id for job_id in since if job_id not in held_jobs]:
        del since[job_id]
    for job_id in held_jobs:
        since.setdefault(job_id, int(now))
    return len(since), int(max((now - at for at in since.values()), default=0))


def native_capacity(config, snapshot):
    """A native plan's room on each of its hosts (#1780): `units_per_cpu` units (default 1) for
    each CPU the host's client last reported (the inventory's host_cpus), at most pages_per_host.
    A host not active in the last day, or an inventory from a server image without host_cpus,
    gets none. A host asks for work only now and then, and backs off when it finds none, so a
    room of one unit per CPU leaves it idle between ticks; units_per_cpu is what makes the room
    last."""
    cpus = snapshot.get("host_cpus", {})
    require(isinstance(cpus, dict) and len(cpus) <= 100000 and
            all(isinstance(host, str) and host.isdecimal() and type(n) is int and n >= 0
                for host, n in cpus.items()), "invalid host CPU inventory")
    per_cpu = config.get("units_per_cpu", 1)
    return {host: min(cpus.get(str(host), 0) * per_cpu, config["pages_per_host"])
            for host in config["native_hosts"]}


def native_plan_hosts(config, snapshot, languages=()):
    """A native plan's hosts (#1780): its `native_hosts` list, or with "trusted" each host the
    inventory's native_trusted_hosts (`usnm-boinc host-trust native-trusted` on the BOINC host,
    as `Trust::refuse_native_job` admits) lists for the plan's `image` in every language the plan
    claims (claim_languages and `languages`, --claim-language's), that asked for work in the last
    day (host_cpus), and isn't one of its spot check's peers. A page of any of those languages
    may go to any of the hosts, so a host must be admitted for all of them. An inventory without
    native_trusted_hosts or host_cpus gives none: the plan fails closed."""
    hosts = config["native_hosts"]
    if hosts != NATIVE_HOSTS_FROM_TRUST:
        return hosts
    cpus = snapshot.get("host_cpus")
    if not isinstance(snapshot.get("native_trusted_hosts"), dict) or not isinstance(cpus, dict):
        return []
    by_language = native_language_hosts(config, snapshot)
    admitted = None
    for language in list(config["claim_languages"]) + list(languages):
        listed = by_language.get(language, set())
        admitted = listed if admitted is None else admitted & listed
    spec = config.get(NATIVE_SPOT_KEY) or {}
    peers = {peer["host"] for key in ("peers", "third_peers") for peer in spec.get(key, ())}
    return sorted(host for host in admitted or () if str(host) in cpus and host not in peers)[:MAX_NATIVE_HOSTS]


def native_language_hosts(config, snapshot):
    """language -> the hosts the inventory's native_trusted_hosts admits for the plan's `image`
    in it (#1780), or {} from an inventory without the key."""
    admitted = snapshot.get("native_trusted_hosts")
    if not isinstance(admitted, dict):
        return {}
    by_language = admitted.get(config["image"], {})
    require(isinstance(by_language, dict) and all(
        isinstance(listed, list) and all(type(h) is int and h > 0 for h in listed)
        for listed in by_language.values()), "invalid native trusted host inventory")
    return {language: set(listed) for language, listed in by_language.items()}


def native_other_units(config, snapshot, targets):
    """Each host's native units that aren't this plan's own (#1780): the inventory's
    native_host_units (every unassimilated usnm_ocr_native unit assigned to the host: other
    plans', spot replays', retries') less this plan's units on that host (`targets`, its
    native_targets). Several plans may share a host, and a host's room is shared: each plan counts
    the others' units against it. None from an inventory without native_host_units."""
    units = snapshot.get("native_host_units")
    if units is None:
        return None
    require(isinstance(units, dict) and len(units) <= 100000 and all(
        isinstance(host, str) and host.isdecimal() and isinstance(entry, dict)
        and type(entry.get("units")) is int and entry["units"] >= 0
        and isinstance(entry.get("jobs"), list) and len(entry["jobs"]) <= entry["units"]
        for host, entry in units.items()), "invalid native unit inventory")
    others = {}
    for host, entry in units.items():
        own = sum(targets.get(job_id) == int(host) for job_id in entry["jobs"])
        others[int(host)] = max(0, entry["units"] - own)
    return others


def native_shared_slots(slots, others, from_trust):
    """A host's room for this plan with the other plans' units on it taken off (#1780): each
    plan's own limit (units_per_cpu times CPUs, at most pages_per_host, its spot checks' limit)
    then bounds every native plan's units on the host together, not this plan's alone. With
    "trusted" and no per-host count in the inventory, no room; a listed plan keeps its own count
    (an inventory from before the count)."""
    if others is None:
        return {host: 0 for host in slots} if from_trust else slots
    return {host: max(0, room - others.get(host, 0)) for host, room in slots.items()}


def assign_native_hosts(job_ids, slots, outstanding, admits=None, limit=None):
    """(job id, host) for as many of `job_ids` as the hosts have room for: each to the host with
    the most room left (the lowest id on a tie), never past a host's slots. `outstanding` (host
    -> its units not yet settled) is updated. `admits(job id)`, when given, is the set of hosts
    that job may go to (#1780: a job claimed under another tick's --claim-language is for its
    own language's hosts); a job none of them has room for is passed over. At most `limit` units
    (None: no limit) are assigned."""
    units = []
    for job_id in job_ids:
        if limit is not None and len(units) >= limit:
            break
        room = {host: n - outstanding.get(host, 0) for host, n in slots.items()}
        if max(room.values(), default=0) <= 0:
            break
        if admits is not None:
            allowed = admits(job_id)
            room = {host: n for host, n in room.items() if host in allowed}
        host = max(sorted(room), key=lambda h: room[h], default=None)
        if host is None or room[host] <= 0:
            continue
        outstanding[host] = outstanding.get(host, 0) + 1
        units.append((job_id, host))
    return units


def native_submit_untouched(transport, job_ids, clock):
    """True only when a fresh inventory proves the server holds nothing for these jobs: no BOINC
    workunit named usnm_<job> and no bridge journal. Anything unreadable, or a workunit list cut
    at its limit, is not proof. `clock()` is the time now, read after the inventory: the failed
    step may have waited the lock for 20 minutes, so the tick's own start says nothing."""
    try:
        snapshot = transport.inventory()
        limit = snapshot.get("existing_jobs_limit", MAX_JOBS)
        existing, pending, journals = snapshot["existing_jobs"], snapshot["pending_jobs"], snapshot["jobs"]
        if (snapshot["schema_version"] != 1 or not -60 <= clock() - snapshot["created_at"] <= 3600
                or not isinstance(existing, list) or not isinstance(pending, list)
                or not isinstance(journals, dict) or type(limit) is not int or len(existing) >= limit):
            return False
        return not set(job_ids) & (set(existing) | set(pending) | set(journals))
    except (ValueError, KeyError, TypeError, OSError, RuntimeError):
        return False


# Native spot checks (#1863, docs/boinc/apps/native-ocr.md): a share of each native host's
# published pages is read again by a second host trusted for the same build, or for one
# boinc/project/native-build-trust.json lists as identical, and the two results are compared
# byte for byte, ALTO confidence attributes excepted, on the BOINC host (usnm-boinc host-trust
# native-spot). Off unless the plan has native_spot_check; with it, a host's room is its full room only while its checks run.
NATIVE_SPOT_KEY = "native_spot_check"
NATIVE_SPOT_FIELDS = {"share", "canary_pages_per_host", "max_outstanding_per_peer", "fresh_hours", "peers",
                      "lock_wait_secs", "cross_build", "third_peers", "max_per_tick", "budget_secs"}
# 1 page in 20 by default: a systematic fault on a host shows within about 20 of its pages,
# and a peer reading for one other host spends about 5% of that host's output on it.
NATIVE_SPOT_SHARE = 0.05
NATIVE_SPOT_CANARY = 10
NATIVE_SPOT_PER_PEER = 4
NATIVE_SPOT_FRESH_HOURS = 48
# How long the native-spot step waits for the BOINC host's step lock (#1919). The step runs after
# submit; past this wait it is skipped for the tick and tried again on the next one.
NATIVE_SPOT_LOCK_WAIT_SECS = 10
NATIVE_SPOT_MAX_LOCK_WAIT_SECS = 60
# How much of a tick the native-spot step may take (#1940): at most max_per_tick replays made and
# compared, and, with budget_secs, in runs of NATIVE_SPOT_RUN items, none started once that long
# has passed. The bridge's step has no budget of its own, as container-spot's has, so the
# controller bounds it from outside, to budget_secs and one run. Without the two, the step is
# as before: one run of up to 100 comparisons and 100 new replays, however long it takes.
NATIVE_SPOT_PER_TICK = 200
NATIVE_SPOT_MAX_BUDGET_SECS = 600
NATIVE_SPOT_RUN = 5
# Skipped on a busy lock for this long in a row: native_spot_lock_busy is raised. Well inside
# fresh_hours' default, after which the hosts fall back to canary size.
NATIVE_SPOT_LOCK_BUSY_ALERT_SECS = 6 * 3600
# A replay not back after this long (BOINC's delay_bound is 72 hours) is given up as unverified.
NATIVE_SPOT_MAX_AGE = 96 * 3600
# What a mismatch record keeps of each host's results published since its last match.
NATIVE_SPOT_UNCHECKED = 2000
NATIVE_SPOT_MISMATCHES = 100
# The cross-build tier's ruling (Science Coordinator, 16 Nov 2026): a pair outside the limits
# keeps both readings out of import until a third reading settles the page, and a host's last
# NATIVE_SPOT_WINDOW first-reading pairs trip its feed hold when more than
# NATIVE_SPOT_TRIP_OUTSIDE_SHARE of them are `outside`, or any has word F1 under
# NATIVE_SPOT_TRIP_MIN_F1 on a page whose peer passes the completeness gate (#1915). The trip
# needs NATIVE_SPOT_TRIP_MIN_PAIRS pairs before the share counts, so one early outside is not
# 100%; the F1 rule needs none.
NATIVE_SPOT_WINDOW = 50
NATIVE_SPOT_TRIP_OUTSIDE_SHARE = 0.25
NATIVE_SPOT_TRIP_MIN_F1 = 0.50
NATIVE_SPOT_TRIP_MIN_PAIRS = 20
NATIVE_SPOT_TRIPS = 100
NATIVE_SPOT_THIRD_ATTEMPTS = 3
# Compared pair statuses, for the pair log.
# A first-reading pair under NATIVE_SPOT_TRIP_MIN_F1 is no trip on its own (16 Nov 2026, second
# ruling): the controller scores both readings against LoC's text for the page (server side, from
# the bulk OCR archives in the scan-fetch container), and the host is at fault only when its reading is at least
# NATIVE_SPOT_LOC_GAP below the peer's in word F1. Both far from LoC is a hard page: logged, no
# trip. With no LoC text the first such pair only alerts, and a second one in the host's window
# of NATIVE_SPOT_WINDOW pairs holds the feed. At most NATIVE_SPOT_LOC_PER_TICK pages are scored a
# tick (each may read a bulk archive), and NATIVE_SPOT_LOC_QUEUE wait at most.
NATIVE_SPOT_LOC_GAP = 0.20
NATIVE_SPOT_LOC_PER_TICK = 2
NATIVE_SPOT_LOC_QUEUE = 20
NATIVE_SPOT_LOC_TIMEOUT_SECS = 600
NATIVE_SPOT_LOW_F1_LOG = 100
NATIVE_SPOT_RESOLUTIONS = 100
NATIVE_SPOT_RESOLUTION_LOG = "native-spot-resolutions.jsonl"
NATIVE_SPOT_PAIR_STATUSES = ("match", "outside", "mismatch")
# Pair records waiting for the store (a failing disk): the newest are kept.
NATIVE_SPOT_PAIR_QUEUE = 5000
NATIVE_BUILD_TRUST = REPO / "boinc/project/native-build-trust.json"
# Sampling draws from the OS: chosen after the result came back, so a host can't tell at dispatch
# which of its units will be checked. Tests replace it.
SPOT_RANDOM = random.SystemRandom()


def native_comparable(a, b, registry=None):
    """Whether results of builds `a` and `b` compare byte for byte: the same digest, or a pair
    native-build-trust.json lists (as usnm-boinc's BuildTrust::comparable)."""
    if a == b:
        return True
    if registry is None:
        registry = json.loads(NATIVE_BUILD_TRUST.read_text())
    return sorted((a, b)) in [pair.get("digests") for pair in registry.get("equivalent", [])]


def native_cross_build(a, b, registry=None):
    """Whether builds `a` and `b` are a pair native-build-trust.json lists for cross-build checks:
    different builds of one engine version, compared under limits, not byte for byte (as
    usnm-boinc's BuildTrust::cross_build). Never for the same digest or a byte-for-byte pair."""
    if native_comparable(a, b, registry):
        return False
    if registry is None:
        registry = json.loads(NATIVE_BUILD_TRUST.read_text())
    return sorted((a, b)) in [pair.get("digests") for pair in registry.get("cross_build", [])]


def _validate_native_spot(config):
    if NATIVE_SPOT_KEY not in config:
        return
    spec = config[NATIVE_SPOT_KEY]
    require(config.get("app") == NATIVE_APP_NAME, f"{NATIVE_SPOT_KEY} is for {NATIVE_APP_NAME} plans")
    require(isinstance(spec, dict) and set(spec) <= NATIVE_SPOT_FIELDS,
            f"{NATIVE_SPOT_KEY} takes {', '.join(sorted(NATIVE_SPOT_FIELDS))}")
    share = spec.get("share", NATIVE_SPOT_SHARE)
    require(type(share) in (int, float) and 0 < share <= 0.5, f"{NATIVE_SPOT_KEY}.share: above 0, at most 0.5")
    canary = spec.get("canary_pages_per_host", NATIVE_SPOT_CANARY)
    require(type(canary) is int and 0 <= canary <= config["pages_per_host"],
            f"{NATIVE_SPOT_KEY}.canary_pages_per_host: 0 to pages_per_host")
    per_peer = spec.get("max_outstanding_per_peer", NATIVE_SPOT_PER_PEER)
    require(type(per_peer) is int and 1 <= per_peer <= 100, f"{NATIVE_SPOT_KEY}.max_outstanding_per_peer: 1 to 100")
    fresh = spec.get("fresh_hours", NATIVE_SPOT_FRESH_HOURS)
    require(type(fresh) is int and 1 <= fresh <= 720, f"{NATIVE_SPOT_KEY}.fresh_hours: 1 to 720")
    wait = spec.get("lock_wait_secs", NATIVE_SPOT_LOCK_WAIT_SECS)
    require(type(wait) is int and 0 <= wait <= NATIVE_SPOT_MAX_LOCK_WAIT_SECS,
            f"{NATIVE_SPOT_KEY}.lock_wait_secs: 0 to {NATIVE_SPOT_MAX_LOCK_WAIT_SECS}")
    per_tick = spec.get("max_per_tick", NATIVE_SPOT_PER_TICK)
    require(type(per_tick) is int and 1 <= per_tick <= NATIVE_SPOT_PER_TICK,
            f"{NATIVE_SPOT_KEY}.max_per_tick: 1 to {NATIVE_SPOT_PER_TICK}")
    budget = spec.get("budget_secs")
    require("budget_secs" not in spec or type(budget) is int and 1 <= budget <= NATIVE_SPOT_MAX_BUDGET_SECS,
            f"{NATIVE_SPOT_KEY}.budget_secs: 1 to {NATIVE_SPOT_MAX_BUDGET_SECS}")
    cross_build = spec.get("cross_build", False)
    require(type(cross_build) is bool, f"{NATIVE_SPOT_KEY}.cross_build: true or false")
    # With "trusted" (#1780) the hosts aren't known until a tick: a peer is left out of them then.
    listed = config["native_hosts"] if isinstance(config["native_hosts"], list) else []
    peers = spec.get("peers", [])
    require(isinstance(peers, list) and len(peers) <= MAX_NATIVE_HOSTS, f"{NATIVE_SPOT_KEY}.peers is a list")
    seen = set()
    for peer in peers:
        require(isinstance(peer, dict) and set(peer) == {"host", "image"} and type(peer["host"]) is int
                and 1 <= peer["host"] <= 9999999999 and isinstance(peer["image"], str)
                and re.fullmatch(r"sha256:[0-9a-f]{64}", peer["image"]),
                f"a {NATIVE_SPOT_KEY} peer is {{host, image}}")
        require(peer["host"] not in listed and peer["host"] not in seen,
                f"a {NATIVE_SPOT_KEY} peer is not one of the plan's native_hosts, and is listed once")
        if cross_build:
            # Opt-in: a peer on a listed cross-build pair of the plan's build, which compares by
            # limits (no hold on a page outside them), or on an identical one.
            require(native_comparable(config["image"], peer["image"])
                    or native_cross_build(config["image"], peer["image"]),
                    f"peer {peer['host']}'s build {peer['image']} is not listed as identical to the plan's, "
                    "nor as a cross-build pair, in boinc/project/native-build-trust.json")
        else:
            require(native_comparable(config["image"], peer["image"]),
                    f"peer {peer['host']}'s build {peer['image']} is not listed as identical to the plan's "
                    "in boinc/project/native-build-trust.json")
        seen.add(peer["host"])
    # A page's third reading (16 Nov 2026 ruling) is made on a second host of the peers' kind.
    third = spec.get("third_peers", [])
    require(isinstance(third, list) and len(third) <= MAX_NATIVE_HOSTS, f"{NATIVE_SPOT_KEY}.third_peers is a list")
    for peer in third:
        require(isinstance(peer, dict) and set(peer) == {"host", "image"} and type(peer["host"]) is int
                and 1 <= peer["host"] <= 9999999999 and isinstance(peer["image"], str)
                and re.fullmatch(r"sha256:[0-9a-f]{64}", peer["image"]),
                f"a {NATIVE_SPOT_KEY} third peer is {{host, image}}")
        require(peer["host"] not in listed and peer["host"] not in seen,
                f"a {NATIVE_SPOT_KEY} third peer is not a native host or a peer, and is listed once")
        # The second reading of a page the plan's build read badly is another build's: a host of the
        # plan's own build would only repeat it. So a cross-build pair is required.
        require(cross_build and native_cross_build(config["image"], peer["image"]),
                f"third peer {peer['host']}'s build {peer['image']} is not listed as a cross-build pair of "
                "the plan's in boinc/project/native-build-trust.json, or cross_build is off")
        seen.add(peer["host"])


def _spot(state):
    return state.setdefault("native_spot", {})


def native_spot_active(snapshot):
    """The hosts the inventory saw ask for work in the last day (its host_cpus), or None from a
    server image whose inventory has no host_cpus."""
    cpus = snapshot.get("host_cpus")
    return None if cpus is None else {int(host) for host in cpus}


def native_spot_peers(config, state, slots, host, active=None):
    """The hosts that may read `host`'s pages again, with their build: the plan's other active
    hosts, and the configured peers on a listed build that are active (`active`, the hosts the
    inventory saw lately; None: not known), none of them held. A replay is assigned to its peer,
    and BOINC sends it only when that host asks for work (#1919)."""
    spec = config.get(NATIVE_SPOT_KEY) or {}
    held = _spot(state).get("holds", {})
    peers = [(other, config["image"]) for other in config["native_hosts"]
             if other != host and slots.get(other, 0) > 0 and str(other) not in held]
    peers += [(peer["host"], peer["image"]) for peer in spec.get("peers", [])
              if peer["host"] != host and str(peer["host"]) not in held
              and (active is None or peer["host"] in active)]
    return peers


def native_spot_running(config, state, slots, host, now, active=None):
    """Whether `host`'s checks run: a peer is there, nothing has stopped the replay step, and one
    of its pages matched a peer's within fresh_hours. Until then it stays at canary size. A step
    skipped on a busy lock stops nothing: only fresh_hours without a match does."""
    spec = config.get(NATIVE_SPOT_KEY) or {}
    spot = _spot(state)
    fresh = spec.get("fresh_hours", NATIVE_SPOT_FRESH_HOURS) * 3600
    last = spot.get("last_match", {}).get(str(host))
    return (bool(native_spot_peers(config, state, slots, host, active)) and not spot.get("failing")
            and last is not None and now - last <= fresh)


def native_spot_slots(config, state, slots, now, active=None):
    """A native plan's room on each host (native_capacity), as its spot checks allow (#1863):
    unchanged without native_spot_check; otherwise none for a held host, and at most
    canary_pages_per_host for one whose checks aren't running."""
    if NATIVE_SPOT_KEY not in config:
        return slots
    spec = config[NATIVE_SPOT_KEY]
    canary = spec.get("canary_pages_per_host", NATIVE_SPOT_CANARY)
    held = _spot(state).get("holds", {})
    out = {}
    for host, room in slots.items():
        if str(host) in held:
            out[host] = 0
        elif native_spot_running(config, state, slots, host, now, active):
            out[host] = room
        else:
            out[host] = min(room, canary)
    return out


NATIVE_SPOT_PAIR_LOG = "native-spot-pairs.jsonl"


def pair_key(record):
    """A pair's identity: the replay (job, peer host), and whether it is the third reading."""
    return (record.get("job"), record.get("peer_host"), bool(record.get("third_reading")))


def resolution_key(record):
    """A resolution's identity: the page's job, which a third reading settles once."""
    return record.get("job")


class PairStore:
    """The plan's pair store (`native-spot-pairs.jsonl` in its state directory), which
    `boinc/scripts/native_spot_pair_report.py` reads. Append only, and idempotent: a pair it already
    holds (the controller stopped between the write and its state) is not written again. The
    identities in the file are read once, on the first append, so a flush of n records costs one
    pass over the history and not n."""

    def __init__(self, path, key=pair_key):
        self.path = Path(path)
        self.key = key
        self.keys = None

    def load(self):
        self.keys = set()
        try:
            lines = self.path.read_text().splitlines()
        except FileNotFoundError:
            return
        for line in lines:
            try:
                self.keys.add(self.key(json.loads(line)))
            except ValueError:
                continue

    def append(self, record):
        """Write `record` unless the store has it; whether it wrote."""
        if self.keys is None:
            self.load()
        key = self.key(record)
        if key in self.keys:
            return False
        line = json.dumps(record, sort_keys=True) + "\n"
        fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        self.keys.add(key)
        return True


def append_pair_log(path, record):
    """One pair into the store at `path`, once: see PairStore."""
    return PairStore(path).append(record)


def native_spot_cross(config, image):
    """Whether a peer on build `image` reads a page of the plan's build by the cross-build tier,
    whose `outside` pairs keep a page out of import (16 Nov 2026 ruling)."""
    return image != config["image"] and native_cross_build(config["image"], image)


def native_spot_sample(config, state, slots, published, now, rng=None, active=None, gate=False):
    """Note each newly published native page against its host, and draw each one for a replay
    with probability `share` (SPOT_RANDOM, after the result came back). `published` is
    (job id, host, page, original spool). A drawn page goes to the peer with the fewest replays
    out, if one has room; otherwise it is counted as skipped, never queued for later.
    With `gate` the pages are results that came back and are not yet collected: one drawn for a
    peer on a cross-build tier is kept out of collection (`gated`) until the pair, and if need be
    a third reading, settles it. Such a page isn't published, so it isn't in the host's
    unchecked list."""
    spec = config[NATIVE_SPOT_KEY]
    rng = SPOT_RANDOM if rng is None else rng
    spot = _spot(state)
    share = spec.get("share", NATIVE_SPOT_SHARE)
    per_peer = spec.get("max_outstanding_per_peer", NATIVE_SPOT_PER_PEER)
    pending = spot.setdefault("pending", {})
    unchecked = spot.setdefault("unchecked", {})
    counts = spot.setdefault("counts", {})
    for job_id, host, page, spool in published:
        if job_id in pending:
            continue
        mine = unchecked.setdefault(str(host), {"pages": [], "overflow": 0})
        held_back = False
        if rng.random() < share:
            counts["drawn"] = counts.get("drawn", 0) + 1
            out = {}
            for entry in pending.values():
                out[entry["target"]] = out.get(entry["target"], 0) + 1
            candidates = native_spot_peers(config, state, slots, host, active)
            if not gate and native_spot_gate_applies(config):
                # A page already published (a drain's, or one passed over before it was drawn)
                # can't be kept out by a cross-build pair, so it takes none: the gate is the only
                # way a cross-build pair is made.
                candidates = [(peer, image) for peer, image in candidates if not native_spot_cross(config, image)]
            peers = [(out.get(peer, 0), peer, image) for peer, image in candidates if out.get(peer, 0) < per_peer]
            if not peers:
                reason = "no_peer" if not candidates else "peer_busy"
                counts[reason] = counts.get(reason, 0) + 1
            else:
                _, peer, image = min(peers)
                pending[job_id] = {"source": host, "target": peer, "image": image, "page": page,
                                   "spool": spool, "at": int(now), "stage": "queued"}
                if gate and native_spot_cross(config, image):
                    pending[job_id]["gated"] = True
                    spot.setdefault("gated", {})[job_id] = {"page": page, "source": host, "at": int(now),
                                                            "phase": "first", "tried": [peer],
                                                            "spool": spool}
                    held_back = True
        if not held_back:
            mine["pages"].append([job_id, page, int(now)])
            if len(mine["pages"]) > NATIVE_SPOT_UNCHECKED:
                mine["overflow"] += len(mine["pages"]) - NATIVE_SPOT_UNCHECKED
                del mine["pages"][:len(mine["pages"]) - NATIVE_SPOT_UNCHECKED]


def _spot_item(job_id, entry, spool):
    item = f"{job_id}={entry['source']}:{entry['target']}:{entry['image'].removeprefix('sha256:')}"
    if not spool:
        return item
    item += f":{entry['spool']}"
    # A third reading's check also compares it with the first replay (the resolution rule).
    return item + (f":{entry['first']}" if entry.get("third") and entry.get("first") else "")


def native_replay_room(config, snapshot, others, targets, from_trust):
    """Each host's room left for spot replays under the shared per-host limit (#1780): its limit
    as a plan host's (units_per_cpu times its CPUs, at most pages_per_host) less every other
    native unit on it (`others`, which holds this plan's earlier replays too) and this plan's own
    units on it (`targets`, the units submitted this tick included). None (no limit, as before)
    for a listed plan whose inventory has no per-host count; with "trusted", no room then."""
    if others is None:
        return {} if from_trust else None
    cpus = snapshot.get("host_cpus") or {}
    per_cpu = config.get("units_per_cpu", 1)
    own = {}
    for host in targets.values():
        own[host] = own.get(host, 0) + 1
    return {int(host): max(0, min(n * per_cpu, config["pages_per_host"]) - others.get(int(host), 0)
                           - own.get(int(host), 0)) for host, n in cpus.items()}


def native_queued_replays(config, state, now, active=None, target_room=None, passed_over=frozenset()):
    """The queued spot replays this tick's replay step could make (#2081): unexpired, to an active
    host (`active`; None: not known), within its peer's shared room (`target_room`, as the step
    takes it; None: no limit), at most the step's 100 and what max_per_tick leaves after the
    comparisons, which the step takes first (#1940). The refill leaves them room under the
    global cap, so ordinary work can't fill it ahead of them tick after tick. None for the jobs
    `passed_over`, which the step leaves queued."""
    if NATIVE_SPOT_KEY not in config:
        return 0
    per_tick = (config.get(NATIVE_SPOT_KEY) or {}).get("max_per_tick", NATIVE_SPOT_PER_TICK)
    room = None if target_room is None else dict(target_room)
    queued = submitted = 0
    for job_id, entry in _spot(state).get("pending", {}).items():
        target = entry.get("target")
        submitted += entry.get("stage") == "submitted"
        if (job_id in passed_over or entry.get("stage") != "queued" or now - entry.get("at", now) > NATIVE_SPOT_MAX_AGE
                or (active is not None and target not in active)):
            continue
        if room is not None:
            if room.get(target, 0) <= 0:
                continue
            room[target] -= 1
        queued += 1
    return max(0, min(100, queued, per_tick - min(100, submitted)))


def native_spot_step(config, state, transport, now, submit_room=100, active=None, target_room=None,
                     clock=time.monotonic, passed_over=frozenset()):
    """Run the bridge's native-spot step for the queued replays and the submitted ones, and act on
    what it reports: a match refreshes the host's checks and settles its unchecked pages up to
    that one; a mismatch holds both hosts (here and, already, in trust.json) with the pages each
    published since its last match; a refused, failed or unverified replay is counted and
    dropped. A step that fails marks the checks failing, which caps every host. A step that never
    started because the BOINC host's step lock stayed held for its short wait (#1919) is skipped:
    everything stays as it was for the next tick, and the streak is kept in `lock_busy`.
    Returns what the step did: "ran", "idle" (nothing to make or ask), "skipped" or "failed".

    At most max_per_tick items a tick (#1940), the comparisons first (they finish replays already
    out), then new replays. With budget_secs the items go to the bridge in runs of
    NATIVE_SPOT_RUN, and no run starts once the budget has passed: what is left (`deferred`)
    stays as it was for the next tick, so the step takes at most the budget and one run. A run
    after the first that finds the step lock busy ends the step for the tick the same way.
    `deferred` also counts what max_per_tick kept out of a step that started; a skipped step,
    which leaves everything, counts only in `lock_busy`.

    No replay is made of the jobs `passed_over` (`quarantined_jobs`, #1698): they stay queued until
    their page is put right or they are given up. One already out is still compared."""
    spec = config.get(NATIVE_SPOT_KEY) or {}
    per_tick = spec.get("max_per_tick", NATIVE_SPOT_PER_TICK)
    budget = spec.get("budget_secs")
    spot = _spot(state)
    pending = spot.get("pending", {})
    counts = spot.setdefault("counts", {})
    def expire(job_id):
        counts["expired"] = counts.get("expired", 0) + 1
        spot["last_unverified"] = {"job": job_id, "at": int(now), "detail": "replay not back in time"}
        entry = pending.pop(job_id)
        native_spot_unsettled(spot, job_id, entry, now)

    native_spot_queue_third(config, state, now, active)
    # A queued replay too old is given up; a submitted one only once the bridge has been asked
    # and still reports it pending, so one that came back in a long outage is still compared.
    for job_id, entry in list(pending.items()):
        if entry["stage"] == "queued" and now - entry["at"] > NATIVE_SPOT_MAX_AGE:
            expire(job_id)
    # `submit_room` new replay units at most: none while draining, and none past the global cap.
    # Only for a peer the inventory sees asking for work (`active`; None: not known): a unit
    # assigned to a host that has gone away is never sent (#1919). The others stay queued until
    # their peer is back or they are given up at NATIVE_SPOT_MAX_AGE.
    # A third reading queued before the resolution rule has no first host: it comes from the page's
    # gated record, so its check is also compared with the first replay.
    for job_id, entry in pending.items():
        if entry.get("third") and not entry.get("first"):
            entry["first"] = (spot.get("gated", {}).get(job_id, {}).get("first") or {}).get("target")
    queued = [(j, e) for j, e in pending.items() if e["stage"] == "queued" and j not in passed_over
              and (active is None or e["target"] in active)]
    if target_room is not None:
        # A replay takes a unit of its peer's shared room (#1780): one whose peer has none left
        # stays queued until it has.
        room = dict(target_room)
        fits = []
        for job_id, entry in queued:
            if room.get(entry["target"], 0) > 0:
                room[entry["target"]] -= 1
                fits.append((job_id, entry))
        queued = fits
    # The 100 least recently polled, so every replay is looked at in turn, however many are out.
    submitted = sorted(((j, e) for j, e in pending.items() if e["stage"] == "submitted"),
                       key=lambda item: (item[1].get("polled", 0), item[0]))[:100]
    queued = queued[:max(0, min(100, submit_room))]
    # What max_per_tick keeps out of a step that would have taken it: counted as deferred once
    # the step has started, so the counter shows the cap's backlog as it shows the budget's.
    uncapped = len(submitted) + len(queued)
    submitted = submitted[:per_tick]
    queued = queued[:max(0, per_tick - len(submitted))]
    capped = uncapped - len(submitted) - len(queued)
    if not queued and not submitted:
        # Nothing to make or ask: no run of skips goes on, so none is left to alert on.
        spot.pop("lock_busy", None)
        return "idle"
    # One run for everything, or, under a budget, short runs of comparisons and then of replays.
    items = [(True, item) for item in submitted] + [(False, item) for item in queued]
    size = len(items) if budget is None else NATIVE_SPOT_RUN
    runs = [items[i:i + size] for i in range(0, len(items), size)]
    started = clock()
    for number, run in enumerate(runs):
        run_queued = [item for check, item in run if not check]
        run_submitted = [item for check, item in run if check]
        if number and clock() - started >= budget:
            counts["deferred"] = counts.get("deferred", 0) + sum(len(r) for r in runs[number:])
            break
        try:
            report = transport.native_spot(",".join(_spot_item(j, e, False) for j, e in run_queued),
                                           ",".join(_spot_item(j, e, True) for j, e in run_submitted))
        except StepLockTimeout:
            if number:
                # Another step took the lock between two runs: the rest waits for the next tick.
                counts["deferred"] = counts.get("deferred", 0) + sum(len(r) for r in runs[number:])
                break
            # Nothing ran: no replay was made and none compared. The queued ones keep their place
            # and their age (a queued one is given up after NATIVE_SPOT_MAX_AGE), and the draw
            # stays bounded by max_outstanding_per_peer, so a run of skips piles nothing up.
            busy = spot.get("lock_busy") or {"since": int(now), "ticks": 0}
            spot["lock_busy"] = {"since": busy["since"], "ticks": busy["ticks"] + 1, "last": int(now)}
            counts["lock_busy"] = counts.get("lock_busy", 0) + 1
            return "skipped"
        except (RuntimeError, OSError, ValueError, KeyError) as error:
            # The runs after this one are not started: their items wait for the next tick, as
            # what the cap kept out does.
            waiting = sum(len(r) for r in runs[number + 1:]) + (0 if number else capped)
            if waiting:
                counts["deferred"] = counts.get("deferred", 0) + waiting
            # The step may have started: these go to the back of the line, so one replay that keeps
            # failing the step can't keep the same 100 in front of the rest.
            for _, entry in run_submitted:
                entry["polled"] = int(now)
            spot.pop("lock_busy", None)
            spot["failing"] = {"at": int(now), "reason": str(error)[:500]}
            return "failed"
        spot.pop("lock_busy", None)
        spot.pop("failing", None)
        if capped and not number:
            counts["deferred"] = counts.get("deferred", 0) + capped
        # Asked: these go to the back of the line for the next tick's 100. A skipped step, which
        # started nothing, leaves the order as it was.
        for _, entry in run_submitted:
            entry["polled"] = int(now)
        native_spot_report(config, state, report, now, expire)
    return "ran"


def native_spot_report(config, state, report, now, expire):
    """Act on one native-spot report (native_spot_step); `expire` gives up a replay not back in time."""
    spot = _spot(state)
    pending = spot.get("pending", {})
    counts = spot.setdefault("counts", {})
    for outcome in report.get("submitted", []):
        entry = pending.get(outcome["job"])
        if entry is None:
            continue
        if outcome["status"] == "submitted":
            entry["stage"] = "submitted"
        else:
            counts["refused"] = counts.get("refused", 0) + 1
            spot["last_refused"] = {"job": outcome["job"], "at": int(now), "detail": outcome["detail"][:500]}
            native_spot_unsettled(spot, outcome["job"], pending.pop(outcome["job"]), now)
    for outcome in report.get("checked", []):
        job_id, status = outcome["job"], outcome["status"]
        entry = pending.get(job_id)
        if entry is None:
            continue
        if status == "pending":
            if now - entry["at"] > NATIVE_SPOT_MAX_AGE:
                expire(job_id)
            continue
        del pending[job_id]
        counts[status] = counts.get(status, 0) + 1
        source, target = str(entry["source"]), str(entry["target"])
        native_spot_pair(config, state, job_id, entry, outcome, now)
        unchecked = spot.setdefault("unchecked", {})
        gated = spot.get("gated", {}).get(job_id)
        if gated and entry.get("third"):
            native_spot_third_result(config, spot, job_id, gated, entry, outcome, now)
        elif gated:
            native_spot_first_result(spot, job_id, gated, entry, outcome, now)
        if status == "match":
            spot.setdefault("last_match", {})[source] = int(now)
            mine = unchecked.get(source, {"pages": [], "overflow": 0})
            done = next((i for i, row in enumerate(mine["pages"]) if row[0] == job_id), None)
            if done is not None:
                mine["pages"] = mine["pages"][done + 1:]
                mine["overflow"] = 0
            elif gated and not entry.get("third"):
                # A page kept out of collection isn't in the list: the match vouches for the
                # pages published before it was drawn.
                mine["pages"] = [row for row in mine["pages"] if row[2] > gated["at"]]
                mine["overflow"] = 0
        elif status == "mismatch":
            record = {"job": job_id, "page": entry["page"], "at": int(now), "source": entry["source"],
                      "target": entry["target"], "detail": outcome["detail"][:1000],
                      # A copy: later matches settle the live lists, never this evidence.
                      "unchecked": {host: copy.deepcopy(unchecked.get(host, {"pages": [], "overflow": 0}))
                                    for host in (source, target)}}
            mismatches = spot.setdefault("mismatches", [])
            mismatches.append(record)
            del mismatches[:-NATIVE_SPOT_MISMATCHES]
            holds = spot.setdefault("holds", {})
            for host, peer in ((source, entry["target"]), (target, entry["source"])):
                holds.setdefault(host, {"at": int(now), "job": job_id, "peer": peer})
        else:
            spot["last_unverified"] = {"job": job_id, "at": int(now), "status": status,
                                       "detail": outcome["detail"][:500]}


def native_spot_unsettled(spot, job_id, entry, now):
    """A replay of a kept-out page that came to nothing (given up, refused, failed, unverified):
    a first reading releases the page, as no verdict always did, and a third reading tries
    another host, up to NATIVE_SPOT_THIRD_ATTEMPTS, then leaves the page withheld."""
    gated = spot.get("gated", {}).get(job_id)
    if not gated:
        return
    if entry.get("third"):
        gated["phase"] = "third_wait" if len(gated["tried"]) < NATIVE_SPOT_THIRD_ATTEMPTS else "unresolved"
    else:
        native_spot_release(spot, job_id, gated, "no verdict", now)


def native_spot_release(spot, job_id, gated, why, now):
    """A kept-out page is let through: the next collect publishes it."""
    del spot["gated"][job_id]
    counts = spot.setdefault("counts", {})
    counts["released"] = counts.get("released", 0) + 1
    if why == "no verdict":
        # Published without a check, as any page the draw passes over: it is unchecked.
        mine = spot.setdefault("unchecked", {}).setdefault(str(gated["source"]), {"pages": [], "overflow": 0})
        mine["pages"].append([job_id, gated["page"], int(now)])
    spot["last_released"] = {"job": job_id, "page": gated["page"], "at": int(now), "why": why}


def native_spot_first_result(spot, job_id, gated, entry, outcome, now):
    """What the pair with the first peer does to a kept-out page: a match lets it through,
    `outside` keeps it out for a third reading, and no verdict (refused, failed, unverified)
    lets it through as it always did. A mismatch (an invalid replay result) holds both hosts as
    before, and the page stays out."""
    status = outcome["status"]
    if status == "match":
        native_spot_release(spot, job_id, gated, "match", now)
    elif status == "outside":
        pair = outcome.get("pair") or {}
        gated["phase"] = "third_wait"
        gated["first"] = {"target": entry["target"], "at": int(now), "image": entry["image"],
                          "cer": pair.get("cer"), "word_f1": pair.get("word_f1")}
    elif status == "mismatch":
        gated["phase"] = "held"
    else:
        native_spot_release(spot, job_id, gated, "no verdict", now)


def native_spot_third_result(config, spot, job_id, gated, entry, outcome, now):
    """The third reading of a kept-out page, on a second host, settles it by which of the two
    earlier readings it agrees with (the cross-build limits, 16 Nov 2026 resolution rule):

    - the original only: the original is imported (the page is let through);
    - the first replay only: its reading is the right one, but the collect path imports only a
      job's own result, so the page keeps its current text and `native_spot_first_reading_wins`
      raises (phase `first_wins`);
    - both or neither: the page keeps its current text (phase `rejected`).

    Every resolution is logged (`native_spot_resolution`) and counted in the who-was-wrong tally.
    A reading that can't be measured against both tries another host."""
    status = outcome["status"]
    first = outcome.get("first")
    if status not in ("match", "outside") or first is None:
        gated["phase"] = "third_wait" if len(gated["tried"]) < NATIVE_SPOT_THIRD_ATTEMPTS else "unresolved"
        return
    with_original, with_first = status == "match", bool(first.get("agrees"))
    third = {"target": entry["target"], "at": int(now)}
    gated["third"] = third
    if with_original and not with_first:
        resolved = "original"
        native_spot_release(spot, job_id, gated, "third reading agreed with the original", now)
    elif with_first and not with_original:
        resolved = "first"
        gated["phase"] = "first_wins"
    else:
        resolved = "both" if with_original else "neither"
        gated["phase"] = "rejected"
    native_spot_resolution(config, spot, job_id, gated, entry, outcome, resolved, now)


def native_spot_resolution(config, spot, job_id, gated, entry, outcome, resolved, now):
    """Log a settled page: its three readings' builds and hosts, the pairwise CER and word F1,
    and the outcome, to stderr and the resolution store, and count which reading was wrong."""
    first_info = gated.get("first") or {}
    pair, first = outcome.get("pair") or {}, outcome.get("first") or {}
    source = {"host": gated["source"], "build": pair.get("source_image") or config["image"]}
    peer = {"host": first_info.get("target", first.get("host")),
            "build": first_info.get("image") or first.get("image")}
    third = {"host": entry["target"], "build": pair.get("target_image") or entry["image"]}
    wrong = {"original": [peer], "first": [source]}.get(resolved, [])
    record = {"event": "native_spot_resolution", "schema_version": 1, "at": int(now), "plan": config["plan"],
              "job": job_id, "page": gated["page"], "outcome": resolved,
              "imported": "original" if resolved == "original" else None,
              "readings": {"original": source, "first": peer, "third": third},
              "pairs": {"original_first": {"cer": first_info.get("cer"), "word_f1": first_info.get("word_f1")},
                        "original_third": {"cer": pair.get("cer"), "word_f1": pair.get("word_f1")},
                        "first_third": {"cer": first.get("cer"), "word_f1": first.get("word_f1")}},
              "wrong": wrong}
    try:
        print(json.dumps(record, sort_keys=True), file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass
    queue = spot.setdefault("resolution_log", [])
    queue.append(record)
    del queue[:-NATIVE_SPOT_PAIR_QUEUE]
    spot.setdefault("counts", {})["resolved_" + resolved] = spot["counts"].get("resolved_" + resolved, 0) + 1
    tally = spot.setdefault("wrong_tally", {"by_host": {}, "by_build": {}, "unsettled": 0})
    for reading in wrong:
        host, build = str(reading["host"]), str(reading["build"])
        tally["by_host"][host] = tally["by_host"].get(host, 0) + 1
        tally["by_build"][build] = tally["by_build"].get(build, 0) + 1
    if not wrong:
        tally["unsettled"] += 1
    recent = spot.setdefault("resolutions", [])
    recent.append({k: record[k] for k in ("job", "page", "at", "outcome", "wrong")})
    del recent[:-NATIVE_SPOT_RESOLUTIONS]


def native_spot_queue_third(config, state, now, active=None):
    """Queue the third reading of each kept-out page waiting for one, on the first of the plan's
    `third_peers` that is active, not held, not the original's host, not already tried for the
    page and with room. Without one the page waits: nothing lets it through."""
    spot = _spot(state)
    pending = spot.setdefault("pending", {})
    spec = config.get(NATIVE_SPOT_KEY) or {}
    per_peer = spec.get("max_outstanding_per_peer", NATIVE_SPOT_PER_PEER)
    held = spot.get("holds", {})
    for job_id, gated in sorted(spot.get("gated", {}).items()):
        if gated["phase"] != "third_wait" or job_id in pending:
            continue
        out = {}
        for entry in pending.values():
            out[entry["target"]] = out.get(entry["target"], 0) + 1
        for peer in spec.get("third_peers", []):
            host = peer["host"]
            if (not native_spot_cross(config, peer["image"])
                    or host == gated["source"] or host in gated["tried"] or str(host) in held
                    or (active is not None and host not in active) or out.get(host, 0) >= per_peer):
                continue
            pending[job_id] = {"source": gated["source"], "target": host, "image": peer["image"],
                               "page": gated["page"], "spool": gated.get("spool"), "at": int(now),
                               "stage": "queued", "third": True, "gated": True,
                               "first": (gated.get("first") or {}).get("target")}
            gated["tried"].append(host)
            break


def native_spot_pair(config, state, job_id, entry, outcome, now):
    """Log one compared pair, passes included: a `native_spot_pair` line on stderr (the journal)
    and, when the controller has one, a line in its pair store. A first reading's pair goes in
    its source host's rolling window of NATIVE_SPOT_WINDOW pairs, which can trip the host's feed
    hold (16 Nov 2026 ruling)."""
    status = outcome["status"]
    if status not in NATIVE_SPOT_PAIR_STATUSES:
        return
    pair = outcome.get("pair") or {}
    gate_pass = pair.get("peer_gate_pass")
    record = {"event": "native_spot_pair", "schema_version": 1, "at": int(now), "plan": config["plan"],
              "job": job_id, "page": entry["page"], "source_host": entry["source"],
              "peer_host": entry["target"], "source_build": pair.get("source_image"),
              "peer_build": pair.get("target_image") or entry["image"], "status": status,
              "third_reading": bool(entry.get("third")), "cer": pair.get("cer"),
              "word_f1": pair.get("word_f1"), "length_ratio": pair.get("length_ratio"),
              "peer_damage_rate": pair.get("peer_damage_rate"),
              "peer_confidence": pair.get("peer_confidence"), "peer_gate": pair.get("peer_gate"),
              "peer_gate_pass": gate_pass, "detail": outcome["detail"][:300]}
    try:
        print(json.dumps(record, sort_keys=True), file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass
    # Kept in the state until the store has it (native_spot_flush_pairs): a failed append is tried
    # again, and the store's writer skips a pair it already holds.
    queue = _spot(state).setdefault("pair_log", [])
    queue.append(record)
    del queue[:-NATIVE_SPOT_PAIR_QUEUE]
    counts = _spot(state).setdefault("counts", {})
    counts["pairs"] = counts.get("pairs", 0) + 1
    if entry.get("third") or not native_spot_cross(config, entry["image"]):
        return
    window = _spot(state).setdefault("window", {}).setdefault(str(entry["source"]), [])
    row = {k: record[k] for k in ("job", "page", "at", "peer_host", "status", "cer", "word_f1",
                                  "peer_gate", "peer_gate_pass")}
    word_f1 = record["word_f1"]
    if word_f1 is not None and word_f1 < NATIVE_SPOT_TRIP_MIN_F1:
        # Not a trip yet: the readings are scored against LoC's text (native_spot_score_low). A
        # pair that brought no texts, or that has no room in the queue, has none to score.
        texts = outcome.get("texts")
        queue = _spot(state).get("loc_queue", {})
        if texts and len(queue) < NATIVE_SPOT_LOC_QUEUE:
            row["loc"] = "pending"
            queue = _spot(state).setdefault("loc_queue", queue)
            queue[job_id] = {"page": entry["page"], "source": entry["source"], "peer": entry["target"],
                             "at": int(now), "original": texts["original"], "replay": texts["replay"]}
        else:
            row["loc"] = "unavailable"
    window.append(row)
    del window[:-NATIVE_SPOT_WINDOW]
    native_spot_trip(state, str(entry["source"]), now)


def native_spot_flush_pairs(state, pair_log, now, queue_key="pair_log"):
    """Write the queued pair records to the store, oldest first. A record the store has is dropped
    from the queue; one it can't take stays for the next tick, and `pair_log_failing` raises an
    alert until the store takes them. With no store configured nothing is kept. The resolution
    store takes the same way (`queue_key` resolution_log, failing `resolution_log_failing`)."""
    spot = _spot(state)
    failing = queue_key + "_failing"
    queue = spot.get(queue_key)
    if not queue:
        spot.pop(failing, None)
        return
    if pair_log is None:
        spot.pop(queue_key, None)
        return
    done = 0
    for record in queue:
        try:
            pair_log(record)
        except (OSError, ValueError) as error:
            spot[failing] = {"at": int(now), "queued": len(queue) - done,
                             "reason": f"{type(error).__name__}: {error}"[:300]}
            break
        done += 1
    else:
        spot.pop(failing, None)
    del queue[:done]
    if not queue:
        spot.pop(queue_key)


def native_spot_trip(state, host, now):
    """Hold `host`'s native feed (a spot hold: no room, an alert, released by hand) when, over
    its last NATIVE_SPOT_WINDOW first-reading pairs:

    - more than NATIVE_SPOT_TRIP_OUTSIDE_SHARE are `outside` (with NATIVE_SPOT_TRIP_MIN_PAIRS);
    - a pair under NATIVE_SPOT_TRIP_MIN_F1 on a page whose peer passes the completeness gate was
      scored against LoC's text and the host's reading was NATIVE_SPOT_LOC_GAP or more below the
      peer's (`loc` host_worse);
    - two such pairs had no LoC text to score against (`loc` unavailable): the first only alerts
      (native_spot_alerts).

    A pair whose scoring is still `pending` counts for none of the last two. The alert carries the
    pair details."""
    spot = _spot(state)
    window = spot.get("window", {}).get(host, [])
    reasons = []
    outside_pairs = [pair for pair in window if pair["status"] == "outside"]
    if (len(window) >= NATIVE_SPOT_TRIP_MIN_PAIRS
            and len(outside_pairs) / len(window) > NATIVE_SPOT_TRIP_OUTSIDE_SHARE):
        reasons.append(f"{len(outside_pairs)} of the last {len(window)} pairs are outside "
                       f"(more than {NATIVE_SPOT_TRIP_OUTSIDE_SHARE:.0%})")
    worse = [pair for pair in window if pair.get("loc") == "host_worse" and pair.get("peer_gate_pass")]
    if worse:
        reasons.append(f"{len(worse)} pair(s) with word F1 under {NATIVE_SPOT_TRIP_MIN_F1} where the host's "
                       f"reading is {NATIVE_SPOT_LOC_GAP} or more below the peer's against LoC's text")
    unscored = [pair for pair in window if pair.get("loc") == "unavailable" and pair.get("peer_gate_pass")]
    if len(unscored) >= 2:
        reasons.append(f"{len(unscored)} pairs under word F1 {NATIVE_SPOT_TRIP_MIN_F1} in the last "
                       f"{len(window)} with no LoC text to score them against")
    if not reasons or host in spot.get("holds", {}):
        return
    holds = spot.setdefault("holds", {})
    last = window[-1]
    shown = worse or unscored or outside_pairs
    holds[host] = {"at": int(now), "job": last["job"], "peer": last["peer_host"], "kind": "cross_build_trip",
                   "reasons": reasons, "pairs": shown[-10:], "window_pairs": len(window),
                   "window_outside": len(outside_pairs)}
    trips = spot.setdefault("trips", [])
    trips.append({"host": int(host), **holds[host]})
    del trips[:-NATIVE_SPOT_TRIPS]


def loc_page_text(page):
    """LoC's text of `page` for the controller's low-F1 scoring: boinc/scripts/native_spot_loc.py,
    which reads the bulk OCR archives on the controller's own host and never the BOINC
    server's. It runs as a child with a wall-clock limit, so a stalled read can't hold the tick.
    None when it has none."""
    script = Path(__file__).with_name("native_spot_loc.py")
    done = subprocess.run([sys.executable, "-I", str(script), "--page", page,
                           "--timeout-secs", str(NATIVE_SPOT_LOC_TIMEOUT_SECS)],
                          capture_output=True, text=True, timeout=NATIVE_SPOT_LOC_TIMEOUT_SECS + 30, check=False)
    if done.returncode == 1 and not done.stdout:
        return None
    require(done.returncode == 0, "native_spot_loc.py failed")
    return done.stdout


def word_f1(a, b):
    """The word-bag Dice of two texts, as `usnm_ocr_quality::align::dice` has it after gold.py's
    normalisation: NFC, line-end hyphens joined, lower case, words split on anything that is not
    a letter or digit; 1.0 for two empty texts."""
    def bag(text):
        text = re.sub(r"-[ \t]*\r?\n[ \t]*", "", unicodedata.normalize("NFC", text))
        return collections.Counter(w for w in re.split(r"[\W_]+", text.lower()) if w)
    wa, wb = bag(a), bag(b)
    total = sum(wa.values()) + sum(wb.values())
    return 1.0 if total == 0 else 2.0 * sum((wa & wb).values()) / total


def native_spot_score_low(config, state, loc_text, now, limit=NATIVE_SPOT_LOC_PER_TICK):
    """Score the queued pairs under NATIVE_SPOT_TRIP_MIN_F1 against LoC's text for their page
    (`loc_text(page)`: the text, or None when LoC's text isn't to be had; it may be slow, so at
    most `limit` pages a tick), then judge the host: its reading NATIVE_SPOT_LOC_GAP or more below
    the peer's is `host_worse` (a trip); otherwise both are far from LoC, a hard page: logged,
    no trip (`similar`); no text is `unavailable` (the fallback of native_spot_trip). Each
    verdict is a `native_spot_low_f1` line and a record in the state."""
    spot = _spot(state)
    queue = spot.get("loc_queue", {})
    for job_id in sorted(queue, key=lambda j: queue[j].get("at", 0))[:max(0, limit)]:
        item = queue.pop(job_id)
        text = None
        if loc_text is not None:
            try:
                text = loc_text(item["page"])
            except Exception:
                # Whatever goes wrong at the provider (a timeout, a bad archive or ALTO) is no text.
                text = None
        scores = None
        if text is not None and text.strip():
            scores = {"host": word_f1(item["original"], text), "peer": word_f1(item["replay"], text)}
            verdict = "host_worse" if scores["peer"] - scores["host"] >= NATIVE_SPOT_LOC_GAP - 1e-9 else "similar"
        else:
            verdict = "unavailable"
        host = str(item["source"])
        row = next((r for r in spot.get("window", {}).get(host, []) if r["job"] == job_id), None)
        record = {"event": "native_spot_low_f1", "schema_version": 1, "at": int(now), "plan": config["plan"],
                  "job": job_id, "page": item["page"], "host": item["source"], "peer_host": item["peer"],
                  "verdict": verdict, "loc_f1": scores,
                  "pair_word_f1": row.get("word_f1") if row else None}
        try:
            print(json.dumps(record, sort_keys=True), file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass
        log = spot.setdefault("low_f1", [])
        log.append(record)
        del log[:-NATIVE_SPOT_LOW_F1_LOG]
        counts = spot.setdefault("counts", {})
        counts["low_f1_" + verdict] = counts.get("low_f1_" + verdict, 0) + 1
        if row is not None:
            row["loc"] = verdict
            row["loc_f1"] = scores
            native_spot_trip(state, host, now)
    if not queue:
        spot.pop("loc_queue", None)


def _spot_targets(state, owned):
    """Each job's native host: native_targets, and a manual retry's child's from its journal
    (#1919), which only the automatic submit's list lacks."""
    targets = dict(state.get("native_targets", {}))
    for record in owned.values():
        native = (record.get("retry") or {}).get("native")
        if isinstance(native, dict) and type(native.get("target_host")) is int:
            targets.setdefault(record["job"]["id"], native["target_host"])
    return targets


def native_spot_draw(config, state, persist, now, owned, server, slots, rng=None, active=None, gate=False):
    """After a native plan's collection, before its submit: draw from its published pages not
    yet drawn from (by the journals and its host assignments, so a page a stopped tick published
    is still drawn, and only once). Local work only: the replays are made and compared by
    native_spot_step after submit (#1919). `server` is the inventory's jobs, with each one's
    assimilator spool.
    With `gate` (before collection, 16 Nov 2026 ruling) it draws from the results that came back
    and aren't published yet, so a page drawn for a cross-build peer can be kept out of the
    collect until its pair settles it: see `native_spot_sample`."""
    targets = _spot_targets(state, owned)
    spot = _spot(state)
    # A job leaves native_targets once settled, so the marker list stays as short as it is.
    seen = {job_id: at for job_id, at in spot.get("seen", {}).items() if job_id in targets}
    published = []
    for page, record in sorted(owned.items()):
        job_id = record["job"]["id"]
        if job_id not in targets or job_id in seen:
            continue
        if gate:
            if record["stage"] in ("published", "failed") or kept_by_policy(record):
                continue
            if not (server.get(job_id) or {}).get("spool"):
                continue  # not back yet: drawn once it is
        elif record["stage"] != "published":
            continue
        seen[job_id] = int(now)
        spool = server.get(job_id, {}).get("spool")
        if spool:
            published.append((job_id, targets[job_id], page, spool))
        else:
            counts = spot.setdefault("counts", {})
            counts["no_spool"] = counts.get("no_spool", 0) + 1
    spot["seen"] = seen
    native_spot_sample(config, state, slots, published, now, rng, active, gate)
    persist()


def native_spot_kept_out(config, state):
    """The jobs a cross-build spot pair keeps out of collection (16 Nov 2026 ruling). Whether or
    not the plan still has native_spot_check: removing the setting must not release them."""
    if config.get("app") != NATIVE_APP_NAME:
        return set()
    return set(state.get("native_spot", {}).get("gated", {}))


def native_spot_gate_applies(config):
    """Whether the plan has a peer on a cross-build tier, so a result is drawn before it is
    collected: otherwise nothing a pair finds can keep a page out, and the draw stays after
    collection."""
    spec = config.get(NATIVE_SPOT_KEY) or {}
    return any(native_spot_cross(config, peer["image"]) for peer in spec.get("peers", []))


def release_native_spot_hold(state, host, note, now):
    """An operator's release of a host's spot-check hold, after looking (#1863). Its trust.json
    hold is released separately, on the BOINC host (usnm-boinc host-trust release-hold). The
    release is kept on record, and the host starts again at canary size."""
    require(isinstance(note, str) and note.strip() and len(note) <= 500 and "\n" not in note,
            "a release needs a one-line note of what was looked at")
    spot = _spot(state)
    hold = spot.get("holds", {}).pop(str(host), None)
    require(hold is not None, f"host {host} has no native spot hold in this plan")
    spot.setdefault("releases", []).append({"host": host, "hold": hold, "note": note, "at": int(now)})
    del spot["releases"][:-NATIVE_SPOT_MISMATCHES]
    spot.get("last_match", {}).pop(str(host), None)
    spot.get("unchecked", {}).pop(str(host), None)
    # A tripped host starts a new window, or the pairs that tripped it would trip it again.
    spot.get("window", {}).pop(str(host), None)


# The phases a third reading leaves a kept-out page in for good: nothing in a tick moves it on.
NATIVE_SPOT_SETTLED_PHASES = ("first_wins", "rejected", "unresolved")
NATIVE_SPOT_PAGE_RELEASES = 100


def release_native_spot_pages(state, jobs, note, now):
    """An operator lets kept-out pages through after a review of their readings (#1863): the
    original result of each job is collected by the next collect, as an undrawn page's is. Only
    a page the third reading has settled (`first_wins`, `rejected`, `unresolved`) can be let
    through, since a page still waiting for a replay is settled by it. All of `jobs` or none.
    The release is kept on record with the page's gate, and changes no limit, tally or window."""
    require(isinstance(note, str) and note.strip() and len(note) <= 500 and "\n" not in note,
            "a release needs a one-line note of what was looked at")
    spot = _spot(state)
    require(jobs and len(set(jobs)) == len(jobs), "name each kept-out job once")
    for job_id in jobs:
        gated = spot.get("gated", {}).get(job_id)
        require(gated is not None, f"job {job_id} is not a kept-out page of this plan")
        require(gated["phase"] in NATIVE_SPOT_SETTLED_PHASES,
                f"job {job_id} is waiting for a reading (phase {gated['phase']}), which settles it")
    counts = spot.setdefault("counts", {})
    for job_id in jobs:
        gated = spot["gated"][job_id]
        spot.setdefault("page_releases", []).append({"job": job_id, "gate": dict(gated), "note": note,
                                                     "at": int(now)})
        native_spot_release(spot, job_id, gated, f"operator release from {gated['phase']}", now)
        counts["released_by_operator"] = counts.get("released_by_operator", 0) + 1
    del spot["page_releases"][:-NATIVE_SPOT_PAGE_RELEASES]


def native_spot_alerts(config, state):
    if NATIVE_SPOT_KEY not in config:
        return []
    spot = state.get("native_spot", {})
    alerts = []
    for host, hold in sorted(spot.get("holds", {}).items()):
        if hold.get("kind") == "cross_build_trip":
            alerts.append({"code": "native_spot_cross_build_trip", "app": NATIVE_APP_NAME, "host": int(host),
                           **hold,
                           "message": "the host's cross-build spot pairs tripped its feed hold (" +
                                      "; ".join(hold["reasons"]) + "); it gets no work. Look at the pairs, then "
                                      "release with --release-native-spot-hold here (no trust.json hold was "
                                      "written)"})
            continue
        alerts.append({"code": "native_spot_mismatch", "app": NATIVE_APP_NAME, "host": int(host), **hold,
                       "message": "a native spot check found different bytes; the host gets no work. Look at "
                                  "the mismatch record, then release with host-trust release-hold on the BOINC "
                                  "host and --release-native-spot-hold here"})
    if spot.get("resolution_log_failing"):
        alerts.append({"code": "native_spot_resolution_log_failing", "app": NATIVE_APP_NAME,
                       **spot["resolution_log_failing"],
                       "message": "the resolution store (native-spot-resolutions.jsonl in the state directory) can't "
                                  "take resolution records; they are kept in the state and tried again each tick"})
    for host, rows in sorted(spot.get("window", {}).items()):
        # The first pair under word F1 0.50 with no LoC text to score it only alerts; a second in
        # the window trips the host (native_spot_trip), and its alert says so.
        unscored = [row for row in rows if row.get("loc") == "unavailable"]
        if unscored and host not in spot.get("holds", {}):
            alerts.append({"code": "native_spot_low_f1_unscored", "app": NATIVE_APP_NAME, "host": int(host),
                           "pairs": unscored[-10:],
                           "message": "a cross-build pair has word F1 under 0.50 and no LoC text to score it "
                                      "against; nobody is held. A second one in the host's window of "
                                      f"{NATIVE_SPOT_WINDOW} pairs holds its feed"})
    if spot.get("pair_log_failing"):
        alerts.append({"code": "native_spot_pair_log_failing", "app": NATIVE_APP_NAME, **spot["pair_log_failing"],
                       "message": "the pair store (native-spot-pairs.jsonl in the state directory) can't take "
                                  "pair records; they are kept in the state and tried again each tick"})
    withheld = sorted(job for job, gated in spot.get("gated", {}).items()
                      if gated["phase"] in ("rejected", "unresolved", "held"))
    waiting = sorted(job for job, gated in spot.get("gated", {}).items()
                     if gated["phase"] == "third_wait" and job not in spot.get("pending", {}))
    if withheld:
        alerts.append({"code": "native_spot_page_withheld", "app": NATIVE_APP_NAME, "pages": len(withheld),
                       "jobs": withheld[:5],
                       "message": "pages whose cross-build pair was outside the limits and whose third reading "
                                  "did not settle them: neither reading is imported, and each keeps its current "
                                  "text"})
    first_wins = sorted(job for job, gated in spot.get("gated", {}).items() if gated["phase"] == "first_wins")
    if first_wins:
        alerts.append({"code": "native_spot_first_reading_wins", "app": NATIVE_APP_NAME, "pages": len(first_wins),
                       "jobs": first_wins[:5],
                       "message": "pages whose third reading agreed with the first replay only: its reading is the "
                                  "right one, but the collect path imports only a job's own result, so each page "
                                  "keeps its current text until the first replay's reading is imported by hand"})
    if waiting:
        alerts.append({"code": "native_spot_third_reading_waiting", "app": NATIVE_APP_NAME, "pages": len(waiting),
                       "jobs": waiting[:5],
                       "message": "pages whose cross-build pair was outside the limits are waiting for a third "
                                  "reading and none can be queued: list an active Linux host in the plan's "
                                  "native_spot_check.third_peers"})
    if spot.get("failing"):
        alerts.append({"code": "native_spot_failing", "app": NATIVE_APP_NAME, **spot["failing"],
                       "message": "the native-spot step failed; every native host is held to canary size"})
    busy = spot.get("lock_busy")
    if busy and busy["last"] - busy["since"] >= NATIVE_SPOT_LOCK_BUSY_ALERT_SECS:
        alerts.append({"code": "native_spot_lock_busy", "app": NATIVE_APP_NAME, **busy,
                       "message": "the native-spot step keeps finding the BOINC host's step lock held and is "
                                  "skipped; submit goes on, and hosts fall back to canary size once their last "
                                  "match is older than fresh_hours"})
    return alerts


def native_spot_summary(config, state, slots, now, active=None, step=None):
    """The tick line's native.spot_check. `step` is what this tick's native-spot step did: ran,
    idle (nothing to send or ask), skipped (the step lock stayed held) or failed."""
    if NATIVE_SPOT_KEY not in config:
        return None
    spot = state.get("native_spot", {})
    pending = spot.get("pending", {})
    return {"running": {str(host): native_spot_running(config, state, slots, host, now, active)
                        for host in config["native_hosts"]},
            "pending": len(pending),
            "queued": sum(entry["stage"] == "queued" for entry in pending.values()),
            "held": sorted(int(h) for h in spot.get("holds", {})),
            "gated": dict(sorted(collections.Counter(g["phase"] for g in spot.get("gated", {}).values()).items())),
            "window": {host: {"pairs": len(rows), "outside": sum(r["status"] == "outside" for r in rows)}
                       for host, rows in sorted(spot.get("window", {}).items())},
            "loc_queue": len(spot.get("loc_queue", {})), "wrong_tally": spot.get("wrong_tally"),
            "counts": spot.get("counts", {}), "failing": spot.get("failing"),
            "lock_busy": spot.get("lock_busy"), "step": step}


# Container spot checks (#1934, docs/boinc/server/batch-scheduler.md): container usnm_ocr work is
# quorum 1, so nothing compares a result with a second reading. With `spot_check`, a share of the
# pages a tick publishes (2% by default) is read again on another host with a gold report for the
# same worker image, and the two texts are compared on the BOINC host (usnm-boinc host-trust
# container-spot) against limits that depend on the pair's platforms. A result outside them holds
# both hosts' trust for the image in trust.json, which the collect gate then applies. Off unless
# the plan has spot_check. Never in the way of submit: the draw is local work, the step runs
# after submit with a short lock wait, and each run is bounded by a time budget.
CONTAINER_SPOT_KEY = "spot_check"
CONTAINER_SPOT_FIELDS = {"share", "max_per_tick", "max_outstanding", "budget_secs", "lock_wait_secs"}
CONTAINER_SPOT_SHARE = 0.02
# Items (replays made plus replays compared) one tick's step takes, and replays out at once.
CONTAINER_SPOT_PER_TICK = 20
CONTAINER_SPOT_OUTSTANDING = 100
# Seconds after which the step starts no further item (#1940: the native check took 7 to 10
# minutes a tick). A tick spends at most this, the lock wait, and the one item it is in.
CONTAINER_SPOT_BUDGET_SECS = 60
CONTAINER_SPOT_MAX_BUDGET_SECS = 600
CONTAINER_SPOT_LOCK_WAIT_SECS = 10
CONTAINER_SPOT_MAX_LOCK_WAIT_SECS = 60
CONTAINER_SPOT_HEADROOM_MINS = 5
CONTAINER_SPOT_LOCK_BUSY_ALERT_SECS = 6 * 3600
# A replay not made within this is given up. One made and not back within it raises an alert.
CONTAINER_SPOT_MAX_AGE = 96 * 3600
CONTAINER_SPOT_MISMATCHES = 100


def _validate_container_spot(config):
    if CONTAINER_SPOT_KEY not in config:
        return
    spec = config[CONTAINER_SPOT_KEY]
    require(config.get("app", OCR_APP_NAME) == OCR_APP_NAME,
            f"{CONTAINER_SPOT_KEY} is for {OCR_APP_NAME} plans; a {NATIVE_APP_NAME} plan has native_spot_check")
    require(isinstance(spec, dict) and set(spec) <= CONTAINER_SPOT_FIELDS,
            f"{CONTAINER_SPOT_KEY} takes {', '.join(sorted(CONTAINER_SPOT_FIELDS))}")
    units = config.get("pages_per_unit")
    require(not isinstance(units, dict) or max(units.values(), default=1) == 1,
            f"{CONTAINER_SPOT_KEY} replays single-page units; a plan with pages_per_unit above 1 can't have it")
    share = spec.get("share", CONTAINER_SPOT_SHARE)
    require(type(share) in (int, float) and 0 < share <= 0.5, f"{CONTAINER_SPOT_KEY}.share: above 0, at most 0.5")
    per_tick = spec.get("max_per_tick", CONTAINER_SPOT_PER_TICK)
    require(type(per_tick) is int and 1 <= per_tick <= 100, f"{CONTAINER_SPOT_KEY}.max_per_tick: 1 to 100")
    outstanding = spec.get("max_outstanding", CONTAINER_SPOT_OUTSTANDING)
    require(type(outstanding) is int and 1 <= outstanding <= 1000,
            f"{CONTAINER_SPOT_KEY}.max_outstanding: 1 to 1000")
    budget = spec.get("budget_secs", CONTAINER_SPOT_BUDGET_SECS)
    require(type(budget) is int and 1 <= budget <= CONTAINER_SPOT_MAX_BUDGET_SECS,
            f"{CONTAINER_SPOT_KEY}.budget_secs: 1 to {CONTAINER_SPOT_MAX_BUDGET_SECS}")
    wait = spec.get("lock_wait_secs", CONTAINER_SPOT_LOCK_WAIT_SECS)
    require(type(wait) is int and 0 <= wait <= CONTAINER_SPOT_MAX_LOCK_WAIT_SECS,
            f"{CONTAINER_SPOT_KEY}.lock_wait_secs: 0 to {CONTAINER_SPOT_MAX_LOCK_WAIT_SECS}")


def _cspot(state):
    return state.setdefault("container_spot", {})


def container_spot_draw(config, state, persist, now, owned, server, fresh, rng=None):
    """Draw each published page not drawn from yet, with probability `share` (SPOT_RANDOM, after
    the result came back and was published, so a host can't tell at dispatch which of its pages
    will be read again). `owned` is the plan's records, `server` the inventory's jobs (each one's
    assimilator spool), `fresh` the ids this tick's collect attempted. A page is drawn once: its
    id is kept in `seen`, so a page a stopped or failed tick published is still drawn by a later
    one. The first call only marks the pages already published (before `spot_check` was turned
    on) as seen, apart from this tick's own. Local work only. A drawn page is queued for the
    step, or counted as skipped when max_outstanding replays are already out: never queued for
    later."""
    spec = config[CONTAINER_SPOT_KEY]
    rng = SPOT_RANDOM if rng is None else rng
    spot = _cspot(state)
    published = {record["job"]["id"] for record in owned.values() if record["stage"] == "published"}
    first = "seen" not in spot
    # A job leaves `seen` once the plan no longer holds it, so the list stays as short as it is.
    seen = {job_id: at for job_id, at in spot.get("seen", {}).items() if job_id in published}
    if first:
        seen = {job_id: int(now) for job_id in published - set(fresh)}
    pending = spot.setdefault("pending", {})
    counts = spot.setdefault("counts", {})
    share = spec.get("share", CONTAINER_SPOT_SHARE)
    cap = spec.get("max_outstanding", CONTAINER_SPOT_OUTSTANDING)
    for job_id in sorted(published - set(seen)):
        spool = server.get(job_id, {}).get("spool")
        if not spool:
            counts["no_spool"] = counts.get("no_spool", 0) + 1
            seen[job_id] = int(now)
            continue
        seen[job_id] = int(now)
        counts["published"] = counts.get("published", 0) + 1
        if job_id in pending or rng.random() >= share:
            continue
        counts["drawn"] = counts.get("drawn", 0) + 1
        if len(pending) >= cap:
            counts["backlog"] = counts.get("backlog", 0) + 1
            continue
        pending[job_id] = {"spool": spool, "at": int(now), "stage": "queued"}
    spot["seen"] = seen
    persist()


def container_spot_step(config, state, transport, now, submit_room=100, active=None, passed_over=frozenset()):
    """Run the bridge's container-spot step for this tick's share of the queued and submitted
    replays, and act on what it reports. At most max_per_tick items, the comparisons first (they
    finish replays already out), then new replays up to `submit_room`; the BOINC host starts no
    item once budget_secs has run out, and what it leaves (`deferred`) stays as it was. A match is
    counted; a result outside the pair's limits holds both hosts here (as, already, in trust.json),
    with the record kept; a refused, failed or unverified replay is counted and dropped. A step
    that never started because the BOINC host's step lock stayed held for its short wait is
    skipped: everything stays as it was for the next tick. Returns "ran", "idle", "skipped" or
    "failed". `active` is the hosts the inventory saw ask for work lately, the only peers (None:
    not known). No replay is made of the jobs `passed_over`, as in native_spot_step."""
    spec = config[CONTAINER_SPOT_KEY]
    spot = _cspot(state)
    pending = spot.get("pending", {})
    counts = spot.setdefault("counts", {})
    per_tick = spec.get("max_per_tick", CONTAINER_SPOT_PER_TICK)

    def expire(job_id, detail):
        counts["expired"] = counts.get("expired", 0) + 1
        spot["last_unverified"] = {"job": job_id, "at": int(now), "detail": detail}
        del pending[job_id]

    for job_id, entry in list(pending.items()):
        if entry["stage"] == "queued" and now - entry["at"] > CONTAINER_SPOT_MAX_AGE:
            expire(job_id, "replay not made in time")
    # The least recently polled first, so every replay is looked at in turn.
    submitted = sorted(((j, e) for j, e in pending.items() if e["stage"] == "submitted"),
                       key=lambda item: (item[1].get("polled", 0), item[0]))[:per_tick]
    # A peer asleep gets no unit (#1919): with the active hosts known and none of them there to
    # take one, the queued pages wait.
    can_submit = active is None or bool(active)
    room = max(0, min(per_tick - len(submitted), submit_room)) if can_submit else 0
    queued = [(j, e) for j, e in pending.items() if e["stage"] == "queued" and j not in passed_over][:room]
    if not queued and not submitted:
        spot.pop("lock_busy", None)
        return "idle"
    check = ",".join(f"{j}={e['source']}:{e['target']}:{e['spool']}" for j, e in submitted)
    peers = ",".join(str(host) for host in sorted(active)) if active else None
    try:
        report = transport.container_spot(",".join(j for j, _ in queued), check, peers,
                                          spec.get("budget_secs", CONTAINER_SPOT_BUDGET_SECS))
    except StepLockTimeout:
        busy = spot.get("lock_busy") or {"since": int(now), "ticks": 0}
        spot["lock_busy"] = {"since": busy["since"], "ticks": busy["ticks"] + 1, "last": int(now)}
        counts["lock_busy"] = counts.get("lock_busy", 0) + 1
        return "skipped"
    except (RuntimeError, OSError, ValueError, KeyError) as error:
        for _, entry in submitted:
            entry["polled"] = int(now)
        spot.pop("lock_busy", None)
        spot["failing"] = {"at": int(now), "reason": str(error)[:500]}
        return "failed"
    spot.pop("lock_busy", None)
    spot.pop("failing", None)
    # Only the comparisons the step took: a deferred one keeps its place at the front.
    reached = {o["job"] for o in report.get("checked", []) if o["status"] != "deferred"}
    for job_id, entry in submitted:
        if job_id in reached:
            entry["polled"] = int(now)
    for outcome in report.get("submitted", []):
        entry = pending.get(outcome["job"])
        if entry is None:
            continue
        if outcome["status"] == "submitted":
            entry.update(stage="submitted", source=outcome["source_host"], target=outcome["target_host"])
        elif outcome["status"] == "deferred":
            counts["deferred"] = counts.get("deferred", 0) + 1
        else:
            counts["refused"] = counts.get("refused", 0) + 1
            spot["last_refused"] = {"job": outcome["job"], "at": int(now), "detail": outcome["detail"][:500]}
            del pending[outcome["job"]]
    for outcome in report.get("checked", []):
        job_id, status = outcome["job"], outcome["status"]
        entry = pending.get(job_id)
        if entry is None:
            continue
        if status == "deferred":
            counts["deferred"] = counts.get("deferred", 0) + 1
            continue
        if status == "pending":
            # Never dropped for age: the unit is still live in BOINC, and dropping the entry would
            # free room for more units while this one stays out. It keeps its place against
            # max_outstanding and is alerted on (container_spot_stale); cancelling the workunit
            # in BOINC makes the next comparison report it failed, which ends it.
            continue
        del pending[job_id]
        counts[status] = counts.get(status, 0) + 1
        source, target = str(entry["source"]), str(entry["target"])
        if status == "match":
            spot.setdefault("last_match", {})[source] = int(now)
        elif status == "mismatch":
            mismatches = spot.setdefault("mismatches", [])
            mismatches.append({"job": job_id, "at": int(now), "source": entry["source"],
                               "target": entry["target"], "detail": outcome["detail"][:1000]})
            del mismatches[:-CONTAINER_SPOT_MISMATCHES]
            holds = spot.setdefault("holds", {})
            for host, peer in ((source, entry["target"]), (target, entry["source"])):
                holds.setdefault(host, {"at": int(now), "job": job_id, "peer": peer})
        else:
            spot["last_unverified"] = {"job": job_id, "at": int(now), "status": status,
                                       "detail": outcome["detail"][:500]}
    return "ran"


def release_container_spot_hold(state, host, note, now):
    """An operator's release of a host's container spot-check hold, after looking (#1934). Its
    trust.json hold is released separately, on the BOINC host (usnm-boinc host-trust
    release-hold); this clears the alert, and the release is kept on record."""
    require(isinstance(note, str) and note.strip() and len(note) <= 500 and "\n" not in note,
            "a release needs a one-line note of what was looked at")
    spot = _cspot(state)
    hold = spot.get("holds", {}).pop(str(host), None)
    require(hold is not None, f"host {host} has no container spot hold in this plan")
    spot.setdefault("releases", []).append({"host": host, "hold": hold, "note": note, "at": int(now)})
    del spot["releases"][:-CONTAINER_SPOT_MISMATCHES]


def container_spot_alerts(config, state, now):
    if CONTAINER_SPOT_KEY not in config:
        return []
    spot = state.get("container_spot", {})
    alerts = []
    for host, hold in sorted(spot.get("holds", {}).items()):
        alerts.append({"code": "container_spot_mismatch", "app": OCR_APP_NAME, "host": int(host), **hold,
                       "message": "a container spot check found results outside the pair's limits; the host's "
                                  "new results are held at collection. Look at the mismatch record, then "
                                  "release with host-trust release-hold on the BOINC host and "
                                  "--release-container-spot-hold here"})
    if spot.get("failing"):
        alerts.append({"code": "container_spot_failing", "app": OCR_APP_NAME, **spot["failing"],
                       "message": "the container-spot step failed; no host is held by it until it runs"})
    stale = sorted(job for job, entry in spot.get("pending", {}).items()
                   if entry["stage"] == "submitted" and now - entry["at"] > CONTAINER_SPOT_MAX_AGE)
    if stale:
        alerts.append({"code": "container_spot_stale", "app": OCR_APP_NAME, "count": len(stale),
                       "units": [f"usnm_spot_{job}_{spot['pending'][job]['source']}_{spot['pending'][job]['target']}"
                                 for job in stale[:5]],
                       "message": "replay units made over 96 hours ago have not come back; they still count against "
                                  "max_outstanding and the global cap. Cancel them in BOINC (the next comparison "
                                  "then reports them failed and drops them) or find why the peer is not asking for work"})
    busy = spot.get("lock_busy")
    if busy and busy["last"] - busy["since"] >= CONTAINER_SPOT_LOCK_BUSY_ALERT_SECS:
        alerts.append({"code": "container_spot_lock_busy", "app": OCR_APP_NAME, **busy,
                       "message": "the container-spot step keeps finding the BOINC host's step lock held and "
                                  "is skipped; submit goes on, and no page is being replayed"})
    return alerts


def container_spot_summary(config, state, step=None):
    """The tick line's spot_check. `step` is what this tick's step did: ran, idle (nothing to
    send or ask), skipped (the step lock stayed held) or failed."""
    spot = state.get("container_spot", {})
    pending = spot.get("pending", {})
    return {"pending": len(pending),
            "queued": sum(entry["stage"] == "queued" for entry in pending.values()),
            "held": sorted(int(h) for h in spot.get("holds", {})),
            "counts": spot.get("counts", {}), "failing": spot.get("failing"),
            "lock_busy": spot.get("lock_busy"), "step": step}


# What the controller's workers add to a plan's name for their own locks on the BOINC host (SUFFIXES
# in crates/usnm-controller/src/config.rs). The host takes names of up to 63 characters.
WORKER_SCOPES = ("-refill", "-claim", "-collect", "-collect-2", "-collect-3", "-collect-4")


# What the collect worker does not follow (TICK_ONLY in crates/usnm-controller/src/settings.rs, and
# the spot check): with one of these it would refuse a plan whose tick collects nothing.
COLLECT_WORKER_REFUSES = (CONTAINER_SPOT_KEY, "native_hosts", "cohort", "cohorts", "reread_list",
                          "reread_list_sha256")


def collect_worker_refuses(config):
    return any(config.get(key) is not None for key in COLLECT_WORKER_REFUSES)


def validate_refill_first(config, refill_first_under, collect_budget_secs):
    """--refill-first-under and --collect-budget-secs, for container OCR plans only: a native
    plan's collect decides whether the plan is paused, so its refill must come after it."""
    for flag, value, limit in (("--refill-first-under", refill_first_under, MAX_JOBS),
                               ("--collect-budget-secs", collect_budget_secs, MAX_COLLECT_BUDGET_SECS)):
        if value is not None:
            require(config.get("app") not in (SURYA_APP_NAME, NATIVE_APP_NAME),
                    f"{flag} is for container OCR plans")
            require(type(value) is int and 1 <= value <= limit, f"{flag} is 1 to {limit}")


def tick(config, state, transport, persist, now=None, *, drain=False, dead_letter_failed=False,
         low_watermark=None, high_watermark=None, max_global_pending=None, server_status=None,
         refill_cap=None, other_app_budget=None, sibling_archived=None, sibling_claims=None,
         resume_native=False, release_spot_hold=None, release_container_hold=None, pair_log=None,
         release_spot_pages=None,
         resolution_log=None, loc_text=None, admission=None, refresh_sibling_claims=None,
         gold_refill_when_empty=False, backlog_refill_when_empty=False, backlog_refill_under=None,
         refill_first_under=None, collect_budget_secs=None,
         sibling_live=None, sibling_claimed=None, sibling_deadline_retries=None,
         journal_high=None, journal_low=None, global_hard_cap=None, archive_dir=None, refill_worker=None,
         collect_worker=False):
    """One tick. `admission` (an Admission, #1836) is the lock of a plan that ticks beside others:
    gold, and publishing held pages through claims, exports, submits and spot replays, run only
    while it is held, after reading every plan's journals, claims (`refresh_sibling_claims`) and
    workunits again.

    `refill_worker` is the hand-over file of the worker that claims, exports and submits for this
    plan: the tick takes the worker's claims into its state and does everything else.

    `collect_worker`: a worker collects this plan's results. The tick collects none, and notes in
    its state that it leaves them, which the worker waits for."""
    require(refill_worker is None or (config.get("source") == "queue" and admission is not None
                                      and config.get("app", OCR_APP_NAME) == OCR_APP_NAME),
            f"--refill-worker is for queue-fed {OCR_APP_NAME} plans with --plan-scope")
    require(not collect_worker or (config.get("source") == "queue" and admission is not None
                                   and config.get("app", OCR_APP_NAME) == OCR_APP_NAME
                                   and not collect_worker_refuses(config)),
            f"--collect-worker is for queue-fed {OCR_APP_NAME} plans with --plan-scope and none of "
            f"{', '.join(COLLECT_WORKER_REFUSES)}")
    if config.get("app") == SURYA_APP_NAME:
        require(admission is None, "--plan-scope is for hand-off plans")
        require(refill_cap is None, "--refill-cap is for OCR plans")
        require(backlog_refill_under is None, "--backlog-refill-under is for OCR plans")
        validate_refill_first(config, refill_first_under, collect_budget_secs)
        require(other_app_budget is None, "--other-app-budget is for OCR plans")
        require(global_hard_cap is None, "--global-hard-cap is for OCR plans")
        return surya_tick(config, state, transport, persist, now, drain=drain,
                          low_watermark=low_watermark, high_watermark=high_watermark,
                          server_status=server_status)
    # A native plan (#1780): its units go only to its native_hosts, and a native result it can't
    # publish pauses it rather than stopping the tick.
    native = config.get("app") == NATIVE_APP_NAME
    require(native or not resume_native, f"--resume-native is for {NATIVE_APP_NAME} plans")
    require(backlog_refill_under is None or
            (type(backlog_refill_under) is int and 1 <= backlog_refill_under <= MAX_JOBS),
            f"--backlog-refill-under is 1 to {MAX_JOBS}")
    validate_refill_first(config, refill_first_under, collect_budget_secs)
    if resume_native:
        state.pop("native_paused", None)
        state.pop("native_pause_submitted", None)
        state.pop("native_lock_retry", None)
        # The operator has looked: results kept under a hold are collected once more below, so
        # one whose hold was released since is published rather than pausing the plan again
        # with its old `held` text (#1993). One still held is kept again, and pauses again.
        state["native_recollect"] = True
        persist()
    if release_spot_hold is not None:
        require(native and NATIVE_SPOT_KEY in config, f"--release-native-spot-hold is for plans with {NATIVE_SPOT_KEY}")
        release_native_spot_hold(state, *release_spot_hold, time.time() if now is None else now)
        state["native_recollect"] = True  # results kept under the released hold (#1993)
        persist()
    if release_spot_pages is not None:
        require(native and NATIVE_SPOT_KEY in config, f"--release-native-spot-page is for plans with {NATIVE_SPOT_KEY}")
        release_native_spot_pages(state, *release_spot_pages, time.time() if now is None else now)
        state["native_recollect"] = True  # one of them may be a kept result as well (#1993)
        persist()
    if release_container_hold is not None:
        require(not native and CONTAINER_SPOT_KEY in config,
                f"--release-container-spot-hold is for {OCR_APP_NAME} plans with {CONTAINER_SPOT_KEY}")
        release_container_spot_hold(state, *release_container_hold, time.time() if now is None else now)
        persist()
    # Claims, exports and submits per tick (#1447): batch_size, or --refill-cap, which may also be
    # larger (up to MAX_TICK_PAGES) without changing the plan's allocation, since batch_size is
    # in its digest. Collection takes at least as many, so a bigger refill isn't held up by its
    # own results (collection_backlog), and a smaller one leaves no held results behind.
    refill = config["batch_size"] if refill_cap is None else refill_cap
    collect_size = max(config["batch_size"], refill)
    feed = (QueueFeed(config, state, transport, persist, sibling_archived, sibling_claimed)
            if config.get("source") == "queue" else None)
    if feed:
        feed.restore()
    # Whose submit not yet through is this plan's uncertainty. The refill worker's are its own to
    # look up, and here another plan's: in flight.
    unsure = (None, config["plan"])
    if refill_worker is not None:
        state["refill_worker_file"] = str(refill_worker)
        state.setdefault("refill_worker_seq", 0)
        unsure = ()
    if collect_worker:
        state["collect_worker"] = True
    else:
        state.pop("collect_worker", None)
        state.pop("superseded_reservations", None)
    snapshot = transport.inventory()
    now = time.time() if now is None else now
    tick_started = time.monotonic()
    require(snapshot["schema_version"] == 1 and -60 <= now - snapshot["created_at"] <= 3600,
            "inventory is not fresh")
    if feed:
        warn_near_cap("claims", len(feed.claims), MAX_JOBS, now)
        warn_near_cap("archived_held", len(feed.archived_held), MAX_ARCHIVED_HELD, now)
    for key in ("pending_workunits", "active_hosts"):
        require(type(snapshot[key]) is int and snapshot[key] >= 0, "invalid capacity inventory")

    def fresh_room():
        # Taken just after the admission lock (#1836): every plan's work under the global cap as
        # it stands now, from a fresh inventory and fresh journals, counted as global_pending is:
        # other plans' submits, gold units and spot replays, and their exports not yet submitted.
        # Returns (that total, the workunits in flight, the pending job ids, the journals, the
        # inventory, whose per-app counts go with the total). Each piece of work counts once: in
        # flight, or as a journal not pending.
        fresh = transport.inventory()
        require(fresh.get("schema_version") == 1 and type(fresh.get("pending_workunits")) is int
                and fresh["pending_workunits"] >= 0 and isinstance(fresh.get("pending_jobs"), list),
                "invalid capacity inventory")
        fresh_pending = set(fresh["pending_jobs"])
        fresh_records = read_records()
        passed = {} if feed else None
        fresh_jobs = fresh.get("jobs") if isinstance(fresh.get("jobs"), dict) else server
        fresh_owned = owned_records(config, fresh_records, state.get("deadline_retries"), passed,
                                    abandoned_reservation(state, fresh_jobs, sibling_live, config.get("image")) if feed else None,
                                    sibling_deadline_retries=sibling_deadline_retries, quarantine=bool(feed))
        stand_down(fresh_owned, passed, state, fresh_jobs)
        in_flight = max(fresh["pending_workunits"], ocr_workunit_counts(fresh, fresh_pending)[0])
        uncollected, missing = retained_backlog(config, fresh_records, fresh_owned, selected, fresh_pending,
                                                passed or {})
        return in_flight + uncollected + len(missing), in_flight, fresh_pending, fresh_records, fresh
    # A native plan's hosts (#1780): its list, or with "trusted" the ones the trust list admits
    # that asked for work lately. Resolved once per tick, from this tick's inventory.
    native_from_trust = native and config["native_hosts"] == NATIVE_HOSTS_FROM_TRUST
    if native_from_trust:
        # This tick's copy of the configuration; the feed fills its pages into the same one.
        config = {**config, "native_hosts": native_plan_hosts(
            config, snapshot, getattr(transport, "extra_claim_languages", ()))}
        if feed:
            feed.config = config
    # A native plan's room before and after its spot checks' limit (#1863), less every other
    # native plan's units on each host (#1780).
    native_room = native_capacity(config, snapshot) if native else None
    spot_active = native_spot_active(snapshot) if native else None
    native_others = native_other_units(config, snapshot, state.get("native_targets", {})) if native else None
    native_slots = native_shared_slots(native_spot_slots(config, state, native_room, now, spot_active),
                                       native_others, native_from_trust) if native else None
    pending_jobs = snapshot["pending_jobs"]
    require(isinstance(pending_jobs, list) and len(pending_jobs) <= MAX_JOBS and
            all(isinstance(job_id, str) and ID.fullmatch(job_id) for job_id in pending_jobs) and
            len(set(pending_jobs)) == len(pending_jobs), "invalid pending job inventory")
    pending_jobs = set(pending_jobs)
    existing_limit = snapshot.get("existing_jobs_limit", MAX_JOBS)
    require(type(existing_limit) is int and 1 <= existing_limit <= MAX_EXISTING_WORKUNITS_CEILING,
            "invalid existing workunit limit")
    existing_jobs = snapshot["existing_jobs"]
    require(isinstance(existing_jobs, list) and len(existing_jobs) <= existing_limit and
            all(isinstance(job_id, str) and ID.fullmatch(job_id) for job_id in existing_jobs) and
            len(set(existing_jobs)) == len(existing_jobs) and pending_jobs <= set(existing_jobs),
            "invalid existing workunit inventory")
    # Workunit rows before bundles become pages; an image from before it reports none (#1483).
    existing_workunits = snapshot.get("existing_workunits", 0)
    require(type(existing_workunits) is int and 0 <= existing_workunits <= existing_limit,
            "invalid existing workunit inventory")
    existing_jobs = set(existing_jobs)
    # Checked with the rest of the inventory, before gold or any other step that submits (#1944).
    stale_assigned = assigned_no_result(snapshot)
    server = snapshot["jobs"]
    require(isinstance(server, dict) and len(server) <= MAX_JOBS, "invalid server job inventory")
    for job_id, job in server.items():
        require(ID.fullmatch(job_id) and isinstance(job, dict) and job.get("stage") in STAGES
                and (job.get("spool") is None or isinstance(job["spool"], str))
                and ("spool_failed" not in job
                     or (job["spool_failed"] is True and isinstance(job.get("spool"), str)))
                and isinstance(job.get("refused_at", ""), str)
                and isinstance(job.get("refused_stamp", ""), str),
                "invalid server job record")
    warn_near_cap("bridge_journals", len(server), MAX_JOBS, now)
    # Bundles whose journals are gone count as rows but add no pages, so warn on the larger.
    warn_near_cap("existing_workunits", max(len(existing_jobs), existing_workunits), existing_limit, now)
    spool = snapshot.get("spool_entries"), snapshot.get("spool_entries_limit")
    if all(type(value) is int for value in spool) and spool[1] > 0:
        warn_near_cap("spool_entries", *spool, now)
    # A job of this plan that another plan already ran and archived as held (same page, same
    # worker, so the same job id, whose BOINC row stays): settled as held, never submitted.
    # Marked on every read of the journals, in memory only; nothing writes them back.
    sibling_archived = sibling_archived or {}

    def archived_elsewhere(record):
        # The same page, job and message as an archive of another plan: a job id leaves out
        # queued_at, so a different message is another attempt, never settled here.
        page = record["job"]["message"]["page"]
        message = state.get("claims", {}).get(page, {}).get("message")
        return message is not None and any(
            entry.get("job") == record["job"]["id"] and entry.get("message") == message
            for entry in sibling_archived.get(page, []))
    elsewhere_held = set()
    # A first attempt exported again under the id of a run the history archive holds published
    # (archived_published_run): BOINC keeps its finished workunit, so it is never submitted, and
    # the server has nothing of it to collect. Settled like elsewhere_held; the journal is not
    # changed. Another plan's too: the global backlog counts every plan's unsettled journals.
    # Once proven, the job is kept in state["archived_runs"] (job -> batch) while its journal
    # is reserved, so a later purge of the workunit row doesn't make it new work again.
    # A run the archive holds failed (#2725) is marked `archived_failed` instead: never submitted
    # while BOINC has the workunit, but no result, so its message is not deleted as already read.
    # It is kept in both state["archived_runs"], which the workers read as settled, and
    # state["archived_failed_runs"], which tells the two apart. That goes for a retry too: a page
    # that came back after the archive and failed again can get a retry with the id of its earlier
    # one, whose workunit BOINC may still have.
    archived_runs = {}
    proven = state.get("archived_runs") if isinstance(state.get("archived_runs"), dict) else {}
    proven_failed = (state.get("archived_failed_runs")
                     if isinstance(state.get("archived_failed_runs"), dict) else {})

    def archived_run(record):
        job_id = record["job"]["id"]
        if (archive_dir is None or record.get("stage") != "reserved"
                or record.get("held") or job_id in pending_jobs or job_id in server):
            return None
        if record.get("retry"):
            run = archived_run_of(archive_dir, job_id) if job_id in existing_jobs else None
            return run if run is not None and run[1] == "failed" else None
        if isinstance(proven.get(job_id), str) and job_id not in proven_failed:
            return proven[job_id], "published"
        if job_id not in existing_jobs:
            return None
        if isinstance(proven_failed.get(job_id), str):
            return proven_failed[job_id], "failed"
        if job_id not in archived_runs:
            archived_runs[job_id] = archived_run_of(archive_dir, job_id)
        return archived_runs[job_id]

    def read_records():
        found = transport.records()
        for record in found:
            if (record.get("plan") == config["plan"] and record.get("stage") == "reserved"
                    and not record.get("held") and archived_elsewhere(record)):
                record["held"] = "archived as held by another plan with the same worker"
                elsewhere_held.add(record["job"]["id"])
            run = archived_run(record)
            if run is not None:
                record["archived_run" if run[1] == "published" else "archived_failed"] = run[0]
        if archive_dir is not None:
            keep_failed = {record["job"]["id"]: record["archived_failed"] for record in found
                           if record.get("archived_failed")}
            keep = {record["job"]["id"]: record["archived_run"] for record in found
                    if record.get("archived_run")} | keep_failed
            for key, kept, known in (("archived_runs", keep, proven),
                                     ("archived_failed_runs", keep_failed, proven_failed)):
                if kept:
                    state[key] = kept
                else:
                    state.pop(key, None)
                known.clear()
                known.update(kept)
        if feed:
            feed.drop_given_up(found)
        if feed and "refill_worker_file" in state:
            # After the journals: the worker names a claim there before it exports the page.
            feed.take_over(found, now)
            feed.restore()
        return found

    records = read_records()
    if refill_worker is None:
        # Taken back: what the worker had claimed is in the state now. The entry's number stays, so
        # a later hand-over does not take the same ones in again.
        state.pop("refill_worker_file", None)
    # Here rather than in journal_inventory, which a tick runs several times.
    warn_near_cap("dispatch_journals", len(records), MAX_JOBS, now)
    # The journal soft cap (#2131), with hysteresis: every plan counts the same journals, so all
    # stop claiming and exporting at the high mark and resume together below the low mark.
    journal_high, journal_low = journal_marks(journal_high, journal_low)
    require(type(journal_high) is int and type(journal_low) is int
            and 0 < journal_low < journal_high <= MAX_JOBS, "invalid journal soft cap marks")

    def journal_soft_cap(count, before):
        # At or above the high mark: capped; below the low mark: not; between: as before.
        return True if count >= journal_high else False if count < journal_low else before

    def journal_room():
        # The journals this tick may still add: none at the soft cap, else up to the high mark.
        return 0 if journal_capped else max(0, journal_high - journal_count)

    journal_count = len(records)
    journal_capped = journal_soft_cap(journal_count, bool(state.get("journal_soft_cap", False)))
    state["journal_soft_cap"] = journal_capped
    # For held-archive.sh --yield-journals-under, which has no other cheap count.
    state["journal_count"] = journal_count
    # A queue-fed plan passes over a claimed page another plan's journal is for (#1685): it
    # exports, submits and collects nothing for it, and logs it for `archive_history.py
    # reconcile`, so one stranded page doesn't stop the plan. A fixed page list still refuses.
    conflicts = {}
    reported = set()
    # Another plan's abandoned reservation of a page this plan holds the message of now (#2146
    # part 2): superseded, so this plan exports it; that journal stays as it is.
    superseded = {}
    superseded_reported = set()
    stood_down_reported = set()

    def own(records):
        found = {} if feed else None
        taken = {}
        owned = owned_records(config, records, state.get("deadline_retries"), found,
                              abandoned_reservation(state, server, sibling_live, config.get("image")) if feed else None, taken,
                              sibling_deadline_retries, quarantine=bool(feed))
        down = stand_down(owned, found, state, server)
        conflicts.clear()
        conflicts.update(found or {})
        fresh_down = sorted(set(down) - stood_down_reported)
        if fresh_down:
            stood_down_reported.update(fresh_down)
            try:
                print(json.dumps({
                    "event": "boinc_batch_stood_down", "schema_version": 1, "plan": config["plan"],
                    "pages": fresh_down[:50], "count": len(fresh_down),
                    "message": "these claims' leases were lost before their reservations reached BOINC: "
                               "the plan stands down and never submits them (#2146)"},
                    sort_keys=True), file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass
        superseded.clear()
        superseded.update(taken)
        if collect_worker:
            # Its results are collected all the same, and only the tick knows which these are.
            state["superseded_reservations"] = dict(superseded)
        new = sorted(set(superseded) - superseded_reported)
        if new:
            superseded_reported.update(new)
            try:
                print(json.dumps({
                    "event": "boinc_batch_superseded_reservation", "schema_version": 1, "plan": config["plan"],
                    "pages": [{"page": page, "superseded": superseded[page]} for page in new],
                    "message": "another plan's reservation of these pages lapsed before it reached BOINC, and "
                               "this plan holds their queue messages now: it exports them (#2146)"},
                    sort_keys=True), file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass
        fresh = sorted(page for page in set(conflicts) - reported
                       if not conflicts[page]["settled_elsewhere"])
        reported.update(fresh)
        faulty = [page for page in fresh if conflicts[page].get("fault")]
        if faulty:
            log_event({
                "event": "boinc_batch_journal_fault", "schema_version": 1, "plan": config["plan"],
                "pages": [{"page": page, "fault": conflicts[page]["fault"], "other_plans": conflicts[page]["plans"],
                           "jobs": sorted(record["job"]["id"] for record in conflicts[page]["journals"])[:10]}
                          for page in faulty],
                "message": "passed over: this plan's own journals of these pages don't name one current "
                           "job; reconcile them by hand (#1698)"})
        fresh = [page for page in fresh if page not in faulty]
        if fresh:
            try:
                print(json.dumps({
                    "event": "boinc_batch_ownership_conflict", "schema_version": 1, "plan": config["plan"],
                    "pages": [{"page": page, "other_plans": conflicts[page]["plans"],
                               "own_stage": (conflicts[page]["own"] or {}).get("stage")} for page in fresh],
                    "message": "passed over: another plan's journal is for these claimed pages; "
                               "reconcile with archive_history.py reconcile (#1685)"},
                    sort_keys=True), file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass
        return owned

    owned = own(records)
    for record in owned.values():
        job_id = record["job"]["id"]
        require(not unsure or server.get(job_id, {}).get("stage") != "submitting",
                "uncertain BOINC submission; reconcile explicitly, never automatically resubmit")
        # A held job (#835) is settled like a published one and never submitted again; one
        # restored from the archive has no bridge journal left, but may still have its row.
        require(not unsure or settled(record) or job_id not in existing_jobs or
                server.get(job_id, {}).get("stage") == "submitted" or
                rebuilt_failed_first_attempt(record, server.get(job_id)),
                f"SQL/journal mismatch for job {job_id}; reconcile existing work before any automatic submission")
    archived = sorted((page, record["job"]["id"], record["archived_run"]) for page, record in owned.items()
                      if record.get("archived_run"))
    if archived:
        try:
            print(json.dumps({
                "event": "boinc_batch_archived_run", "schema_version": 1, "plan": config["plan"],
                "pages": [{"page": page, "job": job_id, "batch": batch} for page, job_id, batch in archived],
                "message": "exported again under the job id of a run the history archive holds published: "
                           "BOINC keeps its workunit, so it is settled and never submitted"},
                sort_keys=True), file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass
    archived_failed = sorted((page, record["job"]["id"], record["archived_failed"])
                             for page, record in owned.items() if record.get("archived_failed"))
    if archived_failed:
        log_event({
            "event": "boinc_batch_archived_failed_job", "schema_version": 1, "plan": config["plan"],
            "pages": [{"page": page, "job": job_id, "batch": batch} for page, job_id, batch in archived_failed],
            "message": "exported again under the job id of a job that failed for good and was archived: BOINC "
                       "keeps its workunit, so it is never submitted. Settle the page by hand (#2725)"})
    rebuilt = sorted((page, record["job"]["id"]) for page, record in owned.items()
                     if rebuilt_failed_first_attempt(record, server.get(record["job"]["id"])))
    if rebuilt:
        try:
            print(json.dumps({
                "event": "boinc_batch_rebuilt_failed_job", "schema_version": 1, "plan": config["plan"],
                "pages": [{"page": page, "job": job_id} for page, job_id in rebuilt],
                "message": "exported again under the job id of a first attempt that failed for good: "
                           "collected as failed from the kept spool, never submitted (#2340)"},
                sort_keys=True), file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass
    selected = state.setdefault("selected", {})
    for page in owned:
        selected.setdefault(page, now)
    # A result a cross-build spot pair keeps out of collection is not a held one: it must not stop
    # the refill, though it still counts against the cap (retained_backlog).
    held_jobs = {record["job"]["id"] for record in owned.values()
                 if not settled(record)
                 and server.get(record["job"]["id"], {}).get("spool")
                 and record["job"]["id"] not in native_spot_kept_out(config, state)}

    dead_letter_steps = {"failed": 0, "secs": 0.0, "limited": False}  # over the whole tick, which settles more than once

    def settle_failed(owned):
        """A page whose BOINC workunit failed for good stops the tick, naming it, unless
        --dead-letter-failed sends it to ocr-deadletter (#1154): released, it would come back as
        the same job and workunit. A dead-lettered job is recorded and passed over after.

        A job whose dead letter fails doesn't stop the others or the rest of the tick (#1698): a
        failed step is split until the job is found, which is then kept in `dead_letter_failures`
        and tried again later. It never goes in `dead_lettered`, which the archive reads as proof
        that its queue message ended. The run still ends as failed (main), so it stays in sight.
        Only a step that ran and ended with an error says so of its jobs. After any other failure
        (the lock lost, ssh gone, a timeout) the tick stops, as it can't know what was done."""
        letters = state.setdefault("dead_lettered", {})
        failed = {page: record for page, record in owned.items()
                  if record["stage"] == "failed" and record["job"]["id"] not in letters}
        if not failed:
            return
        names = ", ".join(f"{page} (job {record['job']['id'][:12]})" for page, record in sorted(failed.items()))
        require(dead_letter_failed and feed is not None,
                f"terminal BOINC failure: {names}; dead-letter it with --dead-letter-failed "
                "(#1154) or reconcile it by hand")
        stuck = state.setdefault("dead_letter_failures", {})
        jobs = {record["job"]["id"] for record in failed.values()}
        # Failed jobs that no step has settled or failed for yet. They stay known here if another
        # plan's journal of the page turns up before their turn, as the page then isn't tried.
        passed_over = {entry["own"]["job"]["id"] for entry in conflicts.values() if entry["own"] is not None}
        waiting = state["dead_letter_deferred"] = sorted(
            (jobs - set(stuck)) | (passed_over & set(state.get("dead_letter_deferred") or ())))
        # The step takes STEP_IDS job ids at most, or as many as the last tick had split down to
        # when it ran out of tries, so a search that takes several ticks goes on where it was.
        size = split = min(state.get("dead_letter_split") or STEP_IDS, STEP_IDS)
        fresh = chunks(sorted(jobs - set(stuck)), size)
        # Jobs that failed before go one by one, and take turns with the others: neither can use up
        # every try. Whose turn is next is kept in the state: a tick may have time for one step only.
        due = [[job] for job in sorted(jobs & set(stuck), key=lambda job: (stuck[job]["retry_at"], job))
               if stuck[job]["retry_at"] <= now]
        dead_letter_steps["limited"] |= bool(due) or size < STEP_IDS
        while fresh or due:
            if dead_letter_steps["failed"] >= DEAD_LETTER_FAILED_STEPS or (
                    (dead_letter_steps["failed"] or dead_letter_steps["limited"])
                    and dead_letter_steps["secs"] >= DEAD_LETTER_BUDGET_SECS):
                break
            again = bool(due) and (bool(state.get("dead_letter_retry_next")) or not fresh)
            group = (due if again else fresh).pop(0)
            state["dead_letter_retry_next"] = not again
            started = time.monotonic()
            try:
                transport.dead_letter(group)
                if transport.lock_lost is not None:
                    raise RuntimeError(f"controller lock lost: {transport.lock_lost}; the tick stops")
            except RuntimeError as error:
                # Without the lock nothing may be settled or recorded, whatever the step says.
                if transport.lock_lost is not None or not getattr(error, "step_ended", False):
                    raise
                dead_letter_steps["failed"] += 1
                if len(group) > 1:
                    # A job settled before the failure is answered as already dead-lettered.
                    middle = len(group) // 2
                    fresh[:0] = [group[:middle], group[middle:]]
                    split = middle
                    continue
                transport.keep_dead_letter_receipt(group[0])
                # When it failed, not when the tick began: the wait starts here.
                failed_at = int(now + (time.monotonic() - tick_started))
                entry = stuck.setdefault(group[0], {"first": failed_at, "tries": 0})
                entry["tries"] += 1
                if group[0] in waiting:
                    waiting.remove(group[0])
                entry["retry_at"] = failed_at + min(DEAD_LETTER_RETRY_SECS * 2 ** min(entry["tries"] - 1, 10),
                                                    DEAD_LETTER_RETRY_MAX_SECS)
                log_event({"event": "boinc_batch_dead_letter_failed", "schema_version": 1,
                           "plan": config["plan"], "job": group[0], "tries": entry["tries"],
                           "retry_at": entry["retry_at"], "error": str(error)[:500]})
            else:
                for job in group:
                    letters[job] = int(now)
                    stuck.pop(job, None)
                    if job in waiting:
                        waiting.remove(job)
                if not again:
                    split = min(split * 2, STEP_IDS)  # the search is past this group
            finally:
                dead_letter_steps["secs"] += time.monotonic() - started
            persist()
        if fresh and split < STEP_IDS:
            state["dead_letter_split"] = split
        else:
            state.pop("dead_letter_split", None)
        persist()

    settle_failed(owned)
    if feed:
        if refill_worker is not None:
            feed.retry_releases()  # as `fill` does
        feed.retry_truncated(now)
        # This plan's own journal of each page, passed-over pages' included (#2146).
        journals = {**{page: c["own"] for page, c in conflicts.items() if c["own"] is not None}, **owned}
        feed.renew_held(journals, now)
        feed.retire_sweep(journals, now)
        feed.settle_claims(journals, conflicts, now, state.setdefault("selected", {}))
        # A lease renewal just found lost stands its page down before any submit or export.
        owned = own(records)
    held_results(state, held_jobs, now)
    persist()
    # Before collection: a host admitted now has its held results published by this tick's
    # collect, which otherwise stops at the first result it must hold.
    gold_runs = []
    gold_ran = False
    # A gold tick doesn't refill, so the tick after one never runs gold: with a short interval
    # (10 minutes) gold would otherwise be due on every tick and the plan would never refill.
    after_gold = bool(state.pop("gold_tick", False))
    if after_gold:
        # Saved now: a collect that fails on a held result would otherwise leave the marker on
        # disk, and every later run would skip gold, the one thing that can admit the host.
        persist()
    def others_submitting(inventory, journals):
        """The job ids `inventory` has mid-submission, all another plan's (see the allocation
        check below): this plan's own, or one no journal names, is the uncertainty error."""
        jobs = inventory.get("jobs") if isinstance(inventory.get("jobs"), dict) else {}
        plans_of = {record["job"]["id"]: record.get("plan") for record in journals}
        found = sorted(job_id for job_id, job in jobs.items()
                       if isinstance(job, dict) and job.get("stage") == "submitting")
        require(not any(plans_of.get(job_id) in unsure for job_id in found),
                "uncertain server submission blocks fresh allocation")
        return found

    gold_demand = gold_inventory = None
    gold_records = records
    gold_admitted = admission is None
    if admission is not None and not drain and not after_gold and config.get("gold_onboarding"):
        # Gold units take room under the global cap as a refill does: one plan at a time (#1836),
        # counted from every plan's work as it stands once the lock is held.
        gold_admitted = acquire_admission(admission, transport)
        if gold_admitted:
            gold_demand, _, _, gold_records, gold_inventory = fresh_room()
    if gold_admitted and not drain and not after_gold and config.get("gold_onboarding"):
        # The same caps and the same retained backlog the refill below counts, from the same
        # status. Without status there is no room for gold units (promotion still runs); the
        # status read after collection fails the tick as it always has.
        try:
            gold_status = _extract_status(snapshot, transport, server_status=server_status)
            caps = resolve_watermarks(config, snapshot, gold_status, low_watermark=low_watermark,
                                      high_watermark=high_watermark,
                                      max_global_pending=max_global_pending,
                                      other_app_budget=other_app_budget, native_slots=native_slots,
                                      global_hard_cap=global_hard_cap)
            uncollected, missing = retained_backlog(config, records, owned, selected, pending_jobs, conflicts)
            in_flight = max(snapshot["pending_workunits"], ocr_workunit_counts(snapshot, pending_jobs)[0])
            if gold_demand is None:
                demand, counted = in_flight + uncollected + len(missing), snapshot
            else:
                demand, counted = gold_demand, gold_inventory
            room = global_room(caps, demand, other_app_workunits(counted, caps["app"]) or 0)
            # Gold units are new workunits too: while another plan's submit is in flight the cap's
            # view is short, so none are issued (promotion, and a native cleanup pass, go on).
            if others_submitting(counted, gold_records):
                room = 0

            def recount():
                # After a native cleanup-only pass at the cap (#1780): the room as a fresh
                # inventory has it, once the superseded units it cancelled are out of it.
                try:
                    fresh = transport.inventory()
                    if others_submitting(fresh, gold_records):
                        return 0
                    fresh_pending = set(fresh["pending_jobs"])
                    left, lost = retained_backlog(config, records, owned, selected, fresh_pending, conflicts)
                    flying = max(fresh["pending_workunits"], ocr_workunit_counts(fresh, fresh_pending)[0])
                    return global_room(caps, flying + left + len(lost), other_app_workunits(fresh, caps["app"]) or 0)
                except (ValueError, KeyError, TypeError, OSError, RuntimeError):
                    return 0
        except (ValueError, KeyError, TypeError, OSError, RuntimeError):
            room, recount = 0, None
        gold_runs, reserved = gold_onboarding(config, state, transport, persist, now,
                                              held=bool(held_jobs), room=room, recount=recount)
        # The gold units just issued are in flight too, for this tick's refill.
        snapshot = {**snapshot, "pending_workunits": snapshot["pending_workunits"] + reserved}
        # A gold run takes about 9 minutes in the BOINC server container: with a refill on top, the tick ran past
        # controller_tick's 15-minute limit, which fires while it still runs. The next tick refills.
        gold_ran = any(run["steps"].get("gold-onboard") != GOLD_SKIPPED_AT_CAP for run in gold_runs)
        if gold_ran:
            state["gold_tick"] = True
            persist()
    if admission is not None:
        admission.release()
    if native and NATIVE_SPOT_KEY in config and not drain and native_spot_gate_applies(config):
        # Before the collect (16 Nov 2026 ruling): a result drawn for a cross-build peer is kept
        # out of it until its pair, and if need be a third reading, settles the page. A drain
        # draws none, since it makes no replays and nothing would let the page through.
        native_spot_draw(config, state, persist, now, owned, server, native_room, active=spot_active, gate=True)
    kept_out = native_spot_kept_out(config, state)
    to_collect = []
    # Kept results to collect once more after --resume-native or a spot-hold release (#1993):
    # the job ids, fixed when asked for, each tried once, a collect step's worth a tick.
    recollect = state.get("native_recollect") if native else None
    if recollect is True:
        recollect = sorted(record["job"]["id"] for record in owned.values()
                           if kept_by_policy(record) and record["job"]["id"] not in elsewhere_held)
    recollect = set(recollect or ())
    collect_truncated = False
    # A gold tick collects one step's worth (STEP_IDS): a slow collect on top of gold (615 s on
    # 10 Nov, with blob-store timeouts) would take it past 15 minutes. The next tick takes the rest.
    collect_limit = min(collect_size, STEP_IDS) if gold_ran else collect_size
    waiting = list(owned.items())
    if collect_budget_secs is not None:
        # A time budget can end the collect early, so each one starts after the last job the one
        # before it tried, in job id order, and wraps round. From the same first group every tick,
        # one that keeps failing or running slow would keep the results behind it uncollected.
        after_job = state.get("collect_after")
        after_job = after_job if isinstance(after_job, str) else ""
        waiting.sort(key=lambda item: (item[1]["job"]["id"] <= after_job, item[1]["job"]["id"]))
    for page, record in waiting:
        job_id = record["job"]["id"]
        remote = server.get(job_id)
        require(not unsure or not remote or remote["stage"] != "submitting",
                "uncertain BOINC submission; reconcile explicitly, never automatically resubmit")
        if record["stage"] == "failed":
            continue  # dead-lettered: settle_failed passed it
        if kept_by_policy(record) and job_id not in recollect:
            continue  # its scope is held (#835): collected again only by hand, once lifted
        if job_id in kept_out:
            continue  # a cross-build spot pair is out of its limits: not imported until settled
        if given_up_before(record, remote):
            continue
        if record["stage"] != "published" and remote and remote["spool"] and not collect_worker:
            if len(to_collect) >= collect_limit:
                collect_truncated = True  # the rest is backlog, for the next tick
                continue
            spool = remote["spool"]
            require(re.fullmatch(r"/[A-Za-z0-9_./-]+/results/[A-Za-z0-9_./-]+", spool)
                    and ".." not in spool, "invalid assimilator spool")
            to_collect.append((job_id, spool))
    collect_error = None
    recollect_failed = False
    if native and "native_recollect" in state:
        # Each kept result gets one more try, whatever comes of it: off the list before the
        # collect, so a failing one fails this tick and is not tried again every tick after.
        # One a failed collect never got to is put back below.
        left = sorted((recollect - {job_id for job_id, _ in to_collect})
                      & {record["job"]["id"] for record in owned.values() if kept_by_policy(record)})
        if left:
            state["native_recollect"] = left
        else:
            del state["native_recollect"]
        persist()

    def report_collected(found):
        """Log the pages this tick's collect published, as soon as collect ends, so the
        throughput collector counts them whether or not the tick finishes (#1784): the tick
        summary's newly_published is only logged by a tick that gets to its end."""
        wanted = {job_id for job_id, _ in to_collect}
        pages = sum(1 for record in found
                    if record["job"]["id"] in wanted and record.get("stage") == "published")
        if pages:
            # `published` is the tick summary's cumulative count as of now, so a reader can tell
            # what a later summary adds beyond the pages collect already reported.
            conflicting = {} if feed else None
            mine = owned_records(config, found, state.get("deadline_retries"), conflicting,
                                 abandoned_reservation(state, server, sibling_live, config.get("image")) if feed else None,
                                 sibling_deadline_retries=sibling_deadline_retries, quarantine=bool(feed))
            stand_down(mine, conflicting, state, server)
            total = sum(record["stage"] == "published" for record in mine.values()) + published_passed_over(
                conflicting or {})
            try:
                print(json.dumps({"event": "boinc_batch_collected", "schema_version": 1,
                                  "at": int(now), "plan": config["plan"], "pages": pages,
                                  "published": total, "previous": state.get("published", 0)}, sort_keys=True), file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass

    def only_terminal_failures(error, found):
        """Whether a failed collect left nothing behind but pages whose BOINC workunit failed for
        good: in the journals read after it (`found`), every job it was given is published, at
        failed, or one a collect has nothing to publish for, and at least one is at failed. Those
        last are a job the collect kept under a held scope (#835, `kept_by_policy`), and a page
        that failed in its OCR bundle and that the bridge put back to reserved before this tick
        (#1059: `requeued`, the bridge's journal as the inventory had it): its collect ends at the
        marker and reads no result, which counts only when the collect's own output shows that it
        did not fail on that job (`collect_failed_jobs`). A job left at any other stage, or evidence of the failure
        that could not be kept, is not that."""
        if found is None or isinstance(error, FailureReceiptError):
            return False
        collect_failed = collect_failed_jobs(error)
        requeued = set() if collect_failed is None else {
            job_id for job_id, _ in to_collect
            if (server.get(job_id) or {}).get("stage") == "reserved" and job_id not in collect_failed}
        stages = {}
        for record in found:
            if record.get("plan") == config["plan"]:
                job_id, stage = record["job"]["id"], record.get("stage")
                if stage not in ("published", "failed") and (
                        kept_by_policy(record) or (stage == "reserved" and job_id in requeued)):
                    stage = "nothing to publish"
                stages.setdefault(job_id, set()).add(stage)
        given = [stages.get(job_id, set()) for job_id, _ in to_collect]
        return (all(stage and stage <= {"published", "failed", "nothing to publish"} for stage in given)
                and any("failed" in stage for stage in given))

    # --refill-first-under N: while BOINC has fewer than N of the plan's app unsent, the refill goes
    # first and this tick's collect runs after it, so hosts don't run dry behind a long collect
    # (24 Dec 2026: collects of 10 to 64 minutes). The waiting results still count against the caps.
    # The marker stays in the state until the refill is through: a tick that fails in it leaves
    # the next one to collect first, so a failing claim can't keep results uncollected.
    refill_first = False
    after_refill_first = bool(state.pop("refill_first", False))
    if (refill_first_under is not None and refill_worker is None
            and not after_refill_first and not drain and not gold_ran
            and not journal_capped and to_collect):
        try:
            early = _extract_status(snapshot, transport, server_status=server_status)
            app = early["apps"].get(config.get("app", OCR_APP_NAME)) if early is not None else None
            refill_first = app is not None and app["unsent"] < refill_first_under
        except (ValueError, KeyError, TypeError, OSError, RuntimeError):
            pass  # no status: collect first; the status read after it fails the tick as always
    put_off = []
    if refill_first:
        put_off, to_collect = to_collect, []
        state["refill_first"] = True
    if refill_first or after_refill_first:
        persist()

    def mark_collected():
        """Keep where this tick's budgeted collect got to, whether or not it failed."""
        if collect_budget_secs is not None and to_collect:
            state["collect_after"] = to_collect[-1][0]
            persist()

    def run_collect(budget_secs=collect_budget_secs):
        """Collect `to_collect`, for at most `budget_secs` if given, and read the journals again.
        Before the refill, or after it on a refill-first tick."""
        nonlocal to_collect, collect_error, recollect_failed, records, owned
        attempted = None  # the jobs a failed collect got to, when it stops at the first failure
        collect_reported = False  # the failure path has already logged what the collect published
        try:
            if hasattr(transport, "collect_batch"):
                if budget_secs is None:
                    transport.collect_batch(to_collect)
                else:
                    to_collect = transport.collect_batch(to_collect, budget_seconds=budget_secs)
                    mark_collected()
            else:
                attempted = []
                for job_id, spool in to_collect:
                    attempted.append(job_id)
                    transport.collect(job_id, spool)
        except RuntimeError as error:
            attempted = getattr(error, "attempted", attempted)
            # What a time budget left untried is backlog, not part of this failure.
            to_collect = getattr(error, "tried", to_collect)
            mark_collected()
            if native:
                # A collect that stopped at its first failure never tried the jobs after it, and
                # none is tried whose trust list did not go up (#2738) or whose step never got the
                # host's lock (both `uncollected`): the kept results among
                # them go back on the list, so each still gets its one try.
                pending = recollect & {job_id for job_id, _ in to_collect}
                untried = pending & set(getattr(error, "uncollected", ()))
                if attempted is not None:
                    untried |= pending - set(attempted)
                if untried:
                    state["native_recollect"] = sorted(untried | set(state.get("native_recollect", ())))
                    persist()
            if native:
                # Whether the failure may be a kept result's one more try: the job a one-at-a-time
                # collect stopped at, or any in a step collected together, which doesn't say which
                # job failed. Such a failure fails the tick below, whatever else was collected.
                tried = set(attempted[-1:]) if attempted is not None else {job_id for job_id, _ in to_collect}
                recollect_failed = bool(recollect & tried & {job_id for job_id, _ in to_collect})
            # Pages collected before the failure count too.
            after = None
            if to_collect:
                try:
                    after = read_records()
                    report_collected(after)
                    collect_reported = True
                except (RuntimeError, OSError, ValueError, KeyError):
                    pass
            # A native plan goes on below, if the failure left a result unpublished.
            if not native:
                # The collect step fails when a page's BOINC workunit failed for good, after marking
                # its journal failed (#2340). With --dead-letter-failed, when that is all the failure
                # left behind, the tick goes on: settle_failed below dead-letters the page now, and
                # the refill is not lost to a tick the next one would only repeat.
                if not (dead_letter_failed and feed is not None and only_terminal_failures(error, after)):
                    raise
                try:
                    print(json.dumps({"event": "boinc_batch_collect_terminal_only", "schema_version": 1,
                                      "at": int(now), "plan": config["plan"], "jobs": len(to_collect)},
                                     sort_keys=True), file=sys.stderr, flush=True)
                except (OSError, ValueError):
                    pass
            else:
                collect_error = error
        if to_collect:
            records = read_records()
            owned = own(records)
            if collect_error is None and not collect_reported:
                report_collected(records)

    run_collect()
    count = len(to_collect)
    native_pause_cleared = None
    if native:
        # A native result a collect attempt didn't publish (the trust list doesn't admit its host
        # for the native build, or its collect failed), or one kept under a held scope, stays as
        # it is, unpublished. While any is there, this plan stays paused with an alert, whether it
        # came in this tick or before, and --resume-native can't lift that; the tick goes on, and
        # container plans are untouched (#1780). A result not yet tried (past batch_size) is only
        # collection backlog: the attempted ones are kept on record (native_unpublished).
        collected = {job_id for job_id, _ in to_collect}
        # A page passed over for another plan's journal (#1685) is not in `owned`, but its own
        # journal still holds a result: it counts here, or the pause could clear on it (#2326).
        unsettled = {record["job"]["id"] for record in pause_journals(owned, conflicts)
                     if not settled(record)}
        unpublished = sorted(unsettled & (collected | set(state.get("native_unpublished", []))))
        state["native_unpublished"] = unpublished
        kept = sorted(record["job"]["id"] for record in pause_journals(owned, conflicts)
                      if kept_by_policy(record))
        if collect_error is not None and not collected & set(unpublished):
            raise collect_error
        paused = state.get("native_paused")
        if unpublished or kept:
            reasons = ([NATIVE_COLLECT_PAUSE[0]
                        + (f" ({collect_error})" if collect_error is not None else "")] if unpublished else [])
            reasons += [NATIVE_COLLECT_PAUSE[1]] if kept else []
            since = (paused or {}).get("at", int(now))
            # `jobs` is the first five; the counts are of all of them (#1993).
            found = {"at": since, "reason": "; ".join(reasons), "cause": "collect",
                     "jobs": (unpublished + kept)[:5], "count": len(unpublished) + len(kept),
                     "unpublished": len(unpublished), "kept": len(kept)}
            if paused and not native_pause_from_collect(paused):
                # A failed or refused submission's pause stays what it is, with its reason,
                # jobs and time: only --resume-native lifts it, and a clean collect later must
                # not. What this collect found is recorded beside it.
                state["native_paused"] = {**paused, "cause": "submit", "collect": found}
            else:
                state["native_paused"] = found
            persist()
            if recollect_failed:
                # A kept result's one more try failed (#1993). It is off the list, so the tick
                # that tried it must say so: it fails with the collect's error, the pause above
                # on record, even when another result of the same collect is unpublished too.
                raise collect_error
        elif paused and not native_pause_from_collect(paused):
            # Nothing unpublished or kept any more: the submission pause goes on without it.
            changed = paused.pop("collect", None) is not None
            # A server image that does not report the row count can't show the inventory is whole.
            rows = existing_workunits if "existing_workunits" in snapshot else existing_limit
            gone = native_submit_pause_jobs(paused, state.get("native_pause_submitted"), existing_jobs,
                                            rows, pending_jobs, server, existing_limit)
            if gone and not count and not gone & {record["job"]["id"] for record in records}:
                # Read again only when the pause could clear: every journal is read over ssh.
                records = read_records()
                owned = own(records)
            if gone and not gone & {record["job"]["id"] for record in records}:
                # The failed submission's jobs have since left the hand-off container and the
                # server holds nothing for them: they can never be submitted, and no workunit is
                # there to reconcile. The pause clears by itself, alerted and kept on record like
                # a collect pause's (#1961).
                native_pause_cleared = {"at": int(now), "paused_at": paused.get("at"),
                                        "reason": paused.get("reason"), "jobs": paused.get("jobs", []),
                                        "count": paused.get("count"), "collected": count, "gone": True}
                del state["native_paused"]
                state.pop("native_pause_submitted", None)
                state.pop("native_lock_retry", None)
                state["native_pause_clears"] = (state.get("native_pause_clears", [])
                                                + [native_pause_cleared])[-NATIVE_PAUSE_CLEARS:]
                state["native_pause_clear_pending"] = owed_native_pause_clears(state) + [native_pause_cleared]
                if feed:
                    # The claims left without a journal are exported again. Their scans were pushed
                    # before the pause, and the staged copies may have expired since.
                    for page, claim in feed.claims.items():
                        if page not in owned and claim.get("scan"):
                            claim["restage"] = True
                    feed.restore()
                changed = True
            if changed:
                persist()
        elif paused and native_pause_from_collect(paused) and collect_error is None and not collect_truncated:
            # The collect pause clears by itself (#1961), and fails closed: only in a tick whose
            # collect step ran without an error and took every result waiting (none left past
            # the step's size), and only if the journals, read again now, show nothing
            # unpublished and nothing kept. A failed or partial collect, or one result still
            # there, leaves the pause as it is. Each clear is alerted and kept on record.
            if not count:
                records = read_records()
                owned = own(records)
            still = sorted(record["job"]["id"] for record in pause_journals(owned, conflicts)
                           if kept_by_policy(record)
                           or (not settled(record) and record["job"]["id"] in state["native_unpublished"]))
            if not still:
                native_pause_cleared = {"at": int(now), "paused_at": paused.get("at"),
                                        "reason": paused.get("reason"), "jobs": paused.get("jobs", []),
                                        "count": paused.get("count"), "collected": count}
                del state["native_paused"]
                state["native_pause_clears"] = (state.get("native_pause_clears", [])
                                                + [native_pause_cleared])[-NATIVE_PAUSE_CLEARS:]
                # Kept until a tick's summary has carried the alert: a tick that fails after
                # this point reports it in its failure line, and the next tick alerts. Added
                # to the clears still owed, so an earlier one keeps its alert.
                state["native_pause_clear_pending"] = owed_native_pause_clears(state) + [native_pause_cleared]
                persist()
    native_pause_clears_owed = owed_native_pause_clears(state) if native else []
    if native_pause_cleared is None and native_pause_clears_owed:
        native_pause_cleared = native_pause_clears_owed[-1]
    if native and NATIVE_SPOT_KEY in config:
        # The draw only: local, before the submit below prunes settled jobs from native_targets.
        # The replays are made and compared after submit (#1919).
        native_spot_draw(config, state, persist, now, owned, server, native_room, active=spot_active)
    if not native and CONTAINER_SPOT_KEY in config:
        # The draw only: local, from the published pages not drawn from yet, so one a stopped tick
        # published is still drawn, and only once. A held result is not one. The replays are made
        # and compared after submit (#1934).
        container_spot_draw(config, state, persist, now, owned, server, [j for j, _ in to_collect])
    native_paused = state.get("native_paused") if native else None
    settle_failed(owned)
    status = _extract_status(snapshot, transport, server_status=server_status, drain=drain)
    cohort_info = resolve_watermarks(
        config, snapshot, status,
        low_watermark=low_watermark, high_watermark=high_watermark,
        max_global_pending=max_global_pending, other_app_budget=other_app_budget,
        native_slots=native_slots, global_hard_cap=global_hard_cap,
    )
    ocr_app = cohort_info["app"]
    active_hosts = cohort_info["active_hosts"]
    low_target = cohort_info["low_watermark"]
    high_target = cohort_info["high_watermark"]
    global_cap = cohort_info["max_global_pending"]
    cohort_mode = cohort_info["cohort_mode"]
    target = high_target

    uncollected_not_pending, missing = retained_backlog(config, records, owned, selected, pending_jobs, conflicts)
    # Workunits for the global cap and other apps' share; pages for OCR admission. They differ
    # only with OCR bundles (#1059), whose pages share one workunit.
    ocr_workunits, bundled_pages = ocr_workunit_counts(snapshot, pending_jobs)
    global_in_flight = max(snapshot["pending_workunits"], ocr_workunits)
    has_ocr_attribution = status is not None and ocr_app in status["apps"]
    if has_ocr_attribution:
        app_counts = status["apps"][ocr_app]
        ocr_unsent = app_counts["unsent"]
        ocr_in_progress = app_counts["in_progress"]
        ocr_status_results = app_counts["runnable"]
        other_status_results = sum(
            item["runnable"] for name, item in status["apps"].items() if name != ocr_app
        )
        ocr_in_flight = min(global_in_flight, max(ocr_workunits, ocr_status_results))
    else:
        ocr_unsent = global_in_flight
        ocr_in_progress = 0
        ocr_status_results = global_in_flight
        other_status_results = sum(
            item["runnable"] for name, item in (status["apps"].items() if status is not None else ())
            if name != ocr_app
        )
        ocr_in_flight = global_in_flight
    # The status page counts an app's results across every platform. A native plan that names
    # its platform reports that platform's results in progress, from the inventory (#1971): on
    # 13 Nov a Linux plan's alert showed 94 in progress, all of them on two silent Windows hosts.
    native_platforms = native_in_progress_by_platform(snapshot) if native else None
    if native_platforms is not None and cohort_info["platform"] != "all":
        ocr_in_progress = native_platforms.get(cohort_info["platform"], 0)

    other_pending = max(0, global_in_flight - ocr_in_flight)
    # By the inventory's per-app count, which leaves out this tick's gold units: they count in
    # full, having taken room under the cap.
    other_workunits = other_app_workunits(snapshot, ocr_app)
    budgeted_other = other_workunits or 0
    ocr_in_flight += bundled_pages
    cohort_uncollected = uncollected_not_pending
    if native:
        # Only this plan's own work is the native plan's (#1780): every plan's units are named
        # usnm_<job>, and container work isn't its to count. The global cap still counts it all.
        ocr_in_flight = sum(record["job"]["id"] in pending_jobs for record in owned.values())
        cohort_uncollected = sum(not settled(record) and record["job"]["id"] not in pending_jobs
                                 for record in owned.values())
    cohort_pending = ocr_in_flight + cohort_uncollected + len(missing)
    global_pending = global_in_flight + uncollected_not_pending + len(missing)
    global_pending_counted = counted_pending(cohort_info, global_pending, budgeted_other)
    cohort_pending_results = (max(ocr_workunits, ocr_status_results) + bundled_pages
                              + uncollected_not_pending + len(missing))
    other_app_pending_results = other_status_results
    global_pending_results = cohort_pending_results + other_app_pending_results
    pending = cohort_pending if cohort_mode else global_pending
    # A gold tick skips the refill (a 15-minute tick limit that no longer applies to a finished
    # tick). With --gold-refill-when-empty it refills anyway while BOINC has none of the plan's
    # work unsent, so hosts don't sit idle through a gold tick on top of a long refill cycle. With
    # --refill-first-under N as well, "none" is "fewer than N": every second tick was a gold tick
    # that published about 100 pages while the queue ran dry (25 Dec 2026).
    gold_holds = gold_ran and not (gold_refill_when_empty and has_ocr_attribution
                                   and ocr_unsent < (refill_first_under or 1))
    # Results still waiting to be collected stop the refill (`held`, below), and a collect that
    # takes minutes leaves a tail on most ticks, so hosts sat idle for hours. With
    # --backlog-refill-when-empty the refill goes ahead anyway while BOINC has none of the plan's
    # app unsent; the room the retained backlog takes is counted either way.
    backlog_open = bool(backlog_refill_when_empty and has_ocr_attribution and ocr_unsent == 0)

    # A job mid-submission (#661): this plan's, or one no journal names, is an uncertain
    # submission and stops the tick. Another plan's is that plan's submit in flight while this
    # one read the inventory (plans tick side by side, #1690): its workunits may not be counted
    # yet, so the global cap's view is short, but nothing of this plan's is uncertain. This tick
    # allocates nothing fresh then, unless the admission lock's fresh inventory (taken after that
    # submit, #1836) shows none in flight (29 Nov: native-feed-7 failed on queue-feed-13's submits).
    journal_plans = {record["job"]["id"]: record.get("plan") for record in records}
    submitting = sorted(job_id for job_id, job in server.items() if job["stage"] == "submitting")
    require(not any(journal_plans.get(job_id) in unsure for job_id in submitting),
            "uncertain server submission blocks fresh allocation")
    kept_out = native_spot_kept_out(config, state)
    held = sum(not settled(record) and record["job"]["id"] not in kept_out and
               bool(server.get(record["job"]["id"], {}).get("spool")) for record in owned.values())
    # --backlog-refill-under N: a tail of at most N results doesn't stop the refill either, whatever
    # BOINC has unsent. A plan that keeps thousands of pages out has results arriving during every
    # collect, so hardly a tick ends with none waiting, and it refilled only once the hosts had
    # run dry (8 Dec 2026). More than N waiting means collection is behind, and the refill waits,
    # unless --backlog-refill-when-empty has already opened it: either flag alone opens the refill,
    # so hosts with nothing to send are fed however far collection is behind.
    if backlog_refill_under is not None and held <= backlog_refill_under:
        backlog_open = True
    if refill_first:
        backlog_open = True  # this tick's collect comes after the refill
    # With --collect-worker this tick has no collect to put the refill before, but the limit's
    # promise is the same: a queue below it is refilled however many results wait.
    if (collect_worker and refill_first_under is not None and has_ocr_attribution
            and ocr_unsent < refill_first_under):
        backlog_open = True

    was_refilling = bool(state.get("refilling", False))
    if high_target == 0:
        refilling = False
    elif pending <= low_target:
        refilling = True
    elif pending >= high_target:
        refilling = False
    else:
        refilling = was_refilling

    cohort_free = max(0, high_target - pending) if refilling else 0
    # Room under the global cap kept for queued spot replays (#2081), when the cap the replay step
    # counts against is set: the step runs after the submit, and a refill that filled the cap
    # first would starve them for good.
    spot_cap_set = (max_global_pending if max_global_pending is not None
                    else config.get("max_global_pending")) is not None
    def open_units():
        # This plan's jobs that still take room on their hosts. One of a page passed over for its
        # journals (#1698) runs on, so it does as well, unless it never reached BOINC.
        return ({record["job"]["id"] for record in owned.values() if not settled(record)}
                | {record["job"]["id"] for entry in conflicts.values() for record in entry.get("journals", ())
                   if not settled(record)
                   and (record["job"]["id"] in existing_jobs
                        or server.get(record["job"]["id"], {}).get("stage") not in (None, "reserved"))})

    def queued_replays(inventory):
        if not (native and spot_cap_set and not drain):
            return 0
        # The plan's units not yet settled, as the submit below prunes them: a job collected
        # this tick has no unit left on its host and takes none of its room (#2081).
        open_jobs = open_units()
        targets = {job_id: host for job_id, host in state.get("native_targets", {}).items()
                   if job_id in open_jobs}
        return native_queued_replays(config, state, now, spot_active, native_replay_room(
            config, inventory, native_other_units(config, inventory, targets), targets, native_from_trust),
            quarantined_jobs(conflicts))

    replay_reserve = queued_replays(snapshot)
    global_free = max(0, global_room(cohort_info, global_pending, budgeted_other) - replay_reserve)
    free = min(cohort_free, global_free)
    submitted = 0
    submitted_jobs = set()
    # A plan beside others (#1836): from here to the spot checks, one plan at a time. With the lock,
    # this tick reads every plan's journals, claims and workunits again, so what another plan
    # claimed, exported or submitted since this tick began is counted; without it, it claims,
    # exports, submits and replays nothing this tick.
    admitted = needs_admission = True
    admission_extra = 0
    # The global cap's view for submits and spot replays: this tick's inventory, or the fresh one
    # taken with the admission lock, with the journals read alongside it.
    room_in_flight, room_pending, room_workunits = global_in_flight, pending_jobs, snapshot["pending_workunits"]
    room_other = budgeted_other
    room_inventory = snapshot
    if admission is not None:
        needs_admission = refill_needs_admission(config, refill_worker)
        admitted = needs_admission and acquire_admission(admission, transport)
        if admitted:
            demand, room_in_flight, room_pending, records, fresh = fresh_room()
            room_inventory = fresh
            room_workunits = room_in_flight
            # The other apps' share as the fresh inventory has it, with the total it goes with.
            room_other = other_app_workunits(fresh, ocr_app) or 0
            owned = own(records)
            admission_extra = max(0, demand - global_pending)
            replay_reserve = queued_replays(fresh)
            global_free = max(0, global_room(cohort_info, global_pending + admission_extra, room_other)
                              - replay_reserve)
            free = min(cohort_free, global_free)
        if admitted or not needs_admission:
            # After the journals, so a settled message of another plan's comes with its claim.
            if refresh_sibling_claims is not None:
                sibling_claims = refresh_sibling_claims()
            # Count again under the lock (#2131): plans admitted one after another each see what
            # the ones before them exported, so none exports past the high mark on a stale count.
            # Beside a refill worker, the newest read is the one the collect step may have made.
            journal_count = len(records)
            journal_capped = journal_soft_cap(journal_count, journal_capped)
            state["journal_soft_cap"] = journal_capped
            state["journal_count"] = journal_count
    # Another plan's submit in flight (above): checked again on the admission lock's fresh
    # inventory and journals when there are, whatever the first read showed, since another
    # plan may have begun submitting since. This plan's own or an unnamed job submitting there is
    # the uncertainty it always was; another plan's defers every new workunit this tick (claims,
    # exports, submits and spot replays), and collection and the reports go on.
    plans_of, deferred = journal_plans, submitting
    if admission is not None and admitted and isinstance(room_inventory.get("jobs"), dict):
        plans_of = {record["job"]["id"]: record.get("plan") for record in records}
        deferred = sorted(job_id for job_id, job in room_inventory["jobs"].items()
                          if isinstance(job, dict) and job.get("stage") == "submitting")
        require(not any(plans_of.get(job_id) in unsure for job_id in deferred),
                "uncertain server submission blocks fresh allocation")
    if submitting or deferred:
        print(json.dumps({"event": "boinc_batch_other_plan_submitting", "schema_version": 1,
                          "plan": config["plan"], "jobs": len(submitting), "still": len(deferred),
                          "plans": sorted({str(plans_of.get(job_id, journal_plans.get(job_id)))[:64]
                                           for job_id in (deferred or submitting)}),
                          "message": "another plan's submit was in flight at the inventory: "
                                     + ("no new work this tick" if deferred else
                                        "the admission inventory shows it done, allocation goes on")},
                         sort_keys=True), file=sys.stderr, flush=True)
    allocating = admitted and not deferred
    sync_lock_busy = False

    def settle_messages():
        retries = {**(sibling_deadline_retries or {}), config["plan"]: state.get("deadline_retries")}
        feed.faulty = faulty_pages(records, retries)
        feed.settled_messages = settled_messages(
            records, claimed_messages(state.get("claims"), sibling_claims), retries)

    if feed and (admitted or not needs_admission):
        # Every tick, so the list stays current when this one claims nothing (#1754). Beside a
        # refill worker it goes by the journals and claims this tick began with: only this plan
        # writes its list, and what settled since goes out with the next tick.
        settle_messages()
        feed.publish_settled()

    def last_refused(record):
        # A job the server's checks refused stays reserved (docs/boinc/server/job-gate.md). It
        # goes after the others, the one refused longest ago first, so a prefix of refused
        # jobs can't use up submit_limit tick after tick.
        return server.get(record["job"]["id"], {}).get("refused_at") or ""

    def submittable():
        """The jobs of `owned` this tick may submit now, in order, with the set of all that wait
        for a submission and the limit. What the tick already submitted (`submitted_jobs`) is in
        neither: its journal is unsettled and not in the inventory, so it counts as backlog."""
        # A held job (#835) stays `reserved` once collected. Its bridge journal says `submitted`
        # until it is archived; restored from the archive it has none, and is never submitted.
        candidates = {record["job"]["id"] for record in owned.values()
                      if not record.get("retry") and record["stage"] == "reserved"
                      and not kept_by_policy(record)
                      and record["job"]["id"] not in existing_jobs
                      and record["job"]["id"] not in submitted_jobs
                      and server.get(record["job"]["id"], {}).get("stage") in (None, "reserved")
                      and not given_up_before(record, server.get(record["job"]["id"]))}
        backlog = sum(not settled(record) and
                      record["job"]["id"] not in pending_jobs | candidates for record in records)
        # Selected pages that still need a job. One that can't get it until its held message is
        # back (`other_message`) takes no room from the jobs that can go now.
        waiting = {page["page"] for page in config["pages"] if page.get("other_message")}
        unjournaled = sum(page not in owned and page not in conflicts and page not in waiting
                          for page in selected)
        backlog += unjournaled
        cohort_backlog = backlog
        if native:
            cohort_backlog = sum(not settled(record) and
                                 record["job"]["id"] not in pending_jobs | candidates
                                 for record in owned.values())
            cohort_backlog += unjournaled
        cohort_submit_room = max(0, target - ocr_in_flight - cohort_backlog)
        # Every plan's unsettled journals not pending in the inventory the room is counted from.
        global_backlog = (sum(not settled(record) and record["job"]["id"] not in room_pending | candidates
                              for record in records)
                          + unjournaled)
        global_submit_room = max(0, global_room(cohort_info, room_in_flight + global_backlog, room_other)
                                 - replay_reserve)
        submit_limit = min(refill - submitted, cohort_submit_room, global_submit_room)
        to_submit = []
        for record in sorted(owned.values(), key=last_refused):
            job_id = record["job"]["id"]
            # A native plan scans every reserved job: one no admitted host has room for is passed
            # over, and submit_limit bounds the ones assigned (#1780), so a prefix of such jobs
            # can't hold back the rest tick after tick.
            if not record.get("retry") and record["stage"] == "reserved" and \
                    not settled(record) and job_id not in submitted_jobs and \
                    server.get(job_id, {}).get("stage") in (None, "reserved") and \
                    not given_up_before(record, server.get(job_id)) and \
                    (native or len(to_submit) < submit_limit):
                if not native:
                    require(job_id not in existing_jobs,
                            f"SQL/journal mismatch for job {job_id}; reconcile existing work before any automatic submission")
                to_submit.append(job_id)
        if config.get("column_cut") and to_submit:
            # Single pages and leftovers aren't pinned: refuse while an older worker could get
            # them (#2122), after collection, as for a pin the scheduler won't send.
            problem = column_cut_version_problem(snapshot, config["column_cut_app_version"])
            require(problem is None, problem or "")
            # A bridge older than HANDOFF_COLUMN_CUT exports the page whole: such a job is not
            # submitted under the plan, nor bundled with its cut jobs.
            jobs = {record["job"]["id"]: record["job"] for record in owned.values()}
            whole = sorted(job_id for job_id in to_submit
                           if jobs[job_id]["engine"].get("column_cut") is not True)
            require(not whole, f"column_cut plan has {len(whole)} reserved job(s) without engine.column_cut "
                               f"(first {whole[0] if whole else ''}): the bridge exported them whole; "
                               "update the bridge image and reconcile them before submitting")
        return to_submit, candidates, submit_limit

    def submit_batched(to_submit, *, full_only=False):
        """Submit these jobs through submit_batch and return the ones sent. `full_only` leaves out
        those that don't fill a workunit yet: a later export may fill it."""
        if max(config.get("pages_per_unit", {}).values(), default=1) > 1:
            by_id = {record["job"]["id"]: record for record in owned.values()}
            units = units_of(config, [by_id[j] for j in to_submit])
            if full_only:
                sizes = {**config["pages_per_unit"], **config.get("unit_pages_now", {})}

                def full(unit):
                    # Against its own queue's size, as units_of splits them.
                    reason = by_id[unit[0]]["job"]["message"].get("reason")
                    return len(unit) >= sizes.get(QUEUE_OF_REASON.get(reason, "ocr-bulk"), 1)

                units = [unit for unit in units if full(unit)]
                to_submit = [job_id for unit in units for job_id in unit]
            if units:
                # Pinned units the scheduler won't send starve the plan (#1687): refuse,
                # after collection, so controller_tick pages and nothing is submitted.
                if "ocr_app_versions" not in snapshot:
                    print(json.dumps({
                        "event": "boinc_batch_pin_unchecked", "schema_version": 1,
                        "app_version_num": config["bundle_app_version"],
                        "message": "the inventory has no ocr_app_versions (a server image from "
                                   "before #1687): units submitted without checking their pin"},
                        sort_keys=True), file=sys.stderr, flush=True)
                by_pin = {}
                for unit in units:
                    by_pin.setdefault(pin_of(config, by_id[unit[0]]), []).append(unit)
                for pin in by_pin:
                    problem = pinned_version_problem(snapshot, pin)
                    require(problem is None, problem or "")
                if set(by_pin) != {config["bundle_app_version"]}:
                    # Jobs of an earlier worker go out pinned to its version, not to the present one.
                    for pin, group in by_pin.items():
                        transport.submit_batch([job for unit in group for job in unit], group, pin=pin)
                    return to_submit
            transport.submit_batch(to_submit, units)
        else:
            transport.submit_batch(to_submit)
        return to_submit

    if (allocating and target and (not held or backlog_open) and not drain and not gold_holds
            and not native_paused and refill_worker is None):
        if free > 0 and not journal_capped:
            if feed:
                settle_messages()
                feed.fill(min(refill, free, journal_room()), selected, owned, now)
                sync_lock_busy = getattr(transport, "sync_lock_busy", False)
                # The fresh claims are allocated now: one another plan's journal is for is passed
                # over and reported, even when nothing else is exported (#1685).
                owned = own(records)
            fresh = [page for page in config["pages"]
                     if page["page"] not in selected and not page.get("other_message")][
                :min(refill, free, journal_room())]
            for page in fresh:
                selected[page["page"]] = now
            persist()

        def retried(page):
            # A deadline retry's claim (#1417) whose job isn't exported yet: the page's journal
            # is still the dead-lettered one it supersedes.
            record = owned.get(page["page"])
            return bool(record and record["stage"] == "failed"
                        and page.get("supersedes") == record["job"]["id"])

        # Never a page any other plan's journal is for, a page claimed this tick included (#1685),
        # unless that journal is an abandoned reservation this plan supersedes (#2146 part 2).
        # Nor a whole reading of a page on the re-read list (#2122), as owned_records.
        read_past = reread_past_jobs(config, records, sibling_deadline_retries)
        foreign = {record["job"]["message"]["page"] for record in records
                   if record["plan"] != config["plan"]
                   and (record["plan"], record["job"]["id"]) not in read_past} - set(superseded)
        export = [page for page in config["pages"] if page["page"] in selected and
                  not page.get("cut_short") and not page.get("other_message") and
                  page["page"] not in foreign and page["page"] not in conflicts and
                  (page["page"] not in owned or retried(page) or
                   (owned[page["page"]]["stage"] == "prepared"
                    and not owned[page["page"]].get("retry")))]
        if journal_capped:
            # No new journals at the soft cap: claimed pages wait for the next tick under it. A
            # claim that gave up on ocr-sync's lock holds no export back: the export does not
            # take that lock (#2729).
            export = []
        if export:
            # Never past the high mark (#2131): an exported page adds at most one journal (a
            # retry adds its own, a bundle one for all its pages), so the pages a tick exports
            # bound the journals it adds by the room left under the mark, counted under the lock.
            export = export[:min(refill, journal_room())]
            # A page left `prepared` is exported again as the job it was: with its own worker.
            by_image = {}
            for page in export:
                left = owned.get(page["page"])
                image = left["job"]["engine"]["image"] if left and left["stage"] == "prepared" else config["image"]
                by_image.setdefault(image, []).append(page)
            # An export step: WIDE_STEP_IDS pages and journals of one image.
            groups = [(image, group) for image, pages in by_image.items() for group in chunks(pages, WIDE_STEP_IDS)]
            for number, (image, group) in enumerate(groups, 1):
                pages = {page["page"] for page in group}
                # Each journal's page, so each execution reads only its own pages' journals. Not
                # another plan's whole reading of a page on the re-read list (#2122): the plan
                # reads past it, and it would count against the step's WIDE_STEP_IDS.
                journals = {record["job"]["id"]: record["job"]["message"]["page"] for record in records
                            if record["job"]["message"]["page"] in pages
                            and not (record["plan"] != config["plan"]
                                     and (record["plan"], record["job"]["id"]) in read_past)}
                require(len(journals) <= WIDE_STEP_IDS,
                        "too many existing journals for selected pages; reconcile history")
                truncated = transport.export(group, journals,
                                             **({"image": image} if image != config["image"] else {}))
                gone = getattr(transport, "export_gone", None)
                if gone and feed:
                    feed.settle_export_gone(gone, selected, owned)
                    export = [page for page in export if page["page"] not in gone]
                if truncated and feed:
                    feed.settle_export_truncated(truncated, selected, now, owned)
                    export = [page for page in export if page["page"] not in truncated]
                if number < len(groups) and not native and getattr(transport, "batch_submit", False):
                    # A long export goes to BOINC group by group, so hosts get the first pages
                    # while the rest are exported. The last group, and what doesn't fill a workunit
                    # before it, go with the submission below, as a tick of one group does.
                    try:
                        read = read_records()
                    except (RuntimeError, ValueError, OSError) as error:
                        # Nothing depends on this read: the submission below has its own, which
                        # still stops the tick on a journal it can't read.
                        print(json.dumps({"event": "boinc_batch_group_submit_skipped", "schema_version": 1,
                                          "plan": config["plan"], "group": number, "groups": len(groups),
                                          "reason": f"{type(error).__name__}: {error}"[:300]},
                                         sort_keys=True), file=sys.stderr, flush=True)
                        continue
                    records = read
                    owned = own(records)
                    ready, _, _ = submittable()
                    sent = submit_batched(ready, full_only=True) if ready else []
                    submitted += len(sent)
                    submitted_jobs.update(sent)
            records = read_records()
            # With this tick's exports, for the archive's --yield-journals-under. The event and the
            # caps above keep the count the room was worked out from.
            state["journal_count"] = len(records)
            owned = own(records)
            if feed:
                skipped = feed.settle_export_skipped(export, records, selected, owned, conflicts)
                export = [page for page in export if page["page"] not in skipped]
            stuck = sorted(page["page"] for page in export if retried(page))
            require(not stuck, f"the deadline retry of {', '.join(stuck)} exported no job of its own; "
                    "reconcile it before the next tick")
        to_submit, candidates, submit_limit = submittable()
        if native:
            # Each unit to one of the plan's hosts with room: its CPUs, at most pages_per_host,
            # less its units not yet settled. Recorded before submission, so a tick that stops
            # in it leaves the choice on record; a reserved job is assigned again each tick.
            targets = state.setdefault("native_targets", {})
            open_jobs = open_units()
            for job_id in [job_id for job_id in targets if job_id not in open_jobs]:
                del targets[job_id]
            # A job still reserved here (this tick's, or one a refused batch left past it) has no
            # unit yet, so takes no host's room; it is assigned again when it is submitted.
            outstanding = {}
            for job_id, host in targets.items():
                if job_id not in candidates:
                    outstanding[host] = outstanding.get(host, 0) + 1
            if room_inventory is not snapshot:
                # Beside other plans (#1836): their units as the inventory taken under the
                # admission lock has them, so two plans never fill one host's room.
                native_others = native_other_units(config, room_inventory, targets)
                native_slots = native_shared_slots(
                    native_spot_slots(config, state, native_room, now, spot_active), native_others, native_from_trust)
                if native_from_trust:
                    # A hold another plan's spot check placed since this tick's inventory.
                    still = set(native_plan_hosts({**config, "native_hosts": NATIVE_HOSTS_FROM_TRUST}, room_inventory,
                                                     getattr(transport, "extra_claim_languages", ())))
                    native_slots = {host: room if host in still else 0 for host, room in native_slots.items()}
            if NATIVE_SPOT_KEY in config and native_others is not None:
                # Room kept for the queued spot replays to the plan's own hosts (#1780): a replay
                # takes a unit of its peer's shared room after this submit (native_replay_room),
                # so a refill that filled the peer first would starve it tick after tick. Each
                # queued replay to an active host counts as a unit already out there, but not one
                # of a page passed over for its journals (#1698), which isn't sent.
                passed = quarantined_jobs(conflicts)
                for job_id, entry in _spot(state).get("pending", {}).items():
                    host = entry.get("target")
                    if job_id not in passed and entry.get("stage") == "queued" and host in native_slots and (
                            spot_active is None or host in spot_active):
                        outstanding[host] = outstanding.get(host, 0) + 1
            admits = None
            if native_from_trust:
                # Each job only to a host admitted for its own page's language: a reserved job
                # restored from a tick with another --claim-language may be one this tick's hosts
                # aren't all admitted for (#1780). Submission would refuse it and pause the plan.
                by_language = native_language_hosts(config, room_inventory)
                languages = {record["job"]["id"]: record["job"]["message"].get("language")
                             for record in owned.values()}
                admits = lambda job_id: by_language.get(languages.get(job_id), set())  # noqa: E731
            units = assign_native_hosts(to_submit, native_slots, outstanding, admits, limit=submit_limit)
            for job_id, _ in units:
                require(job_id not in existing_jobs,
                        f"SQL/journal mismatch for job {job_id}; reconcile existing work before any automatic submission")
            for job_id, host in units:
                targets[job_id] = host
            persist()
            to_submit = [job_id for job_id, _ in units]
            if units:
                lock_retry = False
                try:
                    transport.submit_native(units)
                    if state.pop("native_lock_retry", None) is not None:
                        persist()
                except RuntimeError as error:
                    # Refused by trust at submission, or failed: that job and the ones after it
                    # were not created. The plan pauses with an alert (an uncertain one stops
                    # the next tick before any submission, as for every plan).
                    reason = f"native submission failed ({error})"
                    if isinstance(error, StepLockTimeout):
                        # Only the host's step lock kept it from starting. When the server
                        # provably holds nothing for these jobs, they stay reserved and the next
                        # tick submits them again, up to NATIVE_LOCK_RETRY_LIMIT ticks in a row.
                        tries = (state.get("native_lock_retry") or {}).get("count", 0) + 1
                        if tries <= NATIVE_LOCK_RETRY_LIMIT and native_submit_untouched(
                                transport, [job_id for job_id, _ in units],
                                lambda: now + (time.monotonic() - tick_started)):
                            state["native_lock_retry"] = {"at": int(now), "count": tries,
                                                          "jobs": to_submit[:5]}
                            persist()
                            print(json.dumps({
                                "event": "boinc_native_submit_lock_retry", "schema_version": 1,
                                "plan": config["plan"], "count": tries, "jobs": len(units),
                                "message": "step lock timeout, no workunit or bridge journal "
                                           "for these jobs: submitted again next tick"},
                                sort_keys=True), file=sys.stderr, flush=True)
                            lock_retry = True
                        else:
                            reason += (f"; {tries} step-lock timeouts in a row" if tries > NATIVE_LOCK_RETRY_LIMIT
                                       else "; could not prove that no workunit was created")
                    if not lock_retry:
                        state["native_paused"] = {"at": int(now), "reason": reason, "cause": "submit",
                                                  "jobs": to_submit[:5], "count": len(to_submit)}
                        # All of them, for the check that they are gone (native_submit_pause_gone).
                        state["native_pause_submitted"] = {"at": int(now), "jobs": list(to_submit)}
                        persist()
                        native_paused = state["native_paused"]
                    to_submit = []
        elif hasattr(transport, "submit_batch"):
            submit_batched(to_submit)
        else:
            for job_id in to_submit:
                transport.submit(job_id)
        submitted += len(to_submit)
        submitted_jobs.update(to_submit)

    spot_step = None
    if native and NATIVE_SPOT_KEY in config:
        # After submit, never before it (#1919): the step takes the BOINC host's step lock with a
        # short wait and is skipped for this tick when the lock stays held. What it finds (a
        # mismatch, a failing step, a match) sets the hosts' room from the next tick on. A
        # replay is a workunit like any other: none while draining, none past the global cap,
        # counting the units this tick just submitted, and none while the plan is paused: a
        # failed native submit may have made units `submitted` doesn't count. Comparisons go on.
        spot_cap = max_global_pending if max_global_pending is not None else config.get("max_global_pending")
        # The cap counts the results held back too (retained_backlog), except the ones kept out by
        # a cross-build pair: those are what the replays settle, so counting them would leave a
        # full cap with no room for the reading that lets them go. The units this tick submitted
        # are in it already: their journals are unsettled and not in BOINC's pending snapshot.
        kept_out_now = native_spot_kept_out(config, state)
        retained, reserved = retained_backlog(config, records, owned, selected, room_pending, conflicts)
        spot_retained = max(0, retained + len(reserved)
                            - sum(not settled(record) and record["job"]["id"] in kept_out_now
                                  and record["job"]["id"] not in room_pending for record in records))
        spot_room = 0 if drain or not allocating or state.get("native_paused") else (
            100 if spot_cap is None else spot_cap - room_workunits - spot_retained)
        try:
            # The other plans' units as the inventory the room is counted from has them (the one
            # taken under the admission lock, side by side), against this plan's units as they
            # are now, whether or not this tick submitted any (#1780).
            native_others = native_other_units(config, room_inventory, state.get("native_targets", {}))
            spot_step = native_spot_step(
                config, state, transport, now, submit_room=spot_room, active=spot_active,
                target_room=native_replay_room(config, room_inventory, native_others,
                                               state.get("native_targets", {}), native_from_trust),
                passed_over=quarantined_jobs(conflicts))
        except Exception as error:
            # The tick's submit is done: whatever went wrong here is the spot check's, recorded
            # and alerted on as a failing step, and the tick goes on to report.
            spot = _spot(state)
            spot.pop("lock_busy", None)
            spot["failing"] = {"at": int(now), "reason": f"{type(error).__name__}: {error}"[:500]}
            spot_step = "failed"
        # The state has the pairs (queued) before the store does, so a stop in between loses none.
        persist()
        native_spot_flush_pairs(state, pair_log, now)
        native_spot_flush_pairs(state, resolution_log, now, "resolution_log")
        persist()
        try:
            native_spot_score_low(config, state, loc_text, now)
        except Exception as error:
            # LoC's text is the scoring's, never the tick's: what is queued is scored on a later tick.
            _spot(state)["loc_failing"] = {"at": int(now), "reason": f"{type(error).__name__}: {error}"[:300]}
        else:
            _spot(state).pop("loc_failing", None)
        persist()
        native_slots = native_shared_slots(
            native_spot_slots(config, state, native_room, now, spot_active), native_others, native_from_trust)

    container_step = None
    if not native and CONTAINER_SPOT_KEY in config:
        # After submit, never before it (#1934, as #1919 for native): a short lock wait, skipped
        # for this tick when the lock stays held, and a time budget on what it does when it runs.
        # A replay is a workunit like any other: none while draining or past the global cap,
        # counting the units this tick just submitted. Comparisons go on.
        # Retained work as the pre-submit inventory has it: what this tick submitted was part of it,
        # so it is counted once, and a tick that submitted nothing still counts what waits.
        uncollected, missing = retained_backlog(config, records, owned, selected, room_pending, conflicts)
        room = 0 if drain or not allocating else max(0, global_room(
            cohort_info, room_in_flight + uncollected + len(missing), room_other))
        if config.get("column_cut") and column_cut_version_problem(snapshot, config["column_cut_app_version"]):
            # A replay is a cut job too, and its unit isn't pinned: none while an older worker is
            # loaded (#2122). Comparisons of replays already out go on.
            room = 0
        try:
            container_step = container_spot_step(config, state, transport, now, submit_room=room,
                                                 active=native_spot_active(snapshot),
                                                 passed_over=quarantined_jobs(conflicts))
        except Exception as error:
            # Whatever went wrong here is the spot check's, recorded and alerted on as a failing
            # step; the tick, whose submit is done, goes on to report.
            spot = _cspot(state)
            spot.pop("lock_busy", None)
            spot["failing"] = {"at": int(now), "reason": f"{type(error).__name__}: {error}"[:500]}
            container_step = "failed"
        persist()
    if admission is not None:
        admission.release()

    def save_refilling(going_on):
        """Whether the next tick goes on refilling, from the journals as they are now."""
        post_uncollected_not_pending = sum(
            not settled(record) and record["job"]["id"] not in pending_jobs
            for record in (owned.values() if native else records)
        )
        blocked = {page["page"] for page in config["pages"] if page.get("other_message")}
        post_missing = sum(page not in owned and page not in conflicts and page not in blocked
                           for page in selected)
        post_cohort_pending = ocr_in_flight + post_uncollected_not_pending + post_missing
        state["refilling"] = going_on and high_target != 0 and post_cohort_pending < high_target

    save_refilling(refilling)
    # Jobs whose spool in the inventory is no longer their result: a page put back to reserved
    # after its bundle failed (#1059) and submitted again by this tick. Not one whose own spool
    # holds the terminal marker: a submit of an exact-only job (#2600) makes no workunit, and only
    # a collect of that marker settles it.
    resubmitted = {job_id for job_id in submitted_jobs
                   if not server.get(job_id, {}).get("spool_failed")}

    if refill_first:
        # The collect put off above, with the admission lock released. If it fails part way, the
        # count above still holds what it published, so the next tick decides from its own count
        # and the refilling this tick came in with.
        del state["refill_first"]
        state["refilling"] = high_target != 0 and (refilling or was_refilling)
        persist()
        to_collect = [(job_id, spool) for job_id, spool in put_off if job_id not in resubmitted]
        if sync_lock_busy and collect_budget_secs is not None:
            run_collect(min(collect_budget_secs, SYNC_BUSY_COLLECT_SECONDS))
        else:
            run_collect()
        if CONTAINER_SPOT_KEY in config:
            container_spot_draw(config, state, persist, now, owned, server, [j for j, _ in to_collect])
        settle_failed(owned)
        # What this collect published no longer counts. If only that work had this tick at its high
        # mark, the refill it came in with goes on, as it would have with the collect first.
        save_refilling(refilling or was_refilling)
        held = sum(not settled(record) and record["job"]["id"] not in resubmitted
                   and bool(server.get(record["job"]["id"], {}).get("spool")) for record in owned.values())

    global_block = global_cap_reason(cohort_info, global_pending, budgeted_other)
    if drain:
        backpressure = True
        backpressure_reason = "draining"
    elif journal_capped:
        backpressure = True
        backpressure_reason = "journal_soft_cap"
    elif native_paused:
        backpressure = True
        backpressure_reason = "native_paused"
    elif held > 0 and not backlog_open:
        backpressure = True
        backpressure_reason = "collection_backlog"
    elif gold_holds:
        backpressure = True
        backpressure_reason = "gold_tick"
    elif target == 0:
        backpressure = True
        backpressure_reason = "no_native_hosts" if native else "no_active_hosts"
    elif cohort_mode and global_block:
        backpressure = True
        backpressure_reason = global_block
    elif pending >= target:
        backpressure = True
        backpressure_reason = "cohort_high_watermark"
    elif not refilling:
        backpressure = True
        backpressure_reason = "cohort_hysteresis"
    elif global_block:
        backpressure = True
        backpressure_reason = global_block
    else:
        backpressure = False
        backpressure_reason = None

    zero_work_requests = max(
        (status or {}).get("zero_work_requests", 0),
        parse_zero_work_replies(
            snapshot.get("zero_work_requests")
            if "zero_work_requests" in snapshot
            else snapshot.get("no_tasks_sent", snapshot.get("zero_work_hosts", snapshot.get("scheduler_log")))
        ),
        parse_zero_work_replies(getattr(transport, "zero_work_requests", None)),
        parse_zero_work_replies(getattr(transport, "scheduler_log", None)),
    )
    effective_unsent = ocr_unsent if has_ocr_attribution else global_in_flight
    cohort_queue_empty_or_low = (effective_unsent == 0 or cohort_pending <= low_target)
    starvation_alert = bool(
        cohort_queue_empty_or_low and (active_hosts > 0 or zero_work_requests > 0)
    )
    alerts = [{
        "code": "zero_work_starvation" if zero_work_requests > 0 else "cohort_starvation",
        "app": ocr_app,
        "cohort": cohort_info["cohort"],
        "active_hosts": active_hosts,
        "unsent": effective_unsent,
        "in_progress": ocr_in_progress,
        "in_progress_by_platform": native_platforms,
        "runnable_pending": cohort_pending,
        "low_watermark": low_target,
        "high_watermark": high_target,
        "other_app_pending": other_pending,
        "other_app_pending_results": other_app_pending_results,
        "zero_work_requests": zero_work_requests,
        "refilled": submitted,
        "blocked_by": backpressure_reason,
    }] if starvation_alert else []
    # A page whose work another plan has published or keeps under a held scope is passed over
    # without an alert: nothing is wrong (its returning queue message was claimed again).
    disputed = sorted(page for page, entry in conflicts.items() if not entry["settled_elsewhere"])
    faulty = [page for page in disputed if conflicts[page].get("fault")]
    between_plans = [page for page in disputed if page not in faulty]
    if between_plans:
        alerts.append({"code": "ownership_conflict", "pages": len(between_plans),
                       "first": [{"page": page, "other_plans": conflicts[page]["plans"]}
                                 for page in between_plans[:5]]})
    if faulty:
        alerts.append({"code": "journal_fault", "pages": len(faulty),
                       "first": [{"page": page, "fault": conflicts[page]["fault"]} for page in faulty[:5]]})
    lasting = lasting_claim_conflicts(state, now, int(config.get("lease_hours") or 24))
    if lasting:
        alerts.append({"code": "claim_conflict", "pages": lasting})
    # Failed for good and not dead-lettered: the step failed for the job, or the tick had no tries left.
    # A job known to have failed stays reported when another plan's journal of its page shows up, though
    # it is no longer tried: the page is then an operator's to reconcile.
    known = {page: entry["own"] for page, entry in conflicts.items() if entry["own"] is not None
             and entry["own"]["job"]["id"] in {*state.get("dead_letter_failures", {}),
                                               *state.get("dead_letter_deferred", ())}}
    unlettered = sorted((record["job"]["id"], page) for page, record in {**known, **owned}.items()
                        if record["stage"] == "failed" and record["job"]["id"] not in state.get("dead_lettered", {}))
    if unlettered:
        alerts.append({"code": "dead_letter_failed", "pages": len(unlettered),
                       "first": [{"page": page, "job": job_id} for job_id, page in unlettered[:5]]})
    if native_paused:
        alerts.append({"code": "native_paused", "app": NATIVE_APP_NAME, **native_paused,
                       "message": "native OCR paused; inspect the held results, then --resume-native"})
    for clear in native_pause_clears_owed:
        alerts.append({"code": "native_pause_cleared", "app": NATIVE_APP_NAME, **clear,
                       "message": ("native OCR submission pause cleared by the tick: no job of the failed "
                                   "submission is left on the server or in the hand-off container"
                                   if clear.get("gone") else
                                   "native OCR pause cleared by the tick: its collect ran clean and "
                                   "left nothing unpublished or kept")})
    alerts += native_spot_alerts(config, state)
    alerts += container_spot_alerts(config, state, now)
    for run in gold_runs:
        for step, outcome in run["steps"].items():
            if outcome not in ("ok", GOLD_SKIPPED_AT_CAP):
                alerts.append({"code": "gold_onboarding_failed", "scope": run["scope"], "step": step,
                               "error": outcome})
    held_count, oldest_held = held_results(state, {
        record["job"]["id"] for record in owned.values() if not settled(record)
        and record["job"]["id"] not in resubmitted and server.get(record["job"]["id"], {}).get("spool")}, now)
    scope_held = sum(kept_by_policy(record) for record in owned.values())

    # A passed-over page's own published journal still counts, or newly_published would count
    # it twice once the conflict is reconciled.
    published = sum(record["stage"] == "published" for record in owned.values()) + published_passed_over(conflicts)
    previous = state.get("published", 0)
    started = state.setdefault("started_at", now)
    state["published"] = published
    persist()
    event = {
        "event": "boinc_batch_tick", "schema_version": 1, "at": int(now), "plan": config["plan"],
        "draining": drain,
        "active_hosts": active_hosts, "target_pending": target,
        "observed_pending": pending, "selected": len(selected), "published": published,
        "collection_backlog": held,
        "collection_held": held_count,
        "oldest_held_seconds": oldest_held,
        "scope_held": scope_held,
        "scope_held_archived": len(state.get("archived_held", {})),
        "scope_held_elsewhere": len(elsewhere_held),
        "ownership_conflicts": len(disputed) + lasting,
        "claim_conflicts": lasting,
        # Part of ownership_conflicts, which the monitor reads: pages passed over for a fault in
        # this plan's own journals of them (#1698).
        "journal_faults": len(faulty),
        "dead_letters_failed": len(unlettered),
        "settled_elsewhere": len(conflicts) - len(disputed),
        "superseded_reservations": len(superseded),
        "stood_down": sum(1 for entry in conflicts.values() if entry.get("stood_down")),
        "gold_onboarding": gold_runs,
        "newly_published": max(0, published - previous),
        "pages_per_hour": round(published * 3600 / max(1, now - started), 3),
        "oldest_pending_seconds": int(max((now - at for page, at in selected.items()
                                          if page not in owned or not settled(owned[page])),
                                         default=0)),
        "backpressure": backpressure,
        "backpressure_reason": backpressure_reason,
        "journals": journal_count,
        "journal_high": journal_high,
        "journal_low": journal_low,
        "journal_soft_cap": journal_capped,
        "refill_cap": refill,
        "gold_refilled": bool(gold_ran and not gold_holds and submitted),
        "low_watermark": low_target,
        "high_watermark": high_target,
        "cohort_pending": cohort_pending,
        "other_app_pending": other_pending,
        "global_pending": global_pending,
        "global_pending_counted": global_pending_counted,
        "other_app_workunits": other_workunits,
        "assigned_no_result": stale_assigned,
        "cohort_pending_results": cohort_pending_results,
        "other_app_pending_results": other_app_pending_results,
        "global_pending_results": global_pending_results,
        "max_global_pending": global_cap,
        "other_app_budget": cohort_info["other_app_budget"],
        "global_hard_cap": cohort_info["global_hard_cap"],
        "cohort": {
            "name": cohort_info["cohort"],
            "app": ocr_app,
            "platform": cohort_info["platform"],
            "resource": cohort_info["resource"],
            "active_hosts": active_hosts,
            "unsent": effective_unsent,
            "in_progress": ocr_in_progress,
            # A native plan's: every platform's usnm_ocr_native results in progress (#1971).
            "in_progress_by_platform": native_platforms,
            "runnable_pending": cohort_pending,
            "low_watermark": low_target,
            "high_watermark": high_target,
            "refilling": bool(state.get("refilling", False)),
        },
        "zero_work_requests": zero_work_requests,
        "starvation_alert": starvation_alert,
        "alerts": alerts,
    }
    if refill_first_under is not None:
        event["refill_first"] = refill_first
    if native:
        targets = state.get("native_targets", {})
        event["native"] = {
            "hosts": config["native_hosts"],
            "from_trust_list": native_from_trust,
            "slots": {str(host): n for host, n in native_slots.items()},
            # Every other native plan's units on each of this plan's hosts (#1780), or None from
            # an inventory without the count.
            "other_units": None if native_others is None else {
                str(host): native_others.get(host, 0) for host in config["native_hosts"]},
            "outstanding": {str(host): sum(h == host for h in targets.values()) for host in config["native_hosts"]},
            "paused": native_paused,
            "pause_cleared": native_pause_cleared,
        }
        if NATIVE_SPOT_KEY in config:
            event["native"]["spot_check"] = native_spot_summary(config, state, native_room, now, spot_active,
                                                                spot_step)
    if not native and CONTAINER_SPOT_KEY in config:
        event["spot_check"] = container_spot_summary(config, state, container_step)
    if admission is not None:
        # Whether this tick held the admission lock (#1836); without it, it claimed, exported,
        # submitted and replayed nothing.
        event["admission"] = {"held": admitted, "waited_seconds": round(admission.waited, 1),
                              "extra_workunits": admission_extra}
    return with_timings(event, transport)


def acknowledge_native_pause_clear(state, event, persist):
    """Drop the owed pause-clear alerts (#1961) that a summary now out has carried, and only
    those: a clear the summary has no alert for stays owed. main() calls this after the
    controller lock is released and the summary line is written and flushed: a tick whose release
    or output fails keeps the queue, so its failure line and the next tick's summary still say
    which pauses were cleared. The summary is already out here, so a state file that can't be
    written is a warning and not a failed tick: the queue stays on disk and the next tick's
    summary carries the alerts once more."""
    owed = owed_native_pause_clears(state)
    if not owed:
        return
    carried = [alert for alert in event.get("alerts", []) if alert.get("code") == "native_pause_cleared"]
    left = [clear for clear in owed
            if not any(all(key in alert and alert[key] == value for key, value in clear.items())
                       for alert in carried)]
    if len(left) == len(owed):
        return
    before = state["native_pause_clear_pending"]
    if left:
        state["native_pause_clear_pending"] = left
    else:
        del state["native_pause_clear_pending"]
    try:
        persist()
    except OSError:
        state["native_pause_clear_pending"] = before
        print("warning: the pause-clear alert could not be marked as sent; the next tick repeats it",
              file=sys.stderr)


def main(argv=None):
    """Run one tick. SIGTERM stops it the way Ctrl-C does, with the controller lock released, a
    failure line on stderr and the exit status a killed process has (128 + 15)."""
    global MAX_JOBS
    journals = MAX_JOBS  # --max-journals sets it for this run only
    try:
        with terminated_on_sigterm():
            return run_main(argv)
    except Terminated:
        # Outside run_main's own report (while the arguments were read, or while a failure line
        # was being written): there is no state to report from here.
        print(json.dumps(failure_event(TERMINATED_MESSAGE, None, None)), file=sys.stderr)
        return 128 + signal.SIGTERM
    finally:
        MAX_JOBS = journals


TERMINATED_MESSAGE = "terminated by SIGTERM"


class DeadLettersLeft(RuntimeError):
    """A tick that did its work, its line printed, but left failed jobs without their dead letter."""


def failure_event(message, state, timings):
    """The `boinc_batch_failure` line of a tick that stops, for a failed step and for SIGTERM
    alike, with what the state says is still owed."""
    failure = {"event": "boinc_batch_failure", "schema_version": 1,
               "at": int(time.time()), "error": message}
    if timings is not None:
        # How far the tick got, and what that cost, before it failed.
        failure["timings"] = timings.summary()
    if isinstance(state, dict) and isinstance(state.get("held_since"), dict):
        # A tick that stops at a held result still says how many are held and for how long,
        # and what the last gold onboarding runs did (#901).
        now = time.time()
        held = state["held_since"]
        failure["collection_held"] = len(held)
        failure["oldest_held_seconds"] = int(max((now - at for at in held.values()), default=0))
        failure["gold_onboarding"] = state.get("gold_onboarding", {})
    if isinstance(state, dict) and owed_native_pause_clears(state):
        # A tick cleared a native pause and none has got its summary out since (#1961): every
        # clear still owed is said here, and alerted by the next tick that finishes.
        failure["native_pause_cleared"] = owed_native_pause_clears(state)
    return failure


def run_main(argv=None):
    global MAX_JOBS
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--state-dir", required=True, type=Path)
    parser.add_argument("--apply", action="store_true",
                        help="mutate the explicitly allocated feed; requires serialized operator approval")
    parser.add_argument("--drain", action="store_true",
                        help="collect existing results without selecting, exporting or submitting work")
    parser.add_argument("--low-watermark", type=int, default=None,
                        help="runnable cohort low watermark at or below which refill begins")
    parser.add_argument("--high-watermark", type=int, default=None,
                        help="runnable cohort high watermark target for refill")
    parser.add_argument("--max-global-pending", type=int, default=None,
                        help="global safety cap on total unassimilated work across all BOINC apps")
    parser.add_argument("--refill-cap", type=int, default=None,
                        help=f"claim, export and submit this many pages a tick (1-{MAX_TICK_PAGES}, in steps of at most 100; "
                             "default batch_size, and above it too without an allocation change); collection takes at "
                             "least as many, and at least batch_size (#1447)")
    parser.add_argument("--gold-refill-when-empty", action="store_true",
                        help="refill on a gold tick too while BOINC has none of the plan's app unsent "
                             "(per-app server status needed), or with --refill-first-under N while it "
                             "has fewer than N; a gold tick otherwise only collects")
    parser.add_argument("--backlog-refill-when-empty", action="store_true",
                        help="refill although results wait to be collected while BOINC has none of the "
                             "plan's app unsent (per-app server status needed); otherwise a tick with "
                             "uncollected results only collects")
    parser.add_argument("--backlog-refill-under", type=int, default=None, metavar="N",
                        help="refill although results wait to be collected while at most N of the plan's "
                             f"wait after the tick's collect (1-{MAX_JOBS}), whatever BOINC has unsent; "
                             "more than N waiting still stops the refill, unless --backlog-refill-when-empty "
                             "opens it")
    parser.add_argument("--refill-first-under", type=int, default=None, metavar="N",
                        help="while BOINC has fewer than N of the plan's app unsent, refill before "
                             f"collecting instead of after (1-{MAX_JOBS}; per-app server status needed; "
                             "container OCR plans; off by default)")
    parser.add_argument("--collect-budget-secs", type=int, default=None, metavar="S",
                        help="start no further group of 100 jobs once a tick's collect has run S seconds "
                             f"(1-{MAX_COLLECT_BUDGET_SECS}); the next tick takes the rest. Needs "
                             "--batch-spool-out and --batch-collect; container OCR plans; off by default")
    parser.add_argument("--journal-high-mark", type=int, default=None, metavar="N",
                        help=f"stop claiming and exporting new pages at N dispatch journals (default "
                             f"{JOURNAL_HIGH_PERCENT}%% of {MAX_JOBS}, where read-journals fails); collect, "
                             "publish, renew, gold and submit go on (#2131)")
    parser.add_argument("--journal-low-mark", type=int, default=None, metavar="N",
                        help=f"after the high mark, resume below N dispatch journals (default {JOURNAL_LOW_PERCENT}%% of {MAX_JOBS})")
    parser.add_argument("--max-journals", type=int, default=None, metavar="N",
                        help=f"the most dispatch journals (one a page), claims and pending pages a tick "
                             f"accepts, and the most max_pending and the watermarks may be (default "
                             f"USNM_MAX_JOURNALS, else {DEFAULT_MAX_JOBS}; at most {MAX_JOURNALS_CEILING}). The "
                             f"journal soft cap's default marks follow it; set the bridge's USNM_MAX_JOURNALS to match")
    parser.add_argument("--other-app-budget", type=int, default=None,
                        help="count at most this many of other apps' unassimilated workunits toward "
                             "--max-global-pending (needed, and above it), and hold all apps' work to the "
                             f"feeder's {FEEDER_SHMEM_SLOTS} slots (#1474); needs the server's per-app "
                             "inventory counts to take effect")
    parser.add_argument("--global-hard-cap", type=int, default=None,
                        help="with --other-app-budget: hold all apps' unassimilated workunits, counted in "
                             f"full, to this many and not to the feeder's {FEEDER_SHMEM_SLOTS} slots "
                             f"({FEEDER_SHMEM_SLOTS} to {MAX_GLOBAL_PENDING}); work past the slots waits in the "
                             "database until the feeder reaches it")
    parser.add_argument("--server-status-url", default=None,
                        help="optional https server_status.php?xml=1 URL for per-app queue counts")
    parser.add_argument("--server-status-file", type=Path, default=None,
                        help="optional local file with server_status.php?xml=1 or structured status")
    parser.add_argument("--batch-submit", action="store_true",
                        help="submit a tick's jobs in one bridge execution (needs a bridge image whose submit-remote takes JOB_IDS)")
    parser.add_argument("--batch-spool-out", action="store_true",
                        help="spool out a tick's results in one bridge execution (needs spool-out with HANDOFF_SPOOLS)")
    parser.add_argument("--batch-collect", action="store_true",
                        help="collect a tick's results in one hand-off execution (needs a hand-off image whose collect takes JOB_IDS)")
    parser.add_argument("--collect-parallel", type=int, default=1,
                        help=f"with --batch-collect, collect up to this many jobs at once (1 to {MAX_COLLECT_PARALLEL}, "
                             "default 1; needs a hand-off image whose collect takes COLLECT_PARALLEL, #1447)")
    parser.add_argument("--collect-group-jobs", type=int,
                        help=f"with --batch-collect, fetch and collect this many jobs together, each group one "
                             f"collect process and one ledger load (COLLECT_GROUP_JOBS, 1 to {MAX_COLLECT_GROUP_JOBS}; "
                             "default: the hand-off script's, 10)")
    parser.add_argument("--dead-letter-failed", action="store_true",
                        help="send a queue-fed page whose BOINC workunit failed for good to ocr-deadletter and go on "
                             "(#1154; needs the hand-off identity's sender role on ocr-deadletter); without it such a "
                             "page stops the tick")
    parser.add_argument("--skip-truncated-scans", action="store_true",
                        help="check each claimed page's JP2 headers before its scan is pushed, and send one LoC "
                             "holds cut short to ocr-deadletter, never to OCR (#1457; needs push-boinc-scan.sh "
                             "--skip-truncated and a hand-off image whose dead-letter step takes "
                             "SOURCE_TRUNCATED_DOCS)")
    parser.add_argument("--batch-export", action="store_true",
                        help="export a tick's pages from all their batches in one hand-off execution "
                             "(needs a hand-off image whose export takes HANDOFF_BATCHES)")
    parser.add_argument("--export-together", action="store_true",
                        help="with --batch-export on a queue plan: one export run for all of an execution's "
                             f"batches, up to {EXPORT_TOGETHER_BATCHES}, not one run per batch (#2387; needs a "
                             "hand-off image and host usnm-boinc-step that take EXPORT_TOGETHER)")
    parser.add_argument("--check-state-dir", action="append", default=[], type=Path, metavar="DIR",
                        help="another plan's state directory, read only: pages it archived as held "
                             "(archived_held) are kept hidden here and their jobs settled as held, "
                             "as for this plan's own (needed when the plans share a worker); repeat")
    parser.add_argument("--archive-dir", type=Path, metavar="DIR",
                        help="the history archive held-archive.sh writes, read only: a reserved first attempt "
                             "whose job id BOINC already has, with no bridge journal, is settled and never "
                             "submitted when a complete batch there holds that job published")
    parser.add_argument("--claim-language", action="append", default=[], metavar="LANG",
                        help="claim pages in this source language too, beside the configuration's "
                             "claim_languages, without changing the allocation digest; repeat for more. "
                             "Use it for a language whose scope trust.json holds or trusts")
    parser.add_argument("--skip-claim-language", action="append", default=[], metavar="LANG",
                        help="stop claiming new pages in this language of the configuration's claim_languages "
                             "(or --claim-language), without changing the allocation digest; repeat for more. "
                             "Pages already claimed in it go on as before")
    parser.add_argument("--resume-native", action="store_true",
                        help=f"a {NATIVE_APP_NAME} plan paused on a native result it could not publish, or "
                             "a refused submission (#1780): clear the pause and go on, collecting the "
                             "results it keeps under a hold once more (#1993); a result still held "
                             "pauses it again")
    parser.add_argument("--release-native-spot-hold", type=int, metavar="HOST",
                        help="a native plan with native_spot_check: release HOST's spot-check hold after "
                             "looking at its mismatch record (#1863), with --note; release its trust.json "
                             "hold on the BOINC host too (usnm-boinc host-trust release-hold)")
    parser.add_argument("--release-native-spot-page", action="append", metavar="JOB",
                        help="a native plan with native_spot_check: let through a kept-out page the third "
                             "reading settled (first_wins, rejected or unresolved) after a review of its "
                             "readings, with --note; its original result is collected. Repeat for more jobs")
    parser.add_argument("--release-container-spot-hold", type=int, metavar="HOST",
                        help=f"a {OCR_APP_NAME} plan with spot_check: release HOST's spot-check hold after "
                             "looking at its mismatch record (#1934), with --note; release its trust.json "
                             "hold on the BOINC host too (usnm-boinc host-trust release-hold)")
    parser.add_argument("--note", help="what was looked at, for --release-native-spot-hold, "
                                       "--release-native-spot-page and --release-container-spot-hold")
    parser.add_argument("--step-lock-wait-secs", type=int, default=0, metavar="SECONDS",
                        help="how long submit-remote and the gold steps wait for the BOINC host's step lock "
                             f"(0 to {MAX_STEP_LOCK_WAIT_SECS}; default 0: the host's own wait). Sent to "
                             "usnm-boinc-step as --lock-wait-secs, so install a launcher that takes it first")
    parser.add_argument("--renew-batch", type=int, metavar="CLAIMS",
                        help=f"held claims one renew step takes ({STEP_IDS} to {MAX_RENEW_BATCH}; default "
                             f"{RENEW_BATCH}). Above {STEP_IDS} the BOINC host's server image must take as many "
                             "first, or every renewal fails")
    parser.add_argument("--rest-journals", action="store_true",
                        help="list and fetch journals over the storage REST API with az's token")
    parser.add_argument("--local-lock", action="store_true",
                        help="hold the controller lock as an expiring record on the BOINC host (30 s heartbeat, "
                             "5 min TTL) through step_command, and fence the mutating hand-off steps with it (#1367)")
    parser.add_argument("--ssh-reads", action="store_true",
                        help="read the hand-off inventory, journals and objects from the BOINC host through "
                             "step_command read steps instead of a local directory; needs --local-lock (#1367)")
    parser.add_argument("--plan-scope", action="store_true",
                        help="tick beside other plans (#1836): this plan's own controller lease and reports "
                             "(scheduler/plans/<plan>/) and PLAN_SCOPE on its BOINC host steps; needs "
                             "--admission-lock and a step runner that takes PLAN_SCOPE")
    parser.add_argument("--admission-lock", type=Path, metavar="FILE",
                        help="with --plan-scope: the controller host's lock every plan holds, one at a time, "
                             "for gold and from publishing held pages through claims, exports, submits and "
                             "spot replays (#1836)")
    parser.add_argument("--admission-wait-secs", type=int, default=DEFAULT_ADMISSION_WAIT_SECS, metavar="SECONDS",
                        help="how long to wait for --admission-lock before this tick claims, exports, submits "
                             f"and replays nothing (0 to {MAX_ADMISSION_WAIT_SECS}; default "
                             f"{DEFAULT_ADMISSION_WAIT_SECS})")
    parser.add_argument("--admission-priority-plan", action="append", default=[], metavar="PLAN",
                        help="with --plan-scope: a plan that other plans yield --admission-lock to while it "
                             "waits (repeatable). Without it, the plans for app usnm_ocr (the main queue "
                             "feed) have priority and the native plans don't")
    parser.add_argument("--refill-worker", type=Path, metavar="FILE",
                        help="with --plan-scope: usnm-controller claims, exports and submits for this plan and "
                             "names its claims in FILE; the tick takes them into its state, refills nothing and "
                             "does the rest. To take the refill back, stop the worker and drop the flag")
    parser.add_argument("--collect-worker", action="store_true",
                        help="with --plan-scope, --batch-spool-out, --batch-collect and --ssh-reads: usnm-controller "
                             "collects this plan's results; the tick collects none and does the rest. To take the "
                             "collection back, stop the worker and drop the flag")
    parser.add_argument("--onprem-handoff", action="append", choices=sorted(ONPREM_HANDOFF), default=[],
                        help="run this hand-off step (claim, with its release, or collect) on the on-prem BOINC "
                             "host through step_command instead of the Azure hand-off job; repeat for both (#967)")
    args = parser.parse_args(argv)
    if args.collect_worker:
        # The worker reads the same flags and knows only their full names.
        parser.allow_abbrev = False
        args = parser.parse_args(argv)
    timings = None
    state = None
    try:
        if args.max_journals is not None:
            require(MIN_MAX_JOURNALS <= args.max_journals <= MAX_JOURNALS_CEILING,
                    f"--max-journals is {MIN_MAX_JOURNALS} to {MAX_JOURNALS_CEILING}")
            MAX_JOBS = args.max_journals
        config = load_config(args.config)
        if args.low_watermark is not None or args.high_watermark is not None:
            _validate_cohort_spec({
                k: v for k, v in (
                    ("low_watermark", args.low_watermark),
                    ("high_watermark", args.high_watermark or config.get("high_watermark")),
                ) if v is not None
            })
        if args.max_global_pending is not None:
            require(1 <= args.max_global_pending <= MAX_GLOBAL_PENDING, "invalid max_global_pending")
        if args.refill_cap is not None:
            require(1 <= args.refill_cap <= MAX_TICK_PAGES, "invalid --refill-cap")
            require(config.get("app") != SURYA_APP_NAME, "--refill-cap is for OCR plans")
        if args.other_app_budget is not None:
            require(config.get("app") != SURYA_APP_NAME, "--other-app-budget is for OCR plans")
            # As the tick checks it, so a dry run catches it: below a cap set explicitly.
            cap = (args.max_global_pending if args.max_global_pending is not None
                   else config.get("max_global_pending"))
            require(cap is not None and 0 <= args.other_app_budget
                    < min(cap, validate_global_hard_cap(args.global_hard_cap)),
                    "invalid other_app_budget")
        if args.backlog_refill_under is not None:
            # Here as well as in tick: a dry run returns, and --local-lock takes the lock, before tick.
            require(config.get("app") != SURYA_APP_NAME, "--backlog-refill-under is for OCR plans")
            require(1 <= args.backlog_refill_under <= MAX_JOBS, f"--backlog-refill-under is 1 to {MAX_JOBS}")
        validate_refill_first(config, args.refill_first_under, args.collect_budget_secs)
        require(args.collect_budget_secs is None or (args.batch_spool_out and args.batch_collect),
                COLLECT_BUDGET_NEEDS)
        if args.global_hard_cap is not None:
            require(config.get("app") != SURYA_APP_NAME, "--global-hard-cap is for OCR plans")
            require(args.other_app_budget is not None, "--global-hard-cap needs --other-app-budget")
            validate_global_hard_cap(args.global_hard_cap)
        if args.server_status_url is not None:
            _validate_status_url(args.server_status_url)
        if args.claim_language:
            require(config.get("source") == "queue" and config.get("claim_languages"),
                    "--claim-language needs a queue plan with claim_languages")
            require(len(set(args.claim_language)) == len(args.claim_language)
                    and not set(args.claim_language) & set(config["claim_languages"])
                    and all(re.fullmatch(r"[a-z]{3}", l) for l in args.claim_language),
                    "--claim-language adds new three-letter codes to the configuration's claim_languages")
        if args.skip_claim_language:
            listed = set(config.get("claim_languages") or ()) | set(args.claim_language)
            require(config.get("source") == "queue" and config.get("claim_languages")
                    and config.get("app") != NATIVE_APP_NAME
                    and len(set(args.skip_claim_language)) == len(args.skip_claim_language)
                    and set(args.skip_claim_language) <= listed and listed - set(args.skip_claim_language),
                    "--skip-claim-language names languages a queue plan (not a native one) claims, leaving at least one")
        require(not args.resume_native or config.get("app") == NATIVE_APP_NAME,
                f"--resume-native is for {NATIVE_APP_NAME} plans")
        require(1 <= args.collect_parallel <= MAX_COLLECT_PARALLEL, "invalid --collect-parallel")
        journal_high, journal_low = journal_marks(args.journal_high_mark, args.journal_low_mark)
        require(0 < journal_low < journal_high <= MAX_JOBS,
                f"--journal-low-mark and --journal-high-mark need 0 < low < high <= {MAX_JOBS}")
        refill = config.get("batch_size", 0) if args.refill_cap is None else args.refill_cap
        require(refill <= max(MARGIN_TICK_PAGES, MAX_JOBS - journal_high),
                f"a refill above {MARGIN_TICK_PAGES} pages needs as many journals between the high mark and "
                "--max-journals")
        require(args.collect_parallel == 1 or args.batch_collect, "--collect-parallel needs --batch-collect")
        require(args.collect_group_jobs is None or 1 <= args.collect_group_jobs <= MAX_COLLECT_GROUP_JOBS,
                "invalid --collect-group-jobs")
        require(args.renew_batch is None or STEP_IDS <= args.renew_batch <= MAX_RENEW_BATCH, "invalid --renew-batch")
        require(args.collect_group_jobs is None or args.batch_collect, "--collect-group-jobs needs --batch-collect")
        require(not args.export_together or (args.batch_export and config.get("source") == "queue"),
                "--export-together needs --batch-export and a queue plan")
        surya = config.get("app") == SURYA_APP_NAME
        require(not args.local_lock or (config.get("step_command") and not surya
                                        and set(args.onprem_handoff) == set(ONPREM_HANDOFF)),
                "--local-lock needs a hand-off plan with step_command and --onprem-handoff claim, collect and export")
        require(not args.local_lock or "handoff_root" in config or args.ssh_reads,
                "--local-lock is for a plan with a local handoff_root or --ssh-reads, not one backed by Azure")
        require(not args.ssh_reads or (args.local_lock and not surya),
                "--ssh-reads needs --local-lock and a hand-off plan")
        require(not args.onprem_handoff or (config.get("step_command") and not surya),
                "--onprem-handoff needs a hand-off plan with step_command")
        require(args.plan_scope == (args.admission_lock is not None),
                "--plan-scope and --admission-lock go together")
        require(0 <= args.admission_wait_secs <= MAX_ADMISSION_WAIT_SECS, "invalid --admission-wait-secs")
        require(args.refill_worker is None or (
            args.plan_scope and args.refill_worker.is_absolute() and config.get("source") == "queue"
            and config.get("app", OCR_APP_NAME) == OCR_APP_NAME),
            f"--refill-worker is an absolute path, for queue-fed {OCR_APP_NAME} plans with --plan-scope")
        require(not args.collect_worker or (
            args.plan_scope and args.batch_spool_out and args.batch_collect and args.ssh_reads
            and config.get("source") == "queue" and config.get("app", OCR_APP_NAME) == OCR_APP_NAME
            and not collect_worker_refuses(config)),
            f"--collect-worker is for queue-fed {OCR_APP_NAME} plans with --plan-scope, --batch-spool-out, "
            f"--batch-collect and --ssh-reads, and with none of {', '.join(COLLECT_WORKER_REFUSES)}")
        require(not args.collect_worker or len(config["plan"]) + len("-collect") <= 63,
                "--collect-worker needs a plan name of at most 55 characters")
        # The worker has the plan's flags and not the tick's environment.
        require(not args.collect_worker or args.max_journals is not None or MAX_JOBS == DEFAULT_MAX_JOBS,
                "--collect-worker needs --max-journals in the plan's flags in place of USNM_MAX_JOURNALS")
        if not args.apply and surya:
            # What-if: the steps a tick would run when the queue is empty, with the largest
            # SURYA_MAX the submit step can get. Nothing is read or run.
            high = args.high_watermark or config["high_watermark"]
            print(json.dumps({
                "event": "boinc_surya_plan", "apply": False, "plan": config["plan"],
                "app": SURYA_APP_NAME, "draining": args.drain, "config_sha256": digest(config),
                "low_watermark": (config["low_watermark"] if args.low_watermark is None
                                  else args.low_watermark),
                "high_watermark": high,
                "steps_if_at_or_below_low_watermark": [
                    {"step": step, "vars": variables} for step, variables in surya_steps(config, high)],
            }))
            return 0
        if not args.apply:
            plan_event = {
                "event": "boinc_batch_plan", "apply": False, "plan": config["plan"],
                "source": config.get("source", "pages"),
                "draining": args.drain,
                "allocated_pages": len(config["pages"]),
                "max_pending": config["max_pending"], "config_sha256": digest(config),
                "onprem_handoff": sorted(set(args.onprem_handoff)),
                "local_lock": args.local_lock, "ssh_reads": args.ssh_reads,
                "plan_scope": args.plan_scope,
                "refill_worker": args.refill_worker is not None,
                "collect_worker": args.collect_worker,
                "batch_size": config["batch_size"],
                "refill_cap": config["batch_size"] if args.refill_cap is None else args.refill_cap,
            }
            if args.low_watermark is not None or "low_watermark" in config:
                plan_event["low_watermark"] = (args.low_watermark if args.low_watermark is not None
                                               else config["low_watermark"])
            if args.high_watermark is not None or "high_watermark" in config:
                plan_event["high_watermark"] = (args.high_watermark if args.high_watermark is not None
                                                else config["high_watermark"])
            if args.max_global_pending is not None or "max_global_pending" in config:
                plan_event["max_global_pending"] = (
                    args.max_global_pending if args.max_global_pending is not None
                    else config["max_global_pending"]
                )
            if args.other_app_budget is not None:
                plan_event["other_app_budget"] = args.other_app_budget
            if args.global_hard_cap is not None:
                plan_event["global_hard_cap"] = args.global_hard_cap
            if config.get("claim_languages"):
                plan_event["claim_languages"] = [language for language in config["claim_languages"] + args.claim_language
                                                 if language not in args.skip_claim_language]
                if args.skip_claim_language:
                    plan_event["skip_claim_languages"] = args.skip_claim_language
            if config.get("app") == NATIVE_APP_NAME:
                plan_event["app"] = NATIVE_APP_NAME
                plan_event["native_hosts"] = config["native_hosts"]
                plan_event["pages_per_host"] = config["pages_per_host"]
                plan_event["units_per_cpu"] = config.get("units_per_cpu", 1)
            print(json.dumps(plan_event))
            return 0
        args.state_dir = args.state_dir.resolve()
        args.state_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (args.state_dir / "controller.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            path = args.state_dir / "state.json"
            state = json.loads(path.read_text()) if path.exists() else {"config_sha256": digest(config)}
            if surya:
                # No allocation to protect: the watermarks and caps may change. The engine
                # pins are held to the campaign by surya_tick itself.
                state["config_sha256"] = digest(config)
            require(state["config_sha256"] == digest(config),
                    "immutable allocation changed; drain/reconcile before an operator migration")
            # Whose state this is, for the other plans' abandoned_reservation (#2146 part 2).
            if isinstance(config.get("plan"), str):
                state["plan"] = config["plan"]
            timings = Timings(report=lambda line: print(json.dumps(line, sort_keys=True),
                                                        file=sys.stderr, flush=True))
            transport = Transport(
                config, args.state_dir,
                status_url=args.server_status_url, status_file=args.server_status_file,
                batch_submit=args.batch_submit, batch_spool_out=args.batch_spool_out,
                batch_collect=args.batch_collect, batch_export=args.batch_export,
                export_together=args.export_together,
                onprem_handoff=tuple(args.onprem_handoff), rest_journals=args.rest_journals,
                collect_parallel=args.collect_parallel, collect_group_jobs=args.collect_group_jobs,
                timings=timings,
                skip_truncated=args.skip_truncated_scans,
                extra_claim_languages=tuple(args.claim_language),
                skip_claim_languages=tuple(args.skip_claim_language),
                step_lock_wait_secs=args.step_lock_wait_secs, local_lock=args.local_lock,
                renew_batch=args.renew_batch,
                ssh_reads=args.ssh_reads, plan_scope=args.plan_scope,
                refill_worker=args.refill_worker is not None,
                collect_worker=args.collect_worker,
            )
            tick_kwargs = {"drain": args.drain, "dead_letter_failed": args.dead_letter_failed}
            if args.archive_dir is not None:
                tick_kwargs["archive_dir"] = args.archive_dir
            if args.refill_worker is not None:
                tick_kwargs["refill_worker"] = args.refill_worker
            if args.collect_worker:
                tick_kwargs["collect_worker"] = True
            if config.get("app") == NATIVE_APP_NAME and NATIVE_SPOT_KEY in config:
                tick_kwargs["pair_log"] = PairStore(args.state_dir / NATIVE_SPOT_PAIR_LOG).append
                tick_kwargs["resolution_log"] = PairStore(args.state_dir / NATIVE_SPOT_RESOLUTION_LOG,
                                                          resolution_key).append
                tick_kwargs["loc_text"] = loc_page_text
            if args.resume_native:
                tick_kwargs["resume_native"] = True
            if args.release_native_spot_hold is not None:
                tick_kwargs["release_spot_hold"] = (args.release_native_spot_hold, args.note)
            if args.release_native_spot_page:
                tick_kwargs["release_spot_pages"] = (args.release_native_spot_page, args.note)
            if args.release_container_spot_hold is not None:
                tick_kwargs["release_container_hold"] = (args.release_container_spot_hold, args.note)
            if args.low_watermark is not None:
                tick_kwargs["low_watermark"] = args.low_watermark
            if args.high_watermark is not None:
                tick_kwargs["high_watermark"] = args.high_watermark
            if args.max_global_pending is not None:
                tick_kwargs["max_global_pending"] = args.max_global_pending
            if args.refill_cap is not None:
                tick_kwargs["refill_cap"] = args.refill_cap
            if args.gold_refill_when_empty:
                tick_kwargs["gold_refill_when_empty"] = True
            if args.backlog_refill_when_empty:
                tick_kwargs["backlog_refill_when_empty"] = True
            if args.backlog_refill_under is not None:
                tick_kwargs["backlog_refill_under"] = args.backlog_refill_under
            if args.refill_first_under is not None:
                tick_kwargs["refill_first_under"] = args.refill_first_under
            if args.collect_budget_secs is not None:
                tick_kwargs["collect_budget_secs"] = args.collect_budget_secs
            if args.journal_high_mark is not None:
                tick_kwargs["journal_high"] = args.journal_high_mark
            if args.journal_low_mark is not None:
                tick_kwargs["journal_low"] = args.journal_low_mark
            if args.other_app_budget is not None:
                tick_kwargs["other_app_budget"] = args.other_app_budget
            if args.global_hard_cap is not None:
                tick_kwargs["global_hard_cap"] = args.global_hard_cap
            admission = None
            if args.plan_scope:
                priority = (config.get("plan") in args.admission_priority_plan if args.admission_priority_plan
                            else config.get("app", OCR_APP_NAME) == OCR_APP_NAME)
                admission = tick_kwargs["admission"] = Admission(
                    args.admission_lock, args.admission_wait_secs, priority=priority)
                if args.check_state_dir:
                    # Read again under the admission lock, before any claim (#1836).
                    tick_kwargs["refresh_sibling_claims"] = functools.partial(
                        sibling_claim_messages, args.state_dir, args.check_state_dir)
            try:
                with transport.lock():
                    # Read under the lock the archive takes too, so the other plans' archives agree
                    # with the journals this tick lists.
                    if args.check_state_dir:
                        tick_kwargs["sibling_archived"] = sibling_archived_held(args.state_dir, args.check_state_dir)
                        tick_kwargs["sibling_claims"] = sibling_claim_messages(args.state_dir, args.check_state_dir)
                        tick_kwargs["sibling_live"] = sibling_live_claims(args.state_dir, args.check_state_dir)
                        tick_kwargs["sibling_claimed"] = sibling_claim_times(
                            args.state_dir, args.check_state_dir, time.time())
                        tick_kwargs["sibling_deadline_retries"] = sibling_deadline_retries(
                            args.state_dir, args.check_state_dir)
                    event = tick(config, state, transport, lambda: save(path, state), **tick_kwargs)
            finally:
                if admission is not None:
                    admission.release()
            # Again after the lease is released, so the line counts the release too.
            event["timings"] = timings.summary()
            print(json.dumps(event, sort_keys=True), flush=True)
            acknowledge_native_pause_clear(state, event, lambda: save(path, state))
            if event.get("dead_letters_failed"):
                # The tick did its work, and its line is out. The run still ends as failed, as it
                # did when such a job stopped the tick, so the monitor's failed-run check sees it.
                raise DeadLettersLeft(f"handoff/dead-letter failed for {event['dead_letters_failed']} pages whose "
                                      "workunit failed for good; the rest of the tick ran")
        return 0
    except (ValueError, KeyError, TypeError, OSError, RuntimeError, Terminated) as error:
        # No command output, credentials, page contents or exception chains in telemetry.
        if not isinstance(error, Terminated):
            message = str(error) if isinstance(error, (ValueError, RuntimeError)) else type(error).__name__
            # The tick's own line has the timings already, and readers add up every line's.
            told = isinstance(error, DeadLettersLeft)
            print(json.dumps(failure_event(message, state, None if told else timings)), file=sys.stderr)
            if not SIGTERM_STATE["received"]:
                return 1
            # SIGTERM arrived too, and this error came up while the tick unwound (a lease release
            # that failed, say): its line is out above, and the tick still ends as terminated.
        print(json.dumps(failure_event(TERMINATED_MESSAGE, state, timings)), file=sys.stderr)
        return 128 + signal.SIGTERM


if __name__ == "__main__":
    sys.exit(main())
