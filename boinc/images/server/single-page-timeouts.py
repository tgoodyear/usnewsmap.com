#!/usr/bin/env python3
"""Set aside single-page OCR workunits whose page ran past the Tesseract time limit (#2518).

A page that makes Tesseract run past its limit in a bundle goes back to the queue as a
workunit of its own. Alone it runs past the limit again, and an ordinary workunit is sent
again until three results have failed, each holding a core for the whole limit. This step
gives such a page one attempt.

`settle` reads the single-page `usnm_ocr` workunits that are still open, have a result that
ended as a client error whose output holds the Tesseract time limit message, and have no
result in progress. Without `--apply` it prints what it would do and writes nothing. With
`--apply` it writes each workunit to the journal as planned, then, in one transaction per
workunit that locks the unit and its results and checks them again, sets `max_error_results`
to 0 and `transition_time` to now and ends the unsent replacement result as not needed. The
outcome is then written to the journal. The transitioner marks the workunit as failed and
the page takes the ordinary failed-page path. The step never sets `error_mask`, never
deletes a row or a file, and never touches a scan.

`list` prints the pages set aside, one line each, with the reason
"single-page tesseract timeout". It reads the journal and no database.

A workunit that failed for any other reason is not matched and keeps its three attempts. A
bundle workunit is never matched: its name has another form.
"""
import argparse
import binascii
import datetime as dt
import fcntl
import json
import os
import re
import subprocess
import sys

REASON = "single-page tesseract timeout"
APP = "usnm_ocr"
# A single-page workunit is usnm_<job id>. A bundle is usnm_ocrb_<id> and never matches.
NAME = re.compile(r"usnm_([0-9a-f]{64})")
# The worker's error text for a run past the limit: "tesseract took over 1800s".
TIMEOUT_TEXT = "tesseract took over"
# The worker's last line on a failed run (#1869), when it prints one.
FAILURE_LINE = "usnm_engine_failure "
UNSENT, IN_PROGRESS, OVER = 2, 4, 5
SUCCESS, CLIENT_ERROR, DIDNT_NEED = 1, 3, 5
# The end of a result's output is enough: the error and the failure line are its last lines.
TAIL_BYTES = 4096
DEFAULT_LIMIT = 500
MAX_LIMIT = 5000
# Result rows read per query, and the most queries one run makes, so a run of results that
# only quote the message cannot hide the time limit failures behind it.
PAGE = 500
MAX_PAGES = 40
CHUNK = 100

# A unit with a result in progress, or one that came back as a success and waits for the
# validator, is not matched: that attempt finishes.
CANDIDATES = """
SELECT w.name, r.id, r.hostid, r.exit_status, HEX(RIGHT(r.stderr_out, {tail})),
       (SELECT COUNT(*) FROM result e
         WHERE e.workunitid = w.id AND e.server_state = {over} AND e.outcome = {client_error})
  FROM workunit w
  JOIN app a ON a.id = w.appid
  JOIN result r ON r.workunitid = w.id
 WHERE a.name = '{app}'
   AND w.name REGEXP '^usnm_[0-9a-f]{{64}}$'
   AND w.error_mask = 0
   AND w.canonical_resultid = 0
   AND w.max_error_results > 0
   AND r.id > {after}
   AND r.server_state = {over}
   AND r.outcome = {client_error}
   AND r.stderr_out LIKE '%{text}%'
   AND NOT EXISTS (SELECT 1 FROM result p
                    WHERE p.workunitid = w.id
                      AND (p.server_state = {in_progress}
                           OR (p.server_state = {over} AND p.outcome = {success})))
 ORDER BY r.id
 LIMIT {page}
"""

