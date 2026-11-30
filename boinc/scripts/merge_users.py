#!/usr/bin/env python3
"""Merge BOINC user accounts into one: move hosts, results, credit and forum content.

Stock BOINC has no way to merge two user accounts (merge_by_name only merges one user's
duplicate host records). This moves everything that records work or authorship from each
--from user to the --into user, in one transaction:

  - host, result, batch, credited_job, assignment (user targets), team founder
  - thread, post, post_ratings, subscriptions, private_messages (both ends), notify
  - user.total_credit, user.expavg_credit and user.posts, and credit_user per app, with the
    recent averages decayed to now (one-week half-life, as BOINC's update_average does) before
    they are added

Rows tied to the old account itself (profile, forum preferences, tokens, consent, friends,
badges, team history and admin rights, job-submission rights, sent email) stay with it. Delete
the old accounts from the ops pages afterwards; nothing they still hold is work history.

Every run is a dry run unless --apply is given, and the dry run only reads. It refuses when:

  - a --from computer has talked to the scheduler in the last --quiet-hours: its client is still
    attached with the old account key, so move it first with client_account.py
    (docs/boinc/volunteer/linux.md) and let it drain
  - a --from user has a result in progress
  - any user involved is assignment-only (seti_id set), such as the dedicated acceptance account
  - a table this tool doesn't know has a user column holding a --from user's ID

--apply also needs the project stopped (bin/stop) and --confirm-project-stopped: the validator
and update_stats write user and credit_user averages computed from values they read earlier, so
one running across the merge could overwrite the merged credit. As a check, it refuses while any
other connection to the database is visible in the process list. That list shows other
accounts' connections only with the global PROCESS privilege, and the daemons connect as their
own account, so --apply refuses unless the account it runs as has PROCESS on *.* (root has it;
the project's admin account, granted only on the BOINC database, does not).

--apply needs --receipt: a 0600 JSON file, written before COMMIT, with the accounts' old credit
rows, the IDs of every row moved, and the full rows of every duplicate deleted and of the --into
user's rows in those tables beforehand, so the merge can be undone by hand.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

HALF_LIFE = 7 * 86400
USER_COLUMNS = ("userid", "user_id", "owner", "user", "senderid", "user_src", "user_dest")

# (table, user column, key columns recorded in the receipt, whether a unique key that
# includes the user column can collide; colliding rows are duplicates of the target's and
# are deleted).
MOVE = (
    ("host", "userid", ("id",), False),
    ("result", "userid", ("id",), False),
    ("batch", "user_id", ("id",), False),
    ("credited_job", "userid", ("workunitid",), True),
    ("team", "userid", ("id",), False),
    ("thread", "owner", ("id",), False),
    ("post", "user", ("id",), False),
    ("post_ratings", "user", ("post",), True),
    ("subscriptions", "userid", ("threadid",), True),
    ("private_messages", "userid", ("id",), False),
    ("private_messages", "senderid", ("id",), False),
    ("notify", "userid", ("id",), True),
)
LEAVE = {
    ("profile", "userid"), ("forum_preferences", "userid"), ("forum_logging", "userid"),
    ("sent_email", "userid"), ("token", "userid"), ("consent", "userid"),
    ("user_submit", "user_id"), ("user_submit_app", "user_id"), ("friend", "user_src"),
    ("friend", "user_dest"), ("banishment_vote", "userid"), ("donation_paypal", "userid"),
    ("user_deleted", "userid"), ("sticky_file", "user_id"), ("sticky_file_ref", "user_id"),
    ("badge_user", "user_id"), ("team_delta", "userid"), ("team_admin", "userid"),
    ("credit_user", "userid"),  # merged below, not moved
}
IN_PROGRESS = 4


class Refused(Exception):
    pass


def require(condition, message):
    if not condition:
        raise Refused(message)


def ids(values):
    return ", ".join(str(int(value)) for value in values)


def decayed(avg, avg_time, now):
    avg, avg_time = float(avg), float(avg_time)
    if not avg_time or avg <= 0:
        return max(avg, 0.0)
    return avg * math.exp(-max(now - avg_time, 0.0) * math.log(2) / HALF_LIFE)


ESCAPES = {"t": "\t", "n": "\n", "0": "\0", "\\": "\\"}


def unescape(field):
    out, chars = [], iter(field)
    for char in chars:
        if char == "\\":
            code = next(chars, "")
            require(code in ESCAPES, "unexpected database output: escape")
            char = ESCAPES[code]
        out.append(char)
    return "".join(out)


def tls_args(args):
    return ["--ssl", "--ssl-verify-server-cert", f"--ssl-ca={args.mysql_ca}"]


class MysqlSession:
    """One mysql client session fed a statement at a time (as archive_history.py does), so the
    transaction's row locks hold between statements. A session that ends without COMMIT rolls
    back."""

    def __init__(self, args):
        require(re.fullmatch(r"[A-Za-z0-9_]+", args.database), "invalid database name")
        argv = [args.mysql, f"--defaults-extra-file={args.mysql_defaults_file}", *tls_args(args),
                "--batch", "--unbuffered", f"--database={args.database}"]
        try:
            self.process = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=subprocess.PIPE, encoding="utf-8",
                                            errors="surrogateescape")
        except OSError:
            raise Refused("the mysql client could not run") from None

    def rows(self, sql):
        """The statement's rows as dicts of strings."""
        marker = "usnm-merge-" + uuid.uuid4().hex
        try:
            self.process.stdin.write(f"{sql};\nSELECT '{marker}' AS marker;\n")
            self.process.stdin.flush()
        except OSError:
            raise Refused(self.failure(sql)) from None
        lines = []
        while True:
            line = self.process.stdout.readline()
            if not line:
                raise Refused(self.failure(sql))
            line = line.rstrip("\n")
            if line == marker:
                break
            lines.append(line)
        require(lines and lines[-1] == "marker", "unexpected database output")
        # Batch mode (not --raw) escapes tab, newline, NUL and backslash inside values, so a
        # field never spans a separator; anything else is refused rather than misread.
        lines = [[unescape(field) for field in line.split("\t")] for line in lines[:-1]]
        require(all(len(row) == len(lines[0]) for row in lines), "unexpected database output: column count")
        return [dict(zip(lines[0], row)) for row in lines[1:]] if lines else []

    def value(self, sql):
        rows = self.rows(sql)
        return next(iter(rows[0].values())) if rows else None

    def write(self, sql):
        """Run one data-changing statement and return its row count."""
        return int(self.value(f"{sql};\nSELECT ROW_COUNT() AS n"))

    def failure(self, sql):
        with contextlib.suppress(Exception):
            self.process.wait(timeout=5)
        detail = (self.process.stderr.read() or "").strip().splitlines()[-1:] if self.process.stderr else []
        return f"a database statement failed; nothing after it ran: {sql.split()[0]} ... {' '.join(detail)}"

    def close(self):
        with contextlib.suppress(OSError):
            self.process.stdin.close()
        try:
            self.process.wait(timeout=60)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        for stream in (self.process.stdout, self.process.stderr):
            with contextlib.suppress(OSError):
                stream.close()


