"""Actual make_project, Apache/CGI and daemon lifecycle on an existing reviewed image."""
import hashlib
import argparse
import gzip
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET

import fixture

ROOT = Path("/fixture")
PROJECT = ROOT / "share/usnmocr"
SRC = Path("/usr/local/boinc")
TEMPLATES = Path("/usr/local/lib/usnm-boinc")
PROCESSES = []
DAEMONS = (
    ("feeder", ["--allapps", "-d", "3"]),
    ("transitioner", ["-d", "3"]),
    ("script_validator", ["--app", "usnm_ocr", "--init_script", "usnm_ocr_check", "-d", "3"]),
    ("batch_collect_assimilator", ["--app", "usnm_ocr", "-d", "3"]),
)


def run(*args, **kwargs):
    result = subprocess.run(args, capture_output=True, text=True, timeout=120, **kwargs)
    if result.returncode:
        raise RuntimeError(f"{Path(args[0]).name} failed: "
                           + (result.stdout + result.stderr).replace("fixture-only", "[fixture password]")[-3000:])
    return result


def emit(case, **fields):
    print(json.dumps({"case": case, **fields}), flush=True)


def setup():
    os.umask(0o022)
    shutil.copyfile("/dbfixture/ca.pem", fixture.CA)
    fixture.OPTIONS.write_text("[client]\nssl-enforce=1\nssl-verify-server-cert=1\n"
                               "ssl-ca=/usr/local/share/usnm/mysql-ca.pem\n")
    fixture.sql = lambda query: run(
        "mariadb", "--no-defaults", "--protocol=tcp", "--host=tls-db.test",
        "--ssl", "--ssl-verify-server-cert", "--ssl-ca=/dbfixture/ca.pem",
        "-ufixture", "-pfixture-only", "--batch", "--skip-column-names", "-e", query).stdout.strip()


def init_project():
    (ROOT / "share").mkdir()
    result = run("python3", str(SRC / "tools/make_project"), "--no_query", "--srcdir", str(SRC),
                 "--project_root", str(PROJECT), "--key_dir", "/fixture/generated-keys",
                 "--url_base", "http://localhost/", "--html_user_url", "http://localhost/usnmocr/",
                 "--html_ops_url", "http://localhost/usnmocr_ops/", "--project_host", "localhost",
                 "--db_host", "tls-db.test", "--db_name", "full_fixture", "--db_user", "fixture",
                 "--db_passwd", "fixture-only", "--user_name", "boincadm", "usnmocr", "Local TLS fixture",
                 cwd=SRC, env={**os.environ, "USER": "root"})
    (ROOT / "make-project.log").write_text(result.stdout + result.stderr)
    assert (PROJECT / "html/inc/boinc_db.inc").is_file()
    assert (PROJECT / "bin/feeder").is_file()
    tables = int(fixture.sql(
        "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='full_fixture'"))
    assert tables == 47, "incomplete pinned BOINC schema"
    emit("actual-make-project", tables=tables)
    fixture.sql("GRANT SELECT,INSERT,UPDATE,DELETE ON full_fixture.* TO 'runtime'@'127.0.0.1'")
    # Render the production template using the real current runtime function.
    secrets = Path("/dev/shm/boinc")
    secrets.mkdir(parents=True)
    (secrets / "db-runtime").write_text("fixture-only")
    (secrets / "keys").mkdir()
    Path("/fixture-keys").chmod(0o700)
    for name in ("upload_private", "upload_public", "code_sign_public"):
        shutil.copyfile(ROOT / f"generated-keys/{name}", secrets / f"keys/{name}")
        shutil.copyfile(ROOT / f"generated-keys/{name}", Path("/fixture-keys") / name)
        (Path("/fixture-keys") / name).chmod(0o600)
    secure_keys()
    shutil.rmtree(ROOT / "generated-keys")
    config = PROJECT / "config.xml"
    config.unlink()
    run("bash", "-c", ". /usr/local/lib/usnm-boinc/lib.sh; render_config")
    # HTTP is private container loopback only; no public DNS/certificates.
    rendered = secrets / "config.xml"
    rendered.write_text(rendered.read_text().replace("https://localhost/", "http://localhost/"))
    shutil.copyfile(TEMPLATES / "project.xml", PROJECT / "project.xml")
    shutil.copyfile(TEMPLATES / "plan_class_spec.xml", PROJECT / "plan_class_spec.xml")
    # As a new project's entrypoint registers them: xadd, then the declared weight and retirement
    # of each app with no version, so no more than MAX_APPS are live (#1780).
    run("php", str(TEMPLATES / "register-apps.php"), cwd=PROJECT)
    run("chown", "-R", "boincadm:boincadm", str(PROJECT))
    for i in range(256):
        (PROJECT / f"html/cache/{i:02x}").mkdir(exist_ok=True)
    run("chmod", "-R", "g+w", str(PROJECT / "html/cache"))
    assert {"usnm_ocr", "usnm_assess"} <= set(fixture.sql(
        "SELECT name FROM full_fixture.app").splitlines())
    emit("actual-xadd", apps=int(fixture.sql("SELECT COUNT(*) FROM full_fixture.app")))


