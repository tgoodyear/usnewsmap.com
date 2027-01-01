"""The server status page's count of each app leaves out the trials of new Tesseract models."""
import importlib.util
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "patch-status-trials.py"
spec = importlib.util.spec_from_file_location("patch_status_trials", SCRIPT)
trials = importlib.util.module_from_spec(spec)
spec.loader.exec_module(trials)

# The part of BOINC's page that counts, at the commit in boinc/images/base/Containerfile.
STOCK = """<?php
function get_job_status() {
    foreach ($apps as $app) {
        $app->unsent = BoincResult::count(
            sprintf('appid=%d and server_state=%d',
                $app->id, RESULT_SERVER_STATE_UNSENT
            )
        );
        $app->in_progress = BoincResult::count(
            sprintf('appid=%d and server_state=%d',
                $app->id, RESULT_SERVER_STATE_IN_PROGRESS
            )
        );
    }
    $s->apps = $apps;
    $s->results_ready_to_send = BoincResult::count(
        sprintf('server_state=%d', RESULT_SERVER_STATE_UNSENT)
    );
}
"""


class PatchStatusTrials(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.html = Path(directory.name)
        # CI gives the page of the pinned BOINC commit; without it, the part of it above.
        source = os.environ.get("BOINC_STATUS_SOURCE")
        self.stock = Path(source).read_text(encoding="utf-8") if source else STOCK
        self.page = self.html / trials.PAGE
        self.page.parent.mkdir()
        self.page.write_text(self.stock, encoding="utf-8")

    def run_patch(self):
        return subprocess.run([sys.executable, SCRIPT, "--html", self.html], capture_output=True, text=True)

    def test_each_apps_counts_leave_out_the_trials_batch(self):
        done = self.run_patch()
        self.assertEqual(done.returncode, 0, done.stderr)
        text = self.page.read_text(encoding="utf-8")
        counted = re.findall(r"\$app->(\w+) = BoincResult::count\(\s*sprintf\('([^']*)',\s*\$app->id, (\w+)", text)
        self.assertEqual(counted, [
            ("unsent", "appid=%d and server_state=%d and batch<>7301", "RESULT_SERVER_STATE_UNSENT"),
            ("in_progress", "appid=%d and server_state=%d and batch<>7301", "RESULT_SERVER_STATE_IN_PROGRESS"),
        ])
        # Nothing else changes: the whole project's totals still count every result.
        self.assertEqual(text.replace(" and batch<>7301", ""), self.stock)

    def test_a_page_that_changed_is_refused_and_left_alone(self):
        for changed in (self.stock.replace("$app->in_progress", "$app->running"), self.stock + self.stock):
            self.page.write_text(changed, encoding="utf-8")
            done = self.run_patch()
            self.assertNotEqual(done.returncode, 0)
            self.assertIn("expected this text once", done.stderr)
            self.assertEqual(self.page.read_text(encoding="utf-8"), changed)


if __name__ == "__main__":
    unittest.main()
