"""The verdicts of compare_ocr_version.py on made-up bundles."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from compare_ocr_version import compare  # noqa: E402

IMAGE = "sha256:" + "a" * 64
WORDS = [f"word{n}" for n in range(200)]


class CompareOcrVersion(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.old = self.write("old", [WORDS, WORDS])

    def write(self, name, pages, shift=0, image=IMAGE, corrupt=False):
        """Writes one bundle's three files. `shift` moves the boxes of the first page."""
        texts, layouts, rows = b"", b"", []
        for n, page in enumerate(pages):
            text = " ".join(page).encode()
            alto = "".join(f'<String CONTENT="{w}" HPOS="{i * 10 + (0 if n else shift)}" VPOS="5" WIDTH="8" HEIGHT="9"/>'
                           for i, w in enumerate(page)).encode()
            rows.append({"job_id": f"{n:064d}", "outcome": "ok",
                         "text": {"offset": len(texts), "bytes": len(text)},
                         "alto": {"offset": len(layouts), "bytes": len(alto)},
                         "result": {"scan_sha256": str(n), "text_sha256": hashlib.sha256(text).hexdigest(),
                                    "alto_sha256": hashlib.sha256(alto).hexdigest(),
                                    "engine": {"version": "5.5.0", "image": image}}})
            texts, layouts = texts + text, layouts + alto
        if corrupt:
            texts = b"X" + texts[1:]
        files = [self.root / f"{name}.{kind}" for kind in ("json", "texts", "layouts")]
        files[0].write_text(json.dumps({"bundle_id": "b", "pages": rows}))
        files[1].write_bytes(texts)
        files[2].write_bytes(layouts)
        return files

    def verdict(self, *args, **kwargs):
        return compare(self.old, self.write("new", *args, **kwargs), IMAGE)["verdict"]

    def test_the_same_output_passes(self):
        self.assertEqual(self.verdict([WORDS, WORDS]), "PASS")

    def test_one_changed_word_passes(self):
        self.assertEqual(self.verdict([["wurd0", *WORDS[1:]], WORDS]), "PASS")

    def test_moved_boxes_need_a_person(self):
        self.assertEqual(self.verdict([WORDS, WORDS], shift=9), "REVIEW")

    def test_failures(self):
        self.assertEqual(self.verdict([WORDS]), "FAIL")
        self.assertEqual(self.verdict([WORDS[:100], WORDS]), "FAIL")
        self.assertEqual(self.verdict([WORDS, WORDS], corrupt=True), "FAIL")
        self.assertEqual(self.verdict([WORDS, WORDS], image="sha256:" + "b" * 64), "FAIL")


if __name__ == "__main__":
    unittest.main()
