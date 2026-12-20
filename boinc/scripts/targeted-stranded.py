#!/usr/bin/env python3
"""Settle workunits targeted at one host that can no longer produce a result, for every app
but `usnm_ocr_native`, and keep each on a durable list (#1944).

A unit submitted for one host (`--target-host`: a container retry's child, a line, gold or
Surya unit) carries `TRANSITION_NO_NEW_RESULTS` and an `assignment` row, so BOINC's
transitioner never makes a replacement result for it. If the host goes away, or its only
result fails, the unit stays open with no error mask for ever. `native-stranded.py` covers
`usnm_ocr_native`; this covers the rest.

A unit is stranded when it has the flag, a host assignment, no error mask, no canonical
result, nothing in progress, unsent or successful, and is one of:

- `assigned_no_result`: no result at all, and its deadline has passed. A unit with no result
  has no report deadline, so the deadline is its creation time plus its `delay_bound`, and
  never sooner than `--stale-hours` (default 6) after it was created;
- `result_failed`: its results all ended without a success.

A unit with a result still in progress is not listed: its own report deadline ends that
result, and the unit is then `result_failed`.

`plan` (read-only) and `settle` (a preview without `--apply`) print the count by app and by
reason. Both write nothing but `--out`, the durable list. Each entry holds the app, the
workunit, the host or hosts it was assigned to, the reason, the last result's exit status,
the deadline and, for a unit named for a job (`usnm_<sha>`), the page, plan and image from
the job's journal.

`settle --apply --app <app>` first writes the list, then cancels each of that app's units as
`bin/cancel_jobs --name` does, in one transaction that locks the workunit and its results and
changes nothing if a result is in progress or successful by then. The transitioner marks the
unit `WU_ERROR_CANCELLED` (0x10) and the assimilator writes the terminal marker. For a unit
named for a job that is the controller's failed page, which the retry route reads
(`--expected-error-mask 16`) and can send to another host or to the pool. A unit with any
other name (gold onboarding's, a benchmark's) is listed and counted but only cancelled with
`--any-name`: whatever submitted it must be the one to read the cancelled unit. The
assignment row is never dropped and nothing is deleted. A unit that gained a result is left
alone and counted as `skipped`. `count` reads the list file only.

The cancel does not stop BOINC's scheduler from sending the unit at the same moment. The
scheduler reads a targeted unit's error mask outside any transaction and then creates the
result without reading it again (`send_targeted_jobs` in `sched/sched_assign.cpp`), so a
request from the assigned host that read the unit just before the cancel committed can still
create and send a result. `settle --apply` therefore waits `--late-result-wait-secs` (default
5) after its last cancel and reads the cancelled units' results again. A unit with an unsent
or in-progress result by then is counted as `late_results`, gets `late_result_hosts` on the
list and a line in the journal, and the run exits 1. The unit stays cancelled: the host
computes a result nothing uses, and the page is still retried from the failed unit. To rule
the window out, run `settle --apply` while the scheduler is stopped for maintenance.

Run `plan` and `settle` inside the BOINC server container, as root:

    ssh root@<boinc host> 'pct exec <onprem-ct> -- podman exec -i usnm-boinc-server python3 - plan' \\
        < boinc/scripts/targeted-stranded.py

`settle --apply` needs `--app`, `--max-units`, `--confirm-count` (the units of that app this
run would cancel, as the preview prints it) and `--journal` (an append-only JSON-lines record
of every cancel, with the reason and the original host). Do one unit first (`--max-units 1`).
"""

import argparse
import datetime as dt
import json
import os
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

# BOINC result states and outcomes (`common_defs.h`).
INACTIVE, UNSENT, IN_PROGRESS, OVER = 1, 2, 4, 5
SUCCESS, DIDNT_NEED = 1, 5
TRANSITION_NO_NEW_RESULTS = 2
ASSIGN_HOST = 1
WU_ERROR_CANCELLED = 16
NATIVE_APP = "usnm_ocr_native"
REASONS = ("assigned_no_result", "result_failed")
DEFAULT_OUT = "/project/maintenance/targeted-stranded.json"
DEFAULT_HANDOFF = "/project/handoff"
DEFAULT_PROJECT = "/project/usnmocr"
JOB_ID_LEN = 64

