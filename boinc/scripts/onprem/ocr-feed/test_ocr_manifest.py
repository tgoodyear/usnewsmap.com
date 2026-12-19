"""Tests for the OCR prefetch manifest builder (#1055)."""
import contextlib
import datetime as dt
import importlib.util
import io
import threading
import os
import unittest
from pathlib import Path
from unittest import mock
import tempfile
import types
import json

spec = importlib.util.spec_from_file_location("ocr_manifest", Path(__file__).resolve().parent / "ocr_manifest.py")
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
UTC = dt.timezone.utc


def read_parquet(data):
    """Read parquet bytes through a buffer that PyArrow owns.

    pq.read_table(pa.BufferReader(data)) over Python bytes lets a PyArrow worker thread hold a
    reference to the bytes. When that thread drops it after the interpreter has begun to shut
    down, it cannot take the GIL, its thread is exited inside C++ code and the process aborts
    with "terminate called without an active exception" after the tests passed (exit status 134,
    about one run in ten under CPU load). A copy in PyArrow's own memory has no Python object
    to release.
    """
    import pyarrow as pa
    import pyarrow.parquet as pq

    sink = pa.BufferOutputStream()
    sink.write(data)
    return pq.read_table(pa.BufferReader(sink.getvalue()))


def q(doc, reason, hour, batch="b"):
    return {"doc_id": doc, "batch": batch, "batch_version": 1, "reason": reason, "language": "eng",
            "queued_at": dt.datetime(2026, 10, 24, hour, tzinfo=UTC)}


_SETTINGS = mock.patch.dict(os.environ, {"SERVER_HOST": "settings.example.invalid", "SERVER_CT": "103",
                                         "SCAN_SERVER": "http://scan.example.invalid:8380"})


def setUpModule():
    """The scripts have no built-in server host, container or scan server: the tests set them."""
    _SETTINGS.start()


def tearDownModule():
    _SETTINGS.stop()


class PendingTest(unittest.TestCase):
    def test_users_first_and_finished_pages_left_out(self):
        queued = [q("sn1_1900-01-01_ed-1_seq-1", "bulk", 1), q("sn1_1900-01-01_ed-1_seq-2", "user", 5),
                  q("sn1_1900-01-01_ed-1_seq-3", "user", 2), q("sn1_1900-01-01_ed-1_seq-4", "user", 1)]
        outcomes = [{"doc_id": "sn1_1900-01-01_ed-1_seq-4", "outcome": "imported",
                     "at": dt.datetime(2026, 10, 24, 3, tzinfo=UTC)}]
        got = [x["doc_id"][-5:] for x in m.pending(queued, outcomes, ["user", "bulk"])]
        self.assertEqual(got, ["seq-3", "seq-2", "seq-1"])

    def test_a_page_queued_again_after_its_outcome_counts(self):
        queued = [q("sn1_1900-01-01_ed-1_seq-1", "user", 1), q("sn1_1900-01-01_ed-1_seq-1", "user", 6)]
        outcomes = [{"doc_id": "sn1_1900-01-01_ed-1_seq-1", "outcome": "imported",
                     "at": dt.datetime(2026, 10, 24, 3, tzinfo=UTC)}]
        self.assertEqual(len(m.pending(queued, outcomes, ["user"])), 1)

    def test_later_outcomes_end_a_page_but_an_unroutable_dead_letter_does_not(self):
        at = dt.datetime(2026, 10, 24, 3, tzinfo=UTC)
        queued = [q("sn1_1900-01-01_ed-1_seq-1", "user", 1), q("sn1_1900-01-01_ed-1_seq-2", "user", 1),
                  q("sn1_1900-01-01_ed-1_seq-3", "user", 1)]
        outcomes = [
            {"doc_id": "sn1_1900-01-01_ed-1_seq-1", "outcome": "not_sent", "cause": None, "at": at},
            {"doc_id": "sn1_1900-01-01_ed-1_seq-2", "outcome": "dead_lettered", "cause": "max_dequeues", "at": at},
            {"doc_id": "sn1_1900-01-01_ed-1_seq-3", "outcome": "dead_lettered", "cause": "unroutable", "at": at},
        ]
        got = [x["doc_id"][-5:] for x in m.pending(queued, outcomes, ["user"])]
        self.assertEqual(got, ["seq-3"])

    def test_reasons_not_asked_for_and_bad_ids_are_left_out(self):
        queued = [q("sn1_1900-01-01_ed-1_seq-1", "bulk", 1), q("not a page", "user", 1)]
        self.assertEqual(m.pending(queued, [], ["user"]), [])

    def test_rows_carry_the_manifest_columns(self):
        r = m.row_of(q("sn83030193_1918-01-28_ed-2_seq-1", "user", 1, batch="nn_keddy"),
                     {"sn83030193_1918-01-28_ed-2_seq-1": {"lang": "eng", "decision": "detected", "damage_rate": 0.31}})
        self.assertEqual((r["lccn"], r["edition"], r["seq"], r["damage_rate"]), ("sn83030193", 2, 1, 0.31))
        self.assertEqual(r["item_url"], "https://www.loc.gov/item/sn83030193/1918-01-28/ed-2/")
        r = m.row_of(q("sn1_1900-01-01_ed-1_seq-1", "user", 1), {})
        self.assertEqual((r["lang"], r["decision"], r["damage_rate"]), ("eng", "detected", 0.0))


