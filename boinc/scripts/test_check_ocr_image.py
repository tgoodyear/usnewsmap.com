"""The parts of check_ocr_image.py that need no container."""
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_ocr_image as check  # noqa: E402
from native_test_bundle import bundle_id, job_id  # noqa: E402


class CheckOcrImage(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)

    def outputs(self, pages, outcome="ok"):
        texts = [text.encode() for text in pages]
        (self.dir / "texts").write_bytes(b"".join(texts))
        at = [sum(map(len, texts[:n])) for n in range(len(texts))]
        (self.dir / "results.json").write_text(json.dumps({"pages": [
            {"outcome": outcome, "error": "no text", "text": {"offset": start, "bytes": len(text)}}
            for start, text in zip(at, texts)]}))
        return check.reference_faults(self.dir)

    def test_the_bundle_names_the_pages_that_are_written(self):
        check.write_bundle(self.dir, "5.5.1", "ab" * 32)
        pages, bundle = (self.dir / "pages").read_bytes(), json.loads((self.dir / "ocr_bundle.json").read_text())
        self.assertEqual(bundle["id"], bundle_id(bundle))
        self.assertEqual(len(bundle["pages"]), check.PAGES)
        end = 0
        for page in bundle["pages"]:
            self.assertEqual(page["offset"], end)
            self.assertEqual(page["job"]["id"], job_id(page["job"]))
            self.assertEqual(page["job"]["engine"]["version"], "5.5.1")
            end += page["job"]["scan"]["bytes"]
            header, size, depth = pages[page["offset"]:].split(b"\n", 3)[:3]
            width, height = map(int, size.split())
            self.assertEqual((header, depth), (b"P5", b"255"))
            self.assertEqual(page["job"]["scan"]["bytes"], len(b"\n".join([header, size, depth, b""])) + width * height)
        self.assertEqual(end, len(pages))
        self.assertEqual(len({page["job"]["scan"]["sha256"] for page in bundle["pages"]}), check.PAGES)

    def test_a_good_reference_has_no_faults_in_any_reading_order(self):
        drawn = ["\n".join(reversed(check.page_lines(n))) for n in range(check.PAGES)]
        self.assertEqual(self.outputs(drawn), [])

    def test_a_bad_reference_is_refused(self):
        drawn = ["\n".join(check.page_lines(n)) for n in range(check.PAGES)]
        self.assertEqual(self.outputs(drawn[1:]), [f"{check.PAGES - 1} pages of {check.PAGES}"])
        self.assertEqual(len(self.outputs(drawn, outcome="failed")), check.PAGES)
        self.assertEqual(len(self.outputs(["garbage", *drawn[1:]])), 1)

    def test_pages_in_the_wrong_order_are_refused(self):
        drawn = ["\n".join(check.page_lines(n)) for n in range(check.PAGES)]
        for a in range(check.PAGES):
            for b in range(a):
                swapped = drawn[:]
                swapped[a], swapped[b] = drawn[b], drawn[a]
                self.assertEqual(len(self.outputs(swapped)), 2, (a, b))

    def test_the_model_digest_is_the_workers(self):
        # The start of what `models_digest` in crates/usnm-ocr-worker/src/engine.rs gives for a lock line.
        line = b"tessdata/eng.traineddata " + b"ab" * 32 + b"\n"
        self.assertEqual(check.models("ab" * 32), "sha256:" + hashlib.sha256(line).hexdigest()[:12])

    def stops(self, expect, tesseract, pages):
        """What stop_at_work says, and how often it went on, for these stops and checkpoint counts."""
        one, went_on, stops = check.Check.__new__(check.Check), [], iter(tesseract)
        one.expect, one.failed, counts = expect, [], iter(pages)
        one.reads, one.pages_done = lambda what: True, lambda: next(counts)
        with contextlib.redirect_stdout(io.StringIO()):
            done = one.stop_at_work(lambda: next(stops), lambda: went_on.append(1))
        return done, len(went_on)

    def test_a_stop_counts_only_in_the_middle_of_a_page(self):
        zeros = [0] * 9
        self.assertEqual(self.stops("paused", [True], zeros), (True, 0))
        self.assertEqual(self.stops("frozen", [False, True], zeros), (True, 1))
        self.assertEqual(self.stops("paused", [False] * check.STOPS, zeros), (False, check.STOPS))
        self.assertEqual(self.stops("killed", [False], [1, 1]), (True, 0))
        self.assertEqual(self.stops("killed", [False, False], [1, 2, 2, 2]), (True, 1))

    @unittest.skipUnless(Path("/proc/self/stat").exists(), "Linux only")
    def test_children_finds_a_process_below_another(self):
        self.assertIn(os.getpid(), check.children(os.getppid(), check.process_stats()))
        self.assertEqual(check.children(-1, check.process_stats()), {})

    def test_children_reads_a_list_of_stat_lines(self):
        # As check_mac_ocr_image.py gets them from Podman's VM; a name can hold spaces and brackets.
        line = "{} ({}) S {} " + "0 " * 9 + "{} 1 0 0"
        stats = [line.format(1, "init", 0, 0), line.format(7, "a (b) c", 1, 0), line.format(8, "tesseract", 7, 5),
                 line.format(9, "other", 1, 0)]
        self.assertEqual(check.children(7, stats), {7: ("S", "a (b) c", 1), 8: ("S", "tesseract", 6)})


if __name__ == "__main__":
    unittest.main()
