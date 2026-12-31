"""kept-scans-mounts.sh: the server starts whatever state the kept store's mounts are in."""

import os
import re
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).parent
SCRIPT = HERE / "kept-scans-mounts.sh"


class KeptScansMounts(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.out = self.tmp / "out.env"

    def run_script(self, conf, *args, env=None):
        path = self.tmp / "kept-scans"
        path.write_text(conf)
        done = subprocess.run([SCRIPT, "--conf", path, "--out", self.out, *args], text=True,
                              capture_output=True, timeout=60, env=env)
        self.assertEqual(done.returncode, 0, done.stderr)
        return self.out.read_text(), done.stderr

    def test_each_directory_is_mounted_read_only_where_it_is(self):
        a, b, link = self.tmp / "a", self.tmp / "b", self.tmp / "link"
        (a / "keep").mkdir(parents=True)
        (b / "buffer").mkdir(parents=True)
        link.symlink_to(b)
        out, err = self.run_script(f"{a}/\n\n{a}\n{link}")
        self.assertEqual(out, f"KEPT_SCANS_MOUNTS=-v {a}:{a}:ro -v {b}:{b}:ro -v {b}:{link}:ro\n")
        self.assertEqual(err, "")

    def test_a_missing_or_unusable_directory_is_left_out(self):
        a = self.tmp / "a"
        (a / "keep").mkdir(parents=True)
        # Where a store is mounted, before it is.
        (self.tmp / "empty").mkdir()
        (self.tmp / "etc").symlink_to("/etc")
        out, err = self.run_script(
            f"{self.tmp}/gone\n{self.tmp}/empty\n/project\n/usr/share\n{a}/../a\n{a} -v /:/x\n{self.tmp}/etc\n{a}\n")
        self.assertEqual(out, f"KEPT_SCANS_MOUNTS=-v {a}:{a}:ro\n")
        self.assertEqual(err.count("warning: "), 7)

    def test_a_directory_that_hangs_is_left_out_in_time(self):
        a, hangs = self.tmp / "a", self.tmp / "hangs"
        for store in (a, hangs):
            (store / "keep").mkdir(parents=True)
        tools = self.tmp / "bin"
        tools.mkdir()
        (tools / "ls").write_text('#!/bin/sh\ncase "$*" in *hangs*) exec sleep 60;; esac\n')
        (tools / "ls").chmod(0o755)
        begun = time.monotonic()
        out, err = self.run_script(f"{hangs}\n{a}\n", "--wait-secs", "1",
                                   env=dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}"))
        self.assertLess(time.monotonic() - begun, 20)
        self.assertEqual(out, f"KEPT_SCANS_MOUNTS=-v {a}:{a}:ro\n")
        self.assertIn(f"{hangs} is not there, is empty or does not answer", err)

    def test_nothing_stays_from_an_earlier_start(self):
        self.out.write_text("KEPT_SCANS_MOUNTS=-v /old:/old:ro\n")
        done = subprocess.run([SCRIPT, "--conf", self.tmp / "none", "--out", self.out], timeout=60)
        self.assertEqual((done.returncode, self.out.exists()), (0, False))

    def test_the_containers_own_places_are_the_steps(self):
        rule = re.compile(r"^(?:STEP_PATHS|OWN)=('.*')$", re.M)
        step = (HERE.parent / "onprem-step.sh").read_text()
        self.assertEqual(rule.findall(SCRIPT.read_text()), rule.findall(step))


if __name__ == "__main__":
    unittest.main()
