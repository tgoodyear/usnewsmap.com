"""A job that a released worker refuses must fail the check (#2600)."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).with_name("released-workers.py")
# Stands in for docker. The job's `do` file says what the worker does with it. An image named
# drops-<n> fails its first n pulls.
RUNTIME = '''#!{python}
import sys
from pathlib import Path
if sys.argv[1] == "pull":
    pulls = Path(__file__).with_name("pulls")
    count = int(pulls.read_text()) + 1 if pulls.exists() else 1
    pulls.write_text(str(count))
    name, _, drops = sys.argv[-1].partition("-")
    sys.exit("unexpected EOF" if name == "drops" and count <= int(drops) else 0)
work = Path(sys.argv[sys.argv.index("-v") + 1].split(":")[0])
do = (work / "do").read_text()
if do in ("job identity mismatch", "out of memory"):
    sys.exit(f"Error: {{do}}")
(work / "read").write_text(do)
'''
# Stands in for check_job_outputs, whose own tests cover what collection takes.
CHECKER = '''#!{python}
import sys
from pathlib import Path
if sys.argv[1] != "--job":
    sys.exit("usage")
read = (Path(sys.argv[2]) / "read").read_text()
sys.exit("Error: returned output checksum mismatch") if read == "bad" else print(read)
'''
READ = json.dumps(["HELLO WORLD\n"])


class ReleasedWorkers(unittest.TestCase):
    def check(self, jobs, image="worker"):
        """Run one worker that is sent the `jobs` kinds and refuses `old`."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            for name, script in (("docker", RUNTIME), ("checker", CHECKER)):
                (tmp / name).write_text(script.format(python=sys.executable))
                (tmp / name).chmod(0o755)
            for kind, do in jobs.items():
                if do is None:
                    continue
                job = tmp / "jobs/106" / kind
                job.mkdir(parents=True)
                (job / "do").write_text(do)
                if kind != "bundle":
                    (job / "request.json").write_text(json.dumps(
                        {"lines": {"lines": []}} if kind == "lines" else {}))
            workers = tmp / "workers.json"
            workers.write_text(json.dumps({"workers": [{
                "app_version_num": 106, "image": image,
                "kinds": [kind for kind in jobs if kind != "old"],
                "refuses": {"old": "job identity mismatch"} if "old" in jobs else {},
            }]}))
            return subprocess.run(
                [sys.executable, SCRIPT, "--runtime", tmp / "docker", "--checker", tmp / "checker",
                 "--workers", workers, "--jobs", tmp / "jobs", "--pull-wait", "0"],
                capture_output=True, text=True)

    def test_finished_jobs_and_a_known_refusal_pass(self):
        done = self.check({"page": READ, "bundle": json.dumps(["HELLO WORLD\n"] * 2),
                           "lines": json.dumps(["any\n"]), "old": "job identity mismatch"})
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_each_failure_is_caught(self):
        for jobs, why in [
            ({"page": "job identity mismatch"}, "job identity mismatch"),
            ({"page": json.dumps(["HELP\n"])}, "HELP"),
            ({"page": "[]"}, "read []"),
            ({"bundle": json.dumps(["HELLO WORLD\n", "HELP\n"])}, "HELP"),
            ({"page": "bad"}, "checksum mismatch"),
            ({"lines": "bad"}, "checksum mismatch"),
            ({"page": None}, "no job was built"),
            ({"page": READ, "old": READ}, "accepted"),
            ({"page": READ, "old": "out of memory"}, "out of memory"),
            ({}, "sent no kind"),
        ]:
            with self.subTest(jobs=jobs):
                done = self.check(jobs)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn("::error::worker 106", done.stderr)
                self.assertIn(why, done.stderr)

    def test_a_pull_that_drops_is_tried_again(self):
        done = self.check({"page": READ}, image="drops-3")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.count("trying again"), 3)
        self.assertIn("worker 106, page: finished", done.stdout)

    def test_an_image_that_cannot_be_pulled_fails(self):
        done = self.check({"page": READ}, image="drops-4")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("::error::worker 106: cannot pull drops-4: unexpected EOF", done.stderr)
        self.assertNotIn("page: finished", done.stdout)


if __name__ == "__main__":
    unittest.main()
