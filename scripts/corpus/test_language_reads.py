import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import language_reads as lr  # noqa: E402

TITLES = [
    {"lccn": "sn1", "languages": ["pol"]},
    {"lccn": "sn2", "languages": ["eng", "pol"]},
    {"lccn": "sn3", "languages": ["jpn", "eng"]},
]
PAGES = {"sn1": 10, "sn2": 5, "sn3": 4}
DATES = {"sn1": {"first": "1890-01-02", "last": "1920-05-01"}, "sn2": {"first": "1900-01-01", "last": "1950-01-01"},
         "sn3": {"first": "1915-01-01", "last": "1941-12-01"}}


class Build(unittest.TestCase):
    def test_rows(self):
        reads = {
            "sn1_1900-01-01_ed-1_seq-1": {("tess", b"a"), ("qwen", b"b")},
            "sn1_1900-01-01_ed-1_seq-2": {("tess", b"c")},
            "sn3_1920-01-01_ed-1_seq-1": {("ja", b"d")},
        }
        missing = {"sn3_1920-01-01_ed-1_seq-1"}
        doc = lr.build(TITLES, PAGES, DATES, reads, missing, "pages-v1", "2026-11-28T00:00:00Z")
        rows = {r["code"]: r for r in doc["languages"]}
        pol = rows["pol"]
        self.assertEqual((pol["pages"], pol["titles"], pol["pages_multi"]), (10, 1, 2))
        self.assertAlmostEqual(pol["reads_per_page"], (10 + 3) / 10)
        self.assertEqual((pol["first_year"], pol["last_year"]), (1890, 1920))
        self.assertEqual(rows["eng"]["pages"], 5)  # a bilingual title counts under its first language only
        jpn = rows["jpn"]
        # LoC has no text for that page, so ours alone is one read, not two
        self.assertEqual((jpn["loc_reads"], jpn["our_reads"], jpn["pages_multi"]), (3, 1, 0))
        self.assertEqual([r["code"] for r in doc["languages"]], ["pol", "eng", "jpn"])

    def test_markdown(self):
        doc = lr.build(TITLES, PAGES, DATES, {}, set(), "pages-v1", "t")
        md = lr.markdown(doc)
        self.assertIn("| Polish | 10 | 0 | 1.000 | 1890 | 1920 |", md)

    def test_reads_of_pages_outside_the_release_are_refused(self):
        with self.assertRaises(ValueError):
            lr.build(TITLES, PAGES, DATES, {}, {f"sn3_x_{i}" for i in range(5)}, "pages-v1", "t")


class ReleaseFiles(unittest.TestCase):
    def test_inputs_and_parts(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "ocr_local.json"), "w") as fh:
                json.dump({"inputs": [{"path": "ocr-local/pages/sn1/a.parquet"}]}, fh)
            with open(os.path.join(d, "ocr_ja.json"), "w") as fh:
                json.dump({"parts": [{"path": "ocr-ja/pages/sn3_1920.parquet"}]}, fh)
            with open(os.path.join(d, "ocr_ja.json"), "w") as fh:
                json.dump({"parts": [{"path": "ocr-ja/pages/sn3_1920.parquet"}], "added_to_baselines": 4}, fh)
            files, added = lr.release_files(d, "/lake")
            self.assertEqual(files, ["/lake/ocr-local/pages/sn1/a.parquet", "/lake/ocr-ja/pages/sn3_1920.parquet"])
            self.assertEqual(added, 4)
            os.remove(os.path.join(d, "ocr_ja.json"))
            self.assertEqual(lr.release_files(d, "/lake"), (["/lake/ocr-local/pages/sn1/a.parquet"], None))

    def test_a_release_that_carried_pages_forward_is_refused(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "ocr_local.json"), "w") as fh:
                json.dump({"inputs": [], "version": {"carried": 12}}, fh)
            with self.assertRaises(ValueError):
                lr.release_files(d, "/lake")

    def test_uncertain_loc_text_is_reported(self):
        missing = {"sn3_1920-01-01_ed-1_seq-1", "sn3_1920-01-01_ed-1_seq-2"}
        doc = lr.build(TITLES, PAGES, DATES, {}, missing, "pages-v1", "t", loc_added=1)
        self.assertEqual(doc["loc_text_uncertain"], 1)
        self.assertIn("Up to 1 Japanese-OCR pages", lr.markdown(doc))


    def test_release_batches(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(lr.release_batches(d))
            with open(os.path.join(d, "manifest.json"), "w") as fh:
                json.dump({"built_from": {"batches": [{"batch": "iune_azalea", "version": 1}]}}, fh)
            self.assertEqual(lr.release_batches(d), {"iune_azalea"})


if __name__ == "__main__":
    unittest.main()