# One unit, in one transaction. The unit's row and its result rows are locked first, so the
# scheduler cannot send a result while the unit is checked again and closed. The unsent
# replacement is ended as not needed in the same transaction, as the transitioner would end
# it, so nothing can be sent after the commit either. The last statement prints the name and
# 1 when this transaction closed the unit.
SET_ASIDE = """
SET @wid = NULL, @closed = 0;
START TRANSACTION;
SELECT id INTO @wid FROM workunit WHERE name = '{name}' FOR UPDATE;
SELECT COUNT(*) INTO @locked FROM result WHERE workunitid = @wid FOR UPDATE;
UPDATE workunit w
   SET w.max_error_results = 0, w.transition_time = UNIX_TIMESTAMP()
 WHERE w.id = @wid
   AND w.error_mask = 0
   AND w.canonical_resultid = 0
   AND w.max_error_results > 0
   AND NOT EXISTS (SELECT 1 FROM result q
                    WHERE q.workunitid = w.id
                      AND (q.server_state = {in_progress}
                           OR (q.server_state = {over} AND q.outcome = {success})));
SET @closed = ROW_COUNT();
UPDATE result SET server_state = {over}, outcome = {didnt_need}
 WHERE workunitid = @wid AND server_state = {unsent} AND @closed = 1;
COMMIT;
SELECT '{name}', @closed;
"""

CLOSED = "SELECT name FROM workunit WHERE name IN ({names}) AND max_error_results = 0"


def mysql(defaults_file, database):
    """Runs one statement with the mysql client and returns its rows as lists of fields."""
    def run(statement):
        out = subprocess.run(
            ["mysql", f"--defaults-extra-file={defaults_file}", "--ssl",
             "--ssl-verify-server-cert", "--ssl-ca=/usr/local/share/usnm/mysql-ca.pem",
             "--batch", "--skip-column-names", f"--database={database}", "--execute", statement],
            check=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120,
        ).stdout
        return [line.split("\t") for line in out.splitlines() if line]
    return run


def timed_out(tail):
    """Whether a result's output says Tesseract ran past its limit.

    The time limit message must be there. When the worker also printed its failure line, the
    class there must be "timeout", so another failure that only quotes the message is left
    alone. The line is read as the server reads it (`EngineFailure::last_in`): the last line
    that holds the marker counts, wherever the marker is on it, and the first JSON value
    after the marker is the failure. A line that cannot be read is no line.
    """
    if TIMEOUT_TEXT not in tail:
        return False
    lines = [line for line in tail.splitlines() if FAILURE_LINE in line]
    if not lines:
        return True
    try:
        failure, _ = json.JSONDecoder().raw_decode(lines[-1].split(FAILURE_LINE, 1)[1].lstrip())
    except ValueError:
        return True
    if not isinstance(failure, dict) or "class" not in failure:
        return True
    return failure["class"] == "timeout"


def page_of(handoff, job):
    """The page the job reads, from the server's journal, or None when it cannot be read."""
    if not handoff:
        return None
    try:
        with open(os.path.join(handoff, "jobs", job, "record.json"), encoding="utf-8") as f:
            return json.load(f)["job"]["message"]["page"]
    except (OSError, ValueError, KeyError, TypeError):
        return None


def find(sql, limit):
    """Up to `limit` workunits to set aside, in the order their first timeout was read.

    The limit counts accepted workunits. Rows that are rejected here are passed over by
    reading on from the last result id, for at most MAX_PAGES queries.
    """
    found = {}
    after = 0
    for _ in range(MAX_PAGES):
        rows = sql(CANDIDATES.format(
            tail=TAIL_BYTES, over=OVER, client_error=CLIENT_ERROR, in_progress=IN_PROGRESS,
            success=SUCCESS, app=APP, text=TIMEOUT_TEXT, after=after, page=PAGE))
        for row in rows:
            if len(row) != 6 or not row[1].isdigit():
                continue
            name, result, host, exit_status, tail_hex, errors = row
            after = max(after, int(result))
            match = NAME.fullmatch(name)
            if not match or name in found:
                continue
            try:
                tail = binascii.unhexlify(tail_hex).decode("utf-8", "replace")
                entry = {"workunit": name, "job": match.group(1), "result": int(result),
                         "host": int(host), "exit_status": int(exit_status),
                         "error_results": int(errors)}
            except (binascii.Error, ValueError):
                continue
            if timed_out(tail):
                found[name] = entry
                if len(found) >= limit:
                    return list(found.values())
        if len(rows) < PAGE:
            break
    return list(found.values())


def write(out, line):
    out.write(json.dumps(line, sort_keys=True) + "\n")
    out.flush()
    os.fsync(out.fileno())


