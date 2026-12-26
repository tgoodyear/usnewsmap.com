"""The server image's sendmail: what it posts, what it logs, and its exit status."""
import http.server
import json
import socket
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

SCRIPT = Path(__file__).with_name("sendmail.py")
PLAIN = "To: reader@example.org\r\nSubject: [Site] - private message\r\n\r\nHello\nGrüße\n"


class Sendmail(unittest.TestCase):
    def setUp(self):
        self.received, self.sizes, self.answer = [], [], (200, {"id": "<abc@example.net>"}, {})
        test = self

        class Relay(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                test.sizes.append(len(body))
                test.received.append((self.path, self.headers["Authorization"], json.loads(body)))
                status, reply, headers = test.answer
                reply = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Relay)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.relay = Path(directory.name) / "relay.json"
        self.log = Path(directory.name) / "mail.log"
        self.configure(f"http://127.0.0.1:{self.server.server_port}/send")

    def configure(self, url):
        self.relay.write_text(json.dumps({"url": url, "token": "secret-token"}))

    def run_it(self, message):
        """The exit status and the log line without its time."""
        self.log.unlink(missing_ok=True)
        data = message if isinstance(message, bytes) else message.encode()
        result = subprocess.run([sys.executable, SCRIPT, "-t", "-i", "--relay-file", self.relay,
                                 "--log-file", self.log], input=data, capture_output=True, timeout=30)
        self.assertEqual((result.stdout, result.stderr), (b"", b""))
        line, = self.log.read_text().splitlines()
        for private in ("reader@", "secret-token", "Hello"):
            self.assertNotIn(private, line)
        return result.returncode, line.split(" ", 1)[1]

    def test_posts_a_plain_message(self):
        self.assertEqual(self.run_it(PLAIN), (0, "sent <abc@example.net>"))
        self.assertEqual(self.received, [("/send", "Bearer secret-token", {
            "to": "reader@example.org", "subject": "[Site] - private message", "text": "Hello\nGrüße\n"})])

    def test_posts_html_and_decodes_the_subject(self):
        # The second From line is what BOINC writes for HTML mail when EMAIL_FROM is defined.
        for header in ("Content-type: text/html; charset=UTF-8",
                       "From: Site <a@example.org>Content-type: text/html; charset=UTF-8"):
            self.received.clear()
            self.assertEqual(self.run_it("To: reader@example.org\nSubject: =?utf-8?q?Gr=C3=BC=C3=9Fe?=\n =?utf-8?q?_2?=\n"
                                         f"{header}\n\n<p>Hello</p>\n")[0], 0)
            self.assertEqual(self.received[0][2], {"to": "reader@example.org", "subject": "Grüße 2",
                                                   "html": "<p>Hello</p>\n"})

    def test_failures_exit_1_and_are_logged(self):
        # Never 75: PHP's mail() reports that as sent.
        for answer, reason in (
                ((403, {"error": "recipient_not_allowed"}, {}), "failed http_403 recipient_not_allowed"),
                ((502, {"error": "E_DAILY_LIMIT_EXCEEDED"}, {}), "failed http_502 E_DAILY_LIMIT_EXCEEDED"),
                ((502, {"error": "reader@example.org"}, {}), "failed http_502"),
                ((500, b"<html>reader@example.org Hello", {}), "failed http_500"),
                ((302, b"", {"Location": "/elsewhere"}), "failed http_302")):
            with self.subTest(reason=reason):
                self.answer = answer
                self.received.clear()
                self.assertEqual(self.run_it(PLAIN), (1, reason))
                self.assertEqual(len(self.received), 1)

    def test_no_answer(self):
        self.configure("http://127.0.0.1:1/send")
        self.assertEqual(self.run_it(PLAIN), (1, "failed no_answer ConnectionRefusedError"))

    def test_a_subject_naming_html_stays_text(self):
        self.assertEqual(self.run_it(PLAIN.replace("private message", "Content-type: text/html"))[0], 0)
        self.assertEqual(self.received[0][2]["text"], "Hello\nGrüße\n")

    def test_accented_text_is_not_escaped(self):
        # Escaped as \u00fc this would be three times the size, over the Worker's 256 KiB.
        self.assertEqual(self.run_it(PLAIN + "ü" * 90 * 1024)[0], 0)
        self.assertLess(self.sizes[0], 200 * 1024)

    def test_broken_replies_are_logged(self):
        for reply, reason in ((b"nonsense\r\n\r\n", "failed no_answer BadStatusLine"),
                              (b"HTTP/1.1 502 x\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n", "failed http_502")):
            with self.subTest(reason=reason), socket.create_server(("127.0.0.1", 0)) as server:
                def serve():
                    connection, _ = server.accept()
                    with connection:
                        data = b""
                        while not data.endswith(b"}"):
                            data += connection.recv(65536)
                        connection.sendall(reply)
                thread = threading.Thread(target=serve, daemon=True)
                thread.start()
                self.configure(f"http://127.0.0.1:{server.getsockname()[1]}/send")
                self.assertEqual(self.run_it(PLAIN), (1, reason))
                thread.join(5)

    def test_settings(self):
        self.configure(5)
        self.assertEqual(self.run_it(PLAIN), (1, "failed bad_relay_settings"))
        self.configure("http://example.org/send")
        self.assertEqual(self.run_it(PLAIN), (1, "failed bad_relay_settings"))
        self.relay.write_text("{}")
        self.assertEqual(self.run_it(PLAIN), (1, "failed bad_relay_settings"))
        self.relay.unlink()
        self.assertEqual(self.run_it(PLAIN), (1, "failed not_configured"))

    def test_refuses_other_shapes_without_sending(self):
        for message, reason in (
                (PLAIN.replace("reader@example.org", "reader@example.org, b@example.org"), "failed not_one_recipient"),
                (PLAIN.replace("Subject", "Bcc: b@example.org\r\nSubject"), "failed not_one_recipient"),
                ("Subject: x\n\nHello\n", "failed not_one_recipient"),
                ("To: reader@example.org\nSubject: x\n\n", "failed empty_body"),
                (PLAIN + "x" * 200 * 1024, "failed too_large")):
            with self.subTest(reason=reason):
                self.assertEqual(self.run_it(message), (1, reason))
        self.assertEqual(self.received, [])


if __name__ == "__main__":
    unittest.main()