class LocalLakeTest(unittest.TestCase):
    def test_the_on_prem_ledger_is_read_from_its_directory(self):
        import pyarrow as pa
        import pyarrow.parquet as pq

        with tempfile.TemporaryDirectory() as lake_dir, tempfile.TemporaryDirectory() as state:
            today = dt.datetime.now(UTC).date().isoformat()
            day = Path(lake_dir, "ocr-local", "queued", today)
            day.mkdir(parents=True)
            pq.write_table(pa.table({"doc_id": ["sn1_1900-01-01_ed-1_seq-1"], "reason": ["user"]}),
                           day / "run-a.parquet")
            (day / ".run-b.parquet.tmp").write_bytes(b"partial")
            lake = m.open_lake(lake_dir)
            self.assertIsInstance(lake, m.LocalLake)
            self.assertIsInstance(m.open_lake("https://example.blob.core.windows.net/curated"), m.Lake)
            rows = m.cached_rows(lake, state, "queued", 14, ["doc_id", "reason"])
            self.assertEqual(rows, [{"doc_id": "sn1_1900-01-01_ed-1_seq-1", "reason": "user"}])
            self.assertEqual(m.cached_rows(lake, state, "outcomes", 14, ["doc_id"]), [])

    def test_a_ledger_root_without_ocr_local_fails_the_run(self):
        with tempfile.TemporaryDirectory() as empty:
            with self.assertRaises(SystemExit):
                m.open_lake(empty)
            with self.assertRaises(SystemExit):
                m.open_lake(empty + "/missing")


