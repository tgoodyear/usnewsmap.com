#!/usr/bin/env python3
"""The server image's /usr/sbin/sendmail (docs/boinc/server/email.md).

BOINC's send_email() calls PHP's mail(), which runs "sendmail -t -i" with the message on stdin.
This posts the message to the boinc-mail Worker (edge/boinc-mail) and appends one line to
mail.log in the project's log directory. The line never holds an address, subject or text.

Exit 0 is sent, 1 is not sent. Never 75 (EX_TEMPFAIL): PHP's mail() reports that as success.
There is no queue and no retry: BOINC sends during the page request.
"""
import argparse
import email.header
import email.utils
import grp
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

RELAY = "/dev/shm/boinc/mail-relay.json"
CONFIG = "/dev/shm/boinc/config.xml"
MAX_BYTES = 200 * 1024
MAX_SUBJECT = 300
TIMEOUT = 8  # seconds; the sender's page waits this long at most for each network step


class NotSent(Exception):
    """The message was not sent; the text is a reason safe to log."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None  # the token goes to the configured address only


def decode(value):
    try:
        return str(email.header.make_header(email.header.decode_header(value)))
    except (LookupError, UnicodeError, ValueError, email.errors.HeaderParseError):
        return value


def parse(raw):
    """The Worker's JSON fields from the message PHP wrote."""
    text = raw.decode("utf-8", "replace").replace("\r\n", "\n")
    head, _, body = text.partition("\n\n")
    headers = {}
    for line in re.sub(r"\n[ \t]+", " ", head).split("\n"):
        name, colon, value = line.partition(":")
        if colon:
            headers.setdefault(name.strip().lower(), []).append(value.strip())
    recipients = [a for _, a in email.utils.getaddresses(headers.get("to", [])) if a]
    if len(recipients) != 1 or "cc" in headers or "bcc" in headers:
        raise NotSent("not_one_recipient")
    subject = re.sub(r"[\x00-\x1f\x7f\s]+", " ", decode(" ".join(headers.get("subject", [])))).strip()
    if not body.strip():
        raise NotSent("empty_body")
    # BOINC sends plain UTF-8 text, or an HTML page with a Content-type header.
    # With EMAIL_FROM defined it runs that header into the From line. No other header counts:
    # the subject can hold a member's words.
    html = (any(re.match(r"text/html\b", v, re.I) for v in headers.get("content-type", []))
            or any(re.search(r"content-type:\s*text/html\b", v, re.I) for v in headers.get("from", [])))
    return {"to": recipients[0], "subject": subject[:MAX_SUBJECT] or "(no subject)",
            "html" if html else "text": body}


def relay(path):
    try:
        with open(path, encoding="utf-8") as f:
            settings = json.load(f)
        url, token = settings["url"], settings["token"]
        if not isinstance(url, str) or not isinstance(token, str):
            raise ValueError
        parts = urllib.parse.urlsplit(url)
    except FileNotFoundError:
        raise NotSent("not_configured") from None
    except (OSError, ValueError, KeyError, TypeError):
        raise NotSent("bad_relay_settings") from None
    if not parts.hostname or not (
            parts.scheme == "https" or (parts.scheme == "http" and parts.hostname == "127.0.0.1")):
        raise NotSent("bad_relay_settings")
    return url, token


def reply_field(data, name):
    try:
        value = json.loads(data).get(name)
    except (ValueError, AttributeError):
        return ""
    # Only a code or a message id is logged: nothing with spaces or line breaks.
    return value if isinstance(value, str) and re.fullmatch(r"[\w.<>@+=/-]{1,200}", value, re.A) else ""


def send(message, settings):
    url, token = settings
    # Unescaped, so accented text keeps its size.
    data = json.dumps(message, ensure_ascii=False).encode("utf-8", "replace")
    request = urllib.request.Request(url, data=data, method="POST", headers={
        "Authorization": f"Bearer {token}", "Content-Type": "application/json",
        "User-Agent": "usnm-boinc-mail/1"})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=TIMEOUT) as response:
            return reply_field(response.read(4096), "id") or "-"
    except urllib.error.HTTPError as error:
        # An error reply holds only a code from the Worker's own list, or Cloudflare's E_ code.
        try:
            code = reply_field(error.read(4096), "error")
        except (OSError, http.client.HTTPException):
            code = ""
        raise NotSent(f"http_{error.code}" + (f" {code}" if code and "@" not in code else "")) from None
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise NotSent(f"no_answer {type(getattr(error, 'reason', error)).__name__}") from None


def log(line, path):
    line = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {line}\n"
    try:
        path = path or os.path.join(ET.parse(CONFIG).findtext("./config/log_dir"), "mail.log")
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o664)
        try:
            # Web pages run as www-data and the daily task as boincadm: both append.
            if os.fstat(fd).st_uid == os.geteuid():
                os.fchown(fd, -1, grp.getgrnam("boincadm").gr_gid)
                os.fchmod(fd, 0o664)
        except (OSError, KeyError):
            pass
        with os.fdopen(fd, "w") as f:
            f.write(line)
    except (OSError, TypeError, ET.ParseError):
        sys.stderr.write("usnm-boinc mail: " + line)  # Apache's error log, or the task's output


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    # PHP passes these two. A recipient is only ever read from the message.
    parser.add_argument("-t", action="store_true", required=True)
    parser.add_argument("-i", action="store_true")
    parser.add_argument("--relay-file", default=RELAY)
    parser.add_argument("--log-file")
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise NotSent("too_large")
        sent = send(parse(raw), relay(args.relay_file))
    except NotSent as reason:
        log(f"failed {reason}", args.log_file)
        return 1
    log(f"sent {sent}", args.log_file)
    return 0


if __name__ == "__main__":
    sys.exit(main())