def reconcile(sql, journal, out, now):
    """Finishes what an interrupted run left: a planned line with no outcome after it.

    The unit is read again. If it is closed, the page is recorded as set aside. If not, the
    line is closed as left open, and the next search finds the unit again.
    """
    pending = {}
    for line in read_journal(journal):
        if line.get("state") == "planned":
            pending[line["workunit"]] = line
        else:
            pending.pop(line.get("workunit"), None)
    names = [name for name in pending if NAME.fullmatch(name)]
    recovered = []
    for start in range(0, len(names), CHUNK):
        chunk = names[start:start + CHUNK]
        closed = {row[0] for row in sql(CLOSED.format(
            names=", ".join(f"'{name}'" for name in chunk)))}
        for name in chunk:
            state = "set_aside" if name in closed else "left_open"
            line = {**pending[name], "state": state, "set_aside_at": now, "recovered": True}
            write(out, line)
            if state == "set_aside":
                recovered.append(line)
    return recovered


def settle(sql, journal, handoff, limit, apply, now):
    """Sets the found workunits aside. Returns (found, set aside)."""
    if not apply:
        return find(sql, limit), []
    os.makedirs(os.path.dirname(journal) or ".", exist_ok=True)
    # The journal's lock keeps two runs apart. Each unit is written to the journal as planned
    # and synced before its update, and its outcome is written after, so a run that stops in
    # between leaves a line the next run finishes (`reconcile`).
    with open(journal, "a", encoding="utf-8") as out:
        fcntl.flock(out, fcntl.LOCK_EX)
        done = reconcile(sql, journal, out, now)
        found = find(sql, limit)
        for start in range(0, len(found), CHUNK):
            chunk = found[start:start + CHUNK]
            for entry in chunk:
                entry["reason"] = REASON
                entry["page"] = page_of(handoff, entry["job"])
                write(out, {**entry, "state": "planned", "planned_at": now})
            rows = sql("".join(SET_ASIDE.format(
                name=entry["workunit"], in_progress=IN_PROGRESS, over=OVER, success=SUCCESS,
                didnt_need=DIDNT_NEED, unsent=UNSENT) for entry in chunk))
            closed = {row[0] for row in rows if len(row) == 2 and row[1] == "1"}
            for entry in chunk:
                state = "set_aside" if entry["workunit"] in closed else "left_open"
                line = {**entry, "state": state, "set_aside_at": now}
                write(out, line)
                if state == "set_aside":
                    done.append(line)
    return found, done


def read_journal(journal):
    """Every line of the journal. A missing journal is an empty list."""
    try:
        with open(journal, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return []


def read_list(journal):
    """The pages set aside: the journal's lines in that state."""
    return [line for line in read_journal(journal) if line.get("state") == "set_aside"]


def main(argv=None, sql=None, out=sys.stdout):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    settle_args = sub.add_parser("settle", help="set aside the timed out single pages")
    settle_args.add_argument("--mysql-defaults-file", required=True)
    settle_args.add_argument("--database", required=True)
    settle_args.add_argument("--journal", required=True)
    settle_args.add_argument("--handoff", default="",
                             help="the server's hand-off directory, to name each page")
    settle_args.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    settle_args.add_argument("--apply", action="store_true",
                             help="write the journal and the workunits (default: preview)")
    list_args = sub.add_parser("list", help="print the pages set aside so far")
    list_args.add_argument("--journal", required=True)
    args = parser.parse_args(argv)
    if args.command == "list":
        for line in read_list(args.journal):
            print(json.dumps(line, sort_keys=True), file=out)
        return 0
    if not 1 <= args.limit <= MAX_LIMIT:
        parser.error(f"--limit must be 1 to {MAX_LIMIT}")
    if not re.fullmatch(r"[A-Za-z0-9_]+", args.database):
        parser.error("invalid database name")
    if sql is None:
        sql = mysql(args.mysql_defaults_file, args.database)
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    found, done = settle(sql, args.journal, args.handoff, args.limit, args.apply, now)
    print(json.dumps({"reason": REASON, "applied": args.apply, "found": len(found),
                      "set_aside": len(done),
                      "recovered": sum(1 for line in done if line.get("recovered")),
                      "workunits": [entry["workunit"] for entry in found]}), file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