class OcrClaimTest(unittest.TestCase):
    def test_queued_pages_already_on_the_scan_server_are_claimed_even_while_a_manifest_is_fetched(self):
        on, off, ended = "sn1_1900-01-01_ed-1_seq-1", "sn1_1900-01-01_ed-1_seq-2", "sn1_1900-01-01_ed-1_seq-3"
        with tempfile.TemporaryDirectory() as d:
            Path(d, "last.json").write_text(json.dumps({
                "name": "queue-ocr-x", "at": dt.datetime.now(UTC).isoformat(), "pairs": [["b", off]]}))
            Path(d, "ocr-docs.txt").write_text(f"{off}\n{ended}\n")
            a = types.SimpleNamespace(state=d, reasons="user,bulk", scan_server="http://s", curated_url="http://c",
                                      days=14, max_pages=10, curated_copy=d, what_if=False)
            # ended's scan is on the server too, but OCR has finished with it: not claimed, and
            # no longer active though OCR once asked for it.
            rows = {"queued": [q(on, "user", 1), q(off, "user", 2), q(ended, "user", 3)],
                    "outcomes": [{"doc_id": ended, "outcome": "not_sent", "cause": None,
                                  "at": dt.datetime(2026, 10, 24, 4, tzinfo=UTC)}]}
            refreshed = []

            def cached(lake, state, kind, *a):
                refreshed.append((kind, lake is not None))
                return rows[kind]

            index = {("b", d): {"doc_id": d, "batch": "b"} for d in (on, ended)}
            with mock.patch.object(m, "staged_pairs", return_value=index), \
                    mock.patch.object(m, "available", return_value=True), \
                    mock.patch.object(m, "Lake"), \
                    mock.patch.object(m, "cached_rows", side_effect=cached), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                m.cmd_build(a)
                m.cmd_build(a)
            self.assertEqual(Path(d, "ocr-docs.txt").read_text().split(), [off, ended, on])
            self.assertEqual(Path(d, "ocr-active.txt").read_text().split(), sorted([off, on]))
            self.assertIn("still being fetched", out.getvalue())
            # Claims see what was queued, and what OCR finished, since the manifest went out.
            self.assertEqual(refreshed, [("queued", True), ("outcomes", True)] * 2)

    def test_a_new_claim_needs_its_scan_on_the_server_and_one_already_made_stands(self):
        old, on, gone, later = (f"sn1_1900-01-01_ed-1_seq-{n}" for n in (1, 2, 3, 4))
        for name, check, want in (
                ("answered", lambda server, row: row["doc_id"] == on, [old, on]),
                # No answer for on: it and the rest are claimed unchecked.
                ("no answer", mock.Mock(side_effect=m.urllib.error.URLError("timed out")), [old, on, gone, later])):
            with self.subTest(name), tempfile.TemporaryDirectory() as d:
                Path(d, "last.json").write_text(json.dumps({
                    "name": "queue-ocr-x", "at": dt.datetime.now(UTC).isoformat(), "pairs": [["b", "x"]]}))
                Path(d, "ocr-docs.txt").write_text(f"{old}\n")
                a = types.SimpleNamespace(state=d, reasons="user", scan_server="http://s", curated_url="http://c",
                                          days=14, max_pages=10, curated_copy=d, what_if=False)
                docs = (old, on, gone) if name == "answered" else (old, on, gone, later)
                checked = []

                def available(server, row):
                    checked.append(row["doc_id"])
                    return check(server, row)

                with mock.patch.object(m, "staged_pairs",
                                       return_value={("b", x): {"doc_id": x, "batch": "b"} for x in docs}), \
                        mock.patch.object(m, "available", side_effect=available), \
                        mock.patch.object(m, "Lake"), \
                        mock.patch.object(m, "cached_rows", side_effect=lambda lake, state, kind, *x:
                                          [q(x, "user", 1) for x in docs] if kind == "queued" else []), \
                        contextlib.redirect_stdout(io.StringIO()):
                    m.cmd_build(a)
                self.assertEqual(Path(d, "ocr-docs.txt").read_text().split(), want)
                self.assertEqual(Path(d, "ocr-active.txt").read_text().split(), sorted(want))
                self.assertEqual(checked, [on, gone] if name == "answered" else [on])

    def test_build_checks_scans_side_by_side_and_keeps_the_queue_s_order(self):
        docs = [f"sn1_1900-01-01_ed-1_seq-{n}" for n in range(1, 1201)]
        index = {("b", x): {"doc_id": x, "batch": "b"} for n, x in enumerate(docs) if n % 2 == 0}
        there = {x for n, x in enumerate(docs) if n % 4 == 0}
        checked = []
        # The first two checks wait for each other: one at a time, the barrier times out.
        meet, calls, guard = threading.Barrier(2, timeout=5), [0], threading.Lock()

        def available(server, row):
            with guard:
                calls[0] += 1
                first_two = calls[0] <= 2
                checked.append(row["doc_id"])
            if first_two:
                meet.wait()
            return row["doc_id"] in there

        with tempfile.TemporaryDirectory() as d:
            a = types.SimpleNamespace(state=d, reasons="user", scan_server="http://s", curated_url="http://c",
                                      days=14, max_pages=300, curated_copy=d, what_if=True, check_workers=4)
            with mock.patch.object(m, "staged_pairs", return_value=index), \
                    mock.patch.object(m, "available", side_effect=available), \
                    mock.patch.object(m, "Lake"), \
                    mock.patch.object(m, "damage_of", return_value={}), \
                    mock.patch.object(m, "manifest_bytes", return_value=b"p") as manifest, \
                    mock.patch.object(m, "CHECK_CHUNK", 7), \
                    mock.patch.object(m, "cached_rows", side_effect=lambda lake, state, kind, *x:
                                      [q(x, "user", 1) for x in docs] if kind == "queued" else []), \
                    contextlib.redirect_stdout(io.StringIO()):
                m.cmd_build(a)
        order = [r["doc_id"] for r in m.pending([q(x, "user", 1) for x in docs], [], ["user"])]
        want = [x for x in order if x not in there][:300]
        self.assertEqual([r["doc_id"] for r in manifest.call_args.args[0]], want)
        # Only indexed pages are looked up, and no further than the chunk that filled the manifest.
        self.assertTrue(set(checked) <= {d for _, d in index})
        self.assertLess(len(checked), 300 + 7)

    def test_a_missing_scan_is_looked_up_once_a_fetch_and_a_run_s_lookups_are_bounded(self):
        a_, b_, c_ = (f"sn1_1900-01-01_ed-1_seq-{n}" for n in (1, 2, 3))
        index = {("b", x): {"doc_id": x, "batch": "b", "fetched_at": "t1"} for x in (a_, b_, c_)}
        there, checked = set(), []

        def available(server, row):
            checked.append(row["doc_id"])
            return row["doc_id"] in there

        with tempfile.TemporaryDirectory() as d:
            Path(d, "last.json").write_text(json.dumps({
                "name": "queue-ocr-x", "at": dt.datetime.now(UTC).isoformat(), "pairs": [["b", "x"]]}))
            a = types.SimpleNamespace(state=d, reasons="user", scan_server="http://s", curated_url="http://c",
                                      days=14, max_pages=10, curated_copy=d, what_if=False)

            def run(**limits):
                checked.clear()
                with mock.patch.object(m, "staged_pairs", return_value=index), \
                        mock.patch.object(m, "available", side_effect=available), \
                        mock.patch.object(m, "Lake"), \
                        mock.patch.object(m, "cached_rows", side_effect=lambda lake, state, kind, *x:
                                          [q(x, "user", 1) for x in (a_, b_, c_)] if kind == "queued" else []), \
                        mock.patch.multiple(m, **{"MAX_CLAIM_CHECKS": 2, "CLAIM_CHECK_SECS": 60, **limits}), \
                        contextlib.redirect_stdout(io.StringIO()):
                    m.cmd_build(a)
                return list(checked)

            self.assertEqual(run(CLAIM_CHECK_SECS=0), [])
            self.assertEqual(run(), [a_, b_])
            self.assertEqual(run(), [c_])
            self.assertEqual(run(), [])
            self.assertEqual(Path(d, "ocr-active.txt").read_text(), "")
            # b is fetched again: looked up again, and claimed.
            index[("b", b_)] = {**index[("b", b_)], "fetched_at": "t2"}
            there.add(b_)
            self.assertEqual(run(), [b_])
            self.assertEqual(Path(d, "ocr-active.txt").read_text().split(), [b_])
            self.assertEqual(Path(d, "claim-misses.txt").read_text().split(), [a_, "t1", c_, "t1"])

    def test_a_new_manifest_s_pages_are_active_claims_at_once(self):
        doc = "sn1_1900-01-01_ed-1_seq-4"
        with tempfile.TemporaryDirectory() as d:
            a = types.SimpleNamespace(state=d, reasons="user", scan_server="http://s", curated_url="http://c",
                                      days=14, max_pages=10, curated_copy=d, what_if=False)
            resp = mock.MagicMock(status=201)
            resp.__enter__.return_value = resp
            with mock.patch.object(m, "staged_pairs", return_value={}), \
                    mock.patch.object(m, "Lake"), \
                    mock.patch.object(m, "cached_rows",
                                      side_effect=lambda lake, state, kind, *x: [q(doc, "user", 1)] if kind == "queued" else []), \
                    mock.patch.object(m, "damage_of", return_value={}), \
                    mock.patch.object(m, "manifest_bytes", return_value=b"x"), \
                    mock.patch.object(m.urllib.request, "urlopen", return_value=resp), \
                    contextlib.redirect_stdout(io.StringIO()):
                m.cmd_build(a)
            self.assertEqual(Path(d, "ocr-docs.txt").read_text().split(), [doc])
            self.assertEqual(Path(d, "ocr-active.txt").read_text().split(), [doc])

    def test_claims_are_published_under_the_quality_follower_s_lock(self):
        on = "sn1_1900-01-01_ed-1_seq-1"
        with tempfile.TemporaryDirectory() as d:
            lock = Path(d, "follower/kept.tsv.lock")
            a = types.SimpleNamespace(state=d, reasons="user", scan_server="http://s", curated_url="http://c",
                                      days=14, max_pages=10, curated_copy=d, what_if=False, claims_lock=str(lock))
            # A manifest still being fetched: only the claim of on, already on the scan server.
            Path(d, "last.json").write_text(json.dumps({
                "name": "queue-ocr-x", "at": dt.datetime.now(UTC).isoformat(),
                "pairs": [["b", "sn1_1900-01-01_ed-1_seq-2"]]}))
            waiting, real = threading.Event(), m.fcntl.flock

            def flock(f, op):
                waiting.set()
                return real(f, op)

            lock.parent.mkdir()
            with open(lock, "a") as held, \
                    mock.patch.object(m, "staged_pairs", return_value={("b", on): {"doc_id": on, "batch": "b"}}), \
                    mock.patch.object(m, "available", return_value=True), \
                    mock.patch.object(m, "Lake"), \
                    mock.patch.object(m, "cached_rows", side_effect=lambda lake, state, kind, *x:
                                      [q(on, "user", 1)] if kind == "queued" else []), \
                    mock.patch.object(m.fcntl, "flock", flock), \
                    contextlib.redirect_stdout(io.StringIO()):
                real(held, m.fcntl.LOCK_EX)
                t = threading.Thread(target=m.cmd_build, args=(a,))
                t.start()
                self.assertTrue(waiting.wait(5))
                self.assertFalse(Path(d, "ocr-docs.txt").exists() or Path(d, "ocr-active.txt").exists())
                real(held, m.fcntl.LOCK_UN)
                t.join(10)
            self.assertEqual(Path(d, "ocr-active.txt").read_text().split(), [on])


