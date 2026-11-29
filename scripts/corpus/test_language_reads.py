import datetime
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import language_reads as lr  # noqa: E402

TITLES = [
    {"lccn": "sn1", "languages": ["pol"]},
    {"lccn": "sn2", "languages": ["eng", "yid"]},
    {"lccn": "sn3", "languages": ["jpn", "eng"]},
]


def day(iso):
    return (datetime.date.fromisoformat(iso) - lr.EPOCH).days


# 10 Polish pages 1890-1920; the bilingual title: 3 pages found English, 2 Yiddish; Japanese title: 4 pages.
BASELINES = {"sets": [
    {"languages": ["pol"], "baselines": {"P1": [[day("1890-01-02"), 6], [day("1920-05-01"), 4]]}},
    {"languages": ["eng"], "baselines": {"P2": [[day("1900-01-01"), 3]]}},
    {"languages": ["yid"], "baselines": {"P2": [[day("1950-01-01"), 2]]}},
    {"languages": ["eng", "jpn"], "baselines": {"P3": [[day("1920-01-01"), 4], [day("1930-01-01"), 0]]}},
]}
MOVES = {"version": 1, "batches": {"b1": {"sn2": {
    "eng": {"1900-01-01": [[1, 1], [1, 2], [1, 3]]},
    "yid": {"1950-01-01": [[1, 1], [1, 2]]}}}}}


class Build(unittest.TestCase):
    def build(self, **kw):
        reads = {
            "sn1_1900-01-01_ed-1_seq-1": {("tess", b"a"), ("qwen", b"b")},
            "sn1_1900-01-01_ed-1_seq-2": {("tess", b"c")},
            "sn2_1950-01-01_ed-1_seq-1": {("yidj2", b"d")},
            "sn3_1920-01-01_ed-1_seq-1": {("ja", b"e")},
        }
        missing = {"sn3_1920-01-01_ed-1_seq-1"}
        args = dict(moves=lr.moved_sets(MOVES), line_pages={("sn2", "1950-01-01", 1, 2)})
        args.update(kw)
        return lr.build(TITLES, BASELINES, reads, missing, "pages-v1", "t", **args)

    def test_rows_by_page_language(self):
        rows = {r["code"]: r for r in self.build()["languages"]}
        pol = rows["pol"]
        self.assertEqual((pol["pages"], pol["pages_multi"], pol["titles"]), (10, 2, 1))
        self.assertAlmostEqual(pol["reads_per_page"], (10 + 3) / 10)
        self.assertEqual((pol["first_year"], pol["last_year"]), (1890, 1920))
        # The bilingual title's Yiddish pages count under Yiddish, not under its first language
        yid = rows["yid"]
        self.assertEqual((yid["pages"], yid["pages_multi"], yid["line_pages"], yid["first_year"]), (2, 1, 1, 1950))
        self.assertEqual(rows["eng"]["pages"], 3 + 4)  # a mixed page counts under each of its languages
        jpn = rows["jpn"]
        # LoC has no text for that page, so ours alone is one read, not two; an empty day sets no year
        self.assertEqual((jpn["loc_reads"], jpn["our_reads"], jpn["pages_multi"], jpn["last_year"]), (3, 1, 0, 1920))
        self.assertEqual([r["code"] for r in self.build()["languages"]], ["pol", "eng", "jpn", "yid"])

    def test_line_pages_outside_the_release_are_left_out(self):
        dates = {"sn1": {"first": "1890-01-02", "last": "1920-05-01"}, "sn2": {"first": "1900-01-01", "last": "1950-01-01"},
                 "sn3": {"first": "1920-01-01", "last": "1930-01-01"}}
        lines = {("sn2", "1950-01-01", 1, 2), ("sn2", "1960-01-01", 1, 1), ("sn9", "1950-01-01", 1, 1)}
        rows = {r["code"]: r for r in self.build(line_pages=lines, title_dates=dates)["languages"]}
        self.assertEqual(rows["yid"]["line_pages"], 1)
        self.assertEqual(sum(r["line_pages"] for r in rows.values()), 1)  # moved to yid alone; 1960 and sn9 left out

    def test_line_pages_unknown_without_the_check_site(self):
        doc = self.build(line_pages=None)
        self.assertTrue(all(r["line_pages"] is None for r in doc["languages"]))
        self.assertIn("| Polish | 10 | 2 | 1.300 |  | 1890 | 1920 |", lr.markdown(doc))

    def test_reads_of_pages_outside_the_release_are_refused(self):
        with self.assertRaises(ValueError):
            lr.build(TITLES, BASELINES, {}, {f"sn3_1920-01-0{i}_ed-1_seq-1" for i in range(1, 7)}, "pages-v1", "t")

    def test_uncertain_loc_text_is_reported(self):
        doc = self.build(loc_added=0)
        self.assertEqual(doc["loc_text_uncertain"], 1)
        self.assertEqual(doc["counted_by"], "page_language")
        self.assertIn("Up to 1 Japanese-OCR pages", lr.markdown(doc))


