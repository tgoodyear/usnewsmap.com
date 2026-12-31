#!/usr/bin/env python3
"""Rebuildable, local-only metadata catalog; canonical bulk data stays in Blob/Parquet."""

import argparse
import datetime as dt
import errno
import hashlib
import http.server
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys
import tempfile
import time
import urllib.parse
import uuid


MAX_BATCH = 16 * 1024 * 1024
MAX_LINE = 64 * 1024
MAX_EVENTS = 10000
BOINC_PART_EVENTS = MAX_EVENTS  # Events per part of a large BOINC journal (#2490).
MAX_RESULT = 1024 * 1024
MAX_LIMIT = 100
MAX_AGGREGATES = 24  # Eight built-in stages also fit dashboard coverage's 32-entry cap.
QUERY_SECONDS = 2
# refresh-live's SQLite budget for the whole run. The hourly run starts on a cold page cache,
# where its snapshot misses QUERY_SECONDS; the unit's TimeoutStartSec still bounds the process.
REFRESH_SECONDS = 60
TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/@+-]{0,255}\Z")
SHA = re.compile(r"[0-9a-f]{64}\Z")
# The page sources of ADR-0026, as in `Source::ALL` of crates/usnm-core/src/page_id.rs.
PAGE_SOURCES = ("loc", "serialset", "unt", "lcg", "sample", "ghn")
STAGES = ("queued", "allocated", "outcome", "accepted", "imported", "indexed")
DECISIONS = ("accepted", "rejected", "revoked", "unchanged_baseline")
PAGE_STATE_OPT = {
    "import_id", "release_id", "index_id", "decision", "decision_reason",
    "selected_source", "selected_engine", "committed_at", "decided_at",
    "published_at", "verified_at", "search_receipt",
}
SEARCH_RECEIPT_FIELDS = (
    "index_version", "hit_present", "ocr_source", "ocr_engine",
    "response_sha256", "verified_at",
)
ENGINE_SHORT_RE = re.compile(
    r"([a-z0-9][a-z0-9_.+-]{0,63})/([0-9A-Za-z][0-9A-Za-z.+-]{0,63}) ([a-z0-9][a-z0-9_.+-]{0,63})\Z"
)
ENGINE_LEGACY_RE = re.compile(
    r"([a-z0-9][a-z0-9_.+]{0,63})-([0-9A-Za-z][0-9A-Za-z.+-]{0,63})/([a-z0-9][a-z0-9_.+-]{0,63})\Z"
)
INDEXED_KEY_SCOPE_VERSION = 2
# Sources that will never report again: one-off proofs, and the worker receiver retired with the
# direct OCR path. A stage fed only by these is historical (14: Overall evidence age). A source
# absent from this list counts as live, so a source that stops is flagged rather than excused.
HISTORICAL_SOURCES = frozenset((
    "ct212-cached-stat", "curated-import-proof", "instrumentation-smoke-eng-not-quality",
    "issue704-current-release", "issue704-current-search", "issue780-committed-import",
    "issue780-live-search", "issue780-serving-release", "issue780-verified-cache",
    "worker-node3-live",
))
LIVE_SOURCE = "throughput-live"
HOUR = 3600
# All the dashboard keeps, so a trailing total is as long as its evidence goes.
LIVE_WINDOW_HOURS = 336
MAX_THROUGHPUT_FILE = 4 * 1024 * 1024
# (stage_id, label, throughput source, series, "gauge" or a trailing "total", detail)
LIVE_STAGES = (
    ("live_queued", "Pages in the ocr-bulk queue", "batch", ("ocr_bulk_queue_pages",), "gauge",
     "ocr-sync's approximate depth of ocr-bulk at its last run in the newest reported hour, "
     "leased messages included. ocr-priority's depth is not logged, so this is not every "
     "queued page."),
    ("live_allocated", "OCR pages at BOINC or awaiting collection", "controller",
     ("ocr_pending_pages",), "gauge",
     "The controller's cohort_pending at its last tick in the newest reported hour: pages at "
     "BOINC, held for collection, or selected with no job yet."),
    ("live_validated", "BOINC OCR workunits with a canonical result, last 14 days", "boinc", ("ocr_units",),
     "total", "From the BOINC database, by when the canonical result returned. A bundled "
     "workunit holds an unknown number of pages, so this counts workunits. Validation, not "
     "collection or import."),
    ("live_collected", "OCR pages collected through hand-off checks, last 14 days", "controller",
     ("ocr_collect_pages",), "total",
     "Jobs the hand-off marked published: results that passed its collection checks. Includes "
     "jobs superseded by an earlier import, which publish nothing. Not import or release "
     "selection."),
    ("live_imported", "OCR pages in committed imports, last 14 days", "batch", ("ocr_import_pages",), "total",
     "From ocr-sync's log, after each committed import record. Structural import into "
     "ocr-local, not release selection or search."),
    ("live_rejected", "OCR parts rejected or dead-lettered, last 14 days", "batch",
     ("ocr_import_rejected", "ocr_dead_letters"), "total",
     "Parts ocr-sync rejected and dead letters it archived. Attempts, not pages lost."),
    ("live_quality_loaded", "Quality and Qwen pages loaded, last 14 days", "ship",
     ("quality_load_pages", "qwen_load_pages"), "total",
     "Pages of finished units loaded into the quality database, from the loaders' logs. "
     "Scores, not OCR acceptance."),
)
# The BOINC apps the throughput collector counts results for, by its series prefix, and the
# statuses it sorts a returned result into (VALIDATE_NAMES in throughput-collect.py).
LIVE_BOINC_APPS = {"ocr": "usnm_ocr", "quality": "usnm_quality", "qwen": "usnm_qwen"}
BOINC_STATUSES = ("valid", "inconclusive", "invalid", "waiting", "error")
BOINC_APP = re.compile(r"[a-z][a-z0-9_]{0,63}")
MAX_BOINC_RESULTS = 64
MAX_BOINC_WINDOW_HOURS = 8784  # A leap year.
# Rows `query boinc_failures` may return: one per source, failure class and engine profile.
MAX_BOINC_FAILURE_GROUPS = 1000
# The bridge's per-job journal (Record, Job and ResultManifest in crates/usnm-boinc/src/lib.rs and
# crates/usnm-ocr-contract/src/boinc.rs). Stage is the bridge's, not a release or validation state.
BOINC_STAGES = ("prepared", "reserved", "submitting", "submitted", "published", "failed")
BOINC_RECORD_FIELDS = {"job", "plan", "stage", "stamp", "error", "terminal", "retry", "ledger",
                       "bundle", "unbundled", "left_bundle", "held", "origin", "engine_failure",
                       "result_exit_status", "reread", "exporter_build"}
# How the engine ended a page that failed for good (#1869, EngineFailure in
# crates/usnm-ocr-worker/src/engine.rs). The projection keeps the class, exit status and signal;
# the stderr tail may name local paths and is never kept.
BOINC_ENGINE_FAILURE_FIELDS = {"class", "exit_status", "signal", "stderr_tail"}
BOINC_ENGINE_FAILURE_CLASSES = ("exit", "signal", "timeout", "memory", "no_output")
BOINC_ENGINE_FAILURE_TAIL = 400
BOINC_JOB_FIELDS = {"v", "id", "attempt", "retry_of", "message", "batch_version", "scan", "engine",
                    "lines"}
BOINC_MESSAGE_FIELDS = {"v", "page", "batch", "language", "reason", "score", "queued_at"}
BOINC_SCAN_FIELDS = {"url", "iiif_base", "sha256", "bytes", "md5"}
BOINC_ENGINE_FIELDS = {"kind", "image", "version", "profile", "models", "psm", "dpi", "timeout_secs",
                       "column_cut"}
BOINC_RESULT_FIELDS = {"v", "job_id", "scan_sha256", "engine", "text_sha256", "alto_sha256",
                       "elapsed_ms", "completed_at"}
BOINC_RUN_FIELDS = ("job_id", "workunit", "status", "plan", "attempt", "retry_of", "bundle",
                    "line_job", "batch", "reason", "language", "queued_at", "batch_version",
                    "engine", "scan_sha256", "scan_bytes", "held", "failure", "has_error", "result")
BOINC_SCAN_ORDER = ("url", "iiif_base", "sha256", "bytes", "md5")
BOINC_ENGINE_ORDER = ("kind", "image", "version", "profile", "models", "psm", "dpi", "timeout_secs",
                      "column_cut")
BOINC_LINE_PSM, BOINC_MAX_LINES, BOINC_MAX_LINE_ID, BOINC_MAX_COORD = 13, 2000, 32, 100000
BOINC_LINE_LANGUAGES = ("chr",)
BOINC_MAX_SCAN = 128 * 1024 * 1024
BOINC_RETRY_FIELDS = {"previous_job", "previous_attempt", "previous_workunit", "previous_ledger",
                      "terminal", "previous_error", "app_version_num", "reviewed_reason", "native",
                      "provenance"}
# `native` is only on a retry of a usnm_ocr_native page (#1919): the parent's build and deadline
# and the one host the child is for.
BOINC_NATIVE_RETRY_FIELDS = {"previous_image", "previous_timeout_secs", "target_host"}
# `provenance` is only on a controller-side retry of a container page (#1938): the parent, the
# image it ran on, why it is read again and the hosts the child may go to (none: the pool).
BOINC_PROVENANCE_FIELDS = {"retry_of", "parent_image", "reason", "target_hosts", "parent_platform"}
# Mirrors usnm-boinc retry::Reason; platform-reroute is the native re-read of a page another
# platform's build failed (#1919), and only it names the parent platform; exact-identity is the
# legacy-id re-read of a first attempt whose id no deployed worker accepted (#2600).
BOINC_RETRY_REASONS = ("slow-class", "segfault-once", "platform-reroute", "exact-identity")
BOINC_PAGE = re.compile(r"([A-Za-z0-9-]+)/(\d{4}-\d\d-\d\d)/(ed-[1-9]\d*)/(seq-[1-9]\d*)\Z")
BOINC_JOB_ID = re.compile(r"[0-9a-f]{64}\Z")
BOINC_RECORD_BYTES = 1024 * 1024  # The bridge reads record.json up to twice its 512 KiB request limit.
BOINC_RESULT_BYTES = 64 * 1024

# RunRecord v1 in crates/usnm-ocr-contract/src/runs.rs, not an engine-run replacement.
RUN_STR = set("""run_id doc_id node worker_version ocr_engine engine_id family
engine_version adapter image_ref image_digest models_digest models_json profile
options_json route_id status models_loaded image_sha256 dpi_source granularity
markup engine_stats_json language reason""".split())
RUN_OPT_STR = set("routing_digest selection error_kind reading_order text_sha256 script".split())
RUN_UINT = set("""contract tiles routing_version candidate_rank instance_restarts
image_width image_height dpi""".split())
RUN_OPT_UINT = set("blocks lines words text_chars".split())
RUN_FLOAT = {"scale", "seconds_wall"}
RUN_OPT_FLOAT = set("""seconds_cpu peak_mem_mb instance_peak_mem_mb model_load_seconds
mean_conf damage_before damage_after""".split())
RUN_BOOL = {"selected", "oom", "cold_start"}
RUN_FIELDS = (RUN_STR | RUN_OPT_STR | RUN_UINT | RUN_OPT_UINT | RUN_FLOAT |
              RUN_OPT_FLOAT | RUN_BOOL | {"queued_at", "node_finished_at"})


class CatalogError(ValueError):
    """An invalid evidence batch, query, or local catalog."""


def require(condition, message):
    if not condition:
        raise CatalogError(message)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def obj(value, fields):
    require(isinstance(value, dict) and set(value) == set(fields), "unexpected object fields")


def token(value):
    require(isinstance(value, str) and TOKEN.fullmatch(value) is not None,
            "invalid metadata identifier (max 256 safe characters)")
    require("://" not in value and not any(x in value.lower() for x in
            ("password", "secret", "bearer", "credential", "sig=", "token=")),
            "credential-bearing metadata is forbidden")
    return value


def short_text(value, limit):
    require(isinstance(value, str) and len(value) <= limit and
            not any(ord(c) < 32 for c in value), "invalid short metadata string")
    require(not re.search(r"https?://|[?&](?:sig|token|key)=|bearer |password|secret|credential",
                          value, re.IGNORECASE), "sensitive metadata forbidden")
    return value


def sha(value, prefixed=False):
    if prefixed and isinstance(value, str) and value.startswith("sha256:"):
        value = value[7:]
    require(isinstance(value, str) and SHA.fullmatch(value) is not None,
            "expected full lowercase SHA-256")
    return value


def timestamp(value):
    require(isinstance(value, str) and len(value) <= 40 and
            re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,9})?(?:Z|[+-]\d\d:\d\d)", value),
            "expected RFC3339 timestamp with timezone")
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        fraction = re.search(r"\.(\d+)", value)
        nanos_tail = (fraction[1].ljust(9, "0")[6:] if fraction else "000")
        utc = parsed.astimezone(dt.timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")
        return utc[:-1] + nanos_tail + "Z"
    except ValueError as exc:
        raise CatalogError("invalid timestamp") from exc


def timestamp_ns(value):
    normalized = timestamp(value)
    parsed = dt.datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    elapsed = parsed - dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    return ((elapsed.days * 86400 + elapsed.seconds) * 1_000_000_000 +
            elapsed.microseconds * 1000 + int(normalized[-4:-1]))


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def safe_reference(value):
    # Only explicit storage coordinates, never URLs, SAS queries, userinfo, or local paths.
    require(isinstance(value, str) and len(value) <= 512 and
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", value) is not None and
            all(p not in ("", ".", "..") for p in value.split("/")),
            "reference must be a credential-free relative object key (max 512)")
    require(not any(x in value.lower() for x in ("secret", "password", "credential")),
            "sensitive reference forbidden")
    return value


def load_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, "duplicate JSON key")
            result[key] = value
        return result

    def finite_float(value):
        result = float(value)
        require(math.isfinite(result), "nonfinite JSON number")
        return result

    try:
        return json.loads(raw, object_pairs_hook=pairs,
                          parse_float=finite_float,
                          parse_constant=lambda _: (_ for _ in ()).throw(CatalogError("nonfinite JSON")))
    except (ValueError, RecursionError) as exc:
        raise CatalogError("invalid JSON") from exc


def source_family(ocr_source):
    if isinstance(ocr_source, str) and ocr_source and ocr_source != "loc":
        return ocr_source[5:] if ocr_source.startswith("usnm-") else ocr_source
    return None


def canonical_engine_key(value, family=None):
    """Normalize a 13 §13.8.1 tag, short key, or legacy <family>-<ver>/<profile> tag to <family>/<ver> <profile>."""
    require(isinstance(value, str) and bool(value.strip()), "engine identity cannot be blank")
    short_text(value, 256)
    short_m = ENGINE_SHORT_RE.fullmatch(value)
    if short_m is not None:
        fam, version, profile = short_m.groups()
        return f"{fam}/{version} {profile}"
    if " " not in value and "/" in value and isinstance(family, str) and family:
        engine, profile = value.split("/", 1)
        if engine.startswith(family + "-"):
            version = engine[len(family) + 1:].lstrip("-")
            candidate = f"{family}/{version} {profile}"
            if ENGINE_SHORT_RE.fullmatch(candidate) is not None:
                return candidate
    legacy_m = ENGINE_LEGACY_RE.fullmatch(value)
    if legacy_m is not None:
        fam, version, profile = legacy_m.groups()
        return f"{fam}/{version} {profile}"
    parts = value.split(" ")
    if len(parts) > 1 and any("=" in field for field in parts[1:]):
        head = parts[0]
        require("/" in head, "structured ocr_engine tag requires <family>/<version>")
        fam, version = head.split("/", 1)
        seen = {}
        for field in parts[1:]:
            require("=" in field, "structured ocr_engine field must be key=value")
            k, v = field.split("=", 1)
            require(k not in seen, "duplicate structured ocr_engine field")
            seen[k] = v
        require("profile" in seen, "structured ocr_engine tag requires profile")
        profile = seen["profile"]
        require(ENGINE_SHORT_RE.fullmatch(f"{fam}/{version} {profile}") is not None,
                "invalid structured ocr_engine family/version/profile")
        return f"{fam}/{version} {profile}"
    return value


