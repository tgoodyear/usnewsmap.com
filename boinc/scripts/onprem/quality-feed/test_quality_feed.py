"""Tests for the on-prem quality feeder (#962), with no network or production state."""
import contextlib
from concurrent.futures import ThreadPoolExecutor
import fcntl
import hashlib
import importlib.util
import io
import json
import os
import sqlite3
import struct
import sys
import tempfile
import threading
import types
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


feed = load("quality_feed", "quality_feed.py")
receive = load("quality_receive", "quality_receive.py")
loader = load("quality_load", "../../../../scripts/onprem/quality/load.py")


class FeedTest(unittest.TestCase):
    def test_scan_path_follows_the_keep_layout(self):
        row = {"doc_id": "sn88084068_1917-11-01_ed-1_seq-12", "batch": "arhi_cosmic", "format": "jp2"}
        self.assertEqual(feed.scan_path(row), "keep/arhi_cosmic/sn88084068/1917-11-01/1/12.jp2")
        row.pop("format")
        self.assertTrue(feed.scan_path(row).endswith("/12.jpg"))

    def test_sample_row_matches_the_runner(self):
        p = {"batch": "rp_barbeddevil", "batch_version": 2, "damage_rate": 0.62, "date": "1894-08-01",
             "doc_id": "sn92063918_1894-08-01_ed-1_seq-2", "lang": "spa"}
        r = feed.sample_row(p)
        self.assertEqual((r["damage"], r["decade"], r["prefix"], r["year"]), ("high", 1890, "rp", 1894))
        p["damage_rate"] = None
        self.assertEqual(feed.sample_row(p)["damage_rate"], 0.15)

    def test_languages_and_readers(self):
        self.assertEqual(feed.lang_of("ger"), "deu")
        self.assertEqual(feed.lang_of("xxx"), "eng")
        self.assertEqual(feed.reader_name("surya 0.17", ""), "ours-surya")
        self.assertEqual(feed.reader_name("tesseract 5.5", "ocr-out"), "ours-tesseract")

    def test_empty_alto_carries_the_page_size(self):
        self.assertIn(b'WIDTH="4952" HEIGHT="6341"', feed.empty_alto(4952, 6341))

    def test_text_is_cleaned_and_capped(self):
        self.assertEqual(feed.normalize_text("a\x00b\nc"), "ab\nc")
        self.assertEqual(len(feed.normalize_text("x" * 600_000).encode()), 500_000)

    def test_chunk_is_written_with_sums_and_ready_last(self):
        with tempfile.TemporaryDirectory() as d:
            p = {"batch": "b", "batch_version": 1, "damage_rate": 0.3, "date": "1900-01-01",
                 "doc_id": "sn1_1900-01-01_ed-1_seq-1", "lang": "eng",
                 "bytes": 6, "sha256": hashlib.sha256(b"source").hexdigest()}
            texts = {"page": None, "readers": [{"name": "loc-hist", "text": "x"}]}
            feed.write_chunk(d, "c00001", [p], {p["doc_id"]: (b"jpg", b"<alto/>", texts, None)})
            c = Path(d, "c00001")
            self.assertEqual(c.joinpath("READY").read_text(), "1\n")
            self.assertEqual(feed.pending_chunks(d), [str(c)])
            sums = c.joinpath("SHA256SUMS").read_text().split("\n")
            self.assertIn(f"scans/{p['doc_id']}.jpg", " ".join(sums))
            receipt = json.loads(c.joinpath("texts", p["doc_id"] + ".image-provenance.json").read_text())
            self.assertEqual(receipt["source"]["sha256"], p["sha256"])
            self.assertEqual(receipt["jpeg"]["sha256"], hashlib.sha256(b"jpg").hexdigest())
            self.assertIn(f"texts/{p['doc_id']}.image-provenance.json", " ".join(sums))
            # The receiver accepts it.
            share = Path(d, "share")
            inc = share / "quality" / "v1-test" / "incoming"
            inc.mkdir(parents=True)
            os.rename(c, inc / "c00001")
            (share / "quality" / "v1-wave9").mkdir()
            (share / "quality" / "v1-wave9" / "places.txt").write_text("Albany\n")
            buf = io.StringIO()
            with mock.patch.object(receive.os, "lchown"), contextlib.redirect_stdout(buf):
                receive.main(["--campaign", "v1-test", "--chunk", "c00001", "--share", str(share)])
            self.assertEqual(buf.getvalue().split("\t")[1:], ["eng", "1\n"])
            self.assertTrue((share / "quality" / "v1-test" / "scans" / f"{p['doc_id']}.jpg").exists())

    def test_receiver_refuses_a_page_without_its_scan(self):
        with tempfile.TemporaryDirectory() as d:
            inc = Path(d, "quality", "v1-test", "incoming", "c00001")
            (inc / "scans").mkdir(parents=True)
            (inc / "texts").mkdir()
            (inc / "READY").write_text("1\n")
            (inc / "sample.jsonl").write_text(json.dumps({"doc_id": "sn1_1900-01-01_ed-1_seq-1"}) + "\n")
            (inc / "SHA256SUMS").write_text("")
            with self.assertRaises(SystemExit) as e:
                receive.main(["--campaign", "v1-test", "--chunk", "c00001", "--share", d])
            self.assertIn("would ask LoC", str(e.exception))


    def test_after_submit_frees_copies_once_every_bundle_is_submitted(self):
        with tempfile.TemporaryDirectory() as d:
            camp = Path(d, "quality", "v1-test")
            doc = "sn1_1900-01-01_ed-1_seq-1"
            inc = camp / "incoming" / "c00001"
            inc.mkdir(parents=True)
            (inc / "sample.jsonl").write_text(json.dumps({"doc_id": doc}) + "\n")
            for rel in (f"scans/{doc}.jpg", f"texts/{doc}.json", f"pages/{doc}/page.jpg", f"pages/{doc}/quality.json",
                        f"units/bundle-00001-{doc}/page.jpg"):
                (camp / rel).parent.mkdir(parents=True, exist_ok=True)
                (camp / rel).write_text("x")
            (camp / f"units/bundle-00001-{doc}/quality.json").write_text(
                json.dumps({"doc_id": doc, "pages": [{"doc_id": doc}]}))
            args = ["--campaign", "v1-test", "--chunk", "c00001", "--share", d, "--after-submit"]
            with self.assertRaises(SystemExit):
                receive.main(args)
            (camp / f"units/bundle-00001-{doc}/submitted").write_text("wu\n")
            with contextlib.redirect_stdout(io.StringIO()):
                receive.main(args)
            self.assertFalse((camp / f"scans/{doc}.jpg").exists())
            self.assertFalse((camp / f"pages/{doc}/page.jpg").exists())
            self.assertTrue((camp / f"pages/{doc}/quality.json").exists())
            self.assertTrue((camp / f"units/bundle-00001-{doc}/page.jpg").exists())
            self.assertFalse(inc.exists())

    def test_after_submit_skips_a_partial_bundle_and_keeps_the_next_chunks_pages(self):
        with tempfile.TemporaryDirectory() as d:
            camp = Path(d, "quality", "v1-test")
            doc, shared = "sn1_1900-01-01_ed-1_seq-1", "sn1_1900-01-01_ed-1_seq-2"
            inc = camp / "incoming" / "c00001"
            ahead = camp / "incoming" / "c00002"
            for chunk, docs in ((inc, (doc, shared)), (ahead, (shared,))):
                chunk.mkdir(parents=True)
                (chunk / "sample.jsonl").write_text("".join(json.dumps({"doc_id": x}) + "\n" for x in docs))
            for rel in (f"scans/{doc}.jpg", f"scans/{shared}.jpg", f"texts/{shared}.json",
                        f"units/bundle-00001-{doc}/submitted",
                        # A crash stopped packing before quality.json: the next stage packs again.
                        f"units/bundle-00002-{doc}/page.jpg"):
                (camp / rel).parent.mkdir(parents=True, exist_ok=True)
                (camp / rel).write_text("x")
            (camp / f"units/bundle-00001-{doc}/quality.json").write_text(
                json.dumps({"doc_id": doc, "pages": [{"doc_id": doc}, {"doc_id": shared}]}))
            with contextlib.redirect_stdout(io.StringIO()):
                receive.main(["--campaign", "v1-test", "--chunk", "c00001", "--share", d, "--after-submit"])
            self.assertFalse((camp / f"scans/{doc}.jpg").exists())
            # The chunk received ahead holds it too: its stage must find it here, not at LoC.
            self.assertTrue((camp / f"scans/{shared}.jpg").exists())
            self.assertTrue((camp / f"texts/{shared}.json").exists())
            self.assertFalse(inc.exists())
            self.assertTrue(ahead.exists())

    def test_after_submit_frees_nothing_while_a_page_is_in_no_submitted_unit(self):
        with tempfile.TemporaryDirectory() as d:
            camp = Path(d, "quality", "v1-test")
            doc, older, gone = "sn1_1900-01-01_ed-1_seq-1", "sn1_1899-01-01_ed-1_seq-1", "sn1_1900-01-01_ed-1_seq-2"
            inc = camp / "incoming" / "c00002"
            inc.mkdir(parents=True)
            (inc / "sample.jsonl").write_text("".join(json.dumps({"doc_id": x}) + "\n" for x in (doc, gone)))
            # An older chunk's bundle is submitted; this chunk's lost its quality.json after staging.
            old = camp / f"units/bundle-00001-{older}"
            old.mkdir(parents=True)
            (old / "quality.json").write_text(json.dumps({"doc_id": older, "pages": [{"doc_id": older}]}))
            (old / "submitted").write_text("wu\n")
            (camp / f"units/bundle-00002-{doc}").mkdir(parents=True)
            (camp / f"scans/{doc}.jpg").parent.mkdir(parents=True)
            (camp / f"scans/{doc}.jpg").write_text("x")
            (camp / f"pages/{gone}").mkdir(parents=True)
            (camp / f"pages/{gone}/missing").write_text("LoC has no such page\n")
            with self.assertRaises(SystemExit) as e:
                receive.main(["--campaign", "v1-test", "--chunk", "c00002", "--share", d, "--after-submit"])
            self.assertIn("in no submitted unit", str(e.exception))
            self.assertTrue((camp / f"scans/{doc}.jpg").exists())
            self.assertTrue(inc.exists())

    def test_after_submit_ignores_another_chunks_damaged_unit_but_not_its_own(self):
        doc, second, other = (f"sn1_1900-01-01_ed-1_seq-{n}" for n in (1, 2, 3))
        bundle = f"bundle-00002-{other}"
        cases = {
            # Single-page units, and a bundle named after another sample's page: found past the
            # damaged one, which is some other chunk's.
            "single pages": ([(doc, [doc], True), (second, [second], True), (bundle, None, False)], None),
            "named for another": ([(f"bundle-00003-{other}", [other, doc, second], True),
                                   (bundle, None, False), (f"bundle-00004-{other}", "[]", True)], None),
            "ids that are no strings": ([(doc, [doc], True), (second, [second], True),
                                         (bundle, '{"doc_id": ["a"], "pages": []}', False),
                                         (f"bundle-00005-{other}", '{"doc_id": "x", "pages": [{"doc_id": {}}]}', True)],
                                        None),
            # Nothing is freed while a damaged unit may hold one of the chunk's pages.
            "a page in no readable unit": ([(doc, [doc], True), (bundle, None, True)], "in no submitted unit"),
            "its own, damaged": ([(f"bundle-00001-{doc}", [doc, second], True), (f"bundle-00005-{second}", None, False)],
                                 "no submitted marker"),
            # Exit code 3 says another chunk's bundle holds it, so the shipper tries again later.
            "another's, not submitted": ([(doc, [doc], True), (second, [second], True), (bundle, [other, doc], False)],
                                         "3"),
            # Also when this chunk's own bundles already cover every page.
            "covered, and another's not submitted": ([(f"bundle-00001-{doc}", [doc, second], True),
                                                      (bundle, [other, doc], False)], "3"),
        }
        for name, (units, error) in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as d:
                camp = Path(d, "quality", "v1-test")
                inc = camp / "incoming" / "c00001"
                inc.mkdir(parents=True)
                (inc / "sample.jsonl").write_text("".join(json.dumps({"doc_id": x}) + "\n" for x in (doc, second)))
                for unit, holds, submitted in units:
                    (camp / "units" / unit).mkdir(parents=True)
                    (camp / "units" / unit / "quality.json").write_text(
                        json.dumps({"doc_id": holds[0], "pages": [{"doc_id": x} for x in holds]})
                        if isinstance(holds, list) else holds or '{"doc_i')
                    if submitted:
                        (camp / "units" / unit / "submitted").write_text("wu\n")
                args = ["--campaign", "v1-test", "--chunk", "c00001", "--share", d, "--after-submit"]
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as err:
                    if error == "3":
                        with self.assertRaises(SystemExit) as e:
                            receive.main(args)
                        self.assertEqual(e.exception.code, 3)
                        self.assertIn("no submitted marker", err.getvalue())
                    elif error:
                        with self.assertRaises(SystemExit) as e:
                            receive.main(args)
                        self.assertIn(error, str(e.exception))
                    else:
                        receive.main(args)
                self.assertEqual(inc.exists(), bool(error))

    def test_after_submit_keeps_the_copies_a_damaged_unsubmitted_unit_may_need(self):
        doc, other = "sn1_1900-01-01_ed-1_seq-1", "sn1_1900-01-01_ed-1_seq-3"
        for broken in ('{"doc_i', "[]", '{"doc_id": ["a"], "pages": []}'):
            for submitted in (False, True):
                with self.subTest(broken=broken, submitted=submitted), tempfile.TemporaryDirectory() as d:
                    camp = Path(d, "quality", "v1-test")
                    inc = camp / "incoming" / "c00001"
                    inc.mkdir(parents=True)
                    (inc / "sample.jsonl").write_text(json.dumps({"doc_id": doc}) + "\n")
                    copies = [camp / rel for rel in (
                        f"scans/{doc}.jpg", f"scans/{doc}.xml", f"texts/{doc}.json", f"texts/{doc}.ours.xml",
                        f"pages/{doc}/page.jpg", f"pages/{doc}/loc.xml", f"pages/{doc}/texts.json")]
                    good, bad = camp / f"units/bundle-00001-{doc}", camp / f"units/bundle-00002-{other}"
                    for p in (*copies, good / "submitted", bad / ("submitted" if submitted else "page.jpg")):
                        p.parent.mkdir(parents=True, exist_ok=True)
                        p.write_text("x")
                    (good / "quality.json").write_text(json.dumps({"doc_id": doc, "pages": []}))
                    (bad / "quality.json").write_text(broken)
                    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                        receive.main(["--campaign", "v1-test", "--chunk", "c00001", "--share", d, "--after-submit"])
                    # BOINC has a submitted unit's files, so only one still to go out keeps them.
                    self.assertEqual([p.exists() for p in copies], [not submitted] * len(copies))
                    self.assertFalse(inc.exists())

    def test_after_submit_with_a_cut_short_neighbour_keeps_its_copies_and_finishes(self):
        with tempfile.TemporaryDirectory() as d:
            camp = Path(d, "quality", "v1-test")
            doc = "sn1_1900-01-01_ed-1_seq-1"
            inc = camp / "incoming" / "c00001"
            ahead = camp / "incoming" / "c00002"
            inc.mkdir(parents=True)
            ahead.mkdir(parents=True)
            (inc / "sample.jsonl").write_text(json.dumps({"doc_id": doc}) + "\n")
            (ahead / "sample.jsonl").write_text('{"doc_i')
            for rel in (f"scans/{doc}.jpg", f"units/bundle-00001-{doc}/submitted"):
                (camp / rel).parent.mkdir(parents=True, exist_ok=True)
                (camp / rel).write_text("x")
            (camp / f"units/bundle-00001-{doc}/quality.json").write_text(json.dumps({"doc_id": doc, "pages": []}))
            with contextlib.redirect_stdout(io.StringIO()):
                receive.main(["--campaign", "v1-test", "--chunk", "c00001", "--share", d, "--after-submit"])
            self.assertTrue((camp / f"scans/{doc}.jpg").exists())
            self.assertFalse(inc.exists())


