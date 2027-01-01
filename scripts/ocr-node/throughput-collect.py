#!/usr/bin/env python3
"""Hourly pipeline counters for the OCR dashboard's step throughput panel (#704).

    throughput-collect.py --source controller|ship|boinc|batch [--hours 3] [--out FILE]
        [--push-url http://<dashboard>/api/throughput/<source>] [--now EPOCH]

Reads what each host already records and writes one small JSON document of hourly counts:

  controller  the priority controller's journal, from every unit that runs a plan's tick: ticks,
              phases, pages claimed and collected, what kind of error ended a failed tick, and
              its cohort_pending at each hour's last tick
  ship        the shipper's and result loaders' journals: pages shipped, staged, submitted, loaded
  boinc       the BOINC database (two bounded, read-only aggregate queries, on the server's
              own connection settings) and podman's step containers (bridge lock hold time)
  batch       ocr-sync's journal: pages in committed imports, rejected sources, dead letters and
              ocr-bulk's approximate depth at the hour's last run

Device seconds are every returned replica of the workunits that got a canonical result in the
hour, failures and inconclusive replicas included: what a finished page cost.

It takes no lock, changes nothing, and reads no page text, file names or result output: only
counts, durations, ids of steps and the kinds of a tick's errors. Every hour in the window is recomputed on each run, so a late
or repeated run corrects a bucket and never adds to it. The window ends at the last complete hour,
so a source that stops leaves unknown hours, not a short one. A value is `null` for an hour its
source doesn't reach back to; 0 means the hour was read and nothing happened. A gauge
(ocr_pending_pages, ocr_bulk_queue_pages) holds the hour's last reading, `null` if there was none.

With --push-url it PUTs the document to usnm-ocrdash, which takes it from this host's address
only and keeps the history. --hours 336 once backfills the dashboard's two weeks.
"""

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import urllib.request

SCHEMA = 1
HOUR = 3600
MAX_HOURS = 336
# Each journal is read this far before the window: the controller's for its last cumulative
# counter, the shippers' and loaders' for a chunk's or unit's first attempt, up to the history
# the dashboard keeps, so a late retry isn't counted twice.
CONTROLLER_LOOKBACK_HOURS = 48
SHIP_LOOKBACK_HOURS = 336
# journalctl reads up to SHIP_LOOKBACK_HOURS of several units' journals; under load on the controller host
# it ran past 60 s (2026-11-12), so a collection pass failed.
COMMAND_TIMEOUT = 180
# Every unit that runs a controller tick, in both layouts (#1784): the old shared service, the
# draining plans' unit and the per-plan template's instances (#1690), and the native plans'
# feed instances. journalctl matches the patterns against the journal's own unit names, so a plan
# is found without being named here, and one whose unit is gone keeps counting while its journal
# lasts.
CONTROLLER_UNITS = ("usnm-boinc-priority-controller.service", "usnm-boinc-priority-controller@*.service",
                    "usnm-boinc-native-feed@*.service", "usnm-boinc-drain.service")
SHIP_UNITS = {"usnm-quality-ship.service": "quality", "usnm-qwen-ship.service": "qwen"}
QUALITY_LOAD_UNIT = "usnm-quality-results.service"
QWEN_LOAD_UNIT = "usnm-qwen-results.service"
OCR_SYNC_UNIT = "usnm-ocr-sync.service"
LOADERS = {QUALITY_LOAD_UNIT: "quality", QWEN_LOAD_UNIT: "qwen"}
# The apps a page goes through, and the database's result states (boinc/html/inc/common_defs.inc).
APPS = {"usnm_ocr": "ocr", "usnm_quality": "quality", "usnm_qwen": "qwen"}
SUCCESS = 1
VALIDATE_NAMES = {0: "waiting", 1: "valid", 2: "invalid", 3: "invalid", 4: "inconclusive",
                  5: "invalid", 6: "invalid"}
RESULT_SERIES = ("valid", "inconclusive", "invalid", "waiting", "error", "units", "elapsed_seconds",
                 "bundles")
