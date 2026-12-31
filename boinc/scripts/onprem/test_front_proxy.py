"""Runs the BOINC front door's real Caddyfile in front of a small stand-in for Apache."""

import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET


CADDYFILE = Path(__file__).parent / "front/Caddyfile"
CADDY = os.environ.get("CADDY") or shutil.which("caddy")
SCHEDULER = "/usnmocr_cgi/cgi"
UPLOAD = "/usnmocr_cgi/file_upload_handler"


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Backend:
    """What Apache would answer: an echo of the request, and a count of the requests."""

    def __init__(self, port):
        seen = self.seen = []

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append((self.command, self.path, body, dict(self.headers)))
                status = 500 if self.path == "/broken" else 404 if self.path == "/none" else 200
                reply = b"backend:" + hashlib.sha256(body).hexdigest().encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            do_GET = do_POST = answer

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


@unittest.skipUnless(CADDY, "needs caddy (Debian's package), or CADDY=path")
class FrontProxyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        work = Path(tmp.name)
        downloads = cls.downloads = work / "download"
        (downloads / "3a").mkdir(parents=True)
        cls.data = os.urandom(48 * 1024 * 1024)
        (downloads / "3a" / "job_pages").write_bytes(cls.data)
        cls.port, cls.backend_port = free_port(), free_port()
        env = dict(os.environ, HOME=str(work), XDG_DATA_HOME=str(work), XDG_CONFIG_HOME=str(work),
                   FRONT_PORT=str(cls.port), FRONT_BACKEND=f"127.0.0.1:{cls.backend_port}",
                   FRONT_DOWNLOAD_DIR=str(downloads))
        with open(work / "caddy.log", "wb") as log:
            proc = subprocess.Popen([CADDY, "run", "--adapter", "caddyfile", "--config", str(CADDYFILE)],
                                    env=env, stdout=log, stderr=log)
        cls.addClassCleanup(proc.wait)
        cls.addClassCleanup(proc.terminate)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", cls.port), 1).close()
                return
            except OSError:
                time.sleep(0.1)
        raise RuntimeError((work / "caddy.log").read_text())

    def backend(self):
        backend = Backend(self.backend_port)
        self.addCleanup(backend.stop)
        return backend

    def ask(self, method, path, body=None, headers=None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=30)
        try:
            conn.request(method, path, body, {"Host": "boinc.example", **(headers or {})})
            reply = conn.getresponse()
            return reply.status, reply.headers, reply.read()
        finally:
            conn.close()

    def test_a_download_needs_no_backend(self):
        status, headers, body = self.ask("GET", "/usnmocr_download/3a/job_pages")
        self.assertEqual((status, body == self.data), (200, True))
        self.assertEqual(headers["X-Robots-Tag"], "noindex")
        status, headers, body = self.ask("GET", "/usnmocr_download/3a/job_pages",
                                         headers={"Range": "bytes=1000-"})
        self.assertEqual((status, body == self.data[1000:]), (206, True))

    def test_a_bundle_without_a_file_goes_to_the_backend(self):
        name = "/usnmocr_download/3a/" + "a" * 64 + "_pages"
        self.assertEqual(self.ask("GET", name)[0], 503)
        backend = self.backend()
        self.assertEqual(self.ask("GET", name, headers={"Range": "bytes=5-"})[0], 200)
        method, path, _, headers = backend.seen[-1]
        self.assertEqual((method, path, headers["Range"]), ("GET", name, "bytes=5-"))
        self.assertEqual(self.ask("POST", name, b"x")[0], 405)
        self.assertEqual(self.ask("GET", name + ".md5")[0], 404)
        self.assertEqual(len(backend.seen), 1)

    def test_an_empty_stand_in_goes_to_the_backend(self):
        name = "3a/" + "b" * 64 + "_pages"
        for ending in ("", ".joined"):
            path = self.downloads / (name + ending)
            path.write_bytes(b"")
            self.addCleanup(path.unlink)
        self.assertEqual(self.ask("GET", "/usnmocr_download/" + name)[0], 503)
        backend = self.backend()
        self.assertEqual(self.ask("GET", "/usnmocr_download/" + name)[2][:8], b"backend:")
        self.assertEqual(len(backend.seen), 1)

    def test_a_bundle_with_its_file_needs_no_backend(self):
        path = self.downloads / "3a" / ("c" * 64 + "_pages")
        path.write_bytes(b"scans")
        self.addCleanup(path.unlink)
        status, _, body = self.ask("GET", "/usnmocr_download/3a/" + path.name)
        self.assertEqual((status, body), (200, b"scans"))

    def test_a_download_goes_on_while_the_backend_stops(self):
        backend = Backend(self.backend_port)
        conn = HTTPConnection("127.0.0.1", self.port, timeout=30)
        self.addCleanup(conn.close)
        conn.request("GET", "/usnmocr_download/3a/job_pages")
        reply = conn.getresponse()
        first = reply.read(1024 * 1024)
        backend.stop()
        self.assertTrue(first + reply.read() == self.data)

    def test_no_listing_no_writes_and_nothing_outside(self):
        self.assertEqual(self.ask("GET", "/usnmocr_download/3a/")[0], 404)
        self.assertEqual(self.ask("GET", "/usnmocr_download/3a/missing")[0], 404)
        self.assertEqual(self.ask("POST", "/usnmocr_download/3a/job_pages", b"x")[0], 405)
        self.assertNotEqual(self.ask("GET", "/usnmocr_download/../caddy.log")[0], 200)
        self.assertNotEqual(self.ask("GET", "/usnmocr_download/%2e%2e/caddy.log")[0], 200)

    def test_everything_else_reaches_the_backend_as_sent(self):
        backend = self.backend()
        body = os.urandom(3 * 1024 * 1024)
        status, _, reply = self.ask("POST", UPLOAD, body, {"X-Forwarded-For": "192.0.2.7"})
        self.assertEqual((status, reply), (200, b"backend:" + hashlib.sha256(body).hexdigest().encode()))
        method, path, sent, headers = backend.seen[-1]
        self.assertEqual((method, path, sent == body), ("POST", UPLOAD, True))
        self.assertEqual(headers["Host"], "boinc.example")
        # BOINC records it word for word as the client's address.
        self.assertEqual(headers["X-Forwarded-For"], "192.0.2.7")
        self.ask("GET", "/")
        self.assertEqual(backend.seen[-1][3]["X-Forwarded-For"], "127.0.0.1")
        self.assertIsNone(self.ask("GET", "/")[1]["X-Robots-Tag"])
        self.assertEqual(self.ask("GET", "/home.php")[1]["X-Robots-Tag"], "noindex")

    def test_the_backends_own_errors_are_left_alone(self):
        self.backend()
        for path, status in (("/broken", 500), ("/none", 404)):
            got, _, body = self.ask("GET", path)
            self.assertEqual((got, body[:8]), (status, b"backend:"))

    def test_a_request_is_sent_once_and_never_without_its_body(self):
        # The backend comes up while a held request would still be tried again.
        replies = []
        asked = threading.Thread(
            target=lambda: replies.append(self.ask("POST", SCHEDULER, b"<scheduler_request/>")))
        asked.start()
        time.sleep(0.1)
        backend = self.backend()
        asked.join()
        time.sleep(0.5)
        self.assertIn(b"<project_is_down/>", replies[0][2])
        self.assertEqual(backend.seen, [])
        self.assertEqual(self.ask("POST", SCHEDULER, b"<scheduler_request/>")[0], 200)
        self.assertEqual([seen[2] for seen in backend.seen], [b"<scheduler_request/>"])

    def test_with_no_backend_the_scheduler_says_the_project_is_down(self):
        status, headers, body = self.ask("POST", SCHEDULER, b"<scheduler_request/>")
        self.assertEqual((status, headers["Content-Type"]), (200, "text/plain"))
        reply = ET.fromstring(body)
        self.assertEqual((reply.tag, reply.findtext("request_delay")), ("scheduler_reply", "120"))
        self.assertIsNotNone(reply.find("project_is_down"))

    def test_with_no_backend_an_upload_gets_an_error_to_try_again_after(self):
        status, headers, _ = self.ask("POST", UPLOAD, b"x")
        self.assertEqual((status, headers["Retry-After"]), (503, "120"))


if __name__ == "__main__":
    unittest.main()