@unittest.skipUnless(importlib.util.find_spec("PIL"), "Pillow required for scan decoder tests")
class DecodeQuarantineTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.state = self.root / "state" / "qwen-test"
        (self.root / "curated" / "pages").mkdir(parents=True)

    @staticmethod
    def image(fmt="JPEG", value=128):
        from PIL import Image

        output = io.BytesIO()
        Image.new("L", (64, 64), value).save(output, fmt)
        return output.getvalue()

    @staticmethod
    def page(seq, raw, ext="jpg"):
        doc = f"sn1_1900-01-02_ed-1_seq-{seq}"
        return {"doc_id": doc, "batch": "xx_test", "batch_version": 1, "lccn": "sn1",
                "date": "1900-01-02", "edition": 1, "seq": seq, "lang": "rus",
                "damage_rate": 0.8, "scan": f"buffer/xx_test/sn1/1900-01-02/1/{seq}.{ext}",
                "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}

    def texts(self):
        texts = mock.Mock()
        texts.loc.side_effect = lambda batch, version, docs: ({doc: "LoC text" for doc in docs}, True)
        texts.american_stories.return_value = {}
        texts.ours.return_value = {}
        texts.ours_alto.return_value = None
        return texts

    def args(self, pages):
        pages_file = self.root / "pages.jsonl"
        pages_file.write_text("".join(json.dumps(page) + "\n" for page in pages))
        return types.SimpleNamespace(campaign="qwen-test", curated=str(self.root / "curated"),
                                     state=str(self.root / "state"), outbox=str(self.root / "outbox"),
                                     pages=str(pages_file), scan_server="http://scan", chunk_pages=2,
                                     max_pending=4, workers=1, once=True, alto_cache=None,
                                     quarantine_decode=True)

    def follow_argv(self):
        return ["follow", "--campaign", "cpu-test", "--curated", str(self.root / "curated"),
                "--scan-server", "http://scan", "--outbox", str(self.root / "outbox"),
                "--state", str(self.root / "state"), "--staged-dsn", "test",
                "--chunk-pages", "1", "--max-pending", "1", "--workers", "1",
                "--once", "--quarantine-decode"]

    def test_a_large_jp2_is_halved_unless_full_res(self):
        # #968 A/B (26 Nov 2026): VLM campaigns read full-resolution crops; the default stays
        # the half-size decode every earlier campaign staged.
        from PIL import Image, features

        if not features.check_codec("jpg_2000"):
            self.skipTest("no JPEG 2000 codec")
        buf = io.BytesIO()
        Image.new("L", (4200, 40), 128).save(buf, "JPEG2000")
        raw = buf.getvalue()
        _, half = feed.page_jpeg(raw, True)
        _, full = feed.page_jpeg(raw, True, full_res=True)
        self.assertEqual(half, (2100, 20))
        self.assertEqual(full, (4200, 40))
        # A JP2 at or under 4,000 px is decoded at full size either way.
        small = io.BytesIO()
        Image.new("L", (300, 40), 128).save(small, "JPEG2000")
        self.assertEqual(feed.page_jpeg(small.getvalue(), True)[1], (300, 40))

    def test_real_truncated_jpeg_and_jp2_fail_decode_including_jpeg_passthrough(self):
        from PIL import features

        for fmt, is_jp2 in (("JPEG", False), ("JPEG2000", True)):
            if is_jp2 and not features.check_codec("jpg_2000"):
                continue
            with self.subTest(format=fmt):
                raw = self.image(fmt)
                jpg, size = feed.page_jpeg(raw, is_jp2)
                self.assertEqual(size, (64, 64))
                if not is_jp2:
                    self.assertEqual(jpg, raw)
                with self.assertRaises(feed.ScanDecodeError) as error:
                    feed.page_jpeg(raw[:-2], is_jp2)
                self.assertEqual(error.exception.original_type, "OSError")
                self.assertIn("truncated" if not is_jp2 else "broken data stream", str(error.exception))

    def test_real_jp2s_pass_the_completeness_check_and_flagged_cuts_do_not_decode(self):
        from PIL import Image, features

        if not features.check_codec("jpg_2000"):
            self.skipTest("Pillow's JPEG2000 codec is required")
        image = Image.effect_noise((96, 64), 40).convert("L")
        for options in ({}, {"tile_size": (32, 32)},
                        {"quality_mode": "rates", "quality_layers": [40, 10], "progression": "RLCP"}):
            output = io.BytesIO()
            image.save(output, "JPEG2000", **options)
            raw = output.getvalue()
            start, _ = feed.jp2_codestream(raw)
            # LoC's truncated scans have a 'jp2c' box that runs to the end of the file.
            to_end = raw[:start - 8] + struct.pack(">I", 0) + raw[start - 4:]
            with self.subTest(options=options):
                self.assertIsNone(feed.jp2_truncation(raw))
                self.assertIsNone(feed.jp2_truncation(to_end))
                for cut in sorted({1, 2, 3, 17, len(raw) // 4, len(raw) // 2, len(raw) - start}):
                    for short in (raw[:-cut], to_end[:-cut]):
                        self.assertIsNotNone(feed.jp2_truncation(short), cut)
                        with self.assertRaises(Exception):
                            feed.page_jpeg(short, True)

    def test_missing_codec_and_indexed_format_disagreement_are_not_decode_quarantines(self):
        from PIL import features

        raw = self.image()
        with mock.patch.object(features, "check_codec", return_value=False), \
                self.assertRaisesRegex(RuntimeError, "decoder is unavailable"):
            feed.page_jpeg(raw, False)
        if features.check_codec("jpg_2000"):
            with self.assertRaisesRegex(ValueError, "format differs"):
                feed.page_jpeg(raw, True)
        with self.assertRaises(feed.ScanDecodeError) as error:
            feed.page_jpeg(b"not an image", False)
        self.assertEqual(error.exception.original_type, "UnidentifiedImageError")
        unknown = OSError("decoder resource unavailable")
        with self.assertRaises(OSError) as error:
            feed.raise_decode_error(unknown, "jpg")
        self.assertIs(error.exception, unknown)

    def test_hash_mismatch_is_retried_before_attempting_to_decode(self):
        page = self.page(1, self.image())
        self.state.mkdir(parents=True)
        camp = self.root / "campaign"
        camp.mkdir()
        args = types.SimpleNamespace(workers=1, scan_server="http://scan", alto_cache=None,
                                     quarantine_decode=True)
        with mock.patch.object(feed.urllib.request, "urlopen", side_effect=lambda *a, **k: io.BytesIO(b"bad")), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            for _ in range(3):
                self.assertEqual(feed.process_chunk(args, self.texts(), [page], str(camp), str(self.state), 1,
                                                    str(self.state / "done.txt"), str(self.state / "skipped.txt")),
                                 (0, 1, 1))
        self.assertIn("scan doesn't match its index line", output.getvalue())
        self.assertEqual(feed.scan_quarantine.quarantined(self.state), [])
        self.assertEqual(feed.scan_quarantine.retryable_ids(self.state), {feed.scan_quarantine.source_id(page)})

    def test_known_decode_failure_is_quarantined_after_three_runs_and_changed_bytes_can_prepare(self):
        from PIL import __version__ as pillow_version

        good_raw, bad_raw = self.image(value=40), self.image(value=128)[:-2]
        good, bad = self.page(1, good_raw), self.page(2, bad_raw)
        args = self.args([good, bad])
        scans = {good["scan"]: good_raw, bad["scan"]: bad_raw}
        calls = []

        def fetch(request, timeout):
            path = request.full_url.split("/scans/", 1)[1]
            calls.append(path)
            return io.BytesIO(scans[path])

        with mock.patch.object(feed, "Texts", return_value=self.texts()), \
                mock.patch.object(feed.urllib.request, "urlopen", side_effect=fetch), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            for attempt in range(2):
                with self.assertRaises(SystemExit) as error:
                    feed.cmd_run(args)
                self.assertEqual(error.exception.code, 1)
            feed.cmd_run(args)
            self.assertIn("scan quarantined; operator review required", output.getvalue())
            before = len(calls)
            feed.cmd_run(args)
            self.assertEqual(len(calls), before)
            replacement = self.image(value=200)
            scans[bad["scan"]] = replacement
            bad = self.page(2, replacement)
            Path(args.pages).write_text(json.dumps(bad) + "\n")
            feed.cmd_run(args)

        records = feed.scan_quarantine.quarantined(self.state)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["attempts"], 3)
        self.assertEqual(records[0]["refetch_state"], "manual_review")
        self.assertEqual(records[0]["source"]["sha256"], hashlib.sha256(bad_raw).hexdigest())
        self.assertEqual(records[0]["decoder"]["pillow"], pillow_version)
        self.assertFalse((self.state / "skipped.txt").exists())
        self.assertEqual(feed.read_lines(self.state / "done.txt"), {good["doc_id"], bad["doc_id"]})
        self.assertTrue((self.root / "outbox/qwen-test/c00001/READY").exists())
        self.assertTrue((self.root / "outbox/qwen-test/c00002/READY").exists())

    def test_network_integrity_and_unknown_decoder_errors_remain_retryable(self):
        page = self.page(1, self.image())
        self.state.mkdir(parents=True)
        camp = self.root / "campaign"
        camp.mkdir()
        args = types.SimpleNamespace(workers=1, scan_server="http://scan", alto_cache=None,
                                     quarantine_decode=True)
        for error in (urllib.error.URLError("timeout"), ValueError("scan doesn't match its index line"),
                      OSError("decoder resource unavailable"), RuntimeError("decoder is unavailable")):
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(feed, "prepare_page", side_effect=error), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                for _ in range(3):
                    self.assertEqual(feed.process_chunk(args, self.texts(), [page], str(camp), str(self.state), 1,
                                                        str(self.state / "done.txt"),
                                                        str(self.state / "skipped.txt")), (0, 1, 1))
                self.assertIn("page failed; will retry", output.getvalue())
        self.assertEqual(feed.scan_quarantine.quarantined(self.state), [])
        self.assertEqual(feed.scan_quarantine.retryable_ids(self.state), {feed.scan_quarantine.source_id(page)})
        with sqlite3.connect(self.state / feed.scan_quarantine.DB_NAME) as connection:
            self.assertEqual(connection.execute("SELECT attempts FROM failures").fetchone()[0], 0)
        self.assertFalse((self.state / "skipped.txt").exists())

    def test_a_successful_decode_resets_previous_attempts(self):
        page = self.page(1, self.image())
        error = feed.ScanDecodeError(OSError("image file is truncated"), "jpg")
        quarantine = feed.scan_quarantine
        self.assertEqual(quarantine.record_failure(self.state, page, error, error.decoder), 1)
        self.assertEqual(quarantine.record_failure(self.state, page, error, error.decoder), 2)
        quarantine.record_success(self.state, page)
        self.assertEqual(quarantine.record_failure(self.state, page, error, error.decoder), 1)
        self.assertEqual(quarantine.quarantined(self.state), [])
        quarantine.record_retryable(self.state, page, urllib.error.URLError("timeout"))
        quarantine.record_success(self.state, page)
        self.assertEqual(quarantine.retryable_ids(self.state), set())

    def test_transient_failure_does_not_increment_or_erase_decoder_failures(self):
        page = self.page(1, self.image())
        error = feed.ScanDecodeError(OSError("image file is truncated"), "jpg")
        quarantine = feed.scan_quarantine
        quarantine.record_failure(self.state, page, error, error.decoder)
        quarantine.record_failure(self.state, page, error, error.decoder)
        quarantine.record_retryable(self.state, page, urllib.error.URLError("timeout"))
        self.assertEqual(quarantine.retryable_ids(self.state), {quarantine.source_id(page)})
        self.assertEqual(quarantine.record_failure(self.state, page, error, error.decoder), 3)
        self.assertEqual(quarantine.retryable_ids(self.state), set())

    def test_concurrent_decoder_failures_are_counted_without_lost_updates(self):
        page = self.page(1, self.image()[:-2])
        error = feed.ScanDecodeError(OSError("image file is truncated"), "jpg")
        with ThreadPoolExecutor(max_workers=6) as executor:
            attempts = list(executor.map(
                lambda _: feed.scan_quarantine.record_failure(self.state, page, error, error.decoder), range(6)))
        self.assertEqual(sorted(attempts), list(range(1, 7)))
        self.assertEqual(feed.scan_quarantine.quarantined(self.state)[0]["attempts"], 6)

    def test_late_transient_failure_preserves_quarantine_evidence(self):
        page = self.page(1, self.image()[:-2])
        error = feed.ScanDecodeError(OSError("image file is truncated"), "jpg")
        for _ in range(3):
            feed.scan_quarantine.record_failure(self.state, page, error, error.decoder)
        before = feed.scan_quarantine.quarantined(self.state)[0]
        feed.scan_quarantine.record_retryable(self.state, page, urllib.error.URLError("timeout"))
        after = feed.scan_quarantine.quarantined(self.state)[0]
        self.assertEqual(after, before)

    def test_unreadable_or_corrupt_quarantine_state_is_not_silently_ignored(self):
        with mock.patch.object(Path, "stat", side_effect=PermissionError("state inaccessible")), \
                self.assertRaisesRegex(PermissionError, "state inaccessible"):
            feed.scan_quarantine.quarantined(self.state)
        self.state.mkdir(parents=True)
        (self.state / feed.scan_quarantine.DB_NAME).write_bytes(b"not a database")
        with self.assertRaises(sqlite3.DatabaseError):
            feed.scan_quarantine.quarantined(self.state)

    def test_inconsistent_retry_state_fails_closed(self):
        page = self.page(1, self.image())
        feed.scan_quarantine.record_retryable(self.state, page, urllib.error.URLError("timeout"))
        with sqlite3.connect(self.state / feed.scan_quarantine.DB_NAME) as connection:
            connection.execute("UPDATE failures SET refetch_state = 'queued'")
        with self.assertRaisesRegex(ValueError, "invalid scan-quarantine record"):
            feed.scan_quarantine.quarantined(self.state)
        with self.assertRaisesRegex(ValueError, "invalid scan-quarantine record"):
            feed.scan_quarantine.retryable_ids(self.state)

    def test_existing_recovery_state_is_not_silently_treated_as_manual_quarantine(self):
        page = self.page(1, self.image()[:-2])
        error = feed.ScanDecodeError(OSError("image file is truncated"), "jpg")
        for _ in range(3):
            feed.scan_quarantine.record_failure(self.state, page, error, error.decoder)
        with sqlite3.connect(self.state / feed.scan_quarantine.DB_NAME) as connection:
            connection.execute("UPDATE failures SET refetch_state = 'queued'")
        with self.assertRaisesRegex(ValueError, "invalid scan-quarantine record"):
            feed.scan_quarantine.quarantined(self.state)
        with sqlite3.connect(self.state / feed.scan_quarantine.DB_NAME) as connection:
            connection.execute("UPDATE failures SET refetch_state = 'manual_review', manifest_body = ?", (b"x",))
        with self.assertRaisesRegex(ValueError, "unexpected recovery data"):
            feed.scan_quarantine.quarantined(self.state)

    def test_original_page_failure_is_logged_even_if_state_writing_fails(self):
        page = self.page(1, self.image())
        self.state.mkdir(parents=True)
        camp = self.root / "campaign"
        camp.mkdir()
        args = types.SimpleNamespace(workers=1, scan_server="http://scan", alto_cache=None,
                                     quarantine_decode=True)
        with mock.patch.object(feed, "prepare_page", side_effect=urllib.error.URLError("network down")), \
                mock.patch.object(feed.scan_quarantine, "record_retryable",
                                  side_effect=sqlite3.OperationalError("state read-only")), \
                contextlib.redirect_stdout(io.StringIO()) as output, \
                self.assertRaisesRegex(sqlite3.OperationalError, "state read-only"):
            feed.process_chunk(args, self.texts(), [page], str(camp), str(self.state), 1,
                               str(self.state / "done.txt"), str(self.state / "skipped.txt"))
        self.assertIn(page["doc_id"], output.getvalue())
        self.assertIn("network down", output.getvalue())

    def test_once_does_not_hide_earlier_retries_when_outbox_fills(self):
        bad_raw, good_raw = self.image()[:-2], self.image(value=40)
        pages = [self.page(1, bad_raw), self.page(2, good_raw), self.page(3, good_raw)]
        args = self.args(pages)
        args.chunk_pages, args.max_pending = 1, 1
        scans = {page["scan"]: raw for page, raw in zip(pages, (bad_raw, good_raw, good_raw))}
        with mock.patch.object(feed, "Texts", return_value=self.texts()), \
                mock.patch.object(feed.urllib.request, "urlopen",
                                  side_effect=lambda request, timeout: io.BytesIO(
                                      scans[request.full_url.split("/scans/", 1)[1]])), \
                contextlib.redirect_stdout(io.StringIO()) as output, \
                self.assertRaises(SystemExit) as error:
            feed.cmd_run(args)
        self.assertEqual(error.exception.code, 1)
        self.assertIn("pages left to retry", output.getvalue())
        self.assertTrue((self.root / "outbox/qwen-test/c00001/READY").exists())

    def test_selection_excludes_only_the_quarantined_fingerprint(self):
        old = self.page(1, self.image()[:-2])
        error = feed.ScanDecodeError(OSError("image file is truncated"), "jpg")
        for _ in range(3):
            feed.scan_quarantine.record_failure(self.state, old, error, error.decoder)
        index, out = self.root / "index.jsonl", self.root / "selected.jsonl"
        index.write_text(json.dumps(old) + "\n")
        args = types.SimpleNamespace(index=str(index), staged=None, curated=str(self.root / "curated"),
                                     out=str(out), count=10, order="fetched", quarantine_state=str(self.state))
        with contextlib.redirect_stdout(io.StringIO()):
            feed.cmd_select(args)
            self.assertEqual(out.read_text(), "")
            new = self.page(1, self.image(value=10))
            index.write_text(json.dumps(old) + "\n" + json.dumps(new) + "\n")
            feed.cmd_select(args)
        self.assertEqual(json.loads(out.read_text())["sha256"], new["sha256"])

    @unittest.skipUnless(importlib.util.find_spec("pyarrow"), "PyArrow required for the follower")
    def test_follow_skips_a_quarantined_fingerprint_before_filling_its_outbox(self):
        from PIL import features

        if not features.check_codec("jpg_2000"):
            self.skipTest("Pillow's JPEG2000 codec is required")
        # A cut-short JPEG: a cut-short JP2 is source_truncated before decoding (below).
        bad_raw, good_raw = self.image()[:-2], self.image("JPEG2000", value=40)
        bad, good = self.page(1, bad_raw), self.page(2, good_raw, "jp2")
        later = {page["doc_id"]: {**page, "format": fmt, "fetched_at": f"2026-11-03T03:0{i}:00Z"}
                 for i, (page, fmt) in enumerate(((bad, "jpeg"), (good, "jp2")))}
        # The good page arrives once the bad one is quarantined: before, it would stand in for it.
        rows = {bad["doc_id"]: later.pop(bad["doc_id"])}
        scans = {bad["scan"]: bad_raw, good["scan"]: good_raw}
        calls = []

        def fetch(request, timeout):
            path = request.full_url.split("/scans/", 1)[1]
            calls.append(path)
            return io.BytesIO(scans[path])

        state = self.root / "state/cpu-test"
        camp = self.root / "outbox/cpu-test"
        with mock.patch.object(feed, "Texts", return_value=self.texts()), \
                mock.patch.object(feed, "staged_from_db", return_value=set()), \
                mock.patch.object(feed, "index_rows", return_value=rows), \
                mock.patch.object(feed, "scan_set", return_value="buffer") as scan_set, \
                mock.patch.object(feed.urllib.request, "urlopen", side_effect=fetch), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            for _ in range(3):
                feed.main(self.follow_argv())
            self.assertEqual(calls, [bad["scan"]] * 3)
            records = feed.scan_quarantine.quarantined(state)
            self.assertEqual((records[0]["attempts"], records[0]["refetch_state"]), (3, "manual_review"))
            self.assertIn("chunk came up short", output.getvalue())
            rows.update(later)
            feed.main(self.follow_argv())
            self.assertEqual(calls, [bad["scan"]] * 3 + [good["scan"]])
            self.assertEqual(scan_set.call_count, 4)
            self.assertEqual(feed.read_lines(state / "done.txt"), {good["doc_id"]})
            self.assertFalse((state / "skipped.txt").exists())
            self.assertIn("quarantined scans excluded", output.getvalue())

            (camp / "c00001/READY").unlink()
            replacement = self.image(value=200)
            scans[bad["scan"]] = replacement
            rows[bad["doc_id"]] = {**self.page(1, replacement), "format": "jpeg",
                                   "fetched_at": "2026-11-03T03:10:00Z"}
            feed.main(self.follow_argv())
            self.assertEqual(calls[-1], bad["scan"])
            self.assertEqual(feed.read_lines(state / "done.txt"), {bad["doc_id"], good["doc_id"]})
            self.assertTrue((camp / "c00002/READY").exists())

    @unittest.skipUnless(importlib.util.find_spec("pyarrow"), "PyArrow required for the follower")
    def test_follow_keeps_transient_errors_retryable(self):
        page = self.page(1, self.image())
        rows = {page["doc_id"]: {**page, "format": "jpeg", "fetched_at": "2026-11-03T03:00:00Z"}}
        state = self.root / "state/cpu-test"
        with mock.patch.object(feed, "Texts", return_value=self.texts()), \
                mock.patch.object(feed, "staged_from_db", return_value=set()), \
                mock.patch.object(feed, "index_rows", return_value=rows), \
                mock.patch.object(feed, "scan_set", return_value="buffer"), \
                mock.patch.object(feed, "prepare_page", side_effect=urllib.error.URLError("timeout")) as prepare, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            for _ in range(4):
                feed.main(self.follow_argv())
        self.assertEqual(prepare.call_count, 4)
        self.assertIn("page failed; will retry", output.getvalue())
        self.assertEqual(feed.scan_quarantine.quarantined(state), [])
        self.assertEqual(feed.scan_quarantine.retryable_ids(state), {feed.scan_quarantine.source_id(page)})

    @unittest.skipUnless(importlib.util.find_spec("pyarrow"), "PyArrow required for the follower")
    def test_follow_without_quarantine_option_preserves_retry_behavior(self):
        raw = self.image()[:-2]
        page = self.page(1, raw)
        rows = {page["doc_id"]: {**page, "format": "jpeg", "fetched_at": "2026-11-03T03:00:00Z"}}
        with mock.patch.object(feed, "Texts", return_value=self.texts()), \
                mock.patch.object(feed, "staged_from_db", return_value=set()), \
                mock.patch.object(feed, "index_rows", return_value=rows), \
                mock.patch.object(feed, "scan_set", return_value="buffer") as scan_set, \
                mock.patch.object(feed.urllib.request, "urlopen", side_effect=lambda *a, **k: io.BytesIO(raw)), \
                contextlib.redirect_stdout(io.StringIO()):
            for _ in range(4):
                feed.main(self.follow_argv()[:-1])
        self.assertEqual(scan_set.call_count, 4)
        self.assertFalse((self.root / "state/cpu-test" / feed.scan_quarantine.DB_NAME).exists())


class ScanGoneTest(unittest.TestCase):
    """A buffer scan read and deleted by an OCR worker after selection (#1457); no Pillow needed."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state = self.root / "state" / "qwen-test"
        (self.root / "curated" / "pages").mkdir(parents=True)

    @staticmethod
    def page(seq, store="buffer"):
        raw = f"scan {seq}".encode()
        return {"doc_id": f"sn1_1900-01-02_ed-1_seq-{seq}", "batch": "xx_test", "batch_version": 1,
                "lccn": "sn1", "date": "1900-01-02", "edition": 1, "seq": seq, "lang": "rus",
                "damage_rate": 0.8, "scan": f"{store}/xx_test/sn1/1900-01-02/1/{seq}.jpg",
                "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}, raw

    @staticmethod
    def texts():
        texts = mock.Mock()
        texts.loc.side_effect = lambda batch, version, docs: ({doc: "LoC text" for doc in docs}, True)
        texts.american_stories.return_value = {}
        texts.ours.return_value = {}
        texts.ours_alto.return_value = None
        return texts

    def test_a_buffer_scan_gone_since_selection_does_not_fail_the_run(self):
        (good, good_raw), (gone, _) = self.page(1), self.page(2)
        pages = self.root / "pages.jsonl"
        pages.write_text(json.dumps(good) + "\n" + json.dumps(gone) + "\n")
        args = types.SimpleNamespace(campaign="qwen-test", curated=str(self.root / "curated"),
                                     state=str(self.root / "state"), outbox=str(self.root / "outbox"),
                                     pages=str(pages), scan_server="http://scan", chunk_pages=2,
                                     max_pending=4, workers=1, once=True, alto_cache=None,
                                     quarantine_decode=True)

        def fetch(request, timeout):
            if request.full_url.endswith(gone["scan"]):
                raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)
            return io.BytesIO(good_raw)

        with mock.patch.object(feed, "Texts", return_value=self.texts()), \
                mock.patch.object(feed.urllib.request, "urlopen", side_effect=fetch), \
                mock.patch.object(feed, "page_jpeg", return_value=(good_raw, (64, 64))), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            feed.cmd_run(args)
        self.assertIn("scan gone; left for a later selection", output.getvalue())
        self.assertNotIn("page failed; will retry", output.getvalue())
        self.assertEqual(feed.read_lines(self.state / "done.txt"), {good["doc_id"]})
        self.assertFalse((self.state / "skipped.txt").exists())
        self.assertTrue((self.root / "outbox/qwen-test/c00001/READY").exists())
        self.assertEqual(feed.scan_quarantine.quarantined(self.state), [])
        self.assertEqual(feed.scan_quarantine.retryable_ids(self.state), {feed.scan_quarantine.source_id(gone)})

    def test_a_missing_keep_scan_or_another_http_error_is_still_retried(self):
        self.state.mkdir(parents=True)
        camp = self.root / "campaign"
        camp.mkdir()
        args = types.SimpleNamespace(workers=1, scan_server="http://scan", alto_cache=None,
                                     quarantine_decode=True)
        for (page, _), code, retry in ((self.page(1), 404, 0), (self.page(1, "keep"), 404, 1),
                                       (self.page(1), 500, 1)):
            error = urllib.error.HTTPError("http://scan/scans/" + page["scan"], code, "error", {}, None)
            with self.subTest(scan=page["scan"], code=code), \
                    mock.patch.object(feed.urllib.request, "urlopen", side_effect=error), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(feed.process_chunk(args, self.texts(), [page], str(camp), str(self.state), 1,
                                                    str(self.state / "done.txt"),
                                                    str(self.state / "skipped.txt")), (0, retry, 1))
        self.assertFalse((self.state / "done.txt").exists())
        self.assertFalse((self.state / "skipped.txt").exists())


def codestream(tiles=1, data=b"\x80" * 20, last_runs_to_eoc=False):
    """A synthetic JPEG 2000 codestream: SOC, SIZ, COD, QCD, one tile-part a tile, EOC.
    The parser reads only marker and tile-part headers, so the entropy data is filler."""
    width = 32 * tiles
    main = (struct.pack(">HHH8IHBBB", 0xFF51, 41, 0, width, 32, 0, 0, 32, 32, 0, 0, 1, 7, 1, 1)
            + struct.pack(">HHBBHBBBBBB", 0xFF52, 12, 0, 0, 1, 0, 5, 4, 4, 0, 1)
            + struct.pack(">HHBB", 0xFF5C, 4, 0x40, 0x48))
    parts = b""
    for tile in range(tiles):
        psot = 0 if last_runs_to_eoc and tile == tiles - 1 else 14 + len(data)
        parts += struct.pack(">HHHIBB", 0xFF90, 10, tile, psot, 0, 1) + b"\xff\x93" + data
    return b"\xff\x4f" + main + parts + b"\xff\xd9"


def jp2(stream, lbox=None):
    """A JP2 file around a codestream; lbox=0 is a 'jp2c' box that runs to the end of the file."""
    ihdr = struct.pack(">I4sIIHBBBB", 22, b"ihdr", 32, 32, 1, 7, 7, 0, 0)
    colr = struct.pack(">I4sBBBI", 15, b"colr", 1, 0, 0, 17)
    header = (feed.JP2_SIGNATURE + struct.pack(">I4s4sI4s", 20, b"ftyp", b"jp2 ", 0, b"jp2 ")
              + struct.pack(">I4s", 8 + len(ihdr) + len(colr), b"jp2h") + ihdr + colr)
    return header + struct.pack(">I4s", 8 + len(stream) if lbox is None else lbox, b"jp2c") + stream


JP2_VECTORS = HERE.parents[3] / "fixtures" / "jp2-truncation-vectors.json"


def synthetic_jp2_vectors():
    """The cases the Rust port (usnm_ocr_contract::jp2) must judge as jp2_truncation does: each
    builder case below, plus odd box types (Python's repr quoting) and headers declaring more than
    a u64 holds or memory could."""
    four, whole = codestream(4), jp2(codestream(4))
    boundary = len(codestream(2)) - 2
    xl = whole[:-len(four) - 8] + struct.pack(">I4sQ", 1, b"jp2c", 16 + len(four)) + four
    head = whole[:len(whole) - len(four) - 8]

    def odd_box(kind):
        return head + struct.pack(">I4s", 9, kind)

    def main_header(*segments):
        return jp2(b"\xff\x4f" + b"".join(segments) + four[four.index(b"\xff\x90"):], lbox=0)

    no_tile_count = struct.pack(">HHH8IHBBB", 0xFF51, 41, 0, 32, 32, 0, 0, 32, 32, 32, 0, 1, 7, 1, 1)
    two_by_two = struct.pack(">HHH8IHBBB", 0xFF51, 41, 0, 65, 33, 0, 0, 64, 32, 0, 0, 1, 7, 1, 1)
    one_pixel_tiles = struct.pack(">HHH8IHBBB", 0xFF51, 41, 0, 2**32 - 1, 2**32 - 1, 0, 0, 1, 1, 0, 0, 1, 7, 1, 1)
    cases = [
        ("complete: one tile", jp2(codestream())),
        ("complete: four tiles", whole),
        ("complete: last tile-part runs to EOC", jp2(codestream(2, last_runs_to_eoc=True))),
        ("complete: jp2c box to end of file", jp2(four, lbox=0)),
        ("complete: XL jp2c box", xl),
        ("complete: bare codestream", four),
        ("left to the decoder: JPEG", b"\xff\xd8\xff\xe0" + b"\x00" * 40),
        ("left to the decoder: bad SOT length",
         jp2(four.replace(b"\xff\x90\x00\x0a", b"\xff\x90\x00\x0b", 1))),
        ("left to the decoder: not a codestream", jp2(b"\x00" * 40)),
        ("left to the decoder: box shorter than its header", head + struct.pack(">I4s", 5, b"jp2c")),
        ("left to the decoder: XL box shorter than its header", head + struct.pack(">I4sQ", 1, b"jp2c", 15)),
        ("left to the decoder: main-header segment shorter than its length field",
         main_header(struct.pack(">HH", 0xFF52, 1))),
        ("left to the decoder: main-header byte that isn't a marker", main_header(b"\x12\x34\x00\x04")),
        ("left to the decoder: tile-part shorter than its header",
         jp2(four.replace(b"\x00\x00\x00\x22\x00", b"\x00\x00\x00\x0d\x00", 1))),
        ("left to the decoder: tile-part followed by neither SOT nor EOC",
         jp2(codestream(1)[:-2] + b"\xff\x52\x00\x00")),
        ("cut short: no EOC", jp2(four[:-2])),
        ("cut short: box past the file", whole[:-10]),
        ("cut short: inside a tile-part", jp2(four[:-10], lbox=0)),
        ("cut short: at a tile-part boundary", jp2(four[:boundary], lbox=0)),
        ("cut short: inside a tile-part header", jp2(four[:boundary + 6], lbox=0)),
        ("cut short: last tile-part with no EOC", jp2(codestream(2, last_runs_to_eoc=True)[:-2], lbox=0)),
        ("cut short: inside the main header", jp2(four[:20], lbox=0)),
        ("cut short: only SOC", jp2(four[:2])),
        ("cut short: no SOC", jp2(four[:1])),
        ("cut short: header boxes only", head),
        ("cut short: inside a header box", whole[:60]),
        ("cut short: inside a box header", head + b"\x00\x00\x00"),
        ("cut short: inside an XL box header", head + struct.pack(">I4s", 1, b"jp2c") + b"\x00\x00"),
        ("cut short: bare codestream", four[:-2]),
        ("cut short: tile count unknown", main_header(no_tile_count)[:-2]),
        ("cut short: two by two tiles", main_header(two_by_two)[:-2]),
        ("cut short: (2^32 - 1)^2 one-pixel tiles", main_header(one_pixel_tiles)[:-2]),
        ("cut short: XL box declaring 2^64 - 1 bytes", head + struct.pack(">I4sQ", 1, b"jp2c", 2**64 - 1)),
        ("cut short: tile-part declaring 2^32 - 1 bytes",
         jp2(four.replace(b"\x00\x00\x00\x22\x00", b"\xff\xff\xff\xff\x00", 1), lbox=0)),
        ("cut short: box type with a quote", odd_box(b"a'bc")),
        ("cut short: box type with both quotes", odd_box(b"a'b\"")),
        ("cut short: box type with escapes", odd_box(b"\x00\t\\\xe9")),
        ("cut short: box type with Latin-1 controls", odd_box(b"\x7f\xa0\xad\xff")),
        ("cut short: box type with line ends", odd_box(b"\r\n\x1f ")),
    ]
    return [{"name": name, "hex": raw.hex(), "reason": feed.jp2_truncation(raw)} for name, raw in cases]


def encoded_jp2_vectors():
    """JP2s that Pillow's OpenJPEG writes, whole, with a 'jp2c' box that runs to the end of the file
    (as LoC's truncated scans have), and cut short; None without Pillow's JPEG 2000 codec."""
    try:
        from PIL import Image, features
    except ImportError:
        return None
    if not features.check_codec("jpg_2000"):
        return None
    image = Image.linear_gradient("L").resize((40, 24)).point(lambda v: (v * 7) % 256)
    vectors = []
    for label, options in (("one tile", {}), ("16x16 tiles", {"tile_size": (16, 16)}),
                           ("two layers, RLCP", {"quality_mode": "rates", "quality_layers": [40, 10],
                                                 "progression": "RLCP"})):
        output = io.BytesIO()
        image.save(output, "JPEG2000", **options)
        raw = output.getvalue()
        start, _ = feed.jp2_codestream(raw)
        to_end = raw[:start - 8] + struct.pack(">I", 0) + raw[start - 4:]
        named = [(f"encoded {label}: complete", raw), (f"encoded {label}: jp2c box to end of file", to_end)]
        for cut in (2, 9, (len(raw) - start) // 2):
            named += [(f"encoded {label}: last {cut} bytes cut", raw[:-cut]),
                      (f"encoded {label}: jp2c box to end of file, last {cut} bytes cut", to_end[:-cut])]
        for name, value in named:
            reason = feed.jp2_truncation(value)
            assert (reason is None) == name.endswith((": complete", "end of file")), (name, reason)
            vectors.append({"name": name, "hex": value.hex(), "reason": reason})
    return vectors


class SourceTruncatedTest(unittest.TestCase):
    """A JP2 cut short at LoC's source (#1457): flagged from its headers, never retried; no Pillow."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.state = self.root / "state" / "qwen-test"
        (self.root / "curated" / "pages").mkdir(parents=True)

    @staticmethod
    def page(seq, raw, batch="xx_test"):
        return {"doc_id": f"sn1_1900-01-02_ed-1_seq-{seq}", "batch": batch, "batch_version": 1,
                "lccn": "sn1", "date": "1900-01-02", "edition": 1, "seq": seq, "lang": "rus",
                "damage_rate": 0.8, "scan": f"buffer/{batch}/sn1/1900-01-02/1/{seq}.jp2",
                "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}

    def args(self, pages, quarantine_decode=True):
        pages_file = self.root / "pages.jsonl"
        pages_file.write_text("".join(json.dumps(page) + "\n" for page in pages))
        return types.SimpleNamespace(campaign="qwen-test", curated=str(self.root / "curated"),
                                     state=str(self.root / "state"), outbox=str(self.root / "outbox"),
                                     pages=str(pages_file), scan_server="http://scan", chunk_pages=4,
                                     max_pending=4, workers=1, once=True, alto_cache=None,
                                     quarantine_decode=quarantine_decode)

    @staticmethod
    def texts():
        texts = mock.Mock()
        texts.loc.side_effect = lambda batch, version, docs: ({doc: "LoC text" for doc in docs}, True)
        texts.american_stories.return_value = {}
        texts.ours.return_value = {}
        texts.ours_alto.return_value = None
        return texts

    @staticmethod
    def logged(output, msg):
        return [line for line in map(json.loads, output.getvalue().splitlines()) if line["msg"] == msg]

    def test_complete_or_otherwise_malformed_scans_are_left_to_the_decoder(self):
        four = codestream(4)
        xl = jp2(four)[:-len(four) - 8] + struct.pack(">I4sQ", 1, b"jp2c", 16 + len(four)) + four
        for name, raw in (("one tile", jp2(codestream())), ("four tiles", jp2(four)),
                          ("last tile-part runs to EOC", jp2(codestream(2, last_runs_to_eoc=True))),
                          ("jp2c box to end of file", jp2(four, lbox=0)), ("XL jp2c box", xl),
                          ("bare codestream", four), ("JPEG", b"\xff\xd8\xff\xe0" + b"\x00" * 40),
                          ("bad SOT length", jp2(four.replace(b"\xff\x90\x00\x0a", b"\xff\x90\x00\x0b", 1))),
                          ("not a codestream", jp2(b"\x00" * 40))):
            with self.subTest(name):
                self.assertIsNone(feed.jp2_truncation(raw))

    def test_cut_short_jp2s_are_flagged_with_where_they_end(self):
        four, whole = codestream(4), jp2(codestream(4))
        boundary = len(codestream(2)) - 2
        for name, raw, reason in (
                ("no EOC", jp2(four[:-2]), "the codestream ends without an EOC marker after 4 of 4 tiles"),
                ("box past the file", whole[:-10], "the 'jp2c' box declares 10 bytes past the end of the file"),
                ("inside a tile-part", jp2(four[:-10], lbox=0),
                 "tile-part 0 of tile 3 declares 8 bytes past the end of the codestream"),
                ("at a tile-part boundary", jp2(four[:boundary], lbox=0),
                 "the codestream ends without an EOC marker after 2 of 4 tiles"),
                ("inside a tile-part header", jp2(four[:boundary + 6], lbox=0),
                 "the codestream ends inside a tile-part header"),
                ("last tile-part with no EOC", jp2(codestream(2, last_runs_to_eoc=True)[:-2], lbox=0),
                 "tile 1's last tile-part runs to the end of the codestream with no EOC marker"),
                ("inside the main header", jp2(four[:20], lbox=0),
                 "main-header marker 0xFF51 runs past the end of the codestream"),
                ("only SOC", jp2(four[:2]), "the codestream ends inside its main header"),
                ("header boxes only", whole[:len(whole) - len(four) - 8],
                 "the file ends before its codestream box"),
                ("inside a header box", whole[:60], "the 'jp2h' box declares"),
                ("bare codestream", four[:-2], "the codestream ends without an EOC marker after 4 of 4 tiles")):
            with self.subTest(name):
                self.assertIn(reason, feed.jp2_truncation(raw) or "")

    def test_the_shared_vectors_are_the_builders_and_jp2_truncation_still_judges_them(self):
        """fixtures/jp2-truncation-vectors.json, which usnm_ocr_contract::jp2's test reads (#1457).
        UPDATE_JP2_VECTORS=1 rewrites it (with Pillow's JPEG 2000 codec, its encoded cases too)."""
        recorded = json.loads(JP2_VECTORS.read_text()) if JP2_VECTORS.exists() else []
        synthetic = synthetic_jp2_vectors()
        encoded = [vector for vector in recorded if vector["name"].startswith("encoded ")]
        if os.environ.get("UPDATE_JP2_VECTORS") == "1":
            encoded = encoded_jp2_vectors() or encoded
            recorded = synthetic + encoded
            JP2_VECTORS.write_text(json.dumps(recorded, indent=1) + "\n")
        self.assertEqual(recorded[:len(synthetic)], synthetic,
                         "stale: rerun with UPDATE_JP2_VECTORS=1")
        self.assertEqual(recorded[len(synthetic):], encoded)
        self.assertTrue(any(v["reason"] is None for v in encoded) and any(v["reason"] for v in encoded))
        for vector in recorded:
            with self.subTest(vector["name"]):
                self.assertEqual(feed.jp2_truncation(bytes.fromhex(vector["hex"])), vector["reason"])

    def test_jp2_check_judges_each_scan_file_as_jp2_truncation_judges_its_bytes(self):
        vectors = json.loads(JP2_VECTORS.read_text()) + [{"name": "empty", "hex": "", "reason": None}]
        with tempfile.TemporaryDirectory() as d:
            paths = []
            for n, vector in enumerate(vectors):
                paths.append(Path(d) / f"{n}.jp2")
                paths[-1].write_bytes(bytes.fromhex(vector["hex"]))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                feed.main(["jp2-check", *(arg for path in paths for arg in ("--scan", str(path)))])
            self.assertEqual(out.getvalue().splitlines(),
                             ["ok" if v["reason"] is None else f"truncated\t{v['reason']}" for v in vectors])
            # With --verify-sidecar, only a scan that is what its sidecar records is judged.
            cut = next(v for v in vectors if v["reason"])
            whole = paths[vectors.index(cut)]
            def sidecar(path, fetched, **extra):
                Path(f"{path}.json").write_text(json.dumps({
                    "bytes": len(fetched), "sha256": hashlib.sha256(fetched).hexdigest(), "format": "jp2",
                    "md5": hashlib.md5(fetched, usedforsecurity=False).hexdigest(), **extra}))
            sidecar(whole, whole.read_bytes())
            damaged = [Path(d) / f"damaged-{n}.jp2" for n in range(7)]
            longer = whole.read_bytes() + b"more"
            for path in damaged:
                path.write_bytes(whole.read_bytes())
            sidecar(damaged[0], longer)
            sidecar(damaged[1], whole.read_bytes(), sha256="0" * 64)
            sidecar(damaged[2], whole.read_bytes(), md5="0" * 32)
            sidecar(damaged[3], whole.read_bytes(), md5=None)
            Path(f"{damaged[4]}.json").write_text("not json")
            sidecar(damaged[5], whole.read_bytes(), format="jpeg")
            fetched = whole.read_bytes()
            Path(f"{damaged[6]}.json").write_text(json.dumps({  # as recorded before formats
                "bytes": len(fetched), "sha256": hashlib.sha256(fetched).hexdigest(),
                "md5": hashlib.md5(fetched, usedforsecurity=False).hexdigest()}))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                feed.main(["jp2-check", "--verify-sidecar", "--scan", str(whole),
                           *(arg for path in damaged for arg in ("--scan", str(path)))])
            self.assertEqual(out.getvalue().splitlines(), [
                f"truncated\t{cut['reason']}",
                f"unverified\tit is {len(longer) - 4} bytes; its sidecar says {len(longer)}",
                "unverified\tits sha256 isn't its sidecar's", "unverified\tits md5 isn't its sidecar's",
                "unverified\tits sidecar has no md5", "unverified\tits sidecar doesn't parse",
                *["unverified\tits sidecar doesn't record a JP2"] * 2])
            # A file it can't read fails it, naming the file.
            absent = str(Path(d) / "absent.jp2")
            with self.assertRaises(SystemExit) as failed, contextlib.redirect_stdout(io.StringIO()):
                feed.main(["jp2-check", "--scan", str(paths[0]), "--scan", absent])
            self.assertIn(f"can't read {absent}: FileNotFoundError", str(failed.exception.code))
            # With --verify-sidecar, whichever of the scan and its sidecar it can't read.
            Path(f"{absent}.json").write_text("{}")
            for scan, unread in ((paths[0], f"{paths[0]}.json"), (absent, absent)):
                with self.assertRaises(SystemExit) as failed, contextlib.redirect_stdout(io.StringIO()):
                    feed.main(["jp2-check", "--verify-sidecar", "--scan", str(scan)])
                self.assertEqual(f"jp2-check: can't read {unread}: FileNotFoundError",
                                 str(failed.exception.code).split(": [Errno")[0])

    def test_bag_md5_works_where_md5_takes_no_usedforsecurity(self):
        plain = hashlib.md5
        def md5(data, **kwargs):
            if kwargs:
                raise TypeError("'usedforsecurity' is an invalid keyword argument")
            return plain(data)
        with mock.patch.object(feed.hashlib, "md5", md5):
            self.assertEqual(feed.bag_md5(b"jp2"), plain(b"jp2", usedforsecurity=False).hexdigest())

    def test_a_truncated_jp2_is_recorded_once_and_is_never_fetched_or_decoded_again(self):
        good_raw, bad_raw = jp2(codestream(2)), jp2(codestream(2)[:-2])
        good, bad = self.page(1, good_raw), self.page(2, bad_raw)
        args = self.args([good, bad])
        scans = {good["scan"]: good_raw, bad["scan"]: bad_raw}
        calls = []

        def fetch(request, timeout):
            path = request.full_url.split("/scans/", 1)[1]
            calls.append(path)
            return io.BytesIO(scans[path])

        with mock.patch.object(feed, "Texts", return_value=self.texts()), \
                mock.patch.object(feed.urllib.request, "urlopen", side_effect=fetch), \
                mock.patch.object(feed, "page_jpeg", return_value=(b"jpeg", (32, 32))) as decode, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            feed.cmd_run(args)  # no SystemExit: nothing is left to retry
            self.assertEqual([call.args[0] for call in decode.call_args_list], [good_raw])
            self.assertEqual(self.logged(output, "scan truncated at source; not retried")[0]["doc_id"],
                             bad["doc_id"])
            self.assertEqual(self.logged(output, "source-truncated scans found"),
                             [{"msg": "source-truncated scans found", "pages": 1,
                               "batches": {"xx_test_ver01": 1}}])
            self.assertEqual(sorted(calls), sorted(scans))

            feed.cmd_run(args)
            self.assertEqual(len(calls), 2)
            self.assertEqual(self.logged(output, "source-truncated scans in campaign"),
                             [{"msg": "source-truncated scans in campaign", "campaign": "qwen-test",
                               "pages": 1, "batches": {"xx_test_ver01": 1}}])

            replacement = jp2(codestream(1))
            scans[bad["scan"]] = replacement
            Path(args.pages).write_text(json.dumps(self.page(2, replacement)) + "\n")
            feed.cmd_run(args)
            self.assertEqual(calls[-1], bad["scan"])

        records = feed.scan_quarantine.quarantined(self.state)
        self.assertEqual([(r["source"]["sha256"], r["refetch_state"], r["attempts"], r["error_type"])
                          for r in records],
                         [(bad["sha256"], "source_truncated", 0, "SourceTruncated")])
        self.assertIn("without an EOC marker after 2 of 2 tiles", records[0]["error"])
        self.assertEqual(feed.scan_quarantine.retryable_ids(self.state), set())
        self.assertEqual(feed.read_lines(self.state / "done.txt"), {good["doc_id"], bad["doc_id"]})
        self.assertFalse((self.state / "skipped.txt").exists())
        self.assertEqual(feed.scan_quarantine.quarantined_documents(self.root / "state"), {bad["doc_id"]})

    def test_without_quarantine_option_a_truncated_jp2_is_skipped_with_its_reason(self):
        raw = jp2(codestream(1)[:-2])
        page = self.page(1, raw)
        args = self.args([page], quarantine_decode=False)
        with mock.patch.object(feed, "Texts", return_value=self.texts()), \
                mock.patch.object(feed.urllib.request, "urlopen",
                                  side_effect=lambda *a, **k: io.BytesIO(raw)) as fetch, \
                mock.patch.object(feed, "page_jpeg") as decode, \
                contextlib.redirect_stdout(io.StringIO()):
            feed.cmd_run(args)
            feed.cmd_run(args)
        self.assertEqual(fetch.call_count, 1)
        decode.assert_not_called()
        self.assertEqual((self.state / "skipped.txt").read_text(),
                         f"{page['doc_id']}\tsource_truncated: the codestream ends without an EOC marker "
                         "after 1 of 1 tiles\n")
        self.assertFalse((self.state / feed.scan_quarantine.DB_NAME).exists())

    def test_source_truncated_ends_observation_but_leaves_a_manual_review(self):
        quarantine = feed.scan_quarantine
        observed, reviewed, other = (self.page(1, b"one"), self.page(2, b"two"),
                                     self.page(3, b"three", batch="yy_test"))
        decoder = types.SimpleNamespace(original_type="OSError")
        quarantine.record_retryable(self.state, observed, OSError("timeout"))
        quarantine.record_failure(self.state, observed, decoder, {})
        for _ in range(3):
            quarantine.record_failure(self.state, reviewed, decoder, {})
        for page in (observed, reviewed, other, other):
            quarantine.record_source_truncated(self.state, page, "the codestream ends early")
        records = {r["source"]["doc_id"]: r for r in quarantine.quarantined(self.state)}
        self.assertEqual({doc: (r["refetch_state"], r["attempts"]) for doc, r in records.items()},
                         {observed["doc_id"]: ("source_truncated", 1),
                          reviewed["doc_id"]: ("manual_review", 3),
                          other["doc_id"]: ("source_truncated", 0)})
        self.assertEqual(quarantine.retryable_ids(self.state), set())
        quarantine.record_success(self.state, observed)
        self.assertEqual(len(quarantine.quarantined(self.state)), 3)
        self.assertEqual(quarantine.source_truncated_summary(quarantine.quarantined(self.state)),
                         {"pages": 2, "batches": {"xx_test_ver01": 1, "yy_test_ver01": 1}})

    @unittest.skipUnless(importlib.util.find_spec("pyarrow"), "PyArrow required for the follower")
    def test_follow_records_a_truncated_jp2_and_excludes_it_from_later_rounds(self):
        good_raw, bad_raw = jp2(codestream(1)), jp2(codestream(1)[:-10], lbox=0)
        good, bad = self.page(1, good_raw), self.page(2, bad_raw)
        rows = {page["doc_id"]: {**page, "format": "jp2", "fetched_at": f"2026-11-03T03:0{i}:00Z"}
                for i, page in enumerate((bad, good))}
        scans = {bad["scan"]: bad_raw, good["scan"]: good_raw}
        calls = []

        def fetch(request, timeout):
            path = request.full_url.split("/scans/", 1)[1]
            calls.append(path)
            return io.BytesIO(scans[path])

        argv = ["follow", "--campaign", "cpu-test", "--curated", str(self.root / "curated"),
                "--scan-server", "http://scan", "--outbox", str(self.root / "outbox"),
                "--state", str(self.root / "state"), "--staged-dsn", "test", "--chunk-pages", "2",
                "--max-pending", "1", "--workers", "1", "--once", "--quarantine-decode", "--max-wait-secs", "0"]
        state = self.root / "state/cpu-test"
        with mock.patch.object(feed, "Texts", return_value=self.texts()), \
                mock.patch.object(feed, "staged_from_db", return_value=set()), \
                mock.patch.object(feed, "index_rows", return_value=rows), \
                mock.patch.object(feed, "scan_set", return_value="buffer"), \
                mock.patch.object(feed.urllib.request, "urlopen", side_effect=fetch), \
                mock.patch.object(feed, "page_jpeg", return_value=(b"jpeg", (32, 32))), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            feed.main(argv)
            self.assertEqual(calls, [bad["scan"], good["scan"]])
            (self.root / "outbox/cpu-test/c00001/READY").unlink()
            feed.main(argv)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.logged(output, "quarantined scans excluded")[0]["pages"], 1)
        self.assertEqual(self.logged(output, "source-truncated scans in campaign")[0]["batches"],
                         {"xx_test_ver01": 1})
        self.assertEqual(feed.scan_quarantine.quarantined(state)[0]["error"],
                         "tile-part 0 of tile 0 declares 8 bytes past the end of the codestream")
        self.assertEqual(feed.read_lines(state / "done.txt"), {good["doc_id"]})


class FollowTest(unittest.TestCase):
    def test_a_busy_feeder_waits_only_until_the_shipper_takes_a_chunk(self):
        with tempfile.TemporaryDirectory() as d:
            for c in ("c00001", "c00002"):
                Path(d, c).mkdir()
                Path(d, c, "READY").write_text("200\n")
            slept = []

            def sleep(secs):
                slept.append(secs)
                if len(slept) == 3:
                    os.remove(os.path.join(d, "c00001", "READY"))

            with mock.patch.object(feed.time, "sleep", side_effect=sleep), \
                    mock.patch.object(feed.time, "monotonic", side_effect=lambda: 15 * len(slept)):
                feed.wait_for_room(d, 2, 600, busy=True)
            self.assertEqual(slept, [60, 15, 15])
            slept.clear()
            with mock.patch.object(feed.time, "sleep", side_effect=slept.append):
                feed.wait_for_room(d, 2, 600, busy=False)
            self.assertEqual(slept, [600])

    def test_a_full_outbox_still_waits_no_longer_than_every_secs(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "c00001").mkdir()
            Path(d, "c00001", "READY").write_text("200\n")
            clock = [0.0]

            def sleep(secs):
                clock[0] += secs

            with mock.patch.object(feed.time, "sleep", side_effect=sleep), \
                    mock.patch.object(feed.time, "monotonic", side_effect=lambda: clock[0]):
                feed.wait_for_room(d, 1, 120, busy=True)
            self.assertEqual(clock[0], 120)

    def test_page_of_names_the_set(self):
        row = {"doc_id": "sn1_1900-01-02_ed-1_seq-3", "batch": "b", "batch_version": 1, "bytes": 5,
               "sha256": "x", "format": "jp2", "fetched_at": "t"}
        p = feed.page_of(row, "buffer", {"sn1_1900-01-02_ed-1_seq-3": {"lang": "ger", "damage_rate": 0.4}})
        self.assertEqual(p["scan"], "buffer/b/sn1/1900-01-02/1/3.jp2")
        self.assertEqual((p["lang"], p["damage_rate"]), ("deu", 0.4))

    @unittest.skipUnless(importlib.util.find_spec("pyarrow"), "PyArrow required for the follower")
    def test_follow_never_sends_anything_but_a_get_whatever_the_old_state_and_options_say(self):
        """No scan is ever deleted (8 Nov 2026): a kept list over its budget, shipped pages
        and every old option that used to steer deletes lead to no DELETE."""
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "curated/pages").mkdir(parents=True)
            (root / "state/old").mkdir(parents=True)
            (root / "state/followed.txt").write_text("old\n")
            (root / "state/old/done.txt").write_text("q1\tc00001\tbuffer/b/q1.jp2\t40\t0.5\n"
                                                     "q2\tc00001\tbuffer/b/q2.jp2\t40\t0.9\n")
            kept = "k1\tbuffer/b/k1.jp2\t40\t0.9\t0\n"
            (root / "state/kept.tsv").write_text(kept)
            (root / "quality-docs.txt").write_text("k1\nq1\nq2\n")
            (root / "ocr-docs.txt").write_text("")
            (root / "ocr-active.txt").write_text("")
            calls = []

            def fake(req, timeout=0):
                calls.append((req.get_method(), req.full_url))
                return io.BytesIO(b"{}")

            argv = ["follow", "--campaign", "new", "--curated", str(root / "curated"), "--scan-server", "http://scan",
                    "--outbox", str(root / "outbox"), "--state", str(root / "state"), "--staged-dsn", "test",
                    "--quality-docs", str(root / "quality-docs.txt"), "--ocr-docs", str(root / "ocr-docs.txt"),
                    "--ocr-active", str(root / "ocr-active.txt"), "--keep-bytes", "1", "--keep-verify", "9", "--once"]
            with mock.patch.object(feed, "staged_from_db", return_value=set()), \
                    mock.patch.object(feed, "index_rows", return_value={}), \
                    mock.patch.object(feed.urllib.request, "urlopen", fake), \
                    contextlib.redirect_stdout(io.StringIO()):
                feed.main(argv)
                feed.main(argv)
            self.assertEqual([m for m, _ in calls if m != "GET"], [])
            # Its old bookkeeping is left as it was, unread.
            self.assertEqual((root / "state/kept.tsv").read_text(), kept)
            self.assertFalse((root / "state/old/deleted.txt").exists())
            self.assertFalse((root / "state/retired.txt").exists())
            self.assertEqual((root / "state/followed.txt").read_text(), "old\n")

    def test_the_feeder_has_no_delete_path(self):
        """Nothing in the module sends a DELETE or removes a file from the scan server's tree."""
        source = Path(feed.__file__).read_text()
        for needle in ('method="DELETE"', "method='DELETE'", "delete_shipped", "os.remove", "os.unlink"):
            self.assertNotIn(needle, source, needle)
        self.assertFalse(hasattr(feed, "delete_shipped"))
        self.assertFalse(hasattr(feed, "read_kept"))

    def test_the_options_that_steered_deletes_are_still_accepted(self):
        for extra in (["--keep-bytes", "1000000000000"], ["--keep-verify", "5"], ["--ocr-docs", "x"],
                      ["--ocr-active", "x"], ["--quality-docs", "x"]):
            with mock.patch.object(feed, "cmd_follow") as follow:
                feed.main(["follow", "--campaign", "c", "--curated", "c", "--scan-server", "http://s",
                           "--outbox", "o", "--state", "s", *extra])
            follow.assert_called_once()


class FollowChunkTest(unittest.TestCase):
    """follow writes full chunks, and a part one only once --max-wait-secs has passed."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / "curated" / "pages").mkdir(parents=True)

    @unittest.skipUnless(importlib.util.find_spec("pyarrow"), "PyArrow required for the follower")
    def test_loc_text_is_the_newest_runs_and_only_the_listed_pages(self):
        import pyarrow as pa
        import pyarrow.parquet as pq

        base = self.root / "curated/pages/xx_test/v01"
        for run, text in (("20260101T000000Z", "old"), ("20260201T000000Z", "new")):
            (base / run).mkdir(parents=True)
            pq.write_table(pa.table({"doc_id": ["a", "b", "c"], "ocr_source": ["loc"] * 3,
                                     "text": [text, text, ""]}), base / run / "p.parquet")
        texts = feed.Texts(str(self.root / "curated"))
        self.assertEqual(texts.loc("xx_test", 1, {"a", "c", "z"}), ({"a": "new"}, True))
        self.assertEqual(texts.loc("xx_other", 1, {"a"}), ({}, False))

    @unittest.skipUnless(importlib.util.find_spec("pyarrow"), "PyArrow required for the follower")
    def test_every_text_read_asks_parquet_for_the_listed_pages_only(self):
        import pyarrow as pa
        import pyarrow.parquet as pq

        curated = self.root / "curated"
        table = pa.table({c: ["a", "b"] for c in ("doc_id", "ocr_engine", "ocr_source", "text", "node",
                                                  "ocred_at", "source_part")})
        for path in ("pages/xx_test/v01/20260101T000000Z/p.parquet", "american-stories/pages/sn1/1900-1.parquet",
                     "ocr-local/pages/sn1/20260101T000000Z.parquet"):
            (curated / path).parent.mkdir(parents=True)
            pq.write_table(table, curated / path)
        texts = feed.Texts(str(curated))
        for name, read in (("loc", lambda: texts.loc("xx_test", 1, {"a"})[0]),
                           ("american_stories", lambda: texts.american_stories("sn1", {1900}, {"a"})),
                           ("ours", lambda: texts.ours("sn1", {"a"}))):
            with self.subTest(name), mock.patch.object(pq, "read_table", wraps=pq.read_table) as spy:
                self.assertEqual(list(read()), ["a"])
                self.assertEqual([c.kwargs["filters"] for c in spy.call_args_list], [[("doc_id", "in", ["a"])]])

    @unittest.skipUnless(importlib.util.find_spec("pyarrow") and importlib.util.find_spec("PIL"),
                         "PyArrow and Pillow required for the follower")
    def test_a_part_chunk_waits_for_more_pages_until_overdue(self):
        raw = DecodeQuarantineTest.image()
        pages = [DecodeQuarantineTest.page(seq, raw) for seq in (1, 2, 3)]
        rows = {p["doc_id"]: {**p, "format": "jpeg", "fetched_at": f"2026-11-03T03:0{p['seq']}:00Z"}
                for p in pages}
        argv = ["follow", "--campaign", "cpu-test", "--curated", str(self.root / "curated"),
                "--scan-server", "http://scan", "--outbox", str(self.root / "outbox"),
                "--state", str(self.root / "state"), "--staged-dsn", "test", "--chunk-pages", "2",
                "--max-pending", "4", "--workers", "1", "--max-wait-secs", "3600", "--once"]
        state, camp = self.root / "state/cpu-test", self.root / "outbox/cpu-test"
        import pyarrow as pa
        import pyarrow.parquet as pq

        (self.root / "curated/audit/damage/v2").mkdir(parents=True)
        pq.write_table(pa.table({"doc_id": [pages[0]["doc_id"]], "lang": ["rus"], "damage_rate": [0.8]}),
                       self.root / "curated/audit/damage/v2/xx_test_ver01.parquet")
        with mock.patch.object(feed, "Texts", return_value=DecodeQuarantineTest.texts(self)), \
                mock.patch.object(feed, "staged_from_db", return_value=set()), \
                mock.patch.object(feed, "index_rows", return_value=rows), \
                mock.patch.object(feed, "scan_set", return_value="buffer") as scan_set, \
                mock.patch.object(feed.urllib.request, "urlopen", side_effect=lambda *a, **k: io.BytesIO(raw)), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            # A fresh state's clock starts now: the full chunk goes and the remainder waits.
            feed.main(argv)
            self.assertEqual((camp / "c00001/READY").read_text().strip(), "2")
            self.assertFalse((camp / "c00002").exists())
            done = [line.split("\t") for line in (state / "done.txt").read_text().splitlines()]
            self.assertEqual([r[0] for r in done], [pages[0]["doc_id"], pages[1]["doc_id"]])
            self.assertEqual(done[0][1:], ["c00001", pages[0]["scan"], str(len(raw)), "0.8"])
            self.assertEqual(done[1][4], "")  # unscored

            # A chunk was just written: the last page waits, without looking at the scan server.
            checked = scan_set.call_count
            feed.main(argv)
            self.assertEqual(scan_set.call_count, checked)
            self.assertFalse((camp / "c00002").exists())
            self.assertIn("waiting for a full chunk", output.getvalue())

            old = feed.time.time() - 3600
            os.utime(state / "chunks.txt", (old, old))
            feed.main(argv)
            self.assertEqual((camp / "c00002/READY").read_text().strip(), "1")
            self.assertEqual(feed.read_lines(state / "done.txt"), set(rows))

    @unittest.skipUnless(importlib.util.find_spec("pyarrow") and importlib.util.find_spec("PIL"),
                         "PyArrow and Pillow required for the follower")
    def test_a_page_that_fails_is_replaced_and_a_chunk_still_short_waits(self):
        raw = DecodeQuarantineTest.image()
        pages = [DecodeQuarantineTest.page(seq, raw) for seq in (1, 2, 3)]
        later = {p["doc_id"]: {**p, "format": "jpeg", "fetched_at": f"2026-11-03T03:0{p['seq']}:00Z"}
                 for p in pages}
        rows = {d: later.pop(d) for d in (pages[0]["doc_id"], pages[1]["doc_id"])}
        argv = ["follow", "--campaign", "cpu-test", "--curated", str(self.root / "curated"),
                "--scan-server", "http://scan", "--outbox", str(self.root / "outbox"),
                "--state", str(self.root / "state"), "--staged-dsn", "test", "--chunk-pages", "2",
                "--max-pending", "4", "--workers", "1", "--max-wait-secs", "3600", "--once"]
        state, camp = self.root / "state/cpu-test", self.root / "outbox/cpu-test"
        fetched = []

        def fetch(request, timeout):
            fetched.append(request.full_url.rsplit("/", 1)[1])
            if request.full_url.endswith("/" + pages[0]["scan"]):
                raise ConnectionResetError("reset")
            return io.BytesIO(raw)

        with mock.patch.object(feed, "Texts", return_value=DecodeQuarantineTest.texts(self)), \
                mock.patch.object(feed, "staged_from_db", return_value=set()), \
                mock.patch.object(feed, "index_rows", return_value=rows), \
                mock.patch.object(feed, "scan_set", return_value="buffer"), \
                mock.patch.object(feed.urllib.request, "urlopen", side_effect=fetch), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            # Two pages make a full chunk, but one can't be fetched: one page isn't a unit yet.
            feed.main(argv)
            self.assertFalse((camp / "c00001").exists())
            self.assertFalse((state / "done.txt").exists())
            self.assertIn("chunk came up short", output.getvalue())

            # A third page stands in for the one that fails.
            rows.update(later)
            feed.main(argv)
            self.assertEqual((camp / "c00001/READY").read_text().strip(), "2")
            self.assertEqual(feed.read_lines(state / "done.txt"), {pages[1]["doc_id"], pages[2]["doc_id"]})
            self.assertEqual(fetched, [pages[0]["scan"].rsplit("/", 1)[1], pages[1]["scan"].rsplit("/", 1)[1]] * 2
                             + [pages[2]["scan"].rsplit("/", 1)[1]])

    @unittest.skipUnless(importlib.util.find_spec("pyarrow") and importlib.util.find_spec("PIL"),
                         "PyArrow and Pillow required for the follower")
    def test_pages_waiting_for_curated_text_do_not_make_a_chunk_full(self):
        raw = DecodeQuarantineTest.image()
        pages = [DecodeQuarantineTest.page(seq, raw) for seq in (1, 2, 3)]
        rows = {p["doc_id"]: {**p, "format": "jpeg", "fetched_at": f"2026-11-03T03:0{p['seq']}:00Z"}
                for p in pages}
        rows[pages[0]["doc_id"]]["batch"] = "xx_later"
        argv = ["follow", "--campaign", "cpu-test", "--curated", str(self.root / "curated"),
                "--scan-server", "http://scan", "--outbox", str(self.root / "outbox"),
                "--state", str(self.root / "state"), "--staged-dsn", "test", "--chunk-pages", "3",
                "--max-pending", "4", "--workers", "1", "--max-wait-secs", "3600", "--once"]
        texts = DecodeQuarantineTest.texts(self)
        texts.has_loc.side_effect = lambda batch, bv: batch != "xx_later"
        with mock.patch.object(feed, "Texts", return_value=texts), \
                mock.patch.object(feed, "staged_from_db", return_value=set()), \
                mock.patch.object(feed, "index_rows", return_value=rows), \
                mock.patch.object(feed, "scan_set", return_value="buffer") as scan_set, \
                mock.patch.object(feed.urllib.request, "urlopen", side_effect=lambda *a, **k: io.BytesIO(raw)), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            feed.main(argv)
        self.assertFalse((self.root / "outbox/cpu-test/c00001").exists())
        self.assertEqual(scan_set.call_count, 0)
        self.assertIn("waiting for the curated copy's LoC text", output.getvalue())
        self.assertIn('"pages": 2', output.getvalue().split("waiting for a full chunk")[1][:200])

    def test_a_chunk_that_comes_up_short_still_records_the_pages_never_worth_a_retry(self):
        pages = [DecodeQuarantineTest.page(seq, b"scan") for seq in (1, 2, 3)]
        no_text, cut, _ = (p["doc_id"] for p in pages)
        texts = mock.Mock()
        texts.loc.side_effect = lambda batch, bv, docs: ({d: "LoC text" for d in docs if d != no_text}, True)
        texts.american_stories.return_value = {}
        texts.ours.return_value = {}
        a = types.SimpleNamespace(scan_server="http://scan", workers=1, quarantine_decode=False, alto_cache=None)

        def prepare(server, texts, p, *rest):
            if p["doc_id"] == cut:
                raise feed.SourceTruncated("no EOC")
            return b"jpg", b"alto", "text", None

        # Too few usable pages to try (3 wanted), or tried and one short (2 wanted).
        for size, want in ((3, {no_text}), (2, {no_text, cut})):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as d, \
                    mock.patch.object(feed, "prepare_page", side_effect=prepare), \
                    contextlib.redirect_stdout(io.StringIO()):
                done, skip = Path(d, "done.txt"), Path(d, "skipped.txt")
                self.assertEqual(feed.fill_chunk(a, texts, pages, size, False, d, d, 1, str(done), str(skip)),
                                 (0, 0, 1, 0))
                self.assertEqual([line.split("\t")[0] for line in skip.read_text().splitlines()],
                                 [p["doc_id"] for p in pages if p["doc_id"] in want])
                self.assertFalse(done.exists())

    def test_a_batch_without_curated_text_is_looked_for_again_and_one_with_is_remembered(self):
        texts = feed.Texts(str(self.root / "curated"))
        self.assertFalse(texts.has_loc("xx_later", 1))
        run = self.root / "curated/pages/xx_later/v01/run1"
        run.mkdir(parents=True)
        (run / "part-0.parquet").write_bytes(b"")
        with mock.patch.object(feed.glob, "glob", wraps=feed.glob.glob) as looked:
            self.assertTrue(texts.has_loc("xx_later", 1))
            self.assertTrue(texts.has_loc("xx_later", 1))
        self.assertEqual(looked.call_count, 1)

    PAGE = "sn1_1900-01-01_ed-1_seq-1"

    @staticmethod
    def stamp(i):
        return f"2026120{1 + i}T000000000000Z"

    def ours_store(self, rows):
        """A curated copy with one ocr-local part and one ALTO a (run, node, extra columns) row,
        oldest first; returns its Texts."""
        import pyarrow as pa
        import pyarrow.parquet as pq

        base = self.root / "curated/ocr-local"
        for d in ("pages/sn1", "alto", "revoked"):
            (base / d).mkdir(parents=True)
        for i, (run, node, extra) in enumerate(rows):
            at = feed.datetime.datetime(2026, 12, 1 + i, tzinfo=feed.datetime.timezone.utc)
            pq.write_table(pa.Table.from_pylist([{
                "doc_id": self.PAGE, "ocr_engine": "tesseract/5.5.0 psm=3 profile=eng", "ocr_source": "tesseract",
                "text": f"text of {run}", "node": node, "ocred_at": at,
                "source_part": f"pages/sn1_1900-01-01_ed-1.{node}.{self.stamp(i)}.parquet", **extra}]),
                base / f"pages/sn1/{run}.parquet")
            (base / f"alto/{self.PAGE}.{node}.{self.stamp(i)}.xml").write_text(run)
        return feed.Texts(str(self.root / "curated"))

    def revoke(self, name="a", **fields):
        path = self.root / f"curated/ocr-local/revoked/{name}.json"
        path.write_text(json.dumps({"reason": "bad", "reference": "#1", **fields}))
        return path

    @unittest.skipUnless(importlib.util.find_spec("pyarrow"), "PyArrow required")
    def test_ours_is_the_newest_reading_not_withdrawn_with_its_own_alto(self):
        listed = {"at": "2026-12-28T00:00:00Z", "source": "a list"}
        digest = "ab" * 32
        texts = self.ours_store([("r1", "boinc-1", {}), ("r2", "two", {"column_cut_reread": digest})])

        def newest():
            got = texts.ours("sn1", {self.PAGE}).get(self.PAGE)
            return got and got[2]

        self.assertEqual(newest(), "text of r2")
        for fields, want in [
            ({"node": "two"}, "r1"), ({"node": "other"}, "r2"), ({"run": "r2"}, "r1"),
            ({"column_cut_reread": digest}, "r1"), ({"column_cut_reread": "cd" * 32}, "r2"),
            ({"from": "2026-12-02T00:00:00Z"}, "r1"), ({"to": "2026-12-02T00:00:00Z"}, "r2"),
            ({"from": "2026-12-02T01:00:00+01:00"}, "r1"),
            ({"engine": "tesseract/5.5.0 eng"}, None), ({"engine": "tesseract/5.5.0 psm=3 profile=eng"}, None),
            ({"engine": "tesseract/5.5.0"}, "r2"),
            ({"doc_ids": [self.PAGE], **listed}, None), ({"doc_ids": ["x"], **listed}, "r2"),
            ({"doc_hashes": [feed.doc_hash(self.PAGE)], "node": "two", **listed}, "r1"),
            # Which computer read it isn't known here, so every BOINC reading is left out.
            ({"hosts": [7]}, "r2"), ({"hosts": [7], "node": "two"}, "r2"),
        ]:
            with self.subTest(fields=fields):
                texts._revoked.clear()
                path = self.revoke(**fields)
                self.assertEqual(newest(), want and f"text of {want}")
                path.unlink()
        # A file that lands while the feeder runs counts at the next chunk.
        self.assertEqual(newest(), "text of r2")
        self.revoke("b", node="two")
        ours = texts.ours("sn1", {self.PAGE})[self.PAGE]
        self.assertEqual(ours, ("tesseract/5.5.0 psm=3 profile=eng", "tesseract", "text of r1",
                                f"{self.PAGE}.boinc-1.{self.stamp(0)}.xml"))
        self.assertEqual(Path(texts.ours_alto(ours[3])).read_text(), "r1")
        self.assertIsNone(texts.ours_alto("none.xml"))
        self.revoke("c", hosts=[7])
        self.assertIsNone(newest())

    @unittest.skipUnless(importlib.util.find_spec("pyarrow"), "PyArrow required")
    def test_an_alto_is_the_readings_own_not_another_by_the_same_node(self):
        texts = self.ours_store([("r1", "one", {}), ("r2", "one", {}), ("r3", "one", {"text": ""})])
        alto = self.root / "curated/ocr-local/alto"

        def sent():
            *_, text, name = texts.ours("sn1", {self.PAGE})[self.PAGE]
            path = name and texts.ours_alto(name)
            return text, path and Path(path).read_text()

        self.assertEqual(sent(), ("text of r2", "r2"))
        (alto / f"{self.PAGE}.one.{self.stamp(1)}.xml").unlink()
        self.assertEqual(sent(), ("text of r2", None))
        self.revoke(run="r2")
        self.assertEqual(sent(), ("text of r1", "r1"))

    def test_a_row_that_does_not_say_its_part_has_no_alto(self):
        row = {"doc_id": self.PAGE, "node": "n.1", "source_part": "pages/sn1_1900-01-01_ed-1.n.1.20261201T000000000001Z.parquet"}
        self.assertEqual(feed.alto_name(row), f"{self.PAGE}.n.1.20261201T000000000001Z.xml")
        for part in (None, "", "pages/x.parquet", "pages/sn1_1900-01-01_ed-1.two.20261201T000000Z.parquet",
                     "pages/sn1_1900-01-01_ed-1.n.1.later.parquet"):
            with self.subTest(part=part):
                self.assertIsNone(feed.alto_name({**row, "source_part": part}))

    @unittest.skipUnless(importlib.util.find_spec("pyarrow"), "PyArrow required")
    def test_a_page_goes_out_with_the_alto_of_the_reading_it_carries(self):
        texts = self.ours_store([("r1", "one", {}), ("r2", "two", {})])
        self.revoke(node="two")
        p = {"doc_id": self.PAGE, "scan": "x.jpg"}
        with mock.patch.object(feed, "fetch_scan", return_value=b""), \
                mock.patch.object(feed, "page_jpeg", return_value=(b"jpg", (10, 10))):
            ours = texts.ours("sn1", {self.PAGE})[self.PAGE]
            *_, sent, alto = feed.prepare_page("http://scan", texts, p, "loc", None, ours)
            self.assertEqual(sent["readers"][-1]["text"], "text of r1")
            self.assertEqual(Path(alto).read_text(), "r1")
            # With no reading of ours to send, no ALTO goes either.
            self.assertIsNone(feed.prepare_page("http://scan", texts, p, "loc", None, None)[-1])

    @unittest.skipUnless(importlib.util.find_spec("pyarrow"), "PyArrow required")
    def test_a_bad_revocation_stops_the_run(self):
        texts = self.ours_store([("r1", "one", {})])
        pages = {"doc_ids": [self.PAGE]}
        for fields in [
            {}, {"node": " "}, {"node": 3}, {"nodes": ["one"]}, {"reason": "", "node": "one"},
            {"reference": None, "node": "one"}, pages, {**pages, "at": "2026-12-28T00:00:00Z"},
            {"doc_ids": [], "at": "2026-12-28T00:00:00Z", "source": "s"},
            {"doc_ids": [" x"], "at": "2026-12-28T00:00:00Z", "source": "s"},
            {"doc_hashes": ["ABC"], "at": "2026-12-28T00:00:00Z", "source": "s"},
            {"hosts": []}, {"hosts": ["7"]}, {"hosts": [2**64]}, {"column_cut_reread": "ab"}, {"from": "2026-12-28T00:00:00"},
            {"from": "2026-12-28T00:00:00.0000001Z"},
            {"from": "2026-12-28T00:00Z"}, {"from": "2026-12-28"}, {"from": "20261228T000000Z"},
            {"from": "2026-12-28T00:00:00+24:00"}, {"from": "2026-12-28T00:00:00+01:60"},
            {"from": "2026-12-28T00:00:00+01:00:30"}, {"from": "2026-12-28T00:00:00,5Z"},
            {"from": "soon"}, {"from": "2026-12-28T00:00:00Z", "to": "2026-12-27T00:00:00Z"},
        ]:
            with self.subTest(fields=fields):
                self.revoke(**fields)
                with self.assertRaisesRegex(feed.BadRevocation, "revoked/a.json"):
                    texts.ours("sn1", {self.PAGE})
        for text in ("{", '{"reason": "bad", "reference": "#1", "node": "one", "node": "two"}'):
            with self.subTest(text=text):
                (self.root / "curated/ocr-local/revoked/a.json").write_text(text)
                with self.assertRaises(feed.BadRevocation):
                    texts.ours("sn1", {self.PAGE})

    @unittest.skipUnless(importlib.util.find_spec("pyarrow"), "PyArrow required")
    def test_parallel_readers_load_a_revocation_once(self):
        texts = self.ours_store([("r1", "one", {})])
        self.revoke(node="other")
        readers = 4
        loads, real = [], feed.Revocation

        def slow(fields):
            loads.append(fields)
            threading.Event().wait(0.05)  # long enough for the other readers to arrive
            return real(fields)

        slow.fields = real.fields
        with mock.patch.object(feed, "Revocation", slow), ThreadPoolExecutor(readers) as pool:
            got = list(pool.map(lambda _: texts.ours("sn1", {self.PAGE}), range(readers)))
        self.assertEqual(len(loads), 1)
        self.assertTrue(all(self.PAGE in g for g in got))

    def test_a_fresh_state_is_not_overdue(self):
        state = self.root / "state"
        state.mkdir()
        self.assertLess(feed.time.time() - feed.last_chunk_at(str(state)), 60)
        self.assertEqual(feed.read_lines(state / "chunks.txt"), set())


class LoadTest(unittest.TestCase):
    def test_numbers_from_strings_and_nan(self):
        self.assertEqual(loader.num("0.25"), 0.25)
        self.assertIsNone(loader.num(float("nan")))
        self.assertIsNone(loader.num("none"))
        self.assertEqual(loader.integer("12.0"), 12)

    def test_upsert_sql_copies_then_inserts(self):
        sql = loader.upsert_sql("pages", ["doc_id", "lang"], ["doc_id"], [("a", None), ("b", "eng")])
        self.assertIn("COPY t_load (doc_id, lang) FROM STDIN WITH (FORMAT csv);\na,\nb,eng\n\\.\n", sql)
        self.assertIn("ON CONFLICT (doc_id) DO UPDATE SET lang = EXCLUDED.lang", sql)
        self.assertEqual(loader.upsert_sql("pages", ["doc_id"], ["doc_id"], []), "")

    def test_results_split_into_pages_and_readers(self):
        rows = [
            {"doc_id": "sn1_1900-01-01_ed-1_seq-1", "reader": "loc-hist", "blocks": 0, "est_cer": "0.2",
             "pairs_json": '{"as": {"cer_sym": 0.5}}', "job_id": "j", "outcome": "ok"},
            {"doc_id": "sn1_1900-01-01_ed-1_seq-1", "reader": "as", "blocks": 0, "est_cer": None,
             "pairs_json": None, "job_id": "j", "outcome": "ok"},
        ]
        units, scores = loader.result_rows(rows, "v1-test")
        self.assertEqual(len(units), 1)
        self.assertEqual(units[0][loader.UNIT_COLS.index("readers")], 2)
        self.assertFalse(units[0][loader.UNIT_COLS.index("has_alto")])
        self.assertEqual([s[2] for s in scores], ["loc-hist", "as"])
        self.assertEqual(scores[0][loader.SCORE_COLS.index("est_cer")], 0.2)

    def test_vlm_rows_carry_the_files_crop_resolution(self):
        # #968 A/B: a full-resolution table tags its VLM readers' rows full; the others, and every
        # table from before (no metadata), stay half.
        doc = "sn1_1900-01-01_ed-1_seq-1"
        rows = [{"doc_id": doc, "reader": r, "blocks": 0, "est_cer": "0.1", "pairs_json": None,
                 "job_id": "j", "outcome": "ok"} for r in ("loc-hist", "ours-tesseract", "qwen", "vlm")]
        res = loader.SCORE_COLS.index("crop_res")
        _, scores = loader.result_rows(rows, "x08-eng", "full")
        self.assertEqual({s[2]: s[res] for s in scores},
                         {"loc-hist": "half", "ours-tesseract": "half", "qwen": "full", "vlm": "full"})
        _, scores = loader.result_rows(rows, "old")
        self.assertEqual({s[res] for s in scores}, {"half"})

    def test_agreement_rows_map_loc_and_as_to_a_and_b(self):
        x = {"doc_id": "sn1_1900-01-01_ed-1_seq-1", "batch": "b", "batch_version": 1, "metric_version": 1,
             "cer_loc": 0.7, "cer_as": 0.6, "local_cer_sym": 0.05, "matched_loc": 0.9, "matched_as": 0.99,
             "loc_words": 100, "as_words": 90}
        rows = loader.agreement_rows([x, dict(x, local_cer_sym=0.06), {"doc_id": "bad"}], "text-agreement-v1")
        self.assertEqual(len(rows), 1)
        r = dict(zip(loader.AGREE_COLS, rows[0]))
        self.assertEqual((r["reader_a"], r["reader_b"]), ("loc-hist", "as"))
        self.assertEqual((r["cer_a"], r["cer_b"], r["local_cer_sym"]), (0.7, 0.6, 0.06))
        self.assertEqual((r["matched_a"], r["words_b"]), (0.9, 90))

    def test_hat_v2_tables_keep_both_versions_and_v1_tables_fill_v1(self):
        base = {"doc_id": "sn1_1900-01-01_ed-1_seq-1", "reader": "loc-hist", "outcome": "ok", "job_id": "j",
                "blocks": 1, "pairs_json": None}
        v2 = dict(base, hat_version=2, est_cer="0.1", est_cer_v1="0.4", matched="0.7",
                  hat_determined=True, hat_determined_v1=False, hat_pairs_json='{"b": 1, "a": 2}')
        units, scores = loader.result_rows([v2], "v1-test")
        u = dict(zip(loader.UNIT_COLS, units[0]))
        r = dict(zip(loader.SCORE_COLS, scores[0]))
        self.assertEqual((u["hat_version"], u["hat_determined_v1"], u["hat_pairs"]), (2, False, '{"a": 2, "b": 1}'))
        self.assertEqual((r["est_cer"], r["est_cer_v1"], r["matched"]), (0.1, 0.4, 0.7))
        units, scores = loader.result_rows([dict(base, est_cer="0.3", hat_determined=True)], "v1-old")
        u = dict(zip(loader.UNIT_COLS, units[0]))
        r = dict(zip(loader.SCORE_COLS, scores[0]))
        self.assertEqual((u["hat_version"], u["hat_determined_v1"]), (1, True))
        self.assertEqual((r["est_cer"], r["est_cer_v1"], r["matched"]), (0.3, 0.3, None))

    def test_loc_word_confidence_rows(self):
        x = {"doc_id": "sn1_1900-01-01_ed-1_seq-1", "batch": "b", "batch_version": 2, "words": 10,
             "words_with_wc": 9, "wc_mean": 0.81, "wc_median": 0.9, "wc_below": 0.1, "wc_threshold": 0.5,
             "software": "ABBYY", "archive": "b_ver02.tar.bz2"}
        rows = loader.locwc_rows([x, dict(x, wc_mean=0.7), {"doc_id": "nope", "batch": "b"}])
        self.assertEqual(len(rows), 1)
        r = dict(zip(loader.LOCWC_COLS, rows[0]))
        self.assertEqual((r["batch_version"], r["wc_mean"], r["words"]), (2, 0.7, 10))

    def test_damage_keeps_one_row_a_page(self):
        import datetime

        x = {"doc_id": "sn1_1900-01-01_ed-1_seq-1", "batch": "b", "batch_version": 1, "lccn": "sn1",
             "date": datetime.date(1900, 1, 1), "edition": 1, "seq": 1, "lang": "eng", "damage_rate": 0.4}
        pages, damage = loader.damage_rows([x, dict(x, damage_rate=0.5)], "damage-v2")
        self.assertEqual(len(pages), 1)
        self.assertEqual(damage[0][loader.DAMAGE_COLS.index("damage_rate")], 0.5)


class ReceiveOwnerTest(unittest.TestCase):
    def test_a_file_already_the_owners_is_not_chowned(self):
        # Each chown on the share is a synchronous write; a chunk's walk meets thousands of files.
        with tempfile.TemporaryDirectory() as d:
            path = Path(d, "page.json")
            path.write_text("{}")
            info = os.lstat(path)
            with mock.patch.object(receive.os, "lchown") as chown:
                with mock.patch.object(receive, "OWNER", info.st_uid), \
                        mock.patch.object(receive.os, "lstat", return_value=mock.Mock(st_uid=info.st_uid, st_gid=info.st_uid)):
                    receive.own(str(path))
                chown.assert_not_called()
                with mock.patch.object(receive, "OWNER", info.st_uid + 1):
                    receive.own(str(path))
                chown.assert_called_once_with(str(path), info.st_uid + 1, info.st_uid + 1)


if __name__ == "__main__":
    unittest.main()


class ListedLanguageSelectTest(unittest.TestCase):
    """The English pilot and the French list of #1867 select by their own language."""

    def select(self, damage, **flags):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = [{"doc_id": f"sn1_1900-01-0{i}_ed-1_seq-1", "batch": "xx_test", "batch_version": 1,
                     "bytes": 10, "sha256": "a" * 64, "path": "x.jpg"} for i in range(1, len(damage) + 1)]
            (root / "index.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
            (root / "dsn").write_text("postgres://x\n")
            csv_out = "".join(f"{r['doc_id']},{lang},0.5\n" for r, lang in zip(rows, damage))
            args = types.SimpleNamespace(index=str(root / "index.jsonl"), staged=None, curated=str(root),
                                         out=str(root / "out.jsonl"), count=10, order="damage",
                                         damage_dsn_file=str(root / "dsn"), **flags)
            done = types.SimpleNamespace(returncode=0, stdout=csv_out, stderr="")
            with mock.patch("subprocess.run", return_value=done), contextlib.redirect_stdout(io.StringIO()):
                feed.cmd_select(args)
            return [json.loads(line)["lang"] for line in (root / "out.jsonl").read_text().splitlines()]

    def test_english_takes_only_pages_classified_as_english(self):
        damage = ["eng", "", "und", "xyz", "fra"]
        self.assertEqual(self.select(damage, language="eng"), ["eng", "eng", "eng", "eng"])
        self.assertEqual(self.select(damage, language="eng", classified=True), ["eng"])

    def test_a_language_alias_selects_its_iso_code(self):
        self.assertEqual(self.select(["fra", "eng"], language="fre"), ["fra"])
        self.assertEqual(self.select(["fra", "eng"], language="fra"), ["fra"])
