"""scripts/ci/fetch-tesseract-models.sh against a local server."""
import hashlib
import http.server
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/ci/fetch-tesseract-models.sh"
LOCK = ROOT / "ocr/engines/tesseract/models.lock"
WORKFLOW = ROOT / ".github/workflows/boinc-ocr-native.yml"
BODY = b"pinned model fixture\n"
SUM = hashlib.sha256(BODY).hexdigest()
NAME = "tessdata/x.traineddata"


class FetchTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.dir = Path(scratch.name)
        self.hits = hits = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                hits.append(self.path)
                status, body = {"/good": (200, BODY), "/wrong": (200, b"other\n")}.get(self.path, (500, b""))
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.base = f"http://127.0.0.1:{server.server_port}"

    def fetch(self, first, second=None):
        lock = self.dir / "models.lock"
        lock.write_text(f"# comment\n\n{NAME} {self.base}{first} {SUM}\n")
        # Fewer and shorter retries than the script's, to keep the test quick.
        script = self.dir / "fetch.sh"
        text = SCRIPT.read_text()
        self.assertIn("--retry-delay 5 ", text)
        script.write_text(text.replace("--retry 4 ", "--retry 1 ").replace("--retry-delay 5 ", "--retry-delay 1 "))
        return subprocess.run(
            ["bash", str(script), "--out", str(self.dir / "out")], text=True, capture_output=True, timeout=60,
            env={**os.environ, "MODELS_LOCK": str(lock), "ROUND_WAIT": "0", "NO_PROXY": "127.0.0.1",
                 "SECOND_URLS": f"{NAME} {self.base}{second}" if second else "none none"},
        )

    def test_the_locked_address_is_used_when_it_works(self):
        run = self.fetch("/good", "/wrong")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual((self.dir / "out" / NAME).read_bytes(), BODY)
        self.assertEqual(self.hits, ["/good"])

    def test_a_host_that_is_down_falls_back_to_the_second_address(self):
        run = self.fetch("/down", "/good")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual((self.dir / "out" / NAME).read_bytes(), BODY)
        self.assertEqual(self.hits, ["/down", "/down", "/good"])

    def test_a_wrong_file_from_either_address_is_never_kept(self):
        run = self.fetch("/wrong", "/wrong")
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("the lock has", run.stderr)
        self.assertFalse((self.dir / "out" / NAME).exists())

    def test_no_address_working_fails_after_three_rounds(self):
        run = self.fetch("/down")
        self.assertNotEqual(run.returncode, 0)
        self.assertEqual(len(self.hits), 6)
        self.assertIn("in 3 rounds", run.stderr)

    def test_a_lock_without_models_fails(self):
        lock = self.dir / "empty.lock"
        lock.write_text("# nothing\n")
        run = subprocess.run(["bash", str(SCRIPT), "--out", str(self.dir / "out")], text=True, capture_output=True,
                             env={**os.environ, "MODELS_LOCK": str(lock)})
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("pins no model", run.stderr)

    def test_the_second_address_names_a_model_of_the_lock(self):
        line = next(x for x in SCRIPT.read_text().splitlines() if x.startswith("second="))
        name = line.split(":-", 1)[1].split()[0]
        self.assertIn(name, [x.split()[0] for x in LOCK.read_text().splitlines() if x and x[0] != "#"])

    def test_every_native_job_uses_the_script(self):
        text = WORKFLOW.read_text()
        self.assertEqual(text.count("- name: Fetch the locked models"), 3)
        self.assertEqual(text.count("scripts/ci/fetch-tesseract-models.sh --out ."), 3)


if __name__ == "__main__":
    unittest.main()
