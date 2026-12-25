"""Checks on scan_backfill.py (#2351): python3 -m unittest -v scripts/onprem/fetch/test_scan_backfill.py"""

import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("scan_backfill", os.path.join(HERE, "scan_backfill.py"))
backfill = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backfill)

DOC = "sn86063232_1915-02-20_ed-1_seq-1"
SHA = "a" * 64


class BackfillTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.stores = [
            "ocr-scans=%s/cold/ocr-scans" % self.root,
            "handoff-scans=%s/tank/handoff-scans" % self.root,
        ]
        self.lines = []

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, rel, data=b"x" * 10, meta=None, doc=DOC, batch="cohi_baldwin"):
        path = os.path.join(self.root, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        if meta is not None:
            with open(path + ".json", "w") as f:
                json.dump(meta, f)
        self.lines.append("%s\t%s\t%s" % (doc, batch, path))
        return path

    def run_backfill(self):
        listing = os.path.join(self.root, "list.tsv")
        with open(listing, "w") as f:
            f.write("\n".join(self.lines) + "\n")
        out = os.path.join(self.root, "out")
        args = ["--list", listing, "--out", out, "--threads", "2"]
        for s in self.stores:
            args += ["--store", s]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(backfill.main(args), 0)

        def rows(name):
            with open(os.path.join(out, name)) as f:
                return [line.rstrip("\n").split("\t") for line in f]
        with open(os.path.join(out, "report.json")) as f:
            report = json.load(f)
        return rows("scans.tsv"), rows("copies.tsv"), report

    def test_a_page_in_two_stores_has_one_scan_and_one_copy(self):
        meta = {"bytes": 10, "sha256": SHA, "loc_url": "https://example.org/1.jp2",
                "fetched_at": "2026-12-06T08:19:12Z", "format": "jp2"}
        self.put("tank/handoff-scans/keep/cohi_baldwin/1.jp2", meta=meta)
        self.put("cold/ocr-scans/buffer/cohi_baldwin/1.jp2", meta=meta)
        scans, copies, report = self.run_backfill()
        self.assertEqual(scans, [[DOC, "cohi_baldwin", "ocr-scans", "buffer/cohi_baldwin/1.jp2", "10", SHA,
                                  "jp2", "https://example.org/1.jp2", "2026-12-06T08:19:12Z"]])
        self.assertEqual(copies, [[DOC, "handoff-scans", "keep/cohi_baldwin/1.jp2", "10", SHA]])
        self.assertEqual((report["pages"], report["copies"]), (1, 1))

    def test_keep_comes_before_buffer_in_the_scan_pool(self):
        self.put("cold/ocr-scans/buffer/b/1.jp2", meta={"bytes": 10, "sha256": SHA})
        self.put("cold/ocr-scans/keep/b/1.jp2", meta={"bytes": 10, "sha256": SHA})
        scans, copies, _ = self.run_backfill()
        self.assertEqual(scans[0][3], "keep/b/1.jp2")
        self.assertEqual(copies[0][2], "buffer/b/1.jp2")

    def test_a_file_with_no_sidecar_is_kept_with_no_checksum(self):
        self.put("cold/ocr-scans/keep/b/1.jp2", data=b"y" * 7)
        scans, _, report = self.run_backfill()
        self.assertEqual(scans[0][4:7], ["7", r"\N", "jp2"])
        self.assertEqual(report["no_sidecar"], 1)

    def test_a_sidecar_for_other_bytes_gives_no_checksum(self):
        self.put("cold/ocr-scans/keep/b/1.jp2", data=b"y" * 7, meta={"bytes": 99, "sha256": SHA})
        scans, _, _ = self.run_backfill()
        self.assertEqual(scans[0][4:6], ["7", r"\N"])

    def test_a_sidecar_with_a_malformed_format_keeps_the_file(self):
        for bad in ([], {}, 7):
            with self.subTest(format=bad):
                self.lines = []
                self.put("cold/ocr-scans/keep/b/1.jp2", meta={"bytes": 10, "sha256": SHA, "format": bad})
                scans, _, _ = self.run_backfill()
                self.assertEqual(scans[0][4:7], ["10", SHA, "jp2"])

    def test_a_bad_fetch_time_is_dropped_and_the_file_kept(self):
        for bad in ("not-a-date", "2026-13-40T99:00:00Z", "2026-12-06T08:19:12", 7):
            with self.subTest(fetched_at=bad):
                self.lines = []
                self.put("cold/ocr-scans/keep/b/1.jp2", meta={"bytes": 10, "sha256": SHA, "fetched_at": bad})
                scans, _, _ = self.run_backfill()
                self.assertEqual(scans[0][4:9], ["10", SHA, "jp2", r"\N", r"\N"])

    def test_more_files_than_one_batch_are_all_read(self):
        old = backfill.BATCH_SIZE
        backfill.BATCH_SIZE = 2
        self.addCleanup(setattr, backfill, "BATCH_SIZE", old)
        for n in range(1, 6):
            self.put("cold/ocr-scans/keep/b/%d.jp2" % n, doc=DOC.replace("seq-1", "seq-%d" % n))
        scans, _, report = self.run_backfill()
        self.assertEqual(len(scans), 5)
        self.assertEqual(report["pages"], 5)

    def test_differing_sidecar_checksums_are_counted(self):
        self.put("cold/ocr-scans/keep/b/1.jp2", meta={"bytes": 10, "sha256": SHA})
        self.put("tank/handoff-scans/keep/b/1.jp2", meta={"bytes": 10, "sha256": "b" * 64})
        _, copies, report = self.run_backfill()
        self.assertEqual(len(copies), 1)
        self.assertEqual(report["sidecar_sha_differs"], 1)

    def test_a_checksum_or_time_with_a_trailing_newline_is_dropped(self):
        # Python's $ matches before a final newline; Postgres's CHECK would refuse the row.
        self.put("cold/ocr-scans/keep/b/1.jp2",
                 meta={"bytes": 10, "sha256": SHA + "\n", "fetched_at": "2026-12-06T08:19:12Z\n"})
        scans, _, report = self.run_backfill()
        self.assertEqual(scans[0][4:9], ["10", r"\N", "jp2", r"\N", r"\N"])
        self.assertEqual(report["no_sidecar"], 1)

    def test_a_copy_with_no_checksum_is_counted(self):
        self.put("cold/ocr-scans/keep/b/1.jp2", meta={"bytes": 10, "sha256": SHA})
        self.put("tank/handoff-scans/keep/b/1.jp2")
        _, copies, report = self.run_backfill()
        self.assertEqual(copies[0][4], r"\N")
        self.assertEqual((report["no_sidecar"], report["copy_no_sidecar"]), (0, 1))

    def test_bad_lines_missing_files_and_unknown_stores_are_counted_not_loaded(self):
        self.put("cold/ocr-scans/keep/b/1.jp2")
        self.lines += [
            "not-a-doc\tb\t%s/cold/ocr-scans/keep/b/2.jp2" % self.root,
            "%s\tb\t/elsewhere/2.jp2" % DOC.replace("seq-1", "seq-2"),
            "%s\tb\t%s/cold/ocr-scans/keep/b/gone.jp2" % (DOC.replace("seq-1", "seq-3"), self.root),
            "%s\tb\t%s/cold/ocr-scans/keep/../b/1.jp2" % (DOC, self.root),
        ]
        scans, _, report = self.run_backfill()
        self.assertEqual(len(scans), 1)
        self.assertEqual((report["bad_line"], report["no_store"], report["missing_file"]), (1, 2, 1))

    def test_an_empty_file_is_counted_and_a_nonempty_copy_becomes_the_scan(self):
        self.put("cold/ocr-scans/keep/b/1.jp2", data=b"")
        self.put("tank/handoff-scans/keep/b/1.jp2")
        self.put("cold/ocr-scans/keep/b/2.jp2", data=b"", doc=DOC.replace("seq-1", "seq-2"))
        scans, copies, report = self.run_backfill()
        self.assertEqual([(r[0], r[2], r[4]) for r in scans], [(DOC, "handoff-scans", "10")])
        self.assertEqual(copies, [])
        self.assertEqual(report["empty_file"], 2)

    def test_the_same_file_listed_twice_is_not_its_own_copy(self):
        self.put("cold/ocr-scans/keep/b/1.jp2")
        self.lines.append(self.lines[0])
        _, copies, _ = self.run_backfill()
        self.assertEqual(copies, [])

    def test_a_hard_link_to_the_scan_is_counted_and_not_a_copy(self):
        meta = {"bytes": 10, "sha256": SHA}
        buffer = self.put("cold/ocr-scans/buffer/b/1.jp2", meta=meta)
        keep = self.put("cold/ocr-scans/keep/b/1.jp2", meta=meta)
        os.remove(keep)
        os.link(buffer, keep)
        # The same bytes in a file of their own are still a copy.
        self.put("tank/handoff-scans/keep/b/1.jp2", meta=meta)
        scans, copies, report = self.run_backfill()
        self.assertEqual([(r[2], r[3]) for r in scans], [("ocr-scans", "keep/b/1.jp2")])
        self.assertEqual([(r[1], r[2]) for r in copies], [("handoff-scans", "keep/b/1.jp2")])
        self.assertEqual((report["hard_link"], report["copies"]), (1, 1))

    def test_a_store_must_be_named_and_absolute(self):
        for bad in ["ocr-scans", "Bad=/x", "ocr-scans=relative"]:
            with self.subTest(bad=bad):
                with self.assertRaises(Exception):
                    backfill.parse_store(bad)


if __name__ == "__main__":
    unittest.main()
