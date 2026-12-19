#!/usr/bin/env python3
"""Set aside single-page OCR workunits whose page ran past the Tesseract time limit (#2518).

A page that makes Tesseract run past its limit in a bundle goes back to the queue as a
workunit of its own. Alone it runs past the limit again, and an ordinary workunit is sent
again until three results have failed, each holding a core for the whole limit. This step
gives such a page one attempt.

`settle` reads the single-page `usnm_ocr` workunits that are still open, have a result that
ended as a client error whose output holds the Tesseract time limit message, and have no
result in progress. Without `--apply` it prints what it would do and writes nothing. With
`--apply` it appends one line per workunit to the journal, then sets `max_error_results` to 0
and `transition_time` to now, in one statement that only matches a workunit that is still
open. The transitioner then marks the workunit as failed, the unsent replacement result ends
as not needed, and the page takes the ordinary failed-page path. The step never sets
`error_mask`, never deletes a row or a file, and never touches a scan.

`list` prints the journal: one line per page set aside, with the reason
"single-page tesseract timeout". It reads no database.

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
OVER, IN_PROGRESS, CLIENT_ERROR = 5, 4, 3
# The end of a result's output is enough: the error and the failure line are its last lines.
TAIL_BYTES = 4096
DEFAULT_LIMIT = 500
MAX_LIMIT = 5000
CHUNK = 100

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
   AND r.server_state = {over}
   AND r.outcome = {client_error}
   AND r.stderr_out LIKE '%{text}%'
   AND NOT EXISTS (SELECT 1 FROM result p
                    WHERE p.workunitid = w.id AND p.server_state = {in_progress})
 ORDER BY r.id
 LIMIT {limit}
"""

SET_ASIDE = """
UPDATE workunit
   SET max_error_results = 0, transition_time = UNIX_TIMESTAMP()
 WHERE name IN ({names})
   AND error_mask = 0
   AND canonical_resultid = 0
   AND max_error_results > 0
"""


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
    class on the last such line must be "timeout", so another failure that only quotes the
    message is left alone.
    """
    if TIMEOUT_TEXT not in tail:
        return False
    lines = [line for line in tail.splitlines() if line.startswith(FAILURE_LINE)]
    if not lines:
        return True
    try:
        return json.loads(lines[-1][len(FAILURE_LINE):]).get("class") == "timeout"
    except (ValueError, AttributeError):
        return False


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
    """The workunits to set aside, one entry each, in the order their first timeout was read."""
    rows = sql(CANDIDATES.format(tail=TAIL_BYTES, over=OVER, client_error=CLIENT_ERROR,
                                 in_progress=IN_PROGRESS, app=APP, text=TIMEOUT_TEXT,
                                 limit=int(limit)))
    found = {}
    for row in rows:
        if len(row) != 6:
            continue
        name, result, host, exit_status, tail_hex, errors = row
        match = NAME.fullmatch(name)
        if not match or name in found:
            continue
        try:
            tail = binascii.unhexlify(tail_hex).decode("utf-8", "replace")
        except (binascii.Error, ValueError):
            continue
        if not timed_out(tail):
            continue
        found[name] = {"workunit": name, "job": match.group(1), "result": int(result),
                       "host": int(host), "exit_status": int(exit_status),
                       "error_results": int(errors)}
    return list(found.values())


def settle(sql, journal, handoff, limit, apply, now):
    """Sets the found workunits aside. Returns (found, set aside)."""
    if not apply:
        return find(sql, limit), []
    os.makedirs(os.path.dirname(journal) or ".", exist_ok=True)
    done = []
    # The journal is opened before any update, so a page is never set aside without a place
    # to record it. Its lock keeps two runs from recording the same workunit twice.
    with open(journal, "a", encoding="utf-8") as out:
        fcntl.flock(out, fcntl.LOCK_EX)
        found = find(sql, limit)
        for start in range(0, len(found), CHUNK):
            chunk = found[start:start + CHUNK]
            names = ", ".join(f"'{entry['workunit']}'" for entry in chunk)
            sql(SET_ASIDE.format(names=names))
            closed = {row[0] for row in sql(
                f"SELECT name FROM workunit WHERE name IN ({names}) AND max_error_results = 0")}
            for entry in chunk:
                if entry["workunit"] not in closed:
                    continue
                line = {"reason": REASON, "set_aside_at": now,
                        "page": page_of(handoff, entry["job"]), **entry}
                out.write(json.dumps(line, sort_keys=True) + "\n")
                out.flush()
                os.fsync(out.fileno())
                done.append(line)
    return found, done


def read_list(journal):
    """Every line of the journal. A missing journal is an empty list."""
    try:
        with open(journal, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return []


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
                      "workunits": [entry["workunit"] for entry in found]}), file=out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
