"""word_feedback.py: which lines count as marks, the skipped test mark, the engine named and the
browser keys counted (#2044)."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import word_feedback as m  # noqa: E402

DOC = "sn99000001_1896-05-04_ed-1_seq-1"
STAMP = "20261101T120000Z"
KEY_A = "00112233445566778899aabbccddeeff"
KEY_B = "ffeeddccbbaa99887766554433221100"

ALTO3 = """<?xml version="1.0"?>
<alto xmlns="http://www.loc.gov/standards/alto/ns-v3#"><Description>
<sourceImageInformation><fileName>x.jp2</fileName></sourceImageInformation>
<OCRProcessing ID="OCR_0">
<preProcessingStep><processingSoftware><softwareName>deskew</softwareName></processingSoftware></preProcessingStep>
<ocrProcessingStep><processingSoftware><softwareCreator>c</softwareCreator>
<softwareName>tesseract</softwareName><softwareVersion>5.5.0</softwareVersion></processingSoftware></ocrProcessingStep>
</OCRProcessing></Description>
<Layout><processingSoftware><softwareName>not this</softwareName></processingSoftware></Layout></alto>"""

ALTO4 = """<alto xmlns="http://www.loc.gov/standards/alto/ns-v4#"><Description>
<Processing ID="P0"><processingCategory>preOperation</processingCategory>
<processingSoftware><softwareName>crop</softwareName></processingSoftware></Processing>
<Processing ID="P1"><processingCategory>contentGeneration</processingCategory>
<processingSoftware><softwareName>Surya &amp; co</softwareName><softwareVersion>0.17</softwareVersion></processingSoftware>
</Processing></Description><Layout/></alto>"""


def mark(doc=DOC, word=f"{STAMP}:0:0:0", verdict="right", **more):
    return json.dumps({"v": 1, "doc_id": doc, "word_id": word, "verdict": verdict, **more})


class Marks(unittest.TestCase):
    def test_a_version_1_mark_is_read(self):
        self.assertEqual(m.parse_mark(mark()), (DOC, f"{STAMP}:0:0:0", STAMP, "right", None))
        long = "20261012T034307209479Z:12:3:40"
        self.assertEqual(m.parse_mark(mark(word=long, verdict="wrong")),
                         (DOC, long, "20261012T034307209479Z", "wrong", None))

    def test_a_line_stored_before_the_key_existed_is_a_mark_without_one(self):
        # The exact bytes the API wrote before #2044 and still writes for a mark with no key.
        old = '{"v":1,"doc_id":"' + DOC + '","word_id":"' + STAMP + ':0:1:2","verdict":"wrong"}'
        self.assertEqual(m.parse_mark(old), (DOC, f"{STAMP}:0:1:2", STAMP, "wrong", None))

    def test_a_mark_may_carry_a_browser_key(self):
        self.assertEqual(m.parse_mark(mark(browser_key=KEY_A)), (DOC, f"{STAMP}:0:0:0", STAMP, "right", KEY_A))

    def test_a_key_of_another_shape_makes_the_line_unreadable(self):
        for key in ["", None, 7, True, [KEY_A], KEY_A[1:], KEY_A + "0", KEY_A.upper(), KEY_A.replace("f", "g"),
                    "00112233-4455-6677-8899-aabbccddeeff", KEY_A + "\n", "x'; DROP TABLE quality.pages; --aaaa"]:
            self.assertIsNone(m.parse_mark(mark(browser_key=key)), key)
        self.assertIsNone(m.parse_mark(mark(browser_key=KEY_A, extra=1)))

    def test_anything_else_is_not_a_mark(self):
        for line in ["", "{", "[]", "1", mark(verdict="maybe"), mark(doc="../x"), mark(doc="loc:" + DOC),
                     mark(word="0:0:0"), mark(word=f"{STAMP}:0:0"), mark(word=f"{STAMP}:0:0:-1"),
                     mark(word=f"{STAMP}:0:0:0'; DROP"), mark(extra=1),
                     json.dumps({"v": 2, "doc_id": DOC, "word_id": f"{STAMP}:0:0:0", "verdict": "right"}),
                     json.dumps({"v": True, "doc_id": DOC, "word_id": f"{STAMP}:0:0:0", "verdict": "right"}),
                     json.dumps({"v": 1, "doc_id": DOC, "verdict": "right"}),
                     json.dumps({"v": 1, "doc_id": 5, "word_id": f"{STAMP}:0:0:0", "verdict": "right"})]:
            self.assertIsNone(m.parse_mark(line), line)


class Days(unittest.TestCase):
    def test_marks_are_counted_per_word(self):
        lines = [mark(), mark(verdict="wrong"), mark(verdict="wrong"), mark(word=f"{STAMP}:2:0:1"), "junk", "\n"]
        asked = []

        def engine(doc, stamp):
            asked.append((doc, stamp))
            return "tesseract 5.5.0"

        rows, key_rows, bad, skipped = m.day_rows("2026-11-20", lines, engine)
        self.assertEqual(rows, [("2026-11-20", DOC, f"{STAMP}:0:0:0", STAMP, "tesseract 5.5.0", 1, 2),
                                ("2026-11-20", DOC, f"{STAMP}:2:0:1", STAMP, "tesseract 5.5.0", 1, 0)])
        self.assertEqual(key_rows, [])  # no mark carried a key
        self.assertEqual((bad, skipped), (1, 0))
        self.assertEqual(asked, [(DOC, STAMP)])  # one file is read once

    def test_keyed_marks_are_counted_per_word_and_key_and_stay_in_the_words_marks(self):
        w0, w1 = f"{STAMP}:0:0:0", f"{STAMP}:0:0:1"
        lines = [
            # Word 0: key A says wrong twice and right once, key B says wrong, and two marks carry no key.
            mark(word=w0, verdict="wrong", browser_key=KEY_A), mark(word=w0, verdict="wrong", browser_key=KEY_A),
            mark(word=w0, verdict="right", browser_key=KEY_A), mark(word=w0, verdict="wrong", browser_key=KEY_B),
            mark(word=w0, verdict="wrong"), mark(word=w0, verdict="wrong"),
            # Word 1: key B only. A line with a malformed key is unreadable, not a mark without a key.
            mark(word=w1, verdict="right", browser_key=KEY_B), mark(word=w1, browser_key="nope"),
        ]
        want_rows = [("2026-12-20", DOC, w0, STAMP, None, 1, 5), ("2026-12-20", DOC, w1, STAMP, None, 1, 0)]
        want_keys = [("2026-12-20", DOC, w0, KEY_A, 1, 2), ("2026-12-20", DOC, w0, KEY_B, 0, 1),
                     ("2026-12-20", DOC, w1, KEY_B, 1, 0)]
        for order in (lines, lines[::-1]):
            self.assertEqual(m.day_rows("2026-12-20", order, lambda d, s: None), (want_rows, want_keys, 1, 0))
        # The same day without its keys gives the same first rows: the existing counts don't move.
        plain = [json.dumps({k: v for k, v in json.loads(line).items() if k != "browser_key"}) for line in lines[:-1]]
        self.assertEqual(m.day_rows("2026-12-20", plain, lambda d, s: None), (want_rows, [], 0, 0))

    def test_the_deploy_check_mark_is_left_out_once_and_only_on_its_day(self):
        (day, doc, word, verdict), = m.SKIP
        lines = [mark(doc=doc, word=word, verdict=verdict)]
        self.assertEqual(m.day_rows(day, lines, lambda d, s: None), ([], [], 0, 1))
        # A second mark on that word that day is a reader's.
        rows, _, _, skipped = m.day_rows(day, lines * 2, lambda d, s: None)
        self.assertEqual((rows, skipped), ([(day, doc, word, word.split(":")[0], None, 1, 0)], 1))
        rows, _, _, skipped = m.day_rows("2026-11-18", lines, lambda d, s: None)
        self.assertEqual((len(rows), skipped), (1, 0))

    def test_a_mark_with_a_key_is_never_the_deploy_check_mark(self):
        (day, doc, word, verdict), = m.SKIP
        check, reader = mark(doc=doc, word=word, verdict=verdict), mark(doc=doc, word=word, verdict=verdict,
                                                                         browser_key=KEY_A)
        want = ([(day, doc, word, word.split(":")[0], None, 1, 0)], [(day, doc, word, KEY_A, 1, 0)], 0, 1)
        self.assertEqual(m.day_rows(day, [check, reader], lambda d, s: None), want)
        self.assertEqual(m.day_rows(day, [reader, check], lambda d, s: None), want)
        self.assertEqual(m.day_rows(day, [reader], lambda d, s: None), (want[0], want[1], 0, 0))

    def test_a_readers_other_verdict_is_kept_whatever_the_line_order(self):
        (day, doc, word, verdict), = m.SKIP
        self.assertEqual(verdict, "right")
        check, reader = mark(doc=doc, word=word, verdict="right"), mark(doc=doc, word=word, verdict="wrong")
        want = ([(day, doc, word, word.split(":")[0], None, 0, 1)], [], 0, 1)
        self.assertEqual(m.day_rows(day, [check, reader], lambda d, s: None), want)
        self.assertEqual(m.day_rows(day, [reader, check], lambda d, s: None), want)
        # With no deploy-check mark in the file, the reader's mark is still not the one left out.
        self.assertEqual(m.day_rows(day, [reader], lambda d, s: None), (want[0], [], 0, 0))

    def test_a_day_replaces_its_rows_in_one_transaction(self):
        sql = m.day_sql("2026-11-20", [("2026-11-20", DOC, f"{STAMP}:0:0:0", STAMP, None, 1, 0),
                                       ("2026-11-20", DOC, f"{STAMP}:0:0:1", STAMP, 'a, "b"', 0, 3)],
                        [("2026-11-20", DOC, f"{STAMP}:0:0:1", KEY_A, 0, 2)])
        self.assertEqual(sql, "BEGIN;\n"
                         "DELETE FROM quality.word_feedback WHERE day = '2026-11-20';\n"
                         "COPY quality.word_feedback (day, doc_id, word_id, stamp, engine, marks_right, marks_wrong)"
                         " FROM STDIN WITH (FORMAT csv);\n"
                         f"2026-11-20,{DOC},{STAMP}:0:0:0,{STAMP},,1,0\n"
                         f'2026-11-20,{DOC},{STAMP}:0:0:1,{STAMP},"a, ""b""",0,3\n'
                         "\\.\n"
                         "COPY quality.word_feedback_keyed (day, doc_id, word_id, browser_key, marks_right,"
                         " marks_wrong) FROM STDIN WITH (FORMAT csv);\n"
                         f"2026-11-20,{DOC},{STAMP}:0:0:1,{KEY_A},0,2\n"
                         "\\.\nCOMMIT;\n")
        # An empty day still clears what an earlier run loaded. The keyed rows go with the day's
        # rows (ON DELETE CASCADE), so there is one DELETE.
        empty = m.day_sql("2026-11-20", [], [])
        self.assertEqual(empty.count("DELETE FROM"), 1)
        self.assertIn("DELETE FROM quality.word_feedback WHERE day = '2026-11-20';", empty)
        with self.assertRaises(ValueError):
            m.day_sql("2026-11-20'; --", [], [])


