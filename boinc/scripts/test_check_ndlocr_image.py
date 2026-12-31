"""The parts of check_ndlocr_image.py that need no container."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_ndlocr_image as check  # noqa: E402

ALTO = "<alto><processingDateTime>{}</processingDateTime><String CONTENT='x'/></alto>"


class CheckNdlocrImage(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.dir = Path(folder.name)
        (self.dir / check.JOB).write_text(json.dumps({"engine": {"timeout_secs": 180}}))

    def outputs(self, text="新聞" * 60, alto=ALTO.format("2026-12-30"), elapsed_ms=1000, **result):
        (self.dir / check.TEXT).write_text(text)
        (self.dir / check.LAYOUT).write_text(alto)
        (self.dir / check.RESULT).write_text(json.dumps({
            "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "alto_sha256": hashlib.sha256(alto.encode()).hexdigest(), "elapsed_ms": elapsed_ms, **result}))
        return check.output_faults(self.dir)

    def test_whole_results_have_no_faults(self):
        self.assertEqual(self.outputs(), [])

    def test_a_missing_result_is_named(self):
        self.assertEqual(check.output_faults(self.dir), ["no text.txt", "no layout.xml", "no result.json"])

    def test_each_wrong_result_is_one_fault(self):
        for change in ({"text": "news " * 60}, {"alto": "<alto/>"}, {"elapsed_ms": 180_001},
                       {"text_sha256": "0" * 64}, {"alto_sha256": "0" * 64}):
            with self.subTest(change=change):
                self.assertEqual(len(self.outputs(**change)), 1)

    def test_only_the_time_may_differ_between_two_layouts(self):
        layouts = []
        for alto in (ALTO.format("2026-12-30"), ALTO.format("2026-12-31"), ALTO.format("2026-12-30") + "<x/>"):
            self.outputs(alto=alto)
            layouts.append(check.layout(self.dir))
        self.assertEqual(layouts[0], layouts[1])
        self.assertNotEqual(layouts[0], layouts[2])


if __name__ == "__main__":
    unittest.main()