def adapt_run(record, page_id):
    """Accept actual to_json_line RunRecord v1; persist only an allowlisted projection."""
    require(isinstance(record, dict), "run_record must be an object")
    record = dict(record)
    schema = record.pop("schema", None)
    require(type(schema) is int and schema == 1 and
            set(record) == RUN_FIELDS, "expected exact RunRecord JSON fields plus schema")
    for key in RUN_STR | RUN_OPT_STR:
        value = record[key]
        if value is None and key in RUN_OPT_STR:
            continue
        require(isinstance(value, str) and len(value) <= 8192 and
                not any(ord(c) < 32 for c in value), "invalid RunRecord string")
    for key in RUN_UINT | RUN_OPT_UINT:
        value = record[key]
        require((value is None and key in RUN_OPT_UINT) or
                (type(value) is int and 0 <= value <= 4294967295), "invalid RunRecord uint32")
    for key in RUN_FLOAT | RUN_OPT_FLOAT:
        value = record[key]
        if value is None and key in RUN_OPT_FLOAT:
            continue
        require(type(value) in (int, float) and math.isfinite(value) and value >= 0,
                "invalid RunRecord measurement")
        if key in ("mean_conf", "damage_before", "damage_after"):
            require(value <= 1, "RunRecord ratio outside [0,1]")
    for key in RUN_BOOL:
        require(type(record[key]) is bool, "invalid RunRecord boolean")
    require(record["scale"] > 0, "RunRecord scale must be positive")
    timestamp(record["node_finished_at"])
    if record["queued_at"] is not None:
        timestamp(record["queued_at"])
    require(page_id.split(":", 1)[1] == record["doc_id"], "page_id does not match RunRecord doc_id")
    for key in ("models_json", "options_json", "engine_stats_json"):
        require(isinstance(load_json(record[key]), dict), "RunRecord JSON field must be an object")
    for key in ("image_digest", "models_digest", "routing_digest"):
        if record[key] is not None:
            if key in ("image_digest", "models_digest") and record[key] == "local":
                continue  # Existing RunRecord convention: digest unavailable for local adapters.
            require(record[key].startswith("sha256:"), "expected sha256-prefixed digest")
            sha(record[key], prefixed=True)
    for key in ("image_sha256", "text_sha256"):
        if record[key] is not None:
            sha(record[key])
    for key in ("run_id", "engine_id", "engine_version", "family", "profile",
                "route_id", "status", "language"):
        token(record[key])
    require(not record["selected"] or record["status"] == "ok", "selected read must be ok")
    selected_engine = f"{record['family']}/{record['engine_version']} {record['profile']}"
    if "/" in record["ocr_engine"] or " " in record["ocr_engine"]:
        require(canonical_engine_key(record["ocr_engine"], family=record["family"]) == selected_engine,
                "RunRecord ocr_engine does not match family/engine_version/profile")
    config = {key: record[key] for key in (
        "engine_id", "engine_version", "image_digest", "models_digest", "models_json",
        "profile", "options_json", "scale", "tiles", "route_id", "routing_version",
        "routing_digest", "worker_version", "contract")}
    result = {key: record[key] for key in (
        "run_id", "engine_id", "engine_version", "family", "profile", "route_id",
        "status", "selected", "candidate_rank", "image_sha256", "image_digest",
        "models_digest", "language", "seconds_wall", "seconds_cpu", "peak_mem_mb",
        "oom", "mean_conf", "damage_before", "damage_after")}
    result.update(selected_engine=selected_engine,
                  config_sha256=digest(config),
                  node_finished_at=timestamp(record["node_finished_at"]))
    return result


WORKER_FIELDS = set("""metadata_schema run_id doc_id node worker_version ocr_source language
batch reason damage_before queued_at dpi dpi_source execution_config worker_config
started_at finished_at seconds_wall status error_kind observations run_record""".split())
OBS_FIELDS = set("""image_sha256 image_format engine_started_at engine_finished_at
seconds_wall status error_kind ocr_engine info_source info""".split())
INFO_FIELDS = set("""engine_id adapter image_ref image_digest models_digest models_json
options_json models_loaded cold_start model_load_seconds markup engine_stats_json""".split())


def measurement(value):
    require(value is None or (type(value) in (int, float) and math.isfinite(value) and value >= 0),
            "invalid execution measurement")
    return value


def adapt_worker(metadata, page_id):
    """Worker metadata_schema=1, including failed attempts without a RunRecord."""
    obj(metadata, WORKER_FIELDS)
    require(type(metadata["metadata_schema"]) is int and metadata["metadata_schema"] == 1,
            "unsupported worker metadata_schema")
    for key in ("run_id", "doc_id", "ocr_source", "language", "batch", "reason", "dpi_source"):
        token(metadata[key])
    for key in ("node", "worker_version"):
        short_text(metadata[key], 256)
    require(page_id == "loc:" + metadata["doc_id"], "worker page_id must be loc:<doc_id>")
    require(metadata["status"] in ("ok", "failed", "abandoned"), "worker attempt must be terminal")
    if metadata["error_kind"] is not None:
        token(metadata["error_kind"])
    require(type(metadata["dpi"]) is int and 0 <= metadata["dpi"] <= 4294967295, "invalid worker dpi")
    measurement(metadata["damage_before"])
    require(metadata["damage_before"] is None or metadata["damage_before"] <= 1,
            "worker damage outside [0,1]")
    started, finished = timestamp(metadata["started_at"]), timestamp(metadata["finished_at"])
    require(started <= finished, "worker finish precedes start")
    if metadata["queued_at"] is not None:
        timestamp(metadata["queued_at"])
    measurement(metadata["seconds_wall"])
    require(metadata["execution_config"] is None or isinstance(metadata["execution_config"], dict),
            "invalid execution config")
    require(isinstance(metadata["worker_config"], dict), "invalid worker config")
    require(isinstance(metadata["observations"], list) and len(metadata["observations"]) <= 2,
            "worker observations must contain at most two reads")
    observations = []
    for entry in metadata["observations"]:
        obj(entry, OBS_FIELDS)
        sha(entry["image_sha256"])
        token(entry["image_format"])
        token(entry["status"])
        if entry["error_kind"] is not None:
            token(entry["error_kind"])
        for key in ("engine_started_at", "engine_finished_at"):
            if entry[key] is not None:
                timestamp(entry[key])
        measurement(entry["seconds_wall"])
        require(entry["info_source"] in (None, "planned", "instance", "result"),
                "invalid engine info provenance")
        if entry["ocr_engine"] is not None:
            require(isinstance(entry["ocr_engine"], str) and len(entry["ocr_engine"]) <= 8192,
                    "invalid discarded engine tag")
        projection = {key: entry[key] for key in OBS_FIELDS - {"info", "ocr_engine"}}
        projection["engine_id"] = None
        if entry["info"] is not None:
            info = entry["info"]
            obj(info, INFO_FIELDS)
            token(info["engine_id"])
            projection["engine_id"] = info["engine_id"]
            for key in INFO_FIELDS - {"cold_start", "model_load_seconds"}:
                require(isinstance(info[key], str) and len(info[key]) <= 8192 and
                        not any(ord(ch) < 32 for ch in info[key]), "invalid engine info string")
            require(type(info["cold_start"]) is bool, "invalid engine cold_start")
            measurement(info["model_load_seconds"])
            for key in ("models_json", "options_json", "engine_stats_json"):
                require(isinstance(load_json(info[key]), dict), "invalid engine info JSON")
            for key in ("image_digest", "models_digest"):
                if info[key] != "local":
                    require(isinstance(info[key], str) and info[key].startswith("sha256:"),
                            "invalid engine digest")
                    sha(info[key], prefixed=True)
                projection[key] = info[key]
            projection["config_sha256"] = digest({key: value for key, value in info.items()
                                                   if key not in ("cold_start", "model_load_seconds",
                                                                  "engine_stats_json")})
        observations.append(projection)
    if metadata["run_record"] is not None:
        run = adapt_run(metadata["run_record"], page_id)
        require(run["run_id"] == metadata["run_id"], "worker/RunRecord run_id mismatch")
    return {"run_id": metadata["run_id"], "status": metadata["status"],
            "error_kind": metadata["error_kind"], "language": metadata["language"],
            "started_at": started, "finished_at": finished,
            "seconds_wall": metadata["seconds_wall"], "observations": observations,
            "engine_id": next((entry["engine_id"] for entry in reversed(observations)
                               if entry["engine_id"] is not None), None),
            "config_sha256": digest([metadata["execution_config"], metadata["worker_config"]]),
            "has_run_record": metadata["run_record"] is not None}


def validate_event(event):
    obj(event, ("schema_version", "batch_id", "event_id", "kind", "source",
                "observed_at", "page_id", "payload"))
    require(type(event["schema_version"]) is int and event["schema_version"] == 1,
            "unsupported evidence schema_version")
    for key in ("batch_id", "event_id", "source"):
        token(event[key])
    if event["kind"] == "stage":
        require(event["page_id"] is None, "aggregate stage page_id must be null")
    elif event["kind"] == "boinc_results":
        require(event["page_id"] is None, "BOINC result count page_id must be null")
    else:
        token(event["page_id"])
        source, colon, local = event["page_id"].partition(":")
        require(colon and local, "page_id must be source-qualified, e.g. loc:sn..._seq-1")
        require(source in PAGE_SOURCES, "page_id must name a source of ADR-0026: " + ", ".join(PAGE_SOURCES))
    observed = timestamp(event["observed_at"])
    kind, p = event["kind"], event["payload"]
    if kind == "stage":
        obj(p, ("stage_id", "label", "count", "state", "detail", "coverage"))
        token(p["stage_id"])
        require(p["stage_id"] not in ("runs", "artifacts") + STAGES,
                "aggregate stage_id must not shadow per-page stages")
        short_text(p["label"], 128)
        short_text(p["detail"], 512)
        short_text(p["coverage"], 128)
        require(p["count"] is None or (type(p["count"]) is int and
                0 <= p["count"] <= 1000000000000), "invalid aggregate count")
        require(p["state"] in ("observed", "unknown", "blocked"), "invalid aggregate state")
        require(p["state"] != "observed" or p["count"] is not None,
                "observed aggregate needs an explicit count")
        require(p["state"] != "unknown" or p["count"] is None,
                "unknown aggregate must not claim a count")
        identity, invariant, data = [p["stage_id"]], "", dict(p)
    elif kind == "boinc_results":
        obj(p, ("app", "status", "count", "window_hours", "reported_hours"))
        require(isinstance(p["app"], str) and BOINC_APP.fullmatch(p["app"]), "invalid BOINC app name")
        require(p["status"] in BOINC_STATUSES, "invalid BOINC result status")
        require(type(p["count"]) is int and 0 <= p["count"] <= 1000000000000,
                "invalid BOINC result count")
        require(type(p["window_hours"]) is int and 1 <= p["window_hours"] <= MAX_BOINC_WINDOW_HOURS,
                "invalid BOINC result window")
        require(type(p["reported_hours"]) is int and 1 <= p["reported_hours"] <= p["window_hours"],
                "BOINC result reported hours must be within the window")
        identity, invariant, data = [p["app"], p["status"]], "", dict(p)
    elif kind == "boinc_run":
        data = check_boinc_run(p, event["page_id"])
        identity, invariant = [event["page_id"], p["job_id"]], digest([
            p["engine"], p["scan_sha256"], p["scan_bytes"], p["batch"], p["reason"], p["language"],
            p["attempt"], p["retry_of"], p["batch_version"], p["line_job"], p["queued_at"]])
    elif kind == "artifact":
        require(isinstance(p, dict), "artifact payload must be an object")
        obj({k: v for k, v in p.items() if k not in ("fetched_at", "bytes", "condition", "observed_sha256")},
            ("artifact_id", "sha256", "version", "location", "reference", "state"))
        if "observed_sha256" in p:
            sha(p["observed_sha256"])
            require(p["observed_sha256"] == p["sha256"] and p["state"] == "verified",
                    "observed checksum must match expected checksum for verified evidence")
        if "condition" in p:
            require(p["condition"] in ("absent", "size_mismatch", "non_regular", "size_match"),
                    "invalid artifact condition")
        if "fetched_at" in p:
            timestamp(p["fetched_at"])
        if "bytes" in p:
            require(type(p["bytes"]) is int and 0 <= p["bytes"] <= 10**12,
                    "invalid artifact byte length")
        for key in ("artifact_id", "version", "location"):
            token(p[key])
        sha(p["sha256"])
        safe_reference(p["reference"])
        require(p["state"] in ("present", "verified", "missing"), "invalid artifact state")
        identity = [event["page_id"], p["artifact_id"], p["version"], p["location"]]
        invariant = digest([p["sha256"], p["reference"]])
        data = dict(p)
    elif kind == "execution":
        obj(p, ("worker_metadata",))
        data = adapt_worker(p["worker_metadata"], event["page_id"])
        identity = [event["page_id"], data["run_id"]]
        invariant = digest([data["config_sha256"],
                            [entry["image_sha256"] for entry in data["observations"]]])
    elif kind == "run":
        obj(p, ("run_record",))
        r = p["run_record"]
        require(isinstance(r, dict) and type(r.get("schema")) is int and r["schema"] == 1,
                "unsupported RunRecord schema")
        data = adapt_run(r, event["page_id"])
        identity = [event["page_id"], data["run_id"], data["candidate_rank"], data["engine_id"]]
        invariant = digest([data["config_sha256"], data["image_sha256"]])
    elif kind == "page_state":
        require(isinstance(p, dict), "page_state payload must be an object")
        obj({k: v for k, v in p.items() if k not in PAGE_STATE_OPT},
            ("stage", "state", "run_id"))
        require(p["stage"] in STAGES, "invalid independent page stage")
        require(p["state"] in ("present", "missing", "blocked"), "invalid page state")
        if p["run_id"] is not None:
            token(p["run_id"])
        data = dict(p)
        for key in ("import_id", "release_id", "index_id", "decision_reason", "selected_source"):
            if data.get(key) is not None:
                token(data[key])
        if data.get("selected_engine") is not None:
            require(isinstance(data["selected_engine"], str) and data["selected_engine"].strip(),
                    "selected_engine cannot be blank")
            short_text(data["selected_engine"], 256)
        for key in ("committed_at", "decided_at", "published_at", "verified_at"):
            if data.get(key) is not None:
                data[key] = timestamp(data[key])
        if data.get("decision") is not None:
            require(data["stage"] in ("accepted", "indexed"),
                    "decision is only valid for accepted or indexed stages")
            require(data["decision"] in DECISIONS, "invalid release/publication decision")
            if data["decision"] == "accepted":
                require(data["state"] == "present", "accepted decision requires present state")
                require(data["run_id"] is not None, "accepted decision requires run_id")
            elif data["decision"] in ("rejected", "unchanged_baseline"):
                require(data["state"] == "missing",
                        "rejected or unchanged_baseline decision requires missing state")
            elif data["decision"] == "revoked":
                require(data["state"] in ("blocked", "missing"),
                        "revoked decision requires blocked or missing state")
                require(data["run_id"] is not None, "revoked decision requires run_id")
        if data.get("search_receipt") is not None:
            require(data["stage"] == "indexed", "search_receipt is only valid on indexed stage")
            receipt = data["search_receipt"]
            obj(receipt, SEARCH_RECEIPT_FIELDS)
            token(receipt["index_version"])
            require(receipt["hit_present"] is True,
                    "search_receipt requires a matched target hit (hit_present=true)")
            if receipt["ocr_source"] is not None:
                token(receipt["ocr_source"])
            if receipt["ocr_engine"] is not None:
                require(isinstance(receipt["ocr_engine"], str) and receipt["ocr_engine"].strip(),
                        "search_receipt ocr_engine cannot be blank")
                short_text(receipt["ocr_engine"], 256)
            sha(receipt["response_sha256"])
            receipt = dict(receipt, verified_at=timestamp(receipt["verified_at"]))
            if not receipt["hit_present"] or receipt["ocr_source"] is None:
                require(data["state"] != "present" and data.get("decision") != "accepted",
                        "search_receipt without replacement ocr_source cannot claim present/accepted indexed state")
            if data.get("index_id") is not None:
                require(data["index_id"] == receipt["index_version"],
                        "search_receipt index_version must match index_id")
            data["search_receipt"] = receipt
        # Current publication state in search is page-scoped per source so a newer baseline
        # or replacement verification supersedes earlier run-scoped indexed state in latest.
        identity = ([event["page_id"], p["stage"]] if p["stage"] == "indexed"
                    else [event["page_id"], p["stage"], p["run_id"]])
        invariant = ""
    else:
        raise CatalogError("unsupported observation kind")
    return {"key": digest([event["source"], kind, identity]), "invariant": invariant,
            "kind": kind, "source": event["source"], "page_id": event["page_id"],
            "event_id": event["event_id"], "observed_at": observed, "data": data,
            "event_hash": digest({k: v for k, v in event.items() if k != "batch_id"})}


DDL = """
CREATE TABLE meta(version INTEGER NOT NULL);
INSERT INTO meta VALUES(1);
PRAGMA user_version=2;
CREATE TABLE batches(batch_id TEXT PRIMARY KEY, sha256 TEXT NOT NULL, events INTEGER NOT NULL);
CREATE TABLE events(source TEXT NOT NULL, event_id TEXT NOT NULL, sha256 TEXT NOT NULL,
                    batch_id TEXT NOT NULL, line_number INTEGER NOT NULL,
                    PRIMARY KEY(source,event_id));
CREATE TABLE latest(
 key TEXT PRIMARY KEY, invariant TEXT NOT NULL, kind TEXT NOT NULL,
 source TEXT NOT NULL, page_id TEXT, event_id TEXT NOT NULL,
 observed_at TEXT NOT NULL, data TEXT NOT NULL,
 engine TEXT, status TEXT, run_id TEXT, stage TEXT, state TEXT);
CREATE INDEX by_page ON latest(page_id,kind,key);
CREATE INDEX by_kind ON latest(kind,key);
CREATE INDEX by_engine ON latest(kind,engine,key);
CREATE INDEX by_status ON latest(kind,status,key);
CREATE INDEX by_source ON latest(kind,source,key);
CREATE INDEX by_run ON latest(kind,run_id,key);
CREATE INDEX by_stage ON latest(kind,stage,state);
"""