CANDIDATES = """
SELECT w.id, w.name, p.name, w.create_time, w.delay_bound,
       (SELECT GROUP_CONCAT(DISTINCT a.target_id ORDER BY a.target_id) FROM assignment a
         WHERE a.workunitid = w.id AND a.target_type = %(host_target)s),
       (SELECT COUNT(*) FROM result r WHERE r.workunitid = w.id) AS results,
       (SELECT r.exit_status FROM result r WHERE r.workunitid = w.id ORDER BY r.id DESC LIMIT 1)
FROM workunit w
JOIN app p ON p.id = w.appid AND p.name <> %(native)s
WHERE w.transitioner_flags = %(flag)s AND w.error_mask = 0 AND w.canonical_resultid = 0
  AND EXISTS (SELECT 1 FROM assignment t WHERE t.workunitid = w.id AND t.target_type = %(host_target)s)
  AND NOT EXISTS (SELECT 1 FROM result x WHERE x.workunitid = w.id
                  AND (x.server_state IN (%(inactive)s, %(unsent)s, %(in_progress)s) OR x.outcome = %(success)s))
ORDER BY w.id
"""


def classify(results, age_secs, delay_bound, stale_secs):
    """The reason a unit is stranded, or None when it isn't (yet)."""
    if results:
        return "result_failed"
    return "assigned_no_result" if age_secs >= max(delay_bound, stale_secs) else None


def job_of(name):
    """The job sha a workunit name carries (`usnm_<64 hex>`), or None."""
    job = name[len("usnm_"):] if name.startswith("usnm_") else ""
    ok = len(job) == JOB_ID_LEN and all(c in "0123456789abcdef" for c in job)
    return job if ok else None


def read_journal(handoff, job):
    """What the job's journal says of the page, or Nones when there is no job or no journal."""
    try:
        with open(f"{handoff}/jobs/{job}/record.json", encoding="utf-8") as f:
            record = json.load(f)
        return {"page": record["job"]["message"]["page"], "plan": record.get("plan"),
                "stage": record.get("stage"), "attempt": record["job"].get("attempt", 0),
                "image": record["job"]["engine"]["image"]}
    except (OSError, ValueError, KeyError, TypeError):
        return {"page": None, "plan": None, "stage": None, "attempt": None, "image": None}


def iso(seconds):
    return dt.datetime.fromtimestamp(int(seconds), dt.timezone.utc).isoformat()


def find(cur, handoff, now, stale_secs):
    """Every stranded unit, as the list file keeps it, oldest first."""
    cur.execute(CANDIDATES, {"flag": TRANSITION_NO_NEW_RESULTS, "inactive": INACTIVE, "unsent": UNSENT,
                             "in_progress": IN_PROGRESS, "success": SUCCESS, "native": NATIVE_APP,
                             "host_target": ASSIGN_HOST})
    found = []
    for wid, name, app, created, delay_bound, hosts, results, exit_status in cur.fetchall():
        reason = classify(int(results), now - int(created), int(delay_bound), stale_secs)
        if reason is None:
            continue
        if isinstance(hosts, bytes):
            hosts = hosts.decode()
        job = job_of(name)
        found.append({"workunit": name, "workunit_id": int(wid), "app": app, "job": job,
                      "hosts": [int(host) for host in str(hosts or "").split(",") if host],
                      "reason": reason, "exit_status": None if exit_status is None else int(exit_status),
                      "created_at": iso(created),
                      "deadline_at": iso(int(created) + max(int(delay_bound), stale_secs)),
                      **(read_journal(handoff, job) if job else read_journal(None, None))})
    return found


def load_list(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError as e:
        sys.exit(f"{path} is not valid JSON ({e}); not overwriting it")
    if not isinstance(data, dict) or data.get("schema") != 1 or not isinstance(data.get("units"), dict):
        sys.exit(f"{path} is not a targeted-stranded list (schema 1); not overwriting it")
    return data["units"]


def write_list(path, units):
    """The whole list, keys sorted, replaced atomically."""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".targeted-stranded-")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"schema": 1, "units": dict(sorted(units.items()))}, f, indent=2, sort_keys=True)
        f.write("\n")
    os.replace(tmp, path)


KEPT = ("page", "plan", "stage", "attempt", "image")


def merge(units, found, now_iso):
    """Add what was found to the durable list. An entry already there keeps its first-seen time,
    any settlement, and whatever it knew of the journal that this run couldn't read; nothing is
    ever removed."""
    for entry in found:
        old = units.get(entry["workunit"], {})
        entry = {**entry, **{k: old[k] for k in KEPT if entry.get(k) is None and old.get(k) is not None}}
        units[entry["workunit"]] = {**entry, "first_seen": old.get("first_seen", now_iso),
                                    **{k: old[k] for k in ("settled_at", "late_result_hosts") if k in old}}
    return units