STEP_NAME = re.compile(r"usnm-boinc-step-[0-9]{8}T[0-9]{6}Z-([a-z0-9-]{1,50})")
# The step runner ends a container's name in the process id (batch-inventory-native-feed-9-3672364),
# so every run would be a series of its own. A process id is 4 or more digits; a plan's number
# (native-feed-9, queue-feed-13) is not, and stays.
PID_SUFFIX = re.compile(r"-[0-9]{4,}$")
# onprem-step.sh names a scoped step <step>-<PLAN_SCOPE>-$$ with the pid at any width (claim-queue-
# feed-13-998), and an unscoped one <step> alone. A numbered plan (queue-feed-13) ends in a number
# of its own, so a name of a known step, a scope ending in a number and one more number carries a
# pid; native-feed-9 and collect-native-feed-9 do not.
SCOPED_STEPS = ("archive-delete", "archive-write", "batch-inventory", "claim", "collect", "container-spot",
                "dead-letter", "export", "native-spot", "release", "spool-out", "submit-remote")
SCOPED_PID = re.compile(r"(?:%s)-[a-z0-9][a-z0-9-]*-[0-9]+(-[0-9]+)$" % "|".join(SCOPED_STEPS))
# The dashboard refuses a push of more series than this (the dashboard crate's throughput MAX_SERIES).
MAX_SERIES = 256
DYNAMIC_PREFIXES = ("step_", "phase_")
PHASE_NAME = re.compile(r"[a-z0-9-]{1,40}")
# The kinds of a failed tick's error, by its text up to the first colon or semicolon. A fixed list,
# so a failure keeps its kind from one run to the next and no other text can reach a series name:
# anything else is "other".
BRIDGE_FAILURE = re.compile(r"(?:bridge|handoff)/[a-z-]{1,30} failed")
KNOWN_FAILURES = ("batch journal inventory failed", "claimed a page already in this plan with a different message",
                  "hand-off storage failed", "immutable allocation changed", "terminal BOINC failure",
                  "terminal failed page")
MAX_REASON = 46
SHIP_LINE = re.compile(r"quality-ship: (c[0-9]{5}): (.*)")
ENV_LINE = re.compile(r"([A-Z_]+)=([0-9]+)")
# Aggregates only. The session is read-only, each statement is cut off after 20 seconds, and
# the row limit holds even if the grouping were wrong. Scans ind_res_st, some 30,000 rows while
# db_purge keeps 30 days. Batch 7301 holds the trials of new Tesseract models
# (docs/boinc/apps/trial-models.md): they run in usnm_ocr and aren't production's work.
PHP = r"""
require_once 'boinc_db.inc';
$db = BoincDb::get(true);
$from = (int)$argv[1];
$read = function ($sql) use ($db) {
  $rows = [];
  $found = $db->do_query($sql);
  if (!$found) throw new Exception('query failed');
  while ($row = $found->fetch_row()) $rows[] = array_map('intval', $row);
  return $rows;
};
$db->do_query('SET SESSION TRANSACTION READ ONLY');
$apps = [];
$found = $db->do_query("SELECT id, name FROM app WHERE name IN ('usnm_ocr','usnm_quality','usnm_qwen')");
while ($row = $found->fetch_row()) $apps[(int)$row[0]] = $row[1];
$ids = implode(',', array_keys($apps));
$results = $read("SELECT /*+ MAX_EXECUTION_TIME(20000) */ appid, FLOOR(received_time/3600)*3600,
    outcome = 1, validate_state, COUNT(*), SUM(name LIKE 'usnm\\_ocrb\\_%')
  FROM result WHERE server_state = 5 AND received_time >= $from AND appid IN ($ids)
    AND batch <> 7301
  GROUP BY 1, 2, 3, 4 LIMIT 20000");
$units = $read("SELECT /*+ MAX_EXECUTION_TIME(20000) */ c.appid, FLOOR(c.received_time/3600)*3600,
    COUNT(DISTINCT c.id), ROUND(SUM(r.elapsed_time))
  FROM result c JOIN workunit w ON w.id = c.workunitid AND w.canonical_resultid = c.id
  JOIN result r ON r.workunitid = c.workunitid AND r.received_time > 0
  WHERE c.server_state = 5 AND c.received_time >= $from AND c.appid IN ($ids)
    AND c.batch <> 7301
  GROUP BY 1, 2 LIMIT 20000");
echo json_encode(['apps' => $apps, 'results' => $results, 'units' => $units]);
"""


