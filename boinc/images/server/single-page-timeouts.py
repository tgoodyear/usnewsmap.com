#!/usr/bin/env python3
"""Set aside single-page OCR workunits whose page ran past the Tesseract time limit (#2518).

A page that makes Tesseract run past its limit in a bundle goes back to the queue as a
workunit of its own. Alone it can run past the limit again, and each such try holds a core
for the whole limit. The computer is often too slow or too busy: in December 2026 most of
the pages that were sent again after a timeout were then read on another computer. This step
gives such a page three tries (`--tries`). An ordinary workunit would allow a fourth, because
BOINC fails a unit when its errors exceed `max_error_results`, which is 3.

`settle` reads the single-page `usnm_ocr` workunits that are still open, have as many
results as `--tries` that ended as a client error at the Tesseract time limit, and have no
result in progress. Without `--apply` it prints what it would do and writes nothing. With
`--apply` it writes each workunit to the journal as planned, then, in one transaction per
workunit that locks the unit and its results and checks them again, sets `max_error_results`
to 0 and `transition_time` to now and ends the unsent replacement result as not needed. The
outcome is then written to the journal. The transitioner marks the workunit as failed and
the page takes the ordinary failed-page path. The step never sets `error_mask`, never
deletes a row or a file, and never touches a scan.

`list` prints the pages set aside, one line each, with the reason
"single-page tesseract timeout". It reads the journal and no database.

Each run also checks the units set aside before, and ends a result the transitioner added
after the fact. A run has a time limit of its own (`--deadline-secs`).

A workunit that failed for any other reason is not matched and keeps its ordinary retries. A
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
import time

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
# The tries a page gets at the limit. A unit has failed by itself at its fourth error, so
# more than three would never be reached.
DEFAULT_TRIES = 3
MAX_TRIES = 3
# One run's time in seconds, so the inventory that follows always has its own.
DEFAULT_DEADLINE = 120
MAX_DEADLINE = 600
# The newest pages set aside whose units are checked again on each run (`SWEEP`).
SWEEP_UNITS = 1000

# A unit with a result in progress, or one that came back as a success and waits for the
# validator, is not matched: that attempt finishes. The time limit must be the unit's newest
# client error, which is the one `spool-out` records for the page (#1869). If a later attempt
# failed another way, the unit keeps its ordinary retries. The fifth column holds the end of
# each client error's output, newest first, so `find` can count the timeouts among them. It is
# far longer than the 1,024 bytes `GROUP_CONCAT` returns by default.
CANDIDATES = """
SET SESSION group_concat_max_len = 1048576;
SELECT w.name, r.id, r.hostid, r.exit_status,
       (SELECT GROUP_CONCAT(COALESCE(HEX(RIGHT(t.stderr_out, {tail})), '')
                            ORDER BY t.id DESC SEPARATOR ',')
          FROM result t
         WHERE t.workunitid = w.id AND t.server_state = {over} AND t.outcome = {client_error}),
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
   AND r.id = (SELECT MAX(l.id) FROM result l
                WHERE l.workunitid = w.id AND l.server_state = {over}
                  AND l.outcome = {client_error})
   AND (SELECT COUNT(*) FROM result c
         WHERE c.workunitid = w.id AND c.server_state = {over}
           AND c.outcome = {client_error}) >= {tries}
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

# The transitioner reads a unit and writes its results in two steps. If it read a unit just
# before the step closed it, it can still add a replacement result after the step's commit.
# Each run therefore checks the units it set aside before: an unsent result of a closed unit
# is ended as not needed, and a unit whose error mask is still unset is handed to the
# transitioner again.
SWEEP = """
UPDATE result r JOIN workunit w ON w.id = r.workunitid
   SET r.server_state = {over}, r.outcome = {didnt_need}
 WHERE w.name IN ({names}) AND w.max_error_results = 0 AND w.canonical_resultid = 0
   AND r.server_state = {unsent};
UPDATE workunit SET transition_time = UNIX_TIMESTAMP()
 WHERE name IN ({names}) AND max_error_results = 0 AND error_mask = 0
   AND canonical_resultid = 0;
"""


class Deadline:
    """The time one run may take."""

    def __init__(self, seconds):
        self.end = time.monotonic() + seconds

    def left(self):
        return self.end - time.monotonic()

    def over(self):
        return self.left() <= 0


class Busy(Exception):
    """Another run holds the journal's lock."""


def session_limits(seconds):
    """The statement that bounds the session's work on the server to the time left.

    Stopping the client does not stop a statement on the server at once. The server itself
    ends a read that runs longer than `max_execution_time`, and a statement that waits longer
    than `innodb_lock_wait_timeout` for a row lock. The client then exits on that error, the
    connection closes and the server rolls the open transaction back.
    """
    return (f"SET SESSION max_execution_time = {max(1, int(seconds * 1000))}, "
            f"innodb_lock_wait_timeout = {max(1, int(seconds))};\n")


