"""The parts of check_ocr_image.py that need no container."""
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
        check.write_bundle(self.dir)
        pages, bundle = (self.dir / "pages").read_bytes(), json.loads((self.dir / "ocr_bundle.json").read_text())
        self.assertEqual(bundle["id"], bundle_id(bundle))
        self.assertEqual(len(bundle["pages"]), check.PAGES)
        end = 0
        for page in bundle["pages"]:
            self.assertEqual(page["offset"], end)
            self.assertEqual(page["job"]["id"], job_id(page["job"]))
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

    @unittest.skipUnless(Path("/proc/self/stat").exists(), "Linux only")
    def test_children_finds_a_process_below_another(self):
        self.assertIn(os.getpid(), check.children(os.getppid()))
        self.assertEqual(check.children(-1), {})


if __name__ == "__main__":
    unittest.main()
