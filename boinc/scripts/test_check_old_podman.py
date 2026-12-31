import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_old_podman  # noqa: E402

OK = {"job_id": "a" * 64, "outcome": "ok"}
SLOW = {"job_id": "b" * 64, "outcome": "error", "error": "tesseract took over 1800s"}


class Finished:
    """A task whose wrapper has ended with 0."""

    def __init__(self, folder):
        self.dir = folder

    def start(self):
        pass

    def exited(self):
        return True

    def wait(self, until, _seconds):
        return until()


class PagesTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def checks(self, pages):
        (self.dir / "results.json").write_text(json.dumps({"pages": pages}))
        (self.dir / "boinc_finish_called").write_text("0\n")
        args = type("Args", (), {"pause": False, "restart": False, "timeout_secs": 1})
        seen = []
        with patch.object(check_old_podman, "container", return_value=""):
            check_old_podman.exercise(args, Finished(self.dir), lambda ok, what: seen.append((ok, what)))
        return seen

    def test_a_page_that_failed_fails_the_check_of_a_wrapper_that_finished_with_0(self):
        seen = self.checks([OK, SLOW])
        self.assertIn((True, "the wrapper finished with 0"), seen)
        self.assertIn((False, "every page was read; page bbbbbbbbbbbb: tesseract took over 1800s"), seen)

    def test_a_bundle_with_every_page_read_passes(self):
        self.assertIn((True, "every page was read"), self.checks([OK, OK]))

    def test_a_result_that_is_missing_or_empty_is_no_reading(self):
        self.assertIn("FileNotFoundError", check_old_podman.unread(self.dir)[0])
        (self.dir / "results.json").write_text('{"pages": []}')
        self.assertEqual(check_old_podman.unread(self.dir), ["results.json lists no page"])


if __name__ == "__main__":
    unittest.main()
