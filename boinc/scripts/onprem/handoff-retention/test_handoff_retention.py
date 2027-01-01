"""Tests for the hand-off retention step, with no BOINC state."""
import argparse
import contextlib
import hashlib
import importlib.util
import io
import errno
import json
import fcntl
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("handoff_retention", HERE / "handoff_retention.py")
hr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hr)

OLD = time.time() - 5 * 3600


class Root:
    def __init__(self, base):
        self.root = Path(base) / "handoff"
        (self.root / "jobs").mkdir(parents=True)
        (self.root / "bundles").mkdir()
        self.journal = Path(base) / "journal.jsonl"
        self.confirmed_path = Path(base) / "confirmed.txt"
        # The digests of scans the storage host has confirmed another copy of.
        self.confirmed = set()
        # The kept store, as scan_confirm.py reads it.
        self.kept = Path(base) / "kept"
        (self.kept / "keep").mkdir(parents=True)
        self.code = None

    def kept_path(self, n, i=0, set_="keep", ext="jp2"):
        """Where the kept store holds scan `i` of bundle `n`."""
        return self.kept / set_ / "b_one" / "sn1" / "1890-01-01" / "1" / f"{n * 100 + i}.{ext}"

    def bundle(self, n, pages=b"scans", age=OLD, scans=None, confirm=True, kept=True):
        """A bundle holding `scans` (default: one scan, `pages`) back to back, with a manifest,
        and (with `kept`) each scan in the kept store."""
        scans = scans or [pages]
        bid = f"{n:064x}"
        d = self.root / "bundles" / bid
        d.mkdir()
        entries, offset = [], 0
        for i, scan in enumerate(scans):
            sha = hashlib.sha256(scan).hexdigest()
            message = {"page": f"sn1/1890-01-01/ed-1/seq-{n * 100 + i}", "batch": "b_one"}
            entries.append({"job": {"scan": {"sha256": sha, "bytes": len(scan)}, "message": message},
                            "offset": offset})
            if kept:
                self.kept_path(n, i).parent.mkdir(parents=True, exist_ok=True)
                self.kept_path(n, i).write_bytes(scan)
            offset += len(scan)
            if confirm:
                self.confirmed.add(sha)
        (d / "ocr_bundle.json").write_text(json.dumps({"v": 1, "id": bid, "pages": entries}))
        (d / "pages").write_bytes(b"".join(scans))
        os.utime(d / "pages", (age, age))
        return bid, d

    def write_confirmed(self, age=0):
        shas = sorted(self.confirmed)
        header = {"v": 1, "confirmed": len(shas)}
        self.confirmed_path.write_text("# " + json.dumps(header) + "\n" + "".join(x + "\n" for x in shas))
        if age:
            t = time.time() - age
            os.utime(self.confirmed_path, (t, t))

    def job(self, n, bundle=None, stage="submitted"):
        d = self.root / "jobs" / f"{n:064x}"
        d.mkdir()
        record = {"job": {}, "stage": stage}
        if bundle:
            record["bundle"] = bundle
        (d / "record.json").write_text(json.dumps(record))
        (d / "page").write_bytes(b"scan")
        return d

    def run(self, *extra):
        if not self.confirmed_path.exists():
            self.write_confirmed()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.code = hr.main(["prune-bundles", "--root", str(self.root), "--journal", str(self.journal),
                                 "--confirmed", str(self.confirmed_path), "--kept-root", str(self.kept), *extra])
        return json.loads(out.getvalue())

    def journal_lines(self):
        return [json.loads(x) for x in self.journal.read_text().splitlines()]


# For a test whose stand-in reader never answers under a short --kept-read-secs: the first look at
# the kept store is a real child under the same limit, and on a busy machine it can take longer
# to start than the limit. That look has its own tests.
FIRST_LOOK_PASSES = mock.patch.object(hr, "check_kept_roots", lambda a: None)

# The command as its own process, for the tests whose run is killed: with FIRST_LOOK_PASSES, and
# with --stall-secs kept for the watch the test names. Any other watch gets a minute, so that a busy
# machine cannot end the run before it gets to the place where it stalls.
STALLS = """
import importlib.util, sys
held, path = sys.argv.pop(1), sys.argv.pop(1)
spec = importlib.util.spec_from_file_location("handoff_retention", path)
hr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hr)
hr.check_kept_roots = lambda a: None
watched = hr.watched
hr.watched = lambda secs, step, what="", until=0.0: watched(secs if what == held else 60, step, what, until)
sys.exit(hr.main(sys.argv[1:]))
"""


def stalling(held, *argv):
    """The command line of a run whose --stall-secs holds only for the watch that says `held`."""
    return [sys.executable, "-I", "-c", STALLS, held, hr.__file__, *argv]