def migrate_indexed_keys(conn, deadline):
    """One-time writable upgrade: collapse legacy run-scoped indexed keys to page-scoped keys."""
    with conn:
        wait_until(conn, deadline)
        conn.execute("BEGIN IMMEDIATE")
        found = conn.execute(
            "SELECT key, source, page_id, observed_at, event_id FROM latest "
            "WHERE kind='page_state' AND stage='indexed'"
        ).fetchall()
        groups = {}
        for row in found:
            expected_key = digest([row["source"], "page_state", [row["page_id"], "indexed"]])
            groups.setdefault((row["source"], row["page_id"], expected_key), []).append(row)
        for (_source, _page_id, expected_key), group in groups.items():
            if len(group) == 1 and group[0]["key"] == expected_key:
                continue
            winner_ref = max(group, key=lambda r: (r["observed_at"], r["event_id"]))
            winner = conn.execute("SELECT * FROM latest WHERE key=?", (winner_ref["key"],)).fetchone()
            for row in group:
                conn.execute("DELETE FROM latest WHERE key=?", (row["key"],))
            conn.execute(
                "INSERT INTO latest VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (expected_key, winner["invariant"], winner["kind"], winner["source"],
                 winner["page_id"], winner["event_id"], winner["observed_at"],
                 winner["data"], winner["engine"], winner["status"],
                 winner["run_id"], winner["stage"], winner["state"]),
            )
        conn.execute(f"PRAGMA user_version={INDEXED_KEY_SCOPE_VERSION}")
        wait_until(conn, deadline)  # for the commit's wait on readers


def remaining(deadline):
    """Seconds left before `deadline` (time.monotonic()). Once it has passed, fail rather than try."""
    left = deadline - time.monotonic()
    require(left > 0, "catalog deadline exceeded")
    return left


def interrupt_after(conn, deadline):
    """A statement still running at `deadline` fails with SQLITE_INTERRUPT."""
    conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)


def wait_until(conn, deadline):
    """SQLite's busy timeout applies afresh to each lock wait, so before each one that a deadline
    bounds, set it to what is left."""
    conn.execute(f"PRAGMA busy_timeout={math.ceil(remaining(deadline) * 1000)}")


def connect(path, writable=False, deadline=None):
    """`deadline` (time.monotonic()) bounds the lock wait and schema checks; QUERY_SECONDS by default.
    It bounds only this function's own work: the returned connection has no progress handler, so a
    caller whose later statements share the deadline installs it again with interrupt_after."""
    path = Path(path)
    require(not path.is_symlink(), "catalog cannot be a symlink")
    require(writable or path.is_file(), "catalog not found; ingest evidence first")
    if deadline is None:
        deadline = time.monotonic() + QUERY_SECONDS
    conn = sqlite3.connect(path.resolve().as_uri() + ("?mode=rwc" if writable else "?mode=ro"),
                           uri=True, timeout=remaining(deadline))
    conn.row_factory = sqlite3.Row
    interrupt_after(conn, deadline)
    try:
        if writable:
            # The schema transaction also makes first creation recoverable.
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='meta'").fetchone():
                require(not conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone(),
                        "not a catalog; choose a new database path")
                wait_until(conn, deadline)
                conn.executescript("BEGIN IMMEDIATE;\n" + DDL)
                wait_until(conn, deadline)
                conn.commit()
        versions = conn.execute("SELECT version FROM meta LIMIT 2").fetchall()
        require(len(versions) == 1 and versions[0][0] == 1,
                "unsupported catalog schema (rebuild from evidence)")
        user_version = conn.execute("PRAGMA user_version").fetchone()[0]
        require(user_version in (0, INDEXED_KEY_SCOPE_VERSION),
                "unsupported catalog schema (rebuild from evidence)")
        if writable:
            # Rollback journal permits truly read-only queries without WAL/SHM creation.
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("PRAGMA synchronous=FULL")
            if user_version != INDEXED_KEY_SCOPE_VERSION:
                migrate_indexed_keys(conn, deadline)
        else:
            require(conn.execute("PRAGMA journal_mode").fetchone()[0] == "delete",
                    "catalog must use DELETE journaling; reopen with init to migrate")
            require(user_version == INDEXED_KEY_SCOPE_VERSION,
                    "catalog has legacy run-scoped indexed keys; reopen with init or ingest to migrate")
            conn.execute("PRAGMA query_only=ON")
        conn.set_progress_handler(None, 0)
        return conn
    except Exception:
        conn.close()
        raise


def ingest(db, batch, deadline=None):
    """Validate the entire bounded batch before one durable transaction. A `deadline` also bounds
    that transaction, its lock waits and its commit; without one only each lock wait is bounded."""
    with Path(batch).open("rb") as stream:
        file_stat = os.fstat(stream.fileno())
        require(stat.S_ISREG(file_stat.st_mode) and file_stat.st_size <= MAX_BATCH,
                "batch must be a regular file <=16 MiB")
        raw = stream.read(MAX_BATCH + 1)
    require(0 < len(raw) <= MAX_BATCH, "empty or oversized batch")
    lines = raw.splitlines()
    require(0 < len(lines) <= MAX_EVENTS, "batch exceeds 10000 observations")
    parsed, batch_id = [], None
    for line in lines:
        require(0 < len(line) <= MAX_LINE, "empty or oversized JSONL line")
        event = load_json(line)
        projected = validate_event(event)
        if batch_id is None:
            batch_id = event["batch_id"]
        require(event["batch_id"] == batch_id, "mixed batch_id")
        parsed.append(projected)
    batch_hash = hashlib.sha256(raw).hexdigest()
    conn = connect(db, writable=True, deadline=deadline)
    try:
        if deadline is not None:
            interrupt_after(conn, deadline)  # connect clears it.
            wait_until(conn, deadline)
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            previous = conn.execute("SELECT sha256 FROM batches WHERE batch_id=?", (batch_id,)).fetchone()
            if previous:
                require(previous[0] == batch_hash, "batch replay conflict")
                return {"batch_id": batch_id, "inserted": 0, "replayed": True}
            inserted = 0
            for line_number, event in enumerate(parsed, 1):
                old = conn.execute("SELECT sha256 FROM events WHERE source=? AND event_id=?",
                                   (event["source"], event["event_id"])).fetchone()
                if old:
                    require(old[0] == event["event_hash"], "event replay conflict")
                    continue
                current = conn.execute("SELECT invariant,observed_at,event_id FROM latest WHERE key=?",
                                       (event["key"],)).fetchone()
                require(not current or current["invariant"] == event["invariant"],
                        "immutable artifact/run identity conflict")
                if event["kind"] == "stage" and not current:
                    require(conn.execute("SELECT count(*) FROM latest WHERE kind='stage'").fetchone()[0] < MAX_AGGREGATES,
                            "aggregate stage limit is 24")
                if event["kind"] == "boinc_results" and not current:
                    require(conn.execute("SELECT count(*) FROM latest WHERE kind='boinc_results'").fetchone()[0]
                            < MAX_BOINC_RESULTS, "BOINC result count limit is 64")
                conn.execute("INSERT INTO events VALUES(?,?,?,?,?)",
                             (event["source"], event["event_id"], event["event_hash"],
                              batch_id, line_number))
                inserted += 1
                if current and (event["observed_at"], event["event_id"]) <= (
                        current["observed_at"], current["event_id"]):
                    continue
                data = event["data"]
                conn.execute("""INSERT INTO latest VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT(key) DO UPDATE SET event_id=excluded.event_id,
                    observed_at=excluded.observed_at,data=excluded.data,
                    engine=excluded.engine,status=excluded.status,
                    run_id=excluded.run_id,stage=excluded.stage,state=excluded.state""",
                             (event["key"], event["invariant"], event["kind"], event["source"],
                              event["page_id"], event["event_id"], event["observed_at"], canonical(data),
                              data.get("engine_id"), data.get("status") or data.get("decision"),
                              data.get("run_id"), data.get("stage"), data.get("state")))
            conn.execute("INSERT INTO batches VALUES(?,?,?)", (batch_id, batch_hash, len(parsed)))
            if deadline is not None:
                wait_until(conn, deadline)  # The commit waits for readers to let go.
        return {"batch_id": batch_id, "inserted": inserted, "replayed": False}
    finally:
        conn.close()


def protect_catalog_output(path, db):
    require(Path(path).resolve() not in {
        Path(str(db) + suffix).resolve() for suffix in ("", "-journal", "-wal", "-shm")},
        "output must not overwrite catalog or SQLite sidecars")


def ingest_cached_scans(db, index, scan_root, evidence_out, batch_id, source, cache_set):
    """Bounded index adapter: local stat is presence evidence, never checksum verification."""
    write_cached_scan_evidence(db, index, scan_root, evidence_out, batch_id, source, cache_set)
    return ingest(db, evidence_out)


def write_cached_scan_evidence(db, index, scan_root, evidence_out, batch_id, source, cache_set):
    """Build one bounded evidence file without importing it."""
    token(batch_id)
    token(source)
    require(cache_set in ("keep", "buffer"), "explicit cache_set keep or buffer required")
    root = Path(scan_root).resolve(strict=True)
    require(root.is_dir(), "scan root must be a directory")
    out = Path(evidence_out)
    protect_catalog_output(out, db)
    require(not out.exists() and not out.is_symlink(), "evidence output must be a new file")
    rows, total = [], 0
    observed = timestamp(now())
    with Path(index).open("rb") as stream:
        require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), "index must be a regular file")
        for number, raw in enumerate(iter(lambda: stream.readline(MAX_LINE + 1), b""), 1):
            total += len(raw)
            require(number <= MAX_EVENTS and total <= MAX_BATCH and len(raw) <= MAX_LINE,
                    "index exceeds bounded batch; split locally before importing")
            entry = load_json(raw)
            require(isinstance(entry, dict), "cached scan index row must be an object")
            obj({k: v for k, v in entry.items() if k not in ("iiif_base", "user_agent", "format", "md5")},
                ("doc_id", "batch", "batch_version", "loc_url", "resolution",
                 "fetched_at", "bytes", "sha256", "download_ms"))
            for key in ("loc_url", "iiif_base", "user_agent", "md5"):
                if key in entry:
                    require(entry[key] is None or (isinstance(entry[key], str) and len(entry[key]) <= 8192),
                            "invalid discarded cache metadata")
            scan_format = entry.get("format", "jpeg")
            require(scan_format in ("jpeg", "jp2"), "unsupported cached scan format")
            token(entry["doc_id"])
            require(isinstance(entry["batch"], str) and
                    re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", entry["batch"]),
                    "invalid cached scan batch")
            require(type(entry["batch_version"]) is int and entry["batch_version"] > 0,
                    "invalid batch_version")
            require(entry["resolution"] == "full", "only full-resolution cache indexes supported")
            sha(entry["sha256"])
            timestamp(entry["fetched_at"])
            require(type(entry["bytes"]) is int and 0 <= entry["bytes"] <= 10**12,
                    "invalid cached scan bytes")
            require(type(entry["download_ms"]) is int and entry["download_ms"] >= 0,
                    "invalid download_ms")
            match = re.fullmatch(r"([A-Za-z0-9-]+)_(\d{4}-\d\d-\d\d)_ed-(\d+)_seq-(\d+)",
                                 entry["doc_id"])
            require(match is not None, "unsupported cached scan doc_id")
            paper, date, edition, sequence = match.groups()
            extension = "jp2" if scan_format == "jp2" else "jpg"
            reference = f"{cache_set}/{entry['batch']}/{paper}/{date}/{int(edition)}/{int(sequence)}.{extension}"
            candidate = root / reference
            require(candidate.resolve().is_relative_to(root), "cached scan escapes scan root")
            require(not any(parent.is_symlink() for parent in
                            (candidate,) + tuple(candidate.parents) if parent != root),
                    "cached scan path must not contain symlinks")
            try:
                file_stat = candidate.stat()
                present = stat.S_ISREG(file_stat.st_mode) and file_stat.st_size == entry["bytes"]
                condition = ("non_regular" if not stat.S_ISREG(file_stat.st_mode) else
                             "size_match" if present else "size_mismatch")
            except FileNotFoundError:
                present = False
                condition = "absent"
            payload = {"artifact_id": "scan", "sha256": entry["sha256"],
                       "version": entry["sha256"],
                       "location": "cached-scans" if cache_set == "keep" else "cached-scans-buffer",
                       "reference": reference, "state": "present" if present else "missing",
                       "condition": condition,
                       "fetched_at": entry["fetched_at"], "bytes": entry["bytes"]}
            event = {"schema_version": 1, "batch_id": batch_id,
                     "event_id": "cached-" + digest([batch_id, number, entry["doc_id"]]),
                     "kind": "artifact", "source": source, "observed_at": observed,
                     "page_id": "loc:" + entry["doc_id"], "payload": payload}
            validate_event(event)
            rows.append(canonical(event) + "\n")
    require(rows, "empty cached scan index")
    encoded = "".join(rows).encode()
    require(len(encoded) <= MAX_BATCH, "projected batch exceeds 16 MiB; split index")
    # Original fetched_at is retained; stat time is the new observation, not byte verification.
    with out.open("xb") as stream:
        os.chmod(out, 0o600)
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())


