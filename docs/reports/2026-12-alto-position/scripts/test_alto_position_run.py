"""Tests for alto_position_run.py: python3 -m unittest discover -s docs/reports/2026-12-alto-position/scripts."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(__file__))
import alto_position_run as run  # noqa: E402

BATCH = "batch_one_ver01"
PAGES = ("sn00000001_1900-01-01_ed-1_seq-1", "sn00000001_1900-01-01_ed-1_seq-2")


def names(archive):
    listing = subprocess.run(["tar", "-tjf", str(archive)], check=True, capture_output=True, text=True)
    return sorted(listing.stdout.split())


class Extract(unittest.TestCase):
    def test_a_later_call_packs_the_pages_an_earlier_one_did_not_have(self):
        with tempfile.TemporaryDirectory() as tmp:
            source, archives, work = (Path(tmp) / name for name in ("source", "archives", "work"))
            archives.mkdir()
            for page in PAGES:
                file = source / run.member(doc_id=page)
                file.parent.mkdir(parents=True)
                file.write_text("<alto/>", encoding="utf-8")
            subprocess.run(
                ["tar", "-cjf", str(archives / f"{BATCH}.tar.bz2"), "-C", str(source), "sn00000001"], check=True
            )
            small = work / "words-archives" / f"{BATCH}.tar.bz2"

            first = run.extract_one(batch=BATCH, doc_ids={PAGES[0]}, archives=archives, work=work)
            self.assertEqual(first, (BATCH, 1, 1))
            self.assertEqual(names(archive=small), [run.member(doc_id=PAGES[0])])

            second = run.extract_one(batch=BATCH, doc_ids=set(PAGES), archives=archives, work=work)
            self.assertEqual(second, (BATCH, 2, 2))
            self.assertEqual(names(archive=small), sorted(run.member(doc_id=page) for page in PAGES))

    def test_no_small_archive_is_left_when_no_page_is_found(self):
        with tempfile.TemporaryDirectory() as tmp:
            archives, work = Path(tmp) / "archives", Path(tmp) / "work"
            archives.mkdir()
            result = run.extract_one(batch=BATCH, doc_ids={PAGES[0]}, archives=archives, work=work)
            self.assertEqual(result, (BATCH, 1, 0))
            self.assertFalse((work / "words-archives" / f"{BATCH}.tar.bz2").exists())


class Gold(unittest.TestCase):
    def test_tesseract_s_file_is_the_whole_base_with_xml_added(self):
        base = Path("work") / "tess" / "page-1.part"
        self.assertEqual(run.tesseract_output(base=base), Path("work") / "tess" / "page-1.part.xml")
        self.assertNotEqual(run.tesseract_output(base=base), base.with_suffix(".xml"))


if __name__ == "__main__":
    unittest.main()
