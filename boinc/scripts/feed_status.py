#!/usr/bin/env python3
"""Read-only BOINC feed monitor; --config runs live collection and durable evaluation.

--delivery-test prints one synthetic line for the end-to-end notification check
(infra/modules/boinc-feed-alerts.bicep); it reads and writes no state.
The original explicit-input CLI remains an offline diagnostic, not monitoring.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import time

REFILL_WARN_S = 6 * 3600
TICK_LIMIT_S = 15 * 60
# Failed ticks in a row before controller_tick and plan_tick fire. A tick that finishes slow is not a
# failure: tick_trend judges durations. One failed tick is often a blip (a hand-off upload timing
# out, the step lock busy) that the next tick recovers.
TICK_FAILURES_TO_FIRE = 3
# Or: the newest tick failed and none has succeeded for this long (feed_collect's `last_ok_at`, from
# a two-hour journal read, so a plan with no success at all in the window counts).
NO_SUCCESS_S = 30 * 60
# A tick still running past this may never finish, so it fires at once (#1698). Main's ticks took up
# to 41 minutes on 18 Nov 2026 and finished, so it is an hour, not twice TICK_LIMIT_S.
TICK_HANG_S = 4 * TICK_LIMIT_S
# Runs in a row that failed with the same error: a sticky failure, which the next tick won't clear.
STICKY_FAILURES = 3
# A plan's tick may wait up to 1800 s for the host's tick lock (controller-tick.sh --lock-wait-secs)
# while its unit already reads as running, and the journal doesn't tell the wait from the run, so a
# plan's running tick is a hang only past the wait plus the live plan's limit.
PLAN_HANG_S = 1800 + TICK_HANG_S
PLAN_CHECK_PREFIX = "plan_"        # plan_discovery and plan_tick:<id>, kept out of `checks`
# feed_collect.PLAN_STATES: the states plan_discovery counts, each a fixed word.
PLAN_STATES_SEEN = ("active", "paused", "draining", "drained", "idle", "unknown")
# The controller's own signals (#1698), opt-in with "controller_signals": true in the config.
CONTROLLER_SIGNAL_CHECKS = ("controller_cap", "ownership_conflict", "controller_progress", "tick_trend")
# What waits on the controller's ticks, so a pause excuses it. dead_letter_growth is on only when the
# config sets "dead_letters_a_day", the pages dead-lettered in 24 hours that it fires over.
CONTROLLER_TICK_CHECKS = ("controller_tick", *CONTROLLER_SIGNAL_CHECKS, "dead_letter_growth")
SIGNAL_FIELDS = ("caps", "ownership_conflicts", "progress", "tick_p90_s")  # feed_collect.SIGNAL_FIELDS
CAP_FIRE_PERCENT = 92              # of any lifetime cap the controller warns about (it warns past 80); above the
                                   # journal soft cap's default high mark (batch_scheduler JOURNAL_HIGH_PERCENT, 90),
                                   # so the soft cap's normal 85-90% band doesn't fire it with the default marks
PROGRESS_STALL_S = 2 * 3600        # nothing published by a live plan with pending work
# The controller source reads two hours of journal; a window that starts later than this can't
# prove two hours without a publication (a controller that only just started, or a full journal).
PROGRESS_COVERAGE_S = PROGRESS_STALL_S - 15 * 60
# tick_trend fires when the p50 of the last hour's ticks is more than TICK_TREND_FACTOR times
# TICK_BASELINE_P50_S for TICK_TREND_HOLD_S. The baseline is the main plan's median tick on 18 Nov 2026
# (660 s, 63 ticks; docs/boinc/server/boundaries-and-monitoring.md has the numbers), not the 7-day
# median (62 s), which mostly predates the 16 Nov change to 150-page refills. 1,320 s is above the p90
# of every day since 16 Nov except the 18th (1,424 s).
TICK_BASELINE_P50_S = 660
TICK_TREND_FACTOR = 2
TICK_TREND_HOLD_S = 3600
# Ticks in the last hour that a median needs (main takes 10 to 40 minutes a tick now): one slow tick
# is controller_tick's hang rule, not a trend.
TICK_TREND_MIN_TICKS = 2
# Ticks are minutes apart: a failure line within a minute of a run's end, without an
# invocation id, is that run's.
TICK_FAILURE_SAME_S = 60
# The same drift across two five-minute guard runs: the refresh runbook's first condition (#1462).
FEEDER_DRIFT_HOLD_S = 10 * 60
# A generally admitted class found bounded with no journal of it (#1715). The cohort tool writes its
# journal just before the policy, and a refresh rewrites the policy in place, so two reads agree first.
ADMISSION_CLOSED_HOLD_S = 10 * 60
# The native Qwen cohort controller (#1441): its timer runs every minute.
COHORT_STALL_S = 15 * 60          # no completed run at all
COHORT_REPORT_MAX_AGE_S = 30 * 60  # runs complete but none reports (the step lock stays busy)
COHORT_FAILURE_RUNS = 3           # failed runs in a row since the last success, not one
NO_WORK_HOLD_S = 3600
COLLECTION_HOLD_S = 3 * 60        # three evaluations in a row
# Statuses of runs that scanned candidates and measured backlog, buffers and the window.
COHORT_SCAN_STATUSES = ("no-fresh-verified-pairs", "current-window-still-eligible",
                        "bounded-gpu-inflight-buffer-full", "refilled-finite-window")
MAX_AGE = 180
MAX_GAP = 180
APP_NAMES = ("usnm_ocr", "usnm_qwen")
DELIVERY_TEST_EVENT = "boinc_feed_delivery_test"
# A planned version rotation (#1687): while the window lasts, cpu_shortage and usnm_ocr_no_work
# don't fire, and a controller source reporting no recent tick (its timer stopped, a long tick by
# hand: feed_collect's no_recent_controller_tick) doesn't count towards collection. Any other
# controller source failure, every other check, and a controller tick that fails, still fire.
ROTATION_FILE = "rotation.json"
ROTATION_MAX_MINUTES = 240
ROTATION_DEFERRED = ("cpu_shortage", "usnm_ocr_no_work", "controller_progress", "main_timer_stopped")
NO_RECENT_TICK = "no_recent_controller_tick"  # feed_collect.NO_RECENT_TICK
# A held-page archive run (#835): every archive unit holds the controller host's tick lock while it
# dispatches and bridges a batch, so the main plan's tick waits and the drain plans skip, and the main
# plan's archive also stops main's timer. Those are the plans that make usnm_ocr workunits, so a run
# leaves the newest one over an hour old most times (20 to 21 Nov 2026). With the controller source's
# archive_runs (feed_collect --archive-runs), usnm_ocr_no_work stays pending while a run lasts and for
# one hold after it ends. It fires as usual when the check was already due before the run began (the
# newest workunit was an hour old by then), once a run has lasted ARCHIVE_PAUSE_MAX_S, or once the
# newest workunit is ARCHIVE_WORKUNIT_MAX_AGE_S old, whatever runs. A main plan's archive run takes at
# most its 90-minute lock wait, its 60-minute budget and a last batch.
ARCHIVE_PAUSE_MAX_S = 3 * 3600
ARCHIVE_WORKUNIT_MAX_AGE_S = 3 * 3600
# A run that ended within a minute paused nothing (an operator's pause: the run skips), so it excuses nothing.
# Not so a pause the run itself recorded, which has a third item, ARCHIVE_PAUSE: that counts however short.
ARCHIVE_MIN_RUN_S = 60
ARCHIVE_PAUSE = "pause"  # feed_collect.ARCHIVE_PAUSE
# The same run seen twice: its start comes from systemd's monotonic clock, converted on each read.
ARCHIVE_MATCH_S = 5
MAX_ARCHIVE_RUNS = 16  # feed_collect.MAX_ARCHIVE_RUNS
# Own clients configured and fresh, but none can prove its capacity (#1698): feed_collect.collect.
NO_PROVEN_CLIENTS = "no_proven_clients"
# The BOINC database's backups and replica (db-backup.md, db-replica.md), opt-in with a
# "dbbackup" source location in the config. Each fires with a fixed reason code.
DB_CHECKS = ("db_replica", "db_dump", "db_binlog", "db_drill")
REPLICA_STOPPED_HOLD_S = 5 * 60   # the IO thread reconnects within seconds after a tunnel blip
REPLICA_LAG_S = 5 * 60
DUMP_MAX_AGE_S = 26 * 3600        # a nightly dump, with two hours of slack
BINLOG_MAX_AGE_S = 15 * 60        # shipped every 5 minutes
DRILL_MAX_AGE_S = 35 * 86400      # a monthly drill, with a few days of slack
# The hand-off root's optional R2 copy (#1898), on only when the config sets "handoff_r2_copy".
# Its timer runs every 30 minutes and a run may take an hour, so two hours without a finished
# copy means runs are being missed. One failed copy is retried by the next run: it fires once
# the last finished copy has stayed a failed one for the hold, which is time and not a count of
# runs, so it can fire while a retry longer than the hold is still running. These are the
# defaults, four and one and a half timer intervals; the config's "handoff_r2_interval_s"
# changes them (feed_collect.collect puts the result in facts["handoff_r2_limits"]).
HANDOFF_R2_MAX_AGE_S = 2 * 3600
HANDOFF_R2_FAILED_HOLD_S = 45 * 60
# The main controller timer left stopped (#2118), on only when the config sets "main_timer_stopped".
# The held-page archive stops the timer for each batch and starts it again in the gap before the
# next, and a failed run can leave it stopped. The condition is the timer inactive with no usnm_ocr
# result unsent, and an evaluation that sees the timer active or work unsent starts the hold again.
# The archive unit sizes a batch for a pause of about ten minutes and starts none once its
# 55-minute budget cannot cover a typical one, so the last batch starts by about minute 45, and the
# longest batch on record took 40 minutes (26 Nov 2026): a whole run counted as one pause ends
# within about 85 minutes. 90 minutes is past that and well inside the three hours
# usnm_ocr_no_work can wait behind a run.
MAIN_TIMER_STOPPED_HOLD_S = 90 * 60
# An enabled held-page archive timer left stopped (#2052), on only when the config sets
# "archive_timer_stopped". With no archive running the dispatch journals grow toward their cap. The
# archive runs themselves stop controller timers only, but pause-timers.sh stops the archive timers
# for maintenance: the longest of its pauses on 23 Dec 2026 took 3 h 50 min. Six hours is past that
# and half of the 12 hours between two runs of the slowest plan's timer. It counts from when systemd
# says the timer stopped, so a gap in evaluations does not start it again. The hold only covers a
# timer enabled a moment before it is started, which counts as stopped since boot.
ARCHIVE_TIMER_STOPPED_S = 6 * 3600
ARCHIVE_TIMER_HOLD_S = 10 * 60
# Free space on the server's root filesystem (#2508), on only when the config sets
# "server_root_disk". A tick failed in submit once the filesystem that holds the hand-off root was
# full, and nothing had said it was filling. The check fires as soon as less than the floor is
# free: space does not come back by itself, so there is no hold. The default is the 50 GB at which
# the Qwen feed already holds shipments (qwen_feed.py --min-free-gb); the config's
# "server_root_disk_min_free_gb" changes it (feed_collect.collect puts the result in
# facts["server_root_disk_limits"]).
ROOT_DISK_MIN_FREE_BYTES = 50 * 1024**3
# Tasks whose container docker_wrapper couldn't stop (#2796), on only when the config sets
# "wrapper_stops". The scan runs once a day, so its last record is stale after two missed runs.
WRAPPER_STOPS_MAX_AGE_S = 50 * 3600
# An own computer whose BOINC client doesn't see a GPU it should have (#1698), on only when the config
# sets "expected_gpus". BOINC looks for GPUs once, when it starts, so a failed detection lasts until
# the next restart. Ten minutes leaves time for someone who is already restarting it.
GPU_UNUSABLE_HOLD_S = 10 * 60
# Old unsent work that no live app version can take, on only when the config sets "unsendable_work".
# The collector already waits six hours for a new workunit (UNSENDABLE_GRACE_S), so this hold only
# covers a window that is being moved.
UNSENDABLE_HOLD_S = 10 * 60
# Which source each check waits on (#1698). An unknown check carries the first of its sources
# that is down as `cause` ("source:server"), and the alert rule raises one alert per cause, not one
# per check: a server source going down turned six checks unknown, and each was its own email.
DEPENDS = (
    ("server", ("qwen_refill_window", "usnm_ocr_no_work", "usnm_qwen_no_work", "cpu_shortage",
                "gpu_shortage", "feeder_allocation", "general_admission", "handoff_r2_copy",
                "main_timer_stopped", "server_root_disk", "wrapper_stops", "unsendable_work")),
    ("controller", ("plan_discovery", "main_timer_stopped", "archive_timer_stopped") + CONTROLLER_TICK_CHECKS),
    ("backlog", ("usnm_ocr_no_work", "usnm_qwen_no_work")),
    ("clients", ("cpu_shortage", "gpu_shortage", "gpu_unusable")),
    ("dbbackup", DB_CHECKS),
)
# A planned maintenance window (#1698): the rotation window's file format, limit and expiry, plus the
# alerts it holds. It names them, so nothing else is held: a check by its code, a source by the
# `source:<name>` its alert has, `collection` for what no source or check accounts for (a reset, a
# model error), or a group. A held check that would fire stays pending and carries
# `maintenance_until`. A held unknown one stays unknown and carries `excused` too, which the alert
# rule already skips. Timers keep running, so what is still wrong at the end fires then.
MAINTENANCE_FILE = "maintenance.json"
MAINTENANCE_SOURCES = tuple("source:" + source for source, _ in DEPENDS)
MAINTENANCE_GROUPS = {"monitor": (*MAINTENANCE_SOURCES, "collection")}  # a rollout of the monitor itself
MAINTENANCE_NAMES = frozenset(("collection", *MAINTENANCE_SOURCES, *(code for _, codes in DEPENDS for code in codes)))
PLAN_TICK_NAME = re.compile(r"plan_tick:(?:[0-9a-f]{8}|[0-9a-f]{16})")  # feed_collect.plan_ticks' ids
MAINTENANCE_MAX_CHECKS = 32
# After a healthy evaluation the collection hold runs down at half the rate it builds, so a
# source that fails most minutes still fires, and a single failed read never does.
COLLECTION_DECAY = 0.5


def atomic_text(path, value):
    """Same-directory replacement; a stable separate lock protects the state inode."""
    path = Path(path)
    pending = path.with_name(path.name + ".new")
    try:
        with pending.open("w") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        pending.replace(path)
        if os.name == "posix":
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        pending.unlink(missing_ok=True)


def atomic_json(path, value):
    atomic_text(path, json.dumps(value, sort_keys=True, allow_nan=False) + "\n")


def qwen_admission(record, facts, now):
    """usnm_qwen_no_work from the native cohort controller: (condition, hold, generation, backlog, reason).

    Qwen work comes from the cohort controller admitting audited units that already exist,
    not from new workunits. Firing: its timer is off, three runs in a row failed, no run
    succeeded for 15 minutes (even while one hangs), no run reported for 30, or, for an hour without one more
    admission, the window was open (time and budget left) with admissible backlog, a host
    below its in-flight buffer and nothing left unsent in the current window. The hour
    restarts with every admission (the generation is the admitted count)."""
    if not isinstance(record, dict) or "error" in record:
        return None, NO_WORK_HOLD_S, None, None, "cohort_unavailable"
    if not record["timer_active"]:
        return True, 0, "timer", None, "cohort_timer_inactive"
    if record["failure_streak"] >= COHORT_FAILURE_RUNS:
        return True, 0, "failed:%d" % record["failing_since"], None, "cohort_run_failed"
    last = record["last_completed_at"]
    # Whether or not a run is in progress: a run that hangs must not hide a stall.
    if last is None or now - last > COHORT_STALL_S:
        return True, 0, "stalled", None, "cohort_stalled"
    report = record["report"]
    if report is None or now - record["report_at"] > COHORT_REPORT_MAX_AGE_S:
        return True, 0, "no_report", None, "cohort_no_report"
    window_open = (report["status"] != "closed-expired-budget-or-release-change"
                   and report["admitted_unique"] < report["limit"]
                   and (facts.get("enabled_until") or 0) > now)
    measured = ("admissible_backlog", "per_host_buffer_limit", "native_gpu_inflight",
                "currently_eligible_unsent_replicas")
    if window_open and report["status"] in COHORT_SCAN_STATUSES and any(report[key] is None for key in measured):
        # A run that scanned must have measured; a missing measurement is not a healthy zero.
        return None, NO_WORK_HOLD_S, None, None, "cohort_report_incomplete"
    backlog = (report["admissible_backlog"] or 0) if window_open else 0
    limit = report["per_host_buffer_limit"]
    inflight = report["native_gpu_inflight"] or {}
    # The controller refills only within the smallest headroom of the hosts it serves.
    capacity = limit is not None and bool(inflight) and all(count < limit for count in inflight.values())
    waiting = (report["currently_eligible_unsent_replicas"] or 0) > 0
    return (backlog > 0 and capacity and not waiting, NO_WORK_HOLD_S, "admitted:%d" % report["admitted_unique"],
            backlog, report["status"])


def rotation_window(raw, now, fields=frozenset({"reason", "started_at", "until"})):
    """The planned rotation from ROTATION_FILE's contents, while it lasts, else None. Anything
    malformed, expired or longer than ROTATION_MAX_MINUTES is no window: alerts as usual."""
    try:
        window = json.loads(raw)
    except (TypeError, ValueError, RecursionError):
        return None
    if (not isinstance(window, dict) or set(window) != fields
            or type(window["until"]) not in (int, float) or type(window["started_at"]) not in (int, float)
            or not isinstance(window["reason"], str) or not 0 < len(window["reason"]) <= 200
            or not window["started_at"] <= now < window["until"]
            or window["until"] - window["started_at"] > ROTATION_MAX_MINUTES * 60):
        return None
    return window


def maintenance_name(name):
    return isinstance(name, str) and (name in MAINTENANCE_NAMES or PLAN_TICK_NAME.fullmatch(name) is not None)


def maintenance_window(raw, now):
    """The planned maintenance from MAINTENANCE_FILE's contents: a rotation_window that also names
    its checks. One name it doesn't know makes it no window, like any other damage."""
    window = rotation_window(raw, now, frozenset({"reason", "started_at", "until", "checks"}))
    if (window is None or not isinstance(window["checks"], list)
            or not 0 < len(window["checks"]) <= MAINTENANCE_MAX_CHECKS
            or not all(maintenance_name(name) for name in window["checks"])):
        return None
    return window