def write_atomic_evidence(evidence_out, db, events):
    require(0 < len(events) <= MAX_EVENTS, "batch exceeds 10000 observations")
    raw = "".join(events).encode()
    require(0 < len(raw) <= MAX_BATCH, "projected batch exceeds 16 MiB")
    out = Path(evidence_out)
    protect_catalog_output(out, db)
    require(not out.exists() and not out.is_symlink(), "evidence output must be a new file")
    with tempfile.NamedTemporaryFile(dir=out.parent, prefix="." + out.name + ".",
                                     suffix=".pending") as stream:
        os.chmod(stream.name, 0o600)
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
        os.link(stream.name, out)
        directory = os.open(out.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    return out


def boinc_text(value, limit=256):
    require(isinstance(value, str) and 0 < len(value) <= limit and
            not any(ord(ch) < 32 for ch in value), "invalid BOINC journal string")
    return value


def boinc_uint(value, low, high):
    require(type(value) is int and low <= value <= high, "invalid BOINC journal number")
    return value


def check_boinc_run(p, page_id):
    """The allowlisted projection of one bridge journal record, as boinc_run evidence carries it."""
    obj(p, BOINC_RUN_FIELDS)
    require(page_id.startswith("loc:") and "/" not in page_id and
            BOINC_PAGE.fullmatch(page_id[4:].replace("_", "/", 3)),
            "boinc_run page_id must be loc:<doc_id>")
    require(isinstance(p["job_id"], str) and BOINC_JOB_ID.fullmatch(p["job_id"]), "invalid BOINC job id")
    require(p["workunit"] == ("usnm_" + p["job_id"] if p["bundle"] is None else "usnm_ocrb_" + str(p["bundle"])),
            "BOINC workunit does not follow from the job or bundle")
    require(p["status"] in BOINC_STAGES, "invalid BOINC bridge stage")
    for key in ("plan", "batch", "reason", "language"):
        token(p[key])
    require(p["reason"] in ("user", "bulk"), "invalid BOINC reason")
    boinc_uint(p["attempt"], 0, 2147483646)
    require(p["retry_of"] is None or (isinstance(p["retry_of"], str) and BOINC_JOB_ID.fullmatch(p["retry_of"])
                                      and p["retry_of"] != p["job_id"] and p["attempt"] > 0),
            "invalid BOINC retry_of")
    require(p["retry_of"] is not None or p["attempt"] == 0, "a retry job needs retry_of")
    if p["bundle"] is not None:
        token(p["bundle"])
    require(type(p["line_job"]) is bool and type(p["held"]) is bool and type(p["has_error"]) is bool,
            "invalid BOINC journal flag")
    timestamp(p["queued_at"])
    boinc_uint(p["batch_version"], 1, 32767)
    # column_cut (#2122) is in the projection only when the job cut the page.
    obj(p["engine"], ("kind", "image", "version", "profile", "models", "psm", "dpi", "timeout_secs")
        + (("column_cut",) if "column_cut" in p["engine"] else ()))
    require(p["engine"].get("column_cut", True) is True, "invalid BOINC column_cut")
    require(p["engine"]["kind"] in ("tesseract", "ndlocr-lite"), "invalid BOINC engine kind")
    require(not p["engine"].get("column_cut") or (p["engine"]["kind"] == "tesseract" and not p["line_job"]),
            "the column cut is for Tesseract page jobs only")
    sha(p["engine"]["image"], prefixed=True)
    require(p["engine"]["image"].startswith("sha256:"), "BOINC worker image must be a full digest")
    require(re.fullmatch(r"sha256:[0-9a-f]{12}", str(p["engine"]["models"])), "invalid BOINC profile digest")
    for key in ("version", "profile"):
        token(p["engine"][key])
    boinc_uint(p["engine"]["psm"], 0, 255)
    boinc_uint(p["engine"]["dpi"], 1, 65535)
    boinc_uint(p["engine"]["timeout_secs"], 1, 3600)
    sha(p["scan_sha256"])
    boinc_uint(p["scan_bytes"], 1, 10**12)
    if p["failure"] is not None:
        require(isinstance(p["failure"], dict) and {"error_mask", "no_output_files"} <= set(p["failure"])
                <= {"error_mask", "no_output_files", "engine"}, "unexpected object fields")
        if "engine" in p["failure"]:
            engine_failure = p["failure"]["engine"]
            obj(engine_failure, ("class", "exit_status", "signal"))
            require(engine_failure["class"] in BOINC_ENGINE_FAILURE_CLASSES, "invalid BOINC engine failure class")
            for key in ("exit_status", "signal"):
                if engine_failure[key] is not None:
                    boinc_uint(engine_failure[key], -2147483648, 2147483647)
        if p["failure"]["error_mask"] is not None:
            boinc_uint(p["failure"]["error_mask"], 0, 4294967295)
        require(type(p["failure"]["no_output_files"]) is bool, "invalid BOINC journal flag")
    if p["result"] is not None:
        obj(p["result"], ("text_sha256", "alto_sha256", "elapsed_ms", "completed_at"))
        sha(p["result"]["text_sha256"])
        sha(p["result"]["alto_sha256"])
        boinc_uint(p["result"]["elapsed_ms"], 0, 10**12)
        timestamp(p["result"]["completed_at"])
    return dict(p)


def boinc_engine_value(engine):
    """An engine as the bridge compares it: its serde defaults filled in, so a field written out
    at its default (kind tesseract, column_cut false) equals one left out."""
    require(isinstance(engine, dict), "invalid BOINC engine")
    # Rust's Engine takes only a JSON bool here: 0 and 1 equal False and True in Python, so a
    # value that isn't a bool is refused before the comparison could accept it.
    require(isinstance(engine.get("column_cut", False), bool), "invalid BOINC column_cut")
    return {"kind": "tesseract", "column_cut": False, **engine}


def boinc_legacy_score(score):
    """The score as serde_json read it before float_roundtrip (#2574, legacy_score in the Rust
    contract): the digits of its JSON spelling as an integer, then one multiply or divide by a
    power of ten. Job ids hash this value since #2600."""
    if type(score) is not float or not math.isfinite(score) or score == 0.0:
        return score
    mantissa, _, exp = json.dumps(abs(score)).lower().partition("e")
    fraction = mantissa.partition(".")[2]
    significand = int(mantissa.replace(".", ""))
    exponent = int(exp or 0) - len(fraction)
    if abs(exponent) > 308:
        return score
    power = float(f"1e{abs(exponent)}")
    read = float(significand) * power if exponent >= 0 else float(significand) / power
    return math.copysign(read, score)


def boinc_job_identities(job):
    """The ids a first-attempt page job may carry: the current one (Job::identity, legacy score)
    and the exact-score one exporters wrote between #2574 and #2600 (Job::exact_identity)."""
    score = job["message"].get("score")
    return {boinc_job_identity(job), boinc_job_identity(job, score=score)}


def boinc_job_identity(job, score=None):
    """The job id the bridge computes for a first-attempt page job (Job::identity): SHA-256 of the
    compact JSON of (v, page, batch, language, reason, score, batch_version, scan, engine), with
    the nested objects in the Rust structs' field order, not the file's. The score is hashed as
    boinc_legacy_score reads it unless one is given."""
    message, scan, engine = job["message"], job["scan"], job["engine"]
    if score is None:
        score = boinc_legacy_score(message.get("score"))
    ordered_engine = {key: engine[key] for key in BOINC_ENGINE_ORDER if key in engine}
    if ordered_engine.get("kind") == "tesseract":
        del ordered_engine["kind"]  # Skipped when serializing the default kind.
    if ordered_engine.get("column_cut") is False:
        del ordered_engine["column_cut"]  # Skipped when off (#2122), so a legacy job keeps its id.
    legacy = [job["v"], message["page"], message["batch"], message["language"], message["reason"],
              score, job["batch_version"], {key: scan[key] for key in BOINC_SCAN_ORDER},
              ordered_engine]
    return hashlib.sha256(json.dumps(legacy, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()


def read_boinc_file(path, limit):
    """A regular file under the journal, not through a symlink, up to `limit` bytes."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as stream:
        require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), "BOINC journal file must be regular")
        raw = stream.read(limit + 1)
    require(len(raw) <= limit, "BOINC journal file over size limit")
    return load_json(raw)


def check_boinc_job(job, record):
    """The checks of Job::validate and retry::validate that need no other data than the record."""
    message, scan, engine = job["message"], job["scan"], job["engine"]
    require(isinstance(message["page"], str) and BOINC_PAGE.fullmatch(message["page"]), "invalid BOINC page")
    token(message["batch"])
    require(isinstance(message["language"], str) and re.fullmatch(r"[a-z]{3}", message["language"]),
            "invalid BOINC language")
    require(message["reason"] in ("user", "bulk"), "invalid BOINC reason")
    score = message.get("score")
    require(score is None or (type(score) in (int, float) and math.isfinite(score) and 0 <= score <= 1),
            "invalid BOINC score")
    timestamp(message["queued_at"])
    boinc_uint(job["batch_version"], 1, 32767)
    attempt, retry_of, lines = job.get("attempt", 0), job.get("retry_of"), job.get("lines")
    boinc_uint(attempt, 0, 2147483646)
    is_retry = attempt > 0
    require(job["v"] == (1, 2, 3, 4)[2 * (lines is not None) + is_retry] if type(job["v"]) is int else False,
            "unsupported BOINC job version or attempt")
    require((is_retry and isinstance(retry_of, str) and BOINC_JOB_ID.fullmatch(retry_of) and
             retry_of != job["id"]) or (not is_retry and retry_of is None), "invalid BOINC retry_of")
    retry = record.get("retry")
    require((retry is None) == (not is_retry), "retry job lacks its reservation journal, or the reverse")
    if is_retry:
        native = retry.get("native") if isinstance(retry, dict) else None
        require(native is None or (isinstance(native, dict) and set(native) == BOINC_NATIVE_RETRY_FIELDS and
                                   isinstance(native["previous_image"], str) and
                                   type(native["previous_timeout_secs"]) is int and
                                   type(native["target_host"]) is int and native["target_host"] > 0),
                "invalid native retry journal")
        provenance = retry.get("provenance") if isinstance(retry, dict) else None
        hosts = provenance.get("target_hosts", []) if isinstance(provenance, dict) else []
        require(provenance is None or (
                    isinstance(provenance, dict) and set(provenance) <= BOINC_PROVENANCE_FIELDS and
                    {"retry_of", "parent_image", "reason"} <= set(provenance) and
                    provenance["retry_of"] == retry_of and lines is None and
                    isinstance(provenance["parent_image"], str) and
                    re.fullmatch(r"sha256:[0-9a-f]{64}", provenance["parent_image"]) and
                    provenance["reason"] in BOINC_RETRY_REASONS and isinstance(hosts, list) and
                    all(type(h) is int and h > 0 for h in hosts) and hosts == sorted(set(hosts)) and
                    len(hosts) <= 64 and
                    ("parent_platform" not in provenance or (
                        isinstance(provenance["parent_platform"], str) and
                        re.fullmatch(r"[a-z0-9_.-]{1,32}", provenance["parent_platform"])))),
                "invalid retry provenance")
        # As the bridge (retry::validate): a retry carries both notes only when it is a platform
        # re-route, which reads the parent's page on another build of the one host it names, at the
        # parent's deadline.
        rerouted = isinstance(provenance, dict) and "parent_platform" in provenance
        require(provenance is None or (
                    (native is not None) == rerouted and
                    (provenance["reason"] == "platform-reroute") == rerouted),
                "a retry is native or controller-side, not both, unless it is a platform re-route")
        require(not rerouted or (
                    provenance["parent_image"] == native["previous_image"] and
                    hosts == [native["target_host"]] and
                    engine.get("image") != native["previous_image"] and
                    engine.get("timeout_secs") == native["previous_timeout_secs"]),
                "invalid platform re-route")
        optional = {"native", "provenance"}
        require(isinstance(retry, dict) and set(retry) - optional == BOINC_RETRY_FIELDS - optional and
                retry["previous_job"] == retry_of and
                type(retry["previous_attempt"]) is int and retry["previous_attempt"] + 1 == attempt and
                retry["previous_workunit"] == "usnm_" + retry_of and record.get("bundle") is None,
                "invalid retry journal")
    require(isinstance(job["id"], str) and BOINC_JOB_ID.fullmatch(job["id"]), "invalid BOINC job id")
    sha(scan["sha256"])
    boinc_uint(scan["bytes"], 1, BOINC_MAX_SCAN)
    for key in ("url", "iiif_base"):
        require(isinstance(scan[key], str) and scan[key].startswith("https://tile.loc.gov/") and
                len(scan[key]) <= 512 and not re.search(r"[\s\x00-\x1f]", scan[key]), "invalid scan URL")
    require(scan["md5"] is None or (isinstance(scan["md5"], str) and re.fullmatch(r"[0-9a-fA-F]{32}", scan["md5"])),
            "invalid scan md5")
    route = lines["language"] if lines is not None else message["language"]
    require(type(engine.get("column_cut", False)) is bool, "invalid BOINC column_cut")
    require(not engine.get("column_cut") or (engine.get("kind", "tesseract") == "tesseract" and lines is None),
            "the column cut is for Tesseract page jobs only")
    require(engine.get("kind", "tesseract") == ("ndlocr-lite" if route == "jpn" else "tesseract"),
            "engine does not match language route")
    if lines is None:
        require(engine["psm"] == 3 and engine["dpi"] == 300, "pilot uses PSM 3 and DPI 300")
        return
    require(isinstance(lines, dict) and set(lines) == {"language", "psm", "lines"} and
            lines["language"] in BOINC_LINE_LANGUAGES and lines["psm"] == BOINC_LINE_PSM and
            isinstance(lines["lines"], list) and 1 <= len(lines["lines"]) <= BOINC_MAX_LINES,
            "invalid BOINC line read")
    seen = set()
    for line in lines["lines"]:
        require(isinstance(line, dict) and set(line) == {"id", "box"} and isinstance(line["id"], str) and
                re.fullmatch(r"[A-Za-z0-9_-]{1,%d}" % BOINC_MAX_LINE_ID, line["id"]) and
                line["id"] not in seen and isinstance(line["box"], list) and len(line["box"]) == 4 and
                all(type(v) is int and 0 <= v <= BOINC_MAX_COORD for v in line["box"]) and
                line["box"][0] < line["box"][2] and line["box"][1] < line["box"][3],
                "invalid BOINC line box")
        seen.add(line["id"])
    require(engine["psm"] == BOINC_LINE_PSM and engine["dpi"] == 300 and
            engine.get("kind", "tesseract") == "tesseract", "line jobs use PSM 13 and DPI 300")


def adapt_boinc_record(record, job_dir_id, result=None):
    """(page_id, projection) from one bridge journal record.json and, if the job has one, its
    accepted result.json. Raises CatalogError for anything the bridge itself would reject."""
    require(isinstance(record, dict) and {"job", "plan", "stage", "stamp", "error"} <= set(record) <=
            BOINC_RECORD_FIELDS, "unexpected BOINC record fields")
    job = record["job"]
    require(isinstance(job, dict) and {"v", "id", "message", "batch_version", "scan", "engine"} <= set(job)
            <= BOINC_JOB_FIELDS, "unexpected BOINC job fields")
    message, scan, engine = job["message"], job["scan"], job["engine"]
    require(isinstance(message, dict) and {"v", "page", "batch", "language", "reason", "queued_at"} <=
            set(message) <= BOINC_MESSAGE_FIELDS and message["v"] == 1, "unexpected BOINC message fields")
    require(isinstance(scan, dict) and set(scan) == BOINC_SCAN_FIELDS, "unexpected BOINC scan fields")
    require(isinstance(engine, dict) and {"image", "version", "profile", "models", "psm", "dpi",
                                          "timeout_secs"} <= set(engine) <= BOINC_ENGINE_FIELDS,
            "unexpected BOINC engine fields")
    require(job["id"] == job_dir_id, "journal identity mismatch")
    check_boinc_job(job, record)
    attempt = job.get("attempt", 0)
    if attempt == 0 and job.get("retry_of") is None and job.get("lines") is None:
        require(job["id"] in boinc_job_identities(job), "job identity mismatch")
    require(record["stage"] in BOINC_STAGES, "invalid BOINC bridge stage")
    page_id = "loc:" + message["page"].replace("/", "_")
    terminal = record.get("terminal")
    kind = engine.get("kind", "tesseract")
    projection = {
        "job_id": job["id"], "workunit": "usnm_" + job["id"], "status": record["stage"],
        "plan": record["plan"], "attempt": attempt, "retry_of": job.get("retry_of"),
        "bundle": record.get("bundle"), "line_job": job.get("lines") is not None, "batch": message["batch"],
        "reason": message["reason"], "language": message["language"],
        "queued_at": message["queued_at"], "batch_version": job["batch_version"],
        "engine": {"kind": kind, "image": engine["image"], "version": engine["version"],
                   "profile": engine["profile"], "models": engine["models"], "psm": engine["psm"],
                   "dpi": engine["dpi"], "timeout_secs": engine["timeout_secs"],
                   **({"column_cut": True} if engine.get("column_cut") else {})},
        "scan_sha256": scan["sha256"], "scan_bytes": scan["bytes"],
        "held": record.get("held") is not None,
        "failure": None if terminal is None else {
            "error_mask": terminal["error_mask"], "no_output_files": terminal["no_output_files"]},
        "has_error": record["error"] is not None, "result": None}
    engine_failure = record.get("engine_failure")
    if engine_failure is not None:
        require(isinstance(engine_failure, dict) and {"class"} <= set(engine_failure)
                <= BOINC_ENGINE_FAILURE_FIELDS, "unexpected BOINC engine failure fields")
        tail = engine_failure.get("stderr_tail")
        require(tail is None or (isinstance(tail, str) and len(tail) <= BOINC_ENGINE_FAILURE_TAIL),
                "invalid BOINC engine failure tail")
        # Only with the terminal record it explains; a record without one keeps its projection.
        require(terminal is not None, "BOINC engine failure without a terminal failure")
        projection["failure"]["engine"] = {key: engine_failure.get(key)
                                           for key in ("class", "exit_status", "signal")}
    # BOINC's exit status for the failed result (#1869) is checked as the bridge reads it and not
    # kept: the projection's failure says how the engine ended, and this is the task's status.
    result_exit_status = record.get("result_exit_status")
    require(result_exit_status is None or (type(result_exit_status) is int and
                                           -2147483648 <= result_exit_status <= 2147483647),
            "invalid BOINC result exit status")
    # A cut re-read's marker (#2122): the sha256 of the pinned page list that admitted the page.
    # Checked as the bridge writes it and not kept: the stored row carries it to the release.
    reread = record.get("reread")
    require(reread is None or (isinstance(reread, str) and re.fullmatch(r"[0-9a-f]{64}", reread) is not None
                               and engine.get("column_cut") is True),
            "invalid BOINC re-read marker")
    # The commit of the exporter that made the job (docs/boinc/server/job-gate.md). Not kept.
    exporter_build = record.get("exporter_build")
    require(exporter_build is None or (isinstance(exporter_build, str) and
                                       re.fullmatch(r"[0-9a-f]{40}", exporter_build) is not None),
            "invalid BOINC exporter build")
    if projection["bundle"] is not None:
        projection["workunit"] = "usnm_ocrb_" + str(projection["bundle"])
    if result is not None:
        require(isinstance(result, dict) and set(result) == BOINC_RESULT_FIELDS, "unexpected BOINC result fields")
        # Same rules as ResultManifest::matches, short of re-hashing the output files.
        require(result["v"] == job["v"] and result["job_id"] == job["id"] and
                result["scan_sha256"] == scan["sha256"] and
                boinc_engine_value(result["engine"]) == boinc_engine_value(engine),
                "returned BOINC result does not match its job")
        projection["result"] = {key: result[key] for key in
                                ("text_sha256", "alto_sha256", "elapsed_ms", "completed_at")}
    check_boinc_run(projection, page_id)
    return page_id, projection


def boinc_parts(events):
    """The journal's events cut, in job-id order, into batches the catalog takes in one piece:
    at most BOINC_PART_EVENTS events and MAX_BATCH bytes each."""
    whole = sum(len((canonical(event) + "\n").encode()) for event in events)
    if len(events) <= BOINC_PART_EVENTS and whole <= MAX_BATCH:
        return [events]  # Fits one batch as written: no suffix, the layout this read always had.
    parts, current, size = [], [], 0
    for event in events:
        # Measured with the longest part id, so the `.pNNNN` suffix cannot push a part over.
        line = len((canonical(dict(event, batch_id=event["batch_id"] + ".p0000")) + "\n").encode())
        if current and (len(current) >= BOINC_PART_EVENTS or size + line > MAX_BATCH):
            parts.append(current)
            current, size = [], 0
        current.append(event)
        size += line
    parts.append(current)
    return parts


def write_or_match_evidence(evidence_out, db, lines):
    """Writes a new evidence file, or accepts one an earlier run of the same read left behind
    when its bytes are identical, so an interrupted multi-part run can be run again."""
    out = Path(evidence_out)
    if out.exists() and not out.is_symlink():
        protect_catalog_output(out, db)
        # Nonblocking and not through a symlink, so a FIFO is refused instead of waited on.
        descriptor = os.open(out, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, "rb") as stream:
            require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), "evidence output must be a regular file")
            require(stream.read(MAX_BATCH + 1) == "".join(lines).encode(),
                    "evidence output exists with other content")
        return out
    return write_atomic_evidence(out, db, lines)


def check_boinc_layout(db, batch_id, multipart):
    """One batch id is one layout: a read already in as one batch cannot come back as parts, or
    the reverse, since their catalog batch ids differ and the replay check would not see it."""
    if not Path(db).is_file():
        return
    conn = connect(db, writable=True)  # Writable, so an older catalog is migrated as ingest would.
    try:
        if multipart:
            found = conn.execute("SELECT 1 FROM batches WHERE batch_id=?", (batch_id,)).fetchone()
        else:
            found = conn.execute("SELECT 1 FROM batches WHERE substr(batch_id,1,?)=? AND batch_id GLOB ?",
                                 (len(batch_id) + 2, batch_id + ".p",
                                  "*.p[0-9][0-9][0-9][0-9]")).fetchone()
    finally:
        conn.close()
    require(not found, "batch id already used for a journal read with another part layout")


def ingest_boinc_journal(db, journal, evidence_out, batch_id, source, observed_at=None):
    """The bridge's `jobs/<id>/record.json` journal (and each job's `accepted/result.json`, when
    present) -> boinc_run evidence, one per page job. Reads no other file: not the scan, text or
    layout. A job directory with no record.json yet (a half-prepared job) is skipped and counted.
    A journal over one batch's limits is ingested as numbered parts (#2490): batch `<id>.pNNNN`
    in `<evidence-out stem>.pNNNN<suffix>`. Each part is its own transaction, and running the
    same read again replays the parts already in and adds the rest."""
    token(batch_id)
    token(source)
    observed = timestamp(observed_at if observed_at is not None else now())
    root = Path(journal)
    jobs = root / "jobs"
    require(jobs.is_dir() and not jobs.is_symlink(), "journal needs a jobs directory")
    events, skipped = [], 0
    for entry in sorted(os.listdir(jobs)):
        require(BOINC_JOB_ID.fullmatch(entry) is not None, "invalid journal directory name")
        job_dir = jobs / entry
        require(job_dir.is_dir() and not job_dir.is_symlink(), "journal job must be a directory")
        if not (job_dir / "record.json").exists():
            skipped += 1
            continue
        accepted = job_dir / "accepted"
        require(not accepted.is_symlink(), "journal accepted directory must not be a symlink")
        result_path = accepted / "result.json"
        record = read_boinc_file(job_dir / "record.json", BOINC_RECORD_BYTES)
        result = read_boinc_file(result_path, BOINC_RESULT_BYTES) if result_path.exists() else None
        page_id, projection = adapt_boinc_record(record, entry, result)
        event = {"schema_version": 1, "batch_id": batch_id,
                 "event_id": "boinc-" + digest([projection, observed]), "kind": "boinc_run",
                 "source": source, "observed_at": observed, "page_id": page_id, "payload": projection}
        validate_event(event)
        require(len(canonical(event).encode()) <= MAX_LINE, "projected BOINC event exceeds 64 KiB")
        events.append(event)
    require(events, "journal holds no job records")
    parts = boinc_parts(events)
    check_boinc_layout(db, batch_id, len(parts) > 1)
    if len(parts) == 1:
        result = ingest(db, write_or_match_evidence(evidence_out, db, [canonical(e) + "\n" for e in events]))
        return dict(result, skipped=skipped, parts=1)
    out = Path(evidence_out)
    require(len(parts) <= 9999, "journal needs more than 9999 parts")
    totals = {"batch_id": batch_id, "inserted": 0, "replayed": True, "skipped": skipped,
              "parts": len(parts), "replayed_parts": 0}
    for number, part in enumerate(parts, 1):
        part_id = "%s.p%04d" % (batch_id, number)
        token(part_id)
        lines = [canonical(dict(event, batch_id=part_id)) + "\n" for event in part]
        path = out.with_name("%s.p%04d%s" % (out.stem, number, out.suffix))
        result = ingest(db, write_or_match_evidence(path, db, lines))
        totals["inserted"] += result["inserted"]
        totals["replayed_parts"] += result["replayed"]
        totals["replayed"] = totals["replayed"] and result["replayed"]
    return totals


def ingest_worker(db, input_path, evidence_out, batch_id, source):
    """One real atomic worker metadata JSON file -> immutable catalog evidence batch."""
    token(batch_id)
    token(source)
    with Path(input_path).open("rb") as stream:
        require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), "worker input must be a regular file")
        raw = stream.read(MAX_LINE + 1)
    require(0 < len(raw) <= MAX_LINE, "worker envelope exceeds adapter limit 64 KiB")
    metadata = load_json(raw)
    require(isinstance(metadata, dict) and isinstance(metadata.get("doc_id"), str),
            "invalid worker metadata")
    page_id = "loc:" + metadata["doc_id"]
    adapt_worker(metadata, page_id)
    events = []
    for kind, payload in (("execution", {"worker_metadata": metadata}),
                          ("run", {"run_record": metadata["run_record"]})):
        if kind == "run" and metadata["run_record"] is None:
            continue
        event = {"schema_version": 1, "batch_id": batch_id,
                 "event_id": "worker-" + digest([metadata["run_id"], kind]),
                 "kind": kind, "source": source, "observed_at": metadata["finished_at"],
                 "page_id": page_id, "payload": payload}
        validate_event(event)
        require(len(canonical(event).encode()) <= MAX_LINE, "projected worker event exceeds 64 KiB")
        events.append(canonical(event) + "\n")
    return ingest(db, write_atomic_evidence(evidence_out, db, events))


IMPORT_PART_RE = re.compile(
    r"pages/([A-Za-z0-9-]+_\d{4}-\d\d-\d\d_ed-[1-9]\d*)\.([A-Za-z0-9-]{1,32})\.(\d{8}T\d{12}Z)\.parquet\Z"
)
IMPORT_ALTO_RE = re.compile(
    r"alto/([A-Za-z0-9-]+_\d{4}-\d\d-\d\d_ed-[1-9]\d*_seq-[1-9]\d*)\.([A-Za-z0-9-]{1,32})\.(\d{8}T\d{12}Z)\.xml\Z"
)
IMPORT_RUNS_RE = re.compile(
    r"runs/([A-Za-z0-9-]+_\d{4}-\d\d-\d\d_ed-[1-9]\d*)\.([A-Za-z0-9-]{1,32})\.(\d{8}T\d{12}Z)\.parquet\Z"
)
HITS_RESPONSE_FIELDS = {
    "index_version", "synthetic", "place", "title", "total", "days", "items", "next_cursor",
}


def ingest_import(db, input_path, evidence_out, batch_id, source):
    """ocr-sync committed ImportRecord JSON -> structural imported page_state evidence (never acceptance)."""
    token(batch_id)
    token(source)
    with Path(input_path).open("rb") as stream:
        require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), "import input must be a regular file")
        raw = stream.read(MAX_BATCH + 1)
    require(0 < len(raw) <= MAX_BATCH, "import record exceeds 16 MiB")
    record = load_json(raw)
    require(isinstance(record, dict), "import record must be an object")
    obj({k: v for k, v in record.items() if k != "outcomes"},
        ("run", "at", "index_version", "sources", "pages"))
    import_id = token(record["run"])
    committed_at = timestamp(record["at"])
    token(record["index_version"])
    outcomes_ref = record.get("outcomes")
    if outcomes_ref is not None:
        safe_reference(outcomes_ref)
        require(re.fullmatch(
            r"ocr-local/outcomes/\d{4}-\d\d-\d\d/" + re.escape(import_id) + r"\.parquet",
            outcomes_ref) is not None, "invalid ImportRecord outcomes path")
    pages = record["pages"]
    require(isinstance(pages, list) and len(pages) <= MAX_EVENTS,
            "invalid ImportRecord pages list")
    page_lccns = set()
    page_path_re = re.compile(r"ocr-local/pages/([A-Za-z0-9-]+)/" + re.escape(import_id) + r"\.parquet\Z")
    for page_ref in pages:
        safe_reference(page_ref)
        m = page_path_re.fullmatch(page_ref)
        require(m is not None and m[1] not in page_lccns, "invalid or duplicate ImportRecord pages entry")
        page_lccns.add(m[1])
    sources = record["sources"]
    require(isinstance(sources, list) and 0 < len(sources) <= MAX_EVENTS,
            "ImportRecord requires 1..10000 sources")
    imported_parts, imported_altos, imported_order, imported_runs, seen_paths = {}, {}, [], set(), set()
    for entry in sources:
        require(isinstance(entry, dict), "ImportRecord source entry must be an object")
        obj({k: v for k, v in entry.items() if k != "reason"}, ("path", "etag", "outcome"))
        path = safe_reference(entry["path"])
        require(path not in seen_paths, "duplicate source path in ImportRecord")
        seen_paths.add(path)
        require(isinstance(entry["etag"], str) and bool(entry["etag"].strip()),
                "ImportRecord source etag cannot be blank")
        short_text(entry["etag"], 256)
        outcome = entry["outcome"]
        require(outcome in ("imported", "quarantined"), "invalid ImportRecord source outcome")
        if outcome == "quarantined":
            require(entry.get("reason") is not None, "quarantined source requires reason")
            token(entry["reason"])
            continue
        require(entry.get("reason") is None, "imported source must not have quarantine reason")
        part_m = IMPORT_PART_RE.fullmatch(path)
        alto_m = IMPORT_ALTO_RE.fullmatch(path)
        runs_m = IMPORT_RUNS_RE.fullmatch(path)
        if part_m is not None:
            issue, node, stamp = part_m.groups()
            require((node, stamp) not in imported_parts, "duplicate imported part for run")
            imported_parts[(node, stamp)] = issue
        elif alto_m is not None:
            doc_id, node, stamp = alto_m.groups()
            require((node, stamp) not in imported_altos, "duplicate imported ALTO for run")
            imported_altos[(node, stamp)] = doc_id
            imported_order.append((node, stamp))
        elif runs_m is not None:
            issue, node, stamp = runs_m.groups()
            require((issue, node, stamp) not in imported_runs, "duplicate imported runs record for run")
            imported_runs.add((issue, node, stamp))
        else:
            raise CatalogError("unrecognized imported source path in ImportRecord")
    require(bool(imported_order) and set(imported_parts) == set(imported_altos),
            "ImportRecord requires matching imported part and ALTO sources")
    for issue, node, stamp in imported_runs:
        require(imported_parts.get((node, stamp)) == issue,
                "imported runs source does not match imported part")
    imported_lccns = set()
    events = []
    for node, stamp in imported_order:
        issue = imported_parts[(node, stamp)]
        doc_id = token(imported_altos[(node, stamp)])
        require(doc_id.startswith(issue + "_seq-"),
                "imported ALTO doc_id does not match part issue")
        imported_lccns.add(issue.split("_", 1)[0])
        run_id = token(node + "." + stamp)
        payload = {"stage": "imported", "state": "present", "run_id": run_id,
                   "import_id": import_id, "committed_at": committed_at}
        event = {"schema_version": 1, "batch_id": batch_id,
                 "event_id": "import-" + digest([import_id, doc_id, run_id]),
                 "kind": "page_state", "source": source, "observed_at": committed_at,
                 "page_id": "loc:" + doc_id, "payload": payload}
        validate_event(event)
        require(len(canonical(event).encode()) <= MAX_LINE, "projected import event exceeds 64 KiB")
        events.append(canonical(event) + "\n")
    require(imported_lccns == page_lccns,
            "ImportRecord pages list does not match imported source LCCNs")
    require(outcomes_ref is not None, "ImportRecord with imported pages requires outcomes path")
    return ingest(db, write_atomic_evidence(evidence_out, db, events))


def ingest_release(db, input_path, evidence_out, batch_id, source):
    """Authoritative release selection/rejection/revocation decisions -> accepted-stage page_state evidence."""
    token(batch_id)
    token(source)
    with Path(input_path).open("rb") as stream:
        require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), "release input must be a regular file")
        raw = stream.read(MAX_BATCH + 1)
    require(0 < len(raw) <= MAX_BATCH, "release decision file exceeds 16 MiB")
    record = load_json(raw)
    require(isinstance(record, dict), "release record must be an object")
    obj(record, ("schema", "release_id", "decided_at", "decisions"))
    require(type(record["schema"]) is int and record["schema"] == 1, "unsupported release schema")
    release_id = token(record["release_id"])
    default_decided_at = timestamp(record["decided_at"])
    decisions = record["decisions"]
    require(isinstance(decisions, list) and 0 < len(decisions) <= MAX_EVENTS,
            "release record requires 1..10000 page decisions")
    events = []
    allowed_entry = {"doc_id", "page_id", "run_id", "import_id", "committed_at", "decided_at",
                     "decision", "decision_reason", "selected_source", "selected_engine"}
    for entry in decisions:
        require(isinstance(entry, dict) and set(entry) <= allowed_entry, "invalid release decision entry")
        for req in ("run_id", "decision", "decision_reason"):
            require(req in entry, f"release decision entry missing {req}")
        require(("doc_id" in entry) ^ ("page_id" in entry),
                "release decision entry requires exactly one of doc_id or page_id")
        page_id = entry["page_id"] if "page_id" in entry else "loc:" + token(entry["doc_id"])
        token(page_id)
        decision = entry["decision"]
        require(decision in DECISIONS, "invalid release decision")
        reason = token(entry["decision_reason"])
        decided_at = timestamp(entry["decided_at"]) if entry.get("decided_at") is not None else default_decided_at
        committed_at = timestamp(entry["committed_at"]) if entry.get("committed_at") is not None else None
        import_id = token(entry["import_id"]) if entry.get("import_id") is not None else None
        run_id = token(entry["run_id"]) if entry["run_id"] is not None else None
        if decision == "accepted":
            state = "present"
            require(run_id is not None, "accepted release decision requires run_id")
            selected_source = token(entry.get("selected_source"))
            require(selected_source != "loc", "accepted replacement decision requires non-loc selected_source")
            selected_engine = entry.get("selected_engine")
            require(isinstance(selected_engine, str) and selected_engine.strip(),
                    "accepted replacement decision requires selected_engine")
            short_text(selected_engine, 256)
        else:
            if decision == "revoked":
                require(run_id is not None, "revoked release decision requires run_id")
            state = "blocked" if decision == "revoked" else "missing"
            selected_source = token(entry.get("selected_source") or "loc")
            selected_engine = entry.get("selected_engine")
            require(selected_engine is None,
                    "non-accepted release decision must not claim a replacement selected_engine")
        payload = {"stage": "accepted", "state": state, "run_id": run_id,
                   "release_id": release_id, "import_id": import_id,
                   "decision": decision, "decision_reason": reason,
                   "selected_source": selected_source, "selected_engine": selected_engine,
                   "decided_at": decided_at, "committed_at": committed_at}
        event = {"schema_version": 1, "batch_id": batch_id,
                 "event_id": "release-" + digest([release_id, page_id, run_id, decision, decided_at]),
                 "kind": "page_state", "source": source, "observed_at": decided_at,
                 "page_id": page_id, "payload": payload}
        validate_event(event)
        require(len(canonical(event).encode()) <= MAX_LINE, "projected release event exceeds 64 KiB")
        events.append(canonical(event) + "\n")
    return ingest(db, write_atomic_evidence(evidence_out, db, events))


def ingest_search_provenance(db, input_path, evidence_out, batch_id, source, page_id, verified_at,
                             run_id=None, release_id=None, import_id=None, published_at=None):
    """Public /v1/hits JSON response -> indexed-stage search provenance without persisting text."""
    token(batch_id)
    token(source)
    token(page_id)
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}:.+", page_id) is not None,
            "page_id must be source-qualified, e.g. loc:sn..._seq-1")
    verified = timestamp(verified_at)
    if run_id is not None:
        token(run_id)
    if release_id is not None:
        token(release_id)
    if import_id is not None:
        token(import_id)
    published = timestamp(published_at) if published_at is not None else None
    with Path(input_path).open("rb") as stream:
        require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), "search input must be a regular file")
        raw = stream.read(MAX_LINE + 1)
    require(0 < len(raw) <= MAX_LINE, "search response exceeds 64 KiB")
    response_sha256 = hashlib.sha256(raw).hexdigest()
    body = load_json(raw)
    require(isinstance(body, dict) and set(body) <= HITS_RESPONSE_FIELDS and
            "index_version" in body and isinstance(body.get("items"), list),
            "invalid /v1/hits search response")
    if "synthetic" in body:
        require(type(body["synthetic"]) is bool, "invalid /v1/hits synthetic flag")
        require(body["synthetic"] is False,
                "synthetic /v1/hits responses cannot record publication provenance")
    index_version = token(body["index_version"])
    doc_id = page_id.split(":", 1)[1]
    matches = []
    for hit in body["items"]:
        require(isinstance(hit, dict) and isinstance(hit.get("doc_id"), str), "invalid search hit")
        token(hit["doc_id"])
        if hit["doc_id"] == doc_id:
            matches.append(hit)
    require(len(matches) == 1, "/v1/hits response must contain exactly one matching item for page_id")
    hit = matches[0]
    hit_present = True
    ocr = hit.get("ocr")
    if ocr is not None:
        obj(ocr, ("source", "engine"))
        ocr_source = token(ocr["source"])
        require(ocr_source != "loc", "replacement ocr.source cannot be loc")
        require(isinstance(ocr["engine"], str) and ocr["engine"].strip(),
                "search hit ocr.engine cannot be blank")
        ocr_engine = short_text(ocr["engine"], 256)
        require(run_id is not None, "published replacement OCR provenance requires run_id")
        decision = "accepted"
        decision_reason = "published_replacement"
        state = "present"
        selected_source = ocr_source
        selected_engine = ocr_engine
    else:
        ocr_source = None
        ocr_engine = None
        decision = "unchanged_baseline"
        decision_reason = "unchanged_baseline"
        state = "missing"
        selected_source = "loc"
        selected_engine = None
    receipt = {"index_version": index_version, "hit_present": hit_present,
               "ocr_source": ocr_source, "ocr_engine": ocr_engine,
               "response_sha256": response_sha256, "verified_at": verified}
    payload = {"stage": "indexed", "state": state, "run_id": run_id,
               "release_id": release_id or index_version, "index_id": index_version,
               "import_id": import_id, "decision": decision,
               "decision_reason": decision_reason,
               "selected_source": selected_source, "selected_engine": selected_engine,
               "published_at": published, "verified_at": verified,
               "search_receipt": receipt}
    event = {"schema_version": 1, "batch_id": batch_id,
             "event_id": "search-" + digest([index_version, page_id, run_id, response_sha256, verified]),
             "kind": "page_state", "source": source, "observed_at": verified,
             "page_id": page_id, "payload": payload}
    validate_event(event)
    require(len(canonical(event).encode()) <= MAX_LINE, "projected search event exceeds 64 KiB")
    return ingest(db, write_atomic_evidence(evidence_out, db, [canonical(event) + "\n"]))


def bounded_query(db, action, deadline=None):
    """Without a `deadline`, connect and the query transaction each get QUERY_SECONDS, as they
    always have; with one, they share it."""
    conn = connect(db, deadline=deadline)
    if deadline is None:
        deadline = time.monotonic() + QUERY_SECONDS
    try:
        interrupt_after(conn, deadline)
        wait_until(conn, deadline)
        conn.execute("BEGIN")  # Consistent multi-query snapshot, including source freshness.
        result = action(conn)
        require(len(canonical(result).encode()) <= MAX_RESULT, "response exceeds 1 MiB; narrow query")
        return result
    finally:
        conn.close()


def rows(conn, kind, filters, limit=50, after=""):
    require(type(limit) is int and 1 <= limit <= MAX_LIMIT, "limit must be 1..100")
    require(isinstance(after, str) and (not after or SHA.fullmatch(after)), "invalid cursor")
    allowed = {"page_id", "source", "engine", "status", "run_id"}
    require(set(filters) <= allowed, "unsupported filter")
    where, args = ["latest.kind=?", "key>?"], [kind, after]
    for key, value in sorted(filters.items()):
        token(value)
        where.append("latest." + key + "=?")
        args.append(value)
    found = conn.execute("""SELECT latest.*,events.batch_id,events.line_number,
                         events.sha256 AS event_sha256 FROM latest
                         JOIN events USING(source,event_id) WHERE """ + " AND ".join(where) +
                         " ORDER BY key LIMIT ?", (*args, limit + 1)).fetchall()
    items = [{key: row[key] for key in ("key", "source", "page_id", "event_id", "observed_at",
                                      "batch_id", "line_number", "event_sha256")}
             | {"kind": row["kind"], "data": load_json(row["data"])} for row in found[:limit]]
    return {"items": items, "next_cursor": found[limit - 1]["key"] if len(found) > limit else None}


def query(db, kind, filters, limit=50, after=""):
    require(kind in ("run", "execution", "artifact", "page_state", "stage", "boinc_results", "boinc_run"),
            "unsupported query kind")
    return bounded_query(db, lambda conn: rows(conn, kind, filters, limit, after))


def boinc_failures(db, filters):
    """Counts of the BOINC page jobs that failed for good (#1869), from the latest boinc_run row
    of each job: one item per source, class of engine failure and engine profile. `class` is null
    for a job whose record does not say how the engine ended. `jobs` counts jobs, so a page that
    failed again on a retry is counted once per failed job; `pages` counts the pages they are
    for. Sources are never summed: two sources may hold the same job, so `sources` has each
    source's own total of jobs and there is none across them."""
    require(set(filters) <= {"source"}, "boinc_failures takes only --source")

    def counts(conn):
        where, args = "kind='boinc_run' AND status='failed'", []
        if "source" in filters:
            token(filters["source"])
            where, args = where + " AND source=?", [filters["source"]]
        found = conn.execute("""SELECT source,json_extract(data,'$.failure.engine.class') AS class,
                             json_extract(data,'$.engine.profile') AS profile,count(*) AS jobs,
                             count(DISTINCT page_id) AS pages FROM latest WHERE """ + where +
                             " GROUP BY 1,2,3 ORDER BY 1,2,3 LIMIT ?",
                             (*args, MAX_BOINC_FAILURE_GROUPS + 1)).fetchall()
        require(len(found) <= MAX_BOINC_FAILURE_GROUPS, "too many failure groups; pass --source")
        totals = {}
        for row in found:
            totals[row["source"]] = totals.get(row["source"], 0) + row["jobs"]
        return {"items": [{key: row[key] for key in ("source", "class", "profile", "jobs", "pages")}
                          for row in found],
                "sources": [{"source": source, "jobs": jobs} for source, jobs in sorted(totals.items())]}
    return bounded_query(db, counts)


def page(db, page_id, limit=50, after=""):
    token(page_id)
    # Page detail paginates ALL independent evidence, rather than hiding omitted rows.
    def read(conn):
        require(type(limit) is int and 1 <= limit <= MAX_LIMIT, "limit must be 1..100")
        require(not after or SHA.fullmatch(after), "invalid cursor")
        found = conn.execute("""SELECT latest.*,events.batch_id,events.line_number,
                             events.sha256 AS event_sha256 FROM latest
                             JOIN events USING(source,event_id)
                             WHERE page_id=? AND key>? ORDER BY key LIMIT ?""",
                             (page_id, after, limit + 1)).fetchall()
        items = [{k: row[k] for k in ("key", "kind", "source", "page_id", "event_id", "observed_at",
                                    "batch_id", "line_number", "event_sha256")}
                 | {"data": load_json(row["data"])} for row in found[:limit]]
        return {"page_id": page_id, "items": items,
                "next_cursor": found[limit - 1]["key"] if len(found) > limit else None}
    return bounded_query(db, read)


def trace(db, page_id, run_id=None, *, as_of=None):
    """Reconcile one page across artifact, execution, import, release decision and search provenance."""
    token(page_id)
    require(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}:.+", page_id) is not None,
            "page_id must be source-qualified, e.g. loc:sn..._seq-1")
    if run_id is not None:
        token(run_id)
    cutoff = timestamp(as_of) if as_of is not None else None

    def within_cutoff(value):
        if isinstance(value, dict):
            return all(
                (timestamp(item) <= cutoff if key in (
                    "observed_at", "fetched_at", "started_at", "finished_at", "node_finished_at",
                    "engine_started_at", "engine_finished_at", "committed_at", "decided_at",
                    "published_at", "verified_at") and item is not None else within_cutoff(item))
                for key, item in value.items())
        if isinstance(value, list):
            return all(within_cutoff(item) for item in value)
        return True

    def read(conn):
        found = conn.execute("""SELECT latest.*,events.batch_id,events.line_number,
                             events.sha256 AS event_sha256 FROM latest
                             JOIN events USING(source,event_id)
                             WHERE page_id=? ORDER BY observed_at,event_id,key LIMIT ?""",
                             (page_id, MAX_LIMIT + 1)).fetchall()
        require(len(found) <= MAX_LIMIT, "page trace exceeds 100 latest observations")
        items = [{k: row[k] for k in ("key", "kind", "source", "page_id", "event_id", "observed_at",
                                      "batch_id", "line_number", "event_sha256")}
                 | {"data": load_json(row["data"])} for row in found]
        excluded = 0
        if cutoff is not None:
            eligible = [item for item in items if within_cutoff(item)]
            excluded = len(items) - len(eligible)
            items = eligible
        artifacts = [i for i in items if i["kind"] == "artifact"]
        artifact_states = {i["data"]["state"] for i in artifacts}
        artifact_state = ("verified" if "verified" in artifact_states else
                          "present" if "present" in artifact_states else
                          "missing" if "missing" in artifact_states else "unknown")

        resolved_run_id = run_id
        if resolved_run_id is None:
            all_accepted = [i for i in items if i["kind"] == "page_state" and i["data"].get("stage") == "accepted"]
            present_accepted = [i for i in all_accepted if i["data"].get("state") == "present"]
            all_imported = [i for i in items if i["kind"] == "page_state" and i["data"].get("stage") == "imported"]
            all_runs = [i for i in items if i["kind"] == "run"]
            all_executions = [i for i in items if i["kind"] == "execution"]
            all_indexed = [i for i in items if i["kind"] == "page_state" and i["data"].get("stage") == "indexed"]
            for group in (present_accepted, all_accepted, all_imported, all_runs, all_executions, all_indexed):
                for candidate in reversed(group):
                    if candidate["data"].get("run_id") is not None:
                        resolved_run_id = candidate["data"]["run_id"]
                        break
                if resolved_run_id is not None:
                    break

        executions = [i for i in items if i["kind"] == "execution" and
                      (resolved_run_id is None or i["data"].get("run_id") == resolved_run_id)]
        runs = [i for i in items if i["kind"] == "run" and
                (resolved_run_id is None or i["data"].get("run_id") == resolved_run_id)]

        def stage_items(stage_name, allow_unscoped_baseline=False):
            matched = []
            for item in items:
                if item["kind"] != "page_state" or item["data"].get("stage") != stage_name:
                    continue
                item_run = item["data"].get("run_id")
                is_baseline = allow_unscoped_baseline and (
                    item_run is None or item["data"].get("decision") == "unchanged_baseline"
                )
                if resolved_run_id is None or item_run == resolved_run_id or is_baseline:
                    matched.append(item)
            return matched

        imported_rows = stage_items("imported")
        accepted_rows = stage_items("accepted", allow_unscoped_baseline=True)
        indexed_rows = stage_items("indexed", allow_unscoped_baseline=True)

        if imported_rows:
            latest_imp = imported_rows[-1]
            imp_data = latest_imp["data"]
            imported_summary = {
                "state": imp_data["state"],
                "imported": imp_data["state"] == "present",
                "run_id": imp_data.get("run_id"),
                "import_id": imp_data.get("import_id"),
                "committed_at": imp_data.get("committed_at"),
                "observed_at": latest_imp["observed_at"],
                "source": latest_imp["source"],
                "items": imported_rows,
            }
        else:
            imported_summary = {
                "state": "unknown",
                "imported": False,
                "run_id": None,
                "import_id": None,
                "committed_at": None,
                "observed_at": None,
                "source": None,
                "items": [],
            }

        if accepted_rows:
            latest_acc = accepted_rows[-1]
            acc_data = latest_acc["data"]
            acc_decision = acc_data.get("decision") or (
                "accepted" if acc_data["state"] == "present" else
                "revoked" if acc_data["state"] == "blocked" else "rejected"
            )
            release_decision = {
                "state": acc_data["state"],
                "decision": acc_decision,
                "accepted": acc_data["state"] == "present" and acc_decision == "accepted",
                "release_id": acc_data.get("release_id"),
                "run_id": acc_data.get("run_id"),
                "import_id": acc_data.get("import_id"),
                "decision_reason": acc_data.get("decision_reason"),
                "selected_source": acc_data.get("selected_source"),
                "selected_engine": acc_data.get("selected_engine"),
                "decided_at": acc_data.get("decided_at"),
                "committed_at": acc_data.get("committed_at"),
                "observed_at": latest_acc["observed_at"],
                "source": latest_acc["source"],
                "items": accepted_rows,
            }
        else:
            release_decision = {
                "state": "unknown",
                "decision": "unknown",
                "accepted": False,
                "release_id": None,
                "run_id": None,
                "import_id": None,
                "decision_reason": None,
                "selected_source": None,
                "selected_engine": None,
                "decided_at": None,
                "committed_at": None,
                "observed_at": None,
                "source": None,
                "items": [],
            }

        if indexed_rows:
            latest_idx = indexed_rows[-1]
            idx_data = latest_idx["data"]
            receipt = idx_data.get("search_receipt")
            idx_decision = idx_data.get("decision") or (
                "accepted" if idx_data["state"] == "present" else
                "revoked" if idx_data["state"] == "blocked" else "unchanged_baseline"
            )
            search_provenance = {
                "state": idx_data["state"],
                "decision": idx_decision,
                "published": idx_data["state"] == "present" and idx_decision == "accepted",
                "release_id": idx_data.get("release_id"),
                "index_id": idx_data.get("index_id") or (receipt or {}).get("index_version"),
                "run_id": idx_data.get("run_id"),
                "import_id": idx_data.get("import_id"),
                "decision_reason": idx_data.get("decision_reason"),
                "selected_source": idx_data.get("selected_source"),
                "selected_engine": idx_data.get("selected_engine"),
                "published_at": idx_data.get("published_at"),
                "verified_at": idx_data.get("verified_at") or (receipt or {}).get("verified_at"),
                "search_receipt": receipt,
                "observed_at": latest_idx["observed_at"],
                "source": latest_idx["source"],
                "items": indexed_rows,
            }
        else:
            search_provenance = {
                "state": "unknown",
                "decision": "unknown",
                "published": False,
                "release_id": None,
                "index_id": None,
                "run_id": None,
                "import_id": None,
                "decision_reason": None,
                "selected_source": None,
                "selected_engine": None,
                "published_at": None,
                "verified_at": None,
                "search_receipt": None,
                "observed_at": None,
                "source": None,
                "items": [],
            }

        def release_matches_index(rel_id, idx_id):
            return (isinstance(rel_id, str) and isinstance(idx_id, str) and
                    (idx_id == rel_id or idx_id == "pages-" + rel_id or rel_id == "pages-" + idx_id))

        receipt = search_provenance["search_receipt"]
        present_artifact_shas = {
            a["data"].get("sha256")
            for a in artifacts
            if a["data"].get("state") in ("present", "verified") and
            isinstance(a["data"].get("sha256"), str)
        }
        rel_family = source_family(release_decision["selected_source"])
        idx_family = source_family(search_provenance["selected_source"])
        rec_family = source_family(receipt.get("ocr_source")) if isinstance(receipt, dict) else None
        rel_engine = (canonical_engine_key(release_decision["selected_engine"], family=rel_family)
                      if isinstance(release_decision["selected_engine"], str) and
                      release_decision["selected_engine"].strip() else None)
        idx_engine = (canonical_engine_key(search_provenance["selected_engine"], family=idx_family)
                      if isinstance(search_provenance["selected_engine"], str) and
                      search_provenance["selected_engine"].strip() else None)
        rec_engine = (canonical_engine_key(receipt["ocr_engine"], family=rec_family or idx_family)
                      if isinstance(receipt, dict) and isinstance(receipt.get("ocr_engine"), str) and
                      receipt.get("ocr_engine").strip() else None)

        def run_matches_proof(r_item):
            r_data = r_item["data"]
            if (r_data.get("run_id") != resolved_run_id or
                    r_data.get("status") != "ok" or
                    r_data.get("selected") is not True):
                return False
            img_sha = r_data.get("image_sha256")
            if not isinstance(img_sha, str) or img_sha not in present_artifact_shas:
                return False
            if not any(
                e["data"].get("run_id") == resolved_run_id and
                e["data"].get("status") == "ok" and
                any(obs.get("status") == "ok" and obs.get("image_sha256") == img_sha
                    for obs in e["data"].get("observations", []))
                for e in executions
            ):
                return False
            fam = r_data.get("family")
            r_engine_raw = r_data.get("selected_engine")
            if isinstance(r_engine_raw, str) and r_engine_raw.strip():
                r_engine = canonical_engine_key(r_engine_raw, family=fam)
            else:
                ver, prof = r_data.get("engine_version"), r_data.get("profile")
                if not all(isinstance(x, str) and x for x in (fam, ver, prof)):
                    return False
                r_engine = f"{fam}/{ver} {prof}"
            if rel_engine is None or r_engine != rel_engine:
                return False
            fam = r_data.get("family")
            sel_src = release_decision["selected_source"]
            if isinstance(fam, str) and isinstance(sel_src, str) and sel_src.startswith("usnm-"):
                if sel_src != "usnm-" + fam:
                    return False
            return True

        has_matching_execution_and_run = any(run_matches_proof(r) for r in runs)
        has_matching_import = (
            imported_summary["imported"] is True and
            imported_summary["run_id"] == resolved_run_id and
            imported_summary["import_id"] is not None and
            imported_summary["committed_at"] is not None
        )
        has_matching_acceptance = (
            release_decision["accepted"] is True and
            release_decision["run_id"] == resolved_run_id and
            release_decision["release_id"] is not None and
            release_decision["import_id"] in (None, imported_summary["import_id"]) and
            release_decision["selected_source"] not in (None, "loc") and
            rel_engine is not None
        )
        has_matching_publication = (
            search_provenance["published"] is True and
            search_provenance["run_id"] == resolved_run_id and
            search_provenance["import_id"] in (None, imported_summary["import_id"]) and
            release_matches_index(release_decision["release_id"], search_provenance["release_id"]) and
            release_matches_index(release_decision["release_id"], search_provenance["index_id"]) and
            release_matches_index(search_provenance["release_id"], search_provenance["index_id"]) and
            isinstance(receipt, dict) and
            receipt.get("hit_present") is True and
            receipt.get("index_version") == search_provenance["index_id"] and
            receipt.get("ocr_source") not in (None, "loc") and
            receipt.get("ocr_source") == release_decision["selected_source"] == search_provenance["selected_source"] and
            rel_engine is not None and
            rel_engine == idx_engine == rec_engine
        )
        publication_proof_complete = bool(
            resolved_run_id is not None and
            has_matching_execution_and_run and
            has_matching_import and
            has_matching_acceptance and
            has_matching_publication
        )

        return {
            "page_id": page_id,
            "run_id": resolved_run_id,
            "accepted": release_decision["accepted"],
            "published": search_provenance["published"],
            "publication_proof_complete": publication_proof_complete,
            "evidence_after_cutoff": excluded,
            "artifact": {"state": artifact_state, "items": artifacts},
            "execution": {"state": "observed" if (executions or runs) else "unknown",
                          "executions": executions, "runs": runs},
            "imported": imported_summary,
            "release_decision": release_decision,
            "search_provenance": search_provenance,
        }

    return bounded_query(db, read)


def acceptance_report(db, cohort, index_version, as_of, max_age_seconds):
    """Bounded delivery evidence, not independent transcription-quality acceptance."""
    require(isinstance(cohort, list) and 1 <= len(cohort) <= MAX_LIMIT,
            "acceptance cohort must contain 1 to 100 page/run pairs")
    token(index_version)
    timestamp(as_of)
    require(type(max_age_seconds) is int and max_age_seconds > 0,
            "max receipt age must be a positive number of seconds")
    seen = set()
    for member in cohort:
        obj(member, ("page_id", "run_id"))
        token(member["page_id"])
        token(member["run_id"])
        require(member["page_id"] not in seen, "acceptance cohort contains duplicate pages")
        seen.add(member["page_id"])
    cutoff_ns = timestamp_ns(as_of)
    pages = []
    for member in cohort:
        result = trace(db, member["page_id"], member["run_id"], as_of=as_of)
        search = result["search_provenance"]
        receipt = search["search_receipt"]
        blockers = []
        if result["evidence_after_cutoff"]:
            blockers.append("evidence_after_cutoff")
        if not result["publication_proof_complete"]:
            blockers.append("incomplete_publication_chain")
        if search["index_id"] != index_version:
            blockers.append("different_or_unknown_index")
        verified_at = receipt.get("verified_at") if isinstance(receipt, dict) else None
        if verified_at is None:
            blockers.append("missing_search_verification")
        else:
            age_ns = cutoff_ns - timestamp_ns(verified_at)
            if age_ns < 0:
                blockers.append("future_search_verification")
            elif age_ns > max_age_seconds * 1_000_000_000:
                blockers.append("stale_search_verification")
        pages.append({
            **member,
            "delivery_verified": not blockers,
            "publication_proof_complete": result["publication_proof_complete"],
            "index_version": search["index_id"],
            "search_verified_at": verified_at,
            "search_response_sha256": receipt.get("response_sha256") if receipt else None,
            "delivery_blockers": blockers,
            "quality": "unknown",
            "quality_blocker": "independent_quality_evidence_not_connected",
            "verified_better_published_searchable": False,
        })
    return {
        "schema_version": 1,
        "scope": "explicit_cohort_not_corpus",
        "cohort_sha256": digest(cohort),
        "as_of": as_of,
        "index_version": index_version,
        "max_receipt_age_seconds": max_age_seconds,
        "pages_expected": len(pages),
        "delivery_verified": sum(page["delivery_verified"] for page in pages),
        "delivery_incomplete": sum(not page["delivery_verified"] for page in pages),
        "quality_unknown": len(pages),
        "verified_better_published_searchable": 0,
        "pages": pages,
    }


def stage_age(rows):
    """(as-of time, historical) from a stage's (source, newest observation) rows. A historical
    source can't hold back a stage that also has a live one."""
    live = [at for source, at in rows if source not in HISTORICAL_SOURCES]
    if live:
        return min(live), False
    return min((at for _, at in rows), default=None), bool(rows)


def snapshot(db, deadline=None):
    def read(conn):
        def count(sql, args=()):
            return conn.execute(sql, args).fetchone()[0]

        observed = count("SELECT max(observed_at) FROM latest")
        stages, coverage, issues = [], [], []
        aggregates = {load_json(row[0])["stage_id"]: row[1] for row in conn.execute(
            "SELECT data,state FROM latest WHERE kind='stage' LIMIT 25")}
        for stage in ("runs", "artifacts") + STAGES:
            if stage in ("runs", "artifacts"):
                kind = {"runs": "run", "artifacts": "artifact"}[stage]
                kinds = (kind, "execution" if kind == "run" else kind)
                total = count("SELECT count(*) FROM latest WHERE kind IN (?,?)", kinds)
                n = count("SELECT count(DISTINCT page_id) FROM latest WHERE kind IN (?,?)", kinds)
                sources = conn.execute("""SELECT source,max(observed_at) FROM latest
                    WHERE kind IN (?,?) GROUP BY source""", kinds).fetchall()
                blocked = 0
            else:
                total = count("SELECT count(*) FROM latest WHERE kind='page_state' AND stage=?", (stage,))
                sources = conn.execute("""SELECT source,max(observed_at) FROM latest
                    WHERE kind='page_state' AND stage=? GROUP BY source""", (stage,)).fetchall()
                n = count("""SELECT count(DISTINCT page_id) FROM latest
                    WHERE kind='page_state' AND stage=? AND state='present'""", (stage,))
                blocked = count("""SELECT count(*) FROM latest
                    WHERE kind='page_state' AND stage=? AND state='blocked'""", (stage,))
            as_of, historical = stage_age([tuple(row) for row in sources])
            aggregate = aggregates.get("live_" + stage) == "observed"
            coverage.append(stage + (":observed" if total else ":aggregate" if aggregate else ":unknown"))
            if not total and not aggregate:
                issues.append({"code": "missing_source", "detail": stage + ": no observations imported"})
            row = {"id": stage, "label": stage.capitalize(),
                   "count": n if total else None,
                   "state": "blocked" if blocked else "observed" if total else "unknown",
                   "observed_at": as_of,
                   "detail": "Independent source observations; not inferred from engine success."
                   if total else "No source evidence; adapter/export required."}
            if historical:
                row["historical"] = True
            stages.append(row)
        aggregate_rows = conn.execute("SELECT * FROM latest WHERE kind='stage' ORDER BY key LIMIT 25").fetchall()
        require(len(aggregate_rows) <= MAX_AGGREGATES, "aggregate stage limit exceeded")
        ids = [load_json(row["data"])["stage_id"] for row in aggregate_rows]
        for row in aggregate_rows:
            value = load_json(row["data"])
            stage_id = value["stage_id"]
            if ids.count(stage_id) > 1:
                stage_id = stage_id[:191] + "@" + digest([row["source"], stage_id])
            require(stage_id not in {stage["id"] for stage in stages},
                    "aggregate exported stage identity collision")
            provenance = " [source=" + row["source"] + "; observed_at=" + row["observed_at"] + "]"
            stages.append({"id": stage_id, "label": value["label"], "count": value["count"],
                           "state": value["state"],
                           "observed_at": row["observed_at"],
                           "detail": value["detail"][:512 - len(provenance)] + provenance})
            coverage.append(value["coverage"][:128 - len(value["state"]) - 1] + ":" + value["state"])
            if value["state"] != "observed":
                issues.append({"code": "source_" + value["state"],
                               "detail": (stage_id + ": " + value["detail"])[:512]})
        mismatch_count = count("""SELECT count(*) FROM latest WHERE kind='artifact'
            AND json_extract(data,'$.condition')='size_mismatch'""")
        if mismatch_count:
            issues.append({"code": "artifact_size_mismatch",
                           "detail": f"{mismatch_count} cached paths exist but their size differs from index evidence; not verified copies."})
        return {"schema_version": 1, "observed_at": observed, "generated_at": now(),
                "producer": "corpus-catalog", "coverage": coverage, "stages": stages,
                "runs": {"total": count("""SELECT count(*) FROM
                    (SELECT DISTINCT source,run_id,page_id FROM latest WHERE kind IN ('run','execution'))"""),
                         "pages": count("SELECT count(DISTINCT page_id) FROM latest WHERE kind IN ('run','execution')")},
                "artifacts": {
                    "locations": count("SELECT count(*) FROM latest WHERE kind='artifact'"),
                    "verified": count("SELECT count(*) FROM latest WHERE kind='artifact' AND state='verified'"),
                    "missing": count("SELECT count(*) FROM latest WHERE kind='artifact' AND state='missing'")},
                "issues": issues}
    return bounded_query(db, read, deadline)


def utc_text(epoch):
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).isoformat().replace("+00:00", "Z")


def throughput_values(stored, name, first, last):
    """{hour: value} of one series' known hours in [first, last]."""
    series = stored["series"].get(name)
    if series is None:
        return {}
    require(isinstance(series, dict) and type(series.get("first")) is int and
            isinstance(series.get("values"), list), "invalid throughput series")
    known = {}
    for index, value in enumerate(series["values"]):
        hour = series["first"] + index * HOUR
        if value is None or not first <= hour <= last:
            continue
        require(type(value) in (int, float) and math.isfinite(value) and 0 <= value <= 1e12,
                "invalid throughput value")
        known[hour] = value
    return known


def live_window(stored, source, at):
    """(first, last) complete hours of the window ending at `source`'s newest report, or None if it
    hasn't reported."""
    state = stored["sources"].get(source)
    if state is None or state.get("observed_at") is None:
        return None
    reported = timestamp(state["observed_at"])
    require(timestamp_ns(reported) <= timestamp_ns(at) + 60 * 10**9, "future throughput observation")
    # Collectors report complete hours, so the newest is the one before the report's.
    last = timestamp_ns(reported) // 10**9 // HOUR * HOUR - HOUR
    return last - (LIVE_WINDOW_HOURS - 1) * HOUR, last


def live_stage(stored, spec, at):
    """One stage from the dashboard's hourly history, or None with no known hour to report: the
    stage then keeps its last evidence and age. The evidence time is the end of the newest known
    hour, never the time of this run."""
    stage_id, label, source, names, form, detail = spec
    window = live_window(stored, source, at)
    if window is None:
        return None
    first, last = window
    series = [throughput_values(stored, name, first, last) for name in names]
    # Every series must cover an hour, so one that stopped can't pass as the whole stage.
    known = set.intersection(*(set(values) for values in series))
    if not known:
        return None
    newest = max(known)
    if form == "gauge":
        amount = sum(values.get(newest, 0) for values in series)
        text = detail
    else:
        amount = sum(values[hour] for values in series for hour in known)
        text = f"Last {LIVE_WINDOW_HOURS} hours, {len(known)} reported. {detail}"
    return utc_text(newest + HOUR), {"stage_id": stage_id, "label": label, "count": round(amount),
                                     "state": "observed", "detail": text,
                                     "coverage": stage_id + " (hourly evidence)"}


def live_event_id(db, stage_id, observed, payload, batch_id, deadline=None):
    """An unchanged stage reuses its id, so it replays. A changed one sorts after the id it
    replaces, so a correction to the same evidence hour wins over the earlier count."""
    conn = connect(db, writable=True, deadline=deadline)
    try:
        if deadline is not None:
            interrupt_after(conn, deadline)
            wait_until(conn, deadline)
        current = conn.execute("SELECT event_id,observed_at,data FROM latest WHERE key=?",
                               (digest([LIVE_SOURCE, "stage", [stage_id]]),)).fetchone()
    finally:
        conn.close()
    if current and current["observed_at"] == timestamp(observed) and load_json(current["data"]) == payload:
        return current["event_id"]
    return batch_id + "-" + digest([observed, payload])


def live_boinc_results(stored, at):
    """[(observed_at, payload)]: BOINC results the collector counted in the window, by app and
    status. Each status is its own series, so each count has its own known hours and time, the
    end of its newest known hour. Apps the collector doesn't count are not reported."""
    window = live_window(stored, "boinc", at)
    if window is None:
        return []
    first, last = window
    found = []
    for lane, app in LIVE_BOINC_APPS.items():
        for status in BOINC_STATUSES:
            known = throughput_values(stored, lane + "_" + status, first, last)
            if known:
                found.append((utc_text(max(known) + HOUR),
                              {"app": app, "status": status, "count": round(sum(known.values())),
                               "window_hours": LIVE_WINDOW_HOURS, "reported_hours": len(known)}))
    return found


def live_boinc_result_ids(db, found, batch_id, deadline=None):
    """The event ids of `found`, chosen as live_event_id chooses a stage's, read in one
    connection."""
    if not found:
        return []
    conn = connect(db, writable=True, deadline=deadline)
    try:
        if deadline is not None:
            interrupt_after(conn, deadline)
            wait_until(conn, deadline)
        conn.execute("BEGIN")  # One read lock, so one wait, for all the lookups.
        ids = []
        for observed, payload in found:
            current = conn.execute("SELECT event_id,observed_at,data FROM latest WHERE key=?", (digest(
                [LIVE_SOURCE, "boinc_results", [payload["app"], payload["status"]]]),)).fetchone()
            if current and current["observed_at"] == timestamp(observed) and load_json(current["data"]) == payload:
                ids.append(current["event_id"])
            else:
                ids.append(batch_id + "-" + digest([observed, payload]))
        return ids
    finally:
        conn.close()


def refresh_live(db, throughput, evidence_dir, out):
    """One bounded refresh: the dashboard's kept counts -> one immutable batch -> snapshot.
    Besides the catalog it reads one local file: no Postgres or cloud access. Its SQLite work
    shares one REFRESH_SECONDS deadline rather than QUERY_SECONDS each."""
    at = now()
    with Path(throughput).open("rb") as stream:
        require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode), "throughput input must be a regular file")
        raw = stream.read(MAX_THROUGHPUT_FILE + 1)
    require(0 < len(raw) <= MAX_THROUGHPUT_FILE, "empty or oversized throughput history")
    stored = load_json(raw)
    require(isinstance(stored, dict) and stored.get("schema") == 1 and
            isinstance(stored.get("sources"), dict) and isinstance(stored.get("series"), dict),
            "unsupported throughput history")
    batch_id = "live-" + re.sub(r"[-:]", "", at)[:15] + "Z"
    deadline = time.monotonic() + REFRESH_SECONDS
    events = []
    for spec in LIVE_STAGES:
        found = live_stage(stored, spec, at)
        if found is None:
            continue
        observed, payload = found
        event = {"schema_version": 1, "batch_id": batch_id,
                 "event_id": live_event_id(db, payload["stage_id"], observed, payload, batch_id, deadline),
                 "kind": "stage", "source": LIVE_SOURCE, "observed_at": observed,
                 "page_id": None, "payload": payload}
        validate_event(event)
        events.append(canonical(event) + "\n")
    results = live_boinc_results(stored, at)
    for (observed, payload), event_id in zip(results, live_boinc_result_ids(db, results, batch_id, deadline)):
        event = {"schema_version": 1, "batch_id": batch_id, "event_id": event_id,
                 "kind": "boinc_results", "source": LIVE_SOURCE, "observed_at": observed,
                 "page_id": None, "payload": payload}
        validate_event(event)
        events.append(canonical(event) + "\n")
    require(events, "no throughput source has reported")
    path = Path(evidence_dir) / (batch_id + ".jsonl")
    result = ingest(db, write_atomic_evidence(path, db, events), deadline)
    atomic_snapshot(out, snapshot(db, deadline), db)
    return result


