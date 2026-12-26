"""Tests for the scan confirmation list, with a throwaway scan tree."""
import contextlib
import fcntl
import importlib.util
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("scan_confirm", HERE / "scan_confirm.py")
sc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sc)

SHA = {n: f"{n:064x}" for n in range(1, 60)}
NOW = time.time()


class Tree:
    def __init__(self, base):
        self.base = Path(base)
        self.hot = self.base / "hot"
        self.cold = self.base / "cold"
        for root in (self.hot, self.cold):
            (root / "keep").mkdir(parents=True)
            (root / "buffer").mkdir()
            (root / "keep" / "b_other").mkdir()  # a root with no batch at all is refused
        self.rows = []
        self.out = self.base / "out" / "confirmed.txt"
        self.state = self.base / "out" / "state"

    def scan(self, root, set_, n, *, batch="b_one", seq=1, ext="jp2", sidecar_sha=None, data=b"x" * 10,
             listed=True, fmt=None, link=None):
        doc = f"sn1_1890-01-0{n % 9 + 1}_ed-1_seq-{seq}"
        rel = Path(set_) / batch / "sn1" / f"1890-01-0{n % 9 + 1}" / "1"
        if link:  # the batch directory is a symlink into another root, as scan-cold-mover leaves it
            d = root / set_ / batch
            if not d.exists() and not d.is_symlink():
                os.symlink(link / set_ / batch, d)
            real = link / rel
        else:
            real = root / rel
        real.mkdir(parents=True, exist_ok=True)
        (real / f"{seq}.{ext}").write_bytes(data)
        (real / f"{seq}.{ext}.json").write_text(json.dumps({"sha256": sidecar_sha or SHA[n]}))
        if listed:
            self.rows.append({"doc_id": doc, "batch": batch, "format": fmt or ("jp2" if ext == "jp2" else "jpeg"),
                              "sha256": SHA[n], "bytes": len(data)})

    def publish(self, *extra):
        index = self.base / "index.jsonl"
        index.write_text("".join(json.dumps(r) + "\n" for r in self.rows) + '{"torn": ')
        out = self.out
        out.parent.mkdir(exist_ok=True)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            sc.main(["publish", "--index", str(index), "--root", str(self.hot), "--root", str(self.cold),
                     "--out", str(out), "--workers", "2", *extra])
        lines = out.read_text().splitlines()
        return json.loads(lines[0][2:]), lines[1:], json.loads(buf.getvalue())

    def step(self, *extra, at=0):
        """A run with the state, `at` hours from now: (the printed summary, the scans listed)."""
        with mock.patch.object(sc.time, "time", lambda: NOW + at * 3600), \
                contextlib.redirect_stderr(io.StringIO()):
            _, shas, printed = self.publish("--state", str(self.state), *extra)
        return printed, [int(s, 16) for s in shas]

    def files(self):
        return self.out.read_bytes(), self.state.read_bytes()