def read_rotation(state_dir, name=ROTATION_FILE):
    """The window file's text, or None when it is missing, unreadable or not UTF-8: no window, and
    the monitor carries on."""
    try:
        return (Path(state_dir) / name).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def start_rotation(state_dir, minutes, reason, now, name=ROTATION_FILE, **fields):
    if not 1 <= minutes <= ROTATION_MAX_MINUTES:
        raise ValueError(f"--minutes is 1 to {ROTATION_MAX_MINUTES}")
    if not 0 < len(reason) <= 200:
        raise ValueError("--reason is 1 to 200 characters")
    window = {"reason": reason, "started_at": now, "until": now + minutes * 60, **fields}
    atomic_json(Path(state_dir) / name, window)
    return window


def start_maintenance(state_dir, minutes, reason, names, now):
    checks = sorted({check for name in names for check in MAINTENANCE_GROUPS.get(name, (name,))})
    unknown = [name for name in checks if not maintenance_name(name)]
    if unknown:
        raise ValueError("--check doesn't know %s; it takes %s, plan_tick:<id>, or the group %s" % (
            ", ".join(unknown), ", ".join(sorted(MAINTENANCE_NAMES)), ", ".join(MAINTENANCE_GROUPS)))
    if not 0 < len(checks) <= MAINTENANCE_MAX_CHECKS:
        raise ValueError(f"--check names 1 to {MAINTENANCE_MAX_CHECKS} checks")
    return start_rotation(state_dir, minutes, reason, now, MAINTENANCE_FILE, checks=checks)