def counts(units):
    by_reason = {reason: 0 for reason in REASONS}
    by_app = {}
    settled = 0
    for entry in units.values():
        by_reason[entry["reason"]] = by_reason.get(entry["reason"], 0) + 1
        app = by_app.setdefault(entry["app"], {reason: 0 for reason in REASONS})
        app[entry["reason"]] = app.get(entry["reason"], 0) + 1
        settled += "settled_at" in entry
    return {"total": len(units), "settled": settled, "unsettled": len(units) - settled,
            "by_reason": by_reason, "by_app": dict(sorted(by_app.items()))}


CANCEL_SQL = (
    "SELECT id FROM workunit WHERE name = %(name)s FOR UPDATE",
    "SELECT r.id FROM result r JOIN workunit w ON w.id = r.workunitid WHERE w.name = %(name)s FOR UPDATE",
    # What bin/cancel_jobs --name does, only if no result is in progress or successful.
    "UPDATE workunit w SET w.error_mask = w.error_mask | %(cancelled)s, w.transition_time = UNIX_TIMESTAMP() "
    "WHERE w.name = %(name)s AND w.error_mask = 0 AND w.canonical_resultid = 0 AND NOT EXISTS "
    "(SELECT 1 FROM result q WHERE q.workunitid = w.id AND (q.server_state = %(in_progress)s "
    "OR (q.server_state = %(over)s AND q.outcome = %(success)s)))",
)
UNSENT_SQL = (
    "UPDATE result r JOIN workunit w ON w.id = r.workunitid SET r.server_state = %(over)s, "
    "r.outcome = %(didnt_need)s WHERE w.name = %(name)s AND r.server_state = %(unsent)s "
    "AND w.error_mask & %(cancelled)s <> 0"
)


def cancel(db, name):
    """Cancel one unit in one transaction. (True, detail) when it was cancelled, (False, detail)
    when a result got in first and it was left as it is."""
    params = {"name": name, "cancelled": WU_ERROR_CANCELLED, "in_progress": IN_PROGRESS, "over": OVER,
              "success": SUCCESS, "didnt_need": DIDNT_NEED, "unsent": UNSENT}
    cur = db.cursor()
    try:
        db.begin()
        for sql in CANCEL_SQL[:2]:
            cur.execute(sql, params)
            cur.fetchall()
        cur.execute(CANCEL_SQL[2], params)
        changed = cur.rowcount
        if changed:
            cur.execute(UNSENT_SQL, params)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return changed > 0, "cancelled" if changed else "left alone: a result is in progress or successful"


def late_results(db, names):
    """{workunit: [host, ...]} for the cancelled units that have an unsent or in-progress result
    now. The cancel ended every unsent result and left the unit alone if one was in progress, so
    such a result was created by a scheduler request that read the unit before the cancel
    committed."""
    if not names:
        return {}
    cur = db.cursor()
    marks = ", ".join(["%s"] * len(names))
    cur.execute("SELECT w.name, r.hostid FROM result r JOIN workunit w ON w.id = r.workunitid "
                f"WHERE w.name IN ({marks}) AND r.server_state IN (%s, %s) ORDER BY w.name, r.hostid",
                [*names, UNSENT, IN_PROGRESS])
    late = {}
    for name, host in cur.fetchall():
        late.setdefault(name, []).append(int(host))
    db.commit()
    return late


def connect(args):
    import MySQLdb  # only in the server image

    cfg = ET.parse(args.config).find("config")
    return MySQLdb.connect(host=cfg.findtext("db_host"), user=cfg.findtext("db_user"),
                           passwd=cfg.findtext("db_passwd"), db=cfg.findtext("db_name"),
                           ssl={"ca": args.db_ca}, read_default_file=args.db_defaults,
                           read_default_group="client")


def now_of(cur):
    cur.execute("SELECT UNIX_TIMESTAMP()")
    return int(cur.fetchone()[0])