def ranked(doc, batch, lccn, decade, rank):
    return [doc, batch, "1", "detected", "0.5", lccn, decade, str(rank)]


class PickIssuesTest(unittest.TestCase):
    rows = [
        # Rank 1 of each stratum, worst first: an issue of title a (two pages), one of b.
        ranked("a_1900-01-01_ed-1_seq-1", "x_a_ver01", "a", "1900", 1),
        ranked("a_1900-01-01_ed-1_seq-2", "x_a_ver01", "a", "1900", 1),
        ranked("b_1910-05-01_ed-1_seq-1", "x_b_ver01", "b", "1910", 1),
        # Rank 2: the next issue of each.
        ranked("a_1901-02-02_ed-1_seq-1", "x_a_ver01", "a", "1900", 2),
        ranked("b_1911-05-01_ed-2_seq-1", "x_b_ver01", "b", "1910", 2),
        ranked("b_1911-05-01_ed-2_seq-2", "x_b_ver01", "b", "1910", 2),
    ]

    def docs(self, picked):
        return [r[0] for r in picked]

    def test_whole_issues_round_robin(self):
        got = m.pick_issues(self.rows, set(), set(), strata=1, max_pages=100)
        self.assertEqual(self.docs(got), ["a_1900-01-01_ed-1_seq-1", "a_1900-01-01_ed-1_seq-2",
                                          "b_1910-05-01_ed-1_seq-1"])
        got = m.pick_issues(self.rows, set(), set(), strata=2, max_pages=100)
        self.assertEqual(len(got), 6)

    def test_a_done_issue_gives_way_and_done_pages_are_left_out(self):
        queued = {"b_1910-05-01_ed-1_seq-1"}
        index = {("x_a_ver01", "a_1900-01-01_ed-1_seq-2")}
        got = m.pick_issues(self.rows, queued, index, strata=1, max_pages=100)
        self.assertEqual(self.docs(got), ["a_1900-01-01_ed-1_seq-1", "b_1911-05-01_ed-2_seq-1",
                                          "b_1911-05-01_ed-2_seq-2"])

    def test_an_issue_is_never_split_by_the_cap(self):
        got = m.pick_issues(self.rows, set(), set(), strata=2, max_pages=4)
        # a's first issue (2), b's first (1), then a's second (1) fits; b's second (2) doesn't.
        self.assertEqual(len(got), 4)
        self.assertNotIn("b_1911-05-01_ed-2_seq-1", self.docs(got))
        got = m.pick_issues(self.rows, set(), set(), strata=1, max_pages=1)
        self.assertEqual(self.docs(got), ["a_1900-01-01_ed-1_seq-1", "a_1900-01-01_ed-1_seq-2"])

    def test_batches_file(self):
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".tsv", delete=False) as f:
            f.write("# probe\nak_goat_ver01\t200\t2026-10-25T20:51:39Z\nak_albatross_ver01\t403\tt\n"
                    "curiv_joshuaTree_ver01\n")
        self.assertEqual(m.read_batches(f.name), {"ak_goat_ver01", "curiv_joshuaTree_ver01"})
        self.assertEqual(m.batch_pair("ak_arcticfox_ver02"), ("ak_arcticfox", 2))
        with open(f.name, "w") as g:
            g.write("x'; drop table y; --\n")
        with self.assertRaises(SystemExit):
            m.read_batches(f.name)


