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


    def test_a_new_selection_drops_the_earlier_one_s_archives_and_words(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            (work / "words-archives").mkdir()
            (work / "words").mkdir()
            for batch in (BATCH, "batch_two_ver01"):
                (work / "words-archives" / f"{batch}.tar.bz2").write_bytes(b"")
            (work / "words" / "part-0.parquet").write_bytes(b"")
            self.assertEqual(run.drop_stale(work=work, batches={BATCH}), ["batch_two_ver01.tar.bz2"])
            self.assertEqual([a.name for a in (work / "words-archives").iterdir()], [f"{BATCH}.tar.bz2"])
            self.assertFalse((work / "words").exists())
            # Nothing to drop in a new work directory.
            self.assertEqual(run.drop_stale(work=work / "new", batches={BATCH}), [])


class Gold(unittest.TestCase):
    def test_a_page_image_must_have_the_manifest_s_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            image = Path(tmp) / "page.jpg"
            image.write_bytes(b"the frozen page")
            frozen = run.sha256(path=image)
            run.check_image(path=image, want=frozen)
            image.write_bytes(b"another page with the same name")
            with self.assertRaises(SystemExit) as stopped:
                run.check_image(path=image, want=frozen)
            self.assertIn("page_image_sha256", str(stopped.exception))

    def test_tesseract_s_file_is_the_whole_base_with_xml_added(self):
        base = Path("work") / "tess" / "page-1.part"
        self.assertEqual(run.tesseract_output(base=base), Path("work") / "tess" / "page-1.part.xml")
        self.assertNotEqual(run.tesseract_output(base=base), base.with_suffix(".xml"))


if __name__ == "__main__":
    unittest.main()