def plan_missing(db, page_id, limit=50, after=""):
    # Evidence-only recommendations. No fetch, scheduling, or trust-state writes.
    result = query(db, "artifact", {"page_id": page_id}, limit, after)
    result["items"] = [item for item in result["items"] if item["data"]["state"] == "missing"]
    result["read_only"] = True
    result["detail"] = "Missing-copy observations only; presence elsewhere does not authorize copying."
    return result


def atomic_snapshot(path, value, db):
    path = Path(path)
    protect_catalog_output(path, db)
    require(not path.is_symlink() and (not path.exists() or path.is_file()), "unsafe snapshot path")
    raw = (canonical(value) + "\n").encode()
    require(len(raw) <= MAX_RESULT, "snapshot exceeds 1 MiB")
    sibling = path.with_name("." + path.name + "." + uuid.uuid4().hex + ".pending")
    try:
        with sibling.open("xb") as stream:
            os.chmod(sibling, 0o600)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(sibling, path)
    finally:
        sibling.unlink(missing_ok=True)


def make_server(db, host="127.0.0.1", port=0):
    require(host in ("127.0.0.1", "::1"), "HTTP must bind numeric loopback only")
    # Verify existing schema before listening; handlers open read-only connections.
    conn = connect(db)
    conn.close()

    class Handler(http.server.BaseHTTPRequestHandler):
        timeout = 3

        def log_message(self, *_args):
            pass  # Never log request strings containing accidental credentials.

        def do_GET(self):
            try:
                require(re.fullmatch(r"(?:127\.0\.0\.1|\[::1\])(?::\d{1,5})?",
                                     self.headers.get("Host", "")) is not None,
                        "loopback Host header required")
                require(len(self.path) <= 2048, "request URI too long")
                uri = urllib.parse.urlsplit(self.path)
                params = urllib.parse.parse_qs(uri.query, keep_blank_values=True, max_num_fields=10)
                require(all(len(v) == 1 for v in params.values()), "duplicate query parameter")
                params = {k: v[0] for k, v in params.items()}
                if uri.path == "/health":
                    require(not params, "health does not accept query parameters")
                    result = bounded_query(db, lambda conn: {
                        "schema_version": 1, "catalog": "readable",
                        "observed_at": conn.execute("SELECT max(observed_at) FROM latest").fetchone()[0]})
                    self.send_json(200, result)
                    return
                if uri.path == "/trace":
                    require("page_id" in params and set(params) <= {"page_id", "run_id"},
                            "trace accepts page_id and optional run_id")
                    self.send_json(200, trace(db, params["page_id"], params.get("run_id")))
                    return
                allowed = {"limit", "after"}
                if uri.path in ("/runs", "/executions"):
                    allowed |= {"page_id", "source", "engine", "status", "run_id"}
                elif uri.path == "/page":
                    allowed |= {"page_id"}
                else:
                    self.send_json(404, {"error": "unknown endpoint"})
                    return
                require(set(params) <= allowed, "unsupported query parameter")
                limit = int(params.pop("limit", "50"))
                after = params.pop("after", "")
                if uri.path in ("/runs", "/executions"):
                    result = query(db, "run" if uri.path == "/runs" else "execution", params, limit, after)
                else:
                    require("page_id" in params, "page_id required")
                    result = page(db, params["page_id"], limit, after)
                self.send_json(200, result)
            except (CatalogError, ValueError):
                self.send_json(400, {"error": "invalid or over-limit query"})
            except sqlite3.Error:
                self.send_json(503, {"error": "catalog unavailable or query deadline exceeded"})

        def send_json(self, code, value):
            raw = (canonical(value) + "\n").encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(raw)

    class Server(http.server.HTTPServer):
        request_queue_size = 8  # Single request at a time, no unbounded thread pool.

        def get_request(self):
            sock, address = super().get_request()
            sock.settimeout(3)
            return sock, address

    if host == "::1":
        import socket
        Server.address_family = socket.AF_INET6
    return Server((host, port), Handler)