def end_rotation(state_dir, name=ROTATION_FILE):
    path = Path(state_dir) / name
    existed = path.exists()
    path.unlink(missing_ok=True)
    return existed


def archive_runs(reported, remembered, now):
    """The held-page archive runs that can still excuse usnm_ocr_no_work, as [started_at, ended_at or
    None, seen_at], with a fourth item for one that failed (True) or that is a pause the run recorded
    (ARCHIVE_PAUSE). `reported` is the controller source's archive_runs (each unit's latest run), None
    without it; `remembered` the previous evaluation's. systemd keeps only a unit's latest run, so an
    earlier one is kept here. A run remembered as running that isn't reported running now (its unit
    ran again, a hand-run unit went, or the source is down) is taken to have ended when last seen."""
    runs = []
    for run in remembered if isinstance(remembered, list) else ():
        if (isinstance(run, list) and len(run) in (3, 4) and type(run[0]) is int and type(run[2]) is int
                and (len(run) == 3 or run[3] is True or run[3] == ARCHIVE_PAUSE)
                and (run[1] is None or type(run[1]) is int)
                and 0 <= run[0] <= (run[0] if run[1] is None else run[1]) <= run[2] <= now):
            runs.append(list(run))
    seen = []
    for entry in reported if isinstance(reported, list) else ():
        # feed_collect checked the document; anything else is left out, so it excuses nothing.
        if not (isinstance(entry, list) and len(entry) in (2, 3) and type(entry[0]) is int
                and (len(entry) == 2 or type(entry[2]) is bool or entry[2] == ARCHIVE_PAUSE)
                and (entry[1] is None or type(entry[1]) is int)
                and 0 <= entry[0] <= (entry[0] if entry[1] is None else entry[1]) <= now):
            continue
        start, end = entry[:2]
        failed = len(entry) == 3 and entry[2] is True and end is not None
        # The closest unmatched start: two units can start seconds apart.
        run = min((r for r in runs if abs(r[0] - start) <= ARCHIVE_MATCH_S
                   and not any(r is s for s in seen)), key=lambda r: abs(r[0] - start), default=None)
        if run is None:
            run = [start, end, now]
            runs.append(run)
        run[1], run[2] = end, now
        if len(entry) == 3:
            del run[3:]  # a report that carries the outcome decides it; one without keeps what is remembered
        if failed:
            run.append(True)  # a failed run excuses nothing (archive_excuse)
        elif entry[2:] == [ARCHIVE_PAUSE]:
            run.append(ARCHIVE_PAUSE)
        seen.append(run)
    for run in runs:
        if run[1] is None and not any(run is r for r in seen):
            run[1] = run[2]
    kept = [run for run in runs if (now - run[0] <= ARCHIVE_PAUSE_MAX_S if run[1] is None else
                                    now - run[1] < NO_WORK_HOLD_S and run[1] - run[0] <= ARCHIVE_PAUSE_MAX_S)]
    # Past the limit the ones that ended first go, never one still under way (its end is None).
    kept.sort(key=lambda run: (run[1] is None, run[1] or 0, run[0]))
    return sorted(kept[-MAX_ARCHIVE_RUNS:], key=lambda run: run[0])


def archive_excuse(runs, latest, now):
    """Until when usnm_ocr_no_work waits for a held-page archive run, at the latest, or None when no
    run excuses it. A run excuses the gap when its span overlapped the no-work window (it began
    before the check came due, `latest` plus the hold, and was still running at `latest` or ended
    after it), so one in progress during the gap waits until it ends plus a hold of grace. A run
    still going counts for ARCHIVE_PAUSE_MAX_S; an ended one must have lasted ARCHIVE_MIN_RUN_S (a
    recorded pause: any time) to ARCHIVE_PAUSE_MAX_S and must not have failed (a failed run proves nothing about why the plans
    published no workunit). Hard cap, so a stuck archive can't hide no-work for ever: never past
    ARCHIVE_WORKUNIT_MAX_AGE_S after the newest workunit."""
    if latest is None or now - latest >= ARCHIVE_WORKUNIT_MAX_AGE_S:
        return None
    ends = []
    for start, end, _, *kind in runs:
        shortest = 0 if kind == [ARCHIVE_PAUSE] else ARCHIVE_MIN_RUN_S
        if start >= latest + NO_WORK_HOLD_S:
            continue  # the check was due before this run paused anything
        if end is None and now - start < ARCHIVE_PAUSE_MAX_S:
            ends.append(start + ARCHIVE_PAUSE_MAX_S + NO_WORK_HOLD_S)
        elif (end is not None and kind != [True] and end > latest and now < end + NO_WORK_HOLD_S
              and shortest <= end - start <= ARCHIVE_PAUSE_MAX_S):
            ends.append(end + NO_WORK_HOLD_S)
    return min(max(ends), latest + ARCHIVE_WORKUNIT_MAX_AGE_S) if ends else None