class ReleaseFiles(unittest.TestCase):
    def test_inputs_and_parts(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "ocr_local.json"), "w") as fh:
                json.dump({"inputs": [{"path": "ocr-local/pages/sn1/a.parquet"}]}, fh)
            with open(os.path.join(d, "ocr_ja.json"), "w") as fh:
                json.dump({"parts": [{"path": "ocr-ja/pages/sn3_1920.parquet"}], "added_to_baselines": 4}, fh)
            files, added = lr.release_files(d, "/lake")
            self.assertEqual(files, ["/lake/ocr-local/pages/sn1/a.parquet", "/lake/ocr-ja/pages/sn3_1920.parquet"])
            self.assertEqual(added, 4)
            os.remove(os.path.join(d, "ocr_ja.json"))
            self.assertEqual(lr.release_files(d, "/lake"), (["/lake/ocr-local/pages/sn1/a.parquet"], None))

    def test_a_release_that_carried_pages_forward_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "ocr_local.json"), "w") as fh:
                json.dump({"inputs": [], "version": {"carried": 12}}, fh)
            with self.assertRaises(ValueError):
                lr.release_files(d, "/lake")

    def test_release_batches(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(lr.release_batches(d))
            with open(os.path.join(d, "manifest.json"), "w") as fh:
                json.dump({"built_from": {"batches": [{"batch": "iune_azalea", "version": 1}]}}, fh)
            self.assertEqual(lr.release_batches(d), {"iune_azalea"})


class LinePages(unittest.TestCase):
    def test_readers_blind_sets_and_page_ids(self):
        rows = [
            {"lang": "yi", "set": "v1", "page": "sn2/1950-01-01/ed-1/seq-2", "a": "x", "b": "y", "a_is": "loc", "b_is": "yidj2"},
            {"lang": "en-read", "set": "b", "page": "sn1/1900-01-01/ed-1/seq-1", "a": "x", "b": "y", "a_is": "tesseract", "b_is": "loc"},
            {"lang": "en-read", "set": "b", "page": "sn1/1900-01-01/ed-1/seq-9", "a": "x", "b": "y"},  # blind, unsettled
            {"lang": "chr", "set": "nt", "page": "sn4/1828-01-01/ed-1/seq-1", "a": "x", "b": "y", "a_is": "reference", "b_is": "loc"},
            {"lang": "de", "set": "cal", "page": "reichsanzeiger/1870_1", "a": "x", "b": "y", "a_is": "tesseract", "b_is": "reference"},
            {"lang": "en-cover", "set": "c", "page": "sn1/1900-01-01/ed-1/seq-5"},  # no readings
        ]
        self.assertEqual(lr.line_pages_from_exports(rows), {
            ("sn2", "1950-01-01", 1, 2), ("sn1", "1900-01-01", 1, 1), ("sn1", "1900-01-01", 1, 9)})


class Keys(unittest.TestCase):
    def test_page_key_and_moves(self):
        self.assertEqual(lr.page_key("sn2_1950-01-01_ed-1_seq-2"), ("sn2", "1950-01-01", 1, 2))
        self.assertEqual(lr.moved_sets(MOVES)[("sn2", "1900-01-01", 1, 3)], ("eng",))


if __name__ == "__main__":
    unittest.main()