def plan(db, into, sources, quiet_hours, now, *, lock=False):
    everyone = [into, *sources]
    users = {int(row["id"]): row for row in db.rows(
        "SELECT id, name, teamid, seti_id, total_credit, expavg_credit, expavg_time, posts "
        f"FROM user WHERE id IN ({ids(everyone)}) ORDER BY id" + (" FOR UPDATE" if lock else ""))}
    missing = [user for user in everyone if user not in users]
    require(not missing, f"no such user: {ids(missing)}")
    assignment_only = [user for user in everyone if int(users[user]["seti_id"])]
    require(not assignment_only,
            f"user {ids(assignment_only)} is assignment-only (seti_id set), as the dedicated "
            "acceptance account is; it must not be merged")
    src = ids(sources)
    busy = db.value(f"SELECT COUNT(*) FROM result WHERE userid IN ({src}) AND server_state = {IN_PROGRESS}")
    require(int(busy) == 0, f"{busy} result(s) of the --from users are still in progress; "
                            "drain those computers first")
    recent = db.rows(f"SELECT id, userid, domain_name, rpc_time FROM host WHERE userid IN ({src}) "
                     f"AND rpc_time > {int(now - quiet_hours * 3600)} ORDER BY id")
    require(not recent, "computers still attached with an old account key contacted the scheduler "
                        f"in the last {quiet_hours} h (host {ids(r['id'] for r in recent)}); move them "
                        "to the --into account with client_account.py first")

    known = {(table, column) for table, column, _, _ in MOVE} | LEAVE
    columns = db.rows(
        "SELECT c.TABLE_NAME AS t, c.COLUMN_NAME AS c FROM information_schema.COLUMNS c "
        "JOIN information_schema.TABLES t ON t.TABLE_SCHEMA = c.TABLE_SCHEMA "
        "AND t.TABLE_NAME = c.TABLE_NAME AND t.TABLE_TYPE = 'BASE TABLE' "
        f"WHERE c.TABLE_SCHEMA = DATABASE() AND c.COLUMN_NAME IN ({', '.join(repr(n) for n in USER_COLUMNS)}) "
        "AND c.DATA_TYPE IN ('tinyint', 'smallint', 'mediumint', 'int', 'bigint') ORDER BY 1, 2")
    present = {(row["t"], row["c"]) for row in columns}
    unknown = []
    for table, column in sorted(present - known):
        if int(db.value(f"SELECT COUNT(*) FROM `{table}` WHERE `{column}` IN ({src})")):
            unknown.append(f"{table}.{column}")
    require(not unknown, f"{', '.join(unknown)} refer to a --from user and this tool doesn't know "
                         "what they mean; extend MOVE or LEAVE in merge_users.py first")

    moves = {}
    for table, column, _, _ in MOVE:
        if (table, column) in present:
            moves[f"{table}.{column}"] = int(db.value(f"SELECT COUNT(*) FROM `{table}` WHERE `{column}` IN ({src})"))
    moves["assignment.target_id"] = int(db.value(
        f"SELECT COUNT(*) FROM assignment WHERE target_type = 2 AND target_id IN ({src})"))
    left = {f"{table}.{column}": int(db.value(f"SELECT COUNT(*) FROM `{table}` WHERE `{column}` IN ({src})"))
            for table, column in sorted(LEAVE & present) if table != "credit_user"}

    target = users[into]
    total = sum(float(users[u]["total_credit"]) for u in everyone)
    expavg = sum(decayed(users[u]["expavg_credit"], users[u]["expavg_time"], now) for u in everyone)
    credit_rows = db.rows(f"SELECT userid, appid, credit_type, njobs, total, expavg, expavg_time "
                          f"FROM credit_user WHERE userid IN ({ids(everyone)}) ORDER BY userid, appid, credit_type"
                          + (" FOR UPDATE" if lock else ""))
    per_app = {}
    for row in credit_rows:
        key = (int(row["appid"]), int(row["credit_type"]))
        merged = per_app.setdefault(key, {"njobs": 0, "total": 0.0, "expavg": 0.0})
        merged["njobs"] += int(row["njobs"])
        merged["total"] += float(row["total"])
        merged["expavg"] += decayed(row["expavg"], row["expavg_time"], now)

    warnings = []
    for user in sources:
        team = int(users[user]["teamid"])
        if team and team != int(target["teamid"]):
            warnings.append(f"user {user} is on team {team} and user {into} is not: credit already "
                            f"granted stays with team {team}")
    if left.get("team_admin.userid"):
        warnings.append("a --from user is a team admin; make user "
                        f"{into} an admin of that team on the website if wanted")
    return {
        "into": into, "from": sources, "now": now,
        "users": {str(u): {k: users[u][k] for k in ("name", "teamid", "total_credit", "expavg_credit",
                                                     "expavg_time", "posts")} for u in everyone},
        "credit_after": {"total_credit": total, "expavg_credit": expavg,
                         "posts": sum(int(users[u]["posts"]) for u in everyone)},
        "credit_user_before": credit_rows,
        "credit_user_after": [{"appid": a, "credit_type": t, **v} for (a, t), v in sorted(per_app.items())],
        "move": moves, "leave_with_old_account": left, "warnings": warnings, "present": sorted(present),
    }


