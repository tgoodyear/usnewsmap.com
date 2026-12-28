"""The verdicts of compare_ocr_version.py on made-up bundles."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from compare_ocr_version import compare, words  # noqa: E402
from native_test_bundle import bundle_id, convert, job_id, legacy_score, spell  # noqa: E402

WORDS = [f"word{n}" for n in range(200)]


class CompareOcrVersion(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.old = self.write("old", [WORDS, WORDS])

    def write(self, name, pages, shift=0, corrupt=False):
        """Writes one bundle's three files. `shift` moves the boxes of the first page."""
        texts, layouts, rows = b"", b"", []
        for n, page in enumerate(pages):
            text = " ".join(page).encode()
            alto = "<alto>" + "".join(f'<String CONTENT="{w}" HPOS="{i * 10 + (0 if n else shift)}" VPOS="5" WIDTH="8" HEIGHT="9"/>'
                           for i, w in enumerate(page)) + "</alto>"
            alto = alto.encode()
            rows.append({"job_id": f"{n:064d}", "outcome": "ok",
                         "text": {"offset": len(texts), "bytes": len(text)},
                         "alto": {"offset": len(layouts), "bytes": len(alto)},
                         "result": {"scan_sha256": str(n), "text_sha256": hashlib.sha256(text).hexdigest(),
                                    "alto_sha256": hashlib.sha256(alto).hexdigest(),
                                    "engine": {"version": "5.5.0"}}})
            texts, layouts = texts + text, layouts + alto
        if corrupt:
            texts = b"X" + texts[1:]
        files = [self.root / f"{name}.{kind}" for kind in ("json", "texts", "layouts")]
        files[0].write_text(json.dumps({"bundle_id": "b", "pages": rows}))
        files[1].write_bytes(texts)
        files[2].write_bytes(layouts)
        return files

    def verdict(self, *args, **kwargs):
        return compare(self.old, self.write("new", *args, **kwargs))["verdict"]

    def test_scores_are_hashed_as_the_contract_hashes_them(self):
        """The cases of `legacy_score_tests` in crates/usnm-ocr-contract/src/boinc.rs."""
        off = 0.23529411764705882
        self.assertEqual(legacy_score(off), 0.2352941176470588)
        self.assertEqual(legacy_score(-off), -0.2352941176470588)
        self.assertEqual(legacy_score(32769 / 262144), 12500381469726562 / 1e17)
        for same in (0.17192268565615462, 0.1724137931034483, 0.1, 1 / 3, 0.0, 1.0, 2.5e-9):
            self.assertEqual(legacy_score(same), same)
        self.assertIsNone(legacy_score(None))
        self.assertEqual([spell(x) for x in (2.5e-9, 1e-5, 1.0, None)], ["2.5e-9", "1e-5", "1.0", "null"])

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

    def test_a_page_twice_fails(self):
        files = self.write("new", [WORDS, WORDS, WORDS])
        doc = json.loads(files[0].read_text())
        doc["pages"][2]["job_id"] = doc["pages"][1]["job_id"]
        files[0].write_text(json.dumps(doc))
        self.assertIn("twice", " ".join(compare(self.old, files)["fail"]))

    def test_blank_pages_pass(self):
        self.old = self.write("old", [[], WORDS])
        self.assertEqual(self.verdict([[], WORDS]), "PASS")

    def test_layouts(self):
        self.assertEqual(words(b'<alto><String CONTENT="x>y" HPOS="1" VPOS="2" WIDTH="3" HEIGHT="4"/></alto>'),
                         [("x>y", (1.0, 2.0, 3.0, 4.0))])
        for bad in (b"<alto>", b'<alto><String HPOS="1"/></alto>'):
            with self.assertRaises(ValueError):
                words(bad)

    def test_native_output_is_matched_by_scan(self):
        files = self.write("new", [WORDS, WORDS])
        doc = json.loads(files[0].read_text())
        doc["bundle_id"] = "native"
        for page in doc["pages"]:
            page["job_id"] = "f" + page["job_id"][1:]
        files[0].write_text(json.dumps(doc))
        self.assertEqual(compare(self.old, files)["verdict"], "FAIL")
        self.assertEqual(compare(self.old, files, by_scan=True)["verdict"], "PASS")
        singles, texts, layouts = [], files[1].read_bytes(), files[2].read_bytes()
        for n, page in enumerate(doc["pages"]):
            one = [self.root / f"{n}.{kind}" for kind in ("json", "txt", "xml")]
            one[0].write_text(json.dumps(page["result"]))
            for path, data, at in ((one[1], texts, page["text"]), (one[2], layouts, page["alto"])):
                path.write_bytes(data[at["offset"]:at["offset"] + at["bytes"]])
            singles.append(one)
        self.assertEqual(compare(self.old, new_pages=singles)["verdict"], "PASS")
        self.assertEqual(compare(self.old, new_pages=singles[:1])["verdict"], "FAIL")
        self.assertEqual(compare(self.old, new_pages=[*singles, singles[0]])["verdict"], "FAIL")


class NativeTestBundle(unittest.TestCase):
    def test_only_the_image_and_the_ids_change(self):
        job = {"v": 1, "id": "", "message": {"page": "p", "batch": "b", "language": "eng", "reason": "r"},
               "batch_version": 1, "scan": {"sha256": "s"}, "engine": {"image": "old", "version": "5.5.0"}}
        job["id"] = job_id(job)
        bundle = {"v": 1, "id": "", "pages": [{"job": job, "offset": 0}]}
        bundle["id"] = bundle_id(bundle)
        before = json.dumps(bundle)
        after = convert(json.loads(before), "sha256:new")
        self.assertEqual(after["pages"][0]["job"]["engine"], {"image": "sha256:new", "version": "5.5.0"})
        self.assertNotEqual(after["pages"][0]["job"]["id"], job["id"])
        self.assertNotEqual(after["id"], bundle["id"])
        self.assertEqual(json.dumps(convert(after, "old")), before)
        bundle["id"] = "wrong"
        with self.assertRaises(SystemExit):
            convert(bundle, "sha256:new")


if __name__ == "__main__":
    unittest.main()
