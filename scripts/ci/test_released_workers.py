"""A job that a released worker refuses must fail the check (#2600)."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).with_name("released-workers.py")
# Stands in for docker. The job's `do` file says what the worker does with it.
RUNTIME = '''#!{python}
import hashlib, json, sys
from pathlib import Path
if sys.argv[1] == "pull":
    sys.exit("denied" if "missing" in sys.argv[-1] else 0)
work = Path(sys.argv[sys.argv.index("-v") + 1].split(":")[0])
do = (work / "do").read_text()
if do == "refuse":
    sys.exit("Error: job identity mismatch")
if do == "crash":
    sys.exit("Error: out of memory")
if do.startswith("bundle"):
    pages = [{{"outcome": "ok"}}, {{"outcome": "ok"}}]
    if do == "bundle-error":
        pages[1] = {{"outcome": "error", "error": "job identity mismatch"}}
    if do == "bundle-short":
        pages.pop()
    (work / "results.json").write_text(json.dumps({{"pages": pages}}))
elif do != "silent":
    text = b"HELLO WORLD\\n" if do != "misread" else b"HELP"
    (work / "text.txt").write_bytes(text)
    (work / "layout.xml").write_bytes(b"<alto/>")
    digest = lambda data: hashlib.sha256(data).hexdigest()
    (work / "result.json").write_text(json.dumps({{
        "text_sha256": digest(text if do != "swapped" else b""), "alto_sha256": digest(b"<alto/>")}}))
'''


class ReleasedWorkers(unittest.TestCase):
    def check(self, jobs, image="worker"):
        """Run one worker that is sent the `jobs` kinds and refuses `old`."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            runtime = tmp / "docker"
            runtime.write_text(RUNTIME.format(python=sys.executable))
            runtime.chmod(0o755)
            for kind, do in jobs.items():
                if do is None:
                    continue
                job = tmp / "jobs/106" / kind
                job.mkdir(parents=True)
                (job / "do").write_text(do)
                (job / "ocr_bundle.json").write_text(json.dumps({"pages": [1, 2]}))
            workers = tmp / "workers.json"
            workers.write_text(json.dumps({"workers": [{
                "app_version_num": 106, "image": image,
                "kinds": [kind for kind in jobs if kind != "old"],
                "refuses": {"old": "job identity mismatch"} if "old" in jobs else {},
            }]}))
            return subprocess.run(
                [sys.executable, SCRIPT, "--runtime", runtime, "--workers", workers,
                 "--jobs", tmp / "jobs"], capture_output=True, text=True)

    def test_finished_jobs_and_a_known_refusal_pass(self):
        done = self.check({"page": "read", "bundle": "bundle", "old": "refuse"})
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_line_jobs_pass_whatever_the_text(self):
        self.assertEqual(self.check({"lines": "misread"}).returncode, 0)

    def test_each_failure_is_caught(self):
        for jobs, why in [
            ({"page": "refuse"}, "job identity mismatch"),
            ({"page": "misread"}, "HELP"),
            ({"page": "swapped"}, "text.txt"),
            ({"page": "silent"}, "unreadable outputs"),
            ({"page": None}, "no job was built"),
            ({"bundle": "bundle-error"}, "job identity mismatch"),
            ({"bundle": "bundle-short"}, "1 of 2 pages"),
            ({"page": "read", "old": "read"}, "accepted"),
            ({"page": "read", "old": "crash"}, "out of memory"),
            ({}, "sent no kind"),
        ]:
            with self.subTest(jobs=jobs):
                done = self.check(jobs)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("::error::worker 106", done.stderr)
                self.assertIn(why, done.stderr)

    def test_an_image_that_cannot_be_pulled_fails(self):
        done = self.check({"page": "read"}, image="missing")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("cannot pull", done.stderr)


if __name__ == "__main__":
    unittest.main()
