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
digest = lambda data: hashlib.sha256(data).hexdigest()
ALTO = b"<alto/>"


def manifest(job, text):
    """A finished job's result, with the one thing `do` says is wrong."""
    result = {{"v": job["v"], "job_id": job["id"], "scan_sha256": job["scan"]["sha256"],
              "engine": job["engine"], "text_sha256": digest(text), "alto_sha256": digest(ALTO),
              "elapsed_ms": 1, "completed_at": "2026-12-25T00:00:00Z"}}
    if do == "swapped":
        result["text_sha256"] = digest(b"")
    if do == "other-job":
        result["job_id"] = "f" * 64
    if do == "other-engine":
        result["engine"] = {{"image": "other"}}
    if do == "no-provenance":
        del result["scan_sha256"]
    return result


if do.startswith("bundle"):
    bundle = json.loads((work / "ocr_bundle.json").read_text())
    pages, texts, layouts = [], b"", b""
    for page in bundle["pages"]:
        text = b"HELLO WORLD\\n"
        pages.append({{"job_id": page["job"]["id"], "outcome": "ok",
                      "result": manifest(page["job"], text),
                      "text": {{"offset": len(texts), "bytes": len(text)}},
                      "alto": {{"offset": len(layouts), "bytes": len(ALTO)}}}})
        texts, layouts = texts + text, layouts + ALTO
    if do == "bundle-error":
        pages[1] = {{"job_id": pages[1]["job_id"], "outcome": "error",
                    "error": "job identity mismatch"}}
    if do == "bundle-short":
        pages.pop()
    if do == "bundle-bare":
        pages = [{{"job_id": page["job_id"], "outcome": "ok"}} for page in pages]
    if do == "bundle-cut":
        texts = texts[:-1]
    if do == "bundle-swapped":
        pages[1]["text"] = {{"offset": 1, "bytes": 12}}
    (work / "results.json").write_text(json.dumps({{
        "v": 1, "bundle_id": bundle["id"] if do != "bundle-other" else "f" * 64, "pages": pages}}))
    if do != "bundle-no-texts":
        (work / "texts").write_bytes(texts)
    (work / "layouts").write_bytes(layouts)
elif do != "silent":
    job = json.loads((work / "request.json").read_text())
    text = {{"misread": b"HELP", "lines": b"\\nany\\n", "lines-open": b"one\\nany",
            "lines-short": b"any\\n", "lines-cr": b"one\\r\\nany\\n"}}.get(do, b"HELLO WORLD\\n")
    (work / "text.txt").write_bytes(text)
    (work / "layout.xml").write_bytes(ALTO)
    (work / "result.json").write_text(json.dumps(manifest(job, text)))
'''


def request(kind, n):
    """The parts of a job that its result is checked against."""
    job = {"v": 3, "id": str(n) * 64, "scan": {"sha256": "a" * 64}, "engine": {"image": "worker"}}
    if kind == "lines":
        job["lines"] = {"lines": [{"id": "b1l0"}, {"id": "b1l1"}]}
    return job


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
                if kind == "bundle":
                    (job / "ocr_bundle.json").write_text(json.dumps({
                        "v": 1, "id": "b" * 64,
                        "pages": [{"job": request(kind, n), "offset": 0} for n in (1, 2)]}))
                else:
                    (job / "request.json").write_text(json.dumps(request(kind, 1)))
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
        done = self.check({"lines": "lines"})
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_each_failure_is_caught(self):
        for jobs, why in [
            ({"page": "refuse"}, "job identity mismatch"),
            ({"page": "misread"}, "HELP"),
            ({"page": "swapped"}, "text is not the one"),
            ({"page": "other-job"}, "another job: job_id"),
            ({"page": "other-engine"}, "another job: engine"),
            ({"page": "no-provenance"}, "scan_sha256"),
            ({"lines": "misread"}, "one line for each of 2 boxes"),
            ({"lines": "lines-open"}, "one line for each of 2 boxes"),
            ({"lines": "lines-short"}, "one line for each of 2 boxes"),
            ({"lines": "lines-cr"}, "one line for each of 2 boxes"),
            ({"page": "silent"}, "unreadable outputs"),
            ({"page": None}, "no job was built"),
            ({"bundle": "bundle-error"}, "job identity mismatch"),
            ({"bundle": "bundle-short"}, "1 of 2 pages"),
            ({"bundle": "bundle-bare"}, "unreadable outputs"),
            ({"bundle": "bundle-cut"}, "outside"),
            ({"bundle": "bundle-swapped"}, "page 2: text is not the one"),
            ({"bundle": "bundle-other"}, "another bundle"),
            ({"bundle": "bundle-no-texts"}, "unreadable outputs"),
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