HELP = """Local rebuildable metadata only; no cloud calls, OCR text, scheduling or trust mutation.
Canonical Blob/Parquet remains authoritative. Bootstrap on a new --db: export bounded,
immutable JSONL evidence batches locally; ingest each once; retain originals for rebuild.
Never overwrite an evidence batch: batch_id is bound to exact file bytes, event_id to
canonical event content within source. Preserve original batch_id when replaying.
Overlapping batches may repeat unchanged event_ids: batch_id is not event content.
Queries return source/event time, event hash and original batch_id/line_number.

Every JSONL line has exactly:
{"schema_version":1,"batch_id":"export-1","event_id":"obs-1","kind":"artifact",
 "source":"blob-inventory","observed_at":"2026-10-16T12:00:00Z",
 "page_id":"loc:sn123_1900-01-01_ed-1_seq-1","payload":
 {"artifact_id":"scan","sha256":"<64 lowercase hex>","version":"v1",
  "location":"archive","reference":"container/path/scan.jp2","state":"verified"}}
Artifact state: present|verified|missing. Verification is source evidence, not a fetch.
kind=run payload={"run_record":<actual RunRecord JSON with schema:1 from runs.rs>}.
kind=execution payload={"worker_metadata":<actual worker metadata_schema:1 JSON object>}.
ingest-worker --input FILE --evidence-out NEW.jsonl --batch-id ID --source ID adapts one
atomic worker capture file. Terminal success, failure and abandonment are stored as
execution observations; optional nonnull run_record is imported separately as an engine
read. Upload failure may coexist with engine status ok; neither implies acceptance.
Known runtime configs are fingerprinted, not served; engine attempts retain status,
timestamps, input hashes and provenance (planned/instance/result), no text/free-form tags.
Worker adapter limit: 64 KiB including projected event; larger captures fail explicitly.
GET /executions (same filters/pagination as /runs) lists worker attempts separately.
RunRecord must have exact v1 fields. image_sha256/text_sha256 are full bare hashes;
image_digest/models_digest allow the existing 'local' sentinel (digest unavailable),
otherwise digest fields require sha256:<64 lowercase hex>. No hash is fabricated.
Free-form JSON, image_ref,
adapter, node and OCR engine strings are validated/discarded, not served; configuration
is represented by a hash. Source-qualified page suffix must equal RunRecord.doc_id.
kind=page_state payload={"stage":"accepted","state":"present","run_id":null};
stages: queued|allocated|outcome|accepted|imported|indexed; states: present|missing|blocked.
kind=stage has page_id:null and payload exactly:
{"stage_id":"boinc-ready","label":"BOINC ready","count":19850,"state":"observed",
 "detail":"Public task totals; underlying cache age unknown.","coverage":"BOINC tasks"}.
These are explicit aggregate SOURCE observations, never synthesized page/artifact rows.
Max 24 independent source/stage identities; label128/detail512/coverage128 chars,
count <= 10^12; unknown requires null count, observed requires an integer.
Aggregate stage_id must not shadow runs/artifacts or independent per-page stage names.
Snapshot appends aggregate stages with source/time provenance in detail; duplicate
stage_ids from independent sources receive @<source-hash> suffixes, never summed.
kind=boinc_results has page_id:null and payload exactly:
{"app":"usnm_ocr","status":"valid","count":1200,"window_hours":336,"reported_hours":72}.
status: valid|inconclusive|invalid|waiting|error. count is BOINC result replicas the
server received in the reported hours of the window, not pages or workunits. One row per
source, app and status, at most 64. They are not in the snapshot; list them with
query boinc_results.
kind=boinc_run has the page's loc:<doc_id> page_id and payload exactly the allowlisted
projection ingest-boinc-journal builds from one job of the BOINC bridge's journal (job_id,
workunit, status = the bridge's stage, plan, attempt, retry_of, bundle, line_job, batch, reason,
language, queued_at, batch_version, engine, scan_sha256, scan_bytes, held, failure, has_error,
result). failure gains engine (class, exit_status, signal) only when the record says how the
engine ended (#1869); the engine's stderr is never kept. One row per source, page and job; the time is when the journal was read. It is not in
the snapshot or in an engine run's counts; list with query boinc_run [--status S] [--page-id P].
query boinc_failures [--source S] counts the jobs whose status is failed, from each job's latest
row: {"items":[{"source","class","profile","jobs","pages"}],"sources":[{"source","jobs"}]}, one
item per source, failure.engine.class (null when the record has none) and engine.profile. jobs
counts jobs, so a page that failed again on a retry counts once per failed job; pages counts
their pages. sources has each source's total of jobs; there is no total across sources, which
may hold the same job.
These statuses remain independent, per source and optional run_id; ok/selected NEVER
implies accepted/imported/indexed. Event time, then lexicographic event_id breaks ties.
Artifact hash/reference and run config/input are immutable within their identities.
Use new artifact version or run identity for changes. Sources remain independent.

Adapters provided: actual worker metadata capture JSON, RunRecord JSON projection,
bounded local cached-scan index/stat, committed ocr-sync ImportRecord JSON
(ingest-import), authoritative release selection/rejection/revocation decisions
(ingest-release), public /v1/hits search provenance receipts (ingest-search),
page provenance reconciliation (trace / query trace / GET /trace), the BOINC bridge's per-job
journal (ingest-boinc-journal --journal DIR: record.json and accepted/result.json only), the dashboard's
hourly throughput history (refresh-live: aggregate stages and BOINC result counts by
app and status) and explicit artifact/page-state/stage evidence.
NOT provided: Parquet/Blob inventory or queue/outcomes Parquet, ocr-local/pages import
ledger, BOINC database rows (workunit and result validation per page), a scheduled journal
export, or live Quickwit index
pointer mutation. Export those authoritative sources independently; do not label a
local catalog ingest as page import.
Missing adapters/sources produce unknown coverage (no fabricated BOINC-ready counts).
Mere worker ok/selected or imported status NEVER implies accepted or published search
inclusion. Release decisions keep accepted, rejected, revoked and unchanged_baseline
outcomes explicit alongside release_id, run_id, import_id, selected_source,
selected_engine, decision_reason, original timestamps and /v1/hits search_receipt.
Snapshot observed_at is newest source observation; null with no evidence, never generation
time. Each stage also has observed_at (null if absent); per-page stage freshness is the
oldest latest observation among its independent sources, never a different stage's clock.
Counts are observed metadata, NOT corpus totals or allocation readiness.

Limits: 16 MiB/10000 events per batch, 64 KiB/line, identifiers 256 chars,
references 512 chars (relative object keys ONLY, no URI/credentials), run strings
8192 chars, 100 rows/page, 1 MiB/response or snapshot, SQLite query deadline 2s,
busy timeout 2s (refresh-live: 60s for the whole run), HTTP socket timeout 3s,
2048-char URI, 10 query parameters.
HTTP is optional read-only numeric loopback, single-request bounded backlog; no SQL.
Catalog uses DELETE rollback journaling so read-only connections do not create WAL/SHM.
Migrate older local WAL catalogs by stopping readers and running --db DB init once.
Do not expose it through an unauthenticated proxy. Local files/exports are trusted
operator inputs; use filesystem access controls, never include text or credentials
in identifiers or references. Retain evidence on durable storage; SQLite is disposable.
ingest-cached-scans explicitly adapts bounded index-full.jsonl slices plus actual local
stat of <scan-root>/<cache-set>/<batch>/<paper>/<date>/<edition>/<sequence>.<jpg|jp2>.
--cache-set keep|buffer is REQUIRED because indexes do not encode set membership.
Producer Sidecar fields iiif_base,user_agent,format,md5 are accepted but free-form fields
are discarded; format determines extension (jpeg defaults for legacy rows). Index alone
does NOT establish presence. Regular file and matching size => present, never verified;
absent/size mismatch => missing. Does not fetch or read image bytes. Original nanosecond
fetched_at and byte length are retained; observed_at is adapter stat observation time.
The condition field distinguishes absent, size_mismatch, non_regular and size_match;
snapshot issues report size mismatches explicitly (not ordinary absent copies).
Original loc_url/download timing are discarded. A fresh immutable --evidence-out is
required for replay/rebuild. For larger indexes, scripts/corpus/scan_cache_inventory.py creates
bounded durable slices/evidence with resumable checkpoints and partial coverage reports.
Artifact payload optionally accepts fetched_at, bytes and condition for source provenance.
Verified imports may supply observed_sha256: it must equal expected sha256 and state must
be verified. Both checksums are retained; the catalog NEVER computes or invents them.
GET /health tests catalog readability only, not pipeline readiness or source freshness.
"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog=HELP,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", required=True, help="local SQLite read model path")
    subs = parser.add_subparsers(dest="command", required=True)
    p = subs.add_parser("ingest", help="transactionally import one immutable evidence JSONL batch")
    p.add_argument("--batch", required=True)
    p = subs.add_parser("ingest-cached-scans", help="bounded cache index + local stat, NOT verification")
    p.add_argument("--index", required=True)
    p.add_argument("--scan-root", required=True)
    p.add_argument("--cache-set", required=True, choices=("keep", "buffer"))
    p.add_argument("--evidence-out", required=True)
    p.add_argument("--batch-id", required=True)
    p.add_argument("--source", required=True)
    p = subs.add_parser("ingest-worker", help="import actual worker metadata_schema:1 capture JSON")
    p.add_argument("--input", required=True)
    p.add_argument("--evidence-out", required=True)
    p.add_argument("--batch-id", required=True)
    p.add_argument("--source", required=True)
    p = subs.add_parser("ingest-boinc-journal",
                        help="import the BOINC bridge's per-job journal as boinc_run evidence")
    p.add_argument("--journal", required=True)
    p.add_argument("--evidence-out", required=True)
    p.add_argument("--batch-id", required=True)
    p.add_argument("--source", required=True)
    p.add_argument("--observed-at")
    p = subs.add_parser("ingest-import", help="import committed ocr-sync ImportRecord JSON as imported stage")
    p.add_argument("--input", required=True)
    p.add_argument("--evidence-out", required=True)
    p.add_argument("--batch-id", required=True)
    p.add_argument("--source", required=True)
    p = subs.add_parser("ingest-release", help="import authoritative release selection/rejection/revocation JSON")
    p.add_argument("--input", required=True)
    p.add_argument("--evidence-out", required=True)
    p.add_argument("--batch-id", required=True)
    p.add_argument("--source", required=True)
    p = subs.add_parser("ingest-search", help="import public /v1/hits JSON response as indexed search provenance")
    p.add_argument("--input", required=True)
    p.add_argument("--evidence-out", required=True)
    p.add_argument("--batch-id", required=True)
    p.add_argument("--source", required=True)
    p.add_argument("--page-id", required=True)
    p.add_argument("--verified-at", required=True)
    p.add_argument("--run-id")
    p.add_argument("--release-id")
    p.add_argument("--import-id")
    p.add_argument("--published-at")
    p = subs.add_parser("trace", help="reconcile page artifact, execution, import, release decision and search provenance")
    p.add_argument("--page-id", required=True)
    p.add_argument("--run-id")
    p = subs.add_parser("acceptance-report", help="read-only fixed-cohort delivery report; independent quality remains unknown")
    p.add_argument("--cohort", required=True, help="JSON array of explicit page_id/run_id pairs (1 to 100)")
    p.add_argument("--index-version", required=True, help="served index version independently observed by the operator")
    p.add_argument("--as-of", required=True, help="report evidence cutoff, with timezone")
    p.add_argument("--max-receipt-age-seconds", type=int, required=True)
    subs.add_parser("init", help="create an empty local catalog; snapshot coverage remains unknown")
    p = subs.add_parser("query", help="bounded page detail or filtered metadata (keyset pagination)")
    p.add_argument("kind", choices=("page", "trace", "run", "execution", "artifact", "page_state", "stage",
                                    "boinc_results", "boinc_run", "boinc_failures", "missing"))
    for name in ("page-id", "source", "engine", "status", "run-id"):
        p.add_argument("--" + name)
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--after", default="")
    p = subs.add_parser("snapshot", help="source-fresh dashboard summary; atomically replace --out")
    p.add_argument("--out")
    p = subs.add_parser("refresh-live", help="the dashboard's kept hourly counts -> one evidence batch -> snapshot")
    p.add_argument("--throughput", required=True, help="the dashboard's throughput.json, read-only")
    p.add_argument("--evidence-dir", required=True, help="where retained batches are kept")
    p.add_argument("--out", required=True)
    p = subs.add_parser("serve", help="optional read-only GET /page?page_id=... and /runs?engine=...")
    p.add_argument("--host", default="127.0.0.1", choices=("127.0.0.1", "::1"))
    p.add_argument("--port", type=int, default=8764)
    args = parser.parse_args(argv)
    try:
        if args.command == "init":
            conn = connect(args.db, writable=True)
            conn.close()
            result = {"schema_version": 1, "initialized": True}
        elif args.command == "ingest":
            result = ingest(args.db, args.batch)
        elif args.command == "ingest-cached-scans":
            result = ingest_cached_scans(args.db, args.index, args.scan_root,
                                         args.evidence_out, args.batch_id, args.source, args.cache_set)
        elif args.command == "ingest-worker":
            result = ingest_worker(args.db, args.input, args.evidence_out, args.batch_id, args.source)
        elif args.command == "ingest-boinc-journal":
            result = ingest_boinc_journal(args.db, args.journal, args.evidence_out, args.batch_id,
                                          args.source, args.observed_at)
        elif args.command == "ingest-import":
            result = ingest_import(args.db, args.input, args.evidence_out, args.batch_id, args.source)
        elif args.command == "ingest-release":
            result = ingest_release(args.db, args.input, args.evidence_out, args.batch_id, args.source)
        elif args.command == "ingest-search":
            result = ingest_search_provenance(
                args.db, args.input, args.evidence_out, args.batch_id, args.source,
                args.page_id, args.verified_at, args.run_id, args.release_id,
                args.import_id, args.published_at)
        elif args.command == "trace":
            result = trace(args.db, args.page_id, args.run_id)
        elif args.command == "acceptance-report":
            with Path(args.cohort).open("rb") as stream:
                require(stat.S_ISREG(os.fstat(stream.fileno()).st_mode),
                        "cohort must be a regular file")
                raw = stream.read(MAX_LINE + 1)
            require(0 < len(raw) <= MAX_LINE, "cohort file must contain at most 64 KiB")
            result = acceptance_report(args.db, load_json(raw), args.index_version,
                                       args.as_of, args.max_receipt_age_seconds)
        elif args.command == "query":
            filters = {key: getattr(args, key) for key in
                       ("page_id", "source", "engine", "status", "run_id") if getattr(args, key)}
            if args.kind == "trace":
                require("page_id" in filters and set(filters) <= {"page_id", "run_id"},
                        "trace requires --page-id and optional --run-id")
                result = trace(args.db, args.page_id, args.run_id)
            elif args.kind in ("page", "missing"):
                require(set(filters) == {"page_id"}, "page/missing requires only --page-id")
                result = (page if args.kind == "page" else plan_missing)(
                    args.db, args.page_id, args.limit, args.after)
            elif args.kind == "boinc_failures":
                result = boinc_failures(args.db, filters)
            else:
                result = query(args.db, args.kind, filters, args.limit, args.after)
        elif args.command == "snapshot":
            result = snapshot(args.db)
            if args.out:
                atomic_snapshot(args.out, result, args.db)
                return 0
        elif args.command == "refresh-live":
            result = refresh_live(args.db, args.throughput, args.evidence_dir, args.out)
        else:
            require(0 <= args.port <= 65535, "invalid port")
            with make_server(args.db, args.host, args.port) as server:
                print(canonical({"listening": server.server_address[:2]}), flush=True)
                server.serve_forever()
            return 0
        print(canonical(result))
        return 0
    except (CatalogError, OSError, sqlite3.Error) as exc:
        # Do not echo raw source values, SQL, request strings or credential-bearing paths.
        if isinstance(exc, CatalogError):
            failure = {"error": str(exc)}
        else:
            failure = {"error": "local catalog I/O or query failure", "cause": failure_cause(exc)}
        print(canonical(failure), file=sys.stderr)
        return 2


def failure_cause(exc):
    """A fixed code such as SQLITE_INTERRUPT or ENOENT, never the message, which can hold paths or SQL."""
    if isinstance(exc, OSError) and exc.errno in errno.errorcode:
        return errno.errorcode[exc.errno]
    return getattr(exc, "sqlite_errorname", None) or type(exc).__name__


if __name__ == "__main__":
    sys.exit(main())