class HeldOnlyTest(unittest.TestCase):
    """build-quality --held-only (#2139): the same ranking, only pages already on disk."""
    rows = [
        ranked("a_1900-01-01_ed-1_seq-1", "x_a_ver01", "a", "1900", 1) + ["ger"],
        ranked("a_1900-01-01_ed-1_seq-2", "x_a_ver01", "a", "1900", 1) + ["ger"],
        ranked("b_1910-05-01_ed-1_seq-1", "x_b_ver01", "b", "1910", 1) + [""],
        ranked("b_1911-05-01_ed-2_seq-1", "x_b_ver01", "b", "1910", 2) + ["eng"],
    ]

    @staticmethod
    def line(doc, batch):
        return {"doc_id": doc, "batch": batch, "bytes": 9, "sha256": "a" * 64, "fetched_at": "t"}

    def index(self, *pairs):
        return {(batch, doc): self.line(doc, batch) for doc, batch in pairs}

    def test_only_pages_on_disk_are_taken_and_an_issue_with_none_gives_way(self):
        index = self.index(("a_1900-01-01_ed-1_seq-2", "x_a_ver01"), ("b_1910-05-01_ed-1_seq-1", "x_b_ver01"),
                           ("b_1911-05-01_ed-2_seq-1", "x_b_ver01"))
        # b's first issue is indexed but its scan is gone: its stratum takes the next issue.
        gone = {"b_1910-05-01_ed-1_seq-1"}
        got = m.pick_held_issues(self.rows, set(), index, lambda row: None if row["doc_id"] in gone else "keep",
                                 strata=1, max_pages=100)
        self.assertEqual([(r[0], st) for r, st in got],
                         [("a_1900-01-01_ed-1_seq-2", "keep"), ("b_1911-05-01_ed-2_seq-1", "keep")])
        # Queued pages are left out, and nothing on disk means nothing taken.
        got = m.pick_held_issues(self.rows, {"a_1900-01-01_ed-1_seq-2"}, index, lambda row: "buffer",
                                 strata=1, max_pages=100)
        self.assertEqual([r[0] for r, _ in got], ["b_1910-05-01_ed-1_seq-1"])
        self.assertEqual(m.pick_held_issues(self.rows, set(), {}, lambda row: "keep", 1, 100), [])

    def test_a_held_page_line_carries_its_set_language_and_tag(self):
        r = self.rows[0]
        page = m.held_page(r, "buffer", self.line(r[0], r[1]), m.HELD_ONLY)
        self.assertEqual(page["scan"], "buffer/x_a_ver01/a/1900-01-01/1/1.jpg")
        self.assertEqual((page["lang"], page["selection"], page["damage_rate"]), ("deu", "held-only-v1", 0.5))
        self.assertEqual(m.held_page(self.rows[2], "keep", self.line(*self.rows[2][:2]), m.HELD_ONLY)["lang"], "eng")

    def test_a_language_the_feed_does_not_know_reads_as_english(self):
        r = list(self.rows[0])
        for raw, want in (("und", "eng"), ("", "eng"), ("zzz", "eng"), ("fre", "fra"), ("srp", "srp")):
            r[-1] = raw
            self.assertEqual(m.held_page(r, "keep", self.line(r[0], r[1]), m.HELD_ONLY)["lang"], want, raw)
        # The same normalisation as quality_feed.py, which stages the page.
        path = Path(__file__).resolve().parent.parent / "quality-feed"
        feed_spec = importlib.util.spec_from_file_location("quality_feed_for_test", path / "quality_feed.py")
        feed = importlib.util.module_from_spec(feed_spec)
        import sys
        sys.path.insert(0, str(path))
        try:
            feed_spec.loader.exec_module(feed)
        finally:
            sys.path.remove(str(path))
        self.assertEqual((m.ALL_LANGS, m.LANG_ALIASES), (feed.ALL_LANGS, feed.LANG_ALIASES))
        for raw in ("und", None, "", "ger", "fre", "cze", "rum", "yid", "xyz"):
            self.assertEqual(m.lang_of(raw), feed.lang_of(raw), raw)

    def test_the_cap_counts_only_pages_left_after_the_scan_checks(self):
        rows = [
            ranked("a_1900-01-01_ed-1_seq-1", "x_a_ver01", "a", "1900", 1),
            ranked("b_1910-05-01_ed-1_seq-1", "x_b_ver01", "b", "1910", 1),
            ranked("b_1910-05-01_ed-1_seq-2", "x_b_ver01", "b", "1910", 1),
            ranked("b_1910-05-01_ed-1_seq-3", "x_b_ver01", "b", "1910", 1),
        ]
        index = self.index(*[(r[0], r[1]) for r in rows])
        # b's issue has three indexed pages but only one on disk: it fits a cap of 2.
        gone = {"b_1910-05-01_ed-1_seq-2", "b_1910-05-01_ed-1_seq-3"}
        got = m.pick_held_issues(rows, set(), index, lambda row: None if row["doc_id"] in gone else "keep",
                                 strata=1, max_pages=2)
        self.assertEqual([r[0] for r, _ in got], ["a_1900-01-01_ed-1_seq-1", "b_1910-05-01_ed-1_seq-1"])

    def run_build(self, folder, staged=None, what_if=False):
        a = types.SimpleNamespace(state=folder, batches=None, scan_server="http://scan", dsn="test", strata=1,
                                  slack=20, max_pages=100, held_only=True, non_english=False, what_if=what_if)
        csv_rows = "".join(",".join(r) + "\n" for r in self.rows)
        index = self.index(*[(r[0], r[1]) for r in self.rows])
        requests = []

        def urlopen(request, timeout):
            requests.append(request)
            response = io.BytesIO()
            response.status = 201
            return response

        with mock.patch.object(m, "staged_pairs", return_value=index), \
                mock.patch.object(m, "scan_set_of", return_value="keep"), \
                mock.patch.object(m, "staged_share", return_value=staged) as share, \
                mock.patch.object(m.urllib.request, "urlopen", side_effect=urlopen), \
                mock.patch.object(m, "manifest_bytes", return_value=b"parquet") as manifest, \
                mock.patch("subprocess.run", return_value=types.SimpleNamespace(
                    returncode=0, stdout=csv_rows, stderr="")) as psql, \
                contextlib.redirect_stdout(io.StringIO()):
            m.cmd_build_held(a)
        return requests, manifest, psql, share

    def test_a_tagged_manifest_and_tagged_pages_then_it_waits_for_staging(self):
        with tempfile.TemporaryDirectory() as folder:
            requests, manifest, psql, _ = self.run_build(folder)
            self.assertIn("NOT EXISTS (SELECT FROM quality.staging g", psql.call_args.args[0][-1])
            self.assertEqual(manifest.call_args.kwargs["selection"], "held-only-v1")
            self.assertEqual(len(requests), 1)
            self.assertIn("/manifests/queue-quality-held-", requests[0].full_url)
            pages = [json.loads(line) for line in Path(folder, "held-only-pages.jsonl").read_text().splitlines()]
            self.assertEqual({p["selection"] for p in pages}, {"held-only-v1"})
            self.assertEqual(len(pages), 3)  # strata 1: both of a's first issue, b's first
            last = json.loads(Path(folder, "last-held.json").read_text())
            self.assertEqual(len(last["docs"]), 3)
            # Next run: the last manifest's pages aren't staged yet, so nothing new.
            requests, _, psql, share = self.run_build(folder, staged=1)
            self.assertEqual(requests, [])
            psql.assert_not_called()
            self.assertEqual(sorted(share.call_args.args[1]), sorted(last["docs"]))
            # Once 90% are staged it goes on; the pages it queued are left out.
            requests, manifest, _, _ = self.run_build(folder, staged=3)
            self.assertEqual([r["doc_id"] for r in manifest.call_args.args[0]], ["b_1911-05-01_ed-2_seq-1"])

    def test_what_if_writes_nothing(self):
        with tempfile.TemporaryDirectory() as folder:
            requests, _, _, _ = self.run_build(folder, what_if=True)
            self.assertEqual(requests, [])
            self.assertFalse(Path(folder, "held-only-pages.jsonl").exists())

    def test_held_only_and_non_english_are_refused_together(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            m.main(["build-quality", "--state", "/tmp/x", "--dsn", "d", "--held-only", "--non-english"])

    @unittest.skipUnless(importlib.util.find_spec("pyarrow"), "PyArrow required for manifest compatibility")
    def test_the_selection_tag_is_manifest_metadata(self):
        r = self.rows[0]
        row = m.row_of({"doc_id": r[0], "batch": r[1], "batch_version": 1, "language": "eng"},
                       {r[0]: {"lang": "eng", "decision": "detected", "damage_rate": 0.5}})
        meta = read_parquet(m.manifest_bytes([row], selection=m.HELD_ONLY)).schema.metadata
        self.assertEqual(meta[b"usnm.format"], b"usnm-prefetch-manifest/1")
        self.assertEqual(meta[b"usnm.selection"], b"held-only-v1")
        self.assertNotIn(b"usnm.selection", read_parquet(m.manifest_bytes([row])).schema.metadata)
        with self.assertRaises(ValueError):
            m.manifest_bytes([row], selection="Bad Tag")


class NonEnglishTest(unittest.TestCase):
    def test_scored_nonenglish_pages_keep_language_and_page_damage_order(self):
        with tempfile.TemporaryDirectory() as folder:
            a = types.SimpleNamespace(state=folder, batches=None, scan_server="http://scan", dsn="test",
                                      strata=1, slack=20, max_pages=2, non_english=True, what_if=True,
                                      quarantine_root=folder)
            # The SQL itself orders individual pages, not language medians or strata,
            # and deliberately does not exclude already image-scored/staged pages.
            rows = ("sn1_1900-01-02_ed-1_seq-3,xx_test,1,detected,0.8,sn1,1900,srp\n"
                    "sn2_1900-01-02_ed-1_seq-1,xx_other,1,detected,0.6,sn2,1900,rus\n")
            run = types.SimpleNamespace(returncode=0, stdout=rows)
            with mock.patch.object(m, "staged_pairs", return_value={
                ("xx_test", "sn1_1900-01-02_ed-1_seq-3"): {"doc_id": "sn1_1900-01-02_ed-1_seq-3"}}), \
                    mock.patch.object(m, "available", return_value=False) as availability, \
                    mock.patch("subprocess.run", return_value=run) as psql, \
                    mock.patch.object(m, "manifest_bytes", return_value=b"parquet") as manifest:
                m.cmd_build_quality(a)
            query = psql.call_args.kwargs["input"]
            self.assertIn("ORDER BY s.damage_rate DESC NULLS LAST, s.doc_id", query)
            self.assertNotIn("has_image_features", query)
            self.assertNotIn("sn1_1900-01-02_ed-1_seq-3\n\\.", query)
            self.assertEqual(availability.call_args.kwargs["sets"], ("keep",))
            self.assertNotIn("-c", psql.call_args.args[0])
            self.assertEqual([r["lang"] for r in manifest.call_args.args[0]], ["srp", "rus"])
            self.assertEqual([r["damage_rate"] for r in manifest.call_args.args[0]], [0.8, 0.6])
            self.assertFalse(Path(folder, "last-quality.json").exists())

    def test_consumed_history_does_not_count_as_recovered_keep_scan(self):
        with tempfile.TemporaryDirectory() as folder:
            doc = "sn1_1900-01-02_ed-1_seq-3"
            Path(folder, "last-quality.json").write_text(json.dumps({
                "name": "queue-quality-qwen-test", "at": dt.datetime.now(UTC).isoformat(),
                "pairs": [["xx_test", doc]]}))
            a = types.SimpleNamespace(state=folder, batches=None, scan_server="http://scan",
                                      non_english=True, quarantine_root=folder)
            with mock.patch.object(m, "staged_pairs", return_value={("xx_test", doc): {}}), \
                    mock.patch.object(m, "available", return_value=False), \
                    mock.patch("subprocess.run", side_effect=AssertionError("queued ahead of recovery")):
                m.cmd_build_quality(a)


class QuarantineExclusionTest(unittest.TestCase):
    class DecoderError(Exception):
        original_type = "OSError"

    @staticmethod
    def page(seq):
        return {"doc_id": f"sn1_1900-01-02_ed-1_seq-{seq}", "batch": "xx_test", "batch_version": 1,
                "bytes": 12, "sha256": "a" * 64, "lang": "rus", "damage_rate": 0.8,
                "scan": f"buffer/xx_test/sn1/1900-01-02/1/{seq}.jp2"}

    @unittest.skipUnless(importlib.util.find_spec("pyarrow"), "PyArrow required for manifest compatibility")
    def test_quarantines_are_excluded_and_only_an_ordinary_manifest_is_published(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            quarantine = m.load_scan_quarantine()
            blocked = [self.page(1), self.page(2)]
            for campaign, page in zip(("cpu-test", "qwen-test"), blocked):
                for _ in range(3):
                    quarantine.record_failure(root / campaign, page, self.DecoderError("broken stream"),
                                              {"pillow": "test", "codec": "jpg_2000"})
                record = quarantine.quarantined(root / campaign)[0]
                self.assertEqual(record["refetch_state"], "manual_review")
                self.assertIsNone(record["manifest_body"])

            healthy = self.page(3)
            candidates = "".join(f"{page['doc_id']},xx_test,1,detected,0.8,sn1,1900,rus\n"
                                 for page in [*blocked, healthy])
            requests = []

            def urlopen(request, timeout):
                requests.append(request)
                response = io.BytesIO()
                response.status = 201
                return response

            for what_if in (True, False):
                args = types.SimpleNamespace(state=str(root / f"builder-{what_if}"), dsn="test",
                                             scan_server="http://scan", max_pages=10, strata=1,
                                             batches=None, non_english=True, what_if=what_if,
                                             quarantine_root=folder)
                with self.subTest(what_if=what_if), \
                        mock.patch.object(m, "staged_pairs", return_value={}), \
                        mock.patch.object(m.urllib.request, "urlopen", side_effect=urlopen), \
                        mock.patch("subprocess.run", return_value=types.SimpleNamespace(
                            returncode=0, stdout=candidates, stderr="")) as psql, \
                        contextlib.redirect_stdout(io.StringIO()):
                    m.cmd_build_quality(args)
                    for page in blocked:
                        self.assertIn(page["doc_id"] + "\n", psql.call_args.kwargs["input"])
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0].get_method(), "PUT")
            self.assertIn("/manifests/queue-quality-qwen-", requests[0].full_url)
            table = read_parquet(requests[0].data)
            self.assertEqual(table.schema.metadata[b"usnm.format"], b"usnm-prefetch-manifest/1")
            self.assertEqual([row["doc_id"] for row in table.to_pylist()], [healthy["doc_id"]])

    def test_quarantine_appearing_during_selection_is_excluded_before_publication(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            blocked, healthy = self.page(1), self.page(2)
            quarantine = m.load_scan_quarantine()
            error = self.DecoderError("broken stream")
            for _ in range(2):
                quarantine.record_failure(root / "qwen-test", blocked, error, {"pillow": "test"})
            candidates = "".join(f"{page['doc_id']},xx_test,1,detected,0.8,sn1,1900,rus\n"
                                 for page in (blocked, healthy))
            read_quarantines, reads = quarantine.quarantined_documents, []

            def observe(path):
                result = read_quarantines(path)
                reads.append(result)
                if len(reads) == 2:
                    quarantine.record_failure(root / "qwen-test", blocked, error, {"pillow": "test"})
                return result

            response = io.BytesIO()
            response.status = 201
            args = types.SimpleNamespace(state=str(root / "builder"), dsn="test", scan_server="http://scan",
                                         max_pages=10, strata=1, batches=None, non_english=True,
                                         what_if=False, quarantine_root=folder)
            with mock.patch.object(m, "load_scan_quarantine", return_value=quarantine), \
                    mock.patch.object(quarantine, "quarantined_documents", side_effect=observe), \
                    mock.patch.object(m, "staged_pairs", return_value={}), \
                    mock.patch.object(m, "manifest_bytes", return_value=b"parquet") as manifest, \
                    mock.patch.object(m.urllib.request, "urlopen", return_value=response) as publish, \
                    mock.patch("subprocess.run", return_value=types.SimpleNamespace(
                        returncode=0, stdout=candidates, stderr="")), \
                    contextlib.redirect_stdout(io.StringIO()):
                m.cmd_build_quality(args)
            self.assertEqual([row["doc_id"] for row in manifest.call_args.args[0]], [healthy["doc_id"]])
            self.assertEqual(publish.call_count, 1)
            self.assertEqual(reads, [set(), set(), {blocked["doc_id"]}])

    def test_quarantine_transition_waits_for_inflight_manifest_publication(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            page = self.page(1)
            quarantine = m.load_scan_quarantine()
            error = self.DecoderError("broken stream")
            for _ in range(2):
                quarantine.record_failure(root / "cpu-test", page, error, {"pillow": "test"})
            candidates = f"{page['doc_id']},xx_test,1,detected,0.8,sn1,1900,rus\n"
            args = types.SimpleNamespace(state=str(root / "builder"), dsn="test", scan_server="http://scan",
                                         max_pages=10, strata=1, batches=None, non_english=True,
                                         what_if=False, quarantine_root=folder)
            put_entered, release_put, writer_started, writer_done = (threading.Event() for _ in range(4))
            errors, requests = [], []

            def urlopen(request, timeout):
                requests.append(request)
                put_entered.set()
                if not release_put.wait(5):
                    raise TimeoutError("test did not release manifest PUT")
                response = io.BytesIO()
                response.status = 201
                return response

            def build():
                try:
                    m.cmd_build_quality(args)
                except BaseException as exc:
                    errors.append(exc)

            def record():
                writer_started.set()
                try:
                    quarantine.record_failure(root / "cpu-test", page, error, {"pillow": "test"})
                except BaseException as exc:
                    errors.append(exc)
                finally:
                    writer_done.set()

            builder = threading.Thread(target=build, daemon=True)
            writer = threading.Thread(target=record, daemon=True)
            with mock.patch.object(m, "staged_pairs", return_value={}), \
                    mock.patch.object(m, "manifest_bytes", return_value=b"parquet"), \
                    mock.patch.object(m.urllib.request, "urlopen", side_effect=urlopen), \
                    mock.patch("subprocess.run", return_value=types.SimpleNamespace(
                        returncode=0, stdout=candidates, stderr="")), \
                    contextlib.redirect_stdout(io.StringIO()):
                builder.start()
                try:
                    self.assertTrue(put_entered.wait(5), "builder did not reach manifest PUT")
                    writer.start()
                    self.assertTrue(writer_started.wait(5))
                    self.assertFalse(writer_done.wait(0.3), "quarantine committed during manifest publication")
                finally:
                    release_put.set()
                    builder.join(5)
                    if writer_started.is_set():
                        writer.join(5)
            self.assertFalse(builder.is_alive())
            self.assertFalse(writer.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(len(requests), 1)
            self.assertEqual(quarantine.quarantined(root / "cpu-test")[0]["refetch_state"], "manual_review")

    def test_failed_manifest_publication_releases_quarantine_lock(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            page = self.page(1)
            quarantine = m.load_scan_quarantine()
            error = self.DecoderError("broken stream")
            for _ in range(2):
                quarantine.record_failure(root / "cpu-test", page, error, {"pillow": "test"})
            candidates = f"{page['doc_id']},xx_test,1,detected,0.8,sn1,1900,rus\n"
            args = types.SimpleNamespace(state=str(root / "builder"), dsn="test", scan_server="http://scan",
                                         max_pages=10, strata=1, batches=None, non_english=True,
                                         what_if=False, quarantine_root=folder)
            with mock.patch.object(m, "staged_pairs", return_value={}), \
                    mock.patch.object(m, "manifest_bytes", return_value=b"parquet"), \
                    mock.patch.object(m.urllib.request, "urlopen", side_effect=OSError("network down")), \
                    mock.patch("subprocess.run", return_value=types.SimpleNamespace(
                        returncode=0, stdout=candidates, stderr="")), \
                    contextlib.redirect_stdout(io.StringIO()), \
                    self.assertRaisesRegex(OSError, "network down"):
                m.cmd_build_quality(args)
            writer = threading.Thread(target=quarantine.record_failure,
                                      args=(root / "cpu-test", page, error, {"pillow": "test"}), daemon=True)
            writer.start()
            writer.join(5)
            self.assertFalse(writer.is_alive(), "failed publication kept the quarantine lock")
            self.assertEqual(quarantine.quarantined(root / "cpu-test")[0]["refetch_state"], "manual_review")

    def test_nonenglish_acquisition_requires_readable_quarantine_root(self):
        with tempfile.TemporaryDirectory() as folder:
            args = types.SimpleNamespace(state=folder, scan_server="http://scan", non_english=True,
                                         quarantine_root=str(Path(folder) / "missing"))
            with self.assertRaises(FileNotFoundError):
                m.cmd_build_quality(args)

    def test_repair_queue_option_is_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()) as output, self.assertRaises(SystemExit) as error:
            m.main(["build-quality", "--state", "unused", "--dsn", "unused", "--non-english",
                    "--queue-decode-repairs", "on"])
        self.assertEqual(error.exception.code, 2)
        self.assertIn("--queue-decode-repairs", output.getvalue())


class ScanServerSettingTest(unittest.TestCase):
    """--scan-server, else SCAN_SERVER, else an error: the script has no built-in scan server."""

    def run_main(self, env, *argv):
        without = {k: v for k, v in os.environ.items() if k != "SCAN_SERVER"}
        with mock.patch.dict(os.environ, {**without, **env}, clear=True), mock.patch.object(m, "cmd_build") as build, \
                mock.patch.object(m, "cmd_build_quality") as quality, contextlib.redirect_stderr(io.StringIO()) as err:
            try:
                m.main(list(argv))
                code = None
            except SystemExit as exit:
                code = exit.code
        return code, err.getvalue(), build, quality

    def test_the_environment_is_used_when_there_is_no_flag(self):
        for argv, which in ((["build", "--state", "x"], 2), (["build-quality", "--state", "x", "--dsn", "d"], 3)):
            with self.subTest(argv=argv):
                code, _, build, quality = self.run_main({"SCAN_SERVER": "http://env.example.invalid:1"}, *argv)
                self.assertIsNone(code)
                called = build if which == 2 else quality
                self.assertEqual(called.call_args.args[0].scan_server, "http://env.example.invalid:1")

    def test_the_flag_wins(self):
        code, _, build, _ = self.run_main({"SCAN_SERVER": "http://env.example.invalid:1"}, "build", "--state", "x",
                                          "--scan-server", "http://flag.example.invalid:2")
        self.assertEqual(build.call_args.args[0].scan_server, "http://flag.example.invalid:2")

    def test_with_neither_it_names_both_and_builds_nothing(self):
        for argv in (["build", "--state", "x"], ["build-quality", "--state", "x", "--dsn", "d"]):
            with self.subTest(argv=argv):
                code, err, build, quality = self.run_main({}, *argv)
                self.assertEqual(code, 2)
                self.assertIn("--scan-server", err)
                self.assertIn("SCAN_SERVER", err)
                build.assert_not_called()
                quality.assert_not_called()


if __name__ == "__main__":
    unittest.main()