class Engines(unittest.TestCase):
    def test_the_ocr_steps_software_is_the_engine(self):
        self.assertEqual(m.engine_of(ALTO3), "tesseract 5.5.0")
        self.assertEqual(m.engine_of(ALTO4), "Surya & co 0.17")
        self.assertEqual(m.engine_of(ALTO3.replace("ocrProcessingStep", "postProcessingStep")), "deskew")
        self.assertIsNone(m.engine_of("<alto><Description/><Layout/></alto>"))

    def test_the_file_is_the_one_with_the_words_stamp(self):
        with tempfile.TemporaryDirectory() as d:
            for name, body in [(f"{DOC}.node1.{STAMP}.xml", ALTO3), (f"{DOC}.node2.20261201T000000Z.xml", ALTO4),
                               (f"{DOC}_x.node1.{STAMP}.xml", ALTO4)]:
                with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                    f.write(body)
            for name in [f"{DOC}.{STAMP}.xml", f"{DOC}.node 3.20260101T000000Z.xml", "notes.txt"]:
                with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                    f.write(ALTO4)
            files = m.alto_files(d)
            self.assertEqual(len(files), 3)
            self.assertEqual(m.alto_engine(files, DOC, STAMP), "tesseract 5.5.0")
            self.assertEqual(m.alto_engine(files, DOC, "20261201T000000Z"), "Surya & co 0.17")
            self.assertIsNone(m.alto_engine(files, DOC, "20260101T000000Z"))

    def test_two_nodes_with_one_stamp_give_the_file_the_api_serves(self):
        with tempfile.TemporaryDirectory() as d:
            for name, body in [(f"{DOC}.node1.{STAMP}.xml", ALTO3), (f"{DOC}.node2.{STAMP}.xml", ALTO4),
                               (f"{DOC}.node2-a.{STAMP}.xml", ALTO3)]:
                with open(os.path.join(d, name), "w", encoding="utf-8") as f:
                    f.write(body)
            files = m.alto_files(d)
            # `node2-a` is the greater node (a longer name with the same start), though its file name
            # sorts before `node2.`.
            self.assertTrue(files[(DOC, STAMP)].endswith(f"{DOC}.node2-a.{STAMP}.xml"))
            self.assertEqual(m.alto_engine(files, DOC, STAMP), "tesseract 5.5.0")

    def test_a_run_lists_the_alto_directory_and_reads_a_file_once(self):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, "days"))
            os.mkdir(os.path.join(d, "alto"))
            for day in ("2026-11-20", "2026-11-21", "2026-11-22"):
                with open(os.path.join(d, "days", f"{day}.jsonl"), "w", encoding="utf-8") as f:
                    f.write(mark() + "\n" + mark(word=f"{STAMP}:0:0:1") + "\n")
            with open(os.path.join(d, "alto", f"{DOC}.node1.{STAMP}.xml"), "w", encoding="utf-8") as f:
                f.write(ALTO3)
            out = io.StringIO()
            with mock.patch.object(m.os, "scandir", wraps=os.scandir) as listed, \
                    mock.patch.object(m, "engine_of", wraps=m.engine_of) as read, \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                m.main(["--days", os.path.join(d, "days"), "--alto", os.path.join(d, "alto"), "--print"])
            # Listing the day files goes through scandir too.
            self.assertEqual([c.args[0] for c in listed.call_args_list].count(os.path.join(d, "alto")), 1)
            self.assertEqual(read.call_count, 1)
            self.assertEqual(out.getvalue().count("tesseract 5.5.0"), 6)

    def test_a_run_with_no_day_files_lists_nothing_and_loads_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, "days"))
            out = io.StringIO()
            with mock.patch.object(m, "alto_files") as listed, mock.patch.object(m.load, "psql") as ran, \
                    contextlib.redirect_stdout(out):
                # No ALTO directory exists here: it must not be opened.
                m.main(["--days", os.path.join(d, "days"), "--alto", os.path.join(d, "alto"), "--dsn", "x"])
            listed.assert_not_called()
            ran.assert_not_called()
            self.assertEqual(json.loads(out.getvalue()), {"msg": "word feedback: no day files"})

    def test_print_writes_sql_only_to_stdout(self):
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, "days"))
            os.mkdir(os.path.join(d, "alto"))
            with open(os.path.join(d, "days", "2026-11-20.jsonl"), "w", encoding="utf-8") as f:
                f.write(mark(verdict="wrong") + "\n" + "junk\n" + mark(verdict="wrong", browser_key=KEY_A) + "\n"
                        + mark(word=f"{STAMP}:0:0:1", browser_key=KEY_A) + "\n"
                        + mark(word=f"{STAMP}:0:0:1", browser_key=KEY_B) + "\n")
            with open(os.path.join(d, "alto", f"{DOC}.node1.{STAMP}.xml"), "w", encoding="utf-8") as f:
                f.write(ALTO3)
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                m.main(["--days", os.path.join(d, "days"), "--alto", os.path.join(d, "alto"), "--print"])
            self.assertTrue(out.getvalue().startswith("BEGIN;\n"))
            self.assertIn(f"2026-11-20,{DOC},{STAMP}:0:0:0,{STAMP},tesseract 5.5.0,0,2\n", out.getvalue())
            self.assertIn(f"2026-11-20,{DOC},{STAMP}:0:0:0,{KEY_A},0,1\n", out.getvalue())
            self.assertEqual(json.loads(err.getvalue()), {
                "msg": "word feedback day", "day": "2026-11-20", "words": 2, "marks": 4, "keyed_marks": 3,
                "browser_keys": 2, "no_engine": 0, "unreadable": 1, "skipped": 0})


if __name__ == "__main__":
    unittest.main()