def evaluate(facts, previous, now, monotonic, boot_id, config_id, rotation=None, maintenance=None):
    """Durations require uninterrupted, fresh observations; never bridge an unknown gap.
    `rotation` is a current rotation_window: ROTATION_DEFERRED checks wait for its end.
    `maintenance` is a current maintenance_window: the checks it names do."""
    if (not isinstance(previous, dict)
            or type(previous.get("time", 0)) not in (int, float)
            or type(previous.get("monotonic", 0)) not in (int, float)
            or type(previous.get("last_failure_at", 0)) not in (int, float)
            or type(previous.get("maintenance_failure_at", 0)) not in (int, float)
            or not isinstance(previous.get("conditions", {}), dict)):
        previous = {}
    if not all(0 <= previous.get(key, 0) <= previous.get("time", now) for key in (
            "last_failure_at", "maintenance_failure_at")):
        previous = {}
    continuous = (previous.get("schema_version") == 1
                  and previous.get("config_id") == config_id
                  and previous.get("boot_id") == boot_id)
    wall = now - previous.get("time", now)
    mono = monotonic - previous.get("monotonic", monotonic)
    continuous = continuous and 0 < wall <= MAX_GAP and 0 < mono <= MAX_GAP and abs(wall - mono) <= 5
    old = previous.get("conditions", {}) if continuous else {}
    conditions, checks = {}, []

    deferred_until = rotation["until"] if rotation else None
    held_names = frozenset(maintenance["checks"]) if maintenance else frozenset()
    # In a rotation the controller may be missing a tick on purpose; nothing else is excused.
    excused = bool(rotation) and facts.get("sources", {}).get("controller", {}).get("reason") == NO_RECENT_TICK
    down = set()
    for name, source in facts.get("sources", {}).items():
        if isinstance(source, dict) and source.get("state") != "fresh":
            down.add("clients" if name.startswith("client") else name)
    # No own client configured, or none that can prove its capacity (#1698): the clients' cause.
    if set(facts.get("supply_errors", {}).values()) & {"no_own_clients_configured", NO_PROVEN_CLIENTS}:
        down.add("clients")
    if excused and "source:controller" not in held_names:
        down.discard("controller")  # a window that holds the controller still needs it as a cause

    def cause(code):
        # Admissions come from the server source's cohort record, not the backlog source.
        found = ["source:" + source for source, codes in DEPENDS if source in down and code in codes
                 and not (source == "backlog" and code == "usnm_qwen_no_work" and facts.get("qwen_admission"))]
        # A source under maintenance must not hide another that is down too.
        return next((source for source in found if source not in held_names), found[0] if found else None)

    def check(code, condition, hold=0, generation=None, archive_until=None, started=None, **measurements):
        # `started`: when the condition began, for a check that times its own parts.
        prior = old.get(code, {})
        if not isinstance(prior, dict):
            prior = {}
        since = prior.get("since", now) if (
            condition is True and prior.get("active") and prior.get("generation") == generation) else now
        # A corrupt or future-dated timer is not an elapsed duration.
        if not isinstance(since, (int, float)) or not 0 <= since <= now:
            since = now
        if started is not None:
            since = started
        duration = now - since if condition is True else 0
        rotated = code in ROTATION_DEFERRED and deferred_until is not None and now < deferred_until
        archived = archive_until is not None and now < archive_until
        named = code in held_names
        deferred = rotated or archived or named
        state = ("unknown" if condition is None else
                 "firing" if condition and duration >= hold and not deferred else
                 "pending" if condition else "healthy")
        if rotated and condition:
            measurements["rotation_until"] = deferred_until
        if archived and condition:
            measurements["archive_until"] = archive_until
        if named and condition:
            measurements["maintenance_until"] = maintenance["until"]
        if state == "unknown" and cause(code):
            measurements["cause"] = cause(code)
        if state == "unknown" and (named or cause(code) in held_names):
            measurements.update(excused=True, maintenance_until=maintenance["until"])
        if state == "unknown" and excused and code in CONTROLLER_TICK_CHECKS:
            # Paused on purpose in a rotation: still unknown, but no alert row (#1687, #1698).
            measurements["excused"] = True
        conditions[code] = {"active": condition is True, "since": since, "generation": generation}
        checks.append({"code": code, "state": state, "duration_s": int(duration),
                       "threshold_s": hold, **measurements})

    # GPU hosts that are asking for work and have none to run: idle slots on the own hosts with fewer
    # eligible results than slots (gpu_shortage's condition). usnm_qwen_no_work and qwen_refill_window
    # fire only once that has held for NO_WORK_HOLD_S; None, nothing proven about the hosts, never fires.
    # Held-page archive runs (#835), kept across evaluations: the source shows only each unit's latest.
    archived_runs = archive_runs(facts.get("archive_runs"), previous.get("archive_runs"), now)
    gpu = facts.get("supply", {}).get("gpu")
    gpu_idle = gpu is not None and gpu["idle"] > 0 and gpu["eligible"] < gpu["idle"]
    deadline = facts.get("enabled_until")
    check("qwen_refill_window",
          None if deadline is None else deadline - now <= REFILL_WARN_S and gpu_idle, NO_WORK_HOLD_S,
          remaining_s=None if deadline is None else deadline - now, gpu_idle=gpu_idle)
    for app in APP_NAMES:
        backlog = facts.get("backlogs", {}).get(app)
        latest = facts.get("last_workunits", {}).get(app)
        if app == "usnm_qwen" and facts.get("qwen_admission"):
            no_work, hold, generation, backlog, reason = qwen_admission(facts.get("cohort"), facts, now)
            # Whatever the cohort controller's trouble (a run that didn't report, a stalled timer),
            # it is an alert only while GPU hosts that ask for work sit idle, for an hour.
            if no_work is True:
                no_work, hold = gpu_idle, max(hold, NO_WORK_HOLD_S)
            check(app + "_no_work", no_work, hold, generation=generation, backlog=backlog,
                  last_workunit_at=latest, reason=reason, gpu_idle=gpu_idle)
            continue
        # None is unavailable, zero is a successfully queried app with no workunit yet.
        no_work = None if backlog is None or latest is None or latest > now else backlog > 0
        if app == "usnm_qwen" and no_work is True:
            no_work = gpu_idle  # the same gate as the cohort path: only GPU hosts asking for work, idle
        excuse = archive_excuse(archived_runs, latest, now) if app == "usnm_ocr" and no_work is True else None
        check(app + "_no_work", no_work, NO_WORK_HOLD_S, generation=latest, archive_until=excuse, backlog=backlog,
              last_workunit_at=latest, **({"gpu_idle": gpu_idle} if app == "usnm_qwen" else {}))
    # Own hosts left out because their running tasks can't be counted (#1698), only when there are any.
    excluded = {"excluded_hosts": facts["excluded_hosts"]} if facts.get("excluded_hosts") else {}
    for resource in ("cpu", "gpu"):
        supply = facts.get("supply", {}).get(resource)
        check(resource + "_shortage", None if supply is None else supply["eligible"] < supply["idle"],
              1800, idle_slots=None if supply is None else supply["idle"],
              eligible_results=None if supply is None else supply["eligible"],
              reason=facts.get("supply_errors", {}).get(resource), **excluded)
    tick = facts.get("tick")
    failure_at = tick.get("last_failure_at", 0) if tick else 0
    new_failure = failure_at > previous.get("last_failure_at", 0)
    maintenance_at = previous.get("maintenance_failure_at", 0)
    streak = None if tick is None else tick.get("failed_in_a_row")
    if tick is None:
        tick_condition = None
    elif streak is None:
        # A collector from before the streak: any failure fires, as it always did.
        tick_condition = new_failure or tick["ok"] is False or tick["seconds"] > TICK_LIMIT_S
    else:
        # A failed tick is often a blip that the next recovers (a hand-off upload timing out, the
        # step lock busy), so the check fires from the third in a row, or when the newest failed
        # and none has succeeded for NO_SUCCESS_S (tick_fires). A tick still running past the limit
        # may never finish: it doesn't wait for either. A maintenance unit (the held-page
        # archive) runs every few hours, so its failure counts only when it left the controller not
        # ticking: no success for NO_SUCCESS_S. Its other failures show in controller_cap.
        maintenance_at = max(maintenance_at, tick["maintenance_failure_at"])
        # Unresolved until a controller tick succeeds after it: held across evaluations, and
        # cleared by the next good tick, not by being seen once.
        unresolved = tick["maintenance_failure_at"] > (tick.get("last_ok_at") or 0)
        tick_condition = (tick_fires(tick, now) or (unresolved and no_success(tick, now))
                          or (tick["ok"] is None and tick["seconds"] > TICK_HANG_S))
    # The newest failure's class (feed_collect.FAILURE_REASONS), never its text (#1698).
    repeats = None if tick is None else tick.get("same_error_in_a_row")
    reason = None if tick is None else tick.get("reason") or tick.get("last_hour_reason")
    # The step a step_failed run stopped at (feed_collect.FAILURE_STEPS), from the same run as the reason.
    step = None if tick is None else tick.get("step") if tick.get("reason") else tick.get("last_hour_step")
    check("controller_tick", tick_condition,
          seconds=None if tick is None else tick["seconds"], failed_in_a_row=streak,
          failed_last_hour=None if tick is None else tick.get("failed_last_hour"),
          reason=reason, same_error_in_a_row=repeats, **({} if step is None else {"step": step}),
          sticky=repeats is not None and repeats >= STICKY_FAILURES)
    if facts.get("controller_signals"):
        controller_signals(check, tick, now)
    limit = facts.get("dead_letters_a_day")
    if limit is not None:
        letters = None if tick is None else tick.get("dead_letters_last_day")
        check("dead_letter_growth", None if letters is None else letters > limit, results=letters,
              reason="not_reported" if tick is not None and letters is None else None)
    plan_checks(check, facts, now)
    if facts.get("dbbackup_checks"):
        db_checks(check, facts.get("dbbackup"), now)
    guard = facts.get("feeder_allocation")
    if guard is not None:
        # Opt-in (#1462). Maintenance skips the comparison, so it is unknown, like any unproven allocation.
        drift = {"match": False, "drift": True}.get(guard["status"])
        check("feeder_allocation", drift, FEEDER_DRIFT_HOLD_S,
              generation=guard["reason"] + ":" + ",".join(map(str, guard["app_ids"])),
              reason=guard["reason"], app_ids=guard["app_ids"])
    copy = facts.get("handoff_r2_copy")
    if copy is not None:
        handoff_r2_check(check, copy, now, facts.get("handoff_r2_limits"))
    disk = facts.get("server_root_disk")
    if disk is not None:
        root_disk_check(check, disk, facts.get("server_root_disk_limits"))
    stops = facts.get("wrapper_stops")
    if stops is not None:
        wrapper_stops_check(check, stops, now)
    gpus, gpus_since = facts.get("gpu_unusable"), {}
    if gpus is not None:
        gpus_since = missing_since(gpus["missing"], previous.get("gpus_missing_since") if continuous else None, now)
        gpu_unusable_check(check, gpus, gpus_since, now)
    unsendable = facts.get("unsendable_work")
    if unsendable is not None:
        unsendable_check(check, unsendable, now)
    stopped = facts.get("main_timer_stopped")
    if stopped is not None:
        main_timer_check(check, stopped)
    archives = facts.get("archive_timer_stopped")
    if archives is not None:
        archive_timer_check(check, archives["timers"], now)
    admission = facts.get("general_admission")
    if admission is not None:
        # Opt-in (#1715): a class the newest cohort journal left generally admitted that the policy
        # now bounds or lacks. An unreadable journal is unknown.
        closed = {"match": False, "closed": True}.get(admission["status"])
        check("general_admission", closed, ADMISSION_CLOSED_HOLD_S,
              generation=admission["reason"] + ":" + ",".join(admission["plan_classes"]),
              reason=admission["reason"], plan_classes=admission["plan_classes"])
    errors = [e for e in facts.get("errors", []) if not (excused and e == "controller")]
    unknown = errors or [c["code"] for c in checks if c["state"] == "unknown"
                         and not (excused and c["code"] in CONTROLLER_TICK_CHECKS)]
    # What a cause row in the alert doesn't already name: the alert sends collection only for these.
    # A held check sends no row, so it names nothing for the alert.
    causes = {c["cause"] for c in checks if "cause" in c and "maintenance_until" not in c}
    by_code = {c["code"]: c for c in checks}

    def source_of(item):
        return "source:" + ("clients" if item.startswith("client_") or item.endswith(
            ("_no_own_clients_configured", "_" + NO_PROVEN_CLIENTS)) else item)

    def covered(item):
        return "cause" in by_code[item] if item in by_code else source_of(item) in causes

    # What the maintenance window doesn't hold. An unknown check outside it always counts, beside the
    # errors: the alert sends unknown checks only while collection fires. A window that names
    # collection holds what is neither a source nor a check, and the reset.
    def held(fault):
        """Whether the window holds an error, a check unknown for no other cause, or a reset."""
        if fault in by_code:
            return fault in held_names
        if source_of(fault) in MAINTENANCE_SOURCES:
            return source_of(fault) in held_names
        # Another cpu_ or gpu_ error is why that shortage check is unknown.
        return (fault[:4] in ("cpu_", "gpu_") and fault[:4] + "shortage" in held_names
                or "collection" in held_names)

    reset, outstanding, reported = not continuous, unknown, unknown
    if maintenance:
        reset = reset and "collection" not in held_names
        unheld = [e for e in errors if not held(e)]
        unproven = [c["code"] for c in checks if c["state"] == "unknown" and not c.get("excused")]
        # Both keep collection's time. Its row counts the errors first, as it does without a window.
        outstanding, reported = unheld + unproven, unheld or unproven
    # Held: one failed source run (a single unknown evaluation) is not worth an email.
    # Its time is kept apart from the condition timers a reset clears, so resets that
    # recur (an evaluator running only every few minutes, configs changing) still fire.
    # It adds monotonic time within one boot only, so a wall-clock jump can't fire it
    # early; across a reboot it adds nothing for that step.
    # A healthy evaluation runs the hold down (COLLECTION_DECAY) rather than clearing it.
    step = monotonic - previous.get("monotonic", monotonic) if previous.get("boot_id") == boot_id else 0
    step = step if 0 < step <= 10 ** 9 else 0

    def collection_hold(held, unhealthy):
        """(elapsed, None when healthy; what to carry to the next evaluation)."""
        if held is not None and (type(held) not in (int, float) or not 0 <= held <= 10 ** 9):
            held = None
        if unhealthy:
            elapsed = held + step if held is not None else 0
            return elapsed, elapsed
        carried = max(0, min(held, COLLECTION_HOLD_S) - COLLECTION_DECAY * step) if held is not None else 0
        return None, carried if carried > 0 and previous.get("boot_id") == boot_id else None

    unhealthy = bool(unknown) or not continuous
    before = previous.get("collection_elapsed")
    elapsed, carried = collection_hold(before, unhealthy)
    # Each fault's own time, window or not. A window that opens during an outage, or names other
    # checks than the last one, starts from the longest of the faults it doesn't hold.
    faults = {*errors, *(c["code"] for c in checks if c["state"] == "unknown" and "cause" not in c
                         and not (excused and c["code"] in CONTROLLER_TICK_CHECKS)),
              *(() if continuous else ("reset",))}
    timed = previous.get("collection_faults")
    timed = timed if isinstance(timed, dict) else None
    fault_times = {fault: collection_hold((timed or {}).get(fault), fault in faults)[1]
                   for fault in sorted(faults | set(timed or {}))}
    # In a maintenance window what it doesn't hold is timed apart, so one failed read outside the
    # window still waits its hold. The full time runs on, and is what counts once the window ends.
    outside, outside_carried = elapsed, None
    if maintenance:
        if previous.get("collection_outside_checks") == maintenance["checks"]:
            started = previous.get("collection_outside")
        elif timed is None:   # a state from before this was kept: early rather than late
            started = before
        else:
            started = max((value for fault, value in timed.items()
                           if type(value) in (int, float) and not held(fault)), default=None)
        outside, outside_carried = collection_hold(started, bool(outstanding) or reset)
    checks.append({"code": "collection",
                   "state": ("firing" if outside is not None and outside >= COLLECTION_HOLD_S else "pending")
                   if unhealthy else "healthy", "duration_s": int(elapsed or 0),
                   "threshold_s": COLLECTION_HOLD_S, "reset": not continuous,
                   "uncovered": (sum(not covered(item) for item in reported
                                     if not (item in by_code and "collection" in held_names)) + reset)
                   if unhealthy else 0,
                   **({"maintenance_until": maintenance["until"]}
                      if maintenance and unhealthy and outside is None else {})})
    # The plans' checks (#1690) ride beside the others, not in them: the dashboard accepts only the
    # check codes it knows and one per plan can't be listed, so it reads `checks` as before and
    # ignores `plan_checks`; the alert reads both.
    document = {"schema_version": 1, "event": "boinc_feed_health", "observed_at": now,
                "max_age_s": MAX_AGE,
                "checks": [c for c in checks if not c["code"].startswith(PLAN_CHECK_PREFIX)],
                "sources": facts.get("sources", {}),
                "healthy": all(c["state"] == "healthy" for c in checks)}
    if any(c["code"].startswith(PLAN_CHECK_PREFIX) for c in checks):
        document["plan_checks"] = [plan_row(c) for c in checks if c["code"].startswith(PLAN_CHECK_PREFIX)]
    if rotation:
        document["rotation"] = {"reason": rotation["reason"], "until": rotation["until"]}
    if maintenance:
        document["maintenance"] = {key: maintenance[key] for key in ("reason", "until", "checks")}
    state = {"schema_version": 1, "config_id": config_id, "boot_id": boot_id,
             "time": now, "monotonic": monotonic, "conditions": conditions,
             "last_failure_at": max(failure_at, previous.get("last_failure_at", 0)),
             "maintenance_failure_at": maintenance_at,
             "collection_elapsed": carried, "archive_runs": archived_runs,
             **({"gpus_missing_since": gpus_since} if gpus_since else {}),
             "collection_faults": {fault: value for fault, value in fault_times.items() if value is not None},
             **({"collection_outside": outside_carried, "collection_outside_checks": maintenance["checks"]}
                if maintenance else {})}
    return document, state