class Publish(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = Tree(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_keep_buffer_jpeg_and_cold_scans_are_confirmed(self):
        self.t.scan(self.t.hot, "keep", 1)
        self.t.scan(self.t.hot, "buffer", 2, batch="b_two")
        self.t.scan(self.t.hot, "keep", 3, ext="jpg")
        self.t.scan(self.t.cold, "buffer", 4, batch="b_cold")
        # moved to /cold, with a symlink left in the hot tree
        self.t.scan(self.t.hot, "buffer", 5, batch="b_moved", link=self.t.cold)
        header, shas, printed = self.t.publish()
        self.assertEqual(shas, sorted(SHA[n] for n in range(1, 6)))
        self.assertEqual((header["rows"], header["confirmed"], header["missing"]), (5, 5, 0))
        self.assertEqual(printed["step"], "scan-confirm")

    def test_a_listed_scan_with_no_file_is_left_out_and_counted(self):
        self.t.scan(self.t.hot, "keep", 1)
        self.t.scan(self.t.hot, "buffer", 2, listed=True)
        for p in (self.t.hot / "buffer").rglob("*.jp2*"):
            p.unlink()  # deleted before 8 November: the index still lists it
        header, shas, _ = self.t.publish()
        self.assertEqual(shas, [SHA[1]])
        self.assertEqual((header["confirmed"], header["missing"]), (1, 1))

    def test_a_file_of_another_size_or_digest_is_not_confirmed(self):
        self.t.scan(self.t.hot, "keep", 1, sidecar_sha=SHA[9])  # sidecar names another digest
        self.t.scan(self.t.hot, "keep", 2, batch="b_two")
        self.t.rows[-1]["bytes"] = 99  # the index gives another size
        self.t.scan(self.t.hot, "keep", 3, batch="b_three", data=b"")  # empty
        self.t.rows[-1]["bytes"] = 10
        header, shas, _ = self.t.publish()
        self.assertEqual(shas, [])
        self.assertEqual(header["missing"], 3)

    def test_a_missing_sidecar_is_not_confirmed(self):
        self.t.scan(self.t.hot, "keep", 1)
        (next((self.t.hot / "keep").rglob("*.json"))).unlink()
        self.assertEqual(self.t.publish()[1], [])

    def test_a_digest_listed_twice_is_confirmed_if_any_copy_is(self):
        self.t.scan(self.t.hot, "keep", 1)
        self.t.rows.append(dict(self.t.rows[0], doc_id="sn1_1890-01-02_ed-1_seq-9"))  # no such file
        header, shas, _ = self.t.publish()
        self.assertEqual((shas, header["missing"]), ([SHA[1]], 0))

    def test_odd_rows_are_missing_not_fatal_and_cannot_escape_the_root(self):
        self.t.scan(self.t.hot, "keep", 1)
        self.t.rows += [{"doc_id": "../../x_1890-01-01_ed-1_seq-1", "batch": "b", "sha256": SHA[2], "bytes": 1},
                        {"doc_id": "sn1_1890-01-01_ed-1_seq-1", "batch": "../keep/b_one", "sha256": SHA[3], "bytes": 1},
                        {"doc_id": None, "batch": 5, "sha256": "short", "bytes": "x"}]
        header, shas, _ = self.t.publish()
        self.assertEqual(shas, [SHA[1]])
        self.assertEqual(header["missing"], 3)

    def test_a_root_without_keep_or_buffer_is_refused(self):
        with self.assertRaises(SystemExit):
            sc.main(["publish", "--index", str(self.t.base / "i"), "--root", self.tmp.name,
                     "--out", str(self.t.base / "o")])

    def test_the_list_is_what_the_retention_step_reads(self):
        """The two halves agree on the format: handoff_retention accepts what this writes."""
        hr_spec = importlib.util.spec_from_file_location("handoff_retention", HERE / "handoff_retention.py")
        hr = importlib.util.module_from_spec(hr_spec)
        hr_spec.loader.exec_module(hr)
        self.t.scan(self.t.hot, "keep", 1)
        self.t.publish()
        digests = hr.load_confirmed(str(self.t.base / "out" / "confirmed.txt"), 3600, time.time())
        self.assertEqual(digests, {SHA[1]})


class Incremental(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.t = t = Tree(self.tmp.name)
        t.scan(t.hot, "keep", 1, batch="b_one")
        t.scan(t.hot, "keep", 2, batch="b_one")
        t.scan(t.hot, "buffer", 3, batch="b_two")
        t.scan(t.cold, "buffer", 4, batch="b_cold")
        t.scan(t.hot, "keep", 5, batch="b_one")
        self.file(t.hot, "keep", "b_one", 5).unlink()  # listed, and not there

    def file(self, root, set_, batch, n, ext="jp2"):
        return root / set_ / batch / "sn1" / f"1890-01-0{n % 9 + 1}" / "1" / f"1.{ext}"

    def refused(self, *extra, at=1):
        """The run stops and leaves the list and the state as they were."""
        before = self.t.files()
        with self.assertRaises(SystemExit) as e:
            self.t.step(*extra, at=at)
        self.assertIn("nothing written", str(e.exception))
        self.assertEqual(self.t.files(), before)
        self.assertEqual(sorted(p.name for p in self.t.out.parent.iterdir()), ["confirmed.txt", "state"])
        return str(e.exception)

    def test_a_second_run_looks_at_no_row(self):
        first, shas = self.t.step()
        self.assertEqual((first["full"], first["full_reason"], first["checked"]), (True, "no state yet", 5))
        self.assertEqual(shas, [1, 2, 3, 4])
        with mock.patch.object(sc, "confirmed", side_effect=AssertionError("a row was looked at")):
            second, shas = self.t.step(at=6)
        self.assertEqual((second["full"], second["checked"], second["batches_changed"]), (False, 0, 0))
        self.assertEqual((second["confirmed"], second["missing"], shas), (4, 1, [1, 2, 3, 4]))
        self.assertEqual(second["last_full"], sc.utc(NOW))
        self.assertEqual(second["generated"], sc.utc(NOW + 6 * 3600))

    def test_a_new_row_is_looked_at_and_an_unverified_one_is_not_listed(self):
        self.t.step()
        self.t.scan(self.t.hot, "keep", 6, batch="b_new")
        self.t.scan(self.t.hot, "keep", 7, batch="b_new", sidecar_sha=SHA[9])
        got, shas = self.t.step(at=6)
        self.assertEqual((got["checked"], shas), (2, [1, 2, 3, 4, 6]))

    def test_a_row_whose_fields_changed_is_a_new_row(self):
        self.t.step()
        self.t.rows[0]["bytes"] = 99
        got, shas = self.t.step("--max-drop-percent", "100", at=6)
        self.assertEqual(shas, [2, 3, 4])

    def test_a_row_that_leaves_the_index_leaves_the_list(self):
        self.t.scan(self.t.hot, "keep", 6, batch="b_one")
        self.t.step()
        self.t.rows.pop(0)
        self.t.rows.append({"pad": "x" * 400})  # the index is no shorter
        _, shas = self.t.step("--max-drop-percent", "100", at=6)
        self.assertEqual(shas, [2, 3, 4, 6])

    def test_an_unfinished_line_is_read_when_it_is_whole(self):
        self.t.step()
        self.t.scan(self.t.hot, "keep", 6, batch="b_one", seq=2)
        row = self.t.rows.pop()
        index = self.t.base / "index.jsonl"
        text = "".join(json.dumps(r) + "\n" for r in self.t.rows) + json.dumps(row)
        real = Path.write_text
        with mock.patch.object(Path, "write_text", lambda p, d: real(p, text if p == index else d)):
            _, shas = self.t.step(at=6)
        self.assertEqual(shas, [1, 2, 3, 4])
        self.t.rows.append(row)
        _, shas = self.t.step(at=7)
        self.assertEqual(shas, [1, 2, 3, 4, 6])

    def test_a_single_scan_that_goes_is_noticed_by_the_next_full_pass(self):
        self.t.step()
        self.file(self.t.hot, "keep", "b_one", 1).unlink()
        got, shas = self.t.step(at=167)
        self.assertEqual((got["full"], shas), (False, [1, 2, 3, 4]))
        got, shas = self.t.step("--max-drop-percent", "100", at=168)
        self.assertEqual((got["full_reason"], shas), ("due", [2, 3, 4]))
        self.assertEqual(got["last_full"], sc.utc(NOW + 168 * 3600))

    def test_incremental_runs_do_not_put_off_the_full_pass(self):
        self.t.step("--full-hours", "10")
        self.t.step("--full-hours", "10", at=6)
        self.assertTrue(self.t.step("--full-hours", "10", at=12)[0]["full"])

    def test_a_clock_set_back_makes_the_pass_full(self):
        self.t.step()
        self.assertEqual(self.t.step(at=-5)[0]["full_reason"], "due")

    def test_full_can_be_asked_for(self):
        self.t.step()
        self.assertEqual(self.t.step("--full", at=1)[0]["full_reason"], "--full")

    def test_a_batch_that_goes_is_noticed_by_the_next_run(self):
        self.t.step()
        shutil.rmtree(self.t.hot / "buffer" / "b_two")
        got, shas = self.t.step("--max-drop-percent", "100", at=1)
        self.assertEqual((got["full"], got["batches_vanished"], shas), (False, 1, [1, 2, 4]))

    def test_a_title_removed_from_a_batch_is_noticed_by_the_next_run(self):
        self.t.step()
        shutil.rmtree(self.t.hot / "keep" / "b_one" / "sn1")
        self.assertEqual(self.t.step("--max-drop-percent", "100", at=1)[1], [3, 4])

    def test_a_batch_the_mover_moves_stays_listed_and_is_checked_where_it_is(self):
        self.t.step()
        hot, cold = self.t.hot / "buffer" / "b_two", self.t.cold / "buffer" / "b_two"
        shutil.copytree(hot, cold)  # both copies, before the mover deletes the first
        got, shas = self.t.step(at=1)
        self.assertEqual((got["checked"], shas), (1, [1, 2, 3, 4]))
        shutil.rmtree(hot)
        # Between the delete and the link. Here b_two is a third of the root's batches.
        got, shas = self.t.step("--max-drop-percent", "50", at=2)
        self.assertEqual((got["batches_vanished"], shas), (1, [1, 2, 3, 4]))
        os.symlink(cold, hot)
        got, shas = self.t.step(at=3)
        self.assertEqual(shas, [1, 2, 3, 4])
        self.assertEqual(self.t.step(at=4)[0]["checked"], 0)

    def test_a_move_that_lost_a_scan_is_noticed(self):
        self.t.step()
        hot, cold = self.t.hot / "buffer" / "b_two", self.t.cold / "buffer" / "b_two"
        shutil.move(hot, cold)
        self.file(self.t.cold, "buffer", "b_two", 3).unlink()
        os.symlink(cold, hot)
        self.assertEqual(self.t.step("--max-drop-percent", "100", at=1)[1], [1, 2, 4])

    def test_a_missing_scan_that_appears_is_found_within_the_missing_hours(self):
        self.t.step()
        self.file(self.t.hot, "keep", "b_one", 5).write_bytes(b"x" * 10)
        got, shas = self.t.step(at=23)
        self.assertEqual((got["checked"], shas), (0, [1, 2, 3, 4]))
        self.assertEqual(got["last_missing_check"], sc.utc(NOW))
        got, shas = self.t.step(at=24)
        self.assertEqual((got["full"], got["checked"], shas), (False, 1, [1, 2, 3, 4, 5]))
        self.assertEqual(got["last_missing_check"], sc.utc(NOW + 24 * 3600))

    def test_a_missing_batch_that_appears_is_found_by_the_next_run(self):
        self.t.scan(self.t.cold, "keep", 6, batch="b_late")
        shutil.move(self.t.cold / "keep" / "b_late", self.t.base / "aside")
        self.assertEqual(self.t.step()[1], [1, 2, 3, 4])
        shutil.move(self.t.base / "aside", self.t.cold / "keep" / "b_late")
        self.assertEqual(self.t.step(at=1)[1], [1, 2, 3, 4, 6])

    def test_a_refetch_checks_the_older_rows_of_the_scan(self):
        self.t.step()
        # The same missing row again: the fetcher has written the file.
        self.file(self.t.hot, "keep", "b_one", 5).write_bytes(b"x" * 10)
        self.t.rows.append(dict(self.t.rows[4]))
        self.assertEqual(self.t.step(at=1)[1], [1, 2, 3, 4, 5])
        # Another digest for a confirmed scan: the file the older row describes was replaced.
        path = self.file(self.t.hot, "keep", "b_one", 1)
        path.with_name("1.jp2.json").write_text(json.dumps({"sha256": SHA[8]}))
        self.t.rows.append(dict(self.t.rows[0], sha256=SHA[8]))
        self.assertEqual(self.t.step("--max-drop-percent", "100", at=2)[1], [2, 3, 4, 5, 8])

    def test_a_failed_look_is_not_remembered(self):
        real = os.stat

        def failing(path, *args, **kwargs):
            if str(path).endswith("b_two/sn1/1890-01-04/1/1.jp2"):
                raise OSError(5, "Input/output error")
            return real(path, *args, **kwargs)
        with mock.patch.object(sc.os, "stat", failing):
            got, shas = self.t.step()
        self.assertEqual((got["unreadable"], got["missing"], shas), (1, 2, [1, 2, 4]))
        got, shas = self.t.step(at=1)
        self.assertEqual((got["checked"], got["unreadable"], shas), (1, 0, [1, 2, 3, 4]))

    def test_a_root_that_is_not_mounted_or_is_empty_changes_nothing(self):
        self.t.step()
        shutil.move(self.t.cold, self.t.base / "aside")
        self.t.cold.mkdir()
        self.assertIn("holds no batch", self.refused())
        (self.t.cold / "keep").mkdir()
        (self.t.cold / "buffer").mkdir()
        self.assertIn("holds no batch", self.refused("--full"))
        self.assertIn("holds no batch", self.refused("--max-drop-percent", "100"))
        (self.t.cold / "keep" / "b_stray").mkdir()  # not the archive, and not quite empty
        self.assertIn("are gone from", self.refused())
        self.t.cold.rename(self.t.base / "stray")
        shutil.move(self.t.base / "aside", self.t.cold)
        self.assertEqual(self.t.step(at=2)[1], [1, 2, 3, 4])

    def test_a_root_that_goes_during_the_pass_changes_nothing(self):
        self.t.step()
        real, cold, aside = sc.confirmed, self.t.cold, self.t.base / "aside"

        def going(row, roots):
            if cold.exists() and not aside.exists():
                cold.rename(aside)
                shutil.copytree(self.t.hot, cold)
            return real(row, roots)
        with mock.patch.object(sc, "confirmed", going):
            self.assertIn("replaced during", self.refused("--full", "--workers", "1", "--max-drop-percent", "100"))

    def test_a_mass_loss_is_refused_without_a_usable_state_too(self):
        self.t.step()
        for n in (1, 2):
            self.file(self.t.hot, "keep", "b_one", n).unlink()
        self.t.state.write_bytes(b"torn")
        self.assertIn("lose 2 of its 4 scans", self.refused())
        got, shas = self.t.step("--max-drop-percent", "100", at=1)
        self.assertEqual(shas, [3, 4])
        self.assertEqual(self.t.step(at=2)[1], [3, 4])  # the smaller list is the new measure

    def test_a_mass_loss_is_refused_without_a_usable_list_too(self):
        self.t.step()
        for n in (1, 2):
            self.file(self.t.hot, "keep", "b_one", n).unlink()
        for n in (6, 7, 8):
            self.t.scan(self.t.hot, "keep", n, batch="b_new")
        self.t.out.write_text("torn")
        self.assertIn("lose 2 of its 4 scans", self.refused("--full"))

    def test_rows_listed_twice_do_not_hide_a_loss(self):
        self.t.rows += [dict(self.t.rows[0])] * 40
        self.t.step()
        self.file(self.t.hot, "keep", "b_one", 2).unlink()
        self.t.out.write_text("torn")
        self.assertIn("lose 1 of its 4 scans", self.refused("--full"))

    def test_added_rows_rewritten_during_the_pass_change_nothing(self):
        self.t.step()
        self.t.scan(self.t.hot, "keep", 6, batch="b_new")
        self.t.scan(self.t.hot, "keep", 7, batch="b_new")
        real_rows, reads, index = sc.index_rows, [], self.t.base / "index.jsonl"

        def rows(f, start, end, digest=None):
            reads.append(start)
            if len(reads) == 2:  # the main read, after the added rows were read
                lines = index.read_bytes().splitlines(True)
                with open(index, "r+b") as out:
                    out.write(b"".join([*lines[:5], lines[6], lines[5], *lines[7:]]))
            return real_rows(f, start, end, digest)
        with mock.patch.object(sc, "index_rows", rows):
            self.assertIn("rewritten during", self.refused())

    def test_a_damaged_list_is_replaced_when_nothing_is_lost(self):
        self.t.step()
        self.t.out.write_text("torn")
        self.assertEqual(self.t.step(at=1)[1], [1, 2, 3, 4])

    def test_two_runs_do_not_work_on_one_list(self):
        self.t.step()
        held = os.open(self.t.out.parent, os.O_RDONLY)  # as a run holds it
        fcntl.flock(held, fcntl.LOCK_EX)
        self.assertIn("another run", self.refused())
        os.close(held)
        self.t.step(at=1)
        self.t.step(at=2)  # the lock went with the run

    def test_an_index_rewritten_during_the_pass_changes_nothing(self):
        self.t.step()
        real, index = sc.why_full, self.t.base / "index.jsonl"

        def rewriting(*args):
            why = real(*args)
            with open(index, "r+b") as f:  # in place, so the open file sees it
                lines = f.read().splitlines(True)
                f.seek(0)
                f.write(b"".join([lines[1], lines[0], *lines[2:]]))
            return why
        with mock.patch.object(sc, "why_full", rewriting):
            self.assertIn("rewritten during", self.refused())

    def test_an_index_replaced_during_the_pass_is_the_next_runs(self):
        self.t.step()
        real, index = sc.why_full, self.t.base / "index.jsonl"

        def replacing(*args):
            why = real(*args)
            (self.t.base / "new").write_text("")
            os.replace(self.t.base / "new", index)
            return why
        with mock.patch.object(sc, "why_full", replacing):
            self.assertEqual(self.t.step(at=1)[1], [1, 2, 3, 4])

    def test_an_emptied_index_is_refused(self):
        self.t.step()
        self.t.rows.clear()
        self.assertIn("lose 4 of its 4 scans", self.refused())

    def test_a_state_that_cannot_be_used_makes_the_pass_full(self):
        self.t.step()
        good = self.t.state.read_bytes()
        first, rest = good.split(b"\n", 1)
        for bad, why in [(b"", "not a state file"), (b"\x00\xff\n" + rest, "not a state file"),
                         (good[:-1], "damaged"), (good.replace(b"b_one", b"b_oni", 1), "damaged"),
                         (first.replace(b" 1 ", b" 2 ") + b"\n" + rest, "another version")]:
            with self.subTest(why):
                self.t.state.write_bytes(bad)
                got, shas = self.t.step(at=1)
                self.assertTrue(got["full"])
                self.assertIn(why, got["full_reason"])
                self.assertEqual(shas, [1, 2, 3, 4])

    def test_a_state_of_other_roots_is_not_used(self):
        self.t.step()
        extra = self.t.base / "extra"
        (extra / "keep" / "b_x").mkdir(parents=True)
        got, _ = self.t.step("--root", str(extra), at=1)
        self.assertEqual(got["full_reason"], "state made with other roots")

    def test_an_index_that_shrank_or_was_rewritten_makes_the_pass_full(self):
        self.t.step()
        self.t.rows.pop()
        self.assertEqual(self.t.step(at=1)[0]["full_reason"], "the index is shorter")
        self.t.rows.insert(0, {"pad": "x"})
        self.assertEqual(self.t.step(at=2)[0]["full_reason"], "the index was rewritten")
        self.t.rows.reverse()  # the same length, ending in a whole line
        self.assertEqual(self.t.step(at=3)[0]["full_reason"], "the index was rewritten")

    def test_without_state_every_pass_is_full_and_no_state_is_written(self):
        self.t.publish()
        _, _, printed = self.t.publish()
        self.assertEqual((printed["full_reason"], printed["checked"]), ("no --state", 5))
        self.assertFalse(self.t.state.exists())

    def test_a_state_that_cannot_be_written_leaves_the_old_list(self):
        self.t.step()
        self.file(self.t.hot, "keep", "b_one", 1).unlink()
        before = self.t.files()
        with mock.patch.object(sc, "save_state", side_effect=OSError("full")), self.assertRaises(OSError):
            self.t.step("--full", "--max-drop-percent", "100", at=1)
        self.assertEqual(self.t.files(), before)

    def test_a_scan_a_list_left_out_does_not_come_back_unchecked(self):
        """A run that stops between the state and the list: the next list is the state's."""
        self.t.step()
        self.file(self.t.hot, "keep", "b_one", 1).unlink()
        real = sc.write_atomic

        def stopping(path, mode, chunks):
            if path == str(self.t.out):
                raise OSError("full")
            real(path, mode, chunks)
        with mock.patch.object(sc, "write_atomic", stopping), self.assertRaises(OSError):
            self.t.step("--full", "--max-drop-percent", "100", at=1)
        got, shas = self.t.step("--max-drop-percent", "100", at=2)
        self.assertEqual((got["full"], shas), (False, [2, 3, 4]))

    def test_new_scans_do_not_hide_a_loss(self):
        self.t.step()
        for n in (1, 2):
            self.file(self.t.hot, "keep", "b_one", n).unlink()
        for n in (6, 7, 8):
            self.t.scan(self.t.hot, "keep", n, batch="b_new")
        self.assertIn("lose 2 of its 4 scans", self.refused("--full"))

    def test_a_batch_whose_look_failed_still_counts_when_it_goes(self):
        self.t.step()
        real = sc.batch_places
        with mock.patch.object(sc, "batch_places", lambda b, r: None if b == "b_two" else real(b, r)):
            got, shas = self.t.step(at=1)
        self.assertEqual((got["checked"], got["batches_vanished"], shas), (1, 0, [1, 2, 3, 4]))
        self.assertEqual(self.t.step(at=2)[0]["checked"], 0)
        # Gone from the first root, with a copy in the second.
        shutil.move(self.t.hot / "buffer" / "b_two", self.t.cold / "buffer" / "b_two")
        self.assertIn("are gone from", self.refused(at=3))

    def test_bad_bounds_are_refused(self):
        for bad in (["--full-hours", "0"], ["--full-hours", "nan"], ["--missing-hours", "inf"],
                    ["--max-drop-percent", "101"], ["--max-drop-percent", "nan"]):
            with self.subTest(bad), self.assertRaises(SystemExit):
                self.t.step(*bad)

    def test_the_unit_can_write_the_state_and_the_list(self):
        words = (HERE / "usnm-scan-confirm.service").read_text().replace("\\\n", " ").split()
        writable = next(w for w in words if w.startswith("ReadWritePaths=")).split("=", 1)[1]
        for flag in ("--out", "--state"):
            self.assertEqual(os.path.dirname(words[words.index(flag) + 1]), writable)


if __name__ == "__main__":
    unittest.main()