def start_apache(database_failure=False):
    config = ET.parse(PROJECT / "config.xml")
    logdir = Path(config.findtext("./config/log_dir"))
    for directory in {logdir, PROJECT / logdir.name}:
        directory.mkdir(exist_ok=True)
        shutil.chown(directory, user="boincadm", group="boincadm")
        directory.chmod(0o775)
    for folder in ("apache/run", "apache/lock", "apache/log", "apache/sessions", "php"):
        (ROOT / folder).mkdir(parents=True, exist_ok=True)
    (ROOT / "apache/lock").chmod(0o1777)
    (ROOT / "apache/sessions").chmod(0o1777)
    (ROOT / "php/99-fixture.ini").write_text(
        "opcache.lockfile_path=/fixture/apache/lock\nsession.save_path=/fixture/apache/sessions\n")
    conf = (TEMPLATES / "apache-project.conf.template").read_text()
    for key, value in {"PROJ": str(PROJECT), "PROJECT": "usnmocr", "MASTER_HOST": "localhost"}.items():
        conf = conf.replace(f"@{key}@", value)
    (ROOT / "apache.conf").write_text(
        "Include /etc/apache2/apache2.conf\n" + conf)
    env = {**os.environ, "APACHE_RUN_USER": "www-data", "APACHE_RUN_GROUP": "www-data",
           "APACHE_RUN_DIR": "/fixture/apache/run", "APACHE_LOCK_DIR": "/fixture/apache/lock",
           "APACHE_PID_FILE": "/fixture/apache/run/pid", "APACHE_LOG_DIR": "/fixture/apache/log",
           "PHP_INI_SCAN_DIR": "/etc/php/8.2/apache2/conf.d:/fixture/php"}
    apache = subprocess.Popen(["apache2", "-f", "/fixture/apache.conf", "-DFOREGROUND"], env=env,
                              stdout=subprocess.DEVNULL, stderr=open(ROOT / "apache.log", "a"))
    PROCESSES.append(apache)
    for _ in range(60):
        if apache.poll() is not None:
            logs = "\n".join(p.read_text(errors="replace")[-2000:]
                             for p in (ROOT / "apache.log", ROOT / "apache/log/error.log")
                             if p.exists())
            raise RuntimeError(f"Apache exited {apache.returncode}: " + logs)
        try:
            if database_failure:
                with socket.create_connection(("127.0.0.1", 80), timeout=2):
                    pass
                break
            with urllib.request.urlopen("http://127.0.0.1/get_project_config.php", timeout=2) as response:
                ET.fromstring(response.read())
            break
        except (OSError, ET.ParseError):
            time.sleep(0.5)
    else:
        logs = "\n".join(p.read_text(errors="replace")[-2000:]
                         for p in (ROOT / "apache.log", ROOT / "apache/log/error.log") if p.exists())
        raise RuntimeError("Apache project config readiness timed out: " + logs)


def secure_keys():
    keys = Path("/dev/shm/boinc/keys")
    keys.chmod(0o750)
    shutil.chown(keys, user="root", group="boincadm")
    for key in keys.iterdir():
        key.chmod(0o640)
        shutil.chown(key, user="root", group="boincadm")


def start_services():
    start_apache()
    # Start real daemon binaries individually so each PID/exit can be bounded.
    for name, args in DAEMONS:
        log = open(ROOT / f"{name}.log", "a")
        process = subprocess.Popen([str(PROJECT / "bin" / name), *args], cwd=PROJECT,
                                   stdout=log, stderr=log, user="boincadm", group="boincadm")
        PROCESSES.append(process)
    time.sleep(4)
    for process in PROCESSES:
        if process.poll() is not None:
            logs = "\n".join(p.name + ": " + p.read_text(errors="replace")[-1200:]
                             for p in ROOT.glob("*.log"))
            raise RuntimeError(f"actual service exited {process.returncode}: {logs}")
    emit("actual-daemons-running", names=["feeder", "transitioner", "script_validator",
                                         "batch_collect_assimilator"])


def feeder_allocation_guard():
    host = socket.gethostname().split(".")[0]
    directory = ROOT / f"pid_{host}"
    link = PROJECT / f"pid_{host}"
    pid_file = directory / "feeder.pid"
    feeder = next(process for process in PROCESSES if Path(process.args[0]).name == "feeder")
    if link.exists() or link.is_symlink() or pid_file.exists():
        raise RuntimeError("feeder guard fixture PID path is already in use")

    def wait_for(status, reason):
        deadline = time.monotonic() + 25
        while True:
            result = subprocess.run(
                ["python3", str(TEMPLATES / "feeder-slot-guard.py"), "--project", str(PROJECT)],
                capture_output=True, text=True, timeout=30, user="boincadm", group="boincadm")
            try:
                report = json.loads(result.stdout)
            except json.JSONDecodeError:
                report = {}
            if (report.get("status"), report.get("reason"), result.returncode) == (
                    status, reason, {"match": 0, "drift": 1, "unknown": 2}[status]):
                return report
            if time.monotonic() >= deadline:
                raise AssertionError(f"feeder guard did not report {status}/{reason}: {report}")
            time.sleep(0.5)

    def wait_for_reload():
        trigger = PROJECT / "reread_db"
        deadline = time.monotonic() + 25
        while trigger.exists() and time.monotonic() < deadline:
            time.sleep(0.5)
        assert not trigger.exists(), "feeder did not finish its app scan"

    config = Path("/dev/shm/boinc/config.xml")
    original_config = config.read_text()
    app_id = int(fixture.sql("SELECT id FROM full_fixture.app WHERE name='usnm_ocr'"))
    original_weight = fixture.sql(f"SELECT weight FROM full_fixture.app WHERE id={app_id}")
    link.symlink_to(directory)
    try:
        pid_file.write_text(str(feeder.pid) + "\n")
        try:
            wait_for("match", "allocation_matches_registry")
            assert "tls-db.test" in original_config
            config.write_text(original_config.replace("tls-db.test", "wrong-db.test"))
            try:
                wait_for("unknown", "database_unavailable")
            finally:
                config.write_text(original_config)
            wait_for("match", "allocation_matches_registry")
            fixture.sql(f"UPDATE full_fixture.app SET weight=weight+1 WHERE id={app_id}")
            report = wait_for("drift", "registry_changed")
            assert report["weight_changed_app_ids"] == [app_id]
            (PROJECT / "reread_db").touch()
            wait_for("drift", "reload_changed_app_order_or_weights")
        finally:
            config.write_text(original_config)
            fixture.sql(f"UPDATE full_fixture.app SET weight={float(original_weight)} WHERE id={app_id}")
            wait_for_reload()
            (PROJECT / "reread_db").touch()
            wait_for_reload()
        wait_for("drift", "reload_changed_app_order_or_weights")
        emit("actual-feeder-allocation-guard", match="verified", wrong_host="unknown",
             changed_weight="drift", reread="latched_after_reversion")
    finally:
        pid_file.unlink(missing_ok=True)
        link.unlink(missing_ok=True)