def main_timer_check(check, stopped):
    """main_timer_stopped (#2118): the main controller timer inactive while no usnm_ocr result is
    unsent, held for MAIN_TIMER_STOPPED_HOLD_S. An active timer or unsent work is healthy whatever
    the other value is. Otherwise a value that is missing makes it unknown."""
    active, unsent = stopped["timer_active"], stopped["unsent"]
    known = {} if unsent is None else {"unsent": unsent}
    if stopped.get("sendable") is not None:
        known["sendable"] = stopped["sendable"]
    if active is True or (unsent is not None and unsent > 0):
        check("main_timer_stopped", False, **known)
    elif active is None:
        check("main_timer_stopped", None, reason="timer_state_not_reported", **known)
    elif unsent is None:
        check("main_timer_stopped", None, reason="unsent_unavailable")
    else:
        check("main_timer_stopped", True, MAIN_TIMER_STOPPED_HOLD_S, generation="timer_stopped",
              reason="timer_stopped", **known)


def archive_timer_check(check, timers, now):
    """archive_timer_stopped (#2052): an enabled archive timer that has not been active for
    ARCHIVE_TIMER_STOPPED_S. `seconds` is how long the one stopped longest has been, also while that
    is under the limit; a timer an operator disabled is not counted."""
    if timers is None:
        check("archive_timer_stopped", None, reason="timer_state_not_reported")
        return
    since = timers["stopped_since"]
    age = None if since is None else max(0, now - since)
    check("archive_timer_stopped", age is not None and age >= ARCHIVE_TIMER_STOPPED_S, ARCHIVE_TIMER_HOLD_S,
          seconds=age, enabled=timers["enabled"], stopped=timers["stopped"],
          reason=None if age is None else "archive_timer_stopped")