def positive(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def run(args, out=sys.stdout, connect_db=connect, canceller=cancel, late=late_results, wait=time.sleep):
    if args.command == "count":
        print(json.dumps(counts(load_list(args.out)), sort_keys=True), file=out)
        return 0
    db = connect_db(args)
    cur = db.cursor()
    cur.execute("SET SESSION TRANSACTION READ ONLY")
    now = now_of(cur)
    found = find(cur, args.handoff, now, int(args.stale_hours * 3600))
    units = load_list(args.out)
    now_iso = iso(now)
    merge(units, found, now_iso)
    report = {"candidates": counts({e["workunit"]: e for e in found}), "list": args.out}
    if args.command == "plan":
        write_list(args.out, units)
        print(json.dumps(report, sort_keys=True), file=out)
        return 0
    if args.app == NATIVE_APP:
        sys.exit(f"{NATIVE_APP} is settled by native-stranded.py")
    mine = [e for e in found if e["app"] == args.app] if args.app else []
    chosen = [e for e in mine if e["job"] is not None or args.any_name]
    report["settle"] = {"app": args.app, "units": len(chosen), "other_names_left": len(mine) - len(chosen)}
    if not args.apply:
        # A preview and a plan write the list too: it is the record of what was found.
        write_list(args.out, units)
        print(json.dumps(report, sort_keys=True), file=out)
        return 0
    if not args.app or args.max_units is None or args.confirm_count is None or not args.journal:
        sys.exit("--apply needs --app, --max-units, --confirm-count and --journal")
    if args.confirm_count != len(chosen):
        sys.exit(f"--confirm-count {args.confirm_count} is not the {len(chosen)} units of {args.app} "
                 "this run would cancel")
    if args.max_units < 1:
        sys.exit("--max-units is at least 1")
    # The audit journal opens before anything changes: a bad path fails here, not after a cancel.
    journal = open(args.journal, "a", encoding="utf-8")
    write_list(args.out, units)  # a unit is on the list before anything about it changes
    writer = connect_db(args)
    done = skipped = 0
    cancelled = []
    with journal:
        for entry in chosen[: args.max_units]:
            ok, detail = canceller(writer, entry["workunit"])
            journal.write(json.dumps({"at": now_iso, "workunit": entry["workunit"], "app": entry["app"],
                                      "job": entry["job"], "hosts": entry["hosts"],
                                      "reason": entry["reason"], "cancelled": ok, "detail": detail},
                                     sort_keys=True) + "\n")
            journal.flush()
            if not ok:
                skipped += 1
                continue
            units[entry["workunit"]]["settled_at"] = now_iso
            write_list(args.out, units)
            done += 1
            cancelled.append(entry["workunit"])
        # A scheduler request that read a unit before its cancel committed may still create a
        # result for it (see the module text): give such a request time to end, then look.
        raced = {}
        if cancelled:
            wait(args.late_result_wait_secs)
            raced = late(writer, cancelled)
        for name, hosts in sorted(raced.items()):
            units[name]["late_result_hosts"] = hosts
            journal.write(json.dumps({"at": now_iso, "workunit": name, "late_result_hosts": hosts,
                                      "detail": "a result was created while the unit was cancelled"},
                                     sort_keys=True) + "\n")
        if raced:
            journal.flush()
            write_list(args.out, units)
    report.update(cancelled=done, skipped=skipped, late_results=len(raced))
    print(json.dumps(report, sort_keys=True), file=out)
    return 0 if skipped == 0 and not raced else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (("plan", "count the stranded units and write the list; changes no unit"),
                       ("settle", "cancel one app's stranded units; a preview without --apply"),
                       ("count", "count the durable list file only")):
        p = sub.add_parser(name, help=text)
        p.add_argument("--out", default=DEFAULT_OUT, help=f"the durable list (default {DEFAULT_OUT})")
        if name == "count":
            continue
        p.add_argument("--stale-hours", type=float, default=6.0,
                       help="least age at which a unit with no result is stranded, when its "
                            "delay_bound is shorter (default 6)")
        p.add_argument("--handoff", default=DEFAULT_HANDOFF, help="the bridge's journals")
        p.add_argument("--project", default=DEFAULT_PROJECT,
                       help=f"the project directory whose config.xml names the database (default {DEFAULT_PROJECT})")
        p.add_argument("--config", help="the project config to read instead of <project>/config.xml")
        p.add_argument("--db-ca", default="/usr/local/share/usnm/mysql-ca.pem")
        p.add_argument("--db-defaults", default="/usr/local/share/usnm/mysql-tls.cnf")
        if name == "settle":
            p.add_argument("--app", help="the one app whose units this run cancels")
            p.add_argument("--any-name", action="store_true",
                           help="also cancel units not named for a job (usnm_<sha>)")
            p.add_argument("--apply", action="store_true", help="cancel the units; without it only preview")
            p.add_argument("--max-units", type=positive, help="most units to cancel in this run")
            p.add_argument("--confirm-count", type=int, help="the preview's settle.units")
            p.add_argument("--journal", help="append-only JSON-lines record of every cancel")
            p.add_argument("--late-result-wait-secs", type=float, default=5.0,
                           help="how long after the last cancel the cancelled units' results are "
                                "read again for one the scheduler created meanwhile (default 5)")
    args = parser.parse_args(argv)
    if args.command != "count" and args.stale_hours < 0:
        parser.error("--stale-hours is not negative")
    if args.command == "settle" and args.late_result_wait_secs < 0:
        parser.error("--late-result-wait-secs is not negative")
    if args.command != "count" and args.config is None:
        args.config = f"{args.project}/config.xml"
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