def write_receipt(path, receipt):
    staged = path.with_name(path.name + ".new")
    # O_EXCL: never reuse a leftover file whose permissions may be wider than 0600.
    fd = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(receipt, stream, indent=1)
        stream.flush()
        os.fsync(stream.fileno())
    staged.replace(path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


GLOBAL_GRANT = re.compile(r"^GRANT (.+) ON \*\.\* TO ")


def sees_every_connection(db):
    """Whether this account has global PROCESS, without which the process list shows only its
    own account's connections and a daemon's would be missed."""
    for row in db.rows("SHOW GRANTS FOR CURRENT_USER()"):
        grant = GLOBAL_GRANT.match(next(iter(row.values()), ""))
        if grant and re.search(r"\b(PROCESS|ALL PRIVILEGES)\b", grant.group(1)):
            return True
    return False


def apply(db, args, now):
    into, sources, src = args.into, args.sources, ids(args.sources)
    db.rows("SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED")
    require(sees_every_connection(db),
            "the database account lacks the global PROCESS privilege, so a daemon's connection "
            "wouldn't show in the process list; run as an account that has it (such as root)")
    others = db.rows("SELECT ID, USER, COMMAND FROM information_schema.PROCESSLIST "
                     "WHERE DB = DATABASE() AND ID != CONNECTION_ID()")
    require(not others, f"{len(others)} other connection(s) to the database are open; stop the "
                        "project (bin/stop) so no daemon writes credit during the merge")
    db.rows("START TRANSACTION")
    merged = plan(db, into, sources, args.quiet_hours, now, lock=True)
    present = {tuple(name) for name in merged.pop("present")}
    moved, deleted, into_before = {}, {}, {}
    for table, column, keys, collide in MOVE:
        if (table, column) not in present:
            continue
        name = f"{table}.{column}"
        moved[name] = db.rows(f"SELECT `{column}` AS from_user, {', '.join(keys)} FROM `{table}` "
                              f"WHERE `{column}` IN ({src}) FOR UPDATE")
        if collide:
            into_before[name] = db.rows(f"SELECT * FROM `{table}` WHERE `{column}` = {into} FOR UPDATE")
        count = db.write(f"UPDATE {'IGNORE ' if collide else ''}`{table}` SET `{column}` = {into} "
                         f"WHERE `{column}` IN ({src})")
        duplicates = 0
        if collide:
            deleted[name] = db.rows(f"SELECT * FROM `{table}` WHERE `{column}` IN ({src})")
            duplicates = db.write(f"DELETE FROM `{table}` WHERE `{column}` IN ({src})")
            require(duplicates == len(deleted[name]), f"{name}: duplicate count changed under the lock")
        require(count + duplicates == merged["move"][name] == len(moved[name]),
                f"{name}: row count changed under the lock")
    moved["assignment.target_id"] = db.rows(
        f"SELECT target_id AS from_user, id FROM assignment WHERE target_type = 2 AND target_id IN ({src}) FOR UPDATE")
    count = db.write(f"UPDATE assignment SET target_id = {into} WHERE target_type = 2 AND target_id IN ({src})")
    require(count == merged["move"]["assignment.target_id"] == len(moved["assignment.target_id"]),
            "assignment.target_id: row count changed under the lock")

    # The forum shows forum_preferences.posts, which BOINC keeps as the user's count of post rows
    # (html/ops/forum_repair.php); recount it for every account involved.
    counters = []
    if ("forum_preferences", "userid") in present:
        everyone = ids([into, *sources])
        counters = db.rows(f"SELECT userid, posts FROM forum_preferences WHERE userid IN ({everyone}) FOR UPDATE")
        db.write("UPDATE forum_preferences f SET posts = (SELECT COUNT(*) FROM post p WHERE p.user = f.userid) "
                 f"WHERE f.userid IN ({everyone})")
        if not any(int(row["userid"]) == into for row in counters) and merged["move"].get("post.user"):
            merged["warnings"].append(f"user {into} has no forum preferences row yet, so its forum post "
                                      "count shows 0 until ops/forum_repair.php runs")

    after = merged["credit_after"]
    db.write(f"UPDATE user SET total_credit = {after['total_credit']!r}, expavg_credit = {after['expavg_credit']!r}, "
             f"expavg_time = {now!r}, posts = {int(after['posts'])} WHERE id = {into}")
    db.write(f"UPDATE user SET total_credit = 0, expavg_credit = 0, expavg_time = {now!r}, posts = 0 "
             f"WHERE id IN ({src})")
    db.write(f"DELETE FROM credit_user WHERE userid IN ({ids([into, *sources])})")
    for row in merged["credit_user_after"]:
        db.write("INSERT INTO credit_user (userid, appid, njobs, total, expavg, expavg_time, credit_type) "
                 f"VALUES ({into}, {int(row['appid'])}, {int(row['njobs'])}, {row['total']!r}, "
                 f"{row['expavg']!r}, {now!r}, {int(row['credit_type'])})")

    for name in merged["move"]:
        table, column = name.split(".")
        where = f"target_type = 2 AND target_id IN ({src})" if name == "assignment.target_id" else f"`{column}` IN ({src})"
        require(int(db.value(f"SELECT COUNT(*) FROM `{table}` WHERE {where}")) == 0, f"{name} still holds a --from user")

    receipt = {"event": "boinc_merge_users", "apply": True, "committed": False, **merged, "moved_rows": moved,
               "duplicates_deleted": deleted, "into_rows_before": into_before,
               "forum_posts_before": counters}
    write_receipt(args.receipt, receipt)
    db.rows("COMMIT")
    receipt["committed"] = True
    write_receipt(args.receipt, receipt)
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--into", type=int, required=True, help="the user ID that keeps everything")
    parser.add_argument("--from", dest="sources", type=int, action="append", required=True,
                        help="a user ID to merge into --into (repeatable)")
    parser.add_argument("--mysql-defaults-file", required=True, help="a 0600 mysql client defaults file")
    parser.add_argument("--database", required=True, help="the BOINC database's name")
    parser.add_argument("--mysql-ca", default="/usr/local/share/usnm/mysql-ca.pem", help="the server's CA")
    parser.add_argument("--mysql", default="mysql", help="the mysql client")
    parser.add_argument("--quiet-hours", type=float, default=24,
                        help="refuse if a --from computer contacted the scheduler this recently (default 24)")
    parser.add_argument("--apply", action="store_true", help="make the change (default: dry run)")
    parser.add_argument("--receipt", type=Path, help="with --apply: where to write the undo receipt")
    parser.add_argument("--confirm-project-stopped", action="store_true",
                        help="with --apply: the project's daemons and scheduler are stopped (bin/stop)")
    args = parser.parse_args(argv)
    args.sources = sorted(set(args.sources))
    try:
        require(args.into > 0 and all(s > 0 for s in args.sources), "user IDs are positive")
        require(args.into not in args.sources, "--into is also a --from user")
        require(not args.apply or args.receipt, "--apply needs --receipt")
        require(not args.apply or args.confirm_project_stopped,
                "--apply needs --confirm-project-stopped: run bin/stop first so the validator and "
                "update_stats can't overwrite the merged credit")
        require(not args.receipt or not (args.receipt.exists() or args.receipt.with_name(args.receipt.name + ".new").exists()),
                "--receipt (or its .new staging file) already exists; pick a new path")
        now = time.time()
        db = MysqlSession(args)
        try:
            if args.apply:
                result = apply(db, args, now)
                result = {k: v for k, v in result.items()
                          if k not in ("moved_rows", "credit_user_before", "duplicates_deleted", "into_rows_before",
                                       "forum_posts_before")}
            else:
                result = plan(db, args.into, args.sources, args.quiet_hours, now)
                result.pop("present")
                if not sees_every_connection(db):
                    result["warnings"].append("this account lacks the global PROCESS privilege; "
                                              "--apply will refuse to run as it")
                result = {"event": "boinc_merge_users", "apply": False, **result}
        finally:
            db.close()
    except Refused as refused:
        print(json.dumps({"event": "boinc_merge_users", "refused": str(refused)}), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