def root_disk_check(check, disk, limits=None):
    """server_root_disk (#2508) from the server source's statvfs record: fires at once while the
    root filesystem has less than the floor free. A path that can't be measured, or a server
    source that doesn't report one, proves nothing and is unknown."""
    floor = (limits or {}).get("min_free_bytes", ROOT_DISK_MIN_FREE_BYTES)
    if disk["status"] != "ok":
        check("server_root_disk", None, reason=disk["reason"])
        return
    low = disk["free_bytes"] < floor
    check("server_root_disk", low, generation="root_disk_low" if low else None,
          reason="root_disk_low" if low else None, free_gb=round(disk["free_bytes"] / 1024**3, 1),
          threshold_gb=round(floor / 1024**3, 1))


def wrapper_stops_check(check, stops, now):
    """wrapper_stops (#2796) from the server source's record of the daily scan: fires while the last
    scan found a task whose container kept running although BOINC had suspended or ended it, or a
    version built without the fix. A fault stays until the next day's scan finds none. No scan, or
    an old one, is as bad: the check is turned on only with the scan's timer."""
    if stops["status"] == "unknown":
        missing = stops["reason"] == "scan_missing"
        check("wrapper_stops", True if missing else None, generation=stops["reason"], reason=stops["reason"])
        return
    age = max(0, now - stops["until"])
    if stops["status"] == "fault":
        check("wrapper_stops", True, generation=stops["reason"], reason=stops["reason"], seconds=age,
              results=stops["results"], hosts=stops["hosts"], versions=stops["versions"])
    elif age > WRAPPER_STOPS_MAX_AGE_S:
        check("wrapper_stops", True, generation="scan_stale", reason="scan_stale", seconds=age)
    else:
        check("wrapper_stops", False, seconds=age)


def missing_since(missing, remembered, now):
    """When each "host N: GPU" in `missing` was first seen missing without a break. `remembered` is
    the previous evaluation's answer, or None after a reset."""
    remembered = remembered if isinstance(remembered, dict) else {}
    return {name: since if type(since := remembered.get(name)) in (int, float) and 0 <= since <= now else now
            for name in missing}


def gpu_unusable_check(check, gpus, since, now):
    """gpu_unusable (#1698): an own client has not reported an expected GPU for GPU_UNUSABLE_HOLD_S.
    Each GPU has its own time (`since`, from missing_since), so one computer can't inherit another's,
    and a firing check names only those missing that long. A missing GPU counts whatever the other
    clients say. Otherwise a client that can't be read, or doesn't report its GPUs, makes the check
    unknown."""
    if gpus["missing"]:
        lasting = [name for name in gpus["missing"] if now - since[name] >= GPU_UNUSABLE_HOLD_S]
        named = lasting or gpus["missing"]
        check("gpu_unusable", True, GPU_UNUSABLE_HOLD_S, started=min(since.values()), reason="gpu_missing",
              hosts=len({name.split(":")[0] for name in named}), missing_gpus=named)
    else:
        check("gpu_unusable", None if gpus["unknown"] else False, GPU_UNUSABLE_HOLD_S, reason=gpus["unknown"])


def unsendable_check(check, work, now):
    """unsendable_work: unsent workunits older than the collector's grace time that no live app version
    can take, from the server source. `seconds` is the age of the oldest, `batches` the largest groups,
    `sendable` the unsent results that some version can take, by app and in total."""
    if work["status"] != "ok":
        check("unsendable_work", None, UNSENDABLE_HOLD_S, reason=work["reason"])
        return
    sendable = {"sendable": sum(work["sendable"].values()), "sendable_by_app": work["sendable"]}
    if not work["workunits"]:
        check("unsendable_work", False, UNSENDABLE_HOLD_S, workunits=0, results=0, **sendable)
        return
    check("unsendable_work", True, UNSENDABLE_HOLD_S, reason="no_version_takes_it", workunits=work["workunits"],
          results=work["results"], seconds=max(0, now - work["oldest_created_at"]),
          batches=[f"{group['app']} batch {group['batch']}: {group['workunits']}" for group in work["groups"]],
          **sendable)


def handoff_r2_check(check, copy, now, limits=None):
    """handoff_r2_copy (#1898) from the server source's record of the copy's status file. No
    status file is as bad as an old one, since the check is turned on only with the timer; a
    file that can't be read, or a server source that doesn't report one, proves nothing. A copy
    whose timer is not installed or not on ("off") is not configured: healthy, no alert."""
    limits = limits or {}
    max_age = limits.get("max_age_s", HANDOFF_R2_MAX_AGE_S)
    failed_hold = limits.get("failed_hold_s", HANDOFF_R2_FAILED_HOLD_S)
    if copy["status"] == "off":
        check("handoff_r2_copy", False, reason="not_configured")
        return
    if copy["status"] == "unknown":
        missing = copy["reason"] == "status_missing"
        check("handoff_r2_copy", True if missing else None, generation=copy["reason"], reason=copy["reason"])
        return
    age = max(0, now - copy["finished_at"])
    if age > max_age:
        check("handoff_r2_copy", True, generation="copy_stale", reason="copy_stale", seconds=age)
    elif copy["status"] == "failed":
        check("handoff_r2_copy", True, failed_hold, generation="copy_failed", reason="copy_failed",
              seconds=age)
    else:
        check("handoff_r2_copy", False, seconds=age)


def db_checks(check, parts, now):
    """db_replica, db_dump, db_binlog and db_drill from the dbbackup source. Without the source
    they are unknown and wait on source:dbbackup; a part that failed is unknown with its code."""
    if parts is None:
        for code in DB_CHECKS:
            check(code, None)
        return
    replica = parts["replica"]
    lag = replica.get("lag_s")
    if "error" in replica:
        check("db_replica", None, reason=replica["error"])
    elif lag is not None and lag > REPLICA_LAG_S:
        # Lag already over the limit fires at once, whatever the threads do now.
        check("db_replica", True, generation="lag", reason="replica_lag", seconds=lag)
    elif not replica["io_running"]:
        # One timer for "a thread stopped": IO flapping while SQL stays stopped doesn't restart it.
        check("db_replica", True, REPLICA_STOPPED_HOLD_S, generation="stopped", reason="replica_io_stopped",
              seconds=replica["lag_s"])
    elif not replica["sql_running"]:
        check("db_replica", True, REPLICA_STOPPED_HOLD_S, generation="stopped", reason="replica_sql_stopped",
              seconds=replica["lag_s"])
    elif replica["lag_s"] is None:
        check("db_replica", None, reason="replica_lag_unknown")
    else:
        check("db_replica", False, generation="lag", seconds=lag)
    r2 = parts["r2"]
    for code, field, limit, name in (("db_dump", "newest_dump_at", DUMP_MAX_AGE_S, "dump"),
                                     ("db_binlog", "newest_binlog_at", BINLOG_MAX_AGE_S, "binlog")):
        if "error" in r2:
            check(code, None, reason=r2["error"])
        elif r2[field] is None:
            check(code, True, reason=name + "_missing")
        else:
            age = max(0, now - r2[field])
            check(code, age > limit, reason=name + "_stale" if age > limit else None, seconds=age)
    drill = parts["drill"]
    if "error" in drill:
        # No drill on record is as bad as an old one; an unreadable record proves nothing.
        missing = drill["error"] == "drill_missing"
        check("db_drill", True if missing else None, reason=drill["error"])
    else:
        age = max(0, now - drill["finished_at"])
        reason = "drill_failed" if not drill["pass"] else "drill_stale" if age > DRILL_MAX_AGE_S else None
        check("db_drill", reason is not None, generation=reason, reason=reason, seconds=age)