def mysql(defaults_file, database, deadline):
    """Runs one statement with the mysql client and returns its rows as lists of fields.

    A statement gets what is left of the run's time, on the server (`session_limits`) and
    as the client's own limit.
    """
    def run(statement):
        if deadline.over():
            raise TimeoutError("the run's time is used up")
        statement = session_limits(deadline.left()) + statement
        out = subprocess.run(
            ["mysql", f"--defaults-extra-file={defaults_file}", "--ssl",
             "--ssl-verify-server-cert", "--ssl-ca=/usr/local/share/usnm/mysql-ca.pem",
             "--batch", "--skip-column-names", f"--database={database}", "--execute", statement],
            check=True, text=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=deadline.left(),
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


def find(sql, limit, deadline=None, tries=DEFAULT_TRIES):
    """Up to `limit` workunits to set aside, in the order of their newest timeouts.

    A unit is accepted when its newest client error is a timeout and at least `tries` of its
    client errors are.

    The limit counts accepted workunits. Rows that are rejected here are passed over by
    reading on from the last result id, for at most MAX_PAGES queries and until the run's
    time is used up.
    """
    found = {}
    after = 0
    for _ in range(MAX_PAGES):
        if deadline and deadline.over():
            break
        rows = sql(CANDIDATES.format(
            tail=TAIL_BYTES, over=OVER, client_error=CLIENT_ERROR, in_progress=IN_PROGRESS,
            success=SUCCESS, app=APP, text=TIMEOUT_TEXT, after=after, page=PAGE,
            tries=tries))
        for row in rows:
            if len(row) != 6 or not row[1].isdigit():
                continue
            name, result, host, exit_status, tails_hex, errors = row
            after = max(after, int(result))
            match = NAME.fullmatch(name)
            if not match or name in found:
                continue
            try:
                timeouts = [timed_out(binascii.unhexlify(tail).decode("utf-8", "replace"))
                            for tail in tails_hex.split(",")]
                entry = {"workunit": name, "job": match.group(1), "result": int(result),
                         "host": int(host), "exit_status": int(exit_status),
                         "error_results": int(errors), "timeouts": sum(timeouts)}
            except (binascii.Error, ValueError):
                continue
            if timeouts[0] and sum(timeouts) >= tries:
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
    line is closed as left open, and the next search finds the unit again. Returns the lines
    recovered as set aside, and the newest units set aside before.
    """
    pending = {}
    earlier = []
    for line in read_journal(journal, repair=True):
        if line.get("state") == "planned":
            pending[line["workunit"]] = line
            continue
        pending.pop(line.get("workunit"), None)
        if line.get("state") == "set_aside" and NAME.fullmatch(str(line.get("workunit"))):
            earlier.append(line["workunit"])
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
    return recovered, earlier[-SWEEP_UNITS:]


def sweep(sql, names):
    """Ends a result the transitioner added to a unit after it was set aside (`SWEEP`)."""
    for start in range(0, len(names), CHUNK):
        sql(SWEEP.format(names=", ".join(f"'{name}'" for name in names[start:start + CHUNK]),
                         over=OVER, didnt_need=DIDNT_NEED, unsent=UNSENT))


def settle(sql, journal, handoff, limit, apply, now, deadline=None, tries=DEFAULT_TRIES):
    """Sets the found workunits aside. Returns (found, set aside)."""
    if not apply:
        return find(sql, limit, deadline, tries), []
    os.makedirs(os.path.dirname(journal) or ".", exist_ok=True)
    # The journal's lock keeps two runs apart. It is taken without waiting: a run that finds
    # it held leaves the work to the run that holds it (`Busy`). Each unit is written to the journal as planned
    # and synced before its update, and its outcome is written after, so a run that stops in
    # between leaves a line the next run finishes (`reconcile`).
    with open(journal, "a", encoding="utf-8") as out:
        try:
            fcntl.flock(out, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy() from None
        done, earlier = reconcile(sql, journal, out, now)
        sweep(sql, earlier + [line["workunit"] for line in done])
        found = find(sql, limit, deadline, tries)
        for start in range(0, len(found), CHUNK):
            if deadline and deadline.over():
                break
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


def read_journal(journal, repair=False):
    """Every line of the journal. A missing journal is an empty list.

    A write that was cut short leaves a last line with no newline. That line is passed over,
    and with `repair` (under the journal's lock) it is cut off the file, so the next line
    starts clean. Its unit was not updated yet: the planned line is synced before the update.
    Any other line that cannot be read is an error, and nothing is written.
    """
    try:
        with open(journal, "rb") as f:
            data = f.read()
    except FileNotFoundError:
        return []
    whole = data.rfind(b"\n") + 1
    if repair and whole < len(data):
        os.truncate(journal, whole)
    return [json.loads(line) for line in data[:whole].decode("utf-8").splitlines()
            if line.strip()]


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
    settle_args.add_argument("--tries", type=int, default=DEFAULT_TRIES,
                             help="the timeouts after which a page is set aside")
    settle_args.add_argument("--deadline-secs", type=int, default=DEFAULT_DEADLINE,
                             help="the time the run may take")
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
    if not 1 <= args.tries <= MAX_TRIES:
        parser.error(f"--tries must be 1 to {MAX_TRIES}")
    if not re.fullmatch(r"[A-Za-z0-9_]+", args.database):
        parser.error("invalid database name")
    if not 1 <= args.deadline_secs <= MAX_DEADLINE:
        parser.error(f"--deadline-secs must be 1 to {MAX_DEADLINE}")
    deadline = Deadline(args.deadline_secs)
    if sql is None:
        sql = mysql(args.mysql_defaults_file, args.database, deadline)
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        found, done = settle(sql, args.journal, args.handoff, args.limit, args.apply, now,
                             deadline, args.tries)
    except Busy:
        print(json.dumps({"reason": REASON, "applied": False,
                          "skipped": "another run holds the journal"}), file=out)
        return 0
    print(json.dumps({"reason": REASON, "applied": args.apply, "found": len(found),
                      "set_aside": len(done),
                      "recovered": sum(1 for line in done if line.get("recovered")),
                      "workunits": [entry["workunit"] for entry in found]}), file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