def qwen_tiebreak():
    """#1477: settle disputed Qwen units on the real database, under a competing
    row lock, then let the real transitioner finish them."""
    app = int(fixture.sql("SELECT id FROM full_fixture.app WHERE name='usnm_qwen'"))
    now = int(fixture.sql("SELECT UNIX_TIMESTAMP()"))
    units = {}
    for case, language, third in (("settle", "yid", 2), ("locked", "yid", 2), ("running", "yid", 4),
                                  ("other", "eng", 2)):
        name = f"usnm_qwen_tiebreak-{case}"
        wu = fixture.insert_row(fixture.sql, "full_fixture", "workunit", create_time=now - 60, appid=app,
                                name=name, batch=8, min_quorum=2, target_nresults=3, max_error_results=3,
                                max_total_results=4, max_success_results=4, delay_bound=86400,
                                transition_time=now + 86400, rsc_fpops_est=1e12, rsc_fpops_bound=1e13,
                                size_class=-1)
        # The first pair disagreed; the third replica is unsent, or running.
        for i, (state, outcome, validate) in enumerate(((5, 1, 4), (5, 1, 4), (third, 0, 0))):
            fixture.insert_row(fixture.sql, "full_fixture", "result", create_time=now - 60, workunitid=wu,
                               appid=app, batch=8, name=f"{name}_{i}", server_state=state, outcome=outcome,
                               validate_state=validate, report_deadline=now + 86400, elapsed_time=300.0,
                               random=i, size_class=-1)
        job = ROOT / f"qwen/campaign/units/tiebreak-{case}"
        job.mkdir(parents=True)
        (job / "qwen.json").write_text(json.dumps(
            {"id": f"tiebreak-{case}", "language": language, "prompt_version": 1}))
        units[case] = wu

    def state(wu):
        return (fixture.sql("SELECT CONCAT_WS(',',error_mask,max_total_results,canonical_resultid,assimilate_state,"
                            f"transition_time) FROM full_fixture.workunit WHERE id={wu}"),
                fixture.sql("SELECT GROUP_CONCAT(CONCAT_WS(',',server_state,outcome,validate_state) ORDER BY id "
                            f"SEPARATOR ';') FROM full_fixture.result WHERE workunitid={wu}"))

    def policy(*args):
        since, until = (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t)) for t in (now - 3600, now + 3600))
        return json.loads(run(
            "python3", "/checks/qwen-tiebreak-policy.py", *args, "--since", since, "--until", until,
            "--stop-tiebreakers", "yid:1", "--config", "/dev/shm/boinc/config.xml",
            "--qwen-root", str(ROOT / "qwen"), "--download", str(PROJECT / "download")).stdout)

    before = {case: state(wu) for case, wu in units.items()}
    report = policy("plan", "--list-units")
    assert report["settle"] == [units["settle"], units["locked"]], report
    assert report["groups"]["yid v1"]["waiting: replica running"] == 1, report
    assert "settle" not in report["groups"]["eng v1"], report
    journal = ROOT / "qwen-tiebreak-journal.jsonl"
    apply = ("settle", "--apply", "--max-units", "5", "--journal", str(journal))
    holder = subprocess.Popen(
        ["mariadb", "--no-defaults", "--protocol=tcp", "--host=tls-db.test", "--ssl", "--ssl-verify-server-cert",
         "--ssl-ca=/dbfixture/ca.pem", "-ufixture", "-pfixture-only", "-e",
         f"START TRANSACTION; SELECT id FROM full_fixture.workunit WHERE id={units['locked']} FOR UPDATE; "
         "SELECT SLEEP(120)"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    connection = ""
    try:
        deadline = time.monotonic() + 20
        while not (connection := fixture.sql(
                "SELECT id FROM information_schema.processlist WHERE info='SELECT SLEEP(120)'")):
            assert holder.poll() is None and time.monotonic() < deadline, "the competing lock was not taken"
            time.sleep(0.2)
        outcomes = policy(*apply)["outcomes"]
    finally:
        # Ending the holder's session rolls its transaction back and releases the lock.
        if connection:
            fixture.sql(f"KILL {int(connection)}")
        holder.kill()
        holder.wait(timeout=20)
    assert outcomes == {"settled": 1, "locked": 1}, outcomes
    for case in ("locked", "running", "other"):
        assert state(units[case]) == before[case], f"{case} changed: {state(units[case])}"
    assert policy(*apply)["outcomes"] == {"settled": 1}
    deadline = time.monotonic() + 60
    while any(state(units[case])[0].split(",")[-1] != "2147483647" for case in ("settle", "locked")):
        assert time.monotonic() < deadline, "the transitioner did not handle the settled units"
        time.sleep(1)
    for case in ("settle", "locked"):
        # Too many total results, cap lowered to the three rows, assimilation ready; the
        # inconclusive pair is NO_CHECK and the unsent replica OVER/DIDNT_NEED.
        assert state(units[case]) == ("8,3,0,1,2147483647", "5,1,3;5,1,3;5,5,0"), state(units[case])
    for case in ("running", "other"):
        assert state(units[case]) == before[case], f"{case} changed: {state(units[case])}"
    events = [json.loads(line)["event"] for line in journal.read_text().splitlines()]
    assert events == ["run", "begin", "settled", "skipped", "done", "run", "begin", "settled", "done"], events
    emit("qwen-tiebreak-settle", settled=2, skipped_under_lock=1, untouched=2,
         transitioner="no_check_and_assimilate_ready")


def web():
    for path in ("get_project_config.php", "server_status.php", "index.php"):
        with urllib.request.urlopen(f"http://127.0.0.1/{path}", timeout=10) as response:
            data = response.read()
            validate_page(path, response.status, data)
        emit("actual-web", endpoint=path, bytes=len(data))
    scheduler_rpc()


def validate_page(path, status, data):
    assert status == 200 and data, "missing successful web response"
    lowered = data.lower()
    assert not any(message in lowered for message in (
        b"database error", b"can't connect to database", b"cannot connect to database",
        b"unable to connect", b"fatal error", b"uncaught",
    )), "web endpoint returned an error page"
    if path == "get_project_config.php":
        assert ET.fromstring(data).tag == "project_config"


def as_web(test):
    return subprocess.run(["su", "-s", "/bin/sh", "www-data", "-c", test]).returncode == 0


def code_trees_locked():
    locked = ("", "html", "apps", "bin", "cgi-bin", "py", "html/inc", "html/ops", "html/project",
              "html/user", "html/inc/util.inc", "cgi-bin/file_upload_handler")
    for name in locked:
        assert not as_web(f"test -w {PROJECT / name}"), f"www-data can write {name or 'the project root'}"
    for name in ("upload", "html/cache"):
        assert as_web(f"test -w {PROJECT / name}"), f"www-data lost write access to {name}"
    # The scheduler reads this as www-data to send assigned jobs, so it must stay readable.
    assert as_web(f"test -r {PROJECT / 'keys/upload_private'}"), "the scheduler lost the upload key"
    request = urllib.request.Request(
        "http://127.0.0.1/usnmocr_cgi/file_upload_handler",
        data=b"<data_server_request>\n<core_client_major_version>8</core_client_major_version>\n"
             b"<file_upload>\n<file_info>\n<name>unsigned</name>\n<max_nbytes>1</max_nbytes>\n"
             b"</file_info>\n<nbytes>1</nbytes>\n<offset>0</offset>\n<data>\nx")
    with urllib.request.urlopen(request, timeout=20) as response:
        reply = response.read()
    assert b"missing signature" in reply, f"upload handler reply: {reply[:200]!r}"
    emit("code-trees-locked", locked=len(locked), unsigned_upload="rejected")


def site_email():
    """A private message and the daily summary, through BOINC's own PHP, PHP's mail() and the
    image's sendmail, to a local stand-in for the mail Worker (docs/boinc/server/email.md)."""
    received = []

    class Relay(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            ok = self.headers["Authorization"] == "Bearer fixture-token" and "refused" not in body["to"]
            received.append((ok, body))
            if body["to"].startswith("slow"):
                time.sleep(6)
            reply = json.dumps({"id": "<fixture-id>"} if ok else {"error": "recipient_not_allowed"}).encode()
            self.send_response(200 if ok else 403)
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    relay = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Relay)
    threading.Thread(target=relay.serve_forever, daemon=True).start()
    settings = Path("/dev/shm/boinc/mail-relay.json")
    settings.write_text(json.dumps({"url": f"http://127.0.0.1:{relay.server_port}/send",
                                    "token": "fixture-token"}))
    settings.chmod(0o640)
    shutil.chown(settings, user="root", group="boincadm")
    log = Path(ET.parse(PROJECT / "config.xml").findtext("./config/log_dir")) / "mail.log"
    log.unlink(missing_ok=True)
    now = int(fixture.sql("SELECT UNIX_TIMESTAMP()"))
    # pm_notification: 0 none, 1 immediate, 2 daily.
    users = {}
    for name, preference in (("sender", 0), ("silent", 0), ("immediate", 1), ("daily", 2), ("second", 2),
                             ("refused", 1)):
        users[name] = fixture.insert_row(
            fixture.sql, "full_fixture", "user", create_time=now, name=f"mail-{name}",
            email_addr=f"{name}-{now}@example.org", authenticator=f"mail-{name}-{now}")
        fixture.insert_row(fixture.sql, "full_fixture", "forum_preferences", userid=users[name],
                           pm_notification=preference)
    forum = fixture.insert_row(fixture.sql, "full_fixture", "forum", title="Mail forum", description="")
    try:
        def message(name):
            code = ('chdir($argv[1]); require_once("../inc/util.inc"); require_once("../inc/pm.inc"); '
                    'require_once("../inc/email.inc"); pm_send_msg(BoincUser::lookup_id((int)$argv[2]), '
                    'BoincUser::lookup_id((int)$argv[3]), "Grüße", "Zeile eins\\nZeile zwei", true);')
            run("php", "-r", code, "--", str(PROJECT / "html/user"), str(users["sender"]), str(users[name]),
                user="www-data", group="www-data", extra_groups=["boincadm"])

        # The daily account's two notices have the second account's between them.
        for name in ("silent", "immediate", "daily", "second", "refused"):
            message(name)
        fixture.insert_row(fixture.sql, "full_fixture", "notify", userid=users["daily"], create_time=now,
                           type=5, opaque=forum)  # NOTIFY_SUBSCRIBED_FORUM
        assert [(ok, body["to"]) for ok, body in received] == [
            (True, f"immediate-{now}@example.org"), (False, f"refused-{now}@example.org")], received
        assert received[0][1]["subject"].endswith("private message"), received[0]
        assert "Subject: Grüße" in received[0][1]["text"], received[0]
        assert "Zeile eins\nZeile zwei" in received[0][1]["text"], received[0]
        received.clear()
        # As bin/start runs the task: from bin/, as boincadm, appending to the log www-data made.
        command = next(t.findtext("cmd") for t in ET.parse(PROJECT / "config.xml").iter("task")
                       if "notify" in t.findtext("cmd"))
        output = run("sh", "-c", f"./{command}", cwd=PROJECT / "bin", user="boincadm", group="boincadm",
                     extra_groups=[]).stdout
        assert [(ok, body["to"]) for ok, body in received] == [
            (True, f"daily-{now}@example.org"), (True, f"second-{now}@example.org")], received
        assert "mail-sender" in received[0][1]["text"], received[0]
        assert "There are new threads in the forum 'Mail forum'" in received[0][1]["text"], received[0]
        assert "Ending at" in output and "@" not in output, output
        received.clear()
        # An address change whose new address is refused still sends the old one its undo link.
        code = ('chdir($argv[1]); require_once("../inc/util.inc"); require_once("../inc/email.inc"); '
                '$user = BoincUser::lookup_id((int)$argv[2]); $user->previous_email_addr = $user->email_addr; '
                '$user->email_addr = "refused-new@example.org"; $user->email_addr_change_time = time(); '
                'echo "result=", var_export(send_changed_email($user), true);')
        changed = run("php", "-r", code, "--", str(PROJECT / "html/user"), str(users["silent"]),
                      user="www-data", group="www-data", extra_groups=["boincadm"]).stdout
        sent = {body["to"]: (ok, body["text"]) for ok, body in received}
        assert set(sent) == {"refused-new@example.org", f"silent-{now}@example.org"}, received
        assert not sent["refused-new@example.org"][0] and sent[f"silent-{now}@example.org"][0], received
        assert "recover_email.php?id=" in sent[f"silent-{now}@example.org"][1], received
        assert "result=false" in changed, changed
        with urllib.request.urlopen("http://127.0.0.1/info.php", timeout=10) as response:
            policy = response.read().decode()
        assert "Cloudflare delivers our email" in policy, "the privacy policy does not mention email"
        assert "shared with organizations" not in policy and "visible only to" not in policy, policy
        lines = log.read_text()
        assert [line.split(" ", 1)[1] for line in lines.splitlines()] == [
            "sent <fixture-id>", "failed http_403 recipient_not_allowed", "sent <fixture-id>",
            "sent <fixture-id>", "sent <fixture-id>", "failed http_403 recipient_not_allowed"], lines
        # One page load stops sending after 20 seconds: 4 messages of 6 seconds, then none.
        received.clear()
        page = PROJECT / "html/user/mail_limit_fixture.php"
        page.write_text('<?php require_once("../inc/util.inc"); require_once("../inc/email.inc"); '
                        '$user = new stdClass; $user->email_addr = "slow@example.org"; '
                        'for ($i = 0; $i < 6; $i++) echo send_email($user, "s", "b") ? "sent " : "skipped ";')
        page.chmod(0o644)
        try:
            with urllib.request.urlopen(f"http://127.0.0.1/{page.name}", timeout=60) as response:
                shown = response.read().decode()
        finally:
            page.unlink()
        assert shown.split() == ["sent"] * 4 + ["skipped"] * 2 and len(received) == 4, (shown, len(received))
        emit("site-email", immediate="sent", daily="sent", refused="logged", silent="not sent")
    finally:
        relay.shutdown()
        relay.server_close()
        settings.unlink()
        ids = ",".join(map(str, users.values()))
        for table, column in (("forum_preferences", "userid"), ("notify", "userid"),
                              ("private_messages", "userid"), ("token", "userid"), ("user", "id")):
            fixture.sql(f"DELETE FROM full_fixture.{table} WHERE {column} IN ({ids})")
        fixture.sql(f"DELETE FROM full_fixture.forum WHERE id={forum}")


def stats_export():
    """Every account is in the public statistics export unless it opted out."""
    query, schema = fixture.sql, "full_fixture"
    kind = int(query(f"SELECT id FROM {schema}.consent_type WHERE shortname='STATSEXPORT'"))
    rows = lambda user: query(f"SELECT CONCAT_WS(',',consent_time,consent_flag,consent_not_required,source) "
                              f"FROM {schema}.consent WHERE userid={user} ORDER BY id").splitlines()

    def add(name, authenticator=None):
        return fixture.insert_row(query, schema, "user", create_time=1000, name=f"stats-{name}",
                                  email_addr=f"stats-{name}@example.test", total_credit=5, cross_project_id=name,
                                  authenticator=authenticator or f"stats-{name}")

    def seed():
        run("./run_in_ops", "./usnm_stats_consent.php", cwd=PROJECT / "bin", user="boincadm", group="boincadm")

    def fetch(path):
        with urllib.request.urlopen(f"http://127.0.0.1{path}", timeout=10) as response:
            assert response.headers["Cache-Control"] == "public, max-age=3600", dict(response.headers)
            return response.read()

    users = {"included": add("included"), "out": add("out"), "deleted": add("deleted", "deleted_1_x")}
    fixture.insert_row(query, schema, "consent", userid=users["out"], consent_type_id=kind,
                       consent_time=1000, consent_flag=0, source="Webform")
    try:
        seed()
        seed()
        assert query(f"SELECT enabled FROM {schema}.consent_type WHERE id={kind}") == "1"
        assert rows(users["included"]) == ["999,1,1,default"], rows(users["included"])
        assert rows(users["out"]) == ["1000,0,0,Webform"], rows(users["out"])
        assert rows(users["deleted"]) == [], rows(users["deleted"])
        # A default loses to an opt-out saved in the account's first second.
        users["tied"] = add("tied")
        seed()
        fixture.insert_row(query, schema, "consent", userid=users["tied"], consent_type_id=kind,
                           consent_time=1000, consent_flag=0, source="Webform")
        # An account newer than the last hourly run: its box is ticked the first time it is shown.
        users["new"] = add("new")
        ticked = {}
        for name in ("new", "out"):
            request = urllib.request.Request("http://127.0.0.1/prefs_edit.php?subset=project",
                                             headers={"Cookie": f"auth=stats-{name}"})
            with urllib.request.urlopen(request, timeout=10) as response:
                box = re.search(r"<input type=checkbox name=consent_STATSEXPORT ([a-z]*)>", response.read().decode())
            assert box, f"no statistics-export box for {name}"
            ticked[name] = box.group(1) == "checked"
        assert ticked == {"new": True, "out": False}, ticked
        assert rows(users["new"]) == ["999,1,1,default"], rows(users["new"])
        shows, hides = add("shows"), add("hides")
        users.update(shows=shows, hides=hides)
        query(f"UPDATE {schema}.user SET show_hosts=1 WHERE id IN ({shows},{users['out']})")
        seed()
        hosts = {name: fixture.insert_row(query, schema, "host", create_time=1000, userid=users[name],
                                          total_credit=5, domain_name=f"stats-{name}.example.test",
                                          host_cpid=f"stats-{name}")
                 for name in ("shows", "hides", "out", "tied")}
        run("./db_dump", "-d", "2", "--dump_spec", "../db_dump_spec.xml", cwd=PROJECT / "bin",
            user="boincadm", group="boincadm")
        for prefix in ("/stats", "/usnmocr/stats"):
            listing = fetch(f"{prefix}/")
            for name in ("tables.xml", "user.gz", "host.gz", "team.gz"):
                assert f'href="{name}"'.encode() in listing, f"{prefix}/ does not list {name}"
            ET.fromstring(fetch(f"{prefix}/tables.xml"))
        exported = gzip.decompress(fetch("/stats/user.gz")).decode()
        names = sorted(name for name in re.findall(r"<name>(.*?)</name>", exported) if name.startswith("stats-"))
        assert names == ["stats-hides", "stats-included", "stats-new", "stats-shows"], names
        assert "example.test" not in exported, "an email address is in the export"
        machines = gzip.decompress(fetch("/stats/host.gz")).decode()
        owners = {int(host.findtext("id")): host.findtext("userid") for host in ET.fromstring(machines).iter("host")}
        owners = {name: owners.get(host, "absent") for name, host in hosts.items()}
        assert owners == {"shows": str(shows), "hides": None, "out": "absent", "tied": "absent"}, owners
        assert "example.test" not in machines, "a computer name is in the export"
        with urllib.request.urlopen("http://127.0.0.1/info.php", timeout=10) as response:
            page = response.read()
        validate_page("info.php", response.status, page)
        assert b"Statistics sites" in page and b"Privacy policy" in page, "info.php lost a section"
    finally:
        ids = ",".join(map(str, users.values()))
        query(f"DELETE FROM {schema}.host WHERE userid IN ({ids}); "
              f"DELETE FROM {schema}.consent WHERE userid IN ({ids}); DELETE FROM {schema}.user WHERE id IN ({ids})")
    emit("actual-stats-export", included=4, opted_out=2, deleted=1)


def scheduler_rpc(case=None):
    request = urllib.request.Request("http://127.0.0.1/usnmocr_cgi/cgi",
                                    data=b"<scheduler_request><core_client_major_version>8</core_client_major_version>"
                                         b"<core_client_minor_version>2</core_client_minor_version>"
                                         b"<core_client_release>13</core_client_release>"
                                         b"<platform_name>x86_64-pc-linux-gnu</platform_name>"
                                         b"<host_info><p_ncpus>1</p_ncpus></host_info></scheduler_request>",
                                    headers={"Content-Type": "text/xml"})
    with urllib.request.urlopen(request, timeout=20) as response:
        tree = ET.fromstring(response.read())
        assert tree.tag == "scheduler_reply"
        assert not tree.findall(".//workunit") and not tree.findall(".//result")
        if case:
            messages = " ".join(tree.itertext()).lower()
            assert tree.find("project_is_down") is not None and "database" in messages, (
                "scheduler did not explicitly reject database access: " + messages[:300])
        else:
            assert tree.find("project_is_down") is None, (
                "scheduler is down, not a valid positive: " + " ".join(tree.itertext())[:500])
    emit(case or "actual-scheduler-rpc", consumer="scheduler", reply=tree.tag, dispatched_work=0,
         outcome="rejected" if case else "accepted")


def connections():
    rows = fixture.sql(
        "SELECT t.PROCESSLIST_ID,s.VARIABLE_VALUE "
        "FROM performance_schema.threads t JOIN performance_schema.status_by_thread s "
        "ON s.THREAD_ID=t.THREAD_ID WHERE t.PROCESSLIST_DB='full_fixture' "
        "AND s.VARIABLE_NAME='Ssl_cipher'").splitlines()
    assert len(rows) == 4, f"expected four live daemon TLS sessions, found {len(rows)}"
    observed = set()
    for row in rows:
        connection, cipher = row.split("\t")
        assert cipher.startswith(("TLS_", "ECDHE-", "DHE-")), "empty daemon TLS cipher"
        queries = fixture.sql(f"SELECT GROUP_CONCAT(argument SEPARATOR ';') "
                             f"FROM mysql.general_log WHERE thread_id={int(connection)} "
                             "AND command_type='Query'")
        role = daemon_role(queries)
        assert role not in observed, "duplicate daemon role"
        observed.add(role)
        emit("actual-daemon-session", consumer=role, connection=int(connection), cipher=cipher)
    assert observed == {"feeder", "transitioner", "script_validator", "batch_collect_assimilator"}
    count = int(fixture.sql(
        "SELECT COUNT(*) FROM mysql.general_log WHERE command_type='Connect' "
        "AND argument LIKE '%using SSL/TLS%'"))
    assert count >= 8, "missing independently observed TLS web/daemon connections"
    emit("tls-required-connections", count=count)


def daemon_role(queries):
    compact = re.sub(r"\s+", "", queries.lower())
    for name, marker in (
        ("feeder", "fromplatformwheredeprecated=0"),
        ("transitioner", "wu.transition_time<"),
        ("script_validator", "wu.need_validate>0"),
        ("batch_collect_assimilator", "assimilate_state=1"),
    ):
        if marker in compact:
            return name
    raise RuntimeError("live TLS connection lacks an actual daemon-specific query")


def daemon_tls_rejection(result):
    return bool(result.returncode and re.search(
        r"(?m)^mysql_real_connect\(\): 2026: TLS/SSL error: [^\n]+$",
        result.stderr + result.stdout))


def copied_consumers(case, succeeds, host="tls-db.test"):
    for name, command in (
        ("python", ["python3", "/checks/consumer.py"]),
        ("php-legacy", ["php", "/checks/consumer.php", "--api", "legacy"]),
        ("php-DbConn", ["php", "/checks/consumer.php", "--api", "class"]),
    ):
        result = subprocess.run(
            [*command, "--host", host, "--database", "full_fixture", "--project-dir", str(PROJECT),
             "--user", "runtime"],
            capture_output=True, text=True, timeout=20)
        if succeeds:
            cipher = result.stdout.strip()
            assert not result.returncode and cipher.startswith(("TLS_", "ECDHE-", "DHE-"))
            emit(case, consumer="copied-" + name, cipher=cipher, outcome="encrypted")
        else:
            assert fixture.tls_rejection(case, name, result), f"{case}/{name}: not a TLS rejection"
            emit(case, consumer="copied-" + name, outcome="rejected")


def negatives():
    copied_consumers("valid-copied-consumers", True)
    plaintext = subprocess.run(
        ["mariadb", "--no-defaults", "--protocol=tcp", "--host=tls-db.test", "--skip-ssl",
         "-uruntime", "-pfixture-only", "-e", "SELECT 1"],
        capture_output=True, text=True, timeout=10)
    assert fixture.sql("SELECT @@require_secure_transport") == "1"
    assert plaintext.returncode and plaintext.stderr.startswith("ERROR 1045 (28000):")
    emit("plaintext-client", outcome="rejected")
    config = Path("/dev/shm/boinc/config.xml")
    original = config.read_text()
    for case in ("wrong-host", "wrong-ca"):
        # Keep the previously authenticated feeder alive: otherwise stock CGI
        # short-circuits before attempting its own new database connection.
        start_services()
        stop_apache = PROCESSES.pop(0)
        stop_apache.terminate()
        stop_apache.wait(timeout=15)
        host = "wrong-db.test" if case == "wrong-host" else "tls-db.test"
        if case == "wrong-host":
            config.write_text(original.replace("tls-db.test", host))
        else:
            shutil.copyfile("/dbfixture/wrong-ca.pem", fixture.CA)
        try:
            copied_consumers(case, False, host)
            start_apache(database_failure=True)
            scheduler_rpc(case)
            for name, args in DAEMONS:
                result = subprocess.run([str(PROJECT / "bin" / name), *args], cwd=PROJECT,
                                        capture_output=True, text=True, timeout=20,
                                        user="boincadm", group="boincadm")
                assert daemon_tls_rejection(result), (
                    f"{case}/{name}: not a confirmed TLS rejection: {result.stderr[-300:]}")
                emit(case, consumer=name, outcome="rejected")
            stop_services()
        finally:
            stop_services()
            config.write_text(original)
            shutil.copyfile("/dbfixture/ca.pem", fixture.CA)
        copied_consumers(case + "-recovery", True)
    start_services()
    web()
    connections()
    stop_services()


def stop_services():
    for process in reversed(PROCESSES):
        if process.poll() is None:
            process.terminate()
    for process in PROCESSES:
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)
    PROCESSES.clear()


def rehearse_code_migration():
    global PROJECT
    original = PROJECT
    copied = ROOT / "migration-copy"
    shutil.copytree(original, copied, symlinks=True)
    run("chown", "-R", "--no-dereference", "boincadm:boincadm", str(copied))
    for name in ("stop", "status"):
        link = copied / "bin" / name
        if link.is_symlink():
            link.unlink()
            link.symlink_to(copied / "bin/start")
    try:
        PROJECT = copied
        # Simulate stale copied libraries without replacing their connection implementation.
        stale = copied / "py/Boinc/db_base.py"
        stale.write_bytes(stale.read_bytes() + b"\n# copied-project stale version fixture\n")
        binary = copied / "bin/transitioner"
        binary.write_bytes(binary.read_bytes() + b"\nstale copied binary fixture\n")
        before = {str(p.relative_to(copied)): hashlib.sha256(p.read_bytes()).hexdigest()
                  for tree in ("bin", "cgi-bin", "py", "html/inc")
                  for p in (copied / tree).rglob("*") if p.is_file() and not p.is_symlink() and p.suffix != ".pyc" and "__pycache__" not in p.parts}
        state = {name: hashlib.sha256((copied / name).read_bytes()).hexdigest()
                 for name in ("config.xml", "project.xml", "plan_class_spec.xml")}
        backup = ROOT / "migration-code-backup"
        helper = str(TEMPLATES / "refresh-project-code.py")
        run("python3", helper, "apply", "--project", str(copied), "--backup", str(backup), "--ack-server-stopped")
        copied_consumers("migration-copied-consumers", True)
        start_services()
        web()
        connections()
        stop_services()
        manifest = json.loads((backup / "manifest.json").read_text())
        assert all(hashlib.sha256((copied / row["path"]).read_bytes()).hexdigest() == row["after"]
                   for row in manifest["files"] if "after" in row)
        run("python3", helper, "rollback", "--project", str(copied), "--backup", str(backup), "--ack-server-stopped")
        assert all(hashlib.sha256((copied / rel).read_bytes()).hexdigest() == value for rel, value in before.items())
        assert all(hashlib.sha256((copied / name).read_bytes()).hexdigest() == value for name, value in state.items())
        copied_consumers("rollback-copied-consumers", True)
        start_services()
        web()
        connections()
        stop_services()
        emit("copied-project-code-migration-rollback", inventoried=len(manifest["files"]), unchanged_state=len(state))
    finally:
        stop_services()
        PROJECT = original


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--phase", required=True, choices=("init", "restart"))
    parser.add_argument("--check-feeder-guard", action="store_true")
    args = parser.parse_args()
    os.environ.update(KEY_VAULT_NAME="unused-local", DB_HOST="tls-db.test", DB_NAME="full_fixture",
                      DB_RUNTIME_USER="runtime", MASTER_HOST="localhost", PROJECT_DIR="/fixture/share",
                      PROJECT="usnmocr")
    setup()
    if args.check_feeder_guard:
        pid_dir = ROOT / f"pid_{socket.gethostname().split('.')[0]}"
        pid_dir.mkdir(exist_ok=True)
        shutil.chown(pid_dir, user="boincadm", group="boincadm")
        os.environ["USNM_PID_ROOT"] = str(ROOT)
    emit("runtime", server_image=os.environ["ACCEPTANCE_SERVER_IMAGE"],
         require_secure_transport=fixture.sql("SELECT @@require_secure_transport"),
         database_version=fixture.sql("SELECT VERSION()"))
    try:
        if args.phase == "init":
            init_project()
            rehearse_code_migration()
            hashes = {str(p.relative_to(PROJECT)): hashlib.sha256(p.read_bytes()).hexdigest()
                      for p in (PROJECT / "html/inc/db.inc", PROJECT / "html/inc/db_conn.inc",
                                PROJECT / "py/Boinc/db_base.py", PROJECT / "bin/feeder")}
            (ROOT / "copied-hashes.json").write_text(json.dumps(hashes))
        else:
            # Runtime secrets are ephemeral, unlike the project share.
            Path("/dev/shm/boinc/keys").mkdir(parents=True)
            for name in ("upload_private", "upload_public", "code_sign_public"):
                shutil.copyfile(Path("/fixture-keys") / name, Path("/dev/shm/boinc/keys") / name)
            secure_keys()
            run("bash", "-c", "mkdir -p /dev/shm/boinc/keys; printf fixture-only > /dev/shm/boinc/db-runtime; "
                ". /usr/local/lib/usnm-boinc/lib.sh; render_config")
        (PROJECT / ".usnm-initialised").touch()
        run("bash", "-c", "set -- --ensure-project; . /usr/local/lib/usnm-boinc/entrypoint.sh; project_tree")
        start_services()
        if args.check_feeder_guard:
            feeder_allocation_guard()
        web()
        code_trees_locked()
        site_email()
        connections()
        if args.phase == "init":
            qwen_tiebreak()
            stats_export()
        stop_services()
        negatives()
        hashes = json.loads((ROOT / "copied-hashes.json").read_text())
        assert all(hashlib.sha256((PROJECT / p).read_bytes()).hexdigest() == digest
                   for p, digest in hashes.items())
        emit("persisted-project-" + args.phase, unchanged_copied_files=len(hashes))
        emit("result", outcome="PASS", scope="local image full project, not Azure or upgrade rollback")
    finally:
        stop_services()


if __name__ == "__main__":
    main()