def plan_row(check):
    """A plan check as it is logged: the evaluator's line is one syslog message, so a healthy
    plan carries only its state, and a failing one the numbers that explain it."""
    row = {key: value for key, value in check.items() if value is not None and key != "threshold_s"}
    if check["state"] == "healthy" and not check.get("failed_in_a_row") and not check.get("failed_last_hour"):
        for key in ("seconds", "failed_in_a_row", "failed_last_hour", "same_error_in_a_row", "sticky"):
            row.pop(key, None)
    return row


def no_success(tick, now):
    """No tick has succeeded for NO_SUCCESS_S: the newest succeeded that long ago, or none did in
    feed_collect's two-hour read. A collector from before `last_ok_at` can't say.

    A run skipped on purpose (`skipped_at`, a held-page archive running) is not a tick: a plan
    skipped since its newest failure hasn't had the chance to succeed, so that failure waits for
    the plan's next real tick (one that fails again counts as before). An older skip starts the
    clock like a success would: the time the plan sat skipped isn't time without success."""
    if "last_ok_at" not in tick:
        return False
    skipped = tick.get("skipped_at")
    if skipped is not None and skipped >= tick.get("controller_failure_at", 0):
        return False
    start = max((at for at in (tick["last_ok_at"], skipped) if at is not None), default=None)
    return start is None or now - start >= NO_SUCCESS_S


def failed_and_waited(tick, now, hold=NO_SUCCESS_S):
    """The newest run failed and the unit has had `hold` since then to succeed and didn't: the
    clock starts at the newest failure, not at the last success, so one failed tick never fires
    on the time the ticks before it took (29 Nov: main's 11:19 failure fired at 11:27, 30 minutes
    after its last success at 10:56, while its next tick hadn't started). A run in progress, or
    a pause, is waited for: a hung one is TICK_HANG_S's (and PLAN_HANG_S's) to fire."""
    if tick["ok"] is None:
        return False
    failure = tick.get("controller_failure_at")
    if not failure or "last_ok_at" not in tick:
        return no_success(tick, now)  # a collector from before either: the old rule
    skipped = tick.get("skipped_at")
    if skipped is not None and skipped >= failure:
        return False  # skipped since the failure: nothing ran (no_success)
    if tick["last_ok_at"] is not None and tick["last_ok_at"] >= failure:
        return False
    return now - failure >= hold


def tick_fires(tick, now, hold=NO_SUCCESS_S):
    """controller_tick's and plan_tick's rule: TICK_FAILURES_TO_FIRE failed ticks in a row, or the
    newest failed, none succeeded, and `hold` (NO_SUCCESS_S, or a plan's tick window) has passed
    since that failure with no run in progress. One failed tick that the next run recovers fires
    nothing."""
    streak = tick["failed_in_a_row"]
    return streak >= TICK_FAILURES_TO_FIRE or (streak >= 1 and failed_and_waited(tick, now, hold))


def plan_checks(check, facts, now):
    """Every other plan's tick (#1690), when the controller source reports them (it runs with
    --discover-plans): one `plan_tick:<id>` check per plan, listed in `plan_checks`, with the live plan's rules and its
    own failed runs, same-error count and hourly count, so one plan's failure never hides or
    resets another's. The id is a hash of the unit name (feed_collect.plan_ticks), not a secret; a retired plan has no check, so
    its timers and its alert go with it.

    States never fire: a paused native plan (`plan_state` paused, with `paused_age_s`), a draining
    plan, a drained one and one with no tick within its window (feed_collect.plan_window) are healthy, and the failed ticks of any
    of them fire like the live plan's. A plan that can't be read is unknown. `plan_discovery`
    carries how many plans there are and how many are in each state."""
    if "plans_error" in facts:
        check("plan_discovery", None, reason=facts["plans_error"])
        return
    plans = facts.get("plans")
    if plans is None:
        return
    states = {state: sum(plan["state"] == state for plan in plans) for state in PLAN_STATES_SEEN}
    check("plan_discovery", False, plans=len(plans), **states)
    for plan in sorted(plans, key=lambda plan: plan["id"]):
        tick = plan["tick"]
        shown = {"kind": plan["kind"], "plan_state": plan["state"]}
        if plan["paused_at"] is not None:
            shown["paused_age_s"] = max(0, now - plan["paused_at"])
        code = "plan_tick:" + plan["id"]
        if plan["error"] is not None:
            check(code, None, reason=plan["error"], **shown)
        elif tick is None:
            check(code, False, **shown)
        else:
            # A plan gets its next run and five minutes to recover from one failure
            # (feed_collect.plan_recovery, from its timer; 30 minutes was a 30-minute plan's very
            # next run, 29 Nov). A collector from before it: half the window and five minutes.
            recovery = tick.get("recovery_s")
            if type(recovery) is not int:
                recovery = (plan["window_s"] - 300) // 2 + 300
            fires = (tick_fires(tick, now, recovery)
                     or (tick["ok"] is None and tick["seconds"] > PLAN_HANG_S))
            step = tick.get("step") if tick["reason"] else tick.get("last_hour_step")
            if step is not None:
                shown["step"] = step
            check(code, fires, seconds=tick["seconds"], failed_in_a_row=tick["failed_in_a_row"],
                  failed_last_hour=tick["failed_last_hour"],
                  reason=tick["reason"] or tick["last_hour_reason"],
                  same_error_in_a_row=tick["same_error_in_a_row"],
                  sticky=tick["same_error_in_a_row"] >= STICKY_FAILURES, **shown)


def controller_signals(check, tick, now):
    """The controller's own signals (#1698): unknown without a controller source, and
    not_reported from a collector that doesn't send them yet."""
    reported = tick is not None and all(field in tick for field in SIGNAL_FIELDS)
    reason = None if tick is None or reported else "not_reported"
    if not reported:
        for code in CONTROLLER_SIGNAL_CHECKS:
            check(code, None, reason=reason)
        return
    caps = tick["caps"]
    worst = max(caps, key=lambda cap: caps[cap]["count"] / caps[cap]["limit"], default=None)
    percent = None if worst is None else round(100 * caps[worst]["count"] / caps[worst]["limit"], 1)
    # A share under 80% isn't warned about, so no warning in the window is healthy.
    rate = None if worst is None else tick.get("cap_rates", {}).get(worst)
    # At the net rate over the last two hours, how long until the cap, when it is growing.
    # From the count at the rate's last warning, not the window's peak that `percent` and the firing use.
    current = None if worst is None else tick.get("cap_latest", {}).get(worst, caps[worst]["count"])
    hours_to_cap = (round(max(caps[worst]["limit"] - current, 0) / rate, 1)
                    if rate is not None and rate > 0 else None)
    check("controller_cap", worst is not None and caps[worst]["count"] * 100 >= caps[worst]["limit"] * CAP_FIRE_PERCENT,
          generation=worst,
          cap=worst, percent=percent, per_hour=rate, current=current, hours_to_cap=hours_to_cap)
    conflicts = tick["ownership_conflicts"]
    check("ownership_conflict", None if conflicts is None else conflicts > 0, ownership_conflicts=conflicts,
          reason="not_reported" if conflicts is None else None)
    progress = tick["progress"]
    published, first, pending = progress["published_at"], progress["first_tick_at"], progress["pending"]
    paused = tick.get("paused_by")
    if not isinstance(paused, str):
        paused = None  # feed_collect.validate_tick admits only its own pause names
    if pending is None:
        stalled = None
    elif paused:
        # A validated maintenance pause (feed_collect.paused_by): nothing ticked, so a stale
        # pending/publication reading is no stall. Deferred, not erased: the failure history
        # and the other checks are untouched, and the check resumes when the pause ends.
        stalled = False
    elif published is not None:
        stalled = pending > 0 and now - published >= PROGRESS_STALL_S
    else:
        stalled = pending > 0 and first is not None and now - first >= PROGRESS_COVERAGE_S
    check("controller_progress", stalled, backlog=pending, published_at=published,
          reason="not_reported" if pending is None else None, **({"paused_by": paused} if paused else {}))
    p90 = tick["tick_p90_s"]
    p50 = tick.get("tick_p50_s")
    # No tick in the last hour is controller_tick's to report, not a trend; neither is one tick. A
    # collector from before the median is judged on nothing (healthy), not on the p90.
    judged = p50 is not None and tick.get("tick_n", 0) >= TICK_TREND_MIN_TICKS
    check("tick_trend", judged and p50 > TICK_TREND_FACTOR * TICK_BASELINE_P50_S, TICK_TREND_HOLD_S,
          seconds=p90, p50_s=p50, threshold_p50_s=TICK_TREND_FACTOR * TICK_BASELINE_P50_S)