class Window:
    """Complete hours first..first + hours - 1, of which those before `start` weren't observed."""

    def __init__(self, now, hours):
        self.now = now
        self.last = now // HOUR * HOUR - HOUR
        self.hours = hours
        self.first = self.last - (hours - 1) * HOUR
        self.start = self.first
        self.series = {}

    def declare(self, name):
        return self.series.setdefault(name, [
            None if self.first + index * HOUR < self.start else 0 for index in range(self.hours)])

    def add(self, name, at, amount=1):
        values = self.declare(name)
        index = (int(at) // HOUR * HOUR - self.first) // HOUR
        if 0 <= index < self.hours and values[index] is not None:
            values[index] += amount

    def gauge(self, name, at, value):
        """A reading, not a count: a later one in the hour replaces it, and an hour without one
        stays unknown."""
        values = self.series.setdefault(name, [None] * self.hours)
        index = (int(at) // HOUR * HOUR - self.first) // HOUR
        if 0 <= index < self.hours:
            values[index] = value

    def spread(self, name, begin, end):
        """Seconds of [begin, end), each in the hour it fell in."""
        at = begin
        while at < end:
            stop = min(end, (at // HOUR + 1) * HOUR)
            self.add(name, at, stop - at)
            at = stop

    def forget_before(self, wanted, oldest):
        """Series `wanted` picks come from a record that begins at `oldest`, None if it is
        empty: its first whole hour is the first observed."""
        start = self.now + HOUR if oldest is None else -(-oldest // HOUR) * HOUR
        for name, values in self.series.items():
            if wanted(name):
                for index in range(self.hours):
                    if self.first + index * HOUR < start:
                        values[index] = None

    def keep_largest(self, limit=MAX_SERIES):
        """At most `limit` series, the ones with the most volume; the dashboard refuses a push
        with more. Returns how many were dropped."""
        dropped = len(self.series) - limit
        if dropped <= 0:
            return 0
        # Every fixed series stays (bundles, results, lock_seconds, even a zero one): the
        # dashboard reads them by name. Only the step and phase series, whose names come from the
        # journal, are ranked, in the room the fixed ones leave.
        dynamic = [n for n in self.series if n.startswith(DYNAMIC_PREFIXES)]
        room = max(0, limit - (len(self.series) - len(dynamic)))
        volume = lambda name: sum(abs(v) for v in self.series[name] if v is not None)
        drop = set(sorted(dynamic, key=lambda name: (-volume(name), name))[room:])
        self.series = {n: v for n, v in self.series.items() if n not in drop}
        return len(drop)

    def document(self, source, limits):
        dropped = self.keep_largest()
        if dropped:
            print(f"throughput-collect: {dropped} series dropped, the step and phase series with the most volume kept, within {MAX_SERIES}",
                  file=sys.stderr)
        return {
            "schema": SCHEMA,
            "source": source,
            "observed_at": datetime.fromtimestamp(self.now, timezone.utc).isoformat().replace("+00:00", "Z"),
            "first_hour": self.first,
            "hours": self.hours,
            "series": {name: [None if v is None else round(v, 3) for v in values]
                       for name, values in sorted(self.series.items())},
            "limits": limits,
        }


def failure(error):
    """The first line a failed command wrote, for the journal. Not the trace under it, which can
    hold a call's arguments."""
    said = error.stderr or ""
    if isinstance(said, bytes):  # a time-out keeps what was read so far undecoded
        said = said.decode(errors="replace")
    lines = said.strip().splitlines()
    how = (f"ran past {error.timeout} s" if isinstance(error, subprocess.TimeoutExpired)
           else f"ended with status {error.returncode}")
    return f"{error.cmd[0]} {how}: {lines[0][:300] if lines else 'no message'}"


def run(command, stdin=None):
    return subprocess.run(command, check=True, text=True, capture_output=True, input=stdin,
                          errors="replace", timeout=COMMAND_TIMEOUT,
                          env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "TZ": "UTC"}).stdout


def journal(units, since):
    """The units' entries since `since`, oldest first, as (epoch seconds, unit, message)."""
    # Without --all, journalctl's JSON gives null for a field over 4096 bytes, and a tick's summary
    # is longer than that (#1784).
    command = ["journalctl", "--no-pager", "--quiet", "--all", "--output=json", f"--since=@{int(since)}"]
    for unit in units:
        command += ["--unit", unit]
    for line in run(command).splitlines():
        try:
            entry = json.loads(line)
            at = int(entry["__REALTIME_TIMESTAMP"]) / 1e6
        except (ValueError, KeyError, TypeError):
            continue
        message = entry.get("MESSAGE")
        # systemd's own lines about a unit name it in UNIT, and are init.scope's otherwise.
        if isinstance(message, str):
            yield at, entry.get("UNIT") or entry.get("_SYSTEMD_UNIT", ""), message


def oldest_journal_entry(units):
    """When the units' journal starts, or None if it is empty."""
    command = ["journalctl", "--no-pager", "--quiet", "--output=short-unix", "--lines=all"]
    for unit in units:
        command += ["--unit", unit]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, text=True, errors="replace")
    try:
        first = process.stdout.readline().split(" ", 1)[0]
    finally:
        process.kill()
        process.communicate()
    try:
        return int(float(first))
    except ValueError:
        return None


def json_event(message):
    """A journal line that is a JSON object, or None."""
    if not message.startswith("{"):
        return None
    try:
        event = json.loads(message)
    except ValueError:
        return None
    return event if isinstance(event, dict) else None


def number(value):
    return value if type(value) in (int, float) and value >= 0 else 0


def reason_series(error):
    head = re.split("[:;]", error, maxsplit=1)[0].strip() if isinstance(error, str) else ""
    name = "other"
    if BRIDGE_FAILURE.fullmatch(head) or head in KNOWN_FAILURES:
        name = re.sub("[^a-z]+", "-", head.lower())[:MAX_REASON].strip("-")
    return f"reason.controller.{name}"


def limits_now(event):
    """How near the last passing tick was to its limits, where it says."""
    now = {}
    cohort = event.get("cohort")
    if isinstance(cohort, dict) and cohort.get("app") == "usnm_ocr":
        runnable, low = cohort.get("runnable_pending"), cohort.get("low_watermark")
        if type(runnable) is int and type(low) is int:
            now["usnm_ocr.now"] = f"{runnable} runnable at the last passing tick, low watermark {low}"
    pending = event.get("global_pending")
    if type(pending) is int:
        held = ", held back" if event.get("backpressure") is True else ""
        counted = event.get("global_pending_counted")
        # Under an other-app budget (#1474) the cap counts less than is pending.
        counted = f" ({counted} counted)" if type(counted) is int and counted != pending else ""
        now["ocr_claim.now"] = f"{pending} pending across all apps{counted} at the last passing tick{held}"
    return now


def counted_already(lines, baseline):
    """How many of a finished tick's newly published pages its plan's collect lines have counted.
    `lines` are (pages, published, previous) since the plan's last finished tick, oldest first."""
    def past(line):
        _, published, previous = line
        if baseline is None:
            return True
        if type(previous) is int:
            return previous == baseline
        return type(published) is not int or published > baseline
    counted = sum(line[0] for line in lines if past(line))
    # Archiving between a failed tick and the next one lowers `previous`, so the failed tick's
    # line no longer matches. The newest line says how many pages before its own no summary
    # holds yet, and the earlier lines account for up to that many. A line from below the
    # baseline is already in it: only its summary was lost.
    # Known limit: after archiving, a tick that saved its state but lost its summary leaves the
    # same lines as a failed one, and is read as failed. If a collect that logged nothing falls
    # in the same gap, its pages are left out, up to the size of the saved tick's collect.
    if baseline is not None and lines and type(lines[-1][2]) is int and past(lines[-1]) \
            and type(lines[-1][1]) is int:
        carried = lines[-1][1] - lines[-1][2] - lines[-1][0]
        matched = counted - lines[-1][0]
        others = sum(line[0] for line in lines[:-1] if type(line[2]) is int and line[2] > baseline)
        counted += min(max(0, carried - matched), others)
    return counted


def collect_controller(window, entries):
    """The controller units' journal. Pages collected are counted from each collect's own
    `boinc_batch_collected` line, logged as soon as collect ends, so a tick that fails or never
    finishes still counts them. A finished tick adds its `newly_published`, which counts every page published since
    the plan's previous summary, less the pages from collect lines since then that it still
    holds: a collect's line carries the cumulative `published` it saw, and one at or below the
    summary's own baseline (published - newly_published) is already in a summary or in the state
    a lost summary left, so pages a failed tick collected are not counted again. A page settled
    by hand or archived goes by the scheduler's own baseline, and with no collect lines (an
    older controller) it is `newly_published` as before. A line read twice, or two units
    running the same plan, count once. Only the live plan's ticks (not a draining or native plan's, whose
    pending work and limits are another queue's) set the queue reading and the limits."""
    for name in ("ticks_ok", "ticks_failed", "tick_seconds", "tick_busy_seconds", "ocr_claim_pages",
                 "ocr_collect_pages"):
        window.declare(name)
    selected, limits, collected, owed, ticks = {}, {}, set(), {}, set()
    for logged, _, message in entries:
        event = json_event(message)
        if event is None or type(event.get("at")) is not int:
            continue
        at, kind = event["at"], event.get("event")
        plan = event.get("plan")
        if kind == "boinc_batch_collected":
            if (plan, at) not in collected:
                collected.add((plan, at))
                owed.setdefault(plan, []).append((number(event.get("pages")), event.get("published"),
                                                  event.get("previous")))
                window.add("ocr_collect_pages", logged, number(event.get("pages")))
        elif kind == "boinc_batch_phase":
            phase = event.get("phase")
            if isinstance(phase, str) and PHASE_NAME.fullmatch(phase):
                window.add(f"phase_runs.{phase}", at)
                window.add(f"phase_seconds.{phase}", at, number(event.get("seconds")))
                window.add(f"phase_failed.{phase}", at, event.get("ok") is not True)
        elif kind in ("boinc_batch_tick", "boinc_batch_failure"):
            # A tick's own time is when it began; it counts when it ended.
            began = at
            at = logged
            good = kind == "boinc_batch_tick"
            if good:
                if (plan, began) in ticks:
                    continue
                ticks.add((plan, began))
            window.add("ticks_ok" if good else "ticks_failed", at)
            if not good:
                window.add(reason_series(event.get("error")), at)
            timings = event.get("timings")
            if isinstance(timings, dict):
                seconds = number(timings.get("tick_seconds"))
                window.add("tick_seconds", at, seconds)
                # The tick's time per tick is by when it ended; how busy an hour was, by when
                # it was running.
                window.spread("tick_busy_seconds", at - seconds, at)
            if good:
                total, newly = event.get("published"), number(event.get("newly_published"))
                # What the summary's baseline doesn't hold yet: collects past it.
                baseline = total - newly if type(total) is int else None
                # A collect line is still owed if the state its tick started from (`previous`) is
                # the summary's baseline: no tick since then moved it. Archiving lowers the count
                # but not that comparison; without `previous` (an older line) its total is compared.
                counted = counted_already(owed.pop(plan, []), baseline)
                window.add("ocr_collect_pages", at, max(0, newly - counted))
                # A new plan starts its count again.
                if plan in selected:
                    window.add("ocr_claim_pages", at, max(0, number(event.get("selected")) - selected[plan]))
                selected[plan] = number(event.get("selected"))
                # A draining plan has no queue of its own to report, and a native plan's is
                # another one's: the container plan's count takes in every plan's journals.
                if event.get("draining") is True or "native" in event:
                    continue
                # At BOINC, held for collection, or selected with no job yet.
                if type(event.get("cohort_pending")) is int:
                    window.gauge("ocr_pending_pages", at, number(event["cohort_pending"]))
                cap = f"{int(number(event.get('max_global_pending')))} across all apps"
                budget, hard = event.get("other_app_budget"), event.get("global_hard_cap")
                if type(budget) is int and type(hard) is int:
                    cap += f" with other apps counted up to {budget}, and {hard} counted in full"
                limits = {"usnm_ocr": f"{int(number(event.get('high_watermark')))} runnable workunits "
                                      "(controller high watermark)",
                          "ocr_claim": f"{int(number(event.get('high_watermark')))} pending pages; {cap}",
                          **limits_now(event)}
    limits["controller"] = "one tick at a time, on a 5 minute timer"
    return limits


def collect_ship(window, entries):
    for lane in SHIP_UNITS.values():
        for name in ("ship_pages", "ship_seconds", "stage_pages", "submit_pages", "deferred"):
            window.declare(f"{lane}_{name}")
    for name in ("quality_load_pages", "quality_load_seconds", "quality_load_failed", "quality_load_runs",
                 "qwen_load_pages", "qwen_load_seconds", "qwen_load_failed", "qwen_load_runs"):
        window.declare(name)
    chunks, seen_units = {}, set()
    began = {}
    readings = pending_readings = None
    for at, unit, message in entries:
        if unit in LOADERS:
            lane = LOADERS[unit]
            ended = message.startswith((f"{unit}: Failed with result", f"{unit}: Deactivated successfully"))
            if message.startswith("Starting "):
                began[unit] = at
                pending_readings = None if unit == QWEN_LOAD_UNIT else pending_readings
            elif ended and unit in began:
                window.spread(f"{lane}_load_seconds", began.pop(unit), at)
            if ended:
                window.add(f"{lane}_load_runs", at)
            if "Failed with result" in message and message.startswith(f"{unit}:"):
                window.add(f"{lane}_load_failed", at)
        if unit in SHIP_UNITS:
            lane = SHIP_UNITS[unit]
            match = SHIP_LINE.fullmatch(message)
            if match is None:
                continue
            chunk = chunks.setdefault((lane, match[1]), {"seen": set()})
            text = match[2]
            announced = re.fullmatch(r"([0-9]+) pages, server unsent .*", text)
            received = re.fullmatch(r"received ([0-9]+) pages .*", text)
            if announced:
                # A chunk leaves the outbox when submitted, so its number coming round
                # again is another campaign's chunk, not a retry.
                if "submit" in chunk["seen"]:
                    chunk = chunks[(lane, match[1])] = {"seen": set()}
                chunk["began"] = at
            elif received:
                chunk["pages"] = int(received[1])
                # A chunk retried counts once, at its first attempt.
                if "ship" not in chunk["seen"]:
                    chunk["seen"].add("ship")
                    window.add(f"{lane}_ship_pages", at, chunk["pages"])
                    if "began" in chunk:
                        window.spread(f"{lane}_ship_seconds", chunk["began"], at)
            elif text.startswith("staged;") and "stage" not in chunk["seen"]:
                chunk["seen"].add("stage")
                window.add(f"{lane}_stage_pages", at, chunk.get("pages", 0))
            elif text.startswith("submitted,") and "submit" not in chunk["seen"]:
                chunk["seen"].add("submit")
                window.add(f"{lane}_submit_pages", at, chunk.get("pages", 0))
            elif "deferred" in text:
                window.add(f"{lane}_deferred", at)
        elif unit == QUALITY_LOAD_UNIT:
            event = json_event(message)
            if event and "selected_unit" in event:
                key = (event.get("campaign"), event.get("selected_unit"))
                # A visit before the results are in loads no pages, and the unit comes back.
                if key not in seen_units and number(event.get("pages")) > 0:
                    seen_units.add(key)
                    window.add("quality_load_pages", at, number(event.get("pages")))
        elif unit == QWEN_LOAD_UNIT:
            event = json_event(message)
            summary = re.match(r"Summary \{ pages: [0-9]+, with_readings: ([0-9]+),", message)
            if summary:
                pending_readings = int(summary[1])
            elif event and "loaded_at" in event and pending_readings is not None:
                # The summary comes before the load, which can still fail.
                if readings is not None:
                    window.add("qwen_load_pages", at, max(0, pending_readings - readings))
                readings, pending_readings = pending_readings, None
    return {}


def collect_batch(window, entries):
    """ocr-sync's log. Each outcome is counted from its own line, written once it is committed, so
    a run that fails later keeps them; `ocr sync finished` only counts the run."""
    for name in ("ocr_sync_runs", "ocr_import_pages", "ocr_import_rejected", "ocr_dead_letters"):
        window.declare(name)
    for at, _, message in entries:
        event = json_event(message)
        fields = event.get("fields") if event else None
        if not isinstance(fields, dict):
            continue
        text = fields.get("message")
        if text == "import written":
            window.add("ocr_import_pages", at, number(fields.get("imported")))
        elif text == "ocr sync finished":
            window.add("ocr_sync_runs", at)
        elif text == "part quarantined":
            window.add("ocr_import_rejected", at)
        elif text == "dead letters written":
            window.add("ocr_dead_letters", at, number(fields.get("dead_letters")))
        elif text in ("ocr-bulk is full enough; nothing seeded", "ocr seed finished"):
            if type(fields.get("queue_depth")) is int:
                window.gauge("ocr_bulk_queue_pages", at, number(fields["queue_depth"]))
    return {}


def ship_limits(env_file, qwen_environment):
    settings = {}
    try:
        for line in Path(env_file).read_text().splitlines():
            match = ENV_LINE.fullmatch(line.strip())
            if match:
                settings[match[1]] = int(match[2])
    except OSError:
        pass
    limits = {}
    if "MAX_CHUNKS" in settings:
        limits["quality_ship"] = f"{settings['MAX_CHUNKS']} chunk a run"
    if "MAX_UNSENT" in settings:
        limits["usnm_quality"] = f"{settings['MAX_UNSENT']} unsent results before shipping waits"
    match = re.search(r"\bQWEN_MAX_READY=([0-9]+)", qwen_environment)
    if match:
        limits["usnm_qwen"] = f"{match[1]} ready replicas before shipping defers"
    return limits


def collect_boinc(window, rows):
    apps = {int(key): APPS[name] for key, name in rows["apps"].items() if name in APPS}
    for lane in apps.values():
        for name in RESULT_SERIES:
            window.declare(f"{lane}_{name}")
    for appid, hour, success, state, count, bundles in rows["results"]:
        lane = apps[appid]
        name = VALIDATE_NAMES.get(state, "invalid") if success == SUCCESS else "error"
        window.add(f"{lane}_{name}", hour, count)
        window.add(f"{lane}_bundles", hour, bundles)
    for appid, hour, count, seconds in rows["units"]:
        window.add(f"{apps[appid]}_units", hour, count)
        window.add(f"{apps[appid]}_elapsed_seconds", hour, seconds)


def step_series_name(match):
    """The step's name without the process id the runner appends."""
    name = match[1]
    scoped = SCOPED_PID.fullmatch(name)
    if scoped:
        return name[:scoped.start(1)]
    return PID_SUFFIX.sub("", name)


def collect_steps(window, events):
    """Each step container's run: the bridge lock is held for all of it. `events` are podman's
    start and died events, oldest first."""
    window.declare("lock_seconds")
    started = {}
    for event in events:
        match = STEP_NAME.fullmatch(event.get("Name", ""))
        if match is None:
            continue
        at = datetime.fromisoformat(re.sub(r"(\.[0-9]{6})[0-9]*", r"\1", event["Time"]).replace("Z", "+00:00"))
        at = at.timestamp()
        if event.get("Status") == "start":
            # The lock lets one step run at a time, so an earlier step with no died event ended
            # some time unknown (a restart): it isn't counted.
            started = {event["Name"]: at}
        elif event["Name"] in started:
            begin = started.pop(event["Name"])
            window.spread("lock_seconds", begin, at)
            window.spread(f"step_seconds.{step_series_name(match)}", begin, at)
            window.add(f"step_runs.{step_series_name(match)}", at)
    # The step still running holds the lock up to now.
    for name, begin in started.items():
        window.spread("lock_seconds", begin, window.now)
        window.spread(f"step_seconds.{step_series_name(STEP_NAME.fullmatch(name))}", begin, window.now)


def boinc_rows(since):
    output = run(["podman", "exec", "--workdir", "/project/usnmocr/html/inc", "usnm-boinc-server",
                  "php", "-r", PHP, str(int(since))])
    return json.loads(output[output.index("{"):])


def step_events(since):
    """Podman's container start and died events since `since`, oldest first, read from the journal
    by field. `podman events` scans the whole journal in the window and took minutes over 72 hours
    of a busy server; journalctl uses the journal's field index (11 Nov 2026)."""
    output = run(["journalctl", "--no-pager", "--quiet", "--output=json", f"--since=@{int(since)}",
                  "PODMAN_TYPE=container", "PODMAN_EVENT=start", "PODMAN_EVENT=died"])
    events = []
    for line in output.splitlines():
        try:
            entry = json.loads(line)
            events.append({"Name": entry["PODMAN_NAME"], "Status": entry["PODMAN_EVENT"],
                           "Time": entry["PODMAN_TIME"]})
        except (KeyError, TypeError, ValueError):
            continue
    return events


def collect(args):
    window = Window(args.now if args.now is not None else int(datetime.now(timezone.utc).timestamp()), args.hours)
    if args.source == "controller":
        since = window.first - CONTROLLER_LOOKBACK_HOURS * HOUR
        limits = collect_controller(window, journal(CONTROLLER_UNITS, since))
        window.forget_before(lambda name: True, oldest_journal_entry(CONTROLLER_UNITS))
    elif args.source == "ship":
        since = window.first - SHIP_LOOKBACK_HOURS * HOUR
        collect_ship(window, journal([*SHIP_UNITS, *LOADERS], since))
        for unit, lane in SHIP_UNITS.items():
            window.forget_before(lambda name, lane=lane: name.startswith(f"{lane}_") and "_load_" not in name,
                                 oldest_journal_entry([unit]))
        for unit, lane in LOADERS.items():
            window.forget_before(lambda name, lane=lane: name.startswith(f"{lane}_load_"),
                                 oldest_journal_entry([unit]))
        environment = run(["systemctl", "show", "--property=Environment", "--value", "usnm-qwen-ship.service"])
        limits = ship_limits(args.ship_env, environment)
    elif args.source == "batch":
        limits = collect_batch(window, journal([OCR_SYNC_UNIT], window.first))
        window.forget_before(lambda name: True, oldest_journal_entry([OCR_SYNC_UNIT]))
    else:
        rows = boinc_rows(window.first)
        collect_boinc(window, rows)
        collect_steps(window, step_events(window.first - HOUR))
        # podman's events are in the journal, which may not reach as far as the database.
        window.forget_before(lambda name: name == "lock_seconds" or name.startswith("step_"),
                             oldest_journal_entry([]))
        limits = {}
    return window.document(args.source, limits)


def write(path, document):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=target.parent, delete=False) as stream:
        json.dump(document, stream, separators=(",", ":"))
    os.chmod(stream.name, 0o644)
    os.replace(stream.name, target)


def hours(text):
    value = int(text)
    if not 1 <= value <= MAX_HOURS:
        raise argparse.ArgumentTypeError(f"1 to {MAX_HOURS}")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", required=True, choices=("controller", "ship", "boinc", "batch"))
    parser.add_argument("--hours", type=hours, default=3, help="complete hours to recompute, up to the last one")
    parser.add_argument("--out", help="also write the document here")
    parser.add_argument("--push-url", help="PUT the document to the dashboard")
    parser.add_argument("--ship-env", default="/etc/usnm/quality-ship.env", help="the shipper's settings")
    parser.add_argument("--now", type=int, help="the time to collect at, for tests")
    args = parser.parse_args()
    document = collect(args)
    if args.out:
        write(args.out, document)
    if args.push_url:
        request = urllib.request.Request(args.push_url, data=json.dumps(document, separators=(",", ":")).encode(),
                                         method="PUT", headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=20):
            pass
    print(json.dumps({"event": "throughput_collected", "source": args.source, "hours": args.hours,
                      "series": len(document["series"])}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        sys.exit(failure(error))