class PruneBundles(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.r = Root(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_dry_run_changes_nothing(self):
        _, d = self.r.bundle(1)
        summary = self.r.run()
        self.assertEqual((summary["bundles"], summary["deleted"]), (1, False))
        self.assertTrue((d / "pages").exists())
        self.assertFalse(self.r.journal.exists())

    def test_frees_pages_only_and_journals_it(self):
        bid, d = self.r.bundle(1, pages=b"x" * 100)
        job = self.r.job(1, bid)
        summary = self.r.run("--delete", "--commit", "abc")
        self.assertEqual((summary["bundles"], summary["deleted"]), (1, True))
        self.assertFalse((d / "pages").exists())
        self.assertTrue((d / "ocr_bundle.json").exists())
        self.assertTrue((job / "page").exists() and (job / "record.json").exists())
        lines = [json.loads(x) for x in self.r.journal.read_text().splitlines()]
        self.assertEqual([x["action"] for x in lines], ["deleting", "deleted"])
        self.assertEqual({x["commit"] for x in lines}, {"abc"})
        self.assertEqual(lines[0]["bytes"], 100)

    def test_a_bundle_no_journal_names_is_freed(self):
        _, d = self.r.bundle(1)
        self.r.job(9)
        self.assertEqual(self.r.run("--delete")["bundles"], 1)
        self.assertFalse((d / "pages").exists())

    def test_keeps_a_bundle_with_a_member_still_being_submitted(self):
        for n, stage in enumerate(["prepared", "reserved", "submitting"], 1):
            bid, d = self.r.bundle(n)
            self.r.job(n, bid, stage)
            self.r.job(n + 10, bid, "submitted")
        summary = self.r.run("--delete")
        self.assertEqual(summary["bundles"], 0)
        self.assertEqual(summary["kept"], {"a member is still before submitted": 3})

    def test_frees_when_every_member_is_submitted_or_later(self):
        bid, d = self.r.bundle(1)
        for n, stage in enumerate(["submitted", "published", "failed"], 1):
            self.r.job(n, bid, stage)
        self.assertEqual(self.r.run("--delete")["bundles"], 1)

    def test_a_new_bundle_is_kept(self):
        _, d = self.r.bundle(1, age=time.time() - 60)
        summary = self.r.run("--delete")
        self.assertEqual(summary["bundles"], 0)
        self.assertTrue((d / "pages").exists())

    def test_hard_linked_or_linked_pages_are_kept(self):
        _, d = self.r.bundle(1)
        os.link(d / "pages", Path(self.tmp.name) / "other")
        _, d2 = self.r.bundle(2)
        (d2 / "pages").unlink()
        os.symlink(Path(self.tmp.name) / "other", d2 / "pages")
        summary = self.r.run("--delete")
        self.assertEqual(summary["bundles"], 0)
        self.assertEqual(sum(summary["kept"].values()), 2)

    def test_an_unreadable_journal_stops_the_run_untouched(self):
        _, d = self.r.bundle(1)
        job = self.r.job(1)
        (job / "record.json").write_text("{not json")
        with self.assertRaises(SystemExit):
            self.r.run("--delete")
        self.assertTrue((d / "pages").exists())

    @mock.patch.object(hr, "ARCHIVE_MOVE_SECS", 0.05)
    def test_a_job_directory_without_its_record_stops_the_run(self):
        _, d = self.r.bundle(1)
        job = self.r.job(1)
        (job / "record.json").unlink()
        with self.assertRaises(SystemExit):
            self.r.run("--delete")
        self.assertTrue((d / "pages").exists())
        (job / "record.json").symlink_to(Path(self.tmp.name) / "missing")
        with self.assertRaises(SystemExit):
            self.r.run("--delete")

    def test_a_job_archived_while_the_jobs_are_read_is_passed_over(self):
        job = self.r.job(1, "first")
        other = self.r.job(2, "second")
        lstat = os.lstat

        def then_archived(path, *args, **kwargs):
            found = lstat(path, *args, **kwargs)
            if str(path) == str(job) and job.is_dir():
                job.rename(Path(self.tmp.name) / "archived")
            return found

        with mock.patch.object(hr.os, "lstat", then_archived):
            held = hr.bundle_stages(str(self.r.root))
        self.assertFalse(job.exists())
        self.assertTrue(other.exists())
        self.assertEqual(held, {"second": {"submitted"}})

    def test_a_job_the_archive_is_still_removing_is_passed_over(self):
        job = self.r.job(1, "first")
        self.r.job(2, "second")
        (job / "record.json").unlink()
        naps = []

        def nap(secs):
            naps.append(secs)
            if len(naps) == 3:
                shutil.rmtree(job)

        with mock.patch.object(hr.time, "sleep", nap):
            held = hr.bundle_stages(str(self.r.root))
        self.assertEqual(len(naps), 3)
        self.assertEqual(held, {"second": {"submitted"}})

    def test_a_job_whose_record_is_saved_during_the_wait_is_read(self):
        job = self.r.job(1, "first")
        saved = (job / "record.json").read_text()
        (job / "record.json").unlink()
        naps = []

        def nap(secs):
            naps.append(secs)
            if len(naps) == 2:
                (job / "record.json").write_text(saved)

        with mock.patch.object(hr.time, "sleep", nap):
            held = hr.bundle_stages(str(self.r.root), poll=0.01)
        self.assertEqual(naps, [0.01, 0.01])
        self.assertEqual(held, {"first": {"submitted"}})

    def test_the_wait_for_a_record_naps_well_inside_a_short_stall_limit(self):
        job = self.r.job(1)
        (job / "record.json").unlink()
        naps = []

        def nap(secs):
            naps.append(secs)
            shutil.rmtree(job)

        with mock.patch.object(hr.time, "sleep", nap), FIRST_LOOK_PASSES:
            self.r.run("--delete", "--kept-read-secs", "1", "--stall-secs", "1.6")
        self.assertEqual(naps, [0.4])

    def test_a_job_directory_that_cannot_be_looked_up_again_stops_the_run(self):
        job = self.r.job(1, "first")
        (job / "record.json").unlink()
        lstat = os.lstat
        looks = []

        def then_unreadable(path, *args, **kwargs):
            if str(path) == str(job):
                looks.append(path)
                if len(looks) > 1:
                    raise OSError(errno.EIO, "Input/output error")
            return lstat(path, *args, **kwargs)

        with mock.patch.object(hr.os, "lstat", then_unreadable):
            with self.assertRaises(SystemExit) as stopped:
                hr.bundle_stages(str(self.r.root))
        self.assertEqual(len(looks), 2)
        self.assertIn("cannot be looked up", str(stopped.exception))

    def test_a_record_that_is_not_a_job_stops_the_run(self):
        _, d = self.r.bundle(1)
        for body in ("null", "[]", '"x"', "{}", '{"stage": "submitted", "bundle": 5}'):
            job = self.r.job(1)
            (job / "record.json").write_text(body)
            with self.assertRaises(SystemExit, msg=body):
                self.r.run("--delete")
            self.assertTrue((d / "pages").exists())
            (job / "record.json").unlink()
            (job / "page").unlink()
            job.rmdir()

    def test_a_stray_file_in_jobs_stops_the_run(self):
        _, d = self.r.bundle(1)
        (self.r.root / "jobs" / "stray").write_text("x")
        with self.assertRaises(SystemExit):
            self.r.run("--delete")
        self.assertTrue((d / "pages").exists())

    def test_bounds(self):
        for n in range(1, 5):
            self.r.bundle(n, pages=b"x" * 10)
        summary = self.r.run("--delete", "--max-bundles", "2")
        self.assertEqual((summary["bundles"], summary["stopped"]), (2, "bound reached"))
        summary = self.r.run("--delete", "--max-bytes", "15")
        self.assertEqual((summary["bundles"], summary["gib"] < 1), (1, True))
        self.assertEqual(sum(1 for p in (self.r.root / "bundles").glob("*/pages")), 1)

    def test_already_freed_and_odd_names_are_skipped(self):
        bid, d = self.r.bundle(1)
        (d / "pages").unlink()
        (self.r.root / "bundles" / "not-a-bundle").mkdir()
        self.assertEqual(self.r.run("--delete")["bundles"], 0)

    def test_a_sha_named_file_or_link_in_bundles_is_kept_and_the_run_goes_on(self):
        (self.r.root / "bundles" / f"{90:064x}").write_text("x")
        os.symlink(self.tmp.name, self.r.root / "bundles" / f"{91:064x}")
        _, d = self.r.bundle(1)
        summary = self.r.run("--delete")
        self.assertEqual(summary["bundles"], 1)
        self.assertEqual(summary["kept"], {"bundle directory is not a directory": 2})
        self.assertFalse((d / "pages").exists())

    def test_refuses_something_that_is_not_a_handoff_root(self):
        with self.assertRaises(SystemExit):
            hr.main(["prune-bundles", "--root", self.tmp.name, "--journal", "/dev/null",
                     "--confirmed", str(self.r.confirmed_path), "--kept-root", str(self.r.kept)])
        with self.assertRaises(SystemExit):
            self.r.run("--min-age-hours", "0")

    def test_a_scan_with_no_other_copy_keeps_the_bundle_and_is_journalled_once(self):
        ok, d_ok = self.r.bundle(1, scans=[b"one", b"two"])
        lone, d_lone = self.r.bundle(2, scans=[b"three", b"four"], confirm=False)
        self.r.confirmed.add(hashlib.sha256(b"three").hexdigest())  # one of its two scans only
        summary = self.r.run("--delete")
        self.assertEqual(summary["bundles"], 1)
        self.assertEqual(summary["kept"], {"no other copy of a scan": 1})
        self.assertFalse((d_ok / "pages").exists())
        self.assertEqual((d_lone / "pages").read_bytes(), b"threefour")
        kept = [x for x in self.r.journal_lines() if x["action"] == "kept: no other copy"]
        self.assertEqual(len(kept), 1)
        self.assertEqual((kept[0]["bundle"], kept[0]["scans"], kept[0]["unconfirmed"]), (lone, 2, 1))
        self.assertEqual(kept[0]["unconfirmed_sha256"], [hashlib.sha256(b"four").hexdigest()])
        # A second run keeps it again without another journal line.
        self.r.run("--delete")
        kept = [x for x in self.r.journal_lines() if x["action"] == "kept: no other copy"]
        self.assertEqual(len(kept), 1)

    def test_nothing_confirmed_deletes_nothing(self):
        self.r.bundle(1, confirm=False)
        self.r.bundle(2, confirm=False)
        summary = self.r.run("--delete")
        self.assertEqual(summary["bundles"], 0)
        self.assertEqual(len(list((self.r.root / "bundles").glob("*/pages"))), 2)
        self.assertFalse(any(x["action"] in ("deleting", "deleted") for x in self.r.journal_lines()))

    def test_a_dry_run_reports_the_unconfirmed_and_journals_nothing(self):
        self.r.bundle(1, confirm=False)
        summary = self.r.run()
        self.assertEqual((summary["bundles"], summary["kept"]), (0, {"no other copy of a scan": 1}))
        self.assertFalse(self.r.journal.exists())

    def test_a_bundle_without_a_usable_manifest_is_kept(self):
        _, d1 = self.r.bundle(1)
        (d1 / "ocr_bundle.json").unlink()
        _, d2 = self.r.bundle(2)
        (d2 / "ocr_bundle.json").write_text("{not json")
        _, d3 = self.r.bundle(3)
        (d3 / "ocr_bundle.json").write_text(json.dumps({"pages": []}))
        summary = self.r.run("--delete")
        self.assertEqual(summary["bundles"], 0)
        self.assertEqual(sum(summary["kept"].values()), 3)
        for d in (d1, d2, d3):
            self.assertTrue((d / "pages").exists())

    def test_pages_that_differ_from_the_manifest_are_kept(self):
        _, d = self.r.bundle(1, scans=[b"abc", b"def"])
        (d / "pages").write_bytes(b"abcdeX")  # same size, other content
        os.utime(d / "pages", (OLD, OLD))
        _, d2 = self.r.bundle(2, scans=[b"ghi"])
        (d2 / "pages").write_bytes(b"ghij")  # other size
        os.utime(d2 / "pages", (OLD, OLD))
        summary = self.r.run("--delete")
        self.assertEqual(summary["bundles"], 0)
        self.assertTrue((d / "pages").exists() and (d2 / "pages").exists())
        self.assertEqual({x["action"] for x in self.r.journal_lines()},
                         {"kept: pages differs from its manifest's scans",
                          "kept: pages is not the size its manifest gives"})

    def test_a_manifest_that_does_not_cover_every_byte_once_keeps_the_bundle(self):
        # Two 3-byte entries both at offset 0 add up to the size of "abcXYZ", but XYZ is never
        # hashed or confirmed.
        _, d = self.r.bundle(1, scans=[b"abc"])
        (d / "pages").write_bytes(b"abcXYZ")
        os.utime(d / "pages", (OLD, OLD))
        entry = json.loads((d / "ocr_bundle.json").read_text())["pages"][0]
        (d / "ocr_bundle.json").write_text(json.dumps({"pages": [entry, dict(entry)]}))
        # A gap, a zero length and a late start are refused too.
        _, d2 = self.r.bundle(2, scans=[b"abc", b"def"])
        m2 = json.loads((d2 / "ocr_bundle.json").read_text())
        m2["pages"][1]["offset"] = 4
        (d2 / "ocr_bundle.json").write_text(json.dumps(m2))
        _, d3 = self.r.bundle(3, scans=[b"ghi"])
        m3 = json.loads((d3 / "ocr_bundle.json").read_text())
        m3["pages"].append({"job": {"scan": {"sha256": hashlib.sha256(b"").hexdigest(), "bytes": 0}}, "offset": 3})
        (d3 / "ocr_bundle.json").write_text(json.dumps(m3))
        summary = self.r.run("--delete")
        self.assertEqual(summary["bundles"], 0)
        self.assertEqual(summary["kept"], {"ocr_bundle.json does not lay its scans out end to end": 3})
        for d in (d, d2, d3):
            self.assertTrue((d / "pages").exists())

    def test_a_missing_stale_or_torn_confirmation_list_stops_the_run(self):
        _, d = self.r.bundle(1)
        with self.assertRaises(SystemExit):
            hr.main(["prune-bundles", "--root", str(self.r.root), "--journal", str(self.r.journal),
                     "--confirmed", str(self.r.confirmed_path), "--kept-root", str(self.r.kept), "--delete"])
        self.r.write_confirmed(age=30 * 3600)
        with self.assertRaises(SystemExit):
            self.r.run("--delete")
        self.r.write_confirmed()
        # A list cut short: its header counts more digests than follow.
        self.r.confirmed_path.write_text("# " + json.dumps({"v": 1, "confirmed": 99}) + "\n")
        with self.assertRaises(SystemExit):
            self.r.run("--delete")
        self.r.confirmed_path.write_text("not a header\n")
        with self.assertRaises(SystemExit):
            self.r.run("--delete")
        self.assertTrue((d / "pages").exists())
        self.assertFalse(self.r.journal.exists())

    # --- the kept-store proof (#2508): read at delete time, and nothing recorded stands in ---

    def kept_no_primary(self, *extra):
        """Runs with --delete and returns the summary, after checking nothing was freed."""
        summary = self.r.run("--delete", *extra)
        self.assertEqual((summary["bundles"], summary["kept"]), (0, {hr.NO_PRIMARY: 1}))
        self.assertEqual(self.r.code, 0)
        self.assertFalse(any(x["action"] in ("deleting", "deleted") for x in self.r.journal_lines()))
        return summary

    def test_the_proof_reads_every_scan_and_frees_the_bundle(self):
        _, d = self.r.bundle(1, scans=[b"one", b"twotwo", b"three"])
        self.r.kept_path(1, 1).rename(self.r.kept_path(1, 1, ext="jpg"))
        (self.r.kept / "buffer").mkdir()
        self.r.kept_path(1, 2, set_="buffer").parent.mkdir(parents=True)
        self.r.kept_path(1, 2).rename(self.r.kept_path(1, 2, set_="buffer"))
        summary = self.r.run("--delete")
        self.assertEqual((summary["bundles"], summary["checked"], summary["stopped"], self.r.code), (1, 1, None, 0))
        self.assertFalse((d / "pages").exists())
        # The kept copies are read, never written or removed.
        self.assertEqual(self.r.kept_path(1, 0).read_bytes(), b"one")
        self.assertEqual(self.r.kept_path(1, 2, set_="buffer").read_bytes(), b"three")

    def test_a_scan_missing_from_the_kept_store_keeps_the_bundle_and_is_journalled_once(self):
        bid, d = self.r.bundle(1, scans=[b"one", b"two"])
        self.r.kept_path(1, 1).unlink()  # on the confirmation list, and not in the store
        self.kept_no_primary()
        self.assertEqual((d / "pages").read_bytes(), b"onetwo")
        self.kept_no_primary()
        kept = [x for x in self.r.journal_lines() if x["action"] == hr.NO_PRIMARY]
        self.assertEqual(len(kept), 1)
        self.assertEqual((kept[0]["bundle"], kept[0]["scans"], kept[0]["unproven"]), (bid, 2, 1))
        self.assertEqual(kept[0]["unproven_sha256"], [hashlib.sha256(b"two").hexdigest()])
        # A dry run makes the same reads and says the same.
        summary = self.r.run()
        self.assertEqual((summary["bundles"], summary["kept"], summary["checked"]), (0, {hr.NO_PRIMARY: 1}, 1))

    def test_a_kept_copy_that_differs_keeps_the_bundle(self):
        _, d = self.r.bundle(1, scans=[b"one", b"two"])
        self.r.kept_path(1, 0).write_bytes(b"onX")  # same size, other content
        self.kept_no_primary()
        self.r.kept_path(1, 0).write_bytes(b"one!")  # other size
        self.kept_no_primary()
        self.assertTrue((d / "pages").exists())

    def test_a_kept_copy_that_is_not_a_readable_file_keeps_the_bundle(self):
        _, d = self.r.bundle(1)
        kept = self.r.kept_path(1)
        kept.unlink()
        kept.mkdir()
        self.kept_no_primary()
        kept.rmdir()
        kept.symlink_to(kept.parent / "gone")  # a link that leads nowhere
        self.kept_no_primary()
        kept.unlink()
        os.mkfifo(kept)  # nothing writes to it: the read must not wait
        self.kept_no_primary()
        self.assertTrue((d / "pages").exists())

    def test_a_kept_path_that_leads_back_to_the_handoff_root_is_not_a_second_copy(self):
        _, d = self.r.bundle(1)
        kept = self.r.kept_path(1)
        kept.unlink()
        kept.symlink_to(d / "pages")  # the bundle's own file
        self.kept_no_primary()
        kept.unlink()
        other = self.r.root / "elsewhere"
        other.write_bytes(b"scans")  # another file, and one this step's root holds
        kept.symlink_to(other)
        self.kept_no_primary()
        self.assertTrue((d / "pages").exists())

    def test_the_same_inode_is_not_a_second_copy(self):
        _, d = self.r.bundle(1)
        st = os.lstat(d / "pages")
        same = {"dev": st.st_dev, "ino": st.st_ino, "bytes": 5, "sha256": hashlib.sha256(b"scans").hexdigest()}
        with mock.patch.object(hr, "scan_digests", return_value=(same, [dict(same)])):
            self.kept_no_primary()
        with mock.patch.object(hr, "scan_digests", return_value=(same, [dict(same, ino=st.st_ino + 1)])):
            self.assertEqual(self.r.run("--delete")["bundles"], 1)

    def test_a_kept_copy_in_the_staging_tree_is_not_a_primary(self):
        _, d = self.r.bundle(1)
        staging = Path(self.tmp.name) / "staging"
        (staging / "keep").mkdir(parents=True)
        (staging / ".stage-scans.lock").write_text("")
        (staging / "keep" / "scan.jp2").write_bytes(b"scans")
        kept = self.r.kept_path(1)
        kept.unlink()
        kept.symlink_to(staging / "keep" / "scan.jp2")
        self.kept_no_primary()
        self.assertTrue((d / "pages").exists())
        # And the staging tree is refused as the kept store.
        with self.assertRaises(SystemExit) as stop:
            self.r.run("--delete", "--kept-root", str(staging))
        self.assertIn("staging tree", str(stop.exception))

    def test_a_manifest_that_does_not_place_a_scan_keeps_the_bundle(self):
        for n, message in enumerate([None, {"page": "sn1/1890-01-01/ed-1/seq-1"}, {"page": "../x", "batch": "b_one"},
                                     {"page": "sn1/1890-01-01/ed-1/seq-1", "batch": "../keep"}], 1):
            _, d = self.r.bundle(n)
            manifest = json.loads((d / "ocr_bundle.json").read_text())
            manifest["pages"][0]["job"]["message"] = message
            (d / "ocr_bundle.json").write_text(json.dumps(manifest))
        summary = self.r.run("--delete")
        self.assertEqual((summary["bundles"], summary["kept"]), (0, {hr.NO_PRIMARY: 4}))

    def test_pages_that_change_after_the_first_look_are_kept(self):
        _, d = self.r.bundle(1, scans=[b"abc", b"def"])
        real = hr.bundle_scans

        def then_rewritten(directory, pages_path, size):
            found = real(directory, pages_path, size)
            Path(pages_path).write_bytes(b"abcdeX")
            return found

        with mock.patch.object(hr, "bundle_scans", then_rewritten):
            self.assertEqual(self.r.run("--delete")["kept"], {hr.PAGES_DIFFER: 1})
        self.assertEqual((d / "pages").read_bytes(), b"abcdeX")

        def then_gone(directory, pages_path, size):
            found = real(directory, pages_path, size)
            os.unlink(pages_path)
            return found

        _, d2 = self.r.bundle(2)
        self.r.write_confirmed()
        (d / "pages").unlink()
        with mock.patch.object(hr, "bundle_scans", then_gone):
            self.assertEqual(self.r.run("--delete")["kept"], {hr.NO_PRIMARY: 1})

    def test_no_kept_store_ends_the_run_with_a_clear_error(self):
        _, d = self.r.bundle(1)
        self.r.write_confirmed()
        base = ["prune-bundles", "--root", str(self.r.root), "--journal", str(self.r.journal),
                "--confirmed", str(self.r.confirmed_path)]
        for delete in ([], ["--delete"]):
            with self.assertRaises(SystemExit) as stop:
                hr.main(base + delete)
            self.assertIn("needs --kept-root", str(stop.exception))
        empty = Path(self.tmp.name) / "not-mounted"
        empty.mkdir()
        with self.assertRaises(SystemExit) as stop:
            hr.main(base + ["--delete", "--kept-root", str(empty)])
        self.assertIn("is it mounted", str(stop.exception))
        with self.assertRaises(SystemExit) as stop:
            hr.main(base + ["--delete", "--kept-root", str(self.r.kept), "--kept-root", str(empty / "gone")])
        self.assertIn("is it mounted", str(stop.exception))
        with self.assertRaises(SystemExit):
            self.r.run("--delete", "--kept-read-secs", "0")
        with self.assertRaises(SystemExit):
            self.r.run("--delete", "--kept-read-secs", "10", "--stall-secs", "5")
        self.assertTrue((d / "pages").exists())
        self.assertFalse(self.r.journal.exists())

    def test_a_kept_store_that_does_not_answer_stops_the_run(self):
        _, d1 = self.r.bundle(1)
        _, d2 = self.r.bundle(2)
        slow = [sys.executable, "-c", "import time; time.sleep(60)"]
        with mock.patch.object(hr, "KEPT_READER", slow), FIRST_LOOK_PASSES:
            summary = self.r.run("--delete", "--kept-read-secs", "0.2")
        self.assertEqual((self.r.code, summary["stopped"], summary["bundles"]), (1, "kept store did not answer", 0))
        self.assertTrue((d1 / "pages").exists() and (d2 / "pages").exists())

    def test_a_reader_that_fails_or_says_nothing_keeps_the_bundle(self):
        _, d = self.r.bundle(1)
        for body in ("import sys; sys.exit(3)", "print('not json')", "print('{}')"):
            with mock.patch.object(hr, "KEPT_READER", [sys.executable, "-c", body]):
                self.assertEqual(self.r.run("--delete")["kept"], {hr.NO_PRIMARY: 1}, msg=body)
        self.assertTrue((d / "pages").exists())

    def test_a_failed_unlink_stops_the_run_with_its_summary(self):
        _, d1 = self.r.bundle(1)
        _, d2 = self.r.bundle(2)
        _, d3 = self.r.bundle(3)
        real = os.unlink

        def unlink(path, *args, **kwargs):
            if str(path) == str(d2 / "pages"):
                raise PermissionError(13, "Permission denied")
            return real(path, *args, **kwargs)

        with mock.patch.object(hr.os, "unlink", unlink):
            summary = self.r.run("--delete")
        self.assertEqual((self.r.code, summary["stopped"], summary["bundles"]), (1, "unlink failed", 1))
        self.assertFalse((d1 / "pages").exists())
        self.assertTrue((d2 / "pages").exists() and (d3 / "pages").exists())
        lines = self.r.journal_lines()
        self.assertEqual([x["action"] for x in lines], ["deleting", "deleted", "deleting", "unlink failed"])
        self.assertIn("Permission denied", lines[-1]["error"])

    def test_a_bound_is_tested_before_the_kept_store_is_read(self):
        for n in range(1, 4):
            self.r.bundle(n, pages=b"x" * 10)
        summary = self.r.run("--delete", "--max-bundles", "1")
        self.assertEqual((summary["bundles"], summary["checked"], summary["stopped"]), (1, 1, "bound reached"))

    def test_a_stalled_run_is_killed_by_the_watchdog(self):
        _, d = self.r.bundle(1)
        self.r.write_confirmed()
        fifo = Path(self.tmp.name) / "journal.fifo"
        os.mkfifo(fifo)  # opening it to append waits for a reader that never comes
        argv = [*stalling("", "prune-bundles"), "--root", str(self.r.root),
                "--confirmed", str(self.r.confirmed_path), "--kept-root", str(self.r.kept),
                "--journal", str(fifo), "--kept-read-secs", "0.5", "--stall-secs", "1", "--delete"]
        run = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, -signal.SIGKILL)
        self.assertIn("prune-bundles did nothing for 1 s: ended", run.stderr)
        self.assertTrue((d / "pages").exists())

    def test_a_kept_path_into_a_jobs_or_bundles_tree_outside_the_root_is_not_a_second_copy(self):
        # bundles/ is a link that leads out of the hand-off root: what it holds is still ours.
        outside = Path(self.tmp.name) / "outside"
        (self.r.root / "bundles").rename(outside)
        (self.r.root / "bundles").symlink_to(outside)
        _, d = self.r.bundle(1)
        (outside / "copy").write_bytes(b"scans")
        kept = self.r.kept_path(1)
        kept.unlink()
        kept.symlink_to(outside / "copy")
        self.kept_no_primary()
        self.assertTrue((outside / d.name / "pages").exists())

    def test_pages_written_to_while_they_are_read_are_kept(self):
        _, d = self.r.bundle(1, scans=[b"abc", b"def"])
        real = hr.scan_digests

        def then_appended(a, page, *args, **kwargs):
            found = real(a, page, *args, **kwargs)
            with open(page, "ab") as f:
                f.write(b"more")  # bytes no one hashed
            return found

        with mock.patch.object(hr, "scan_digests", then_appended):
            self.kept_no_primary()
        self.assertTrue((d / "pages").read_bytes().startswith(b"abcdef"))
        # The same size and inode with a later change time is not the file that was read.
        _, d2 = self.r.bundle(2)
        self.r.write_confirmed()

        def then_touched(a, page, *args, **kwargs):
            found = real(a, page, *args, **kwargs)
            os.utime(page, ns=(1, 1))
            return found

        with mock.patch.object(hr, "scan_digests", then_touched):
            summary = self.r.run("--delete")
        self.assertEqual(summary["bundles"], 0)
        self.assertTrue((d2 / "pages").exists())

    def test_a_second_delete_run_at_the_same_time_ends_with_nothing_deleted(self):
        _, d = self.r.bundle(1)
        self.r.journal.write_text("")
        with open(self.r.journal, "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            with self.assertRaises(SystemExit) as stop:
                self.r.run("--delete")
            self.assertIn("another run", str(stop.exception))
            self.assertEqual(self.r.run()["bundles"], 1)  # a dry run takes no lock
        self.assertTrue((d / "pages").exists())

    def test_the_cursor_moves_past_bundles_the_list_keeps_and_not_past_one_left_unread(self):
        dirs = {n: self.r.bundle(n, pages=b"scan %d" % n, confirm=n > 2)[1] for n in range(1, 5)}
        cursor = Path(self.tmp.name) / "cursor"
        summary = self.r.run("--delete", "--max-checks", "1", "--cursor", str(cursor))
        self.assertEqual((summary["bundles"], summary["stopped"]), (1, "bound reached"))
        # Bundle 4 was not read: the next run starts with it.
        self.assertEqual(cursor.read_text().strip(), dirs[3].name)
        self.assertEqual(self.r.run("--delete", "--max-checks", "1", "--cursor", str(cursor))["bundles"], 1)
        self.assertFalse((dirs[4] / "pages").exists())
        self.assertEqual(list(Path(self.tmp.name).glob("cursor.*")), [])

    def test_the_run_starts_past_the_cursor_and_comes_round(self):
        dirs = {n: self.r.bundle(n, kept=n > 2)[1] for n in range(1, 5)}
        cursor = Path(self.tmp.name) / "cursor"
        # Bundles 1 and 2 have no kept copy. Two reads a run: the first run only gets to them.
        summary = self.r.run("--delete", "--max-checks", "2", "--cursor", str(cursor))
        self.assertEqual((summary["bundles"], summary["checked"], summary["stopped"]), (0, 2, "bound reached"))
        self.assertEqual(cursor.read_text().strip(), dirs[2].name)
        # A dry run starts past the cursor and leaves it.
        self.assertEqual(self.r.run("--max-checks", "2", "--cursor", str(cursor))["bundles"], 2)
        self.assertEqual(cursor.read_text().strip(), dirs[2].name)
        summary = self.r.run("--delete", "--max-checks", "2", "--cursor", str(cursor))
        self.assertEqual((summary["bundles"], summary["kept"]), (2, {}))
        self.assertFalse((dirs[3] / "pages").exists() or (dirs[4] / "pages").exists())
        # The next run comes round to the kept ones.
        summary = self.r.run("--delete", "--max-checks", "2", "--cursor", str(cursor))
        self.assertEqual((summary["checked"], summary["kept"]), (2, {hr.NO_PRIMARY: 2}))
        # A cursor that is not a bundle id is passed over.
        cursor.write_text("junk\n")
        self.assertEqual(self.r.run("--delete", "--cursor", str(cursor))["checked"], 2)

    def test_the_watchdog_is_told_of_each_journal_and_bundle_entry(self):
        for n in range(1, 4):
            self.r.job(n)
            self.r.bundle(n, age=time.time() - 60)  # too new: skipped without a read
        calls = []
        list(hr.candidates(self.r.root, 7200, time.time(), lambda: calls.append(1)))
        self.assertEqual(len(calls), 6)

    def test_a_kept_store_that_does_not_answer_the_first_look_ends_the_run(self):
        _, d = self.r.bundle(1)
        slow = [sys.executable, "-c", "import time; time.sleep(60)"]
        with mock.patch.object(hr, "KEPT_CHECKER", slow):
            with self.assertRaises(SystemExit) as stop:
                self.r.run("--delete", "--kept-read-secs", "0.2")
        self.assertIn("did not answer", str(stop.exception))
        self.assertTrue((d / "pages").exists())

    def test_the_wrapper_names_the_kept_store_or_ends_with_a_clear_error(self):
        wrapper = str(HERE / "handoff-retention.sh")
        code = Path(self.tmp.name) / "code"
        code.mkdir()
        base = ["bash", wrapper, "--what-if", "--root", str(self.r.root), "--code", str(code),
                "--state", str(Path(self.tmp.name) / "state")]
        run = subprocess.run(base + ["--kept-scans", str(code / "none")], capture_output=True, text=True)
        self.assertEqual(run.returncode, 1)
        self.assertIn("no kept store is named", run.stderr)
        listed = code / "kept-scans"
        listed.write_text("# the kept store\n\n")
        run = subprocess.run(base + ["--kept-scans", str(listed)], capture_output=True, text=True)
        self.assertIn("no kept store is named", run.stderr)
        listed.write_text("relative/path\n")
        run = subprocess.run(base + ["--kept-scans", str(listed)], capture_output=True, text=True)
        self.assertIn("not an absolute path", run.stderr)
        # With a store named it goes on to the next check (here: the script is not installed).
        for named in (["--kept-scans", str(listed)], ["--kept-root", str(self.r.kept)]):
            listed.write_text(f"# the kept store\n{self.r.kept}")
            run = subprocess.run(base + named, capture_output=True, text=True)
            self.assertEqual(run.returncode, 1)
            self.assertIn("is not installed", run.stderr)

    def test_the_reader_hashes_only_the_slice(self):
        _, d = self.r.bundle(1, scans=[b"abc", b"defg"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            hr.main(["kept-digest", "--bytes", "4", "--offset", "3", "--page", str(d / "pages")])
        self.assertEqual(json.loads(out.getvalue())["page"]["sha256"], hashlib.sha256(b"defg").hexdigest())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            hr.main(["kept-digest", "--bytes", "9", "--offset", "3", "--page", str(d / "pages")])
        self.assertEqual(json.loads(out.getvalue())["page"]["bytes"], 4)  # short: not the scan


DAY = 86400


CLOCK = time.time()  # one clock for every record's stamp: two copies of a record are the same record


def stamp(age_days):
    return time.strftime("%Y%m%dT%H%M%S", time.gmtime(CLOCK - age_days * DAY)) + "000000Z"


class Pages:
    """A hand-off root, a dispatch root, an archive and a kept store, with nothing of BOINC."""

    def __init__(self, base):
        base = Path(base)
        self.root = base / "handoff"
        (self.root / "jobs").mkdir(parents=True)
        (self.root / ".lock").write_text("")
        self.dispatch = base / "dispatch" / "jobs"
        self.dispatch.mkdir(parents=True)
        self.archive = base / "archive"
        (self.archive / "batches").mkdir(parents=True)
        self.kept = base / "kept"
        (self.kept / "keep").mkdir(parents=True)
        self.step_lock = base / "step.lock"
        self.journal = base / "journal.jsonl"
        self.confirmed_path = base / "confirmed.txt"
        self.confirmed = set()

    def kept_path(self, n):
        return self.kept / "keep" / "b_one" / "sn1" / "1890-01-01" / "1" / f"{n}.jp2"

    def job(self, n, *, scan=None, stage="submitted", dispatch="published", age=30, held=None,
            dispatch_held=None, kept=True, confirm=True, jobs=None, dispatch_dir=None,
            dispatch_plan="plan-a", dispatch_queued_at=None):
        """One job directory with its page, journal and dispatch record, all `age` days old, and
        (with `kept`) the same scan in the kept store."""
        scan = b"scan %d" % n * 50 if scan is None else scan
        job = f"{n:064x}"
        sha = hashlib.sha256(scan).hexdigest()
        body = {"id": job, "scan": {"sha256": sha, "bytes": len(scan)},
                "message": {"page": f"sn1/1890-01-01/ed-1/seq-{n}", "batch": "b_one",
                            "queued_at": "2026-01-01T00:00:00Z"}}
        d = (jobs or self.root / "jobs") / job
        d.mkdir(parents=True)
        record = {"job": body, "stage": stage, "stamp": stamp(age), "plan": "plan-a"}
        if held:
            record["held"] = held
        (d / "record.json").write_text(json.dumps(record))
        (d / "request.json").write_text(json.dumps(body))
        (d / "page").write_bytes(scan)
        old = time.time() - age * DAY
        paths = [d / "record.json", d / "page"]
        if dispatch:
            dd = (dispatch_dir or self.dispatch) / job
            dd.mkdir(parents=True)
            other = {"job": body, "stage": dispatch, "stamp": stamp(age), "plan": dispatch_plan}
            if dispatch_queued_at:
                other["job"] = dict(body, message=dict(body["message"], queued_at=dispatch_queued_at))
            if dispatch_held:
                other["held"] = dispatch_held
            (dd / "record.json").write_text(json.dumps(other))
            paths.append(dd / "record.json")
        for path in paths:
            os.utime(path, (old, old))
        if kept:
            self.kept_path(n).parent.mkdir(parents=True, exist_ok=True)
            self.kept_path(n).write_bytes(scan)
        if confirm:
            self.confirmed.add(sha)
        return d

    def archived_record(self, n, number, *, root=None, stage="published", age=30, held=None,
                        queued_at="2026-01-01T00:00:00Z", plan="plan-a", text=None):
        """The dispatch record of job `n` (as `job` makes it) as the controller's archive step
        leaves it in batch `number` of `root`."""
        scan = b"scan %d" % n * 50
        job = f"{n:064x}"
        body = {"id": job, "scan": {"sha256": hashlib.sha256(scan).hexdigest(), "bytes": len(scan)},
                "message": {"page": f"sn1/1890-01-01/ed-1/seq-{n}", "batch": "b_one", "queued_at": queued_at}}
        record = {"job": body, "stage": stage, "stamp": stamp(age), "plan": plan}
        if held:
            record["held"] = held
        path = (root or self.archive) / "batches" / number / "handoff" / "dispatch" / "jobs" / job / "record.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(record) if text is None else text)
        old = time.time() - age * DAY
        os.utime(path, (old, old))
        return path

    def batch(self, number, *, complete=True, plan=None):
        batch = self.archive / "batches" / number
        (batch / "receipts").mkdir(parents=True)
        (batch / "manifest.json").write_text(json.dumps({"batch": number}))
        if plan is not None or complete:
            (batch / "bridge-plan.json").write_text(json.dumps({"jobs": plan or {}}))
        if complete:
            (batch / "receipts" / "bridge.json").write_text(json.dumps({
                "complete": True, "step": "bridge", "batch": number,
                "manifest_sha256": hashlib.sha256((batch / "manifest.json").read_bytes()).hexdigest(),
                "plan_sha256": hashlib.sha256((batch / "bridge-plan.json").read_bytes()).hexdigest()}))
        return batch

    def run(self, *extra, code=None):
        shas = sorted(self.confirmed)
        if not self.confirmed_path.exists():
            self.confirmed_path.write_text(
                "# " + json.dumps({"v": 1, "confirmed": len(shas)}) + "\n" + "".join(x + "\n" for x in shas))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.code = hr.main(["prune-job-pages", "--root", str(self.root), "--dispatch-jobs", str(self.dispatch),
                     "--archive", str(self.archive), "--kept-root", str(self.kept),
                     "--confirmed", str(self.confirmed_path), "--journal", str(self.journal),
                     "--lock-file", str(self.step_lock), "--lock-wait-mins", "0", "--allow-root-device", *extra])
        return json.loads(out.getvalue())


class PruneJobPages(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = Pages(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def kept(self, d, why, **more):
        """A --delete run keeps d's page for `why` and removes nothing."""
        summary = self.p.run("--delete", **more)
        self.assertEqual((summary["pages"], summary["kept"]), (0, {why: 1}))
        self.assertTrue((d / "page").exists())

    def test_dry_run_is_the_default_and_changes_nothing(self):
        d = self.p.job(1)
        summary = self.p.run()
        self.assertEqual((summary["pages"], summary["deleted"], summary["bytes"]), (1, False, 300))
        self.assertTrue((d / "page").exists())
        self.assertFalse(self.p.journal.exists())
        self.assertFalse(self.p.step_lock.exists())  # a dry run takes no lock

    def test_frees_the_page_only_and_journals_it(self):
        d = self.p.job(1)
        summary = self.p.run("--delete", "--commit", "abc")
        self.assertEqual((summary["pages"], summary["bytes"], summary["bytes_freed"], summary["still_linked"]),
                         (1, 300, 300, 0))
        self.assertEqual(sorted(x.name for x in d.iterdir()), ["record.json", "request.json"])
        self.assertTrue(self.p.kept_path(1).exists())
        lines = [json.loads(x) for x in self.p.journal.read_text().splitlines()]
        self.assertEqual([x["action"] for x in lines], ["deleting", "deleted"])
        self.assertEqual((lines[0]["commit"], lines[0]["job"], lines[0]["bytes"]), ("abc", d.name, 300))
        self.assertEqual(self.p.run("--delete")["pages"], 0)  # a second run finds nothing

    def test_a_reserved_failed_or_unsubmitted_journal_is_kept(self):
        for n, stage in enumerate(("prepared", "reserved", "submitting", "published", "failed"), 1):
            self.p.job(n, stage=stage)
        summary = self.p.run("--delete")
        self.assertEqual(summary["pages"], 0)
        self.assertEqual(summary["kept"], {f"journal stage is {s}": 1 for s in
                                           ("prepared", "reserved", "submitting", "published", "failed")})

    def test_a_dispatch_record_that_is_not_published_is_kept(self):
        for n, stage in enumerate(("reserved", "submitted", "failed"), 1):
            self.p.job(n, dispatch=stage)
        summary = self.p.run("--delete")
        self.assertEqual(summary["pages"], 0)
        self.assertEqual(summary["kept"], {f"dispatch record is {s}": 1 for s in ("reserved", "submitted", "failed")})

    def test_a_job_with_no_dispatch_record_is_kept(self):
        self.kept(self.p.job(1, dispatch=None), "no dispatch record")

    def test_an_unreadable_dispatch_record_is_kept(self):
        d = self.p.job(1)
        (self.p.dispatch / d.name / "record.json").write_text("{")
        self.kept(d, "dispatch record is unreadable")

    def test_a_held_job_is_kept(self):
        self.p.job(1, held="trust scope held")
        self.p.job(2, dispatch_held="trust scope held")
        summary = self.p.run("--delete")
        self.assertEqual((summary["pages"], summary["kept"]), (0, {"held": 2}))

    def test_a_job_younger_than_the_minimum_age_is_kept(self):
        self.kept(self.p.job(1, age=10), "newer than the minimum age")

    def test_a_recently_published_old_job_is_kept(self):
        d = self.p.job(1)
        os.utime(self.p.dispatch / d.name / "record.json")  # published now
        self.kept(d, "newer than the minimum age")

    def test_min_age_days_is_an_option_with_a_floor(self):
        d = self.p.job(1, age=10)
        self.assertEqual(self.p.run("--delete", "--min-age-days", "7")["pages"], 1)
        self.assertFalse((d / "page").exists())
        with self.assertRaises(SystemExit):
            self.p.run("--min-age-days", "4")

    def test_a_scan_not_on_the_confirmation_list_is_kept(self):
        self.kept(self.p.job(1, confirm=False), hr.NO_PRIMARY)

    def test_a_missing_kept_copy_keeps_the_page(self):
        self.kept(self.p.job(1, kept=False), hr.NO_PRIMARY)

    def test_a_kept_copy_with_another_hash_keeps_the_page(self):
        d = self.p.job(1)
        self.p.kept_path(1).write_bytes(b"x" * 300)  # the size its journal names, other bytes
        self.kept(d, hr.NO_PRIMARY)

    def test_an_unreadable_kept_copy_keeps_the_page(self):
        d = self.p.job(1)
        self.p.kept_path(1).unlink()
        self.p.kept_path(1).mkdir()
        self.kept(d, hr.NO_PRIMARY)

    def test_a_page_that_is_not_the_scan_its_journal_names_is_kept(self):
        d = self.p.job(1)
        old = (d / "page").stat().st_mtime
        (d / "page").write_bytes(b"y" * 300)
        os.utime(d / "page", (old, old))
        self.p.kept_path(1).write_bytes(b"y" * 300)
        self.kept(d, hr.NO_PRIMARY)

    def test_a_page_of_another_size_than_its_journal_names_is_kept(self):
        d = self.p.job(1)
        old = (d / "page").stat().st_mtime
        (d / "page").write_bytes(b"short")
        os.utime(d / "page", (old, old))
        self.kept(d, "page is not the scan its journal names")

    def test_a_kept_copy_that_is_the_page_itself_keeps_the_page(self):
        # The kept path resolves to the only link of the data: deleting the page would delete the scan.
        d = self.p.job(1, kept=False)
        self.p.kept_path(1).parent.mkdir(parents=True)
        self.p.kept_path(1).symlink_to(d / "page")
        self.kept(d, hr.NO_PRIMARY)

    def test_the_scan_staging_tree_is_not_a_kept_store(self):
        d = self.p.job(1)
        (self.p.kept / ".stage-scans.pruned").write_text("")
        with self.assertRaises(SystemExit):
            self.p.run("--delete")
        (self.p.kept / ".stage-scans.pruned").unlink()
        # A kept batch directory that is a link into the staging tree.
        stage = Path(self.tmp.name) / "stage"
        (stage / "keep").mkdir(parents=True)
        (stage / ".stage-scans.lock").write_text("")
        (self.p.kept / "keep" / "b_one").rename(stage / "keep" / "b_one")
        (self.p.kept / "keep" / "b_one").symlink_to(stage / "keep" / "b_one", target_is_directory=True)
        self.kept(d, hr.NO_PRIMARY)

    def test_a_plan_written_between_the_first_read_and_the_locks_is_seen(self):
        d = self.p.job(1)
        self.p.batch("0001")
        real = hr.flocked

        @contextlib.contextmanager
        def late(*args, **kwargs):
            self.p.batch("0002", complete=False, plan={d.name: []})
            with real(*args, **kwargs):
                yield

        with mock.patch.object(hr, "flocked", late):
            summary = self.p.run("--delete")
        self.assertEqual((summary["pages"], summary["kept"]), (0, {"in an unfinished archive batch": 1}))

    def test_a_kept_copy_inside_the_archive_keeps_the_page(self):
        d = self.p.job(1, kept=False)
        other = self.p.archive / "elsewhere"
        other.mkdir()
        os.link(d / "page", other / "page")
        self.p.kept_path(1).parent.mkdir(parents=True)
        self.p.kept_path(1).symlink_to(other / "page")
        self.kept(d, hr.NO_PRIMARY)

    def test_a_kept_copy_that_is_a_hard_link_to_the_page_keeps_the_page(self):
        # The same inode is not a second copy, wherever its other name is.
        d = self.p.job(1, kept=False)
        self.p.kept_path(1).parent.mkdir(parents=True)
        os.link(d / "page", self.p.kept_path(1))
        self.kept(d, hr.NO_PRIMARY)

    def test_a_kept_link_to_the_page_keeps_it_when_jobs_is_reached_by_another_name(self):
        # <root>/jobs is a link to a directory outside the root and the archive, and the kept
        # path resolves to the page there: still the page itself.
        d = self.p.job(1, kept=False)
        elsewhere = Path(self.tmp.name) / "elsewhere"
        (self.p.root / "jobs").rename(elsewhere)
        (self.p.root / "jobs").symlink_to(elsewhere, target_is_directory=True)
        self.p.kept_path(1).parent.mkdir(parents=True)
        self.p.kept_path(1).symlink_to(elsewhere / d.name / "page")
        summary = self.p.run("--delete")
        self.assertEqual((summary["pages"], summary["kept"]), (0, {hr.NO_PRIMARY: 1}))
        self.assertTrue((elsewhere / d.name / "page").exists())

    def test_a_kept_copy_that_is_a_named_pipe_keeps_the_page_and_does_not_wait(self):
        d = self.p.job(1, kept=False)
        self.p.kept_path(1).parent.mkdir(parents=True)
        os.mkfifo(self.p.kept_path(1))
        self.kept(d, hr.NO_PRIMARY)

    def test_a_dispatch_record_of_a_later_queue_message_is_kept(self):
        d = self.p.job(1, dispatch_queued_at="2026-02-02T00:00:00Z")
        self.kept(d, "dispatch record is of another dispatch")

    def test_a_dispatch_record_that_cannot_be_looked_up_is_kept(self):
        batch = self.p.batch("0001")
        d = self.p.job(1, jobs=batch / "bridge" / "jobs", dispatch_dir=batch / "handoff" / "dispatch" / "jobs")
        (self.p.dispatch / d.name).mkdir()
        (self.p.dispatch / d.name / "record.json").write_text(
            (batch / "handoff" / "dispatch" / "jobs" / d.name / "record.json").read_text())
        archived = str(batch / "handoff" / "dispatch" / "jobs" / d.name / "record.json")
        real = os.lstat

        def lstat(path, *args, **kwargs):
            if str(path) == archived:
                raise OSError(5, "Input/output error")
            return real(path, *args, **kwargs)

        with mock.patch.object(hr.os, "lstat", lstat):
            self.kept(d, "dispatch record is unreadable")

    def test_a_plan_that_cannot_be_looked_up_stops_the_run(self):
        batch = self.p.batch("0001", complete=False)
        d = self.p.job(1)
        plan = str(batch / "bridge-plan.json")
        real = os.lstat

        def lstat(path, *args, **kwargs):
            if str(path) == plan:
                raise PermissionError(13, "Permission denied")
            return real(path, *args, **kwargs)

        with mock.patch.object(hr.os, "lstat", lstat), self.assertRaises(SystemExit) as stop:
            self.p.run("--delete")
        self.assertIn("cannot be looked up", str(stop.exception))
        self.assertTrue((d / "page").exists())

    def test_a_kept_store_that_does_not_answer_ends_the_run(self):
        first, second = self.p.job(1), self.p.job(2)
        slow = [sys.executable, "-c", "import time; time.sleep(60)"]
        with mock.patch.object(hr, "KEPT_READER", slow), FIRST_LOOK_PASSES:
            summary = self.p.run("--delete", "--kept-read-secs", "0.2")
        self.assertEqual(self.p.code, 1)
        self.assertEqual((summary["pages"], summary["stopped"], summary["last"]),
                         (0, "kept store did not answer", None))
        self.assertTrue((first / "page").exists() and (second / "page").exists())

    def test_a_stop_at_the_first_job_of_a_resumed_run_keeps_its_cursor(self):
        first, second = self.p.job(1), self.p.job(2)
        slow = [sys.executable, "-c", "import time; time.sleep(60)"]
        with mock.patch.object(hr, "KEPT_READER", slow), FIRST_LOOK_PASSES:
            summary = self.p.run("--delete", "--kept-read-secs", "0.2", "--resume-after", f"live/{first.name}")
        self.assertEqual((summary["stopped"], summary["last"]), ("kept store did not answer", f"live/{first.name}"))
        self.assertTrue((second / "page").exists())

    def test_a_page_that_cannot_be_read_in_time_ends_the_run(self):
        d = self.p.job(1)
        self.assertEqual(self.p.run()["pages"], 1)
        real = hr.KEPT_READER
        slow = [sys.executable, "-c", "import sys, time; time.sleep(60 if '--page' in sys.argv else 0)"]
        with mock.patch.object(hr, "KEPT_READER", slow), FIRST_LOOK_PASSES:
            summary = self.p.run("--delete", "--kept-read-secs", "0.2")
        self.assertEqual((self.p.code, summary["stopped"]), (1, "kept store did not answer"))
        self.assertTrue((d / "page").exists())
        self.assertEqual(real[:2], [sys.executable, "-I"])
        self.assertEqual(hr.WATCHDOG[:2], [sys.executable, "-I"])

    def test_a_dispatch_archive_with_no_batches_stops_the_run(self):
        d = self.p.job(1)
        empty = Path(self.tmp.name) / "not-mounted"
        empty.mkdir()
        with self.assertRaises(SystemExit) as stop:
            self.p.run("--delete", "--dispatch-archive", str(empty))
        self.assertIn("is it mounted", str(stop.exception))
        self.assertTrue((d / "page").exists())

    def test_a_run_that_stalls_under_the_locks_is_killed_and_frees_them(self):
        d = self.p.job(1)
        self.assertEqual(self.p.run()["pages"], 1)
        fifo = Path(self.tmp.name) / "journal.fifo"
        os.mkfifo(fifo)  # opening it to append waits for a reader that never comes
        argv = [*stalling(" while it held the locks", "prune-job-pages"), "--root", str(self.p.root),
             "--dispatch-jobs", str(self.p.dispatch), "--archive", str(self.p.archive),
             "--kept-root", str(self.p.kept), "--confirmed", str(self.p.confirmed_path),
             "--journal", str(fifo), "--lock-file", str(self.p.step_lock), "--lock-wait-mins", "0",
             "--kept-read-secs", "0.5", "--stall-secs", "1", "--allow-root-device", "--delete"]
        run = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, -signal.SIGKILL)
        self.assertIn("while it held the locks", run.stderr)
        self.assertTrue((d / "page").exists())
        with open(self.p.step_lock, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.path.exists("/dev/full"):
            # A message that cannot be written does not stop the kill.
            with open("/dev/full", "w") as full:
                run = subprocess.run(argv, stdout=subprocess.DEVNULL, stderr=full, timeout=60)
            self.assertEqual(run.returncode, -signal.SIGKILL)

    def test_a_run_that_holds_the_locks_past_the_limit_is_killed(self):
        d = self.p.job(1)
        fifo = Path(self.tmp.name) / "journal.fifo"
        os.mkfifo(fifo)  # opening it to append waits for a reader that never comes
        argv = [*stalling(" while it held the locks", "prune-job-pages"), "--root", str(self.p.root),
             "--dispatch-jobs", str(self.p.dispatch), "--archive", str(self.p.archive),
             "--kept-root", str(self.p.kept), "--confirmed", str(self.p.confirmed_path),
             "--journal", str(fifo), "--lock-file", str(self.p.step_lock), "--lock-wait-mins", "0",
             "--kept-read-secs", "0.5", "--stall-secs", "50", "--max-hold-secs", "11",
             "--allow-root-device", "--delete"]
        self.assertEqual(self.p.run()["pages"], 1)
        started = time.monotonic()
        run = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(run.returncode, -signal.SIGKILL)
        self.assertIn("reached its time limit while it held the locks", run.stderr)
        self.assertTrue((d / "page").exists())
        with open(self.p.step_lock, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_a_long_run_saves_its_cursor_as_it_goes(self):
        jobs = [self.p.job(n) for n in (1, 2, 3)]
        cursor = Path(self.tmp.name) / "pages.cursor"
        seen = []
        real = hr.write_cursor

        def write_cursor(path, bundle):
            seen.append(bundle)
            real(path, bundle)

        with mock.patch.object(hr, "CHECKPOINT_SECS", 0.0), mock.patch.object(hr, "write_cursor", write_cursor):
            self.p.run("--delete", "--cursor", str(cursor))
        self.assertEqual(seen, [f"live/{jobs[0].name}", f"live/{jobs[1].name}", None])

    def test_a_checkpoint_that_cannot_be_written_is_not_an_error(self):
        jobs = [self.p.job(n) for n in (1, 2, 3)]
        cursor = Path(self.tmp.name) / "pages.cursor"
        calls = []
        real = hr.write_cursor

        def write_cursor(path, bundle):
            calls.append(bundle)
            if len(calls) == 1:
                raise OSError("disk full")
            real(path, bundle)

        with mock.patch.object(hr, "CHECKPOINT_SECS", 0.0), mock.patch.object(hr, "write_cursor", write_cursor):
            summary = self.p.run("--delete", "--cursor", str(cursor), "--max-jobs", "2")
        self.assertEqual((self.p.code, summary["pages"], summary["stopped"]), (0, 2, "bound reached"))
        self.assertEqual(cursor.read_text(), f"live/{jobs[1].name}\n")

    def test_the_watchdog_limit_holds_while_the_run_says_it_is_alive(self):
        started = time.monotonic()
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        # The limit's end, on the clock both processes share.
        dog = subprocess.Popen(hr.WATCHDOG + [str(sleeper.pid), "5", "test", "", repr(time.monotonic() + 0.5)],
                               stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        while dog.poll() is None and time.monotonic() - started < 10:
            with contextlib.suppress(BrokenPipeError):
                dog.stdin.write(b"." * 100)
                dog.stdin.flush()
            time.sleep(0.01)
        self.assertEqual(sleeper.wait(timeout=10), -signal.SIGKILL)
        self.assertIn(b"reached its time limit", dog.stderr.read())
        self.assertLess(time.monotonic() - started, 5)

    def test_a_resumed_run_does_not_list_the_places_before_its_cursor(self):
        self.p.job(1)
        for number in ("0001", "0002"):
            (self.p.batch(number) / "bridge" / "jobs").mkdir(parents=True)
        listed = []
        real = os.listdir

        def listdir(path):
            listed.append(str(path))
            return real(path)

        a = argparse.Namespace(root=str(self.p.root), archive=str(self.p.archive),
                               dispatch_jobs=str(self.p.dispatch), dispatch_archive=[])
        with mock.patch.object(hr.os, "listdir", listdir):
            list(hr.job_dirs(a, ("0002", "")))
        self.assertNotIn(os.path.join(str(self.p.root), "jobs"), listed)
        self.assertEqual([x for x in listed if os.sep + "0001" + os.sep in x], [])
        with mock.patch.object(hr.os, "listdir", listdir):
            list(hr.job_dirs(a))
        self.assertIn(os.path.join(str(self.p.root), "jobs"), listed)
        self.assertNotEqual([x for x in listed if os.sep + "0001" + os.sep in x], [])

    def test_an_archive_on_the_root_filesystem_stops_the_run(self):
        d = self.p.job(1)
        other = Path(self.tmp.name) / "other"
        (other / "batches").mkdir(parents=True)
        self.assertEqual(self.p.run("--delete", "--max-jobs", "0")["pages"], 0)
        argv = ["prune-job-pages", "--root", str(self.p.root), "--dispatch-jobs", str(self.p.dispatch),
                "--kept-root", str(self.p.kept), "--confirmed", str(self.p.confirmed_path),
                "--journal", str(self.p.journal), "--lock-file", str(self.p.step_lock),
                "--lock-wait-mins", "0", "--delete"]
        for archives in (["--archive", str(self.p.archive)],
                         ["--archive", str(self.p.archive), "--dispatch-archive", str(other)]):
            # The temporary directory stands for the root filesystem: the archive is on its device.
            with mock.patch.object(hr, "ROOT_FILESYSTEM", self.tmp.name), self.assertRaises(SystemExit) as stop:
                hr.main(argv + archives)
            self.assertIn("is on the root filesystem", str(stop.exception))
        self.assertTrue((d / "page").exists())

    def test_a_staging_mark_that_cannot_be_looked_up_is_not_read_as_absent(self):
        d = self.p.job(1)
        mark = str(self.p.kept / hr.STAGE_MARKS[0])
        real = os.lstat

        def lstat(path, *args, **kwargs):
            if str(path) == mark:
                raise OSError(5, "Input/output error")
            return real(path, *args, **kwargs)

        with mock.patch.object(hr.os, "lstat", lstat):
            with self.assertRaises(SystemExit):
                hr.staged(str(self.p.kept))
            with self.assertRaises(SystemExit):
                hr.main(["kept-digest", "--bytes", "1", "--page", str(self.p.kept / "none"),
                         "--candidate", str(self.p.kept_path(1))])
            # The first look at the kept store, which the run makes in a child.
            with self.assertRaises(SystemExit):
                hr.main(["kept-check", "--kept-root", str(self.p.kept)])
        self.assertTrue((d / "page").exists())

    def test_a_dispatch_record_of_another_plan_or_page_is_kept(self):
        self.p.job(1, dispatch_plan="plan-b")
        d = self.p.job(2)
        path = self.p.dispatch / d.name / "record.json"
        other = json.loads(path.read_text())
        other["job"] = dict(other["job"], message={"page": "sn1/1890-01-01/ed-1/seq-9", "batch": "b_one"})
        old = path.stat().st_mtime
        path.write_text(json.dumps(other))
        os.utime(path, (old, old))
        summary = self.p.run("--delete")
        self.assertEqual((summary["pages"], summary["kept"]), (0, {"dispatch record is of another dispatch": 2}))

    def test_an_archived_job_is_judged_by_the_dispatch_record_archived_with_it(self):
        batch = self.p.batch("0001")
        d = self.p.job(1, jobs=batch / "bridge" / "jobs", dispatch="reserved",
                       dispatch_dir=batch / "handoff" / "dispatch" / "jobs")
        # The same job id, published, in the live dispatch root.
        live = self.p.dispatch / d.name
        live.mkdir()
        record = json.loads((batch / "handoff" / "dispatch" / "jobs" / d.name / "record.json").read_text())
        (live / "record.json").write_text(json.dumps(dict(record, stage="published")))
        os.utime(live / "record.json", (time.time() - 30 * DAY,) * 2)
        self.kept(d, "dispatch record is reserved")

    def test_an_archive_without_batches_stops_the_run(self):
        d = self.p.job(1)
        (self.p.archive / "batches").rmdir()  # what an archive that is not mounted looks like
        for delete in ((), ("--delete",)):
            with self.assertRaises(SystemExit):
                self.p.run(*delete)
        self.assertTrue((d / "page").exists())

    def test_an_unlink_that_fails_ends_the_run_with_what_went_before_it(self):
        first, second, third = (self.p.job(n) for n in (1, 2, 3))
        unlink = os.unlink

        def failing(path, *args, **kwargs):
            if Path(path) == second / "page":
                raise PermissionError(13, "Permission denied", str(path))
            return unlink(path, *args, **kwargs)

        with mock.patch.object(hr.os, "unlink", failing):
            summary = self.p.run("--delete")
        # The summary counts the page that went and not the one that did not.
        self.assertEqual((self.p.code, summary["stopped"], summary["last"]), (1, "unlink failed", f"live/{first.name}"))
        self.assertEqual((summary["pages"], summary["bytes"], summary["bytes_freed"]), (1, 300, 300))
        self.assertEqual([(x.name, (x / "page").exists()) for x in (first, second, third)],
                         [(first.name, False), (second.name, True), (third.name, True)])
        lines = [json.loads(x) for x in self.p.journal.read_text().splitlines()]
        self.assertEqual([(x["job"], x["action"]) for x in lines],
                         [(first.name, "deleting"), (first.name, "deleted"),
                          (second.name, "deleting"), (second.name, "unlink failed")])
        self.assertIn("Permission denied", lines[-1]["error"])
        # A resumed run starts with the job whose page stayed.
        summary = self.p.run("--delete", "--resume-after", summary["last"])
        self.assertEqual((self.p.code, summary["pages"], summary["stopped"]), (0, 2, None))

    def test_max_checks_counts_kept_pages_and_resume_after_goes_past_them(self):
        refused = [self.p.job(n, kept=False) for n in (1, 2)]
        good = self.p.job(3)
        summary = self.p.run("--delete", "--max-checks", "2")
        self.assertEqual((summary["pages"], summary["checked"], summary["stopped"]), (0, 2, "bound reached"))
        self.assertEqual(summary["last"], f"live/{refused[1].name}")
        self.assertTrue((good / "page").exists())
        summary = self.p.run("--delete", "--max-checks", "2", "--resume-after", summary["last"])
        self.assertEqual((summary["pages"], summary["checked"], summary["stopped"]), (1, 1, None))
        self.assertFalse((good / "page").exists())
        with self.assertRaises(SystemExit):
            self.p.run("--resume-after", "somewhere")

    def test_an_archived_page_goes_under_the_same_conditions(self):
        batch = self.p.batch("0001")
        gone = self.p.job(1, jobs=batch / "bridge" / "jobs")
        reserved = self.p.job(2, jobs=batch / "bridge" / "jobs", dispatch="reserved")
        # A dispatch record archived with the batch, not in the live dispatch root.
        archived = self.p.job(3, jobs=batch / "bridge" / "jobs",
                              dispatch_dir=batch / "handoff" / "dispatch" / "jobs")
        summary = self.p.run("--delete")
        self.assertEqual((summary["pages"], summary["kept"]), (2, {"dispatch record is reserved": 1}))
        self.assertFalse((gone / "page").exists())
        self.assertFalse((archived / "page").exists())
        self.assertTrue((reserved / "page").exists())

    def test_a_batch_whose_bridge_step_is_not_complete_is_left_alone(self):
        live = self.p.job(1)
        batch = self.p.batch("0001", complete=False, plan={live.name: []})
        half = self.p.job(2, jobs=batch / "bridge" / "jobs")
        summary = self.p.run("--delete")
        self.assertEqual((summary["pages"], summary["kept"]), (0, {"in an unfinished archive batch": 1}))
        self.assertTrue((live / "page").exists())
        self.assertTrue((half / "page").exists())

    def test_a_receipt_that_is_not_of_the_batchs_plan_stops_the_run(self):
        live = self.p.job(1)
        batch = self.p.batch("0001", plan={live.name: []})
        archived = self.p.job(2, jobs=batch / "bridge" / "jobs")
        path = batch / "receipts" / "bridge.json"
        good = json.loads(path.read_text())
        for bad in ({}, dict(good, complete=False), dict(good, batch="0002"), dict(good, plan_sha256="0" * 64),
                    dict(good, manifest_sha256="0" * 64)):
            path.write_text(json.dumps(bad))
            with self.assertRaises(SystemExit):
                self.p.run("--delete")
        self.assertTrue((live / "page").exists() and (archived / "page").exists())
        path.write_text(json.dumps(good))
        self.assertEqual(self.p.run("--delete")["pages"], 2)

    def test_a_batch_that_is_a_link_stops_the_run(self):
        d = self.p.job(1)
        batch = self.p.batch("0001", complete=False, plan={d.name: []})
        batch.rename(self.p.archive / "moved")
        batch.symlink_to(self.p.archive / "moved", target_is_directory=True)
        with self.assertRaises(SystemExit):
            self.p.run("--delete")
        self.assertTrue((d / "page").exists())

    def test_a_minimum_age_that_is_not_a_number_is_refused(self):
        d = self.p.job(1, age=0)
        for value in ("nan", "inf", "-inf"):
            with self.assertRaises(SystemExit):
                self.p.run("--delete", "--min-age-days", value)
        self.assertTrue((d / "page").exists())

    def test_a_live_job_is_proved_by_its_archived_dispatch_record(self):
        other = Path(self.tmp.name) / "controller-archive"
        (other / "batches").mkdir(parents=True)
        mine, theirs, none = (self.p.job(n, dispatch=None) for n in (1, 2, 3))
        self.p.archived_record(1, "0002")  # under --archive
        self.p.archived_record(2, "0007", root=other)  # under a --dispatch-archive
        summary = self.p.run("--delete", "--dispatch-archive", str(other))
        self.assertEqual((summary["pages"], summary["dispatch_from_archive"]), (2, 2))
        self.assertEqual(summary["kept"], {"no dispatch record": 1})
        self.assertEqual([(d / "page").exists() for d in (mine, theirs, none)], [False, False, True])

    def test_an_archived_dispatch_record_meets_every_test_of_a_live_one(self):
        cases = {1: (dict(stage="reserved"), "dispatch record is reserved"),
                 2: (dict(stage="failed"), "dispatch record is failed"),
                 3: (dict(held="scope"), "held"),
                 4: (dict(queued_at="2026-02-02T00:00:00Z"), "dispatch record is of another dispatch"),
                 5: (dict(plan="plan-b"), "dispatch record is of another dispatch"),
                 6: (dict(age=1), "newer than the minimum age"),
                 7: (dict(text="{"), "dispatch record is unreadable"),
                 8: (dict(text=json.dumps({"job": {"id": "f" * 64}, "stage": "published"})),
                     "dispatch record is unreadable")}
        dirs = []
        for n, (changes, _) in cases.items():
            dirs.append(self.p.job(n, dispatch=None))
            self.p.archived_record(n, "0001", **changes)
        # A job directory in a batch with no record in it: not known to be published.
        dirs.append(self.p.job(9, dispatch=None))
        self.p.archived_record(9, "0001").unlink()
        summary = self.p.run("--delete")
        expected = {}
        for why in [why for _, why in cases.values()] + ["dispatch record is unreadable"]:
            expected[why] = expected.get(why, 0) + 1
        self.assertEqual((summary["pages"], summary["kept"]), (0, expected))
        self.assertTrue(all((d / "page").exists() for d in dirs))

    def test_an_unreadable_archived_dispatch_record_keeps_the_page(self):
        d = self.p.job(1, dispatch=None)
        path = self.p.archived_record(1, "0001")
        real = open

        def refuse(file, *args, **kwargs):
            if str(file) == str(path):
                raise OSError(5, "Input/output error")
            return real(file, *args, **kwargs)

        with mock.patch("builtins.open", refuse):
            summary = self.p.run("--delete")
        self.assertEqual((summary["pages"], summary["kept"]), (0, {"dispatch record is unreadable": 1}))
        self.assertTrue((d / "page").exists())

    def test_archived_dispatch_records_in_two_batches_must_be_the_same_record(self):
        other = Path(self.tmp.name) / "controller-archive"
        (other / "batches").mkdir(parents=True)
        same, differ, one_bad = (self.p.job(n, dispatch=None) for n in (1, 2, 3))
        self.p.archived_record(1, "0001")
        self.p.archived_record(1, "0001", root=other)
        self.p.archived_record(2, "0001", root=other)
        self.p.archived_record(2, "0004", root=other, held="scope")
        self.p.archived_record(3, "0001")
        self.p.archived_record(3, "0002", text="{")
        summary = self.p.run("--delete", "--dispatch-archive", str(other))
        self.assertEqual(summary["pages"], 1)
        self.assertEqual(summary["kept"], {hr.RECORDS_DISAGREE: 1, "dispatch record is unreadable": 1})
        self.assertEqual([(d / "page").exists() for d in (same, differ, one_bad)], [False, True, True])

    def test_the_newest_copy_of_an_archived_dispatch_record_gives_its_age(self):
        other = Path(self.tmp.name) / "controller-archive"
        (other / "batches").mkdir(parents=True)
        d = self.p.job(1, dispatch=None)
        self.p.archived_record(1, "0001")
        young = self.p.archived_record(1, "0001", root=other)
        os.utime(young, None)
        summary = self.p.run("--delete", "--dispatch-archive", str(other))
        self.assertEqual(summary["kept"], {"newer than the minimum age": 1})
        self.assertTrue((d / "page").exists())

    def test_a_live_dispatch_record_is_read_before_an_archived_one(self):
        d = self.p.job(1, dispatch="reserved")
        self.p.archived_record(1, "0001")
        summary = self.p.run("--delete")
        self.assertEqual((summary["kept"], summary["dispatch_from_archive"]), ({"dispatch record is reserved": 1}, 0))
        self.assertTrue((d / "page").exists())

    def test_a_live_dispatch_job_that_is_a_link_leading_nowhere_keeps_the_page(self):
        whole, record = (self.p.job(n, dispatch=None) for n in (1, 2))
        self.p.archived_record(1, "0001")
        self.p.archived_record(2, "0001")
        (self.p.dispatch / whole.name).symlink_to(self.p.dispatch / "nowhere")
        (self.p.dispatch / record.name).mkdir()
        (self.p.dispatch / record.name / "record.json").symlink_to(self.p.dispatch / "nowhere")
        summary = self.p.run("--delete")
        self.assertEqual((summary["pages"], summary["kept"], summary["dispatch_from_archive"]),
                         (0, {"dispatch record is unreadable": 2}, 0))
        self.assertTrue((whole / "page").exists() and (record / "page").exists())

    def test_the_archived_batches_are_listed_once_in_a_run(self):
        for n in range(1, 6):
            self.p.job(n, dispatch=None)
            self.p.archived_record(n, f"000{1 + n % 2}")
        self.p.job(6)  # its live record is there: no batch is listed for it
        listed, real = [], os.listdir

        def listdir(path="."):
            listed.append(str(path))
            return real(path)

        with mock.patch.object(hr.os, "listdir", listdir):
            summary = self.p.run("--delete")
        self.assertEqual((summary["pages"], summary["dispatch_from_archive"]), (6, 5))
        # Every batch before the locks are taken, and under them only the newest one again.
        self.assertEqual(sorted(x for x in listed if x.endswith("handoff/dispatch/jobs")),
                         [str(self.p.archive / "batches" / number / "handoff/dispatch/jobs")
                          for number in ("0001", "0002", "0002")])
        # A run that starts past the live jobs lists no batch's records.
        listed.clear()
        with mock.patch.object(hr.os, "listdir", listdir):
            self.p.run("--delete", "--resume-after", "0001/" + "0" * 64)
        self.assertEqual([x for x in listed if x.endswith("handoff/dispatch/jobs")], [])

    def test_a_record_archived_while_the_run_waited_for_the_locks_is_read(self):
        d = self.p.job(1, dispatch=None)
        self.p.archived_record(1, "0001")
        real = hr.flocked

        @contextlib.contextmanager
        def flocked(*args, **kwargs):
            with real(*args, **kwargs):
                self.p.archived_record(1, "0002", held="scope")
                yield

        with mock.patch.object(hr, "flocked", flocked):
            summary = self.p.run("--delete")
        self.assertEqual((summary["pages"], summary["kept"]), (0, {hr.RECORDS_DISAGREE: 1}))
        self.assertTrue((d / "page").exists())

    def test_a_record_archived_after_the_locks_were_taken_is_read(self):
        first, second = (self.p.job(n, dispatch=None) for n in (1, 2))
        self.p.archived_record(1, "0001")
        self.p.archived_record(2, "0001")
        real = hr.examine

        def examine(a, job, *args):
            if job == second.name:
                # The archive step, which does not hold these locks: once in the newest batch
                # known, once in a new one.
                self.p.archived_record(2, "0002", held="scope")
            return real(a, job, *args)

        with mock.patch.object(hr, "examine", examine):
            summary = self.p.run("--delete")
        self.assertEqual((summary["pages"], summary["kept"]), (1, {hr.RECORDS_DISAGREE: 1}))
        self.assertTrue((second / "page").exists())
        # The same in the newest batch known, which makes no new batch directory.
        third = self.p.job(3, dispatch=None)
        self.p.archived_record(3, "0001")

        def examine_third(a, job, *args):
            if job == third.name:
                self.p.archived_record(3, "0002", held="scope")
            return real(a, job, *args)

        with mock.patch.object(hr, "examine", examine_third):
            summary = self.p.run("--delete", "--resume-after", f"live/{second.name}")
        self.assertEqual((summary["pages"], summary["kept"]), (0, {hr.RECORDS_DISAGREE: 1}))

    def test_a_run_with_a_cursor_lists_before_the_locks_wherever_it_starts(self):
        self.p.job(1, dispatch=None)
        self.p.archived_record(1, "0001")
        cursor = Path(self.tmp.name) / "pages.cursor"
        cursor.write_text("0001/" + "0" * 64 + "\n")
        real, order = hr.flocked, []

        @contextlib.contextmanager
        def flocked(*args, **kwargs):
            with real(*args, **kwargs) as taken:
                order.append("locked")
                cursor.unlink()  # another run reached the end
                yield taken

        @contextlib.contextmanager
        def watched(secs, step, held="", limit=0.0):
            order.append(held)
            yield lambda: None

        with mock.patch.object(hr, "flocked", flocked), mock.patch.object(hr, "watched", watched):
            summary = self.p.run("--delete", "--cursor", str(cursor))
        # The hold limit's watchdog starts with the first lock, the stall watchdog after them all.
        self.assertEqual(order, [" while it listed the archived batches", " while it held the locks", "locked",
                                 " while it held the locks"])
        self.assertEqual(summary["pages"], 1)

    def test_a_link_that_leads_nowhere_in_a_batch_stops_the_run(self):
        d = self.p.job(1, dispatch=None)
        self.p.archived_record(1, "0001")
        for depth, part in enumerate(("handoff", "handoff/dispatch", "handoff/dispatch/jobs")):
            batch = self.p.archive / "batches" / f"000{depth + 2}"
            (batch / part).parent.mkdir(parents=True)
            (batch / part).symlink_to(batch / "nowhere")
            with self.assertRaises(SystemExit) as stopped:
                self.p.run("--delete")
            self.assertIn("leads nowhere", str(stopped.exception.code))
            (batch / part).unlink()
        self.assertTrue((d / "page").exists())

    def test_a_batch_whose_dispatch_records_cannot_be_listed_stops_the_run(self):
        d = self.p.job(1, dispatch=None)
        jobs = self.p.archived_record(1, "0001").parent.parent
        self.p.archived_record(1, "0002")
        real = os.listdir

        def listdir(path="."):
            if str(path) == str(jobs):
                raise OSError(5, "Input/output error")
            return real(path)

        with mock.patch.object(hr.os, "listdir", listdir), self.assertRaises(SystemExit) as stopped:
            self.p.run("--delete")
        self.assertIn("cannot be listed", str(stopped.exception.code))
        self.assertTrue((d / "page").exists())

    def test_the_watchdog_hears_from_the_run_for_each_batch_listed(self):
        self.p.job(1, dispatch=None)
        for n in range(1, 5):
            self.p.batch(f"000{n}")
        beats = {}

        @contextlib.contextmanager
        def watched(secs, step, held="", limit=0.0):
            yield lambda: beats.update({held: beats.get(held, 0) + 1})

        with mock.patch.object(hr, "watched", watched):
            self.p.run("--delete")
        # Four batches before the locks. Under them: the start, the newest batch, the one job.
        self.assertEqual(beats, {" while it listed the archived batches": 4, " while it held the locks": 3})

    def test_a_cursor_file_carries_a_stopped_run_on_and_goes_when_the_end_is_reached(self):
        jobs = [self.p.job(n) for n in (1, 2, 3)]
        cursor = Path(self.tmp.name) / "pages.cursor"
        summary = self.p.run("--delete", "--max-examined", "2", "--cursor", str(cursor))
        self.assertEqual((summary["pages"], summary["stopped"]), (2, "bound reached"))
        self.assertEqual(cursor.read_text(), f"live/{jobs[1].name}\n")
        summary = self.p.run("--delete", "--max-examined", "2", "--cursor", str(cursor))
        self.assertEqual((summary["pages"], summary["examined"], summary["stopped"]), (1, 1, None))
        self.assertFalse(cursor.exists())
        # The next run starts again at the first job.
        summary = self.p.run("--delete", "--max-examined", "2", "--cursor", str(cursor))
        self.assertEqual((summary["examined"], summary["stopped"]), (2, "bound reached"))
        with self.assertRaises(SystemExit):
            self.p.run("--cursor", str(cursor), "--resume-after", summary["last"])
        # A run that waited for the locks starts where the run that held them stopped.
        cursor.unlink()
        real = hr.flocked

        @contextlib.contextmanager
        def flocked(*args, **kwargs):
            with real(*args, **kwargs):
                cursor.write_text(f"live/{jobs[1].name}\n")
                yield
                self.assertFalse(cursor.exists())  # written before the locks are let go

        with mock.patch.object(hr, "flocked", flocked):
            summary = self.p.run("--delete", "--cursor", str(cursor))
        self.assertEqual((summary["examined"], summary["stopped"]), (1, None))
        # A file that does not hold a job is not a place to start from.
        cursor.write_text("somewhere\n")
        summary = self.p.run("--max-examined", "5", "--cursor", str(cursor))
        self.assertEqual((summary["examined"], summary["stopped"]), (3, None))

    @mock.patch.object(hr, "HOLD_SLACK_SECS", 0.0)
    def test_a_run_stops_before_a_job_that_could_hold_the_locks_too_long(self):
        jobs = [self.p.job(n) for n in (1, 2, 3)]
        cursor = Path(self.tmp.name) / "pages.cursor"

        def run(limit):
            ticks = iter(range(0, 1000, 10))  # held at 0; each later look at the clock is 10 s on
            with mock.patch.object(hr, "hold_clock", lambda: next(ticks)):
                return self.p.run("--delete", "--kept-read-secs", "60", "--max-hold-secs", str(limit),
                                  "--cursor", str(cursor))

        # Job 1 starts at 10 (10 + 60 <= 75) but its records took until 20 (20 + 60 > 75): its
        # page is not read, nothing moved, and the run fails.
        summary = run(75)
        self.assertEqual((self.p.code, summary["checked"], summary["stopped"], summary["last"]),
                         (1, 0, "hold limit reached", None))
        self.assertTrue((jobs[0] / "page").exists())
        # With 85, job 1 goes (70, 80) and job 2 does not start (30 + 60 > 85).
        summary = run(85)
        self.assertEqual((self.p.code, summary["pages"], summary["examined"], summary["stopped"]),
                         (0, 1, 1, "hold limit reached"))
        self.assertEqual(cursor.read_text(), f"live/{jobs[0].name}\n")
        self.assertTrue((jobs[1] / "page").exists())
        # Skipping the cursor's jobs counts too: job 1 is passed at 10, job 2 checked at 20.
        summary = run(75)
        self.assertEqual((self.p.code, summary["examined"], summary["stopped"]), (1, 0, "hold limit reached"))
        self.assertEqual(cursor.read_text(), f"live/{jobs[0].name}\n")
        # 0 is no limit.
        summary = self.p.run("--delete", "--max-hold-secs", "0", "--cursor", str(cursor))
        self.assertEqual((self.p.code, summary["pages"], summary["stopped"]), (0, 2, None))
        with self.assertRaises(SystemExit):
            self.p.run("--delete", "--kept-read-secs", "60", "--max-hold-secs", "60")
        # A dry run holds no lock: the limit is not checked against --kept-read-secs.
        self.p.run("--kept-read-secs", "250", "--stall-secs", "300")
        self.assertEqual(self.p.code, 0)

    def test_max_examined_counts_every_job_and_resume_after_goes_past_them(self):
        young = [self.p.job(n, age=1) for n in (1, 2)]
        good = self.p.job(3)
        summary = self.p.run("--delete", "--max-examined", "2")
        self.assertEqual((summary["pages"], summary["examined"], summary["stopped"]), (0, 2, "bound reached"))
        self.assertEqual(summary["last"], f"live/{young[1].name}")
        summary = self.p.run("--delete", "--max-examined", "2", "--resume-after", summary["last"])
        self.assertEqual((summary["pages"], summary["examined"], summary["stopped"]), (1, 1, None))
        self.assertFalse((good / "page").exists())

    def test_an_unreadable_unfinished_plan_stops_the_run(self):
        d = self.p.job(1)
        batch = self.p.batch("0001", complete=False)
        (batch / "bridge-plan.json").write_text("{")
        with self.assertRaises(SystemExit):
            self.p.run("--delete")
        self.assertTrue((d / "page").exists())

    def test_hard_links_free_space_only_when_the_last_one_goes(self):
        live = self.p.job(1)
        batch = self.p.batch("0001")
        copy = batch / "bridge" / "jobs" / live.name
        copy.mkdir(parents=True)
        for name in ("page", "record.json", "request.json"):
            os.link(live / name, copy / name)
        for delete in ((), ("--delete",)):
            summary = self.p.run(*delete)
            self.assertEqual((summary["pages"], summary["bytes"], summary["bytes_freed"], summary["still_linked"]),
                             (2, 600, 300, 1))
        self.assertFalse((live / "page").exists() or (copy / "page").exists())
        lines = [json.loads(x) for x in self.p.journal.read_text().splitlines() if '"deleted"' in x]
        self.assertEqual([x["last_link"] for x in lines], [False, True])

    def test_a_held_bridge_lock_stops_the_run_with_nothing_deleted(self):
        import fcntl
        d = self.p.job(1)
        for lock in (self.p.root / ".lock", self.p.step_lock):
            with open(lock, "a") as held:
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with self.assertRaises(SystemExit):
                    self.p.run("--delete")
            self.assertTrue((d / "page").exists())
        self.assertEqual(self.p.run()["pages"], 1)

    def test_a_missing_bridge_lock_is_not_created(self):
        d = self.p.job(1)
        (self.p.root / ".lock").unlink()
        with self.assertRaises(SystemExit):
            self.p.run("--delete")
        self.assertTrue((d / "page").exists())
        self.assertFalse((self.p.root / ".lock").exists())

    def test_a_missing_or_stale_confirmation_list_stops_the_run(self):
        d = self.p.job(1)
        self.p.confirmed_path.write_text("not a list\n")
        with self.assertRaises(SystemExit):
            self.p.run("--delete")
        self.assertTrue((d / "page").exists())

    def test_bounds(self):
        for n in (1, 2, 3):
            self.p.job(n)
        summary = self.p.run("--delete", "--max-jobs", "2")
        self.assertEqual((summary["pages"], summary["stopped"]), (2, "bound reached"))
        summary = self.p.run("--delete", "--max-bytes", "100")
        self.assertEqual((summary["pages"], summary["stopped"]), (0, "bound reached"))

    def test_a_page_that_is_a_link_or_a_stray_name_is_never_followed(self):
        d = self.p.job(1)
        (d / "page").unlink()
        (d / "page").symlink_to(self.p.kept_path(1))
        (self.p.root / "jobs" / "notes").mkdir()
        summary = self.p.run("--delete")
        self.assertEqual((summary["pages"], summary["kept"]), (0, {"page is not a regular file": 1}))
        self.assertTrue(self.p.kept_path(1).exists())


if __name__ == "__main__":
    unittest.main()