def metrics(document):
    lines = [f'boinc_feed_observed_at_seconds {document["observed_at"]}']
    for check in (*document["checks"], *document.get("plan_checks", ())):
        label = json.dumps(check["code"])
        for state in ("healthy", "pending", "firing", "unknown"):
            lines.append(f'boinc_feed_check{{check={label},state="{state}"}} {int(check["state"] == state)}')
        lines.append(f'boinc_feed_condition_seconds{{check={label}}} {check["duration_s"]}')
        for field in ("remaining_s", "backlog", "last_workunit_at", "idle_slots", "eligible_results", "seconds",
                      "percent", "free_gb", "results", "workunits", "unsent", "sendable", "hosts", "paused_age_s", "p50_s", "threshold_p50_s", "per_hour", "hours_to_cap"):
            if check.get(field) is not None:
                lines.append(f'boinc_feed_{field}{{check={label}}} {check[field]}')
    return "\n".join(lines) + "\n"


def monitor(config_path, state_dir):
    import fcntl
    import feed_collect

    config_bytes = feed_collect.read_file(config_path)
    config = json.loads(config_bytes)
    state_dir.mkdir(parents=True, exist_ok=True)
    with (state_dir / "monitor.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            previous = json.loads(feed_collect.read_file(state_dir / "duration.json"))
            if not isinstance(previous, dict):
                previous = {}
        except (OSError, ValueError):
            previous = {}
        facts = feed_collect.collect(config)
        now = facts["observed_at"]
        # On Linux this survives process restarts but changes across host restarts.
        if sys.platform == "darwin":
            boot = feed_collect.run(["sysctl", "-n", "kern.boottime"], limit=1024).decode().strip()
        else:
            boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        document, state = evaluate(facts, previous, now, time.monotonic(), boot,
                                   hashlib.sha256(config_bytes).hexdigest(),
                                   rotation_window(read_rotation(state_dir), now),
                                   maintenance_window(read_rotation(state_dir, MAINTENANCE_FILE), now))
        atomic_json(state_dir / "feed-health.json", document)
        atomic_text(state_dir / "feed-health.prom", metrics(document))
        print(json.dumps(document, sort_keys=True), flush=True)
        # A retry may repeat a failure, but must never acknowledge one before publication.
        atomic_json(state_dir / "duration.json", state)
        return document


def delivery_test(now):
    """The synthetic line the alert's delivery_test branch reads; never a health event."""
    return {"schema_version": 1, "event": DELIVERY_TEST_EVENT, "observed_at": now, "test": True}


def snapshot(now, enabled_until, backlog_open, seconds_since_workunit,
             unsent, idle_slots, last_tick_ok, last_tick_seconds):
    """Return the snapshot dict. Pure: all inputs are passed in."""
    remaining = enabled_until - now
    return {
        "time": now,
        "refill_remaining_s": remaining,
        "refill_expired_or_soon": remaining <= REFILL_WARN_S,
        "backlog_open": backlog_open,
        "seconds_since_workunit": seconds_since_workunit,
        "unsent": unsent,
        "idle_slots": idle_slots,
        "unsent_below_idle": unsent < idle_slots,
        "last_tick_ok": last_tick_ok,
        "last_tick_seconds": last_tick_seconds,
        "tick_failed_or_slow": (not last_tick_ok) or last_tick_seconds > TICK_LIMIT_S,
    }


def main(argv=None):
    mode = argparse.ArgumentParser(add_help=False)
    mode.add_argument("--config", type=Path)
    mode.add_argument("--delivery-test", action="store_true")
    mode.add_argument("--rotation-start", action="store_true")
    mode.add_argument("--rotation-end", action="store_true")
    mode.add_argument("--maintenance-start", action="store_true")
    mode.add_argument("--maintenance-end", action="store_true")
    selected, _ = mode.parse_known_args(argv)
    if selected.rotation_start or selected.rotation_end:
        parser = argparse.ArgumentParser(description="Open or close a planned rotation window (#1687)")
        action = parser.add_mutually_exclusive_group(required=True)
        action.add_argument("--rotation-start", action="store_true",
                            help="defer cpu_shortage and usnm_ocr_no_work, and tolerate a missing "
                                 "controller tick, until --minutes from now")
        action.add_argument("--rotation-end", action="store_true", help="close the window now")
        parser.add_argument("--state-dir", type=Path, required=True)
        parser.add_argument("--minutes", type=int, help=f"1 to {ROTATION_MAX_MINUTES}, with --rotation-start")
        parser.add_argument("--reason", help="what is rotating, with --rotation-start (the #529 claim)")
        args = parser.parse_args(argv)
        if args.rotation_end:
            if args.minutes is not None or args.reason is not None:
                parser.error("--rotation-end takes only --state-dir")
            print(json.dumps({"event": "boinc_feed_rotation", "action": "end",
                              "had_window": end_rotation(args.state_dir)}, sort_keys=True), flush=True)
            return 0
        if args.minutes is None or args.reason is None:
            parser.error("--rotation-start needs --minutes and --reason")
        try:
            window = start_rotation(args.state_dir, args.minutes, args.reason, int(time.time()))
        except ValueError as error:
            parser.error(str(error))
        print(json.dumps({"event": "boinc_feed_rotation", "action": "start", **window}, sort_keys=True), flush=True)
        return 0
    if selected.maintenance_start or selected.maintenance_end:
        parser = argparse.ArgumentParser(description="Open or close a planned maintenance window (#1698)")
        action = parser.add_mutually_exclusive_group(required=True)
        action.add_argument("--maintenance-start", action="store_true",
                            help="hold the alerts --check names until --minutes from now; replaces an open window")
        action.add_argument("--maintenance-end", action="store_true", help="close the window now")
        parser.add_argument("--state-dir", type=Path, required=True)
        parser.add_argument("--minutes", type=int, help=f"1 to {ROTATION_MAX_MINUTES}, with --maintenance-start")
        parser.add_argument("--reason", help="what the work is, with --maintenance-start")
        parser.add_argument("--check", action="append", metavar="NAME",
                            help="with --maintenance-start, once per name: a check's code, source:<name>, or "
                                 "the group monitor (every source, and collection)")
        args = parser.parse_args(argv)
        if args.maintenance_end:
            if args.minutes is not None or args.reason is not None or args.check is not None:
                parser.error("--maintenance-end takes only --state-dir")
            print(json.dumps({"event": "boinc_feed_maintenance", "action": "end",
                              "had_window": end_rotation(args.state_dir, MAINTENANCE_FILE)}, sort_keys=True),
                  flush=True)
            return 0
        if args.minutes is None or args.reason is None or args.check is None:
            parser.error("--maintenance-start needs --minutes, --reason and --check")
        try:
            window = start_maintenance(args.state_dir, args.minutes, args.reason, args.check, int(time.time()))
        except ValueError as error:
            parser.error(str(error))
        print(json.dumps({"event": "boinc_feed_maintenance", "action": "start", **window}, sort_keys=True), flush=True)
        return 0
    if selected.delivery_test:
        parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
        parser.add_argument("--delivery-test", action="store_true", required=True,
                            help="print one boinc_feed_delivery_test line and exit")
        parser.parse_args(argv)
        print(json.dumps(delivery_test(int(time.time())), sort_keys=True), flush=True)
        return 0
    if selected.config is not None:
        parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
        parser.add_argument("--config", type=Path, required=True)
        parser.add_argument("--state-dir", type=Path, required=True)
        live = parser.parse_args(argv)
        monitor(live.config, live.state_dir)
        return 0
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--enabled-until", type=int, required=True,
                        help="ENABLED_UNTIL refill deadline, Unix seconds")
    parser.add_argument("--backlog-open", action="store_true",
                        help="an app has an open backlog")
    parser.add_argument("--seconds-since-workunit", type=int, required=True,
                        help="seconds since the backlogged app last created a workunit")
    parser.add_argument("--unsent", type=int, required=True)
    parser.add_argument("--idle-slots", type=int, required=True)
    parser.add_argument("--last-tick-ok", action="store_true")
    parser.add_argument("--last-tick-seconds", type=int, required=True)
    parser.add_argument("--now", type=int, default=None,
                        help="Unix seconds; defaults to the current time")
    args = parser.parse_args(argv)
    now = int(time.time()) if args.now is None else args.now
    json.dump(snapshot(now, args.enabled_until, args.backlog_open,
                       args.seconds_since_workunit, args.unsent, args.idle_slots,
                       args.last_tick_ok, args.last_tick_seconds), sys.stdout, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
