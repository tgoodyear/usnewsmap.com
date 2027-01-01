"""Tests for archive_history.py (#1483), with synthetic stores only: a container in memory, a
controller state directory, a bridge tree and a SQLite stand-in for the BOINC database."""

import argparse
import base64
import collections
import contextlib
import email.utils
import errno
import fcntl
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import sqlite3
import subprocess
import shutil
import signal
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock


def load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


archive = load("archive_history")
scheduler = load("batch_scheduler")
IMAGE = "sha256:" + "a" * 64
DAY = 86400


def page_key(number):
    return f"sn12345678/1900-01-01/ed-1/seq-{number}"


def job_id(number):
    return f"{number:064x}"


def config():
    return {
        "schema_version": 1, "env": "dev", "account": "exchange123", "plan": "batch-test",
        "manifest": "v1/manifest.parquet", "image": IMAGE,
        "push_command": ["/opt/usnm/scripts/ocr-node/push-boinc-scan.sh"],
        "scans_root": "/tank/ocr/scans", "manifests_root": "/tank/ocr/manifests",
        "batch_size": 2, "max_pending": 4, "pages_per_host": 2,
        "source": "queue", "claim_queues": ["ocr-bulk"], "lease_hours": 96,
    }


def journal(number, page, stage, *, plan="batch-test", parent=None):
    job = {"id": job_id(number), "message": {"page": page, "batch": "test_batch", "language": "deu",
                                            "reason": "bulk"}, "engine": {"image": IMAGE},
           "scan": {"sha256": hashlib.sha256(b"synthetic page").hexdigest(), "bytes": 14}}
    record = {"stage": stage, "plan": plan, "stamp": f"20261020T0000{number:02d}000000Z", "job": job}
    if parent is not None:
        job.update(v=2, retry_of=job_id(parent), attempt=1)
        record["retry"] = {"previous_job": job_id(parent), "previous_attempt": 0, "app_version_num": 3}
    return record


def claim(number):
    page = page_key(number)
    return {"page": page, "doc_id": page.replace("/", "_"), "batch": "test_batch",
            "scan_base": f"keep/test_batch/sn12345678/1900-01-01/1/{number}",
            "scan": f"/tank/ocr/scans/keep/test_batch/sn12345678/1900-01-01/1/{number}.jp2",
            "message": f"{number:064x}", "pushed_to": "container"}


class FakeContainer:
    """The hand-off container: blobs with ETags, Content-MD5 and Last-Modified, and the lease."""

    excludes_retries = True  # as SshHandoff, the only store that failed pages are archived from

    def confirm_lock(self):
        assert self.lease is not None

    def __init__(self):
        self.blobs = {}
        self.lease = None
        self.lease_blob_state = "available"
        self.fail_deletes_after = None
        self.deletes = 0
        self.acquired = 0
        self.md5 = True
        self.uploads = []
        self.lock = threading.Lock()

    def put(self, name, data, modified):
        etag = '"0x' + hashlib.sha256(data + name.encode()).hexdigest()[:16].upper() + '"'
        self.blobs[name] = {"data": data, "etag": etag, "modified": email.utils.formatdate(modified, usegmt=True)}

    def list(self, prefix):
        with self.lock:
            return [{"name": name, "etag": blob["etag"], "size": len(blob["data"]),
                     "md5": base64.b64encode(hashlib.md5(blob["data"]).digest()).decode() if self.md5 else None,
                     "modified": blob["modified"]}
                    for name, blob in sorted(self.blobs.items()) if name.startswith(prefix)]

    def get(self, name):
        with self.lock:
            blob = self.blobs[name]
            return blob["data"], blob["etag"]

    def lease_state(self, name):
        return self.lease_blob_state

    def acquire(self, name):
        archive.require(self.lease_blob_state in archive.FREE_LEASE_STATES, "leased")
        self.acquired += 1
        self.lease_blob_state, self.lease = "leased", "lease-id"
        return self.lease

    def release(self, name, lease):
        assert lease == self.lease
        self.lease_blob_state, self.lease = "available", None

    def delete(self, name, etag):
        with self.lock:
            if self.fail_deletes_after is not None and self.deletes >= self.fail_deletes_after:
                raise RuntimeError("hand-off storage DELETE failed: injected")
            if name not in self.blobs:
                return False
            archive.require(self.blobs[name]["etag"] == etag, f"{name} changed after it was archived")
            del self.blobs[name]
            self.deletes += 1
            return True

    def snapshot(self):
        return {name: (blob["etag"], blob["data"]) for name, blob in self.blobs.items()}, self.lease_blob_state

    def upload(self, name, data, md5=None):
        with self.lock:
            if name in self.blobs:
                return False
            if md5:
                archive.require(base64.b64encode(hashlib.md5(data).digest()).decode() == md5, "Md5Mismatch")
            self.uploads.append(name)
            self.put(name, data, time.time())
            return True


def tree(root):
    root = Path(root)
    if not root.exists():
        return {}
    return {str(path.relative_to(root)): (hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir")
            for path in sorted(root.rglob("*"))}


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = archive.main(argv)
    lines = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    try:
        errors = [json.loads(line) for line in err.getvalue().splitlines() if line.strip()]
    except ValueError:
        raise AssertionError(err.getvalue())
    return code, (lines[-1] if lines else None), errors


class DispatchFixture(unittest.TestCase):
    """The controller host's stores: a container, a controller state directory, an archive."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.config_path = root / "config.json"
        self.config_path.write_text(json.dumps(config()))
        self.state_dir = root / "state"
        self.state_dir.mkdir()
        (self.state_dir / "controller.lock").touch()  # as the controller's first tick left it
        self.archive_dir = root / "archive"
        now = time.time()
        self.container = self.make_container(root)
        # Pages 1 to 7 are this plan's; page 20 is an older plan's, no longer claimed here.
        layout = [
            (1, [journal(1, page_key(1), "published")], now - 10 * DAY),
            (2, [journal(2, page_key(2), "published")], now - 9 * DAY),
            # A failed first attempt and its reviewed retry, which was published.
            (3, [journal(3, page_key(3), "failed"), journal(30, page_key(3), "published", parent=3)], now - 8 * DAY),
            (4, [journal(4, page_key(4), "submitted")], now - 12 * DAY),
            (5, [journal(5, page_key(5), "published")], now - 3600),
            (6, [journal(6, page_key(6), "reserved")], now - 11 * DAY),
            (20, [journal(20, page_key(20), "published", plan="older-plan")], now - 20 * DAY),
        ]
        for _, records, modified in layout:
            for record in records:
                job = record["job"]["id"]
                self.container.put(f"dispatch/jobs/{job}/record.json", json.dumps(record).encode(), modified)
                self.container.put(f"dispatch/jobs/{job}/request.json", b'{"synthetic": true}', modified)
                self.container.put(f"dispatch/jobs/{job}/page", b"synthetic page " + job.encode(), modified)
                if record["stage"] == "published":
                    self.container.put(f"dispatch/jobs/{job}/accepted/ledger.json", b"{}", modified)
                    self.container.put(f"spool/{job}/usnm_{job}__file_result.json", b"{}", modified)
        self.container.put(f"dispatch/quarantine/{job_id(3)}/reason.json", b'{"why": "synthetic"}', now - 8 * DAY)
        self.container.put("claims/sn12345678_1900-01-01_ed-1_seq-1.json", b'{"ended": "finished"}', now - 10 * DAY)
        self.container.put("scheduler/controller.lock", b'{"schema_version":1}\n', now - 30 * DAY)
        loaded = scheduler.load_config(self.config_path)
        self.state = {
            "config_sha256": scheduler.digest(loaded),
            "claims": {page_key(n): claim(n) for n in (1, 2, 3, 4, 5, 6, 7)},
            "selected": {page_key(n): int(now - 12 * DAY) for n in (1, 2, 3, 4, 5, 6, 7)},
            "held_since": {job_id(4): int(now - 3600)},
            "dead_lettered": {job_id(3): int(now - 9 * DAY)},
            "published": 4, "started_at": int(now - 30 * DAY),
        }
        (self.state_dir / "state.json").write_text(json.dumps(self.state, sort_keys=True) + "\n")
        self.units = {"timer": "inactive", "service": "inactive"}
        self.patches = [
            mock.patch.object(archive, "open_container", lambda args, path, config_: self.store()),
            mock.patch.object(archive, "unit_state", lambda unit: self.units[unit.rsplit(".", 1)[1]]),
        ]
        for patch in self.patches:
            patch.start()

    def make_container(self, root):
        """The hand-off the tests fill; OnpremMixin swaps in a root on the BOINC host."""
        return FakeContainer()

    def store(self):
        """What the tool under test reads and changes the hand-off through."""
        return self.container

    def tearDown(self):
        for patch in self.patches:
            patch.stop()
        self.tmp.cleanup()

    def argv(self, *extra, pages=10):
        return ["dispatch", "--config", str(self.config_path), "--state-dir", str(self.state_dir),
                "--archive-dir", str(self.archive_dir), "--pages", str(pages), *extra]

    def apply(self, *extra, pages=10):
        return run(self.argv("--apply", "--confirm-controller-paused", *extra, pages=pages))

    def snapshot(self):
        return self.container.snapshot(), tree(self.state_dir), tree(self.archive_dir)

    def state_now(self):
        return json.loads((self.state_dir / "state.json").read_text())

    @contextlib.contextmanager
    def damaged_write(self):
        """The first request.json copied into the archive lands with its last byte changed; yields
        the names that were damaged."""
        real, damaged, lock = archive.write_atomic, [], threading.Lock()

        def write(path, data):
            with lock:
                bad = not damaged and "handoff" in path.parts and path.name == "request.json"
                if bad:
                    damaged.append(str(path)[str(path).index("dispatch/jobs/"):])
            real(path, data[:-1] + b"!" if bad else data)

        with mock.patch.object(archive, "write_atomic", write):
            yield damaged

    def jobs_in_container(self):
        return {match[1] for match in map(archive.JOB_BLOB.fullmatch, self.container.blobs) if match}


class DispatchTests(DispatchFixture):
    """The controller host's step: the controller state, then the hand-off blobs."""

    def test_dry_run_reads_only_and_picks_the_oldest_published_pages(self):
        before = self.snapshot()
        code, summary, _ = run(self.argv(pages=3))
        self.assertEqual(code, 0)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.container.acquired, 0)
        self.assertFalse(self.archive_dir.exists())
        self.assertFalse(summary["apply"])
        self.assertEqual(summary["journals"], 8)
        self.assertEqual((summary["pages"]["eligible"], summary["pages"]["eligible_this_plan"]), (4, 3))
        self.assertEqual(summary["pages"]["skipped"], {
            "current_journal_reserved": 1, "current_journal_submitted": 1, "published_too_recently": 1})
        # Oldest published first: the older plan's page, then pages 1 and 2; page 3 waits.
        self.assertEqual(summary["batch"]["pages"], 3)
        self.assertEqual(summary["batch"]["this_plan_pages"], 2)
        self.assertEqual(summary["batch"]["other_plan_pages"], 1)
        self.assertEqual(summary["after_batch"]["journals"], 5)
        self.assertEqual(summary["after_batch"]["state_claims"], 5)
        self.assertEqual(summary["outstanding_pages"], {"before": 1, "after": 1, "unchanged": True, "error": None})
        self.assertTrue(summary["controller"]["paused"])

    def test_the_controller_checked_by_default_is_the_main_plans_unit(self):
        # One unit per plan since #1690: the live plan ticks in usnm-boinc-priority-controller@main.
        asked = []

        def state(unit):
            asked.append(unit)
            return self.units[unit.rsplit(".", 1)[1]]

        with mock.patch.object(archive, "unit_state", state):
            code, summary, _ = run(self.argv(pages=3))
        self.assertEqual(code, 0)
        self.assertEqual(sorted(set(asked)), ["usnm-boinc-priority-controller@main.service",
                                              "usnm-boinc-priority-controller@main.timer"])
        self.assertTrue(summary["controller"]["paused"])

    def test_a_damaged_write_deletes_nothing_of_its_job_and_is_copied_again(self):
        before = set(self.container.blobs)
        with self.damaged_write() as damaged:
            code, _, errors = self.apply(pages=3)
        self.assertEqual(code, 1, errors)
        self.assertIn(f"the archived copy of {damaged[0]}", errors[-1]["error"])
        job = archive.JOB_BLOB.fullmatch(damaged[0])[1]
        self.assertLessEqual({name for name in before if archive.JOB_BLOB.fullmatch(name)
                              and archive.JOB_BLOB.fullmatch(name)[1] == job}, set(self.container.blobs))
        code, receipt, _ = self.apply(pages=3)
        self.assertEqual(code, 0, receipt)
        self.assertNotIn(job, self.jobs_in_container())

    def test_apply_refuses_unless_the_controller_is_paused_and_idle(self):
        before = self.snapshot()
        code, _, errors = run(self.argv("--apply"))
        self.assertEqual(code, 1)
        self.assertIn("--confirm-controller-paused", errors[-1]["error"])
        self.units["timer"] = "active"
        code, _, errors = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("not paused", errors[-1]["error"])
        self.units.update(timer="inactive", service="activating")
        self.assertEqual(self.apply()[0], 1)
        self.units["service"] = "failed"
        self.container.lease_blob_state = "leased"
        code, _, errors = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("lease is leased", errors[-1]["error"])
        self.container.lease_blob_state = "available"
        (self.state_dir / "controller.lock").unlink()
        code, _, errors = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("controller.lock is missing", errors[-1]["error"])
        with open(self.state_dir / "controller.lock", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            before = self.snapshot()
            code, _, errors = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("locked", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.container.acquired, 0)

    def test_apply_archives_every_store_in_lockstep(self):
        originals = self.container.snapshot()[0]
        code, receipt, _ = self.apply()
        self.assertEqual(code, 0, receipt)
        archived = {job_id(n) for n in (1, 2, 3, 30, 20)}
        self.assertTrue(receipt["complete"])
        self.assertEqual((receipt["pages"], receipt["jobs"]), (4, 5))
        self.assertEqual((receipt["before"]["journals"], receipt["after"]["journals"]), (8, 3))
        # The hand-off: every blob of the archived jobs is gone, and held byte for byte.
        self.assertFalse(self.jobs_in_container() & archived)
        self.assertEqual(self.jobs_in_container(), {job_id(n) for n in (4, 5, 6)})
        batch = self.archive_dir / "batches/0001"
        copies = {name: data for name, (_, data) in originals.items()
                  if archive.JOB_BLOB.fullmatch(name) and archive.JOB_BLOB.fullmatch(name)[1] in archived}
        self.assertEqual(len(copies), receipt["handoff"]["blobs"])
        for name, data in copies.items():
            self.assertEqual((batch / "handoff" / name).read_bytes(), data)
        # Claim files and the lease blob are not job history; they stay.
        self.assertIn("claims/sn12345678_1900-01-01_ed-1_seq-1.json", self.container.blobs)
        self.assertEqual(self.container.lease_blob_state, "available")
        # The controller: the pages' claims and selections, and the jobs' entries, moved out.
        state = self.state_now()
        self.assertEqual(sorted(state["claims"]), [page_key(n) for n in (4, 5, 6, 7)])
        self.assertEqual(sorted(state["selected"]), [page_key(n) for n in (4, 5, 6, 7)])
        self.assertEqual(state["dead_lettered"], {})
        self.assertEqual(state["held_since"], self.state["held_since"])
        self.assertEqual(state["published"], 1)
        saved = json.loads((batch / "controller/state-entries.json").read_text())
        self.assertEqual(saved["claims"], {page_key(n): claim(n) for n in (1, 2, 3)})
        self.assertEqual(saved["dead_lettered"], self.state["dead_lettered"])
        # What a tick would now see: owned_records accepts what is left, and the only page that
        # needs work is the one that needed it before.
        left = [json.loads(blob["data"]) for name, blob in self.container.blobs.items()
                if name.endswith("/record.json")]
        loaded = {**scheduler.load_config(self.config_path), "pages": archive.claimed_pages(state)}
        owned = scheduler.owned_records(loaded, left)
        self.assertEqual(sorted(owned), [page_key(n) for n in (4, 5, 6)])
        self.assertEqual(archive.outstanding(scheduler, loaded, state, left), {page_key(7)})
        # Nothing else is old and published enough: no second batch is made.
        code, summary, _ = self.apply()
        self.assertEqual(code, 0)
        self.assertIsNone(summary["batch"])
        self.assertEqual(archive.batch_dirs(self.archive_dir), [batch])

    def test_a_deadline_retried_page_is_outstanding_until_its_own_job_is_exported(self):
        # #1417: page 8's job failed for good and was dead-lettered; an operator retried its
        # newer message with another deadline, which the next export builds.
        loaded = scheduler.load_config(self.config_path)
        failed = journal(8, page_key(8), "failed")
        failed["job"]["message"]["queued_at"] = "2026-10-25T15:52:00Z"
        failed["job"]["engine"]["timeout_secs"] = 600
        plain = {"claims": {page_key(8): claim(8)}, "dead_lettered": {job_id(8): 1}}
        self.assertEqual(archive.outstanding(scheduler, loaded, plain, [failed]), set())
        state = {**plain, "claims": {page_key(8): {**claim(8), "message": "e" * 64, "supersedes": job_id(8)}}}
        self.assertEqual(archive.outstanding(scheduler, loaded, state, [failed]), {page_key(8)})
        retried = journal(80, page_key(8), "reserved")
        retried["job"]["message"]["queued_at"] = "2026-10-27T09:00:00Z"
        retried["job"]["engine"]["timeout_secs"] = 3600
        state["deadline_retries"] = {job_id(8): {"page": page_key(8), "message": "e" * 64,
                                                 "queued_at": "2026-10-27T09:00:00Z", "timeout_secs": 3600}}
        self.assertEqual(archive.outstanding(scheduler, loaded, state, [failed, retried]), set())
        retried["stage"] = "prepared"
        self.assertEqual(archive.outstanding(scheduler, loaded, state, [retried, failed]), {page_key(8)})

    def test_a_batch_stopped_half_way_resumes_where_it_stopped(self):
        originals = self.container.snapshot()[0]
        self.container.fail_deletes_after = 4
        code, _, errors = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("injected", errors[-1]["error"])
        self.assertEqual(self.container.lease_blob_state, "available")
        batch = self.archive_dir / "batches/0001"
        self.assertFalse((batch / "receipts/dispatch.json").exists())
        # The controller step went first and is complete; the hand-off is part done.
        self.assertNotIn(page_key(1), self.state_now()["claims"])
        self.assertEqual(self.container.deletes, 4)
        code, summary, _ = run(self.argv())
        self.assertEqual(code, 0)
        self.assertEqual(summary["resume"], {"batch": "0001", "pages": 4, "jobs": 5})
        self.container.fail_deletes_after = None
        code, receipt, _ = self.apply()
        self.assertEqual(code, 0)
        self.assertEqual(receipt["batch"], "0001")
        self.assertTrue(receipt["controller"]["resumed"])
        self.assertEqual(self.jobs_in_container(), {job_id(n) for n in (4, 5, 6)})
        archived = {job_id(n) for n in (1, 2, 3, 30, 20)}
        for name, (_, data) in originals.items():
            if archive.JOB_BLOB.fullmatch(name) and archive.JOB_BLOB.fullmatch(name)[1] in archived:
                self.assertEqual((batch / "handoff" / name).read_bytes(), data)
        self.assertEqual(archive.batch_dirs(self.archive_dir), [batch])

    def test_an_older_plans_page_a_checked_plan_claimed_stays(self):
        # Copilot on #1714: page 20's journal is an older plan's. A checked plan's claim keeps it.
        other = self.state_dir.parent / "checked-plan"
        other.mkdir()
        (other / "state.json").write_text(json.dumps({"claims": {page_key(20): {"batch": "test_batch"}},
                                                      "selected": {}}))
        code, summary, _ = run(self.argv("--check-state-dir", str(other)))
        self.assertEqual(code, 0)
        self.assertEqual(summary["pages"]["skipped"]["claimed_by_another_plan"], 1)
        self.assertEqual(summary["batch"]["other_plan_pages"], 0)

    def test_a_refill_workers_claims_count_before_a_tick_took_them_in(self):
        # Pages 4 and 5 wait on BOINC. Their claims are only in the worker's hand-over file.
        def without(pages, **more):
            state = {**self.state, "plan": "batch-test", **more,
                     "claims": {page: claim for page, claim in self.state["claims"].items() if page not in pages}}
            (self.state_dir / "state.json").write_text(json.dumps(state))

        expected = run(self.argv())[1]
        pages = {page_key(n) for n in (4, 5, 6)}
        handover = self.state_dir.parent / "handover.json"
        entries = []
        for made in map(claim, (4, 5, 6)):
            base = {"page": made["page"], "message": made["message"], "item": None, "scan": None,
                    "release": False, "source_truncated": None}
            item = {**{key: made[key] for key in ("page", "doc_id", "batch")}, "scan": made["scan_base"],
                    "message_sha256": made["message"]}
            entries += [{**base, "item": item}, {**base, "scan": made["scan"]}]
        entries = [{"seq": seq, "entry": entry} for seq, entry in enumerate(entries, 1)]
        handover.write_text(json.dumps({"schema_version": 1, "plan": "batch-test", "entries": entries}))
        without(pages)
        lost = run(self.argv())[1]
        without(pages, refill_worker_file=str(handover), refill_worker_seq=0)
        code, summary, _ = run(self.argv())
        self.assertEqual(code, 0)
        self.assertNotEqual(lost, expected)
        self.assertEqual(summary["outstanding_pages"], expected["outstanding_pages"])
        self.assertEqual(summary["after_batch"]["state_claims"], expected["after_batch"]["state_claims"])

    def test_a_page_the_refill_worker_has_news_of_waits_for_the_next_tick(self):
        # The tick may not have taken in the scan of a job that is published already. The batch
        # moves claims out of state.json, so a claim that is only a view would stop it halfway.
        eligible = run(self.argv())[1]["pages"]["eligible"]
        made = self.state["claims"][page_key(1)]
        handover = self.state_dir.parent / "handover.json"
        handover.write_text(json.dumps({"schema_version": 1, "plan": "batch-test", "entries": [
            {"seq": 1, "entry": {"page": page_key(1), "message": made["message"], "item": None,
                                 "scan": {"bytes": 1, "sha256": "0" * 64}, "release": False,
                                 "source_truncated": None}}]}))
        (self.state_dir / "state.json").write_text(json.dumps(
            {**self.state, "plan": "batch-test", "refill_worker_file": str(handover), "refill_worker_seq": 0}))
        code, summary, _ = run(self.argv())
        self.assertEqual((code, summary["pages"]["eligible"]), (0, eligible - 1))
        self.assertEqual(summary["pages"]["skipped"]["waits_for_the_next_tick"], 1)
        self.assertEqual(self.apply()[0], 0)
        self.assertIn(page_key(1), json.loads((self.state_dir / "state.json").read_text())["claims"])

    def test_a_resume_refuses_a_page_a_checked_plan_claimed_since(self):
        self.container.fail_deletes_after = 4
        code, _, _ = self.apply()
        self.assertEqual(code, 1)
        other = self.state_dir.parent / "checked-plan"
        other.mkdir()
        (other / "state.json").write_text(json.dumps({"claims": {}, "selected": {page_key(2): 1}}))
        self.container.fail_deletes_after = None
        deletes = self.container.deletes
        code, _, errors = self.apply("--check-state-dir", str(other))
        self.assertEqual(code, 1)
        self.assertIn("claimed or selected by a checked plan", errors[-1]["error"])
        self.assertEqual(self.container.deletes, deletes)
        # Without that claim the resume finishes.
        (other / "state.json").write_text(json.dumps({"claims": {}, "selected": {}}))
        code, receipt, _ = self.apply("--check-state-dir", str(other))
        self.assertEqual((code, receipt["batch"]), (0, "0001"))

    def test_a_resume_checks_archived_copies_by_their_sha256(self):
        self.container.md5 = False
        originals = self.container.snapshot()[0]
        self.container.fail_deletes_after = 4
        self.assertEqual(self.apply()[0], 1)
        handoff = self.archive_dir / "batches/0001/handoff"
        copied = [name for name in sorted(originals) if (handoff / name).is_file()]
        live = [name for name in copied if name in self.container.blobs]
        gone = [name for name in copied if name not in self.container.blobs]
        self.assertTrue(live and gone)

        def swap(name):
            # Same size, other bytes: without Content-MD5 only the sha256 tells them apart.
            data = originals[name][1]
            (handoff / name).write_bytes(bytes([data[0] ^ 1]) + data[1:])

        swap(gone[0])
        swap(live[0])
        self.container.fail_deletes_after = None
        code, _, errors = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("archived copy is missing or wrong", errors[-1]["error"])
        (handoff / gone[0]).write_bytes(originals[gone[0]][1])
        code, receipt, _ = self.apply()
        self.assertEqual(code, 0, receipt)
        # The live blob was copied again rather than deleted against the wrong copy.
        for name in copied:
            self.assertEqual((handoff / name).read_bytes(), originals[name][1])

    def test_a_blob_changed_since_the_plan_stops_the_resume(self):
        self.container.fail_deletes_after = 1
        self.assertEqual(self.apply()[0], 1)
        name = next(name for name in sorted(self.container.blobs) if name.endswith("/record.json")
                    and job_id(20) in name)
        self.container.put(name, b'{"changed": true}', time.time())
        self.container.fail_deletes_after = None
        left = set(self.container.blobs)
        code, _, errors = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("changed since the batch was planned", errors[-1]["error"])
        self.assertEqual(set(self.container.blobs), left)

    def test_a_fixed_page_list_is_never_archived(self):
        fixed = config()
        for key in ("source", "claim_queues", "lease_hours"):
            del fixed[key]
        fixed["batch"] = "test_batch"
        fixed["pages"] = [{"page": page_key(n), "scan": f"/tank/ocr/scans/keep/test_batch/{n}.jp2"} for n in range(1, 8)]
        self.config_path.write_text(json.dumps(fixed))
        self.state["config_sha256"] = scheduler.digest(scheduler.load_config(self.config_path))
        (self.state_dir / "state.json").write_text(json.dumps(self.state))
        code, summary, _ = run(self.argv())
        self.assertEqual(code, 0)
        self.assertEqual(summary["pages"]["skipped"]["fixed_page_allocation"], 3)
        self.assertEqual(summary["batch"]["this_plan_pages"], 0)
        self.assertEqual(summary["outstanding_pages"], {"before": 1, "after": 1, "unchanged": True, "error": None})
        # A configured page whose only journal is an older plan's stays: the tick refuses it
        # today, and archiving the journal would let the tick export it again.
        fixed["pages"].append({"page": page_key(20), "scan": "/tank/ocr/scans/keep/test_batch/20.jp2"})
        self.config_path.write_text(json.dumps(fixed))
        self.state["config_sha256"] = scheduler.digest(scheduler.load_config(self.config_path))
        (self.state_dir / "state.json").write_text(json.dumps(self.state))
        code, summary, _ = run(self.argv())
        self.assertEqual(code, 0)
        self.assertEqual(summary["pages"]["skipped"]["allocated_to_current_plan"], 1)
        self.assertEqual(summary["batch"]["pages"], 0)
        self.assertIn("another plan", summary["outstanding_pages"]["error"])
        before = self.snapshot()
        code, _, errors = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("don't agree already", errors[-1]["error"])
        self.assertEqual(before[0], self.snapshot()[0])


    def put_journal(self, record, modified):
        job = record["job"]["id"]
        self.container.put(f"dispatch/jobs/{job}/record.json", json.dumps(record).encode(), modified)

    def test_a_page_in_an_ownership_conflict_is_passed_over_and_the_rest_archived(self):
        # #1685, #2146: page 1 is claimed here and another plan's journal is for it too (that plan
        # claimed the message after this plan's lease lapsed). A tick passes over the page; the
        # archive used to refuse the whole run, and the journals then passed the cap (#2131).
        self.put_journal(journal(40, page_key(1), "reserved", plan="native-feed-9"), time.time() - 10 * DAY)
        code, summary, _ = run(self.argv())
        self.assertEqual(code, 0)
        self.assertEqual(summary["ownership_conflicts"],
                         {"pages": 1, "first": [page_key(1)], "settled_elsewhere": 0})
        # This plan's published journal of page 1 would qualify; it stays for the conflict. The other
        # plan's reserved one isn't published, so it's skipped for that first.
        self.assertEqual(summary["pages"]["skipped"]["ownership_conflict"], 1)
        self.assertEqual(summary["pages"]["skipped"]["current_journal_reserved"], 2)
        self.assertTrue(summary["outstanding_pages"]["unchanged"])
        code, receipt, errors = self.apply()
        self.assertEqual(code, 0, receipt)
        self.assertEqual((receipt["pages"], receipt["jobs"]), (3, 4))
        # Page 1's journals, this plan's and the other plan's, and its claim are left as they are.
        self.assertIn(job_id(1), self.jobs_in_container())
        self.assertIn(job_id(40), self.jobs_in_container())
        self.assertFalse(self.jobs_in_container() & {job_id(n) for n in (2, 3, 30, 20)})
        self.assertIn(page_key(1), self.state_now()["claims"])
        self.assertTrue(any("passed over 1 claimed pages" in str(line.get("message", "")) for line in errors))

    def test_a_page_with_two_first_jobs_is_passed_over_and_the_rest_archived(self):
        # #1698: a tick passes over the page, so the archive does too, and leaves both journals and
        # the claim for an operator.
        self.put_journal(journal(40, page_key(1), "reserved"), time.time() - 10 * DAY)
        code, receipt, errors = self.apply()
        self.assertEqual(code, 0, receipt)
        self.assertEqual((receipt["pages"], receipt["jobs"]), (3, 4))
        self.assertEqual(self.jobs_in_container() & {job_id(n) for n in (1, 2, 3, 20, 30, 40)}, {job_id(1), job_id(40)})
        self.assertIn(page_key(1), self.state_now()["claims"])
        self.assertTrue(any("passed over 1 claimed pages" in str(line.get("message", "")) for line in errors))

    def test_an_own_journal_with_another_image_still_refuses_beside_a_conflict(self):
        # Passing over a conflict doesn't pass over the plan's own corruption, as a tick doesn't.
        self.put_journal(journal(40, page_key(1), "reserved", plan="native-feed-9"), time.time() - 10 * DAY)
        record = journal(7, page_key(7), "reserved")
        record["job"]["engine"]["image"] = "sha256:" + "e" * 64
        self.put_journal(record, time.time() - 10 * DAY)
        before = self.snapshot()
        code, _, errors = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("the journals and state don't agree already", errors[-1]["error"])
        self.assertIn("different allocation/image", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())


HELD = "scope deu/frak2021 is held from publication: not calibrated (#835)"


class ShortPauseTests(DispatchFixture):
    """dispatch --pre-copy, --apply --short-pause and --finish: most of a batch's time spent with the
    controller running, and still no blob deleted without a verified copy in the batch."""

    BATCH_JOBS = {job_id(n) for n in (1, 2, 3, 20, 30)}

    def setUp(self):
        super().setUp()
        self.staging = self.archive_dir / "staging"
        self.batch = self.archive_dir / "batches/0001"
        self.total = sum(1 for name in self.container.blobs
                         if (match := archive.JOB_BLOB.fullmatch(name)) and match[1] in self.BATCH_JOBS)
        # Every delete, in every test here, is checked at the moment it is asked for.
        real = archive.delete_blobs

        def delete(container, doomed):
            listed = archive.list_job_blobs(container)
            for name, _ in doomed:
                self.assertTrue(archive.verified_copy(self.batch / "handoff" / name,
                                                      self.batch / "handoff-sha256" / (name + ".sha256"),
                                                      listed[name]), f"{name} deleted without a verified copy")
            return real(container, doomed)

        patch = mock.patch.object(archive, "delete_blobs", delete)
        patch.start()
        self.addCleanup(patch.stop)

    def pre_copy(self, *extra, pages=10):
        self.units = {"timer": "active", "service": "active"}
        try:
            return run(self.argv("--pre-copy", *extra, pages=pages))
        finally:
            self.units = {"timer": "inactive", "service": "inactive"}

    def short(self, *extra):
        return self.apply("--short-pause", *extra)

    def finish(self):
        self.units = {"timer": "active", "service": "active"}
        try:
            return run(self.argv("--finish"))
        finally:
            self.units = {"timer": "inactive", "service": "inactive"}

    def marker(self):
        return self.batch / "dispatch-drained.json"

    def receipt(self):
        return self.batch / "receipts/dispatch.json"

    def staged_file(self, name):
        return self.staging / "blobs" / name

    def assert_archived(self, before):
        """The batch is complete: every blob of its jobs is in it as it was, and gone from the store."""
        self.assertTrue(self.receipt().is_file())
        self.assertFalse(self.BATCH_JOBS & self.jobs_in_container())
        held = {str(path.relative_to(self.batch / "handoff")): path.read_bytes()
                for path in (self.batch / "handoff").rglob("*") if path.is_file()}
        self.assertEqual(held, {name: blob["data"] for name, blob in before.items()
                                if (match := archive.JOB_BLOB.fullmatch(name)) and match[1] in self.BATCH_JOBS})

    def blobs_before(self):
        return {name: dict(blob) for name, blob in self.container.blobs.items()}

    @contextlib.contextmanager
    def failing(self, function, when=lambda *args: True):
        """The first call of archive.<function> that `when` picks raises, as a crash there would."""
        real, failed, lock = getattr(archive, function), [], threading.Lock()

        def call(*args, **kwargs):
            with lock:
                now = not failed and when(*args)
                if now:
                    failed.append(args)
            if now:
                raise OSError("injected")
            return real(*args, **kwargs)

        with mock.patch.object(archive, function, call):
            yield failed
        self.assertTrue(failed, f"{function} was never made to fail")

    def test_the_whole_way_uses_every_staged_copy(self):
        before, state = self.blobs_before(), self.state_now()
        code, copied, errors = self.pre_copy()
        self.assertEqual(code, 0, errors)
        self.assertEqual((copied["copied"], copied["reused"], copied["not_staged"]), (self.total, 0, 0))
        # The pre-copy changed neither the hand-off nor the state, and planned no batch.
        self.assertEqual((self.blobs_before(), self.state_now()), (before, state))
        self.assertFalse(self.batch.exists())
        with mock.patch.object(archive, "write_atomic", wraps=archive.write_atomic) as write:
            code, drained, errors = self.short()
        self.assertEqual(code, 0, errors)
        self.assertEqual((drained["batch"], drained["complete"], drained["drained"], drained["staged"],
                          drained["deleted_now"]), ("0001", False, True, self.total, self.total))
        self.assertFalse([call.args[0] for call in write.call_args_list if "handoff" in call.args[0].parts])
        self.assertFalse(self.receipt().exists())
        code, receipt, errors = self.finish()
        self.assertEqual(code, 0, errors)
        self.assert_archived(before)
        self.assertEqual(json.loads(self.receipt().read_text()),
                         {key: value for key, value in receipt.items() if key not in ("event", "apply")})
        self.assertTrue(receipt["complete"])
        self.assertEqual((receipt["handoff"]["blobs"], receipt["handoff"]["staged"], receipt["after"]["journals"]),
                         (self.total, self.total, 3))
        self.assertEqual(archive.dispatched(self.batch)["jobs"], sorted(self.BATCH_JOBS))
        self.assertFalse(self.staged_file(f"dispatch/jobs/{job_id(1)}/record.json").exists())

    def test_the_receipt_says_what_a_plain_dispatch_says(self):
        self.pre_copy()
        self.short()
        _, short, _ = self.finish()
        other = type(self)("test_the_receipt_says_what_a_plain_dispatch_says")
        other.setUp()
        try:
            _, plain, _ = other.apply()
        finally:
            other.doCleanups()
            other.tearDown()
        self.assertEqual({key: short["handoff"][key] for key in plain["handoff"]}, plain["handoff"])
        self.assertEqual(set(plain), set(short))
        self.assertEqual(set(plain["after"]), set(short["after"]))
        self.assertEqual({k: v for k, v in short["after"].items() if k != "state_sha256"},
                         {k: v for k, v in plain["after"].items() if k != "state_sha256"})

    def test_without_the_flag_the_staging_is_left_alone(self):
        before = self.blobs_before()
        self.pre_copy()
        staged = tree(self.staging)
        code, receipt, errors = self.apply()
        self.assertEqual(code, 0, errors)
        self.assertTrue(receipt["complete"])
        self.assertEqual(set(receipt["handoff"]), {"blobs", "bytes", "deleted_now", "archive_digest"})
        self.assertEqual(tree(self.staging), staged)
        self.assertFalse(self.marker().exists())
        self.assert_archived(before)

    def test_without_the_flags_no_staging_is_made(self):
        self.assertEqual(self.apply()[0], 0)
        self.assertEqual(sorted(path.name for path in self.archive_dir.iterdir()), ["batches"])

    def test_short_pause_without_a_pre_copy_copies_every_blob(self):
        before = self.blobs_before()
        code, drained, errors = self.short()
        self.assertEqual(code, 0, errors)
        self.assertEqual((drained["staged"], drained["deleted_now"]), (0, self.total))
        self.assertEqual(self.finish()[0], 0)
        self.assert_archived(before)

    def test_a_staged_copy_that_is_not_the_planned_blob_is_not_used(self):
        name = f"dispatch/jobs/{job_id(1)}/request.json"
        data = self.container.blobs[name]["data"]

        def other_version():
            # Written again at the same length: another ETag, so another version.
            self.container.put(name, data[:-1] + b"?", time.time() - 10 * DAY + 5)

        def index(value):
            path = self.staging / "index" / f"{job_id(1)}.json"
            etags = json.loads(path.read_text())
            etags[name] = value
            path.write_text(json.dumps(etags))

        def link():
            real = Path(self.tmp.name) / "elsewhere"
            real.write_bytes(data)
            self.staged_file(name).unlink()
            self.staged_file(name).symlink_to(real)

        def linked_digest():
            digest = self.staging / "sha256" / (name + ".sha256")
            real = Path(self.tmp.name) / "digest"
            digest.rename(real)
            digest.symlink_to(real)

        cases = {
            "a linked digest": linked_digest,
            "changed ETag": other_version,
            "index names another ETag": lambda: index("0x0"),
            "wrong size": lambda: self.staged_file(name).write_bytes(data + b"!"),
            "corrupt content": lambda: self.staged_file(name).write_bytes(data[:-1] + b"!"),
            "missing copy": lambda: self.staged_file(name).unlink(),
            "missing digest": lambda: (self.staging / "sha256" / (name + ".sha256")).unlink(),
            "digest that is not text": lambda: (self.staging / "sha256" / (name + ".sha256")).write_bytes(b"\xff\xfe"),
            "a link": link,
        }
        for said, spoil in cases.items():
            with self.subTest(said):
                self.doCleanups()
                self.tearDown()
                self.setUp()
                self.pre_copy()
                spoil()
                before = self.blobs_before()
                code, drained, errors = self.short()
                self.assertEqual(code, 0, errors)
                self.assertEqual((drained["staged"], drained["deleted_now"]), (self.total - 1, self.total))
                self.assertEqual(self.finish()[0], 0)
                self.assert_archived(before)

    @contextlib.contextmanager
    def staged_reads(self):
        """The staged copies that are read while this is open."""
        real, read = archive.verified_copy, []

        def verified(path, digest, blob):
            if path.is_relative_to(self.staging):
                read.append(blob["name"])
            return real(path, digest, blob)

        with mock.patch.object(archive, "verified_copy", verified):
            yield read

    def test_the_pause_neither_reads_the_copies_again_nor_moves_them_one_by_one(self):
        before = self.blobs_before()
        with self.staged_reads() as read:
            self.assertEqual(self.pre_copy()[0], 0)
        self.assertEqual(len(read), self.total)
        job = f"dispatch/jobs/{job_id(1)}"
        inode = (self.staging / "blobs" / job).stat().st_ino
        with self.staged_reads() as read:
            code, drained, errors = self.short()
        self.assertEqual(code, 0, errors)
        self.assertEqual((read, drained["staged"]), ([], self.total))
        self.assertEqual((self.batch / "handoff" / job).stat().st_ino, inode)
        self.assertFalse((self.staging / "blobs" / job).exists())
        self.assertEqual(self.finish()[0], 0)
        self.assert_archived(before)

    def test_a_copy_written_since_it_was_read_back_is_not_used(self):
        name = f"dispatch/jobs/{job_id(1)}/request.json"
        before = self.blobs_before()
        self.pre_copy()
        path = self.staged_file(name)
        times, data = path.stat(), path.read_bytes()
        path.write_bytes(data[:-1] + b"!")
        os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))
        with self.staged_reads() as read:
            code, drained, errors = self.short()
        self.assertEqual(code, 0, errors)
        self.assertEqual((read, drained["staged"]), ([name], self.total - 1))
        self.assertEqual(self.finish()[0], 0)
        self.assert_archived(before)

    def test_an_older_tools_index_has_its_copies_read_again(self):
        before = self.blobs_before()
        self.pre_copy()
        for path in (self.staging / "index").iterdir():
            path.write_text(json.dumps({name: entry["etag"] for name, entry in json.loads(path.read_text()).items()}))
        with self.staged_reads() as read:
            code, drained, errors = self.short()
        self.assertEqual(code, 0, errors)
        self.assertEqual((len(read), drained["staged"]), (self.total, self.total))
        self.assertEqual(self.finish()[0], 0)
        self.assert_archived(before)

    def test_a_job_directory_with_anything_else_in_it_is_not_moved_whole(self):
        outside = Path(self.tmp.name) / "outside"
        for said, add in {
            "a file": lambda directory: (directory / "other").write_bytes(b"other"),
            "a link": lambda directory: (directory / "other").symlink_to(outside),
        }.items():
            with self.subTest(said):
                self.doCleanups()
                self.tearDown()
                self.setUp()
                before = self.blobs_before()
                self.pre_copy()
                add(self.staging / "blobs/dispatch/jobs" / job_id(1))
                code, drained, errors = self.short()
                self.assertEqual(code, 0, errors)
                self.assertEqual(drained["staged"], self.total)
                self.assertEqual(self.finish()[0], 0)
                self.assert_archived(before)

    def test_an_empty_directory_where_a_missing_copy_goes_is_not_moved(self):
        before = self.blobs_before()
        self.pre_copy()
        name = next(name for name in sorted(before) if name.startswith(f"dispatch/jobs/{job_id(1)}/"))
        copy, digest = archive.staged_paths(self.staging, name)
        copy.unlink()
        digest.unlink()
        copy.mkdir()
        code, drained, errors = self.short()
        self.assertEqual(code, 0, errors)
        self.assertEqual((drained["staged"], drained["deleted_now"]), (self.total - 1, self.total))
        self.assertEqual(self.finish()[0], 0)
        self.assert_archived(before)

    def test_a_job_whose_second_directory_cannot_be_moved_is_copied_again(self):
        before = self.blobs_before()
        self.pre_copy()
        job = f"dispatch/jobs/{job_id(1)}"
        count = sum(1 for name in before if name.startswith(job + "/"))
        real = os.rename

        def rename(source, target):
            if Path(source) == self.staging / "blobs" / job:
                raise OSError("injected")
            return real(source, target)

        with mock.patch.object(archive.os, "rename", rename):
            code, drained, errors = self.short()
        self.assertEqual(code, 0, errors)
        self.assertEqual((drained["staged"], drained["deleted_now"]), (self.total - count, self.total))
        self.assertEqual(self.finish()[0], 0)
        self.assert_archived(before)

    def test_a_half_moved_job_is_made_durable_when_nothing_was_adopted(self):
        before = self.blobs_before()
        self.pre_copy()
        real, order = os.rename, []

        def rename(source, target):
            if Path(source).is_relative_to(self.staging / "blobs"):
                raise OSError("injected")
            return real(source, target)

        def sync(path, sync_tree=archive.sync_tree):
            order.append("sync")
            return sync_tree(path)

        def write(path, data, write_atomic=archive.write_atomic):
            if "handoff" in Path(path).parts:
                order.append("copy")
            return write_atomic(path, data)

        with mock.patch.object(archive.os, "rename", rename), \
                mock.patch.object(archive, "sync_tree", sync), \
                mock.patch.object(archive, "write_atomic", write):
            code, drained, errors = self.short()
        self.assertEqual(code, 0, errors)
        self.assertEqual((drained["staged"], drained["deleted_now"]), (0, self.total))
        self.assertLess(order.index("sync"), order.index("copy"))
        self.assertEqual(self.finish()[0], 0)
        self.assert_archived(before)

    def test_a_job_directory_that_cannot_be_read_through_is_not_moved_whole(self):
        before = self.blobs_before()
        self.pre_copy()
        job = Path("dispatch/jobs") / job_id(1)
        hidden = self.staging / "blobs" / job / "hidden"
        hidden.mkdir()
        (hidden / "other").write_bytes(b"other")
        real = os.scandir

        def scandir(path="."):
            if Path(path) == hidden:
                raise PermissionError("injected")
            return real(path)

        with mock.patch.object(archive.os, "scandir", scandir):
            code, drained, errors = self.short()
        self.assertEqual(code, 0, errors)
        self.assertEqual(drained["staged"], self.total)
        self.assertEqual(self.finish()[0], 0)
        self.assert_archived(before)

    def test_an_unreadable_index_leaves_the_job_to_be_copied(self):
        before = self.blobs_before()
        self.pre_copy()
        (self.staging / "index" / f"{job_id(1)}.json").write_text("{")
        code, drained, errors = self.short()
        self.assertEqual(code, 0, errors)
        self.assertEqual(drained["staged"], self.total - 5)
        self.assertEqual(self.finish()[0], 0)
        self.assert_archived(before)

    def test_a_second_pre_copy_does_not_read_unchanged_copies_again(self):
        self.pre_copy()
        with self.staged_reads() as read:
            code, summary, errors = self.pre_copy()
        self.assertEqual(code, 0, errors)
        self.assertEqual((summary["copied"], summary["reused"], read), (0, self.total, []))
        # held-archive.sh reads this before it skips a batch.
        outstanding = summary["outstanding_pages"]
        self.assertEqual((outstanding["unchanged"], outstanding["error"]), (True, None))

    def test_a_pre_copy_keeps_good_copies_and_removes_stale_ones_inside_the_staging_only(self):
        self.pre_copy()
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        (outside / "kept").write_text("kept")
        stale = f"dispatch/jobs/{job_id(1)}/request.json"
        self.staged_file(stale).write_bytes(b"spoiled")
        old = self.staging / "blobs/dispatch/jobs" / ("f" * 64)
        old.mkdir()
        (old / "page").write_bytes(b"old")
        (old / "page.partial").write_bytes(b"ol")
        (self.staging / "blobs/spool/link").symlink_to(outside)
        (self.staging / "index" / ("f" * 64 + ".json")).write_text("{}")
        code, summary, errors = self.pre_copy()
        self.assertEqual(code, 0, errors)
        self.assertEqual((summary["copied"], summary["reused"]), (1, self.total - 1))
        # The spoiled copy and its digest, the two old files, the link and the old index.
        self.assertEqual(summary["stale_removed"], 6)
        self.assertFalse(old.exists())
        self.assertFalse((self.staging / "blobs/spool/link").is_symlink())
        self.assertEqual((outside / "kept").read_text(), "kept")
        self.assertEqual(self.short()[1]["staged"], self.total)

    def test_a_staging_that_is_a_link_is_refused_and_not_used(self):
        before = self.blobs_before()
        self.pre_copy()
        elsewhere = Path(self.tmp.name) / "elsewhere"
        self.staging.rename(elsewhere)
        self.staging.symlink_to(elsewhere)
        held = tree(elsewhere)
        code, _, errors = self.pre_copy()
        self.assertEqual(code, 1)
        self.assertIn("not a directory of its own", errors[-1]["error"])
        code, drained, errors = self.short()
        self.assertEqual(code, 0, errors)
        self.assertEqual(drained["staged"], 0)
        self.assertEqual(tree(elsewhere), held)
        self.assertEqual(self.finish()[0], 0)
        self.assert_archived(before)

    def test_a_staged_copy_behind_a_linked_directory_is_not_used(self):
        for part in ("blobs", "sha256"):
            with self.subTest(part):
                self.doCleanups()
                self.tearDown()
                self.setUp()
                before = self.blobs_before()
                self.pre_copy()
                directory = self.staging / part / "dispatch/jobs" / job_id(1)
                elsewhere = Path(self.tmp.name) / "elsewhere"
                directory.rename(elsewhere)
                directory.symlink_to(elsewhere)
                held = tree(elsewhere)
                code, drained, errors = self.short()
                self.assertEqual(code, 0, errors)
                self.assertLess(drained["staged"], self.total)
                self.assertEqual(drained["deleted_now"], self.total)
                self.assertEqual(tree(elsewhere), held)
                self.assertEqual(self.finish()[0], 0)
                self.assert_archived(before)

    def test_a_finish_refuses_an_archived_blob_or_sha256_behind_a_link(self):
        self.pre_copy()
        code, _, errors = self.short()
        self.assertEqual(code, 0, errors)
        for part in ("handoff", "handoff-sha256"):
            file = next(path for path in sorted((self.batch / part).rglob("*")) if path.is_file())
            for held in (file, file.parent):
                with self.subTest(part=part, directory=held != file):
                    elsewhere = Path(self.tmp.name) / "elsewhere"
                    held.rename(elsewhere)
                    held.symlink_to(elsewhere)
                    code, _, errors = self.finish()
                    self.assertNotEqual(code, 0)
                    self.assertRegex(str(errors), "is a link|does not hold every blob")
                    held.unlink()
                    elsewhere.rename(held)
        self.assertEqual(self.finish()[0], 0)

    def test_a_staging_lock_that_cannot_be_taken_leaves_every_blob_to_be_copied(self):
        before = self.blobs_before()
        self.pre_copy()
        lock = self.archive_dir / archive.STAGING_LOCK
        lock.unlink()
        lock.mkdir()
        code, drained, errors = self.short()
        self.assertEqual(code, 0, errors)
        self.assertEqual((drained["staged"], drained["deleted_now"]), (0, self.total))
        lock.rmdir()
        self.assertEqual(self.finish()[0], 0)
        self.assert_archived(before)

    def test_a_staging_in_use_is_not_used(self):
        before = self.blobs_before()
        self.pre_copy()
        with archive.staging_lock(self.archive_dir) as mine:
            self.assertTrue(mine)
            self.assertEqual(self.pre_copy()[0], 1)
            code, drained, errors = self.short()
            self.assertEqual(code, 0, errors)
            self.assertEqual(drained["staged"], 0)
            self.assertEqual(self.finish()[0], 1)
            self.assertFalse(self.receipt().exists())
        self.assertEqual(self.finish()[0], 0)
        self.assert_archived(before)

    def test_a_journal_a_tick_changes_does_not_stop_the_pre_copy(self):
        real, moved = archive.list_job_blobs, []

        def listing(container):
            listed = real(container)
            if len(moved) % 2 == 0:
                record = journal(6, page_key(6), "submitted")
                self.container.put(f"dispatch/jobs/{job_id(6)}/record.json", json.dumps(record).encode(),
                                   time.time() - len(moved))
            moved.append(1)
            return listed

        with mock.patch.object(archive, "list_job_blobs", listing):
            code, summary, errors = self.pre_copy()
        self.assertEqual(code, 0, errors)
        self.assertEqual((len(moved), summary["copied"]), (1, self.total))

    def test_a_pre_copy_that_cannot_read_fails_and_deletes_nothing(self):
        before = self.blobs_before()
        with mock.patch.object(archive, "PRE_COPY_FAILURES", 1), \
                mock.patch.object(archive, "plan_batch", wraps=archive.plan_batch) as plan:
            real = archive.fetch_blobs

            def fetch(container, items, workers=1):
                if plan.call_count and any(not name.endswith("record.json") for name, _ in items):
                    raise RuntimeError("injected")
                return real(container, items, workers)

            with mock.patch.object(archive, "fetch_blobs", fetch):
                self.assertEqual(self.pre_copy()[0], 1)
        self.assertEqual(self.blobs_before(), before)
        self.assertEqual(self.short()[1]["staged"], 0)

    def test_a_store_with_one_blob_to_a_request_is_read_several_at_a_time(self):
        class Store:
            both = threading.Barrier(2, timeout=10)

            def get(self, name):
                self.both.wait()  # passes only with two reads under way
                return name.encode(), "etag"

        self.assertEqual(archive.fetch_blobs(Store(), [("a", 1), ("b", 1)], 2),
                         {"a": (b"a", "etag"), "b": (b"b", "etag")})

    def test_no_room_stops_the_pre_copy(self):
        usage = mock.Mock(free=1 << 20)
        with mock.patch.object(archive.shutil, "disk_usage", lambda path: usage):
            code, _, errors = self.pre_copy()
        self.assertEqual(code, 1)
        self.assertIn("free space", errors[-1]["error"])
        self.assertEqual([path for path in self.staging.rglob("*") if path.is_file()], [])

    def test_a_stop_at_any_point_is_resumed(self):
        def named(name):
            return lambda path, *_: path.name == name

        def write(times):
            seen = []
            return lambda path, *_: "blobs" in path.parts and (seen.append(1) or len(seen) > times)

        stops = {
            "pre-copy, part way": ("pre", "write_atomic", write(5)),
            "pre-copy, before its index": ("pre", "write_json", lambda path, *_: path.parent.name == "index"),
            "state archived, before anything is moved in": ("short", "adopt_staged", lambda *_: True),
            "copies moved in, not made durable": ("short", "sync_tree", lambda *_: True),
            "before the first delete": ("short", "delete_blobs", lambda *_: True),
            "blobs deleted, no marker": ("short", "write_json", named("dispatch-drained.json")),
            "marker written, final check stopped": ("finish", "archived_entries", lambda *_: True),
            "final check done, no receipt": ("finish", "write_json", named("dispatch.json")),
        }
        for said, (step, function, when) in stops.items():
            for flag in (["--short-pause"], []):
                with self.subTest(said, flag=flag):
                    self.doCleanups()
                    self.tearDown()
                    self.setUp()
                    before = self.blobs_before()
                    steps = {"pre": self.pre_copy, "short": self.short, "finish": self.finish}
                    for name in ("pre", "short", "finish"):
                        if name == step:
                            with self.failing(function, when):
                                self.assertEqual(steps[name]()[0], 1)
                            break
                        self.assertEqual(steps[name]()[0], 0)
                    self.assertFalse(self.receipt().exists())
                    if step == "pre":
                        self.assertEqual(self.blobs_before(), before)
                        self.assertEqual(self.pre_copy()[0], 0)
                    with mock.patch.object(archive, "sync_tree", wraps=archive.sync_tree) as sync:
                        code, _, errors = self.apply(*flag)
                    self.assertEqual(code, 0, errors)
                    if step == "short":
                        sync.assert_called()  # a stopped run's renames may not be on disk yet
                    if not self.receipt().exists():
                        self.assertEqual(flag, ["--short-pause"])
                        self.assertEqual(self.finish()[0], 0)
                    self.assert_archived(before)

    def test_a_delete_that_fails_half_way_is_resumed(self):
        for flag in (["--short-pause"], []):
            with self.subTest(flag=flag):
                self.doCleanups()
                self.tearDown()
                self.setUp()
                before = self.blobs_before()
                self.pre_copy()
                self.container.fail_deletes_after = 7
                self.assertEqual(self.short()[0], 1)
                self.assertFalse(self.marker().exists())
                self.container.fail_deletes_after = None
                code, result, errors = self.apply(*flag)
                self.assertEqual(code, 0, errors)
                if flag:
                    self.assertTrue(result["drained"])
                    self.assertEqual(self.finish()[0], 0)
                self.assert_archived(before)

    def test_nothing_is_deleted_when_the_moves_cannot_be_made_durable(self):
        before = self.blobs_before()
        self.pre_copy()
        with self.failing("sync_tree"):
            self.assertEqual(self.short()[0], 1)
        self.assertEqual(self.blobs_before(), before)

    def test_directories_are_synced_one_by_one_without_syncfs(self):
        before = self.blobs_before()
        self.pre_copy()
        with mock.patch.object(archive.ctypes, "CDLL", lambda *args, **kwargs: object()), \
                mock.patch.object(archive, "fsync_dir", wraps=archive.fsync_dir) as sync:
            self.assertEqual(self.short()[0], 0)
        synced = {Path(call.args[0]) for call in sync.call_args_list}
        self.assertLessEqual({path.parent for path in (self.batch / "handoff").rglob("*")}, synced)
        self.assertIn(self.batch / "handoff-sha256", synced)
        self.assertEqual(self.finish()[0], 0)
        self.assert_archived(before)

    def test_a_drained_batch_is_only_finished_even_after_ticks(self):
        for step in (self.finish, self.apply, self.short):
            with self.subTest(step=step.__name__):
                self.doCleanups()
                self.tearDown()
                self.setUp()
                before = self.blobs_before()
                self.pre_copy()
                self.short()
                # The controller ticked: one more claim and journal.
                state = self.state_now()
                state["claims"][page_key(8)] = claim(8)
                (self.state_dir / "state.json").write_text(json.dumps(state))
                self.container.put(f"dispatch/jobs/{job_id(8)}/record.json",
                                   json.dumps(journal(8, page_key(8), "submitted")).encode(), time.time())
                # Until it is finished, no other batch is staged.
                self.assertIn("unfinished", self.pre_copy()[1]["message"])
                code, receipt, errors = step()
                self.assertEqual(code, 0, errors)
                self.assertEqual((receipt["complete"], receipt["after"]["journals"]), (True, 4))
                self.assertEqual(self.state_now(), state)
                self.assert_archived(before)

    def test_the_final_check_refuses_what_a_dispatch_refuses(self):
        name = f"dispatch/jobs/{job_id(1)}/request.json"

        def appended(path):
            path.write_bytes(path.read_bytes() + b" ")

        def same_size(path):
            data = path.read_bytes()
            path.write_bytes(data[:-1] + b"!")

        cases = {
            "still in the container": lambda: self.container.put(name, b"{}", time.time()),
            "no longer matches the sha256": lambda: same_size(self.batch / "handoff" / name),
            "does not hold every blob": lambda: (self.batch / "handoff" / name).unlink(),
            "does not hold every blob ": lambda: appended(self.batch / "handoff" / name),
            "manifest changed": lambda: appended(self.batch / "manifest.json"),
            "state entries changed": lambda: appended(self.batch / "controller/state-entries.json"),
        }
        for said, spoil in cases.items():
            with self.subTest(said):
                self.doCleanups()
                self.tearDown()
                self.setUp()
                self.pre_copy()
                self.assertEqual(self.short()[0], 0)
                spoil()
                for step in (self.finish, self.apply):
                    code, _, errors = step()
                    self.assertEqual(code, 1)
                    self.assertIn(said.strip(), errors[-1]["error"])
                    self.assertFalse(self.receipt().exists())

    def test_a_blob_left_by_the_deletes_stops_the_batch_before_the_marker(self):
        self.pre_copy()
        real = archive.delete_blobs
        with mock.patch.object(archive, "delete_blobs", lambda container, doomed: real(container, doomed[1:])):
            code, _, errors = self.short()
        self.assertEqual(code, 1)
        self.assertIn("still in the container", errors[-1]["error"])
        self.assertFalse(self.marker().exists())
        self.assertEqual(self.short()[0], 0)
        self.assertEqual(self.finish()[0], 0)

    def test_nothing_waits_for_a_final_check(self):
        for make in (lambda: None, self.archive_dir.mkdir, self.apply):
            make()
            code, summary, _ = self.finish()
            self.assertEqual((code, summary["batch"]), (0, None))
        self.assertEqual(len(archive.batch_dirs(self.archive_dir)), 1)

    def test_options_that_do_not_go_together(self):
        for extra in (["--pre-copy", "--finish"], ["--pre-copy", "--apply"], ["--finish", "--apply"], ["--short-pause"]):
            with self.subTest(extra), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                archive.main(self.argv(*extra))
        bare = ["dispatch", "--config", str(self.config_path), "--state-dir", str(self.state_dir)]
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            archive.main([*bare, "--pre-copy"])


class RereadCollisionTests(unittest.TestCase):
    """#2122: a journal another plan's re-read list reads past is no collision, and an
    archived held page records whether it was read with the cut."""

    def test_a_settled_whole_reading_of_a_listed_page_is_no_collision(self):
        page = page_key(1)
        whole = journal(1, page, "published")
        whole["plan"] = "old-plan"
        live = journal(2, page, "submitted")
        live["plan"] = "old-plan"
        cut = journal(3, page, "published")
        cut["plan"] = "cut-plan-2"
        cut["job"]["engine"]["column_cut"] = True

        class P:
            name = "cut-plan"
            state = {"claims": {page: claim(1)}, "selected": {}}
            config = {"plan": "cut-plan", "source": "queue", "reread_pages": frozenset({page})}
        self.assertEqual(archive.collisions(scheduler, [P], [whole]), [])
        self.assertEqual([c["journals_of"] for c in archive.collisions(scheduler, [P], [whole, live])],
                         [["old-plan"]])
        self.assertEqual([c["journals_of"] for c in archive.collisions(scheduler, [P], [whole, cut])],
                         [["cut-plan-2"]])
        P.config = {"plan": "cut-plan", "source": "queue"}
        self.assertEqual([c["journals_of"] for c in archive.collisions(scheduler, [P], [whole])],
                         [["old-plan"]])

    def test_a_failed_whole_reading_is_judged_by_its_reviewed_retry(self):
        # A failed whole-page journal whose reviewed retry (#1328) is published is settled with
        # it; while the retry is in flight, or with no retry, it stays a collision.
        page = page_key(1)
        parent = journal(1, page, "failed")
        parent["plan"] = "old-plan"
        parent["job"]["attempt"] = 0

        def retry(stage):
            child = journal(2, page, stage)
            child["plan"] = "old-plan"
            child["job"].update({"v": 2, "retry_of": parent["job"]["id"], "attempt": 1})
            child["retry"] = {"previous_job": parent["job"]["id"], "previous_attempt": 0,
                              "app_version_num": 1}
            return child

        class P:
            name = "cut-plan"
            state = {"claims": {page: claim(1)}, "selected": {}}
            config = {"plan": "cut-plan", "source": "queue", "reread_pages": frozenset({page})}
        self.assertEqual(archive.collisions(scheduler, [P], [parent, retry("published")]), [])
        for records in ([parent], [parent, retry("submitted")]):
            with self.subTest(records=len(records)):
                self.assertEqual([c["journals_of"] for c in archive.collisions(scheduler, [P], records)],
                                 [["old-plan"]])

    def test_a_failed_whole_reading_is_judged_by_its_deadline_retry(self):
        # A dead-lettered whole-page journal whose deadline retry (#1417) is published is
        # settled with it, by the old plan's deadline_retries binding; a retry not journaled
        # yet or in flight stays a collision.
        page = page_key(1)
        parent = journal(1, page, "failed")
        parent["plan"] = "old-plan"
        parent["job"]["message"]["queued_at"] = "2026-12-01T00:00:00Z"
        parent["job"]["engine"]["timeout_secs"] = 600

        def retry(stage):
            child = journal(2, page, stage)
            child["plan"] = "old-plan"
            child["job"]["message"]["queued_at"] = "2026-12-02T00:00:00Z"
            child["job"]["engine"]["timeout_secs"] = 1200
            return child

        class P:
            name = "cut-plan"
            state = {"claims": {page: claim(1)}, "selected": {}}
            config = {"plan": "cut-plan", "source": "queue", "reread_pages": frozenset({page})}

        class Old:
            name = "old-plan"
            state = {"claims": {}, "selected": {}, "deadline_retries": {parent["job"]["id"]: {
                "page": page, "message": "d" * 64, "queued_at": "2026-12-02T00:00:00Z", "timeout_secs": 1200}}}
            config = {"plan": "old-plan", "source": "queue"}
        self.assertEqual(archive.collisions(scheduler, [P, Old], [parent, retry("published")]), [])
        for records in ([parent], [parent, retry("submitted")]):
            with self.subTest(records=len(records)):
                self.assertEqual([c["journals_of"] for c in archive.collisions(scheduler, [P, Old], records)],
                                 [["old-plan"]])
        # The binding read from the states given (a planned run's), not the plan's own.
        self.assertEqual([c["journals_of"] for c in archive.collisions(
            scheduler, [P, Old], [parent, retry("published")], {"old-plan": {"claims": {}}})],
            [["old-plan"]])

    def test_an_archived_held_entry_says_whether_the_page_was_read_with_the_cut(self):
        state = {"claims": {page_key(1): claim(1), page_key(2): claim(2)}}
        chosen = [{"plan": "p", "page": page_key(1), "published_at": 1, "jobs": [job_id(1)],
                   "held": True, "column_cut": True},
                  {"plan": "p", "page": page_key(2), "published_at": 1, "jobs": [job_id(2)],
                   "held": True}]
        entries = archive.state_entries({"plan": "p"}, state, chosen, 5)
        self.assertEqual({page: entry["column_cut"] for page, entry in entries["archived_held"].items()},
                         {page_key(1): True, page_key(2): False})


class PennStateTests(DispatchFixture):
    """--include-penn-state (#1592): records of Penn State pages, whose checked results stay in the
    hand-off, and restore-penn-state putting the rest back beside them."""

    PLAN = "psu-test"
    JOBS = {job_id(n) for n in (40, 41)}
    ENGINE = {"image": IMAGE, "version": "test", "profile": "eng", "models": "sha256:0123456789ab", "psm": 3,
              "dpi": 300, "timeout_secs": 600}

    def setUp(self):
        super().setUp()
        self.old = time.time() - 40 * DAY
        # Page 41's key is one this plan has claimed: the page it means there is another scan.
        for number, page in ((40, page_key(40)), (41, page_key(6))):
            self.penn_state(number, page)
        # Not read yet.
        waiting = self.record(42, page_key(42))
        del waiting["held"]
        self.put_record(waiting)
        self.originals = self.container.snapshot()[0]

    def record(self, number, page):
        record = journal(number, page, "reserved", plan=self.PLAN)
        record["job"]["message"]["batch"] = "psu_pst_test"
        record["job"].update(v=1, engine=dict(self.ENGINE))
        record["held"] = f"Penn State page {page.replace('/', '_')} of psu_pst_test is not ingested yet (#1592)"
        return record

    def put_record(self, record):
        self.container.put(f"dispatch/jobs/{record['job']['id']}/record.json", json.dumps(record).encode(), self.old)

    def result(self, number, **changes):
        text, layout = f"read {number}".encode(), f"<alto>{number}</alto>".encode()
        said = {"v": 1, "engine": self.ENGINE, "elapsed_ms": 1234, "completed_at": "2026-10-20T00:00:00.123456789Z",
                "job_id": job_id(number), "scan_sha256": hashlib.sha256(b"synthetic page").hexdigest(),
                "text_sha256": hashlib.sha256(text).hexdigest(), "alto_sha256": hashlib.sha256(layout).hexdigest()}
        return {"text.txt": text, "layout.xml": layout, "result.json": json.dumps({**said, **changes}).encode()}

    def penn_state(self, number, page, **changes):
        job = job_id(number)
        for name, data in self.result(number, **changes).items():
            self.container.put(f"dispatch/jobs/{job}/accepted/{name}", data, self.old)
        self.container.put(f"dispatch/jobs/{job}/page", b"synthetic page", self.old)
        self.container.put(f"spool/{job}/usnm_{job}__file_result.json", b"{}", self.old)
        self.put_record(self.record(number, page))

    def restore_argv(self, *extra):
        return ["restore-penn-state", "--config", str(self.config_path), "--state-dir", str(self.state_dir),
                "--archive-dir", str(self.archive_dir), "--batch", "0001", *extra]

    def of_jobs(self, names):
        return {name for name in names if (match := archive.JOB_BLOB.fullmatch(name)) and match[1] in self.JOBS}

    def results_as_they_were(self):
        """The accepted/ files, checked to be the very objects the import left."""
        here = self.container.snapshot()[0]
        kept = {name for name in self.of_jobs(self.originals) if "/accepted/" in name}
        self.assertEqual(len(kept), 6)
        self.assertEqual({name: here.get(name) for name in kept}, {name: self.originals[name] for name in kept})
        return kept

    def manifest(self):
        return json.loads((self.archive_dir / "batches/0001/manifest.json").read_text())

    def test_they_stay_without_the_flag(self):
        for extra in ((), ("--include-held",)):
            code, summary, _ = run(self.argv(*extra))
            self.assertEqual(code, 0)
            self.assertEqual(summary["pages"]["skipped"]["held_for_another_plan" if extra else "held_from_publication"], 2)
            self.assertNotIn("eligible_penn_state", summary["pages"])
        code, receipt, _ = self.apply("--include-held")
        self.assertEqual(code, 0, receipt)
        self.assertEqual(self.of_jobs(self.container.snapshot()[0]), self.of_jobs(self.originals))
        self.assertFalse({"include_penn_state", "kept_blobs"} & set(self.manifest()))

    def test_a_dry_run_with_the_flag_reads_only(self):
        before = self.snapshot()
        code, summary, _ = run(self.argv("--include-penn-state"))
        self.assertEqual((code, before), (0, self.snapshot()))
        self.assertEqual((summary["pages"]["eligible_penn_state"], summary["batch"]["penn_state_pages"],
                          summary["batch"]["kept_blobs"]), (2, 2, 6))
        self.assertTrue(summary["outstanding_pages"]["unchanged"])
        code, summary, _ = run(self.argv("--include-penn-state", "--min-age-hours", str(50 * 24)))
        self.assertEqual(summary["pages"]["skipped"]["penn_state_too_recently"], 2)

    def test_archive_then_restore_gives_back_what_was_there(self):
        code, receipt, _ = self.apply("--include-penn-state")
        self.assertEqual(code, 0, receipt)
        kept = self.results_as_they_were()
        self.assertEqual(self.of_jobs(self.container.snapshot()[0]), kept)
        moved = self.of_jobs(self.originals) - kept
        batch = self.archive_dir / "batches/0001"
        for name in moved:
            self.assertEqual((batch / "handoff" / name).read_bytes(), self.originals[name][1])
        self.assertEqual({blob["name"] for blob in self.manifest()["kept_blobs"]}, kept)
        self.assertFalse(kept & {blob["name"] for blob in self.manifest()["blobs"]})
        # The claim of the page that shares a key is this plan's own, and stays.
        state = self.state_now()
        self.assertIn(page_key(6), state["claims"])
        self.assertFalse(state.get("archived_held"))
        # A later run finds nothing of them, and no journal is left to count.
        code, summary, _ = run(self.argv("--include-penn-state"))
        self.assertEqual((code, summary["pages"]["eligible_penn_state"]), (0, 0))

        before, files = self.snapshot(), tree(self.state_dir)
        code, summary, _ = run(self.restore_argv())
        self.assertEqual((code, summary["pages"], summary["blobs"]), (0, 2, len(moved)))
        self.assertEqual(before, self.snapshot())
        code, _, errors = run(self.restore_argv("--apply"))
        self.assertEqual(code, 1)
        self.assertIn("--confirm-controller-paused", errors[-1]["error"])
        go = ("--apply", "--confirm-controller-paused")
        code, result, _ = run(self.restore_argv(*go, "--page", page_key(40)))
        self.assertEqual((code, result["restored"]), (0, 1), result)
        self.assertTrue(self.container.uploads[-1].endswith(f"{job_id(40)}/record.json"))
        for written in (len(moved) // 2, 0):  # the other page, then nothing
            code, result, _ = run(self.restore_argv(*go))
            self.assertEqual((code, result["restored"], result["blobs_written"]), (0, 2, written), result)
        here = self.container.snapshot()[0]
        self.assertEqual({name: here[name][1] for name in self.of_jobs(here)},
                         {name: self.originals[name][1] for name in self.of_jobs(self.originals)})
        self.results_as_they_were()
        self.assertEqual(files, tree(self.state_dir))
        # restore-held has nothing to do with them.
        code, _, errors = run(["restore-held", *self.restore_argv(*go)[1:]])
        self.assertEqual(code, 1)

    def test_a_stop_at_any_delete_keeps_the_results_and_resumes(self):
        self.container.fail_deletes_after = 0
        # The batch says what it holds: a resume needs no flag.
        extra = ("--include-penn-state",)
        while self.apply(*extra)[0] != 0:
            self.results_as_they_were()
            here, manifest = self.container.snapshot()[0], self.manifest()
            for blob in manifest["blobs"]:
                if blob["name"] not in here:
                    self.assertEqual((self.archive_dir / "batches/0001/handoff" / blob["name"]).read_bytes(),
                                     self.originals[blob["name"]][1])
            extra = ()
            self.container.fail_deletes_after += 1
            self.assertLess(self.container.fail_deletes_after, 200)
        self.assertEqual(extra, ())
        self.assertEqual(self.of_jobs(self.container.snapshot()[0]), self.results_as_they_were())

    def test_a_stopped_restore_resumes(self):
        self.assertEqual(self.apply("--include-penn-state")[0], 0)
        go = self.restore_argv("--apply", "--confirm-controller-paused")
        with mock.patch.object(archive, "put_back", side_effect=self.half_put_back):
            self.assertEqual(run(go)[0], 1)
        here = self.container.snapshot()[0]
        self.assertFalse([name for name in self.of_jobs(here) if name.endswith("/record.json")])
        self.assertGreater(len(self.of_jobs(here)), 6)
        code, result, errors = run(go)
        self.assertEqual(code, 0, errors)
        self.assertEqual(self.of_jobs(self.container.snapshot()[0]), self.of_jobs(self.originals))

    @staticmethod
    def half_put_back(container, batch, blobs, live):
        for items in blobs.values():
            for blob in items:
                if blob["name"].endswith("/page"):
                    container.upload(blob["name"], (batch / "handoff" / blob["name"]).read_bytes(), blob["md5"])
        raise RuntimeError("injected")

    def test_a_short_pause_keeps_the_results_too(self):
        self.units = {"timer": "active", "service": "active"}
        code, _, errors = run(self.argv("--pre-copy", "--include-penn-state"))
        self.assertEqual(code, 0, errors)
        self.units = {"timer": "inactive", "service": "inactive"}
        code, _, errors = self.apply("--short-pause", "--include-penn-state")
        self.assertEqual(code, 0, errors)
        self.results_as_they_were()
        self.units = {"timer": "active", "service": "active"}
        code, receipt, errors = run(self.argv("--finish"))
        self.assertEqual(code, 0, errors)
        self.assertTrue((self.archive_dir / "batches/0001/receipts/dispatch.json").is_file())
        self.assertEqual(self.of_jobs(self.container.snapshot()[0]), self.results_as_they_were())

    def test_a_record_without_a_whole_result_is_skipped(self):
        del self.container.blobs[f"dispatch/jobs/{job_id(40)}/accepted/result.json"]
        self.penn_state(41, page_key(6), text_sha256="0" * 64)
        for number, changes in ((43, {"job_id": job_id(40)}), (44, {"scan_sha256": "0" * 64}), (45, {"alto_sha256": 1})):
            self.penn_state(number, page_key(number), **changes)
        self.penn_state(46, page_key(46))
        self.container.put(f"dispatch/jobs/{job_id(46)}/accepted/result.json", b"not json", self.old)
        before = self.container.snapshot()[0]
        code, summary, _ = run(self.argv("--include-penn-state"))
        self.assertEqual(code, 0)
        self.assertEqual(summary["pages"]["skipped"]["penn_state_without_accepted_result"], 1)
        self.assertEqual(summary["pages"]["skipped"]["penn_state_result_not_as_checked"], 5)
        self.assertEqual(summary["batch"]["penn_state_pages"], 0)
        self.assertEqual(self.apply("--include-penn-state")[0], 0)
        jobs = {job_id(n) for n in (40, 41, 43, 44, 45, 46)}
        here = self.container.snapshot()[0]
        for name in before:
            if (match := archive.JOB_BLOB.fullmatch(name)) and match[1] in jobs:
                self.assertEqual(here[name], before[name])

    def test_a_result_is_checked_as_import_checked_it(self):
        job = {**self.record(40, page_key(40))["job"]}
        text, layout, result = self.result(40).values()
        said = json.loads(result)

        def matches(job=job, text=text, layout=layout, **changes):
            now = {**said, "text_sha256": hashlib.sha256(text).hexdigest(),
                   "alto_sha256": hashlib.sha256(layout).hexdigest(), **changes}
            return archive.result_matches(json.dumps({key: value for key, value in now.items() if value is not None})
                                          .encode(), job, text, layout)

        self.assertTrue(matches())
        for right in ({"completed_at": "2026-10-20T02:00:00+02:00"}, {"elapsed_ms": 0},
                      {"engine": {**self.ENGINE, "kind": "tesseract", "column_cut": False}}):  # its defaults
            self.assertTrue(matches(**right), right)
        for key in said:
            self.assertFalse(matches(**{key: None}), f"without {key}")
        for wrong in ({"v": 2}, {"v": True}, {"v": "1"}, {"job_id": job_id(41)}, {"scan_sha256": "0" * 64},
                      {"text_sha256": "0" * 64}, {"alto_sha256": "0" * 64}, {"more": 1},
                      {"engine": {**self.ENGINE, "image": "another"}}, {"engine": {**self.ENGINE, "psm": 4}},
                      {"engine": {**self.ENGINE, "column_cut": True}}, {"engine": "tesseract"},
                      {"elapsed_ms": -1}, {"elapsed_ms": 1.5}, {"elapsed_ms": True}, {"elapsed_ms": 1 << 64},
                      {"completed_at": "yesterday"}, {"completed_at": 5}, {"completed_at": "2026-10-20T00:00:00"},
                      {"completed_at": "2026-02-30T00:00:00Z"}):
            self.assertFalse(matches(**wrong), wrong)
        self.assertFalse(matches(text=b"\xff"))
        self.assertTrue(matches(text=b"a" * (512 << 10)))
        self.assertFalse(matches(text=b"a" * ((512 << 10) + 1)))
        with mock.patch.object(archive, "MAX_RESULT_LAYOUT", len(layout) - 1):
            self.assertFalse(matches())
        lines = {**job, "lines": {"lines": [{}, {}]}}
        self.assertTrue(matches(lines, text=b"one\n\n"))
        for wrong in (b"one\n", b"one\ntwo", b"one\r\ntwo\n"):
            self.assertFalse(matches(lines, text=wrong), wrong)
        for data in (b"[]", b"null", b"{", b"\xff"):
            self.assertFalse(archive.result_matches(data, job, text, layout))

    def test_a_refused_result_takes_no_pages_place_and_is_not_counted(self):
        # The oldest pages of all are the wrong ones.
        old, self.old = self.old, self.old - 40 * DAY
        for number in (43, 44, 45):
            self.penn_state(number, page_key(number), engine={**self.ENGINE, "version": "another"})
        self.old = old
        for ahead in (0, 100):
            with mock.patch.object(archive, "PENN_STATE_AHEAD", ahead):
                code, summary, _ = run(self.argv("--include-penn-state", "--pages", "2"))
            self.assertEqual((code, summary["batch"]["pages"], summary["batch"]["penn_state_pages"],
                              summary["batch"]["kept_blobs"]), (0, 2, 2, 6))
            self.assertEqual(summary["pages"]["eligible_penn_state"], 2)
            self.assertEqual(summary["pages"]["skipped"]["penn_state_result_not_as_checked"], 3)
        self.assertEqual(self.apply("--include-penn-state")[0], 0)
        self.results_as_they_were()
        # What is left is only what was refused: a run with --skip-if-idle ends here.
        code, summary, _ = run(self.argv("--include-penn-state", "--pages", "1"))
        self.assertEqual((code, summary["pages"]["eligible"], summary["pages"]["eligible_penn_state"]), (0, 0, 0))
        self.assertEqual(summary["pages"]["skipped"]["penn_state_result_not_as_checked"], 3)

    def test_a_short_pause_looks_at_the_results_before_and_after_it_deletes(self):
        name = f"dispatch/jobs/{job_id(40)}/accepted/text.txt"
        controller_step, handoff_step = archive.controller_step, archive.handoff_step

        def before(*args):
            """The file goes after the plan was made and before anything is deleted."""
            del self.container.blobs[name]
            return controller_step(*args)

        def after(*args):
            moved = handoff_step(*args)
            self.container.put(name, b"another reading", self.old)
            return moved

        planned = self.of_jobs(self.originals)
        with mock.patch.object(archive, "controller_step", before):
            code, _, errors = self.apply("--short-pause", "--include-penn-state")
        self.assertEqual(code, 1)
        self.assertIn("only reading", errors[-1]["error"])
        self.assertEqual(self.of_jobs(self.container.snapshot()[0]), planned - {name})
        drained = self.archive_dir / "batches/0001" / archive.DRAINED
        self.assertFalse(drained.exists())
        # A batch of its own: the first one can't go on without the file.
        shutil.rmtree(self.archive_dir)
        (self.state_dir / "state.json").write_text(json.dumps(self.state, sort_keys=True) + "\n")
        self.container.put(name, self.originals[name][1], self.old)
        with mock.patch.object(archive, "handoff_step", after):
            code, _, errors = self.apply("--short-pause", "--include-penn-state")
        self.assertEqual(code, 1)
        self.assertIn("only reading", errors[-1]["error"])
        self.assertFalse(drained.exists())

    def test_only_what_import_wrote_of_a_penn_state_page_counts(self):
        good = self.record(40, page_key(40))
        self.assertTrue(archive.penn_state_result(good))
        for change in ({"held": "host 42 is held for an engine image"}, {"held": good["held"] + " and more"},
                       {"held": good["held"].replace("psu_pst_test", "psu_other")},
                       {"held": good["held"].replace("seq-40", "seq-41")}, {"held": None}, {"stage": "published"},
                       {"stage": "failed"}):
            self.assertFalse(archive.penn_state_result({**good, **change}), change)
        good["job"]["message"]["batch"] = "test_batch"
        self.assertFalse(archive.penn_state_result(good))

    def test_a_result_that_changed_or_went_stops_the_batch(self):
        name = f"dispatch/jobs/{job_id(40)}/accepted/text.txt"
        self.container.fail_deletes_after = 0
        self.assertEqual(self.apply("--include-penn-state")[0], 1)
        self.container.fail_deletes_after = None
        self.container.put(name, b"another reading", self.old)
        before = self.of_jobs(self.container.snapshot()[0])
        code, _, errors = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("only reading", errors[-1]["error"])
        self.assertEqual(self.of_jobs(self.container.snapshot()[0]), before)
        del self.container.blobs[name]
        code, _, errors = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("only reading", errors[-1]["error"])
        self.assertEqual(self.of_jobs(self.container.snapshot()[0]), before - {name})

    def test_a_restore_beside_another_result_is_refused(self):
        self.assertEqual(self.apply("--include-penn-state")[0], 0)
        name = f"dispatch/jobs/{job_id(40)}/accepted/text.txt"
        go = self.restore_argv("--apply", "--confirm-controller-paused")
        right = self.result(40)["text.txt"]
        for data in (b"longer than what was read", right[:-1] + b"9"):
            self.container.put(name, data, self.old)
            before = self.container.snapshot()[0]
            code, _, errors = run(go)
            self.assertEqual(code, 1)
            self.assertIn("not as the batch left them", errors[-1]["error"])
            self.assertEqual(self.container.snapshot()[0], before)
        self.container.put(name, right, time.time())  # the same bytes, as after a move to another disk
        code, _, errors = run(go)
        self.assertEqual(code, 0, errors)


class FailedTests(DispatchFixture):
    """--include-failed (#2725): pages whose job failed for good and was dead-lettered."""

    # Page: what keeps it from the batch, or None. Page 15 is a retry chain that ended failed.
    PAGES = {8: None, 15: None, 9: "failed_not_dead_lettered", 10: "failed_too_recently",
             11: "failed_retried_or_superseded", 12: "failed_retried_or_superseded",
             13: "failed_retried_or_superseded", 14: "failed_retried_or_superseded",
             21: "failed_for_another_plan"}

    def setUp(self):
        super().setUp()
        now = time.time()
        for number in self.PAGES:
            page, modified = page_key(number), now - (2 if number == 10 else 9) * DAY
            chain = [journal(number, page, "failed", plan="older-plan" if number == 21 else "batch-test")]
            if number == 15:
                chain.append(journal(150, page, "failed", parent=15))
            for record in chain:
                job = record["job"]["id"]
                self.container.put(f"dispatch/jobs/{job}/record.json", json.dumps(record).encode(), modified)
                self.container.put(f"dispatch/jobs/{job}/page", b"synthetic page " + job.encode(), modified)
            last = chain[-1]["job"]["id"]
            if number != 21:
                self.state["claims"][page] = claim(number)
                self.state["selected"][page] = int(now - 12 * DAY)
            if number not in (9, 21):
                self.state["dead_lettered"][last] = int(modified)
        self.state["claims"][page_key(11)]["supersedes"] = {"job": job_id(11)}
        self.state["deadline_retries"] = {job_id(12): int(now)}
        self.container.put(f"dispatch/jobs/{job_id(13)}/superseding/letter.json", b"{}", now)
        self.container.put(f"dispatch/jobs/{job_id(14)}/deadline-retry/request.json", b"{}", now)
        (self.state_dir / "state.json").write_text(json.dumps(self.state, sort_keys=True) + "\n")

    def test_failed_pages_stay_unless_asked_for(self):
        code, summary, _ = run(self.argv())
        self.assertEqual(code, 0)
        self.assertEqual(summary["pages"]["skipped"]["current_journal_failed"], len(self.PAGES))
        self.assertEqual((summary["pages"]["eligible_failed"], summary["batch"]["failed_pages"]), (0, 0))

    def test_dry_run_takes_only_jobs_that_failed_for_good(self):
        before = self.snapshot()
        code, summary, _ = run(self.argv("--include-failed"))
        self.assertEqual(code, 0)
        self.assertEqual(before, self.snapshot())
        self.assertEqual((summary["pages"]["eligible_failed"], summary["batch"]["failed_pages"]), (2, 2))
        self.assertEqual({why: n for why, n in summary["pages"]["skipped"].items() if why.startswith("failed_")},
                         dict(collections.Counter(why for why in self.PAGES.values() if why)))
        self.assertTrue(summary["outstanding_pages"]["unchanged"])
        # Its own minimum age, not --min-age-hours.
        code, summary, _ = run(self.argv("--include-failed", "--failed-min-age-hours", "24"))
        self.assertEqual(summary["pages"]["eligible_failed"], 3)
        code, summary, _ = run(self.argv("--include-failed", "--min-age-hours", "2400"))
        self.assertEqual(summary["pages"]["eligible_failed"], 2)
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            archive.main(self.argv("--include-failed", "--failed-min-age-hours", "-1"))

    def test_a_failed_page_another_plan_claimed_stays(self):
        other = self.state_dir.parent / "other-plan-state"
        other.mkdir()
        (other / "state.json").write_text(json.dumps({"claims": {page_key(8): claim(8)}, "selected": {}}))
        code, summary, _ = run(self.argv("--include-failed", "--check-state-dir", str(other)))
        self.assertEqual(code, 0)
        self.assertEqual((summary["pages"]["skipped"]["claimed_by_another_plan"],
                          summary["batch"]["failed_pages"]), (1, 1))

    def test_apply_moves_the_records_and_the_state_out(self):
        jobs = {job_id(8), job_id(15), job_id(150)}
        originals = {name: data for name, (_, data) in self.container.snapshot()[0].items()
                     if archive.JOB_BLOB.fullmatch(name) and archive.JOB_BLOB.fullmatch(name)[1] in jobs}
        code, receipt, _ = self.apply("--include-failed")
        self.assertEqual(code, 0, receipt)
        self.assertFalse(self.jobs_in_container() & jobs)
        self.assertLessEqual({job_id(n) for n, why in self.PAGES.items() if why}, self.jobs_in_container())
        batch = self.archive_dir / "batches/0001"
        self.assertTrue(originals)
        for name, data in originals.items():
            self.assertEqual((batch / "handoff" / name).read_bytes(), data)
        state = self.state_now()
        gone = {page_key(8), page_key(15)}
        self.assertFalse(gone & (set(state["claims"]) | set(state["selected"])))
        self.assertFalse(jobs & set(state["dead_lettered"]))
        self.assertIn(job_id(10), state["dead_lettered"])
        # Never published, so the count only drops by the published pages archived.
        self.assertEqual(state["published"], 1)
        self.assertNotIn("archived_held", state)
        manifest = json.loads((batch / "manifest.json").read_text())
        self.assertEqual({page["page"] for page in manifest["pages"] if page.get("failed")}, gone)
        self.assertEqual((manifest["include_failed"], manifest["failed_min_age_hours"], manifest["state"]["failed"]),
                         (True, 168, 2))
        # The controller accepts what is left, and a second run finds nothing more.
        code, summary, _ = self.apply("--include-failed")
        self.assertEqual(code, 0)
        self.assertIsNone(summary["batch"])

    def test_a_stopped_batch_is_finished_by_the_next_run(self):
        with self.damaged_write():
            code, _, _ = self.apply("--include-failed")
        self.assertEqual(code, 1)
        code, receipt, _ = self.apply("--include-failed")
        self.assertEqual(code, 0, receipt)
        self.assertFalse(self.jobs_in_container() & {job_id(8), job_id(15), job_id(150)})
        self.assertEqual(self.state_now()["published"], 1)

    def put_retry(self, number, intent=False, modified=None):
        self.container.put(f"dispatch/retries/{job_id(number)}{'.intent' if intent else ''}.json", b"{}",
                           modified or time.time())

    def test_a_page_the_retry_step_has_begun_with_stays(self):
        def failed():
            code, summary, _ = run(self.argv("--include-failed"))
            self.assertEqual(code, 0)
            return summary["pages"]["eligible_failed"]

        # The finished retry 15 -> 150 is the chain itself.
        self.put_retry(15, intent=True)
        self.assertEqual(failed(), 1)
        self.put_retry(15)
        self.assertEqual(failed(), 2)
        self.put_retry(8, intent=True)  # its child is reserved at most
        self.assertEqual(failed(), 1)
        self.put_retry(150)  # its child's journal is missing
        self.assertEqual(failed(), 0)
        self.assertEqual(run(self.argv())[0], 0)

    def test_a_retry_of_an_earlier_run_under_the_same_job_id_does_not_count(self):
        exported = archive.reserved_at(journal(8, page_key(8), "failed")["stamp"])
        for modified, eligible in ((exported - 60, 2), (exported, 1), (exported + 60, 1)):
            self.put_retry(8, modified=modified)
            code, summary, _ = run(self.argv("--include-failed"))
            self.assertEqual((code, summary["pages"]["eligible_failed"]), (0, eligible))
        retries = (frozenset(), {job_id(8): exported - 60})
        self.assertTrue(archive.retry_under_way([job_id(8)], "no time", retries))
        self.assertTrue(archive.retry_under_way([job_id(8)], None, retries))

    def test_a_request_beside_an_earlier_job_of_the_chain_keeps_the_page(self):
        self.container.put(f"dispatch/jobs/{job_id(15)}/superseding/letter.json", b"{}", time.time())
        code, summary, _ = run(self.argv("--include-failed"))
        self.assertEqual((code, summary["pages"]["eligible_failed"]), (0, 1))

    def test_a_retry_begun_again_beside_an_earlier_runs_index_keeps_the_page(self):
        exported = archive.reserved_at(journal(8, page_key(8), "failed")["stamp"])
        self.put_retry(8, modified=exported - 60)
        for modified, eligible in ((exported - 90, 2), (exported + 60, 1)):
            self.put_retry(8, intent=True, modified=modified)
            code, summary, _ = run(self.argv("--include-failed"))
            self.assertEqual((code, summary["pages"]["eligible_failed"]), (0, eligible))

    def test_a_request_made_while_the_listing_waits_is_seen(self):
        # The listing of dispatch/retries/ waits for a running step, which may write one.
        store = getattr(self.container, "box", self.container)
        listing, name = store.list, f"dispatch/jobs/{job_id(8)}/deadline-retry/request.json"

        def waits(prefix):
            if prefix == archive.RETRIES_ROOT:
                self.container.put(name, b"{}", time.time())
            return listing(prefix)

        with mock.patch.object(store, "list", waits):
            code, summary, _ = run(self.argv("--include-failed"))
            self.assertEqual((code, summary["pages"]["eligible_failed"]), (0, 1))
        del self.container.blobs[name]
        with self.damaged_write():
            self.assertEqual(self.apply("--include-failed")[0], 1)
        with mock.patch.object(store, "list", waits):
            code, _, errors = self.apply("--include-failed")
        self.assertEqual(code, 1)
        self.assertIn("were retried or superseded since it was planned", errors[-1]["error"])

    def test_failed_pages_are_not_taken_from_the_azure_container(self):
        self.assertFalse(archive.RestContainer.excludes_retries)
        before = self.snapshot()
        store = getattr(self.container, "box", self.container)
        with mock.patch.object(store, "excludes_retries", False):
            code, _, errors = self.apply("--include-failed")
        self.assertEqual(code, 1)
        self.assertIn("only from the hand-off root on the BOINC host", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())

    def test_no_claim_is_taken_out_once_the_lock_is_lost(self):
        store = getattr(self.container, "box", self.container)
        state = (self.state_dir / "state.json").read_bytes()
        before = self.snapshot()
        for _ in range(2):  # a new batch, then the same one resumed
            with mock.patch.object(store, "confirm_lock", side_effect=RuntimeError("the lock was lost")):
                code, _, errors = self.apply("--include-failed")
            self.assertEqual(code, 1)
            self.assertIn("the lock was lost", errors[-1]["error"])
            self.assertEqual((self.state_dir / "state.json").read_bytes(), state)
        self.assertEqual(before[0], self.snapshot()[0])
        self.assertEqual(self.apply("--include-failed")[0], 0)

    def test_failed_pages_of_a_plan_with_a_live_refill_worker_stay(self):
        path = self.state_dir / "state.json"
        handover = self.state_dir.parent / "handover.json"
        path.write_text(json.dumps({**json.loads(path.read_text()), "refill_worker_file": str(handover)}))
        code, _, errors = run(self.argv("--include-failed"))
        self.assertEqual(code, 1)
        self.assertIn("refill worker is live", errors[-1]["error"])
        self.assertEqual(run(self.argv())[0], 0)

    def test_a_stopped_batch_is_not_resumed_over_a_retry_begun_since(self):
        with self.damaged_write():
            self.assertEqual(self.apply("--include-failed")[0], 1)
        self.put_retry(8, intent=True)
        before = self.snapshot()
        code, _, errors = self.apply("--include-failed")
        self.assertEqual(code, 1)
        self.assertIn("were retried or superseded since it was planned", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())

    def test_a_stopped_batch_is_not_resumed_over_an_operators_request(self):
        with self.damaged_write():
            self.assertEqual(self.apply("--include-failed")[0], 1)
        path, now = self.state_dir / "state.json", time.time()
        saved = path.read_text()
        state = json.loads(saved)

        def refused():
            before = self.snapshot()
            code, _, errors = self.apply("--include-failed")
            self.assertEqual(code, 1)
            self.assertIn("were retried or superseded since it was planned", errors[-1]["error"])
            self.assertEqual(before, self.snapshot())

        for change in ({"deadline_retries": {job_id(8): int(now)}},
                       {"claims": {**state["claims"], page_key(8): {**claim(8), "supersedes": {"job": job_id(8)}}}}):
            path.write_text(json.dumps({**state, **change}))
            refused()
        path.write_text(saved)
        for root in ("superseding", "deadline-retry"):
            name = f"dispatch/jobs/{job_id(15)}/{root}/request.json"
            self.container.put(name, b"{}", now)
            refused()
            del self.container.blobs[name]
        self.assertEqual(self.apply("--include-failed")[0], 0)

    def test_a_stopped_batch_is_not_resumed_with_a_short_pause(self):
        with self.damaged_write():
            self.assertEqual(self.apply("--include-failed")[0], 1)
        before = self.snapshot()
        code, _, errors = self.apply("--short-pause")
        self.assertEqual(code, 1)
        self.assertIn("--short-pause can't resume it", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())

    def test_a_stopped_batch_is_not_resumed_beside_an_older_controller(self):
        with self.damaged_write():
            self.assertEqual(self.apply("--include-failed")[0], 1)
        before, load_scheduler = self.snapshot(), archive.load_scheduler

        def older(*args, **kwargs):
            module = load_scheduler(*args, **kwargs)
            del module.archived_run_of
            return module

        with mock.patch.object(archive, "load_scheduler", older):
            code, _, errors = self.apply()  # the batch's own manifest says what it holds
        self.assertEqual(code, 1)
        self.assertIn("predates --include-failed", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())

    def test_it_is_refused_with_a_pause_that_ends_before_the_bridge_step(self):
        for extra in (("--apply", "--short-pause"), ("--pre-copy",)):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()) as errors:
                archive.main(self.argv("--include-failed", "--archive-dir", str(self.archive_dir), *extra))
            self.assertIn("--include-failed does not go with", errors.getvalue())

    def test_an_older_controller_is_refused(self):
        before, load_scheduler = self.snapshot(), archive.load_scheduler

        def older(*args, **kwargs):
            module = load_scheduler(*args, **kwargs)
            del module.archived_run_of
            return module

        with mock.patch.object(archive, "load_scheduler", older):
            code, _, errors = self.apply("--include-failed")
            self.assertEqual(code, 1)
            self.assertIn("predates --include-failed", errors[-1]["error"])
            self.assertEqual(before[0], self.snapshot()[0])
            self.assertEqual(self.state_now(), self.state)
            self.assertEqual(run(self.argv())[0], 0)  # without the flag it works as before


class HeldTests(DispatchFixture):
    """--include-held (#835): pages kept from publication by a held trust scope, archived with
    their kept result, and restore-held putting them back exactly."""

    def setUp(self):
        super().setUp()
        now = time.time()
        for number, kept in ((8, True), (9, True), (10, False)):
            record = journal(number, page_key(number), "reserved")
            record["held"] = HELD
            job = record["job"]["id"]
            modified = now - (2 * DAY if number != 9 else 3 * DAY)
            self.container.put(f"dispatch/jobs/{job}/record.json", json.dumps(record).encode(), modified)
            self.container.put(f"dispatch/jobs/{job}/page", b"synthetic page " + job.encode(), modified)
            self.container.put(f"spool/{job}/usnm_{job}__file_text.txt", b"Fraktur " + job.encode(), modified)
            if kept:
                self.container.put(f"dispatch/quarantine/{job}/result.json", b'{"kept": true}', modified)
            self.state["claims"][page_key(number)] = claim(number)
            self.state["selected"][page_key(number)] = int(now - 3 * DAY)
        (self.state_dir / "state.json").write_text(json.dumps(self.state, sort_keys=True) + "\n")

    def restore_argv(self, *extra):
        return ["restore-held", "--config", str(self.config_path), "--state-dir", str(self.state_dir),
                "--archive-dir", str(self.archive_dir), "--batch", "0001", *extra]

    def test_held_pages_stay_unless_asked_for(self):
        code, summary, _ = run(self.argv())
        self.assertEqual(code, 0)
        self.assertEqual(summary["pages"]["skipped"]["held_from_publication"], 3)
        self.assertEqual((summary["pages"]["eligible_held"], summary["batch"]["held_pages"]), (0, 0))

    def test_dry_run_with_held_picks_only_held_pages_with_their_kept_result(self):
        before = self.snapshot()
        code, summary, _ = run(self.argv("--include-held"))
        self.assertEqual(code, 0)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(summary["pages"]["eligible_held"], 2)
        self.assertEqual(summary["pages"]["skipped"]["held_without_kept_result"], 1)
        self.assertEqual(summary["batch"]["held_pages"], 2)
        self.assertEqual(summary["after_batch"]["state_archived_held"], 2)
        self.assertTrue(summary["outstanding_pages"]["unchanged"])
        # Too recent for a longer minimum age.
        code, summary, _ = run(self.argv("--include-held", "--min-age-hours", "60"))
        self.assertEqual((summary["pages"]["eligible_held"], summary["pages"]["skipped"]["held_too_recently"]), (1, 1))

    def hold(self, number, reason):
        name = f"dispatch/jobs/{job_id(number)}/record.json"
        record = {**json.loads(self.container.blobs[name]["data"]), "held": reason}
        self.container.put(name, json.dumps(record).encode(), time.time() - {8: 2, 9: 3}[number] * DAY)

    def test_a_page_that_waits_for_a_gold_report_stays_longer_up_to_a_limit(self):
        # Page 8 was held 2 days ago, page 9 3 days ago.
        waits = f"host 42 has no gold report for {'sha256:' + 'a' * 64} with CER <= 0.05 in scope eng/eng"
        self.hold(8, waits)
        self.hold(9, waits)

        def picked(*extra):
            code, summary, _ = run(self.argv("--include-held", *extra))
            self.assertEqual(code, 0)
            return summary["pages"]["eligible_held"], summary["pages"]["skipped"].get("held_for_a_gold_report", 0)

        self.assertEqual(picked(), (2, 0))
        self.assertEqual(picked("--gold-wait-hours", "96"), (0, 2))
        self.assertEqual(picked("--gold-wait-hours", "60"), (1, 1))
        self.assertEqual(picked("--gold-wait-hours", "96", "--gold-wait-pages", "0"), (2, 0))
        # From this many journals on, room for new ones comes first.
        journals = sum(name.endswith("/record.json") for name in self.container.blobs)
        self.assertEqual(picked("--gold-wait-hours", "96", "--gold-wait-journals-under", str(journals)), (2, 0))
        self.assertEqual(picked("--gold-wait-hours", "96", "--gold-wait-journals-under", str(journals + 1)), (0, 2))
        # A page younger than --min-age-hours stays anyway, and counts towards the limit.
        for limit, expected in (("1", (1, 0)), ("2", (0, 1))):
            self.assertEqual(picked("--gold-wait-hours", "96", "--min-age-hours", "60",
                                    "--gold-wait-pages", limit), expected, limit)
        # Every other reason is for an operator: archived as before.
        for reason in (HELD, "host 42 is held for an engine image", waits + " and more"):
            self.hold(8, reason)
            self.assertEqual(picked("--gold-wait-hours", "96"), (1, 1), reason)
        # Over the limit, the oldest is archived and the newest stays.
        self.hold(8, waits)
        code, receipt, _ = self.apply("--include-held", "--gold-wait-hours", "96", "--gold-wait-pages", "1")
        self.assertEqual(code, 0, receipt)
        self.assertIn(job_id(8), self.jobs_in_container())
        self.assertNotIn(job_id(9), self.jobs_in_container())
        manifest = json.loads((self.archive_dir / "batches/0001/manifest.json").read_text())
        self.assertEqual((manifest["gold_wait_hours"], manifest["gold_wait_pages"]), (96, 1))

    def test_the_gold_wait_needs_include_held_and_no_negative_numbers(self):
        for extra in (("--gold-wait-hours", "1"), ("--include-held", "--gold-wait-hours", "-1"),
                      ("--include-held", "--gold-wait-pages", "-1"),
                      ("--include-held", "--gold-wait-journals-under", "-1")):
            with self.subTest(extra=extra), self.assertRaises(SystemExit), \
                    contextlib.redirect_stderr(io.StringIO()):
                run(self.argv(*extra))

    def test_a_held_page_another_plan_claimed_stays(self):
        # #1713: a live plan had claimed page 8 too. Archived, its journals gone, the live plan
        # would export it under the same job id, whose workunit row still exists.
        other = self.state_dir.parent / "other-plan-state"
        other.mkdir()
        (other / "state.json").write_text(json.dumps({"claims": {page_key(8): claim(8)}, "selected": {}}))
        code, summary, _ = run(self.argv("--include-held", "--check-state-dir", str(other)))
        self.assertEqual(code, 0)
        self.assertEqual(summary["pages"]["skipped"]["claimed_by_another_plan"], 1)
        self.assertEqual((summary["pages"]["eligible_held"], summary["batch"]["held_pages"]), (1, 1))
        # A page only selected there stays too.
        (other / "state.json").write_text(json.dumps({"claims": {}, "selected": {page_key(9): 1}}))
        code, summary, _ = run(self.argv("--include-held", "--check-state-dir", str(other)))
        self.assertEqual(summary["pages"]["skipped"]["claimed_by_another_plan"], 1)
        # Its own state directory can't be the other plan's.
        code, _, errors = run(self.argv("--include-held", "--check-state-dir", str(self.state_dir)))
        self.assertNotEqual(code, 0)
        self.assertIn("own state directory", errors[-1]["error"])

    def test_apply_archives_held_pages_and_restore_puts_them_back_exactly(self):
        originals = self.container.snapshot()[0]
        held_jobs = {job_id(8), job_id(9)}
        held_blobs = {name: data for name, (_, data) in originals.items()
                      if archive.JOB_BLOB.fullmatch(name) and archive.JOB_BLOB.fullmatch(name)[1] in held_jobs}
        code, receipt, _ = self.apply("--include-held")
        self.assertEqual(code, 0, receipt)
        self.assertFalse(self.jobs_in_container() & held_jobs)
        self.assertIn(job_id(10), self.jobs_in_container())
        batch = self.archive_dir / "batches/0001"
        for name, data in held_blobs.items():
            self.assertEqual((batch / "handoff" / name).read_bytes(), data)
        state = self.state_now()
        self.assertFalse({page_key(8), page_key(9)} & (set(state["claims"]) | set(state["selected"])))
        # Held pages aren't published: the count only drops by the published pages archived.
        self.assertEqual(state["published"], 1)
        self.assertEqual(sorted(state["archived_held"]), [page_key(8), page_key(9)])
        for n in (8, 9):
            entry = state["archived_held"][page_key(n)]
            self.assertEqual((entry["job"], entry["message"]), (job_id(n), claim(n)["message"]))
            # #2122: read whole, so a re-read plan may pass over this archive.
            self.assertIs(entry["column_cut"], False)
        self.assertEqual(receipt["after"]["state_archived_held"], 2)
        # The controller accepts what is left, and the tick's own check agrees.
        left = [json.loads(blob["data"]) for name, blob in self.container.blobs.items() if name.endswith("/record.json")]
        loaded = {**scheduler.load_config(self.config_path), "pages": archive.claimed_pages(state)}
        self.assertNotIn(page_key(8), scheduler.owned_records(loaded, left))
        # A second run finds nothing more; the held pages aren't archived twice.
        code, summary, _ = self.apply("--include-held")
        self.assertIsNone(summary["batch"])

        # restore-held: a dry run reads only.
        before = self.snapshot()
        code, summary, _ = run(self.restore_argv())
        self.assertEqual((code, summary["pages"], summary["blobs"]), (0, 2, len(held_blobs)))
        self.assertEqual(before, self.snapshot())
        code, _, errors = run(self.restore_argv("--apply"))
        self.assertEqual(code, 1)
        self.assertIn("--confirm-controller-paused", errors[-1]["error"])
        # Page 9 alone first, then the rest; the journal goes back last.
        code, result, _ = run(self.restore_argv("--apply", "--confirm-controller-paused",
                                                "--page", page_key(9), "--page", page_key(9)))
        self.assertEqual((code, result["restored"]), (0, 1), result)
        self.assertTrue(self.container.uploads[-1].endswith(f"{job_id(9)}/record.json"))
        code, result, _ = run(self.restore_argv("--apply", "--confirm-controller-paused"))
        self.assertEqual((code, result["restored"], len(result["already_restored"])), (0, 1, 1), result)
        for name, data in held_blobs.items():
            self.assertEqual(self.container.blobs[name]["data"], data)
        state = self.state_now()
        for n in (8, 9):
            self.assertEqual(state["claims"][page_key(n)], claim(n))
            self.assertEqual(state["selected"][page_key(n)], self.state["selected"][page_key(n)])
        self.assertEqual(state["archived_held"], {})
        left = [json.loads(blob["data"]) for name, blob in self.container.blobs.items() if name.endswith("/record.json")]
        loaded = {**scheduler.load_config(self.config_path), "pages": archive.claimed_pages(state)}
        owned = scheduler.owned_records(loaded, left)
        self.assertTrue(scheduler.kept_by_policy(owned[page_key(8)]))
        # Nothing left to restore; a page claimed again in the meantime would stop it.
        code, result, _ = run(self.restore_argv("--apply", "--confirm-controller-paused"))
        self.assertEqual((code, result["restored"]), (0, 0))

    def test_restore_checks_bytes_without_an_md5_and_keeps_within_the_caps(self):
        self.container.md5 = False
        self.assertEqual(self.apply("--include-held")[0], 0)
        # A same-size blob with other bytes where an archived one goes stops the restore.
        name = f"spool/{job_id(9)}/usnm_{job_id(9)}__file_text.txt"
        archived = (self.archive_dir / "batches/0001/handoff" / name).read_bytes()
        self.container.put(name, bytes(len(archived)), time.time())
        before = self.state_now()
        code, _, errors = run(self.restore_argv("--apply", "--confirm-controller-paused", "--page", page_key(9)))
        self.assertEqual(code, 1)
        self.assertIn("isn't the archived copy", errors[-1]["error"])
        self.assertEqual(before, self.state_now())
        del self.container.blobs[name]
        # Past the claims cap: refused before anything is written.
        with mock.patch.object(archive, "load_scheduler", lambda: scheduler), \
                mock.patch.object(scheduler, "MAX_JOBS", len(before["claims"]) + 1):
            code, summary, _ = run(self.restore_argv())
            self.assertFalse(summary["fits"])
            uploads = list(self.container.uploads)
            code, _, errors = run(self.restore_argv("--apply", "--confirm-controller-paused"))
            self.assertEqual(code, 1)
            self.assertIn("past the controller's cap", errors[-1]["error"])
            self.assertEqual(self.container.uploads, uploads)
            # One page fits.
            code, result, _ = run(self.restore_argv("--apply", "--confirm-controller-paused", "--page", page_key(9)))
            self.assertEqual((code, result["restored"]), (0, 1), result)

    def test_restore_refuses_a_page_claimed_again_or_a_changed_copy(self):
        self.assertEqual(self.apply("--include-held")[0], 0)
        state = self.state_now()
        state["claims"][page_key(8)] = claim(8)
        (self.state_dir / "state.json").write_text(json.dumps(state, sort_keys=True) + "\n")
        code, _, errors = run(self.restore_argv("--page", page_key(8)))
        self.assertEqual(code, 1)
        del state["claims"][page_key(8)]
        (self.state_dir / "state.json").write_text(json.dumps(state, sort_keys=True) + "\n")
        copy = self.archive_dir / "batches/0001/handoff/dispatch/jobs" / job_id(9) / "record.json"
        copy.write_bytes(copy.read_bytes() + b" ")
        code, _, errors = run(self.restore_argv("--page", page_key(9)))
        self.assertEqual(code, 1)
        self.assertIn("no longer matches", errors[-1]["error"])
        before = self.snapshot()
        self.assertEqual(run(self.restore_argv("--apply", "--confirm-controller-paused"))[0], 1)
        self.assertEqual(before, self.snapshot())


# --- The same tests on the hand-off root on the BOINC host (#1367) -----------------------------


class DiskContainer:
    """A hand-off root on disk, filled and read as FakeContainer is, and reached by the tool
    through handoff_ssh.SshHandoff over a Host that runs the real handoff_archive.py and
    handoff_lock.py (as onprem-step.sh does over ssh). `fail_deletes_after` cuts a batch delete
    short the way a failed blob delete does."""

    def __init__(self, root, plan_scope=False):
        self.ssh = load("handoff_ssh")
        self.tool = load("handoff_archive")
        self.lock = load("handoff_lock")
        self.helper = load("test_handoff_ssh")
        self.root = Path(root).resolve() / "handoff-root"
        self.root.mkdir(mode=0o700)
        self.host = self.helper.Host(self.root)
        self.plan = "batch-test" if plan_scope else None
        self.plan_scope = plan_scope
        self.fail_deletes_after = None
        self.deleted = 0
        self.count_lock = threading.Lock()
        self.md5 = True
        self.holder = None
        self.host.fail = self.inject
        self.host.fail_takes_input = True
        self.box = self.ssh.SshHandoff({"env": "dev", "plan": "batch-test", "step_command": self.helper.COMMAND},
                                       plan_scope=plan_scope, runner=self.host)

    def inject(self, step, variables, stdin):
        if step != "archive-delete" or self.fail_deletes_after is None:
            return None
        with self.count_lock:
            # Hosts run one change at a time under the hand-off lock; so does the count.
            items = json.loads(stdin)["items"]
            allowed = max(0, self.fail_deletes_after - self.deleted)
            if allowed >= len(items):
                self.deleted += len(items)
                return None
            if allowed:
                self.tool.delete_objects(self.root, items[:allowed])
                self.deleted += allowed
            return subprocess.CompletedProcess([], 1, b"", b"error: hand-off storage DELETE failed: injected\n")

    def path(self, name):
        return self.root / name

    def put(self, name, data, modified):
        if name.startswith("scheduler/"):
            return
        path = self.path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        path.write_bytes(data)
        os.utime(path, (modified, modified))

    def files(self):
        found = {}
        for path in sorted(self.root.rglob("*")):
            name = str(path.relative_to(self.root))
            if path.is_file() and not name.startswith("scheduler/") and not path.name.startswith("."):
                info = path.stat()
                found[name] = {"data": path.read_bytes(), "etag": self.tool.etag(info),
                               "modified": email.utils.formatdate(info.st_mtime, usegmt=True)}
        return found

    @property
    def blobs(self):
        root = self.root

        class Blobs(dict):
            def __delitem__(self, name):  # a test removes a blob as the container's dict allows
                (root / name).unlink()
                super().__delitem__(name)

        return Blobs(self.files())

    def snapshot(self):
        return {name: (blob["etag"], blob["data"]) for name, blob in self.files().items()}, self.lease_blob_state

    @property
    def acquired(self):
        return sum(1 for call in self.host.calls if call[0] == "lock-acquire")

    @property
    def deletes(self):
        return self.deleted

    @property
    def uploads(self):
        return [call[1]["ARCHIVE_OBJECT"] for call in self.host.calls if call[0] == "archive-write"]

    @property
    def lease_blob_state(self):
        return "available" if self.box.lease_state("x") in ("available", "expired") else "leased"

    @lease_blob_state.setter
    def lease_blob_state(self, state):
        if state == "leased":
            self.holder = self.lock.acquire(self.root, "a-tick", "host-a", 1, 3600, plan=self.plan)
        else:
            self.lock.release(self.root, "a-tick", self.holder["generation"], self.plan)


class OnpremMixin:
    plan_scope = False

    def make_container(self, root):
        self.disk = DiskContainer(root, self.plan_scope)
        return self.disk

    def store(self):
        return self.disk.box

    def test_the_lock_is_the_controllers_record_and_is_let_go(self):
        self.assertEqual(self.apply()[0], 0)
        name = "scheduler/plans/batch-test/controller.lock.json" if self.plan_scope else "scheduler/controller.lock.json"
        record = json.loads((self.disk.root / name).read_text())
        self.assertEqual((record["generation"], record.get("released")), (1, True))
        self.assertTrue(record["holder"].startswith("archive-batch-test-"))
        steps = [call[0] for call in self.disk.host.calls]
        self.assertEqual(steps.count("lock-acquire"), 1)
        self.assertEqual(steps.count("lock-release"), 1)
        # Every change was fenced by that holder.
        for step, variables, _ in self.disk.host.calls:
            if step in ("archive-delete", "archive-write"):
                self.assertEqual(variables["LOCK_HOLDER"], record["holder"])
                self.assertEqual("PLAN_SCOPE" in variables, self.plan_scope)

    def test_a_tick_holding_the_lock_stops_the_run(self):
        self.disk.lease_blob_state = "leased"
        before = self.snapshot()
        code, _, errors = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("lease is leased", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())

    def test_the_etag_and_no_content_md5_come_from_the_files(self):
        code, summary, _ = run(self.argv(pages=3))
        self.assertEqual(code, 0)
        manifest_blob = summary["batch"]["blobs"]
        self.assertGreater(manifest_blob, 0)
        code, receipt, _ = self.apply(pages=3)
        self.assertEqual(code, 0, receipt)
        manifest = json.loads((self.archive_dir / "batches/0001/manifest.json").read_text())
        self.assertTrue(all(blob["md5"] is None and re.fullmatch(r"[0-9a-f]+\.[0-9a-f]+-[0-9a-f]+-[0-9a-f]+", blob["etag"])
                            for blob in manifest["blobs"]))


class OnpremDispatchTests(OnpremMixin, DispatchTests):
    """Every dispatch test of the Azure container, on the root over the step runner."""


class OnpremBulkDispatchTests(OnpremMixin, DispatchTests):
    """The dispatch step takes many jobs to a request: what a stop or a changed object leaves."""

    def record_jobs(self):
        return {name.split("/")[2] for name in self.disk.files()
                if name.startswith("dispatch/jobs/") and name.endswith("/record.json")}

    def manifest(self):
        return json.loads((self.archive_dir / "batches/0001/manifest.json").read_text())

    def test_a_stop_in_the_bulk_delete_leaves_each_job_its_record_and_resumes(self):
        self.disk.fail_deletes_after = 1
        while self.apply(pages=3)[0] != 0:
            here = self.disk.files()
            archived = self.archive_dir / "batches/0001/handoff"
            for blob in self.manifest()["blobs"]:
                # Nothing is gone that the archive does not hold, and a job that lost a blob but
                # not all of them still has its record.
                if blob["name"] in here:
                    continue
                self.assertEqual((archived / blob["name"]).stat().st_size, blob["size"])
                job = archive.JOB_BLOB.fullmatch(blob["name"])[1]
                left = [name for name in here if archive.JOB_BLOB.fullmatch(name)
                        and archive.JOB_BLOB.fullmatch(name)[1] == job]
                self.assertTrue(not left or job in self.record_jobs(), left)
            self.disk.fail_deletes_after += 1
            self.assertLess(self.disk.fail_deletes_after, 200)
        self.assertGreater(self.disk.fail_deletes_after, 3)
        self.assertFalse(set(self.manifest()["jobs"]) & self.record_jobs())

    def test_an_object_changed_before_it_is_read_deletes_nothing_of_the_group(self):
        real, touched = self.disk.box.get_many, []

        def changed(items):
            # The plan reads the records alone first; the group read is the one with other objects.
            others = sorted(name for name, _ in items if not archive.RECORD_BLOB.fullmatch(name))
            if others:
                path = self.disk.root / others[-1]
                data = path.read_bytes()
                path.unlink()
                path.write_bytes(data)
                touched.append(others[-1])
            return real(items)

        before = set(self.disk.files())
        with mock.patch.object(self.disk.box, "get_many", changed):
            code, _, errors = self.apply(pages=3)
        self.assertEqual(code, 1, errors)
        self.assertEqual(len(touched), 1)
        self.assertIn(f"{touched[0]} changed while it was copied", errors[-1]["error"])
        self.assertEqual(set(self.disk.files()), before)

    def test_a_damaged_write_deletes_nothing_of_the_group(self):
        before = set(self.disk.files())
        with self.damaged_write() as damaged:
            code, _, errors = self.apply(pages=3)
        self.assertEqual(code, 1, errors)
        self.assertEqual(len(damaged), 1)
        self.assertEqual(set(self.disk.files()), before)

    def test_the_groups_do_not_change_the_result(self):
        with mock.patch.object(archive, "GROUP_BLOBS", 1):
            code, receipt, _ = self.apply(pages=3)
        self.assertEqual(code, 0, receipt)
        self.assertFalse(set(self.manifest()["jobs"]) & self.record_jobs())


class JobGroupsTests(unittest.TestCase):
    def test_whole_jobs_within_both_bounds(self):
        jobs = [["a1", "a2"], ["b1"], ["c1", "c2", "c3", "c4"], ["d1"]]
        planned = {name: {"size": 10} for names in jobs for name in names}
        self.assertEqual(list(archive.job_groups(jobs, planned)), [jobs])
        with mock.patch.object(archive, "GROUP_BLOBS", 3):
            self.assertEqual(list(archive.job_groups(jobs, planned)), [jobs[:2], jobs[2:3], jobs[3:]])
        with mock.patch.object(archive, "GROUP_BYTES", 30):
            self.assertEqual(list(archive.job_groups(jobs, planned)), [jobs[:2], jobs[2:3], jobs[3:]])
        self.assertEqual(list(archive.job_groups([], {})), [])


class InParallelTests(unittest.TestCase):
    def test_a_stop_drops_the_queued_work(self):
        started, release = [], threading.Event()

        def work(item):
            started.append(item)
            release.wait(10)

        def stop(_futures):
            # The stop reaches the main thread; the running workers end a moment later.
            threading.Timer(0.2, release.set).start()
            raise KeyboardInterrupt

        with mock.patch.object(archive.concurrent.futures, "as_completed", stop):
            with self.assertRaises(KeyboardInterrupt):
                archive.in_parallel(work, list(range(500)), 2)
        self.assertLessEqual(len(started), 2)

    def test_a_failure_still_lets_every_item_finish(self):
        done = []

        def work(item):
            if item == 0:
                raise ValueError("first")
            done.append(item)

        with self.assertRaisesRegex(ValueError, "first"):
            archive.in_parallel(work, list(range(20)), 2)
        self.assertEqual(sorted(done), list(range(1, 20)))


class MoveTests(unittest.TestCase):
    """move() reads the archived copy back, and the source again, before the source goes."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.source, self.target = Path(folder.name) / "source", Path(folder.name) / "archive/target"
        self.source.write_bytes(b"page")
        self.entry = {"size": 4, "sha256": hashlib.sha256(b"page").hexdigest()}

    def move(self):
        archive.move(self.source, self.target, self.entry, archive.plan_mark(self.source))

    def test_the_copy_is_read_back(self):
        with mock.patch.object(archive, "sha256_file", side_effect=archive.sha256_file) as hashed:
            self.move()
        self.assertEqual([call.args[0] for call in hashed.call_args_list],
                         [self.source, self.target, self.source])
        self.assertEqual(self.target.read_bytes(), b"page")
        self.assertFalse(self.source.exists())

    def test_a_writer_that_still_has_the_source_open_cannot_change_the_archive(self):
        for linked in (False, True):  # True: what an older tool that was stopped left behind
            with self.subTest(linked=linked):
                self.source.write_bytes(b"page")
                self.target.unlink(missing_ok=True)
                if linked:
                    self.target.hardlink_to(self.source)
                with open(self.source, "ab") as writer:
                    self.move()
                    writer.write(b"late")
                self.assertFalse(self.source.exists())
                self.assertEqual(self.target.read_bytes(), b"page")

    def move_when(self, when, change):
        """move(), with the source changed just before or just after it is copied."""
        real = archive.copy_atomic

        def copy(source, target):
            if when == "before":
                change()
            real(source, target)
            if when == "after":
                change()

        with mock.patch.object(archive, "copy_atomic", copy):
            self.move()

    def rewrite(self, data):
        with open(self.source, "r+b") as f:
            f.write(data)
        os.utime(self.source, ns=(1, 1))  # another time, even on a coarse clock

    def replace(self, data):
        other = self.source.with_name("other")
        other.write_bytes(data)
        os.replace(other, self.source)

    def test_a_source_changed_while_it_is_copied_is_kept(self):
        for change in (self.rewrite, self.replace):
            for when in ("before", "after"):
                with self.subTest(change=change.__name__, when=when):
                    self.source.write_bytes(b"page")
                    self.target.unlink(missing_ok=True)
                    with self.assertRaises(archive.Refused):
                        self.move_when(when, lambda: change(b"pag3"))
                    self.assertEqual(self.source.read_bytes(), b"pag3")

    def test_a_rewrite_that_keeps_size_and_time_is_kept(self):
        for when in ("before", "after"):
            with self.subTest(when=when):
                self.source.write_bytes(b"page")
                self.target.unlink(missing_ok=True)
                times = self.source.stat()

                def rewrite():
                    self.rewrite(b"pag3")
                    os.utime(self.source, ns=(times.st_atime_ns, times.st_mtime_ns))

                with self.assertRaises(archive.Refused):
                    self.move_when(when, rewrite)
                self.assertEqual(self.source.read_bytes(), b"pag3")

    def test_a_source_rewritten_beside_its_copy_is_kept(self):
        real_copy = archive.copy_atomic

        def copied(source, target):
            real_copy(source, target)
            self.rewrite(b"pag3")

        with mock.patch.object(archive, "copy_atomic", copied), self.assertRaises(archive.Refused):
            self.move()
        self.assertEqual(self.source.read_bytes(), b"pag3")

    def test_a_source_rewritten_beside_an_earlier_copy_is_kept(self):
        self.target.parent.mkdir()
        self.target.write_bytes(b"page")
        real = archive.sha256_file

        def hashed(path):
            digest = real(path)
            if path == self.target:
                self.rewrite(b"pag3")
            return digest

        with mock.patch.object(archive, "sha256_file", hashed), self.assertRaises(archive.Refused):
            self.move()
        self.assertEqual(self.source.read_bytes(), b"pag3")

    def test_a_source_replaced_by_the_same_bytes_is_kept(self):
        for when in ("before", "after"):
            with self.subTest(when=when):
                self.source.write_bytes(b"page")
                self.target.unlink(missing_ok=True)
                with self.assertRaisesRegex(archive.Refused, "written again"):
                    self.move_when(when, lambda: self.replace(b"page"))
                self.assertEqual(self.source.read_bytes(), b"page")

    def test_a_source_that_had_gone_when_the_marks_were_taken_is_kept(self):
        self.target.parent.mkdir()
        self.target.write_bytes(b"page")
        with self.assertRaisesRegex(archive.Refused, "written again"):
            archive.move(self.source, self.target, self.entry, None)
        self.assertEqual(self.source.read_bytes(), b"page")
        self.source.unlink()
        archive.move(self.source, self.target, self.entry, None)  # moved by the earlier run

    def test_a_damaged_copy_keeps_the_source(self):
        def damaged(source, target):
            target.write_bytes(b"pag3")

        with mock.patch.object(archive, "copy_atomic", damaged), self.assertRaises(archive.Refused):
            self.move()
        self.assertEqual(self.source.read_bytes(), b"page")


class OnpremScopedDispatchTests(OnpremMixin, DispatchTests):
    """The same with the plan's own lock record, as plans that tick side by side have."""

    plan_scope = True


class OnpremShortPauseTests(OnpremMixin, ShortPauseTests):
    """The same over the step runner, several objects to a read and to a delete."""


class OnpremFailedTests(OnpremMixin, FailedTests):
    """--include-failed with the hand-off on the BOINC host."""


class OnpremPennStateTests(OnpremMixin, PennStateTests):
    """--include-penn-state and restore-penn-state over the step runner."""


class OnpremHeldTests(OnpremMixin, HeldTests):
    """--include-held and restore-held over the step runner."""


class RestoredCopyTests(unittest.TestCase):
    """An archive made from Azure has Content-MD5s; the BOINC host's store lists none (#1367)."""

    def test_the_md5_decides_only_when_both_sides_have_one_else_the_sha256_does(self):
        with tempfile.TemporaryDirectory() as tmp:
            batch = Path(tmp)
            name = f"spool/{job_id(1)}/host_id"
            (batch / "handoff-sha256" / f"spool/{job_id(1)}").mkdir(parents=True)
            (batch / "handoff-sha256" / (name + ".sha256")).write_text(hashlib.sha256(b"13\n").hexdigest() + "\n")
            md5 = base64.b64encode(hashlib.md5(b"13\n").digest()).decode()
            blob = {"name": name, "size": 3, "md5": md5}
            data = {"value": b"13\n"}
            store = mock.Mock()
            store.get.side_effect = lambda n: (data["value"], "etag-1")
            there = {"size": 3, "md5": None, "etag": "etag-1"}
            self.assertTrue(archive.restored_copy(store, batch, blob, there))
            data["value"] = b"14\n"
            self.assertFalse(archive.restored_copy(store, batch, blob, there))
            # Both have an md5: it decides, without reading the bytes.
            store.get.reset_mock()
            self.assertTrue(archive.restored_copy(store, batch, blob, {**there, "md5": md5}))
            self.assertFalse(archive.restored_copy(store, batch, blob, {**there, "md5": "other"}))
            store.get.assert_not_called()


class OpenContainerTests(unittest.TestCase):
    """Which store a plan's tools use: the flags file beside the config decides."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config_path = self.root / "boinc-priority-controller.native-feed-7.json"
        self.switch = self.root / "side-by-side"
        self.cfg = {**config(), "env": "prod", "step_command": ["ssh", "root@boinc-server.example", "--"]}

    def tearDown(self):
        self.tmp.cleanup()

    def args(self, mode="auto"):
        return argparse.Namespace(handoff=mode, side_by_side_file=str(self.switch))

    def test_no_flags_file_or_no_ssh_reads_means_azure(self):
        self.assertIsInstance(archive.open_container(self.args(), self.config_path, self.cfg), archive.RestContainer)
        self.config_path.with_suffix(".flags").write_text("@kind native\n--local-lock\n")
        self.assertIsInstance(archive.open_container(self.args(), self.config_path, self.cfg), archive.RestContainer)

    def test_ssh_reads_means_the_hand_off_root_on_the_boinc_host(self):
        self.config_path.with_suffix(".flags").write_text("@kind native\n--local-lock\n--ssh-reads\n")
        box = archive.open_container(self.args(), self.config_path, self.cfg)
        self.assertEqual(type(box).__name__, "SshHandoff")
        self.assertFalse(box.plan_scope)
        self.switch.write_text("")
        self.assertTrue(archive.open_container(self.args(), self.config_path, self.cfg).plan_scope)

    def test_the_option_overrides_the_flags(self):
        self.config_path.with_suffix(".flags").write_text("--local-lock\n--ssh-reads\n")
        self.assertIsInstance(archive.open_container(self.args("azure"), self.config_path, self.cfg),
                              archive.RestContainer)
        self.config_path.with_suffix(".flags").unlink()
        self.assertEqual(type(archive.open_container(self.args("onprem"), self.config_path, self.cfg)).__name__,
                         "SshHandoff")

    def test_a_local_handoff_root_is_refused(self):
        with self.assertRaises(archive.Refused):
            archive.open_container(self.args("onprem"), self.config_path, {**self.cfg, "handoff_root": "/handoff-state"})


class RestContainerTests(unittest.TestCase):
    def test_a_listing_and_a_read_name_the_same_etag(self):
        # A listing gives an ETag bare and a read's header quotes it; If-Match takes the quoted form.
        container = archive.RestContainer("exchange123")
        listing = (b"<EnumerationResults><Blobs><Blob><Name>dispatch/jobs/x/record.json</Name><Properties>"
                   b"<Etag>0x8DD1</Etag><Content-Length>2</Content-Length></Properties></Blob></Blobs>"
                   b"</EnumerationResults>")
        calls = []

        def request(method, name="", query=None, headers=None, absent=(404,)):
            calls.append((method, headers))
            if method == "DELETE":
                return 202, {}, b""
            return 200, {"ETag": '"0x8DD1"'}, listing if query else b"{}"

        container.request = request
        [entry] = container.list("dispatch/jobs/")
        self.assertEqual(container.get(entry["name"])[1], entry["etag"])
        self.assertTrue(container.delete(entry["name"], entry["etag"]))
        self.assertEqual(calls[-1], ("DELETE", {"If-Match": '"0x8DD1"'}))


def write_batch(batch, jobs):
    manifest = {"schema_version": 1, "kind": "usnm-boinc-archive-batch", "jobs": sorted(jobs)}
    archive.write_json(batch / "manifest.json", manifest)
    archive.write_json(batch / "receipts/dispatch.json", {
        "step": "dispatch", "batch": batch.name, "complete": True,
        "manifest_sha256": archive.sha256_file(batch / "manifest.json")})


class BridgeTests(unittest.TestCase):
    """The BOINC host's journals and spool outputs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.handoff, self.results = root / "project/handoff", root / "project/usnmocr/results"
        self.batch = root / "archive/0001"
        (self.handoff / "jobs").mkdir(parents=True)
        (self.handoff / ".lock").touch()  # as the bridge left it
        (self.results / "0").mkdir(parents=True)
        self.locks = [root / "step.lock"]
        bundle_x, bundle_y = "b" * 64, "c" * 64
        # Jobs 1 and 2 share bundle X and are both archived; job 3 is in bundle Y with job 4,
        # which stays; job 5 ran alone; job 6 isn't in the batch.
        layout = {1: bundle_x, 2: bundle_x, 3: bundle_y, 4: bundle_y, 5: None, 6: None}
        for number, bundle in layout.items():
            job = job_id(number)
            record = journal(number, page_key(number), "submitted")
            if bundle:
                record["bundle"] = bundle
            directory = self.handoff / "jobs" / job
            directory.mkdir()
            (directory / "record.json").write_text(json.dumps(record))
            (directory / "request.json").write_text("{}")
            (directory / "page").write_bytes(b"synthetic page")
        for bundle in (bundle_x, bundle_y):
            for name in ("__file_results.json", "__file_texts", "__file_layouts"):
                (self.results / "0" / f"usnm_ocrb_{bundle}{name}").write_text(name)
        for number in (5, 6):
            for name in ("__file_result.json", "__file_text.txt", "__file_layout.xml"):
                (self.results / "0" / f"usnm_{job_id(number)}{name}").write_text(name)
        (self.results / "0" / "usnm_quality_other").write_text("another app's result")
        self.bundle_x, self.bundle_y = bundle_x, bundle_y
        write_batch(self.batch, [job_id(n) for n in (1, 2, 3, 5)])

    def tearDown(self):
        self.tmp.cleanup()

    def argv(self, *extra):
        return ["bridge", "--batch-dir", str(self.batch), "--handoff-dir", str(self.handoff),
                "--results", str(self.results), "--lock-file", str(self.locks[0]), *extra]

    def snapshot(self):
        return tree(self.handoff), tree(self.results), tree(self.batch)

    def refused(self, *said, argv=None):
        code, _, errors = run(argv or self.argv(*self.APPLY))
        self.assertEqual(code, 1)
        for text in said:
            self.assertIn(text, errors[-1]["error"])
        self.assertFalse((self.batch / "receipts/bridge.json").exists())

    def test_dry_run_reads_only(self):
        before = self.snapshot()
        code, summary, _ = run(self.argv())
        self.assertEqual(code, 0)
        self.assertEqual(before, self.snapshot())
        self.assertEqual((summary["jobs"], summary["journal_files"], summary["spool_files"]), (4, 12, 6))
        self.assertEqual((summary["drained_bundles"], summary["kept_bundles"]), (1, 1))
        self.assertEqual(summary["before"]["server_jobs"], 6)

    def test_a_staying_page_that_left_a_bundle_keeps_that_bundle(self):
        # Job 6 stays and was taken out of bundle X when X failed as a whole (left_bundle), so
        # X's spool is not drained with jobs 1 and 2.
        path = self.handoff / "jobs" / job_id(6) / "record.json"
        record = json.loads(path.read_text())
        record["left_bundle"] = self.bundle_x
        path.write_text(json.dumps(record))
        code, summary, _ = run(self.argv())
        self.assertEqual(code, 0)
        self.assertEqual((summary["drained_bundles"], summary["kept_bundles"]), (0, 2))

    def test_apply_moves_journals_and_spool_and_resumes_after_a_crash(self):
        originals = {**{("jobs", k): v for k, v in tree(self.handoff / "jobs").items()},
                     **{("spool", k): v for k, v in tree(self.results).items()}}
        self.assertEqual(run(self.argv("--apply"))[0], 1)  # no --confirm-controller-paused
        real_unlink, calls = Path.unlink, []

        def failing_unlink(path, *args, **kwargs):
            calls.append(path)
            if len(calls) == 5:
                raise OSError("injected")
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", failing_unlink):
            code, _, _ = run(self.argv("--apply", "--confirm-controller-paused"))
        self.assertEqual(code, 1)
        self.assertTrue((self.batch / "bridge-plan.json").exists())
        self.assertFalse((self.batch / "receipts/bridge.json").exists())
        code, receipt, _ = run(self.argv("--apply", "--confirm-controller-paused"))
        self.assertEqual(code, 0, receipt)
        self.assertEqual(sorted(path.name for path in (self.handoff / "jobs").iterdir()), [job_id(4), job_id(6)])
        left = sorted(path.name for path in (self.results / "0").iterdir())
        self.assertEqual(left, sorted([f"usnm_ocrb_{self.bundle_y}{name}" for name in
                                       ("__file_results.json", "__file_texts", "__file_layouts")]
                                      + [f"usnm_{job_id(6)}{name}" for name in
                                         ("__file_result.json", "__file_text.txt", "__file_layout.xml")]
                                      + ["usnm_quality_other"]))
        for (kind, path), digest in originals.items():
            source = self.batch / ("bridge/jobs" if kind == "jobs" else "spool") / path
            if source.exists() and source.is_file():
                self.assertEqual(hashlib.sha256(source.read_bytes()).hexdigest(), digest)
        receipt_file = json.loads((self.batch / "receipts/bridge.json").read_text())
        self.assertEqual(receipt_file["workunits"], sorted(
            [f"usnm_{job_id(n)}" for n in (1, 2, 3, 5)] + [f"usnm_ocrb_{self.bundle_x}"]))
        self.assertEqual((receipt_file["before"]["server_jobs"], receipt_file["after"]["server_jobs"]), (6, 2))
        self.assertEqual((receipt_file["journals"]["files"], receipt_file["spool"]["files"]), (12, 6))

    def test_an_output_with_no_journal_is_named_by_the_next_plan(self):
        # What the assimilator writes for a unit after its batch's receipt stays, and is not silent.
        self.assertEqual(run(self.argv())[1]["before"]["unowned_outputs"], 0)
        late = self.results / "0" / f"usnm_{job_id(8)}_no_output_files"
        late.write_text("")
        (self.results / "0" / f"usnm_ocrb_{'d' * 64}_error").write_text("0x1")
        code, summary, errors = run(self.argv())
        self.assertEqual((code, summary["before"]["unowned_outputs"], summary["spool_files"]), (0, 2, 6))
        self.assertTrue(any("2 outputs" in line.get("message", "") and late.name in line["message"]
                            for line in errors), errors)

    def test_an_empty_mount_point_at_plan_time_stops_the_step(self):
        for name in ("jobs", "results"):
            with self.subTest(root=name):
                root = self.results if name == "results" else self.handoff / "jobs"
                away = root.with_name("away")
                root.rename(away)
                root.mkdir()
                self.refused(f"{root} is empty")
                self.assertFalse((self.batch / "bridge-plan.json").exists())
                root.rmdir()
                away.rename(root)
        self.assertEqual(run(self.argv(*self.APPLY))[0], 0)

    def test_an_output_written_while_the_batch_was_planned_is_planned_by_the_next_run(self):
        real, late = archive.bridge_plan, self.results / "0" / f"usnm_{job_id(5)}_no_output_files"

        def planned(*args, **kwargs):
            plan = real(*args, **kwargs)
            late.write_text("")
            return plan

        with mock.patch.object(archive, "bridge_plan", planned):
            self.refused(late.name, "nothing was moved, run the step again")
        self.assertFalse((self.batch / "bridge-plan.json").exists())
        code, receipt, errors = run(self.argv(*self.APPLY))
        self.assertEqual((code, receipt["spool"]["files"]), (0, 7), errors)

    def test_an_output_rewritten_after_the_check_is_not_deleted(self):
        # The same bytes, so only the file itself tells: before it is archived, and while it is.
        real, real_hash = archive.move, archive.sha256_file

        def again():
            written = output.with_name("new")
            written.write_text("")
            os.replace(written, output)

        def before(source, *args):
            if source == output:
                again()
            return real(source, *args)

        def during(path):
            digest = real_hash(path)
            if path == self.batch / "spool/0" / output.name:
                again()
            return digest

        for name, patch in (("move", before), ("sha256_file", during)):
            with self.subTest(patched=name):
                output = self.results / "0" / f"usnm_{job_id(5)}_no_output_files"
                output.write_text("")
                with mock.patch.object(archive, name, patch):
                    self.refused(output.name, "stop and reconcile")
                self.assertTrue(output.exists())
            self.tearDown()
            self.setUp()

    def test_a_file_that_cannot_be_looked_up_is_not_taken_for_one_that_is_gone(self):
        path = self.handoff / "jobs" / job_id(1) / "page"
        self.assertTrue(archive.present(path))
        self.assertFalse(archive.present(path.with_name("none")))
        self.assertFalse(archive.present(path / "below-a-file"))
        with mock.patch.object(archive.os, "lstat", side_effect=OSError(errno.EIO, "injected")), \
                self.assertRaises(OSError):
            archive.present(path)

    def test_a_job_the_server_has_not_finished_stops_the_step(self):
        path = self.handoff / "jobs" / job_id(5) / "record.json"
        path.write_text(json.dumps(journal(5, page_key(5), "submitting")))
        before = self.snapshot()
        code, _, errors = run(self.argv("--apply", "--confirm-controller-paused"))
        self.assertEqual(code, 1)
        self.assertIn("not drained", errors[-1]["error"])
        self.assertEqual(before[:2], self.snapshot()[:2])

    def test_a_job_given_up_without_a_workunit_is_archived(self):
        job, plan = job_id(5), "batch-test"
        record = journal(5, page_key(5), "reserved")
        refusal = {"job": job, "plan": plan, "stamp": record["stamp"], "reason": "worker 9 is unknown", "lasting": True, "given_up": True}
        journal_path = self.handoff / "jobs" / job / "record.json"
        gate = self.handoff / "gate/refused" / f"{job}.json"
        gate.parent.mkdir(parents=True)
        marker = self.results / "0" / f"usnm_{job}_no_output_files"
        other = self.results / "0" / f"usnm_{job}_error"
        note = archive.GIVEN_UP_NOTE.decode() + "worker 9 is unknown" + archive.GIVEN_UP_END.format(record["stamp"])
        # The text is the server's own.
        source = Path(__file__).parents[2] / "crates/usnm-boinc/src/bundle/spool.rs"
        self.assertIn(f'"{archive.GIVEN_UP_NOTE.decode()}"', source.read_text())
        for part in archive.GIVEN_UP_END[:-1].split("{}"):
            self.assertIn(f'"{part}', source.read_text())
        for path in (self.results / "0").glob(f"usnm_{job}*"):
            path.unlink()

        def write(record=record, refusal=refusal, note=note):
            journal_path.write_text(json.dumps(record))
            for path, text in ((gate, refusal and json.dumps(refusal)), (marker, note)):
                path.unlink(missing_ok=True)
                if text is not None:
                    path.write_text(text)

        for what, changed in {
            "no refusal": {"refusal": None},
            "tried again": {"refusal": {**refusal, "given_up": False}},
            "can change": {"refusal": {**refusal, "lasting": False}},
            "another job": {"refusal": {**refusal, "job": job_id(6)}},
            "another plan": {"refusal": {**refusal, "plan": "other"}},
            "another reservation": {"refusal": {**refusal, "stamp": "20261019T000000000000Z"}},
            "no stamp": {"refusal": {key: value for key, value in refusal.items() if key != "stamp"}},
            "in a bundle": {"record": {**record, "bundle": "d" * 64}},
            "requeued out of a bundle": {"record": {**record, "left_bundle": "d" * 64}},
            "alone after a bundle": {"record": {**record, "unbundled": "d" * 64}},
            "a retry": {"record": {**record, "retry": {"previous_job": job_id(6)}}},
            "submitting": {"record": {**record, "stage": "submitting"}},
            "no marker": {"note": None},
            "a unit's marker": {"note": ""},
            "the marker of another reservation": {"note": note.replace(record["stamp"], "20261019T000000000000Z")},
            "a marker without a reservation": {"note": note.replace(f"; reservation {record['stamp']}", "")},
        }.items():
            with self.subTest(what):
                write(**changed)
                before = self.snapshot()
                self.refused(job, "not drained")
                self.assertEqual(before[:2], self.snapshot()[:2])
                self.assertFalse((self.batch / "bridge-plan.json").exists())
        write()
        other.write_text("0x1")
        self.refused(job, "not drained")
        other.unlink()
        # The marker goes just before the journal, in the same lock hold: a job with neither can be
        # reserved again. A run that stops between the two is taken up again.
        move, moved = archive.move, []

        def stop_at_the_journal(source, *rest):
            if source == journal_path and not moved:
                moved.append(marker.exists())
                raise OSError("stopped here")
            return move(source, *rest)

        with mock.patch.object(archive, "move", stop_at_the_journal):
            self.assertEqual(run(self.argv(*self.APPLY))[0], 1)
        self.assertEqual((moved, journal_path.exists(), marker.exists()), ([False], True, False))
        # Its outputs are looked up, and not every output held against every such job.
        with mock.patch.object(archive, "is_output_of", wraps=archive.is_output_of) as asked:
            code, receipt, errors = run(self.argv(*self.APPLY))
        self.assertNotIn({job}, [call.args[1] for call in asked.call_args_list])
        self.assertEqual((code, receipt["spool"]["files"]), (0, 4), errors)
        self.assertFalse(journal_path.exists() or marker.exists())
        self.assertTrue(gate.exists())
        self.assertEqual((self.batch / "spool/0" / marker.name).read_text(), note)

    def test_a_stale_partial_link_never_writes_through_to_the_source(self):
        source = self.handoff / "jobs" / job_id(1) / "page"
        target = self.batch / "bridge/jobs" / job_id(1) / "page"
        target.parent.mkdir(parents=True)
        # What a crash of an older tool, which made hard links, leaves behind.
        target.with_name("page.partial").hardlink_to(source)
        archive.write_atomic(target, b"other bytes")
        self.assertEqual(source.read_bytes(), b"synthetic page")
        target.unlink()
        target.with_name("page.partial").hardlink_to(source)
        code, receipt, _ = run(self.argv("--apply", "--confirm-controller-paused"))
        self.assertEqual(code, 0, receipt)
        self.assertEqual(target.read_bytes(), b"synthetic page")

    def test_a_symlinked_results_directory_is_refused(self):
        link = self.results.with_name("results-link")
        link.symlink_to(self.results, target_is_directory=True)
        argv = self.argv("--apply", "--confirm-controller-paused")
        argv[argv.index(str(self.results))] = str(link)
        before = self.snapshot()
        code, _, errors = run(argv)
        self.assertEqual(code, 1)
        self.assertIn("--results", errors[-1]["error"])
        self.assertIn("is a symlink", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())

    def test_needs_the_controller_hosts_unchanged_manifest_and_receipt(self):
        manifest = (self.batch / "manifest.json").read_bytes()
        (self.batch / "manifest.json").write_text('{"jobs": []}')
        code, _, errors = run(self.argv())
        self.assertEqual(code, 1)
        self.assertIn("dispatch step must be complete", errors[-1]["error"])
        # Batch 0001's files copied into the directory of batch 0002.
        (self.batch / "manifest.json").write_bytes(manifest)
        self.batch = self.batch.rename(self.batch.with_name("0002"))
        code, _, errors = run(self.argv())
        self.assertEqual(code, 1)
        self.assertIn("holds batch 0001's receipt", errors[-1]["error"])

    def test_a_job_whose_page_was_freed_archives_without_it(self):
        # handoff_retention.py prune-job-pages frees `page` and keeps the journals (#2508).
        (self.handoff / "jobs" / job_id(1) / "page").unlink()
        code, receipt, _ = run(self.argv("--apply", "--confirm-controller-paused"))
        self.assertEqual(code, 0, receipt)
        archived = self.batch / "bridge/jobs" / job_id(1)
        self.assertEqual(sorted(path.name for path in archived.iterdir()), ["record.json", "request.json"])
        self.assertTrue((self.batch / "bridge/jobs" / job_id(2) / "page").exists())
        self.assertFalse((self.handoff / "jobs" / job_id(1)).exists())

    def keep(self, number, data=b"synthetic page", root="kept", kind="buffer"):
        path = Path(self.tmp.name).resolve() / root / kind / f"test_batch/sn12345678/1900-01-01/1/{number}.jp2"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def stage(self, where="/dev/shm", mark=".stage-scans.lock", mounted=True):
        """A staging tree, on another filesystem than the kept store unless `where` says so."""
        if where == "/dev/shm" and (not os.path.isdir(where)
                                    or os.stat(where).st_dev == os.stat(self.tmp.name).st_dev):
            self.skipTest("needs /dev/shm on another filesystem than the temporary directory")
        made = tempfile.TemporaryDirectory(dir=where)
        self.addCleanup(made.cleanup)
        patch = mock.patch.object(archive, "mount_points", lambda: {"/", made.name} if mounted else {"/"})
        patch.start()
        self.addCleanup(patch.stop)
        if mark:
            (Path(made.name) / mark).touch()
        return made.name

    def leave(self, *extra, root="kept", stage=None):
        return self.argv("--leave-kept-pages", "--kept-root", str(Path(self.tmp.name) / root),
                         "--scan-stage", stage or self.stage(), *extra)

    def archived_pages(self):
        return sorted(int(path.parent.name) for path in (self.batch / "bridge/jobs").glob("*/page"))

    APPLY = ("--apply", "--confirm-controller-paused")

    def test_pages_the_kept_store_holds_are_left_out_only_when_asked(self):
        kept = self.keep(1)
        self.keep(2, b"synthetic pagX")  # the same size, other bytes
        self.keep(3, b"short")
        before = self.snapshot()
        code, dry, _ = run(self.leave())
        self.assertEqual((code, before), (0, self.snapshot()))
        self.assertEqual((dry["kept_pages_by_size"]["files"], dry["kept_pages_by_size"]["bytes"]), (2, 28))
        code, receipt, _ = run(self.leave(*self.APPLY))
        self.assertEqual(code, 0, receipt)
        self.assertEqual(self.archived_pages(), [2, 3, 5])
        self.assertEqual((receipt["left_out_pages"]["files"], receipt["left_out_pages"]["bytes"]), (1, 14))
        self.assertEqual(receipt["journals"]["files"], 11)
        self.assertEqual(kept.read_bytes(), b"synthetic page")
        line, = (self.batch / "bridge-left-out.jsonl").read_text().splitlines()
        self.assertEqual(json.loads(line), {
            "path": f"{job_id(1)}/page", "size": 14, "kept": str(kept),
            "sha256": hashlib.sha256(b"synthetic page").hexdigest()})
        self.assertFalse((self.handoff / "jobs" / job_id(1)).exists())
        self.assertTrue((self.batch / "bridge/jobs" / job_id(1) / "record.json").is_file())
        # A retry gives the same receipt.
        code, again, _ = run(self.leave(*self.APPLY))
        self.assertEqual((code, again), (0, receipt))

    def test_without_the_option_every_page_is_archived(self):
        for number in (1, 2, 3, 5):
            self.keep(number)
        code, receipt, _ = run(self.argv(*self.APPLY))
        self.assertEqual(code, 0, receipt)
        self.assertEqual(self.archived_pages(), [1, 2, 3, 5])
        self.assertNotIn("left_out_pages", receipt)
        self.assertFalse((self.batch / "bridge-left-out.jsonl").exists())

    def test_a_file_that_is_not_a_second_kept_copy_does_not_count(self):
        page = lambda number: self.handoff / "jobs" / job_id(number) / "page"
        path = self.keep(1)
        path.unlink()
        path.hardlink_to(page(1))
        path = self.keep(2)
        path.unlink()
        path.symlink_to(page(2))
        path = self.keep(3)  # a link into the archive
        path.unlink()
        inside = self.batch.parent / "elsewhere"
        inside.write_bytes(b"synthetic page")
        path.symlink_to(inside)
        code, receipt, _ = run(self.leave(*self.APPLY))
        self.assertEqual(code, 0, receipt)
        self.assertEqual(self.archived_pages(), [1, 2, 3, 5])
        self.assertEqual(receipt["left_out_pages"]["files"], 0)

    def test_a_copy_in_the_staging_tree_is_not_a_kept_copy(self):
        self.keep(1)
        (Path(self.tmp.name) / "kept/.stage-scans.lock").touch()
        self.assertEqual(run(self.leave(*self.APPLY))[0], 0)
        self.assertEqual(self.archived_pages(), [1, 2, 3, 5])

    def test_the_mount_points_are_read_from_the_kernel(self):
        if not os.path.exists("/proc/self/mountinfo"):
            self.skipTest("needs Linux")
        self.assertIn("/proc", archive.mount_points())
        self.assertNotIn(self.tmp.name, archive.mount_points())

    def test_a_copy_on_the_staging_trees_filesystem_is_not_a_kept_copy(self):
        # A bind mount of part of the staging tree has none of its marks, but has its device.
        page = Path(self.tmp.name) / "page"
        page.write_bytes(b"synthetic page")
        kept, here = self.keep(1), self.stage(self.tmp.name)
        question = {"page": str(page), "size": 14, "sha256": hashlib.sha256(b"synthetic page").hexdigest(),
                    "own": [], "roots": [str(Path(self.tmp.name) / "kept")], "candidates": [str(kept)]}
        for stage in (self.stage(), self.stage(mark=".stage-scans.pruned")):
            self.assertEqual(archive.find_kept({**question, "stage": stage})["path"], str(kept))
        # A directory with no mark, as an empty mountpoint is, says nothing about the tree.
        for stage in (here, self.stage(mark=None), f"{here}/gone"):
            self.assertIsNone(archive.find_kept({**question, "stage": stage}))
        # Not mounted: a mark can have been written at the mount point meanwhile.
        code, receipt, _ = run(self.leave(stage=self.stage(mounted=False)))
        self.assertEqual((code, receipt["kept_pages_by_size"]["files"]), (0, 0))
        self.assertIn("not a mount", receipt["kept_pages_by_size"]["stopped"])
        here = self.stage(self.tmp.name)
        # The option reaches the child process.
        self.assertEqual(run(self.leave(*self.APPLY, stage=here))[0], 0)
        self.assertEqual(self.archived_pages(), [1, 2, 3, 5])

    def test_a_link_to_another_kept_directory_counts(self):
        cold = self.keep(1, root="cold")
        link = self.keep(1)
        link.unlink()
        link.symlink_to(cold)
        self.assertEqual(run(self.leave("--kept-root", str(Path(self.tmp.name) / "cold"), *self.APPLY))[0], 0)
        self.assertEqual(self.archived_pages(), [2, 3, 5])

    def test_a_link_out_of_the_listed_directories_does_not_count(self):
        # A retry's container has only the listed directories. Page 2's link ends in one, by way
        # of a link that is in none.
        cold = self.keep(1, root="cold")
        link = self.keep(1)
        link.unlink()
        link.symlink_to(cold)
        other = self.keep(3)
        between = Path(self.tmp.name).resolve() / "between"
        between.symlink_to(other)
        link = self.keep(2)
        link.unlink()
        link.symlink_to(between)
        self.assertEqual(run(self.leave(*self.APPLY))[0], 0)
        self.assertEqual(self.archived_pages(), [1, 2, 5])

    def test_a_link_with_a_parent_part_does_not_count(self):
        # The way through `unlisted` exists here and not in a retry's container.
        root = Path(self.tmp.name).resolve()
        (root / "unlisted").mkdir()
        moved = self.keep(9)
        link = self.keep(1)
        link.unlink()
        link.symlink_to(f"{root}/unlisted/../{moved.relative_to(root)}")
        self.assertEqual(link.read_bytes(), b"synthetic page")
        self.assertEqual(run(self.leave(*self.APPLY))[0], 0)
        self.assertEqual(self.archived_pages(), [1, 2, 3, 5])

    def test_a_kept_directory_named_by_a_link_counts(self):
        self.keep(1, root="real")
        (Path(self.tmp.name) / "kept").symlink_to("real")
        self.assertEqual(run(self.leave(*self.APPLY))[0], 0)
        self.assertEqual(self.archived_pages(), [2, 3, 5])

    def test_a_kept_directory_that_cannot_be_mounted_does_not_count(self):
        self.keep(1, root="re:al")
        (Path(self.tmp.name) / "kept").symlink_to("re:al")
        self.assertEqual(run(self.leave(*self.APPLY))[0], 0)
        self.assertEqual(self.archived_pages(), [1, 2, 3, 5])

    def test_a_kept_directory_where_a_retry_has_another_mount_does_not_count(self):
        script = (Path(archive.__file__).parent / "onprem-step.sh").read_text()
        self.assertIn(f"\nSTEP_PATHS='{archive.STEP_PATHS.pattern}'\n", script)
        # By name in the options, and by where a link leads when the copy is looked up.
        link = Path(self.tmp.name) / "kept"
        for place, below in (("/usr", "bin"), ("/", "usr"), ("/var", "lib")):
            with self.subTest(place=place):
                link.symlink_to(place)
                self.assertIsNone(archive.mounted_path(link / below, [link]))
                link.unlink()
        for clear in ("/tank/project", "/projects", "/var/kept", "/tmp/kept"):
            self.assertEqual(archive.kept_root(clear), clear)

    def test_the_kept_directories_are_at_most_eight_different_ones(self):
        roots = [part for n in range(8) for part in ("--kept-root", f"/kept/{n}")]
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertRaises(SystemExit, archive.main, self.leave(*roots))
        self.assertEqual(run(self.leave(*roots[2:], "--kept-root", "/kept/7/", root="/kept/0"))[0], 0)

    def test_a_page_that_is_not_the_scan_its_record_names_is_archived(self):
        # A retry reads the kept copy only as the scan its job names.
        for number, scan in ((1, None), (2, {"sha256": "d" * 64, "bytes": 14}),
                             (3, {"sha256": hashlib.sha256(b"synthetic page").hexdigest(), "bytes": 15})):
            self.keep(number)
            path = self.handoff / "jobs" / job_id(number) / "record.json"
            record = json.loads(path.read_text())
            if scan is None:
                del record["job"]["scan"]
            else:
                record["job"]["scan"] = scan
            path.write_text(json.dumps(record))
        self.keep(5)
        self.assertEqual(run(self.leave(*self.APPLY))[0], 0)
        self.assertEqual(self.archived_pages(), [1, 2, 3])

    def test_a_bundle_behind_a_link_is_not_a_kept_copy(self):
        kept = self.keep(1)
        bundles = self.handoff / "bundles"
        if bundles.exists():
            bundles.rename(self.handoff / "bundles-before")
        bundles.symlink_to(kept.parent)
        self.assertEqual(run(self.leave(*self.APPLY))[0], 0)
        self.assertEqual(self.archived_pages(), [1, 2, 3, 5])

    def test_a_kept_store_that_does_not_answer_archives_every_page(self):
        for number in (1, 2, 3, 5):
            self.keep(number)
        with mock.patch.object(archive, "KEPT_READ_SECS", 0):
            code, receipt, _ = run(self.leave(*self.APPLY))
        self.assertEqual(code, 0, receipt)
        self.assertEqual(self.archived_pages(), [1, 2, 3, 5])
        self.assertIn("did not answer", receipt["left_out_pages"]["stopped"])

    def test_the_time_for_the_kept_store_is_bounded(self):
        self.keep(1)
        with mock.patch.object(archive, "KEPT_TOTAL_SECS", 0):
            code, receipt, _ = run(self.leave(*self.APPLY))
        self.assertEqual((code, self.archived_pages()), (0, [1, 2, 3, 5]))
        self.assertIn("is spent", receipt["left_out_pages"]["stopped"])

    def test_the_callers_time_limit_bounds_the_kept_store(self):
        self.keep(1)
        code, receipt, _ = run(self.leave("--time-limit-mins", "0", *self.APPLY))
        self.assertEqual((code, self.archived_pages()), (0, [1, 2, 3, 5]))
        self.assertIn("is spent", receipt["left_out_pages"]["stopped"])

    def test_one_answer_gets_no_more_than_the_time_that_is_left(self):
        waits = []

        def no_answer(_read, _write, _error, wait):
            waits.append(wait)
            return [], [], []

        with archive.KeptStore(["/kept"], [], "/stage", 5) as store, mock.patch.object(archive.select, "select", no_answer):
            store.spent = 3
            self.assertRaises(TimeoutError, store.ask, {})
        self.assertLessEqual(waits[0], 2)

    def test_time_with_several_questions_open_counts_once(self):
        clock = [100.0]
        with mock.patch.object(archive.time, "monotonic", lambda: clock[0]), \
                archive.KeptStore(["/kept"], [], "/stage", 50) as store:
            with store.timed():
                clock[0] += 3
                with store.timed():
                    clock[0] += 4
                    self.assertEqual(store.used(), 7)
                clock[0] += 2
            clock[0] += 30
            self.assertEqual(store.used(), 9)

    def test_a_reader_that_did_not_answer_is_not_asked_again(self):
        # Its late answer would be taken for the next page's.
        with archive.KeptStore(["/kept"], [], "/stage", 50) as store:
            with mock.patch.object(archive.select, "select", lambda *_args: ([], [], [])):
                self.assertRaises(TimeoutError, store.ask, {})
            self.assertEqual((len(store.children), store.idle), (1, []))

    def test_no_question_is_asked_once_another_has_stopped_the_store(self):
        with mock.patch.object(archive.subprocess, "Popen") as popen, \
                archive.KeptStore(["/kept"], [], "/stage", 50) as store:
            store.stop("injected")
            self.assertIsNone(store.ask({}))
            popen.return_value.stdin.write.assert_not_called()
            self.assertEqual((len(store.children), store.idle), (1, []))
            popen.return_value.kill.assert_called()  # started after the stop, which did not see it

    def test_a_store_that_stops_ends_every_reader(self):
        # One waits for a question and one is still answering, as when another's answer is late.
        with archive.KeptStore(["/kept"], [], "/stage", 50) as store:
            readers = [subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE) for _ in range(2)]
            store.children, store.idle = list(readers), readers[:1]
            store.stop("injected")
            for reader in readers:
                self.assertEqual(reader.wait(timeout=10), -signal.SIGKILL)

    def test_a_store_that_stops_as_a_question_is_written_does_not_wait_for_its_answer(self):
        # A pipe nothing is written to stands for a reader that does not answer.
        silent, other = os.pipe()
        self.addCleanup(os.close, other)
        with mock.patch.object(archive.subprocess, "Popen") as popen, \
                archive.KeptStore(["/kept"], [], "/stage", 50) as store:
            popen.return_value.stdout = open(silent, "rb", buffering=0)
            popen.return_value.stdin.write.side_effect = lambda _question: store.stop("injected")
            started = time.monotonic()
            self.assertIsNone(store.ask({}))
            self.assertLess(time.monotonic() - started, 10)
            self.assertEqual((len(store.children), store.idle), (1, []))

    def test_an_answer_that_comes_after_the_store_stopped_is_not_used(self):
        with mock.patch.object(archive.subprocess, "Popen"), \
                archive.KeptStore(["/kept"], [], "/stage", 50) as store:
            def answer(_fd, _size):
                store.stopped = "injected"
                return b'{"path": "/kept/a"}\n'

            with mock.patch.object(archive.select, "select", lambda read, *_args: (read[:1], [], [])), \
                    mock.patch.object(archive.os, "read", answer):
                self.assertIsNone(store.ask({}))

    def test_a_record_changed_since_the_plan_leaves_no_page_out(self):
        with mock.patch.object(archive, "leave_kept", side_effect=archive.Refused("injected")):
            self.assertEqual(run(self.leave(*self.APPLY))[0], 1)
        # It now names page 2's scan, whose kept file has the same bytes.
        self.keep(2)
        path = self.handoff / "jobs" / job_id(1) / "record.json"
        record = json.loads(path.read_text())
        record["job"]["message"] = json.loads(
            (self.handoff / "jobs" / job_id(2) / "record.json").read_text())["job"]["message"]
        path.write_text(json.dumps(record))
        code, _, errors = run(self.leave(*self.APPLY))
        self.assertEqual(code, 1)
        self.assertIn("changed since the batch was planned", errors[-1]["error"])
        self.assertTrue((path.parent / "page").exists())
        self.assertFalse((self.batch / "bridge-left-out.jsonl").exists())

    def test_a_record_that_became_a_pipe_does_not_hold_the_step(self):
        with mock.patch.object(archive, "leave_kept", side_effect=archive.Refused("injected")):
            self.assertEqual(run(self.leave(*self.APPLY))[0], 1)
        self.keep(1)
        path = self.handoff / "jobs" / job_id(1) / "record.json"
        path.unlink()
        os.mkfifo(path)
        # In a process of its own, so that a hang fails the test.
        done = subprocess.run([sys.executable, "-B", archive.__file__, *self.leave(*self.APPLY)],
                              capture_output=True, timeout=30)
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertTrue((path.parent / "page").exists())  # refused before any file of the job moved

    def test_a_step_stopped_after_leaving_pages_out_resumes(self):
        for number in (1, 2, 3, 5):
            self.keep(number)
        real_unlink = Path.unlink

        def failing_unlink(path, *args, **kwargs):
            if path == self.handoff.resolve() / "jobs" / job_id(3) / "page":
                raise OSError("injected")
            return real_unlink(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", failing_unlink):
            self.assertEqual(run(self.leave(*self.APPLY))[0], 1)
        # Job 3 is recorded and its page is still there; a crash also cut the next line short.
        record = self.batch / "bridge-left-out.jsonl"
        self.assertEqual(len(record.read_text().splitlines()), 3)
        with open(record, "a") as out:
            out.write('{"path": "')
        # Resumed without the option: what is gone is accepted, and what is there is archived.
        code, receipt, _ = run(self.argv(*self.APPLY))
        self.assertEqual(code, 0, receipt)
        self.assertEqual(self.archived_pages(), [3, 5])
        self.assertEqual(receipt["left_out_pages"]["files"], 2)

    def test_a_missing_page_that_was_not_recorded_stops_the_step(self):
        with mock.patch.object(archive, "leave_kept", side_effect=archive.Refused("injected")):
            self.assertEqual(run(self.leave(*self.APPLY))[0], 1)
        (self.handoff / "jobs" / job_id(1) / "page").unlink()
        code, _, errors = run(self.leave(*self.APPLY))
        self.assertEqual(code, 1)
        self.assertIn("archived copy is missing", errors[-1]["error"])

    def test_a_page_changed_since_the_plan_is_not_left_out(self):
        with mock.patch.object(archive, "leave_kept", side_effect=archive.Refused("injected")):
            self.assertEqual(run(self.leave(*self.APPLY))[0], 1)
        (self.handoff / "jobs" / job_id(1) / "page").write_bytes(b"synthetic pagX")
        self.keep(1, b"synthetic pagX")
        code, _, errors = run(self.leave(*self.APPLY))
        self.assertEqual(code, 1)
        self.assertIn("changed since the batch was planned", errors[-1]["error"])

    def test_the_options_for_the_kept_store_go_together(self):
        leave, kept, stage = ("--leave-kept-pages",), ("--kept-root", "/kept"), ("--scan-stage", "/stage")
        for extra in (leave, kept, stage, leave + kept, leave + stage, kept + stage,
                      *(leave + stage + ("--kept-root", bad)
                        for bad in ("kept", "/", "/kept:cold", "/kept/a b", "/.", "/kept/./x", "/kept//x",
                                    "/project", "/handoff-state/x/", "/var"))):
            with self.subTest(extra=extra), contextlib.redirect_stderr(io.StringIO()):
                self.assertRaises(SystemExit, archive.main, self.argv(*extra))

    def test_a_retry_of_a_finished_step_gives_its_receipt_though_archived_pages_were_freed(self):
        argv = self.argv("--apply", "--confirm-controller-paused")
        code, receipt, _ = run(argv)
        self.assertEqual(code, 0, receipt)
        stored = (self.batch / "receipts/bridge.json").read_bytes()
        # What prune-job-pages does to a batch whose bridge step is complete (#2508).
        (self.batch / "bridge/jobs" / job_id(1) / "page").unlink()
        code, again, _ = run(argv)
        self.assertEqual(code, 0, again)
        self.assertEqual(again["journals"], receipt["journals"])
        self.assertEqual((self.batch / "receipts/bridge.json").read_bytes(), stored)
        # A receipt that is not of this plan is refused.
        changed = json.loads(stored)
        changed["plan_sha256"] = "0" * 64
        (self.batch / "receipts/bridge.json").write_text(json.dumps(changed))
        code, _, errors = run(argv)
        self.assertEqual(code, 1)
        self.assertIn("not the receipt of this batch's bridge plan", errors[-1]["error"])

    def retries(self):
        """A retry as this class runs the step, and one without its options."""
        return {"same": self.argv(*self.APPLY), "whole": BridgeTests.argv(self, *self.APPLY)}

    def put_back(self, path):
        """The same bytes at `path` again, in another file, as a step that writes it anew leaves them."""
        kind, root = ("spool", self.results) if path.is_relative_to(self.results) \
            else ("bridge/jobs", self.handoff / "jobs")
        path.parent.mkdir(exist_ok=True)
        path.write_bytes((self.batch / kind / path.relative_to(root)).read_bytes())

    def test_a_file_that_came_back_after_a_stopped_run_moved_it_stops_the_retry(self):
        for older in (False, True):  # a plan of a tool that did not keep what the files looked like
            for name in ("journal", "record", "output"):
                with self.subTest(older=older, back=name):
                    job = self.handoff / "jobs" / job_id(1)
                    paths = {"journal": [job / each for each in ("page", "record.json", "request.json")],
                             "record": [job / "record.json"],
                             "output": [self.results / "0" / f"usnm_ocrb_{self.bundle_x}__file_texts"]}[name]
                    with mock.patch.object(archive, "archived_entries", side_effect=OSError("injected")):
                        self.assertEqual(run(self.argv(*self.APPLY))[0], 1)
                    if older:
                        plan = json.loads((self.batch / "bridge-plan.json").read_text())
                        plan.pop("marks", None)
                        (self.batch / "bridge-plan.json").write_text(json.dumps(plan))
                    for path in paths:
                        self.assertFalse(path.exists())
                        self.put_back(path)
                    for retry, argv in self.retries().items():
                        code, _, errors = run(argv)
                        self.assertEqual(code, 1, retry)
                        self.assertIn("stop and reconcile", errors[-1]["error"])
                        self.assertEqual([path for path in paths if not path.exists()], [], retry)
                        self.assertFalse((self.batch / "receipts/bridge.json").exists())
                self.tearDown()
                self.setUp()

    def test_a_job_with_a_file_that_was_not_planned_keeps_all_its_files(self):
        with mock.patch.object(archive, "move", side_effect=archive.Refused("injected")):
            self.assertEqual(run(self.argv(*self.APPLY))[0], 1)
        job = self.handoff / "jobs" / job_id(1)
        (job / "error").write_text("new")
        for argv in self.retries().values():
            code, _, errors = run(argv)
            self.assertEqual(code, 1)
            self.assertIn("didn't plan", errors[-1]["error"])
            self.assertEqual(sorted(path.name for path in job.iterdir()),
                             ["error", "page", "record.json", "request.json"])

    def test_an_older_tools_unfinished_plan_is_finished(self):
        real, calls = Path.unlink, []

        def unlink(path, *args, **kwargs):
            calls.append(path)
            if len(calls) == 4:  # a file both in place and in the archive
                raise OSError("injected")
            return real(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", unlink), mock.patch.object(archive, "FILE_WORKERS", 1):
            self.assertEqual(run(self.argv(*self.APPLY))[0], 1)
        path = self.batch / "bridge-plan.json"
        plan = json.loads(path.read_text())
        plan.pop("marks", None)
        plan.pop("dispatch_root", None)
        path.write_text(json.dumps(plan))
        code, receipt, errors = run(self.argv(*self.APPLY))
        self.assertEqual(code, 0, errors)
        self.assertEqual((receipt["journals"]["files"], receipt["spool"]["files"]), (12, 6))

    def test_an_output_written_after_an_older_plan_was_checked_is_kept(self):
        # The assimilator takes no lock, so it can write one between the check and the move.
        with mock.patch.object(archive, "archived_entries", side_effect=OSError("injected")):
            self.assertEqual(run(self.argv(*self.APPLY))[0], 1)
        path = self.batch / "bridge-plan.json"
        plan = json.loads(path.read_text())
        plan.pop("marks")
        path.write_text(json.dumps(plan))
        output = self.results / "0" / f"usnm_ocrb_{self.bundle_x}__file_texts"
        self.assertFalse(output.exists())
        real = archive.BatchGuard.as_planned

        def as_planned(guard, plan, *args, **kwargs):
            output.unlink(missing_ok=True)  # each check finds it gone
            real(guard, plan, *args, **kwargs)
            if "marks" in plan:
                self.put_back(output)

        with mock.patch.object(archive.BatchGuard, "as_planned", as_planned):
            code, _, errors = run(self.argv(*self.APPLY))
        self.assertEqual(code, 1)
        self.assertIn("written again", errors[-1]["error"])
        self.assertTrue(output.exists())
        self.assertFalse((self.batch / "receipts/bridge.json").exists())

    def test_an_older_tools_hard_linked_output_gets_a_file_of_its_own(self):
        with mock.patch.object(archive, "archived_entries", side_effect=OSError("injected")):
            self.assertEqual(run(self.argv(*self.APPLY))[0], 1)
        path = self.batch / "bridge-plan.json"
        plan = json.loads(path.read_text())
        plan.pop("marks")
        path.write_text(json.dumps(plan))
        name = plan["spool"][0]["path"]
        # A writer that still has the moved file open.
        with open(self.batch / "spool" / name, "ab") as writer:
            code, receipt, errors = run(self.argv(*self.APPLY))
            self.assertEqual(code, 0, errors)
            writer.write(b"late")
        self.assertEqual(archive.sha256_file(self.batch / "spool" / name), plan["spool"][0]["sha256"])
        self.assertEqual(receipt["spool"]["files"], 6)

    def test_a_copy_left_by_a_stopped_run_is_synced_before_its_source_goes(self):
        source, target = self.batch.parent / "source", self.batch.parent / "target"
        for path in (source, target):
            path.write_bytes(b"same")
        entry, calls = {"sha256": archive.sha256_file(source)}, []
        with mock.patch.object(archive, "fsync_file", side_effect=lambda p: calls.append((p, source.exists()))), \
                mock.patch.object(archive, "fsync_dir", side_effect=lambda p: calls.append((p, source.exists()))), \
                mock.patch.object(archive, "copy_atomic") as copy:
            archive.move(source, target, entry, archive.plan_mark(source))
        copy.assert_not_called()
        self.assertEqual(calls, [(target, True), (target.parent, True)])
        self.assertFalse(source.exists())

    def older_unfinished_plan(self):
        """A plan of a tool that did not keep what the files looked like, with nothing moved yet."""
        with mock.patch.object(archive, "move", side_effect=archive.Refused("injected")):
            self.assertEqual(run(self.argv(*self.APPLY))[0], 1)
        path = self.batch / "bridge-plan.json"
        plan = json.loads(path.read_text())
        plan.pop("marks", None)
        path.write_text(json.dumps(plan))

    def test_an_older_tools_plan_is_resumed_only_with_the_files_it_planned(self):
        # The last job and the last output, so that the ones before them would be moved first.
        for name in ("journal", "output", "journal gone"):
            with self.subTest(changed=name):
                self.older_unfinished_plan()
                plan = json.loads((self.batch / "bridge-plan.json").read_text())
                if name == "output":
                    changed = self.results / plan["spool"][-1]["path"]
                else:
                    changed = self.handoff / "jobs" / plan["jobs"][list(plan["jobs"])[-1]][-1]["path"]
                if name == "journal gone":
                    changed.unlink()
                else:
                    changed.write_bytes(bytes(reversed(changed.read_bytes())) + b" ")
                before = self.snapshot()
                for retry, argv in self.retries().items():
                    code, _, errors = run(argv)
                    self.assertEqual(code, 1, retry)
                    self.assertIn("stop and reconcile", errors[-1]["error"])
                    self.assertIn(changed.name, errors[-1]["error"])
                    self.assertEqual(before, self.snapshot(), retry)
            self.tearDown()
            self.setUp()

    def test_a_bridge_plan_resumes_only_with_its_own_manifest(self):
        argv = self.argv("--apply", "--confirm-controller-paused")
        with mock.patch.object(archive, "move", side_effect=archive.Refused("injected")):
            self.assertEqual(run(argv)[0], 1)
        write_batch(self.batch, [job_id(n) for n in (1, 2)])
        before = self.snapshot()
        code, _, errors = run(argv)
        self.assertEqual(code, 1)
        self.assertIn("belongs to another batch", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())


class SlicedBridgeTests(BridgeTests):
    """Every bridge test with --slice-secs, and what the controller's ticks can do meanwhile."""

    # Long enough that a read of a kept copy gets the whole SLICED_READ_SECS. A page whose copy is
    # not compared in time is archived, and 5 second slices left 2.5 for it, the start of the
    # reader's Python included: too little on a busy CI runner.
    SLICE_SECS = str(2 * archive.SLICED_READ_SECS)

    def setUp(self):
        super().setUp()
        self.dispatch = Path(self.tmp.name) / "handoff-root"
        self.in_hand_off(f"dispatch/jobs/{job_id(6)}/record.json")  # it stays
        no_gap = mock.patch.object(archive, "DEFAULT_SLICE_GAP_SECS", 0)
        no_gap.start()
        self.addCleanup(no_gap.stop)

    def argv(self, *extra):
        return super().argv("--slice-secs", self.SLICE_SECS, "--dispatch-root", str(self.dispatch), *extra)

    def finish(self):
        code, receipt, errors = run(self.argv(*self.APPLY))
        self.assertEqual(code, 0, errors)
        self.assertEqual((receipt["journals"]["files"], receipt["spool"]["files"]), (12, 6))
        stored = json.loads((self.batch / "receipts/bridge.json").read_text())
        self.assertEqual(stored["workunits"], sorted(
            [f"usnm_{job_id(n)}" for n in (1, 2, 3, 5)] + [f"usnm_ocrb_{self.bundle_x}"]))
        self.assertEqual(sorted(path.name for path in (self.handoff / "jobs").iterdir() if path.name != job_id(6)),
                         [job_id(4)])
        return receipt

    # What these two find after a stop depends on the jobs going one after another.
    def test_a_record_changed_since_the_plan_leaves_no_page_out(self):
        with mock.patch.object(archive, "FILE_WORKERS", 1):
            super().test_a_record_changed_since_the_plan_leaves_no_page_out()

    def test_a_step_stopped_after_leaving_pages_out_resumes(self):
        with mock.patch.object(archive, "FILE_WORKERS", 1):
            super().test_a_step_stopped_after_leaving_pages_out_resumes()

    def test_a_kept_copy_counts_on_a_host_that_starts_its_reader_slowly(self):
        self.keep(1)
        real = subprocess.Popen

        def start(command, *args, **kwargs):
            if "kept-reader" in command:
                command = ["sh", "-c", 'sleep 3; exec "$@"', "sh", *command]
            return real(command, *args, **kwargs)

        with mock.patch.object(archive.subprocess, "Popen", start):
            code, receipt, errors = run(self.leave(*self.APPLY))
        self.assertEqual((code, receipt["left_out_pages"]["stopped"]), (0, None), errors)
        self.assertEqual(self.archived_pages(), [2, 3, 5])

    def test_an_older_tools_files_are_read_before_the_locks(self):
        for changes in (False, True):
            with self.subTest(changes=changes):
                self.older_unfinished_plan()
                path = self.handoff / "jobs" / job_id(1) / "request.json"
                real, looked, under = archive.sha256_file, archive.BatchGuard.check, []

                def digest(file, under=under):
                    with open(self.locks[0], "a") as probe:
                        try:
                            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            under.append(Path(file))
                    return real(file)

                def check(guard, plan, *said, path=path, changes=changes):
                    if changes and "marks" not in plan:
                        path.write_bytes(path.read_bytes())  # the same bytes, written since they were read
                    return looked(guard, plan, *said)

                # One worker, so that no probe meets another's.
                with mock.patch.object(archive, "sha256_file", digest), \
                        mock.patch.object(archive, "FILE_WORKERS", 1), \
                        mock.patch.object(archive.BatchGuard, "check", check), \
                        mock.patch.object(archive, "in_slices", side_effect=archive.Refused("injected")):
                    self.assertEqual(run(self.argv(*self.APPLY))[0], 1)
                # Under them only what was written since is read again.
                self.assertEqual(under, [path] if changes else [])
                self.finish()
            self.tearDown()
            self.setUp()

    def test_the_locks_are_let_go_between_slices(self):
        real, seen, done = archive.in_slices, [], threading.Event()

        def step():
            """A tick's host step, waiting for the lock again and again."""
            while not done.is_set():
                with open(self.locks[0], "a") as handle:
                    fcntl.flock(handle, fcntl.LOCK_EX)
                    seen.append(sum(1 for n in (1, 2, 3, 5) if (self.handoff / "jobs" / job_id(n)).exists()))
                time.sleep(0.02)

        thread = threading.Thread(target=step)
        thread.start()
        try:
            # A slice for each job and each output.
            with mock.patch.object(archive, "LOCK_RETRY_SECS", 0.01), \
                    mock.patch.object(archive, "FILE_WORKERS", 1), \
                    mock.patch.object(archive, "in_slices", lambda hold, check, function, items, secs, gap, ahead, reserve=0:
                                      real(hold, check, function, items, 0, 0.2, ahead, reserve)):
                self.finish()
        finally:
            done.set()
            thread.join()
        # It ran with some of the batch's jobs moved and others not.
        self.assertTrue(set(seen) & {1, 2, 3}, seen)

    def test_a_stop_at_any_unlink_resumes_to_the_same_archive(self):
        real, stop_at, stopped = Path.unlink, 1, 0
        while True:
            calls = []

            def unlink(path, *args, **kwargs):
                calls.append(path)
                if len(calls) == stop_at:
                    raise OSError("injected")
                return real(path, *args, **kwargs)

            with mock.patch.object(Path, "unlink", unlink), mock.patch.object(archive, "FILE_WORKERS", 1):
                code = run(self.argv(*self.APPLY))[0]
            if code == 0:
                break
            stopped += 1
            stop_at = 3 if stop_at == 2 else 2
            self.assertLess(stopped, 100)
            for n in (1, 2, 3, 5):
                # Each file is in its place, in the archive, or in both.
                for name in ("record.json", "request.json", "page"):
                    self.assertTrue((self.handoff / "jobs" / job_id(n) / name).is_file()
                                    or (self.batch / "bridge/jobs" / job_id(n) / name).is_file(), (n, name))
        self.assertGreater(stopped, 3)
        self.finish()

    def test_a_whole_run_finishes_a_stopped_sliced_one(self):
        real, calls = Path.unlink, []

        def unlink(path, *args, **kwargs):
            calls.append(path)
            if len(calls) == 4:
                raise OSError("injected")
            return real(path, *args, **kwargs)

        with mock.patch.object(Path, "unlink", unlink):
            self.assertEqual(run(self.argv(*self.APPLY))[0], 1)
        code, receipt, errors = run(super().argv(*self.APPLY))
        self.assertEqual(code, 0, errors)
        self.assertEqual(receipt["journals"]["files"], 12)

    def test_a_job_exported_again_stops_the_run_and_stays(self):
        again = self.dispatch / "dispatch/jobs" / job_id(3)
        again.mkdir()
        (again / "record.json").write_text("{}")
        code, _, errors = run(self.argv(*self.APPLY))
        self.assertEqual(code, 1)
        self.assertIn("exported again", errors[-1]["error"])
        self.assertTrue((self.handoff / "jobs" / job_id(3) / "record.json").is_file())
        self.assertFalse((self.batch / "receipts/bridge.json").exists())

    def while_planning(self, change):
        real = archive.bridge_plan

        def plan(*args, **kwargs):
            planned = real(*args, **kwargs)
            change()
            return planned

        return mock.patch.object(archive, "bridge_plan", plan)

    def test_a_page_freed_after_the_plan_was_read_moves_nothing(self):
        with self.while_planning(lambda: (self.handoff / "jobs" / job_id(1) / "page").unlink()):
            code, _, errors = run(self.argv(*self.APPLY))
        self.assertEqual(code, 1)
        self.assertIn("nothing was moved", errors[-1]["error"])
        self.assertFalse((self.batch / "bridge-plan.json").exists())
        code, receipt, errors = run(self.argv(*self.APPLY))
        self.assertEqual(code, 0, errors)
        self.assertEqual(receipt["journals"]["files"], 11)

    def test_a_new_job_in_a_drained_bundle_moves_nothing(self):
        def arrive():
            directory = self.handoff / "jobs" / job_id(7)
            directory.mkdir()
            (directory / "record.json").write_text(
                json.dumps({**journal(7, page_key(7), "submitted"), "bundle": self.bundle_x}))

        before = tree(self.results)
        with self.while_planning(arrive):
            code, _, errors = run(self.argv(*self.APPLY))
        self.assertEqual(code, 1)
        self.assertIn("bundles in use", errors[-1]["error"])
        self.assertEqual(before, tree(self.results))
        # Planned again, the bundle is a live one and its outputs stay.
        code, receipt, _ = run(self.argv(*self.APPLY))
        self.assertEqual((code, receipt["spool"]["files"]), (0, 3))

    def test_another_job_that_goes_while_the_plan_is_read_is_passed_over(self):
        real = archive.server_record

        def record(path):
            if path.parent.name == job_id(6):
                shutil.rmtree(path.parent)
            return real(path)

        with mock.patch.object(archive, "server_record", record):
            self.finish()

    def test_the_plan_is_read_without_the_locks_and_one_run_goes_at_a_time(self):
        def lock_is_free():
            with open(self.locks[0], "a") as handle:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with mock.patch.object(archive, "bridge_plan", side_effect=AssertionError("planned")):
                code, _, errors = run(self.argv(*self.APPLY, "--lock-wait-mins", "0"))
            self.assertEqual(code, 1)
            self.assertIn(archive.BRIDGE_RUN_LOCK, errors[-1]["error"])

        with self.while_planning(lock_is_free):
            self.finish()

    def test_needs_the_hand_off_root(self):
        before = self.snapshot()
        for extra in (["--slice-secs", "5"], ["--slice-secs", "5", "--dispatch-root", self.tmp.name]):
            code, _, errors = run(super().argv(*extra, *self.APPLY))
            self.assertEqual(code, 1)
            self.assertIn("--dispatch-root", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())

    def between_slices(self, change, before):
        """Runs `change` with the locks let go, before the lock hold of that number (1 checks the
        plan, 2 moves the journals, 3 the outputs)."""
        real, holds = archive.flocked, []

        def flocked(paths, *args, **kwargs):
            if kwargs.get("step") == "bridge":
                holds.append(paths)
                if len(holds) == before:
                    change()
            return real(paths, *args, **kwargs)

        return mock.patch.object(archive, "flocked", flocked)

    def write_journal(self, number, **more):
        directory = self.handoff / "jobs" / job_id(number)
        directory.mkdir(exist_ok=True)
        (directory / "record.json").write_text(json.dumps({**journal(number, page_key(number), "submitted"), **more}))

    def export_again(self, number):
        again = self.dispatch / "dispatch/jobs" / job_id(number)
        again.mkdir()
        (again / "record.json").write_text("{}")

    def test_a_journal_written_in_an_old_directory_moves_nothing(self):
        # The directory was there before the plan was made; its journal came after.
        (self.handoff / "jobs" / job_id(7)).mkdir()
        before = tree(self.results)
        with self.while_planning(lambda: self.write_journal(7, bundle=self.bundle_x)):
            self.refused("bundles in use", job_id(7))
        self.assertEqual(before, tree(self.results))
        self.assertFalse((self.batch / "bridge-plan.json").exists())

    def test_a_journal_that_joins_a_drained_bundle_while_planning_moves_nothing(self):
        # Job 6's journal named no bundle when it was read.
        with self.while_planning(lambda: self.write_journal(6, left_bundle=self.bundle_x)):
            self.refused("bundles in use", job_id(6))

    def test_each_slice_looks_at_the_jobs_and_the_bundles_again(self):
        changes = {"new journal": ("in use again", lambda: self.write_journal(7, bundle=self.bundle_x)),
                   "old journal": ("in use again", lambda: self.write_journal(6, unbundled=self.bundle_x)),
                   "export": ("exported again", lambda: self.export_again(1))}
        for hold in (2, 3):
            for name, (said, change) in changes.items():
                with self.subTest(hold=hold, change=name):
                    spool = tree(self.results)
                    with self.between_slices(change, hold):
                        self.refused(said, "stop and reconcile")
                    self.assertEqual((self.handoff / "jobs" / job_id(1)).exists(), hold == 2)
                    # A resume finds the same, sliced or whole (the plan names the dispatch root).
                    self.refused(said, "stop and reconcile")
                    self.refused(said, "stop and reconcile", argv=super().argv(*self.APPLY))
                    self.assertEqual(spool, tree(self.results))
                self.tearDown()
                self.setUp()

    def test_a_journal_that_came_back_stops_the_run(self):
        with self.between_slices(lambda: self.write_journal(1), 3):
            self.refused("has a journal again", "stop and reconcile")

    def stopped_after_the_last_move(self):
        with mock.patch.object(archive, "archived_entries", side_effect=OSError("injected")):
            self.assertEqual(run(self.argv(*self.APPLY))[0], 1)
        self.assertFalse(any((self.handoff / "jobs" / job_id(n)).exists() for n in (1, 2, 3, 5)))
        self.assertFalse((self.batch / "receipts/bridge.json").exists())

    def test_a_resume_with_nothing_left_to_move_still_checks_the_batch(self):
        changes = {"new journal": ("in use again", lambda: self.write_journal(7, bundle=self.bundle_x)),
                   "export": ("exported again", lambda: self.export_again(1))}
        for name, (said, change) in changes.items():
            with self.subTest(change=name):
                self.stopped_after_the_last_move()
                change()
                self.refused(said, "stop and reconcile")
                self.refused(said, "stop and reconcile", argv=super().argv(*self.APPLY))
            self.tearDown()
            self.setUp()
        self.stopped_after_the_last_move()
        # Under the locks: with one of them held elsewhere it does not finish.
        with open(self.locks[0], "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            self.assertEqual(run(self.argv(*self.APPLY, "--lock-wait-mins", "0"))[0], 1)
        self.finish()

    def test_a_whole_resume_needs_the_dispatch_root_the_plan_names(self):
        with self.between_slices(lambda: self.export_again(1), 2):
            self.refused("exported again")
        shutil.rmtree(self.dispatch)
        self.refused("dispatch/jobs", argv=super().argv(*self.APPLY))
        self.assertTrue((self.handoff / "jobs" / job_id(1) / "record.json").is_file())

    def test_a_plan_without_a_dispatch_root_gets_the_one_a_resume_names(self):
        whole = super().argv(*self.APPLY)
        with mock.patch.object(archive, "move", side_effect=archive.Refused("injected")):
            self.assertEqual(run(whole)[0], 1)
        self.assertNotIn("dispatch_root", json.loads((self.batch / "bridge-plan.json").read_text()))
        with self.between_slices(lambda: self.export_again(1), 2):
            self.refused("exported again")
        # The next run is not told where to look, and looks there.
        self.refused("exported again", argv=whole)
        self.assertTrue((self.handoff / "jobs" / job_id(1)).exists())

    def test_another_dispatch_root_than_the_plans_is_refused_while_that_is_there(self):
        with mock.patch.object(archive, "move", side_effect=archive.Refused("injected")):
            self.assertEqual(run(self.argv(*self.APPLY))[0], 1)
        other = Path(self.tmp.name) / "other-root"
        (other / "dispatch/jobs").mkdir(parents=True)
        self.export_again(1)
        argv = super().argv("--slice-secs", "5", "--dispatch-root", str(other), *self.APPLY)
        self.refused("another --dispatch-root", argv=argv)
        # A root that was moved is named again.
        shutil.rmtree(other)
        self.dispatch.rename(other)
        self.refused("exported again", argv=argv)

    def in_hand_off(self, name):
        path = self.dispatch / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}")

    def of_job_1(self):
        """Job 1's journal and the outputs of its bundle that are still in place."""
        return (tree(self.handoff / "jobs" / job_id(1)) if (self.handoff / "jobs" / job_id(1)).exists() else {},
                {name: data for name, data in tree(self.results).items() if self.bundle_x in str(name)})

    def test_a_job_partly_restored_keeps_its_journal_and_outputs(self):
        # restore-held uploads a job's objects one by one, record.json last, and lets the hand-off
        # lock go between them, so any one of these can be all that is there.
        for name in ("dispatch/jobs/{}/page", "dispatch/jobs/{}/accepted/text.txt",
                     "dispatch/quarantine/{}/record.json", "spool/{}/host_id"):
            for hold in (1, 2, 3, "retry"):
                with self.subTest(name=name, hold=hold):
                    if hold == "retry":
                        with mock.patch.object(archive, "move", side_effect=archive.Refused("injected")):
                            self.assertEqual(run(self.argv(*self.APPLY))[0], 1)
                        before = self.of_job_1()
                        self.in_hand_off(name.format(job_id(1)))
                    else:
                        before = self.of_job_1()
                        with self.between_slices(lambda: self.in_hand_off(name.format(job_id(1))), hold):
                            self.refused("exported again", job_id(1))
                        if hold == 3:
                            before = ({}, before[1])
                    self.assertEqual(self.of_job_1(), before)
                    self.refused("exported again", job_id(1))
                    if hold != 1:  # without a plan a run that is given no root has none to look in
                        self.refused("exported again", job_id(1), argv=super().argv(*self.APPLY))
                    self.assertEqual(self.of_job_1(), before)
                self.tearDown()
                self.setUp()

    def test_a_kept_result_is_no_new_export_but_a_record_is(self):
        # #1592: the dispatch step leaves a Penn State page's accepted/ files in the hand-off.
        names = [f"dispatch/jobs/{job_id(1)}/accepted/{name}" for name in archive.PENN_STATE_RESULT]
        for name in names:
            self.in_hand_off(name)
        self.refused("exported again", job_id(1))  # not a file the batch says it kept
        manifest = json.loads((self.batch / "manifest.json").read_text())
        archive.write_json(self.batch / "manifest.json", {**manifest, "kept_blobs": [{"name": name} for name in names]})
        receipt = json.loads((self.batch / "receipts/dispatch.json").read_text())
        archive.write_json(self.batch / "receipts/dispatch.json",
                           {**receipt, "manifest_sha256": archive.sha256_file(self.batch / "manifest.json")})
        record = self.dispatch / "dispatch/jobs" / job_id(1) / "record.json"
        self.in_hand_off(f"dispatch/jobs/{job_id(1)}/record.json")
        self.refused("exported again", job_id(1))
        record.unlink()
        self.finish()
        self.assertTrue(all((self.dispatch / name).is_file() for name in names))

    def test_what_a_delete_or_a_dead_upload_leaves_is_no_object(self):
        # As the hand-off's own listing, which the dispatch step ends with, sees it.
        (self.dispatch / "dispatch/jobs" / job_id(1) / "accepted").mkdir(parents=True)
        (self.dispatch / "spool" / job_id(2)).mkdir(parents=True)
        self.in_hand_off(f"dispatch/quarantine/{job_id(3)}/.tmp-archive-1-ab")
        self.finish()

    def test_the_root_a_refused_resume_was_given_is_kept(self):
        whole = super().argv(*self.APPLY)
        with mock.patch.object(archive, "move", side_effect=archive.Refused("injected")):
            self.assertEqual(run(whole)[0], 1)
        self.export_again(1)
        self.refused("exported again")
        self.refused("exported again", argv=whole)
        self.assertTrue((self.handoff / "jobs" / job_id(1) / "record.json").is_file())

    def test_an_output_written_again_after_a_resume_looked_for_the_files_stops_it(self):
        for hold in (1, 2, 3, 4):
            with self.subTest(hold=hold):
                output = self.results / "0" / f"usnm_ocrb_{self.bundle_x}__file_texts"
                self.stopped_after_the_last_move()
                with self.between_slices(lambda: self.put_back(output), hold):
                    self.refused(output.name, "stop and reconcile")
                self.assertTrue(output.exists())
            self.tearDown()
            self.setUp()

    def test_a_root_that_goes_between_slices_stops_the_run(self):
        # Nothing is found below a root that has gone, which must not pass for nothing being there.
        for hold in (1, 2, 3, 4):
            for name in ("dispatch/jobs", "jobs", "results"):
                with self.subTest(hold=hold, root=name):
                    root = {"dispatch/jobs": self.dispatch / "dispatch/jobs", "jobs": self.handoff / "jobs",
                            "results": self.results}[name]
                    away = root.with_name("away")
                    with self.between_slices(lambda: root.rename(away), hold):
                        self.refused(str(root), *(() if hold == 1 else ("is gone",)))
                    away.rename(root)
                    self.finish()
                self.tearDown()
                self.setUp()

    def test_a_root_replaced_by_an_empty_directory_stops_the_run(self):
        # What a mount that is lost leaves: the directory it was mounted on.
        for hold in (1, 2, 3, 4, "resume"):
            for name in ("dispatch/jobs", "jobs", "results"):
                with self.subTest(hold=hold, root=name):
                    root = {"dispatch/jobs": self.dispatch / "dispatch/jobs", "jobs": self.handoff / "jobs",
                            "results": self.results}[name]
                    away = root.with_name("away")

                    def lose():
                        root.rename(away)
                        root.mkdir()

                    if hold == "resume":
                        with mock.patch.object(archive, "move", side_effect=archive.Refused("injected")):
                            self.assertEqual(run(self.argv(*self.APPLY))[0], 1)
                        lose()
                        self.refused(str(root), "another directory")
                        self.refused(str(root), "another directory", argv=BridgeTests.argv(self, *self.APPLY))
                    else:
                        with self.between_slices(lose, hold):
                            self.refused(str(root), *(() if hold == 1 else ("another directory",)))
                    root.rmdir()
                    away.rename(root)
                    self.finish()
                self.tearDown()
                self.setUp()

    def test_an_archive_that_goes_between_slices_gets_no_receipt(self):
        # In the empty directory a lost mount leaves, a receipt would stand without the files.
        for hold in (1, 2, 3, 4):
            for left in (False, True):
                with self.subTest(hold=hold, directory_left=left):
                    away = self.batch.with_name("away")

                    def lose():
                        self.batch.rename(away)
                        if left:
                            self.batch.mkdir()

                    with self.between_slices(lose, hold):
                        self.refused(str(self.batch), "is the archive's mount missing")
                    self.assertEqual(list(self.batch.rglob("*")) if left else self.batch.exists(), [] if left else False)
                    if left:
                        self.batch.rmdir()
                    away.rename(self.batch)
                    self.assertFalse((self.batch / "receipts/bridge.json").exists())
                    self.finish()
                self.tearDown()
                self.setUp()

    def test_a_hand_off_that_was_empty_from_the_start_is_not_believed(self):
        # Job 6 stays, so the hand-off has its objects.
        shutil.rmtree(self.dispatch / "dispatch/jobs" / job_id(6))
        self.refused("dispatch/jobs is empty")
        self.assertFalse((self.batch / "bridge-plan.json").exists())
        (self.dispatch / "dispatch/jobs/.empty").touch()  # someone looked
        self.finish()

    def test_a_plan_without_its_roots_gets_them_when_it_is_resumed(self):
        with mock.patch.object(archive, "move", side_effect=archive.Refused("injected")):
            self.assertEqual(run(self.argv(*self.APPLY))[0], 1)
            path = self.batch / "bridge-plan.json"
            plan = json.loads(path.read_text())
            roots = plan.pop("roots")
            self.assertEqual(set(roots), {str(self.handoff / "jobs"), str(self.results),
                                          str(self.dispatch / "dispatch/jobs")})
            path.write_text(json.dumps(plan))
            self.assertEqual(run(self.argv(*self.APPLY))[0], 1)
        self.assertEqual(json.loads(path.read_text())["roots"], roots)
        self.finish()

    def test_a_file_on_another_device_is_not_the_one_that_was_read(self):
        # Another file system can have a file with the same inode, size and time.
        real, page = archive.mark_of, self.handoff / "jobs" / job_id(1) / "page"
        planned = []

        def mark(path):
            found = real(path)
            return (found[0] + 1, *found[1:]) if planned and path == page else found

        with mock.patch.object(archive, "mark_of", mark), self.between_slices(lambda: planned.append(1), 1):
            self.refused("nothing was moved, run the step again", str(page))
        self.assertFalse((self.batch / "bridge-plan.json").exists())

    def test_an_output_that_was_not_planned_stops_every_slice(self):
        for hold in (1, 2, 3, 4):
            for name in (f"usnm_{job_id(5)}_no_output_files", f"usnm_ocrb_{self.bundle_x}_error"):
                with self.subTest(hold=hold, name=name):
                    output, journals = self.results / "0" / name, tree(self.handoff)
                    with self.between_slices(lambda: output.write_text("late"), hold):
                        self.refused(name, "nothing was moved, run the step again" if hold == 1
                                     else "stop and reconcile")
                    self.assertEqual(output.read_text(), "late")
                    if hold == 1:
                        # Planned again, it is one of the batch's files.
                        code, receipt, errors = run(self.argv(*self.APPLY))
                        self.assertEqual((code, receipt["spool"]["files"]), (0, 7), errors)
                        self.assertEqual((self.batch / "spool/0" / name).read_text(), "late")
                    else:
                        if hold == 2:
                            self.assertEqual(journals, tree(self.handoff))
                        self.refused(name, "stop and reconcile")
                        self.refused(name, "stop and reconcile", argv=super().argv(*self.APPLY))
                        output.rename(Path(self.tmp.name) / name)  # looked at, and kept elsewhere
                        self.finish()
                self.tearDown()
                self.setUp()

    def test_a_late_output_of_another_job_or_a_bundle_in_use_stops_nothing(self):
        names = [f"usnm_{job_id(6)}_error", f"usnm_ocrb_{self.bundle_y}_error"]
        with self.between_slices(lambda: [(self.results / "0" / name).write_text("late") for name in names], 2):
            self.finish()
        self.assertTrue(all((self.results / "0" / name).exists() for name in names))

    def test_a_file_written_again_while_the_archive_is_read_stops_the_receipt(self):
        real = archive.archived_entries
        for name in ("journal", "output", "export"):
            with self.subTest(back=name):
                def back():
                    if name == "journal":
                        self.put_back(self.handoff / "jobs" / job_id(1) / "record.json")
                    elif name == "output":
                        self.put_back(self.results / "0" / f"usnm_ocrb_{self.bundle_x}__file_texts")
                    else:
                        self.export_again(1)

                def entries(root):
                    found = real(root)
                    if root.name == "spool":
                        back()
                    return found

                with mock.patch.object(archive, "archived_entries", entries):
                    self.refused("stop and reconcile")
                self.refused("stop and reconcile")
            self.tearDown()
            self.setUp()

    def test_an_output_written_again_between_slices_keeps_the_journals_too(self):
        output = self.results / "0" / f"usnm_ocrb_{self.bundle_x}__file_texts"

        def again():
            data = output.read_bytes()
            output.unlink()
            output.write_bytes(data)
            os.utime(output, ns=(1, 1))

        before = tree(self.handoff)
        with self.between_slices(again, 2):
            self.refused(output.name, "stop and reconcile")
        self.assertEqual(before, tree(self.handoff))

    def test_a_stop_ends_the_slice_after_the_items_under_way(self):
        seen, begun = [], threading.Event()

        def item(name, _turn):
            seen.append(name)
            begun.set()
            time.sleep(0.2)

        def stopped(_futures):
            begun.wait(5)
            raise KeyboardInterrupt

        with mock.patch.object(archive, "FILE_WORKERS", 1), \
                mock.patch.object(archive.concurrent.futures, "as_completed", stopped):
            self.assertRaises(KeyboardInterrupt, archive.in_slices, contextlib.nullcontext, lambda: None, item,
                              list(range(20)), 20, 0)
        self.assertEqual(seen, [0])

    def test_the_locks_are_let_go_before_every_slice(self):
        events, real = [], archive.flocked

        @contextlib.contextmanager
        def flocked(paths, *args, **kwargs):
            with real(paths, *args, **kwargs):
                if kwargs.get("step") == "bridge":
                    events.append("hold")
                yield

        with mock.patch.object(archive, "flocked", flocked), \
                mock.patch.object(archive.time, "sleep", lambda secs: events.append(math.ceil(secs))):
            code, _, errors = run(self.argv(*self.APPLY, "--slice-gap-secs", "7"))
        self.assertEqual(code, 0, errors)
        # The plan's check, the journals, the outputs, the last check before the receipt.
        self.assertEqual(events, ["hold", 7, "hold", 7, "hold", 7, "hold"])

    def test_a_file_rewritten_with_the_same_size_while_planning_moves_nothing(self):
        for path in (self.handoff / "jobs" / job_id(1) / "page", self.handoff / "jobs" / job_id(2) / "record.json",
                     self.results / "0" / f"usnm_ocrb_{self.bundle_x}__file_texts"):
            with self.subTest(path=path.name):
                data = path.read_bytes()

                def rewrite():
                    path.write_bytes(data[::-1])
                    os.utime(path, ns=(1, 1))
                    if path.name == "record.json":  # still a journal
                        path.write_bytes(data)
                        os.utime(path, ns=(1, 1))

                with self.while_planning(rewrite):
                    self.refused("nothing was moved")
                self.assertFalse((self.batch / "bridge-plan.json").exists())
                path.write_bytes(data)
        self.finish()  # planned again

    def test_a_slice_starts_no_item_after_its_deadline(self):
        clock, holds, done = [0.0], [], []

        @contextlib.contextmanager
        def hold():
            started = clock[0]
            yield
            holds.append(clock[0] - started)

        def item(name, _turn):
            clock[0] += 5
            done.append(name)

        with mock.patch.object(archive.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(archive.time, "sleep"), mock.patch.object(archive, "FILE_WORKERS", 1):
            archive.in_slices(hold, lambda: None, item, list(range(16)), 20, 5)
        self.assertEqual((holds, done), ([20.0] * 4, list(range(16))))

    def test_a_long_check_leaves_half_a_slice_for_the_items(self):
        clock, done, checks = [0.0], [], []

        def check():
            clock[0] += 100
            checks.append(len(done))

        def item(name, _turn):
            clock[0] += 5
            done.append(name)

        with mock.patch.object(archive.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(archive.time, "sleep"), mock.patch.object(archive, "FILE_WORKERS", 1):
            archive.in_slices(contextlib.nullcontext, check, item, [1, 2, 3, 4], 20, 5)
        self.assertEqual((done, checks), ([1, 2, 3, 4], [0, 2]))

    def test_a_long_check_leaves_time_for_reads_of_the_kept_store(self):
        clock, reads, checks = [0.0], [], []

        def check():
            clock[0] += 100
            checks.append(len(reads))

        def item(name, turn):
            if not turn.may_read(10):
                return False
            clock[0] += 3
            reads.append(name)

        with mock.patch.object(archive.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(archive.time, "sleep"), mock.patch.object(archive, "FILE_WORKERS", 1):
            archive.in_slices(contextlib.nullcontext, check, item, list(range(8)), 20, 5, reserve_secs=10)
        # Reads start in the first half of the 20 seconds, at 0, 3, 6 and 9.
        self.assertEqual((reads, checks), (list(range(8)), [0, 4]))

    def test_the_look_ahead_without_a_journal_root_leaves_it_to_the_check(self):
        with tempfile.TemporaryDirectory() as directory:
            guard = archive.BatchGuard({"jobs": {}}, Path(directory) / "gone", Path(directory) / "results")
            plan = {"jobs": {}, "spool": [], "drained_bundles": [], "marks": {"jobs": {}, "spool": {}}}
            guard.look_ahead(plan)
            self.assertEqual(guard.seen, {})

    def test_the_look_ahead_runs_without_the_locks_and_in_the_gap(self):
        clock, held, seen, slept = [0.0], [False], [], []

        @contextlib.contextmanager
        def hold():
            held[0] = True
            yield
            held[0] = False

        def ahead():
            seen.append(held[0])
            clock[0] += 3 if len(seen) == 1 else 30

        with mock.patch.object(archive.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(archive.time, "sleep", slept.append), mock.patch.object(archive, "FILE_WORKERS", 1):
            archive.in_slices(hold, lambda: None, lambda _item, _turn: None, [1, 2], 0, 5, ahead)
        self.assertEqual((seen, slept), ([False, False], [2.0, 0]))

    def test_the_look_ahead_leaves_a_refusal_to_the_check(self):
        with tempfile.TemporaryDirectory() as directory:
            handoff, results = Path(directory) / "handoff", Path(directory) / "results"
            for path in (handoff / "jobs", results):
                path.mkdir(parents=True)
            for n in range(5):
                (handoff / "jobs" / job_id(n)).mkdir()
                (handoff / "jobs" / job_id(n) / "record.json").write_text("{}")
            guard = archive.BatchGuard({"jobs": {}}, handoff, results)
            plan = {"jobs": {}, "spool": [], "drained_bundles": [], "marks": {"jobs": {}, "spool": {}}}
            with mock.patch.object(archive, "bundle_refs", lambda record: set()), \
                    mock.patch.object(archive, "server_record", lambda path: {}), \
                    mock.patch.object(archive, "LOOK_PART", 2), \
                    mock.patch.object(guard, "as_planned", side_effect=archive.Refused("changed")), \
                    mock.patch.object(guard, "unplanned_outputs", side_effect=archive.Refused("another")):
                guard.look_ahead(plan)
                ahead = guard.seen
                guard.look()
            self.assertEqual(set(ahead), {job_id(n) for n in range(5)})
            self.assertEqual(guard.seen, ahead)

    def test_a_check_as_long_as_the_slice_still_lets_one_item_go(self):
        clock, seen = [0.0], []

        def check():
            clock[0] += 100

        with mock.patch.object(archive.time, "monotonic", lambda: clock[0]), mock.patch.object(archive.time, "sleep"):
            archive.in_slices(contextlib.nullcontext, check, lambda item, turn: seen.append(item), [1, 2], 0, 5)
        self.assertEqual((seen, clock[0]), ([1, 2], 200.0))

    def test_an_item_put_off_is_done_in_a_later_slice(self):
        seen, checks = [], []

        def item(name, _turn):
            seen.append(name)
            return len(seen) > 1

        with mock.patch.object(archive, "FILE_WORKERS", 1):
            archive.in_slices(contextlib.nullcontext, lambda: checks.append(1), item, ["a", "b"], 20, 0)
        self.assertEqual((seen, len(checks)), (["a", "a", "b"], 2))

    def kept_reads(self, slice_secs):
        """The time limit of each read and the length of each lock hold, for four reads of 8 seconds,
        one after another."""
        clock, reads, holds = [1000.0], [], []
        real = archive.flocked

        @contextlib.contextmanager
        def flocked(paths, *args, **kwargs):
            with real(paths, *args, **kwargs):
                started = clock[0]
                yield
                if kwargs.get("step") == "bridge":
                    holds.append(clock[0] - started)

        def leave(source, target, entry, record, store, left_out):
            reads.append(store.read_secs)
            clock[0] += 8
            return False

        with mock.patch.object(archive, "flocked", flocked), mock.patch.object(archive, "leave_kept", leave), \
                mock.patch.object(archive, "KEPT_READERS", 1), \
                mock.patch.object(archive.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(archive.time, "sleep"):
            code, _, errors = run(self.leave("--slice-secs", str(slice_secs), *self.APPLY))
        self.assertEqual(code, 0, errors)
        return reads, holds

    def test_kept_reads_end_by_the_slices_deadline(self):
        # A third read in the same slice would end after it.
        reads, holds = self.kept_reads(20)
        self.assertEqual(reads, [10] * 4)
        self.assertEqual(max(holds), 16)
        self.assertEqual(self.archived_pages(), [1, 2, 3, 5])

    def test_a_long_slice_keeps_only_a_short_reserve_for_a_read(self):
        # All four fit in one slice.
        reads, holds = self.kept_reads(60)
        self.assertEqual(reads, [15] * 4)
        self.assertEqual(max(holds), 32)
        self.assertEqual(self.archived_pages(), [1, 2, 3, 5])

    def test_the_reserve_for_a_read_is_not_half_of_a_long_slice(self):
        # The fourth read starts 24 seconds in: 16 are left, and a reserve of half the slice asks for 20.
        reads, holds = self.kept_reads(40)
        self.assertEqual(reads, [15] * 4)
        self.assertEqual(max(holds), 32)
        self.assertEqual(self.archived_pages(), [1, 2, 3, 5])

    def test_jobs_that_waited_for_a_read_past_the_deadline_wait_for_the_next_slice(self):
        # The first read takes more than the slice and stops the kept store, with the other jobs waiting.
        clock, started, late, calls = [1000.0], [0.0], [], []
        real = archive.flocked

        @contextlib.contextmanager
        def flocked(paths, *args, **kwargs):
            with real(paths, *args, **kwargs):
                started[0] = clock[0]
                yield

        def leave(source, target, entry, record, store, left_out):
            late.append(clock[0] - started[0] >= 20)
            calls.append(entry["path"])
            if len(calls) == 1:
                threading.Event().wait(0.3)  # until the other workers wait too
                clock[0] += 25
                store.stopped = "injected"
            return False

        with mock.patch.object(archive, "flocked", flocked), mock.patch.object(archive, "leave_kept", leave), \
                mock.patch.object(archive, "KEPT_READERS", 1), \
                mock.patch.object(archive.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(archive.time, "sleep"):
            code, _, errors = run(self.leave("--slice-secs", "20", *self.APPLY))
        self.assertEqual(code, 0, errors)
        self.assertEqual(late, [False] * 4)
        self.assertEqual(self.archived_pages(), [1, 2, 3, 5])

    def test_several_pages_are_compared_at_a_time(self):
        for number in (1, 2, 3, 5):
            self.keep(number)
        together, children = threading.Barrier(4, timeout=20), []
        real = subprocess.Popen

        def start(command, *args, **kwargs):
            if "kept-reader" in command:
                together.wait()  # breaks, and stops the store, unless four questions are open at once
                children.append(command)
            return real(command, *args, **kwargs)

        with mock.patch.object(archive.subprocess, "Popen", start):
            code, receipt, errors = run(self.leave(*self.APPLY))
        self.assertEqual(code, 0, errors)
        self.assertIsNone(receipt["left_out_pages"]["stopped"])
        self.assertEqual((self.archived_pages(), len(children)), ([], 4))
        lines = [json.loads(line) for line in (self.batch / "bridge-left-out.jsonl").read_text().splitlines()]
        self.assertEqual((len(lines), len({line["path"] for line in lines})), (4, 4))

    def test_no_more_pages_are_compared_at_a_time_than_there_are_readers(self):
        guard, open_now, most, second = threading.Lock(), [0], [0], threading.Event()

        def leave(*_args):
            with guard:
                open_now[0] += 1
                most[0] = max(most[0], open_now[0])
                if open_now[0] == 2:
                    second.set()
            second.wait(20)
            threading.Event().wait(0.1)  # time for a third, which must not come
            with guard:
                open_now[0] -= 1
            return False

        with mock.patch.object(archive, "KEPT_READERS", 2), mock.patch.object(archive, "leave_kept", leave):
            code, _, errors = run(self.leave(*self.APPLY))
        self.assertEqual((code, most[0]), (0, 2), errors)

    def test_the_slice_is_bounded(self):
        for bad in ("0", str(archive.MAX_SLICE_SECS + 1)):
            with self.assertRaises(argparse.ArgumentTypeError):
                archive.slice_length(bad)


def setUpModule():
    # No lock telemetry to this machine's journal from the other tests.
    patcher = mock.patch.dict(os.environ, {"USNM_BOINC_LOCK_TELEMETRY": "0"})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class LockWaitTests(unittest.TestCase):
    """The bridge step waits for a lock another step holds, then takes all of them (#835)."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.locks = [Path(tmp.name) / "step.lock", Path(tmp.name) / "handoff.lock"]
        self.lock_log = Path(tmp.name) / "locks.jsonl"
        env = mock.patch.dict(os.environ, {"USNM_BOINC_LOCK_TELEMETRY": "1",
                                           "USNM_BOINC_LOCK_LOG": str(self.lock_log)})
        env.start()
        self.addCleanup(env.stop)
        retry = mock.patch.object(archive, "LOCK_RETRY_SECS", 0.05)
        retry.start()
        self.addCleanup(retry.stop)

    def hold(self, path):
        handle = open(path, "a")
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return handle

    def let_go_once_waited_for(self, held, secs):
        """Lets go of `held` `secs` after the step reports that it waits for it. A timer started before
        the step would run while a busy machine is still getting the step to its first try."""
        self.addCleanup(held.close)
        real = archive.progress

        def progress(message):
            real(message)
            threading.Timer(secs, held.close).start()

        return mock.patch.object(archive, "progress", progress)

    def test_wait_minutes_must_not_be_negative(self):
        self.assertEqual(archive.minutes("0"), 0)
        with self.assertRaisesRegex(argparse.ArgumentTypeError, "negative"):
            archive.minutes("-1")

    def test_refuses_at_once_without_a_wait(self):
        held = self.hold(self.locks[1])
        self.addCleanup(held.close)
        with self.assertRaisesRegex(archive.Refused, "handoff.lock is locked"):
            with archive.flocked(self.locks):
                self.fail("took a held lock")

    def test_waits_for_a_held_lock_and_holds_none_meanwhile(self):
        held = self.hold(self.locks[1])
        seen = []

        def release():
            time.sleep(0.2)
            # The waiting step must not sit on the first lock while it waits for the second. A try
            # holds it for an instant, so a probe that lands in one is retried.
            with open(self.locks[0], "a") as probe:
                for _ in range(20):
                    try:
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        time.sleep(0.01)
                        continue
                    fcntl.flock(probe, fcntl.LOCK_UN)
                    seen.append("free")
                    break
                else:
                    seen.append("held")
            held.close()

        thread = threading.Thread(target=release)
        thread.start()
        with archive.flocked(self.locks, wait_secs=5):
            for path in self.locks:
                with open(path, "a") as other, self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        thread.join()
        self.assertEqual(seen, ["free"])

    def lock_events(self):
        if not self.lock_log.exists():
            return []
        return [json.loads(line) for line in self.lock_log.read_text().splitlines()]

    def test_lock_telemetry_logs_the_wait_and_the_hold(self):
        # Host locking design, stage 0: each lock's wait and hold, never on stdout.
        held = self.hold(self.locks[1])
        with self.let_go_once_waited_for(held, 0.2), archive.flocked(self.locks, wait_secs=5):
            time.sleep(0.1)
        events = self.lock_events()
        phases = [(e["phase"], e["lock"]) for e in events]
        # Each try that found handoff.lock held took step.lock and let it go: both are logged.
        retries = phases[:-4]
        self.assertTrue(retries)
        self.assertEqual(retries, [("acquired", "step.lock"), ("released", "step.lock")] * (len(retries) // 2))
        self.assertEqual(phases[-4:], [("acquired", "step.lock"), ("acquired", "handoff.lock"),
                                       ("released", "step.lock"), ("released", "handoff.lock")])
        # The wait is the held lock's, not the free one's.
        self.assertLess(events[-4]["secs"], 0.1)
        self.assertGreaterEqual(events[-3]["secs"], 0.2)
        self.assertGreaterEqual(events[-2]["secs"], 0.1)
        self.assertEqual({(e["event"], e["mode"], e["target"], e["step"]) for e in events},
                         {("boinc_lock", "exclusive", "archive", "archive")})
        # A refusal is logged; a sink that can't be written, or telemetry off, changes nothing.
        self.lock_log.unlink()
        held = self.hold(self.locks[0])
        self.addCleanup(held.close)
        with self.assertRaises(archive.Refused):
            with archive.flocked(self.locks):
                self.fail("took a held lock")
        self.assertEqual([(e["phase"], e["lock"]) for e in self.lock_events()], [("refused", "step.lock")])
        # A caller names its step and plan.
        held.close()
        self.lock_log.unlink()
        with archive.flocked(self.locks, step="bridge", plan="main"):
            pass
        self.assertEqual({(e["step"], e["plan"]) for e in self.lock_events()}, {("bridge", "main")})
        self.lock_log.unlink()
        for extra in ({"USNM_BOINC_LOCK_TELEMETRY": "0"},
                      {"USNM_BOINC_LOCK_LOG": str(self.lock_log.parent / "missing" / "locks.jsonl")}):
            with self.subTest(extra=extra), mock.patch.dict(os.environ, extra):
                self.lock_log.unlink(missing_ok=True)
                with archive.flocked(self.locks):
                    pass
                self.assertEqual(self.lock_events(), [])

    def test_refuses_when_the_wait_runs_out(self):
        held = self.hold(self.locks[0])
        self.addCleanup(held.close)
        started = time.monotonic()
        with self.assertRaisesRegex(archive.Refused, "step.lock is locked"):
            with archive.flocked(self.locks, wait_secs=0.3):
                self.fail("took a held lock")
        self.assertGreaterEqual(time.monotonic() - started, 0.3)

    def test_waits_for_the_hand_off_lock_at_its_gate(self):
        # Shared steps that overlap for ever, each taking the locks as onprem-step.sh does (gate,
        # hand-off lock, gate let go), must not starve the exclusive taker.
        lock = self.locks[0].parent / "usnm-boinc-handoff.lock"
        gate = lock.with_name(lock.name + ".gate")
        done = threading.Event()

        def shared():
            while not done.is_set():
                with open(gate, "a") as turnstile:
                    fcntl.flock(turnstile, fcntl.LOCK_EX)
                    handle = open(lock, "a")
                    fcntl.flock(handle, fcntl.LOCK_SH)
                time.sleep(0.3)
                handle.close()

        threads = [threading.Thread(target=shared) for _ in range(3)]
        for thread in threads:
            thread.start()
            time.sleep(0.1)
        try:
            with archive.flocked([self.locks[0], lock], wait_secs=5, gated=True):
                probe = self.hold(self.locks[1])  # another lock is free
                probe.close()
        finally:
            done.set()
            for thread in threads:
                thread.join()
        phases = [(event["phase"], event["lock"]) for event in self.lock_events()]
        # The gate first, let go once the locks behind it are held.
        self.assertEqual(phases, [("acquired", gate.name), ("acquired", lock.name), ("acquired", "step.lock"),
                                  ("released", gate.name), ("released", lock.name), ("released", "step.lock")])

    def test_the_gate_is_free_while_another_lock_is_waited_for(self):
        lock = self.locks[0].parent / "usnm-boinc-handoff.lock"
        held = self.hold(self.locks[0])
        self.addCleanup(held.close)
        real, waits = archive.queued_lock, []

        def queued(path, secs):
            for free in (lock.with_name(lock.name + ".gate"), lock):
                self.hold(free).close()
            waits.append(path)
            return real(path, secs)

        with mock.patch.object(archive, "queued_lock", queued), \
                self.assertRaisesRegex(archive.Refused, "step.lock is locked"):
            with archive.flocked([self.locks[0], lock], wait_secs=0.2, gated=True):
                self.fail("took a held lock")
        self.assertEqual(set(waits), {self.locks[0]})

    def lock_waiters(self, path):
        """How many opens of `path` the kernel has queued for its lock.

        The kernel hands out /proc/locks a part at a time, so a lock that another process takes or
        lets go during a read can hide lines or repeat them. But it writes a lock and those queued
        for it together, under one number: count within a number, and read again if none is there."""
        inode = f":{path.stat().st_ino}"
        for _ in range(20):
            queued = {}
            with open("/proc/locks") as locks:
                for line in locks:
                    number, *fields = line.split()
                    waits = fields[0] == "->"
                    if fields[5 if waits else 4].endswith(inode):
                        queued[number] = queued.get(number, 0) + waits
            if queued:
                return max(queued.values())
        return 0  # nobody holds it

    @unittest.skipUnless(os.path.exists("/proc/locks"), "needs /proc/locks")
    def test_steps_that_queue_one_after_another_do_not_keep_it_waiting(self):
        # Two steps that take the step lock in turn, each queued before the other lets go: the lock
        # is never free for a try that doesn't queue.
        lock = self.locks[0].parent / "usnm-boinc-handoff.lock"
        done = threading.Event()
        held = self.hold(self.locks[0])
        turns = []

        def step():
            while not done.is_set():
                with open(self.locks[0], "a") as handle:
                    fcntl.flock(handle, fcntl.LOCK_EX)
                    turns.append(time.monotonic())
                    # Lets go only once another taker is queued, so no try finds the lock free.
                    until = time.monotonic() + 2
                    while not done.is_set() and time.monotonic() < until and not self.lock_waiters(self.locks[0]):
                        time.sleep(0.01)
                    time.sleep(0.05)

        def let_go():
            # Once both steps and the bridge step are queued behind the first holder. The bridge step
            # queues from a process of its own, which a busy machine can take seconds to start, so
            # this limit only ends a wait that would never succeed.
            until = time.monotonic() + 60
            while (waiting := self.lock_waiters(self.locks[0])) < 3 and time.monotonic() < until:
                time.sleep(0.01)
            queued.append(waiting)
            held.close()

        queued = []
        threads = [threading.Thread(target=step) for _ in range(2)]
        try:
            for thread in threads:
                thread.start()
            until = time.monotonic() + 5
            while self.lock_waiters(self.locks[0]) < 2:
                self.assertLess(time.monotonic(), until, "the steps never queued")
                time.sleep(0.01)
            threads.append(threading.Thread(target=let_go))
            threads[-1].start()
            with archive.flocked([self.locks[0], lock], wait_secs=120, gated=True):
                for path in (self.locks[0], lock):
                    with open(path, "a") as other, self.assertRaises(BlockingIOError):
                        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                got = len(turns)
        finally:
            done.set()
            held.close()  # a step still queued behind it would never end
            for thread in threads:
                if thread.ident:
                    thread.join()
        self.assertEqual(queued, [3])  # the bridge step queued behind both
        self.assertGreaterEqual(got, 2)  # and they handed the lock on while it waited
        self.hold(self.locks[0]).close()  # let go
        phases = [(event["phase"], event["lock"]) for event in self.lock_events()]
        self.assertEqual(phases[-6:], [("acquired", "step.lock"), ("acquired", lock.name + ".gate"),
                                       ("acquired", lock.name), ("released", lock.name + ".gate"),
                                       ("released", "step.lock"), ("released", lock.name)])

    def test_a_queued_lock_is_let_go_when_the_gate_is_held(self):
        lock = self.locks[0].parent / "usnm-boinc-handoff.lock"
        gate = lock.with_name(lock.name + ".gate")
        held = self.hold(self.locks[0])
        real, seen = archive.queued_lock, []

        def queued(path, secs):
            held.close()
            handle = real(path, secs)
            seen.append(self.hold(gate))  # another step comes to the gate meanwhile
            return handle

        real_sleep = time.sleep

        def sleep(secs):
            self.hold(self.locks[0]).close()  # nothing but the gate is waited for
            seen[0].close()
            real_sleep(min(secs, 0.02))

        with mock.patch.object(archive, "queued_lock", queued), mock.patch.object(archive.time, "sleep", sleep):
            with archive.flocked([self.locks[0], lock], wait_secs=5, gated=True):
                pass
        self.assertEqual(len(seen), 1)
        # The second time it is free: the first wait isn't counted again.
        waits = [event["secs"] for event in self.lock_events()
                 if (event["phase"], event["lock"]) == ("acquired", "step.lock")]
        self.assertEqual(len(waits), 2)
        self.assertEqual(waits[1], 0)

    def test_no_other_lock_is_touched_while_the_hand_off_lock_or_its_gate_is_held(self):
        lock = self.locks[0].parent / "usnm-boinc-handoff.lock"
        gate = lock.with_name(lock.name + ".gate")
        for busy, phases in ((gate, [("refused", gate.name)]),
                             (lock, [("acquired", gate.name), ("refused", lock.name), ("released", gate.name)])):
            with self.subTest(busy=busy.name):
                self.lock_log.unlink(missing_ok=True)
                held = self.hold(busy)
                real, tries = archive.try_lock, []

                def try_lock(path, tries=tries, real=real):
                    tries.append(path)
                    return real(path)

                with mock.patch.object(archive, "GATE_RETRY_SECS", 0.02), \
                        mock.patch.object(archive, "try_lock", try_lock), \
                        self.assertRaisesRegex(archive.Refused, f"{busy.name} is locked"):
                    with archive.flocked([self.locks[0], lock, self.locks[1]], wait_secs=0.2, gated=True):
                        self.fail("took a held lock")
                held.close()
                self.assertGreater(tries.count(busy), 2)
                self.assertEqual(set(tries), {gate, busy})
                self.assertEqual([(event["phase"], event["lock"]) for event in self.lock_events()], phases)

    def gate_spells(self, wait_secs, patience):
        """Waits for a hand-off lock that stays held: how often the gate was taken, and for how long
        the last time."""
        lock = self.locks[0].parent / "usnm-boinc-handoff.lock"
        held = self.hold(lock)
        self.addCleanup(held.close)
        with mock.patch.multiple(archive, GATE_RETRY_SECS=0.02, GATE_HOLD_SECS=0.1, GATE_OPEN_SECS=0.1,
                                 GATE_PATIENCE_SECS=patience), \
                self.assertRaisesRegex(archive.Refused, "handoff.lock is locked"):
            with archive.flocked([lock], wait_secs=wait_secs, gated=True):
                self.fail("took a held lock")
        events = [event for event in self.lock_events() if event["lock"] == lock.name + ".gate"]
        return [event["phase"] for event in events].count("acquired"), events[-1]

    def test_the_gate_is_opened_now_and_then_during_a_long_wait(self):
        # A shared step gets in while a long one keeps the exclusive taker waiting.
        lock = self.locks[0].parent / "usnm-boinc-handoff.lock"
        gate = lock.with_name(lock.name + ".gate")
        long_step = open(lock, "a")
        fcntl.flock(long_step, fcntl.LOCK_SH)
        got_in = []
        at_gate = threading.Event()
        real = archive.lock_event

        def lock_event(phase, path, *rest):
            real(phase, path, *rest)
            if (phase, path.name) == ("acquired", gate.name):
                at_gate.set()

        def shared():
            at_gate.wait(5)
            with open(gate, "a") as turnstile, open(lock, "a") as handle:
                fcntl.flock(turnstile, fcntl.LOCK_EX)
                fcntl.flock(handle, fcntl.LOCK_SH)
                got_in.append(time.monotonic())
            long_step.close()

        thread = threading.Thread(target=shared)
        with mock.patch.multiple(archive, GATE_RETRY_SECS=0.02, GATE_HOLD_SECS=0.2, GATE_OPEN_SECS=0.2,
                                 lock_event=lock_event):
            thread.start()
            try:
                with archive.flocked([lock], wait_secs=5, gated=True):
                    taken = time.monotonic()
            finally:
                thread.join()
        self.assertEqual(len(got_in), 1)
        self.assertLess(got_in[0], taken)

    def test_the_gate_is_kept_once_patience_runs_out(self):
        spells, last = self.gate_spells(wait_secs=1.5, patience=0.3)
        self.assertGreaterEqual(spells, 2)
        self.assertLessEqual(spells, 3)
        self.assertGreater(last["secs"], 0.8)

    def test_patience_is_half_of_a_short_wait(self):
        _, last = self.gate_spells(wait_secs=1.2, patience=600)
        self.assertGreater(last["secs"], 0.4)

    def test_the_gate_is_queued_for_once_patience_runs_out(self):
        # Retries far apart would miss the moment it is let go; the queue doesn't.
        lock = self.locks[0].parent / "usnm-boinc-handoff.lock"
        held = self.hold(lock.with_name(lock.name + ".gate"))
        real, queued = archive.queued_lock, []

        def queued_lock(path, wait_secs):
            queued.append(path.name)
            threading.Timer(0.1, held.close).start()
            return real(path, wait_secs)

        with mock.patch.multiple(archive, GATE_PATIENCE_SECS=0, queued_lock=queued_lock):
            with archive.flocked([lock], wait_secs=5, gated=True):
                pass
        self.assertEqual(queued, [lock.name + ".gate"])
        self.assertEqual([(event["phase"], event["lock"]) for event in self.lock_events()],
                         [("acquired", lock.name + ".gate"), ("acquired", lock.name),
                          ("released", lock.name + ".gate"), ("released", lock.name)])

    def test_a_held_gate_is_waited_for_within_the_deadline(self):
        lock = self.locks[0].parent / "usnm-boinc-handoff.lock"
        held = self.hold(lock.with_name(lock.name + ".gate"))
        self.addCleanup(held.close)
        with self.assertRaisesRegex(archive.Refused, "handoff.lock.gate is locked"):
            with archive.flocked([lock], wait_secs=0.2, gated=True):
                self.fail("passed a held gate")

    def bridge_locks(self, *extra):
        handoff = self.locks[0].parent / "handoff"
        handoff.mkdir(exist_ok=True)
        (handoff / ".lock").touch()  # as the bridge left it
        argv = ["bridge-locks", "--handoff-dir", str(handoff), *extra]
        for path in self.locks:
            argv += ["--lock-file", str(path)]
        return run(argv)

    def test_bridge_locks_waits_and_then_holds_nothing(self):
        # #2118: the controller host asks before it pauses; the answer leaves every lock free.
        held = self.hold(self.locks[1])
        with self.let_go_once_waited_for(held, 0.2):
            status, receipt, _ = self.bridge_locks("--lock-wait-mins", "1")
        self.assertEqual(status, 0)
        self.assertEqual((receipt["event"], receipt["free"]), ("boinc_archive_bridge_locks", True))
        self.assertGreaterEqual(receipt["waited_seconds"], 0.2)
        for path in self.locks + [self.locks[0].parent / "handoff/.lock"]:
            self.hold(path).close()
        events = self.lock_events()
        self.assertEqual({e["step"] for e in events}, {"bridge-locks"})
        # The bridge's own lock is waited for as well, last, as the bridge step takes it.
        self.assertEqual([(e["phase"], e["lock"]) for e in events][-6:],
                         [("acquired", "step.lock"), ("acquired", "handoff.lock"), ("acquired", ".lock"),
                          ("released", "step.lock"), ("released", "handoff.lock"), ("released", ".lock")])

    def test_bridge_locks_refuses_when_a_lock_stays_held(self):
        held = self.hold(self.locks[0])
        self.addCleanup(held.close)
        status, out, errors = self.bridge_locks("--lock-wait-mins", "0")
        self.assertEqual(status, 1)
        self.assertIsNone(out)
        failure = errors[-1]
        self.assertEqual((failure["event"], failure["step"], failure["apply"]),
                         ("boinc_archive_failure", "bridge-locks", False))
        self.assertIn("step.lock is locked", failure["error"])

    def test_bridge_locks_needs_the_bridge_to_have_made_its_lock(self):
        handoff = self.locks[0].parent / "handoff"
        handoff.mkdir()
        status, _, errors = run(["bridge-locks", "--handoff-dir", str(handoff),
                                 "--lock-file", str(self.locks[0])])
        self.assertEqual(status, 1)
        self.assertIn("its holder would have created it", errors[-1]["error"])


class FakeMysql:
    """The mysql client over SQLite, with BOINC's two tables as far as the step reads them."""

    db = None
    fail_before = None
    fail_after = None

    def __init__(self, args):
        pass

    def run(self, sql, *, header=False):
        cursor = FakeMysql.db.execute(sql)
        rows = cursor.fetchall()
        lines = ["\t".join(column[0] for column in cursor.description)] if header else []
        lines += ["\t".join("NULL" if value is None else str(value) for value in row) for row in rows]
        return "".join(line + "\n" for line in lines)

    def session(self):
        return FakeSession()


class FakeSession:
    """A session as the client gives it: a failed statement ends it, and ending a session
    without COMMIT rolls back."""

    def query(self, sql):
        if FakeMysql.fail_before and sql.startswith(FakeMysql.fail_before):
            FakeMysql.fail_before = None
            raise archive.Refused("a database statement failed; nothing after it ran")
        lite = sql.replace(" FOR UPDATE", "").replace("ROW_COUNT()", "changes()")
        for statement in lite.split("; "):
            cursor = FakeMysql.db.execute("BEGIN" if statement == "START TRANSACTION" else statement)
        rows = cursor.fetchall() if cursor.description else []
        if FakeMysql.fail_after and sql.startswith(FakeMysql.fail_after):
            FakeMysql.fail_after = None
            raise archive.Refused("the client stopped")
        if not rows:
            return [], []
        return ([column[0] for column in cursor.description],
                [["NULL" if value is None else str(value) for value in row] for row in rows])

    def close(self):
        if FakeMysql.db.in_transaction:
            FakeMysql.db.execute("ROLLBACK")


class DbTests(unittest.TestCase):
    """The BOINC database's rows, after the bridge step."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.batch = Path(self.tmp.name) / "0001"
        db = sqlite3.connect(":memory:", isolation_level=None)
        db.create_function("REGEXP", 2, lambda pattern, value: __import__("re").search(pattern, value) is not None)
        db.executescript(
            "CREATE TABLE workunit (id INTEGER PRIMARY KEY, name TEXT, assimilate_state INT, file_delete_state INT);"
            "CREATE TABLE result (id INTEGER PRIMARY KEY, workunitid INT, server_state INT, file_delete_state INT,"
            " hostid INT);")
        rows = [
            (1, f"usnm_{job_id(1)}", 2, 2), (2, f"usnm_{job_id(2)}", 2, 1),   # 2: input files not deleted yet
            (3, f"usnm_ocrb_{'b' * 64}", 2, 2), (4, f"usnm_{job_id(9)}", 2, 2),  # 9 is not in the batch
            (6, f"usnm_{job_id(7)}", 2, 2),  # 7: a result's output files not deleted yet
        ]
        db.executemany("INSERT INTO workunit VALUES (?, ?, ?, ?)", rows)
        db.executemany("INSERT INTO result VALUES (?, ?, ?, ?, ?)", [
            (10, 1, 5, 2, 7), (11, 1, 5, 2, 8), (12, 2, 5, 2, 7), (13, 3, 5, 2, 7), (14, 4, 5, 2, 7),
            (15, 6, 5, 1, 7)])
        FakeMysql.db, FakeMysql.fail_before, FakeMysql.fail_after = db, None, None
        write_batch(self.batch, [job_id(n) for n in (1, 2, 5, 7)])
        archive.write_json(self.batch / "receipts/bridge.json", {
            "step": "bridge", "complete": True, "manifest_sha256": archive.sha256_file(self.batch / "manifest.json"),
            "workunits": [f"usnm_{job_id(1)}", f"usnm_{job_id(2)}", f"usnm_{job_id(5)}", f"usnm_{job_id(7)}",
                          f"usnm_ocrb_{'b' * 64}"]})
        self.patch = mock.patch.object(archive, "MysqlClient", FakeMysql)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        FakeMysql.db.close()
        self.tmp.cleanup()

    def argv(self, *extra):
        return ["db", "--batch-dir", str(self.batch), "--mysql-defaults-file", "/run/fake.cnf",
                "--database", "usnmocr", *extra]

    def apply(self):
        return run(self.argv("--apply", "--confirm-controller-paused"))

    def rows(self):
        return (FakeMysql.db.execute("SELECT * FROM workunit ORDER BY id").fetchall(),
                FakeMysql.db.execute("SELECT * FROM result ORDER BY id").fetchall())

    def test_dry_run_reads_only(self):
        before = self.rows(), tree(self.batch)
        code, summary, _ = run(self.argv())
        self.assertEqual(code, 0)
        self.assertEqual(before, (self.rows(), tree(self.batch)))
        self.assertEqual((summary["present"], summary["absent"], summary["ready"], summary["deferred"]), (4, 1, 2, 2))
        self.assertEqual(summary["existing_workunits"], 5)

    def test_apply_exports_the_rows_before_deleting_them_and_resumes(self):
        # The second DELETE fails: the first is rolled back with it.
        FakeMysql.fail_before = "DELETE FROM workunit"
        before = self.rows()
        self.assertEqual(self.apply()[0], 1)
        self.assertEqual(before, self.rows())
        exported = (self.batch / "db/chunk-0001-attempt-1/result.tsv").read_text().splitlines()
        self.assertEqual(exported, ["id\tworkunitid\tserver_state\tfile_delete_state\thostid",
                                    "10\t1\t5\t2\t7", "11\t1\t5\t2\t8", "13\t3\t5\t2\t7"])
        code, receipt, _ = self.apply()
        self.assertEqual(code, 0, receipt)
        workunits, results = self.rows()
        # Unfinished file cleanup, of a workunit or of a result, stays for db_purge, as does
        # another job's workunit.
        self.assertEqual([row[0] for row in workunits], [2, 4, 6])
        self.assertEqual([row[0] for row in results], [12, 14, 15])
        self.assertEqual((receipt["deleted_workunits"], receipt["deferred"], receipt["absent"], receipt["vanished"]),
                         (2, 2, 1, 0))
        self.assertEqual((receipt["before"]["existing_workunits"], receipt["after"]["existing_workunits"]), (5, 3))
        # Both attempts' exports are kept; the second is what was deleted.
        self.assertEqual(sorted(receipt["exports"]), [f"chunk-0001-attempt-{n}/{table}.tsv"
                                                      for n in (1, 2) for table in ("result", "workunit")])
        self.assertEqual(archive.exported_ids(self.batch / "db/chunk-0001-attempt-2/workunit.tsv"), {1, 3})

    def test_a_stop_after_commit_resumes_from_its_export(self):
        FakeMysql.fail_after = "COMMIT"
        self.assertEqual(self.apply()[0], 1)
        self.assertEqual([row[0] for row in self.rows()[0]], [2, 4, 6])
        self.assertFalse((self.batch / "db/chunk-0001.json").exists())
        code, receipt, _ = self.apply()
        self.assertEqual(code, 0, receipt)
        self.assertEqual((receipt["deleted_workunits"], receipt["vanished"]), (2, 0))
        self.assertEqual(sorted(receipt["exports"]), ["chunk-0001-attempt-1/result.tsv",
                                                      "chunk-0001-attempt-1/workunit.tsv"])

    def test_rows_are_checked_again_under_their_lock(self):
        FakeMysql.fail_before = "START TRANSACTION"
        self.assertEqual(self.apply()[0], 1)
        self.assertTrue((self.batch / "db-plan.json").exists())
        # BOINC changed a planned row before the step resumed: a result is open again.
        FakeMysql.db.execute("UPDATE result SET server_state = 4 WHERE id = 10")
        code, receipt, _ = self.apply()
        self.assertEqual(code, 0, receipt)
        self.assertEqual([row[0] for row in self.rows()[0]], [1, 2, 4, 6])
        self.assertEqual((receipt["deleted_workunits"], receipt["deferred"]), (1, 3))

    def recheck(self):
        return run(self.argv("--apply", "--confirm-controller-paused", "--recheck-deferred"))

    def test_recheck_deletes_deferred_rows_that_are_now_finished(self):
        self.assertEqual(self.apply()[0], 0)
        first = self.rows()
        self.assertEqual([row[0] for row in first[0]], [2, 4, 6])
        # BOINC's file_deleter finished workunit 2's input files, but not workunit 6's results.
        FakeMysql.db.execute("UPDATE workunit SET file_delete_state = 2 WHERE id = 2")
        code, receipt, _ = self.recheck()
        self.assertEqual(code, 0, receipt)
        workunits, results = self.rows()
        self.assertEqual([row[0] for row in workunits], [4, 6])
        self.assertEqual([row[0] for row in results], [14, 15])
        self.assertEqual((receipt["deleted_workunits"], receipt["deferred"]), (3, 1))
        self.assertEqual(len(receipt["rechecks"]), 1)
        self.assertEqual(receipt["rechecks"][0]["deleted_workunits"], 1)
        self.assertEqual(archive.exported_ids(self.batch / "db/chunk-0001-attempt-2/workunit.tsv"), {2})
        # The first attempt's export is untouched and still listed.
        self.assertEqual(archive.exported_ids(self.batch / "db/chunk-0001-attempt-1/workunit.tsv"), {1, 3})
        self.assertIn("chunk-0001-attempt-1/workunit.tsv", receipt["exports"])
        on_disk = json.loads((self.batch / "receipts/db.json").read_text())
        self.assertEqual(on_disk, {key: receipt[key] for key in on_disk})

    def test_recheck_leaves_rows_that_are_still_deferred(self):
        self.assertEqual(self.apply()[0], 0)
        before = self.rows(), tree(self.batch)
        code, receipt, _ = self.recheck()
        self.assertEqual(code, 0, receipt)
        self.assertEqual(before, (self.rows(), tree(self.batch)))
        self.assertEqual((receipt["deleted_workunits"], receipt["deferred"]), (2, 2))
        self.assertNotIn("rechecks", receipt)

    def test_a_second_recheck_changes_nothing(self):
        self.assertEqual(self.apply()[0], 0)
        FakeMysql.db.execute("UPDATE workunit SET file_delete_state = 2 WHERE id = 2")
        self.assertEqual(self.recheck()[0], 0)
        after = self.rows(), tree(self.batch)
        code, receipt, _ = self.recheck()
        self.assertEqual(code, 0, receipt)
        self.assertEqual(after, (self.rows(), tree(self.batch)))
        self.assertEqual(len(receipt["rechecks"]), 1)

    def test_recheck_never_deletes_a_row_the_receipt_has_as_done(self):
        self.assertEqual(self.apply()[0], 0)
        # A row the step deleted comes back, finished: the re-check does not plan it again,
        # and the step's own check that archived rows are gone refuses.
        FakeMysql.db.execute("INSERT INTO workunit VALUES (1, ?, 2, 2)", (f"usnm_{job_id(1)}",))
        code, _, errors = self.recheck()
        self.assertEqual(code, 1)
        self.assertIn("still in the database", errors[-1]["error"])
        self.assertEqual([row[0] for row in self.rows()[0]], [1, 2, 4, 6])

    def test_recheck_refuses_a_changed_export(self):
        self.assertEqual(self.apply()[0], 0)
        FakeMysql.db.execute("UPDATE workunit SET file_delete_state = 2 WHERE id = 2")
        (self.batch / "db/chunk-0001-attempt-1/workunit.tsv").write_text("damaged\n")
        before = self.rows()
        code, _, errors = self.recheck()
        self.assertEqual(code, 1)
        self.assertIn("missing or changed", errors[-1]["error"])
        self.assertEqual(before, self.rows())
        (self.batch / "db/chunk-0001-attempt-1/workunit.tsv").unlink()
        self.assertEqual(self.recheck()[0], 1)
        self.assertEqual(before, self.rows())

    def test_recheck_with_no_deferred_rows(self):
        FakeMysql.db.execute("UPDATE workunit SET file_delete_state = 2 WHERE id = 2")
        FakeMysql.db.execute("UPDATE result SET file_delete_state = 2 WHERE id = 15")
        self.assertEqual(self.apply()[0], 0)
        self.assertEqual(json.loads((self.batch / "receipts/db.json").read_text())["deferred"], 0)
        before = self.rows(), tree(self.batch)
        code, receipt, _ = self.recheck()
        self.assertEqual(code, 0, receipt)
        self.assertEqual(before, (self.rows(), tree(self.batch)))
        self.assertEqual(receipt["deferred"], 0)

    def test_recheck_needs_a_complete_receipt(self):
        before = self.rows()
        code, _, errors = self.recheck()
        self.assertEqual(code, 1)
        self.assertIn("complete db receipt", errors[-1]["error"])
        self.assertEqual(before, self.rows())
        self.assertFalse((self.batch / "db").exists())

    def test_needs_this_batchs_bridge_step_first(self):
        receipt = json.loads((self.batch / "receipts/bridge.json").read_text())
        receipt["manifest_sha256"] = "0" * 64  # another batch's
        archive.write_json(self.batch / "receipts/bridge.json", receipt)
        before = self.rows()
        code, _, errors = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("this batch's manifest", errors[-1]["error"])
        (self.batch / "receipts/bridge.json").unlink()
        code, _, errors = run(self.argv())
        self.assertEqual(code, 1)
        self.assertIn("bridge.json", errors[-1]["error"])
        self.assertEqual(before, self.rows())


class ReconcileFixture(unittest.TestCase):
    """Two queue-fed plans on one hand-off container (#1685): `queue-feed-10`, draining, whose
    stranded pages collide with the live `queue-feed-12`."""

    DRAINING, LIVE = "queue-feed-10", "queue-feed-12"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.archive_dir = root / "archive"
        self.container = FakeContainer()
        now = time.time()
        self.paths = {}
        for plan in (self.DRAINING, self.LIVE):
            config_path = root / f"{plan}.json"
            config_path.write_text(json.dumps({**config(), "plan": plan}))
            state_dir = root / plan
            state_dir.mkdir()
            (state_dir / "controller.lock").touch()
            self.paths[plan] = (config_path, state_dir)

        def put(number, page, stage, plan, modified=now - DAY, spool=False):
            record = journal(number, page_key(page), stage, plan=plan)
            job = record["job"]["id"]
            self.container.put(f"dispatch/jobs/{job}/record.json", json.dumps(record).encode(), modified)
            self.container.put(f"dispatch/jobs/{job}/request.json", b'{"synthetic": true}', modified)
            if spool:
                self.container.put(f"spool/{job}/usnm_{job}__file_result.json", b"{}", modified)
            return job

        # The draining plan's claimed pages:
        put(1, 1, "failed", self.DRAINING, spool=True)  # dead-lettered on 26 Oct; fed again, see 41
        # page 2: claimed, no journal (a draining tick never exports)
        put(3, 3, "reserved", self.DRAINING)  # exported, never submitted (9 Nov)
        put(4, 4, "reserved", self.DRAINING)  # in the bridge: submitted, not yet collected
        put(5, 5, "published", self.DRAINING, spool=True)
        put(6, 6, "failed", self.DRAINING)  # failed, not dead-lettered yet
        put(7, 7, "failed", self.DRAINING)  # dead-lettered, then retried with another deadline
        self.container.put(f"dispatch/jobs/{job_id(7)}/deadline-retry/{'e' * 64}.json", b"{}", now)
        put(9, 9, "reserved", self.DRAINING, spool=True)  # returned by BOINC, journal not yet moved
        # page 8: claimed, scan cut short at the source; a tick dead-letters it
        # The live plan claimed pages 1 and 3 again and exported page 1.
        put(41, 1, "reserved", self.LIVE)
        put(50, 50, "published", self.LIVE)
        self.container.put("scheduler/controller.lock", b'{"schema_version":1}\n', now - 30 * DAY)
        self.bridge = root / "bridge-jobs.txt"
        self.bridge.write_text("\n".join([job_id(4), job_id(50), "lost+found"]) + "\n")
        draining_claims = {page_key(n): claim(n) for n in (1, 2, 3, 4, 5, 6, 7, 8, 9)}
        draining_claims[page_key(8)]["source_truncated"] = "no EOC marker"
        self.states = {
            self.DRAINING: {
                "claims": draining_claims,
                "selected": {page_key(n): int(now - 20 * DAY) for n in (1, 2, 3, 4, 5, 6, 7, 9)},
                "dead_lettered": {job_id(1): int(now - 15 * DAY), job_id(7): int(now - 15 * DAY)},
                "deadline_retries": {job_id(7): {"page": page_key(7), "message": "e" * 64,
                                                 "queued_at": "2026-11-01T00:00:00Z", "timeout_secs": 3600}},
                "held_since": {}, "published": 1,
            },
            self.LIVE: {
                "claims": {page_key(n): claim(n) for n in (1, 3, 50)},
                "selected": {page_key(n): int(now - DAY) for n in (1, 3, 50)},
                "dead_lettered": {}, "held_since": {}, "published": 1,
            },
        }
        for plan, state in self.states.items():
            config_path, state_dir = self.paths[plan]
            state["config_sha256"] = scheduler.digest(scheduler.load_config(config_path))
            (state_dir / "state.json").write_text(json.dumps(state, sort_keys=True) + "\n")
        self.units = {"timer": "inactive", "service": "inactive"}
        self.patches = [
            mock.patch.object(archive, "RestContainer", lambda account: self.container),
            mock.patch.object(archive, "unit_state", lambda unit: self.units[unit.rsplit(".", 1)[1]]),
        ]
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in self.patches:
            patch.stop()
        self.tmp.cleanup()

    def take_listing_again(self, text=None):
        """A --bridge-jobs listing taken after the run was planned. A resume compares the file's
        time with the second the run was planned in, so the time is set ahead here: a listing
        written just before or after that second would pass or fail by the clock (#2405)."""
        if text is not None:
            self.bridge.write_text(text)
        later = time.time() + 5
        os.utime(self.bridge, (later, later))

    def argv(self, *extra, bridge=True):
        config_path, state_dir = self.paths[self.DRAINING]
        live_config, live_state = self.paths[self.LIVE]
        return ["reconcile", "--config", str(config_path), "--state-dir", str(state_dir),
                "--check-config", str(live_config), "--check-state-dir", str(live_state),
                "--archive-dir", str(self.archive_dir),
                *(["--bridge-jobs", str(self.bridge)] if bridge else []), *extra]

    EXPECT = ("--expect-dead-lettered", "1", "--expect-journal-less", "1", "--expect-unsubmitted", "1")

    def apply(self, *extra):
        return run(self.argv("--apply", "--confirm-controller-paused", "--confirm-plan-draining",
                             *self.EXPECT, *extra))

    def state_of(self, plan):
        return json.loads((self.paths[plan][1] / "state.json").read_text())

    def snapshot(self):
        return (self.container.snapshot(), tree(self.paths[self.DRAINING][1]), tree(self.paths[self.LIVE][1]),
                tree(self.archive_dir))

    def records(self):
        return [json.loads(blob["data"]) for name, blob in self.container.blobs.items()
                if archive.RECORD_BLOB.fullmatch(name)]

    def jobs_in_container(self):
        return {match[1] for match in map(archive.JOB_BLOB.fullmatch, self.container.blobs) if match}


class ReconcileTests(ReconcileFixture):

    def test_dry_run_finds_each_stranded_kind_and_reads_only(self):
        before = self.snapshot()
        code, summary, _ = run(self.argv())
        self.assertEqual(code, 0)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.container.acquired, 0)
        self.assertFalse(summary["apply"])
        self.assertEqual(summary["found"], {"dead-lettered": 1, "journal-less": 1, "unsubmitted": 1})
        self.assertEqual(summary["pages"], {"dead-lettered": [page_key(1)], "journal-less": [page_key(2)],
                                            "unsubmitted": [page_key(3)]})
        self.assertEqual({reason: item["first"] for reason, item in summary["skipped"].items()}, {
            "failed_not_dead_lettered": [page_key(6)],
            "failed_retried_or_superseded": [page_key(7)],
            "journal_less_source_truncated": [page_key(8)],
            "reserved_with_bridge_journal": [page_key(4)],
            "reserved_with_spool_output": [page_key(9)],
        })
        self.assertEqual((summary["jobs"], summary["blobs"]), (2, 5))
        self.assertEqual(summary["state_entries"], {"claims": 3, "selected": 3, "held_since": 0, "dead_lettered": 1})
        # Today the live plan refuses, naming the page and the draining plan; afterwards both accept.
        now = summary["owned_records"]["before"]
        self.assertRegex(now[self.LIVE]["error"], r"page sn12345678/1900-01-01/ed-1/seq-[13] is already "
                                                  r"allocated to another plan \(queue-feed-10\)")
        # And the draining plan's drain refuses the other way round.
        self.assertRegex(now[self.DRAINING]["error"], r"page sn12345678/1900-01-01/ed-1/seq-1 is already "
                                                      r"allocated to another plan \(queue-feed-12\)")
        self.assertEqual({plan: result["ok"] for plan, result in summary["owned_records"]["after"].items()},
                         {self.DRAINING: True, self.LIVE: True})
        self.assertEqual((summary["collisions"]["before"], summary["collisions"]["after"]), (3, 0))
        self.assertIn({"page": page_key(1), "allocated_to": self.LIVE, "journals_of": [self.DRAINING]},
                      summary["collisions"]["first_before"])

    def test_apply_gives_the_pages_back_and_archives_their_journals(self):
        originals = self.container.snapshot()[0]
        live_before = (self.paths[self.LIVE][1] / "state.json").read_bytes()
        code, receipt, _ = self.apply()
        self.assertEqual(code, 0, receipt)
        self.assertTrue(receipt["complete"])
        self.assertEqual(receipt["by_kind"], {"dead-lettered": 1, "journal-less": 1, "unsubmitted": 1})
        self.assertEqual((receipt["pages"], receipt["jobs"], receipt["collisions"]), (3, 2, 0))
        self.assertTrue(all(result["ok"] for result in receipt["owned_records"].values()))
        # The draining plan's state: the three pages and the dead letter moved to the archive.
        state = self.state_of(self.DRAINING)
        self.assertEqual(sorted(state["claims"]), [page_key(n) for n in (4, 5, 6, 7, 8, 9)])
        self.assertEqual(sorted(state["selected"]), [page_key(n) for n in (4, 5, 6, 7, 9)])
        self.assertEqual(sorted(state["dead_lettered"]), [job_id(7)])
        self.assertEqual(state["deadline_retries"], self.states[self.DRAINING]["deadline_retries"])
        self.assertEqual(state["published"], 1)
        run_dir = self.archive_dir / "reconcile/0001"
        saved = json.loads((run_dir / "controller/state-entries.json").read_text())
        self.assertEqual(sorted(saved["claims"]), [page_key(n) for n in (1, 2, 3)])
        self.assertEqual(saved["dead_lettered"], {job_id(1): self.states[self.DRAINING]["dead_lettered"][job_id(1)]})
        # The hand-off: both jobs' blobs gone and held byte for byte; nothing else touched.
        self.assertFalse(self.jobs_in_container() & {job_id(1), job_id(3)})
        for name, (_, data) in originals.items():
            match = archive.JOB_BLOB.fullmatch(name)
            if match and match[1] in (job_id(1), job_id(3)):
                self.assertEqual((run_dir / "handoff" / name).read_bytes(), data)
            else:
                self.assertIn(name, self.container.blobs)
        self.assertEqual(self.container.lease_blob_state, "available")
        # The live plan's state isn't changed; its tick now owns pages 1 and 50 and can export 3.
        self.assertEqual((self.paths[self.LIVE][1] / "state.json").read_bytes(), live_before)
        live = {**scheduler.load_config(self.paths[self.LIVE][0]),
                "pages": archive.claimed_pages(self.state_of(self.LIVE))}
        self.assertEqual(sorted(scheduler.owned_records(live, self.records())), [page_key(1), page_key(50)])
        self.assertEqual(json.loads((run_dir / "manifest.json").read_text())["kind"], "usnm-boinc-reconcile")
        # Nothing left to give back: a second run plans nothing and makes no run directory.
        code, summary, _ = run(self.argv("--apply", "--confirm-controller-paused", "--confirm-plan-draining",
                                         "--expect-dead-lettered", "0", "--expect-journal-less", "0",
                                         "--expect-unsubmitted", "0"))
        self.assertEqual(code, 0)
        self.assertIsNone(summary["run"])
        self.assertEqual(archive.reconcile_dirs(self.archive_dir), [run_dir])

    def test_apply_refuses_unless_paused_confirmed_and_counted(self):
        before = self.snapshot()
        cases = [
            (self.argv("--apply", "--confirm-plan-draining", *self.EXPECT), "--confirm-controller-paused"),
            (self.argv("--apply", "--confirm-controller-paused", *self.EXPECT), "--confirm-plan-draining"),
            (self.argv("--apply", "--confirm-controller-paused", "--confirm-plan-draining",
                       "--expect-dead-lettered", "1", "--expect-journal-less", "1"), "--expect-unsubmitted"),
            (self.argv("--apply", "--confirm-controller-paused", "--confirm-plan-draining",
                       "--expect-dead-lettered", "1", "--expect-journal-less", "2", "--expect-unsubmitted", "1"),
             "not the counts given"),
            (self.argv(bridge=False), "--bridge-jobs is needed"),
        ]
        for argv, message in cases:
            with self.subTest(message=message):
                code, _, errors = run(argv)
                self.assertEqual(code, 1)
                self.assertIn(message, errors[-1]["error"])
        self.units["timer"] = "active"
        code, _, errors = self.apply()
        self.assertIn("not paused", errors[-1]["error"])
        self.units["timer"] = "inactive"
        self.container.lease_blob_state = "leased"
        code, _, errors = self.apply()
        self.assertIn("lease is leased", errors[-1]["error"])
        self.container.lease_blob_state = "available"
        # Every plan's lock is held for the run: a live plan's tick in progress stops it.
        with open(self.paths[self.LIVE][1] / "controller.lock", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, _, errors = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("locked", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())

    def test_refuses_a_plan_on_a_local_handoff(self):
        # A local hand-off keeps its journals under handoff_root, which reconcile doesn't read.
        config_path, state_dir = self.paths[self.LIVE]
        local = Path(self.tmp.name) / "local-handoff"
        local.mkdir()
        config_path.write_text(json.dumps({**json.loads(config_path.read_text()), "handoff_root": str(local)}))
        state = self.state_of(self.LIVE)
        state["config_sha256"] = scheduler.digest(scheduler.load_config(config_path))
        (state_dir / "state.json").write_text(json.dumps(state, sort_keys=True) + "\n")
        before = self.snapshot()
        code, _, errors = run(self.argv())
        self.assertEqual(code, 1)
        self.assertIn("local handoff_root", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())

    def test_refuses_when_a_plan_would_still_refuse_afterwards(self):
        # The live plan claimed page 4 too, whose draining job is in BOINC: it isn't given back,
        # so the live plan would still refuse, and nothing is changed.
        state = self.state_of(self.LIVE)
        state["claims"][page_key(4)] = claim(4)
        (self.paths[self.LIVE][1] / "state.json").write_text(json.dumps(state, sort_keys=True) + "\n")
        code, summary, _ = run(self.argv())
        self.assertEqual(code, 0)
        after = summary["owned_records"]["after"][self.LIVE]
        self.assertFalse(after["ok"])
        self.assertIn(page_key(4), after["error"])
        self.assertEqual(summary["collisions"]["first_after"],
                         [{"page": page_key(4), "allocated_to": self.LIVE, "journals_of": [self.DRAINING]}])
        before = self.snapshot()
        code, _, errors = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("would still refuse", errors[-1]["error"])
        self.assertIn(page_key(4), errors[-1]["error"])
        self.assertEqual(before, self.snapshot())

    def test_kinds_can_be_given_back_one_at_a_time(self):
        code, _, errors = run(self.argv("--apply", "--confirm-controller-paused", "--confirm-plan-draining",
                                        "--kind", "journal-less", "--expect-journal-less", "1", bridge=False))
        self.assertEqual(code, 1)  # pages 1 and 3 still collide
        self.assertIn("would still refuse", errors[-1]["error"])
        # Had the live plan not claimed page 3, the dead letter and the bare claim are enough,
        # with no bridge listing.
        state = self.state_of(self.LIVE)
        del state["claims"][page_key(3)]
        (self.paths[self.LIVE][1] / "state.json").write_text(json.dumps(state, sort_keys=True) + "\n")
        code, summary, _ = run(self.argv("--kind", "journal-less", "--kind", "dead-lettered", bridge=False))
        self.assertEqual(summary["found"], {"dead-lettered": 1, "journal-less": 1, "unsubmitted": 0})
        self.assertNotIn("reserved_with_bridge_journal", summary["skipped"])
        code, receipt, _ = run(self.argv("--apply", "--confirm-controller-paused", "--confirm-plan-draining",
                                         "--kind", "journal-less", "--kind", "dead-lettered",
                                         "--expect-journal-less", "1", "--expect-dead-lettered", "1",
                                         bridge=False))
        self.assertEqual(code, 0, receipt)
        self.assertEqual((receipt["pages"], receipt["jobs"]), (2, 1))
        self.assertEqual(sorted(set(self.states[self.DRAINING]["claims"]) - set(self.state_of(self.DRAINING)["claims"])),
                         [page_key(1), page_key(2)])

    def only_page_2_collides(self):
        """Leaves the live plan nothing that collides but page 2's journal."""
        for name in [name for name in self.container.blobs if name.startswith(f"dispatch/jobs/{job_id(41)}/")]:
            del self.container.blobs[name]
        state = self.state_of(self.LIVE)
        for number in (1, 3):
            del state["claims"][page_key(number)]
        state["claims"][page_key(2)] = claim(2)
        (self.paths[self.LIVE][1] / "state.json").write_text(json.dumps(state, sort_keys=True) + "\n")

    def collide_page_2(self):
        """The live plan exports page 2, which the draining plan still claims with no journal."""
        record = journal(42, page_key(2), "reserved", plan=self.LIVE)
        job = record["job"]["id"]
        self.container.put(f"dispatch/jobs/{job}/record.json", json.dumps(record).encode(), time.time() - DAY)
        self.container.put(f"dispatch/jobs/{job}/request.json", b'{"synthetic": true}', time.time() - DAY)

    def collision_apply(self, *pages, **kwargs):
        return run(self.argv("--apply", "--confirm-controller-paused", "--confirm-collision-only",
                             "--kind", "journal-less", "--expect-journal-less", "1", bridge=False,
                             *[arg for page in pages for arg in ("--page", page)]))

    def test_page_restricts_a_dry_run(self):
        code, summary, _ = run(self.argv("--page", page_key(1), "--page", page_key(2)))
        self.assertEqual(code, 0)
        self.assertEqual(summary["found"], {"dead-lettered": 1, "journal-less": 1, "unsubmitted": 0})
        self.assertEqual(summary["pages"]["journal-less"], [page_key(2)])

    def test_an_unknown_page_is_reported_and_changes_nothing(self):
        before = self.snapshot()
        for extra in ((), ("--apply", "--confirm-controller-paused", "--confirm-plan-draining", *self.EXPECT)):
            code, _, errors = run(self.argv("--page", page_key(99), *extra))
            self.assertEqual(code, 1)
            self.assertIn(page_key(99), errors[-1]["error"])
            self.assertEqual(before, self.snapshot())

    def test_page_restricts_an_apply(self):
        self.only_page_2_collides()
        code, receipt, _ = run(self.argv("--apply", "--confirm-controller-paused", "--confirm-plan-draining",
                                         "--kind", "journal-less", "--page", page_key(2),
                                         "--expect-journal-less", "1", bridge=False))
        self.assertEqual(code, 0, receipt)
        self.assertEqual(receipt["pages"], 1)
        claims = self.state_of(self.DRAINING)["claims"]
        self.assertNotIn(page_key(2), claims)
        self.assertIn(page_key(1), claims)

    def test_collision_only_gives_back_a_collision_on_a_live_plan(self):
        self.only_page_2_collides()
        self.collide_page_2()
        archive_before = self.state_of(self.DRAINING)["claims"]
        code, receipt, errs = self.collision_apply(page_key(2))
        self.assertEqual(code, 0, errs)
        self.assertNotIn(page_key(2), self.state_of(self.DRAINING)["claims"])
        self.assertEqual(set(archive_before) - set(self.state_of(self.DRAINING)["claims"]), {page_key(2)})
        run_dir = self.archive_dir / "reconcile/0001"
        self.assertTrue((run_dir / "controller/state-entries.json").is_file())

    def test_collision_only_refuses_what_is_not_a_collision(self):
        before = self.snapshot()
        # page 2 has no journal of another plan yet
        code, _, errors = self.collision_apply(page_key(2))
        self.assertEqual(code, 1)
        self.assertIn("--confirm-collision-only", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())
        self.collide_page_2()
        before = self.snapshot()
        # page 1 is dead-lettered, not journal-less; page 2 alone would do
        code, _, errors = run(self.argv("--apply", "--confirm-controller-paused", "--confirm-collision-only",
                                        "--expect-dead-lettered", "1", "--expect-journal-less", "1",
                                        "--expect-unsubmitted", "0", "--kind", "journal-less",
                                        "--kind", "dead-lettered", "--page", page_key(1),
                                        "--page", page_key(2), bridge=False))
        self.assertEqual(code, 1)
        self.assertIn(page_key(1), errors[-1]["error"])
        self.assertEqual(before, self.snapshot())

    def test_collision_only_needs_page_and_plain_apply_still_needs_draining(self):
        self.collide_page_2()
        before = self.snapshot()
        code, _, errors = run(self.argv("--apply", "--confirm-controller-paused", "--confirm-collision-only",
                                        "--kind", "journal-less", "--expect-journal-less", "1", bridge=False))
        self.assertEqual(code, 1)
        self.assertIn("--page", errors[-1]["error"])
        code, _, errors = run(self.argv("--apply", "--confirm-controller-paused", "--kind", "journal-less",
                                        "--page", page_key(2), "--expect-journal-less", "1", bridge=False))
        self.assertEqual(code, 1)
        self.assertIn("--confirm-plan-draining", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())

    def scoped_args(self, *pages, confirm="--confirm-plan-draining"):
        return self.argv("--apply", "--confirm-controller-paused", confirm,
                         "--kind", "dead-lettered", "--kind", "journal-less",
                         "--expect-dead-lettered", str(int(page_key(1) in pages)), "--expect-journal-less", "1",
                         bridge=False, *[arg for page in pages for arg in ("--page", page)])

    def interrupt_scoped_run(self, *pages, confirm="--confirm-plan-draining"):
        """A run stopped after its manifest and controller step, before the hand-off."""
        if page_key(1) in pages:
            state = self.state_of(self.LIVE)
            del state["claims"][page_key(3)]  # the live plan's other collision, not part of this run
            (self.paths[self.LIVE][1] / "state.json").write_text(json.dumps(state, sort_keys=True) + "\n")
        with mock.patch.object(archive, "handoff_step", side_effect=OSError("injected")):
            code, _, errors = run(self.scoped_args(*pages, confirm=confirm))
        self.assertEqual(code, 1)
        self.assertEqual(errors[-1]["error"], "OSError")
        self.assertTrue((self.archive_dir / "reconcile/0001/manifest.json").is_file())

    def test_a_scoped_run_resumes_with_its_own_page_command(self):
        # The controller step removed the named claims, so "no claim on" must not stop the resume.
        self.interrupt_scoped_run(page_key(1), page_key(2))
        self.assertNotIn(page_key(1), self.state_of(self.DRAINING)["claims"])
        code, receipt, errors = run(self.scoped_args(page_key(1), page_key(2)))
        self.assertEqual(code, 0, errors)
        self.assertEqual(receipt["run"], "0001")
        self.assertFalse(self.jobs_in_container() & {job_id(1)})
        # A page the run never had is still refused, resumed or not.
        code, _, errors = run(self.scoped_args(page_key(99)))
        self.assertEqual(code, 1)
        self.assertIn(page_key(99), errors[-1]["error"])

    def test_a_resume_accepts_a_named_page_the_kind_filter_dropped(self):
        # Page 4 is named but has a journal (reserved): --kind journal-less leaves it out of the run.
        self.only_page_2_collides()
        args = self.argv("--apply", "--confirm-controller-paused", "--confirm-plan-draining",
                         "--kind", "journal-less", "--expect-journal-less", "1",
                         "--page", page_key(2), "--page", page_key(4), bridge=False)
        with mock.patch.object(archive, "handoff_step", side_effect=OSError("injected")):
            code, _, errors = run(args)
        self.assertEqual(code, 1, errors)
        self.assertEqual(errors[-1]["error"], "OSError")
        manifest = json.loads((self.archive_dir / "reconcile/0001/manifest.json").read_text())
        self.assertEqual(manifest["named_pages"], sorted([page_key(2), page_key(4)]))
        self.assertNotIn(page_key(4), [page["page"] for page in manifest["pages"]])
        code, receipt, errors = run(args)
        self.assertEqual(code, 0, errors)
        self.assertEqual(receipt["run"], "0001")

    def test_collision_only_resume_refuses_a_named_page_the_run_left_out(self):
        # A draining run named pages 2 and 4 but planned only 2; page 4 has this plan's own journal.
        self.only_page_2_collides()
        args = self.argv("--apply", "--confirm-controller-paused", "--confirm-plan-draining",
                         "--kind", "journal-less", "--expect-journal-less", "1",
                         "--page", page_key(2), "--page", page_key(4), bridge=False)
        with mock.patch.object(archive, "handoff_step", side_effect=OSError("injected")):
            code, _, errors = run(args)
        self.assertEqual(code, 1, errors)
        self.collide_page_2()
        before = self.snapshot()
        code, _, errors = run(self.argv("--apply", "--confirm-controller-paused", "--confirm-collision-only",
                                        "--kind", "journal-less", "--expect-journal-less", "1",
                                        "--page", page_key(2), "--page", page_key(4), bridge=False))
        self.assertEqual(code, 1)
        self.assertIn("--confirm-plan-draining", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())

    def test_a_resume_refuses_pages_outside_the_named_scope(self):
        self.interrupt_scoped_run(page_key(1), page_key(2))
        before = self.snapshot()
        for pages in ((page_key(2),), (page_key(1), page_key(2), page_key(3))):
            code, _, errors = run(self.scoped_args(*pages))
            self.assertEqual(code, 1)
            self.assertIn("nothing more was changed", errors[-1]["error"])
            self.assertEqual(before, self.snapshot())

    def test_a_collision_only_resume_needs_collision_evidence_for_remaining_claims(self):
        # Page 2 has no journal of another plan: a draining run planned it, then stopped.
        self.only_page_2_collides()
        self.interrupt_scoped_run(page_key(2))
        # Put the claim back, as if the controller step hadn't removed it yet.
        state = self.state_of(self.DRAINING)
        saved = json.loads((self.archive_dir / "reconcile/0001/controller/state-entries.json").read_text())
        for key, entries in saved.items():
            if isinstance(entries, dict):
                state.setdefault(key, {}).update(entries)
        (self.paths[self.DRAINING][1] / "state.json").write_text(json.dumps(state, sort_keys=True) + "\n")
        before = self.snapshot()
        code, _, errors = self.collision_apply(page_key(2))
        self.assertEqual(code, 1)
        self.assertIn("--confirm-plan-draining", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())
        # With the other plan's journal there, the same resume is a collision and proceeds.
        self.collide_page_2()
        code, _, errors = self.collision_apply(page_key(2))
        self.assertEqual(code, 0, errors)

    def test_collision_only_refuses_a_named_page_the_kind_filter_drops(self):
        self.only_page_2_collides()
        self.collide_page_2()
        before = self.snapshot()
        # Page 4 is claimed and has a journal (reserved): --kind journal-less leaves it out of the plan.
        code, _, errors = run(self.argv("--apply", "--confirm-controller-paused", "--confirm-collision-only",
                                        "--kind", "journal-less", "--expect-journal-less", "1",
                                        "--page", page_key(2), "--page", page_key(4), bridge=False))
        self.assertEqual(code, 1)
        self.assertIn(page_key(4), errors[-1]["error"])
        self.assertEqual(before, self.snapshot())

    def test_a_run_stopped_half_way_resumes(self):
        self.container.fail_deletes_after = 2
        code, _, errors = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("injected", errors[-1]["error"])
        self.assertNotIn(page_key(1), self.state_of(self.DRAINING)["claims"])
        self.container.fail_deletes_after = None
        # Resuming needs a listing taken after the run was planned, which still doesn't name
        # the planned unsubmitted job: a submission since changes no hand-off blob.
        old = time.time() - DAY
        os.utime(self.bridge, (old, old))
        before = self.snapshot()
        code, _, errors = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("take the listing again", errors[-1]["error"])
        code, _, errors = run(self.argv("--apply", "--confirm-controller-paused", "--confirm-plan-draining",
                                        "--kind", "dead-lettered", "--kind", "journal-less",
                                        "--expect-dead-lettered", "1", "--expect-journal-less", "1", bridge=False))
        self.assertIn("resuming needs a fresh --bridge-jobs listing", errors[-1]["error"])
        self.take_listing_again("\n".join([job_id(3), job_id(4), job_id(50)]) + "\n")
        code, _, errors = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("now have a bridge journal", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())
        self.take_listing_again("\n".join([job_id(4), job_id(50)]) + "\n")
        # The resume finishes the planned run; it doesn't plan again, so the counts aren't rechecked.
        code, receipt, _ = self.apply()
        self.assertEqual(code, 0, receipt)
        self.assertTrue(receipt["controller"]["resumed"])
        self.assertEqual(receipt["run"], "0001")
        self.assertFalse(self.jobs_in_container() & {job_id(1), job_id(3)})

    def stop_half_way(self):
        self.container.fail_deletes_after = 2
        code, _, errors = self.apply()
        self.assertIn("injected", errors[-1]["error"])
        self.container.fail_deletes_after = None
        self.take_listing_again("\n".join([job_id(4), job_id(50)]) + "\n")

    def test_a_resume_needs_the_plans_it_was_planned_with(self):
        self.stop_half_way()
        before = self.snapshot()
        config_path, state_dir = self.paths[self.DRAINING]
        code, _, errors = run(["reconcile", "--config", str(config_path), "--state-dir", str(state_dir),
                               "--archive-dir", str(self.archive_dir), "--bridge-jobs", str(self.bridge),
                               "--apply", "--confirm-controller-paused", "--confirm-plan-draining", *self.EXPECT])
        self.assertEqual(code, 1)
        self.assertIn("resume it with the same plans", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())

    def test_a_resume_refuses_a_collision_made_since(self):
        self.stop_half_way()
        # Since the stopped attempt the live plan exported page 4, which the draining plan keeps.
        record = journal(60, page_key(4), "reserved", plan=self.LIVE)
        self.container.put(f"dispatch/jobs/{job_id(60)}/record.json", json.dumps(record).encode(), time.time())
        before = self.snapshot()
        code, _, errors = self.apply()
        self.assertEqual(code, 1)
        self.assertIn("would leave a plan refusing", errors[-1]["error"])
        self.assertIn(page_key(4), errors[-1]["error"])
        self.assertEqual(before, self.snapshot())
        self.assertFalse((self.archive_dir / "reconcile/0001/receipts/reconcile.json").exists())

    def test_plans_are_checked_against_their_own_state(self):
        config_path, state_dir = self.paths[self.DRAINING]
        live_config, live_state = self.paths[self.LIVE]
        for argv, message in [
            (["--check-config", str(live_config), "--check-state-dir", str(state_dir)], "another allocation"),
            (["--check-config", str(live_config)], "each --check-config its --check-state-dir"),
            (["--check-config", str(config_path), "--check-state-dir", str(state_dir)], "given twice"),
        ]:
            with self.subTest(message=message):
                code, _, errors = run(["reconcile", "--config", str(config_path), "--state-dir", str(state_dir),
                                       "--bridge-jobs", str(self.bridge), *argv])
                self.assertEqual(code, 1)
                self.assertIn(message, errors[-1]["error"])
        self.bridge.write_text("lost+found\n")
        code, _, errors = run(self.argv())
        self.assertIn("lists no bridge job", errors[-1]["error"])


class StrandedRetryTests(ReconcileFixture):
    """#1981: reviewed retries journaled under a plan that holds no claim of their pages. Each is
    a failed parent written back to the live hand-off with its reserved child beside it; the
    plan's tick refuses both."""

    PAIRS = ((20, 21), (30, 31))

    def setUp(self):
        super().setUp()
        for name in list(self.container.blobs):
            match = archive.JOB_BLOB.fullmatch(name)
            if match and match[1] != job_id(50):
                del self.container.blobs[name]
        self.write_state(self.DRAINING, {})
        self.write_state(self.LIVE, {page_key(50): claim(50)})
        for parent, child in self.PAIRS:
            self.put_pair(parent, child)

    def write_state(self, plan, claims):
        config_path, state_dir = self.paths[plan]
        state = {"claims": claims, "selected": {}, "dead_lettered": {}, "held_since": {}, "published": 1,
                 "config_sha256": scheduler.digest(scheduler.load_config(config_path))}
        (state_dir / "state.json").write_text(json.dumps(state, sort_keys=True) + "\n")

    def put_pair(self, parent, child, stage="reserved"):
        now = time.time() - DAY
        for record in (journal(parent, page_key(parent), "failed", plan=self.DRAINING),
                       journal(child, page_key(parent), stage, plan=self.DRAINING, parent=parent)):
            job = record["job"]["id"]
            self.container.put(f"dispatch/jobs/{job}/record.json", json.dumps(record).encode(), now)
            self.container.put(f"dispatch/jobs/{job}/page", b"scan", now)
        self.container.put(f"dispatch/retries/{job_id(parent)}.json", json.dumps({"child": job_id(child)}).encode(), now)
        self.container.put(f"dispatch/retries/{job_id(parent)}.intent.json", b"{}", now)

    def retry_argv(self, *extra, bridge=True):
        return self.argv("--kind", "stranded-retry", *extra, bridge=bridge)

    def retry_apply(self, *extra, expect="2"):
        return run(self.retry_argv("--apply", "--confirm-controller-paused", "--confirm-plan-draining",
                                   "--expect-stranded-retry", expect, *extra))

    def test_the_plans_tick_refuses_them_and_a_dry_run_finds_them_reading_only(self):
        before = self.snapshot()
        code, summary, _ = run(self.retry_argv())
        self.assertEqual(code, 0, summary)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(self.container.acquired, 0)
        self.assertFalse(summary["apply"])
        self.assertEqual(summary["found"], {"stranded-retry": 2})
        self.assertEqual(summary["pages"], {"stranded-retry": [page_key(20), page_key(30)]})
        self.assertEqual((summary["jobs"], summary["blobs"], summary["skipped"]), (4, 8, {}))
        self.assertEqual(summary["state_entries"], {"claims": 0, "selected": 0, "held_since": 0, "dead_lettered": 0})
        # The refusal of 14 Nov: the pages are not in the plan's allocation.
        self.assertIn("different allocation/image", summary["owned_records"]["before"][self.DRAINING]["error"])
        self.assertTrue(summary["owned_records"]["before"][self.LIVE]["ok"])
        self.assertEqual({plan: result["ok"] for plan, result in summary["owned_records"]["after"].items()},
                         {self.DRAINING: True, self.LIVE: True})
        # The other kinds look at claimed pages only, and do not see them.
        code, summary, _ = run(self.argv())
        self.assertEqual(summary["found"], {"dead-lettered": 0, "journal-less": 0, "unsubmitted": 0})
        self.assertEqual(before, self.snapshot())

    def test_apply_archives_the_child_and_the_parents_live_copy_and_nothing_else(self):
        originals = self.container.snapshot()[0]
        states = {plan: (self.paths[plan][1] / "state.json").read_bytes() for plan in (self.DRAINING, self.LIVE)}
        code, receipt, _ = self.retry_apply()
        self.assertEqual(code, 0, receipt)
        self.assertTrue(receipt["complete"])
        self.assertEqual(receipt["by_kind"], {"stranded-retry": 2})
        self.assertEqual((receipt["pages"], receipt["jobs"]), (2, 4))
        self.assertTrue(all(result["ok"] for result in receipt["owned_records"].values()))
        self.assertEqual(self.jobs_in_container(), {job_id(50)})
        run_dir = self.archive_dir / "reconcile/0001"
        gone = {job_id(number) for pair in self.PAIRS for number in pair}
        for name, (_, data) in originals.items():
            match = archive.JOB_BLOB.fullmatch(name)
            if match and match[1] in gone:
                self.assertEqual((run_dir / "handoff" / name).read_bytes(), data)
            else:
                # The live plan's job, and each retry's index and intent, are where they were.
                self.assertEqual(self.container.blobs[name]["data"], data)
        # No plan's state had an entry for these pages, and none is changed.
        for plan, data in states.items():
            self.assertEqual((self.paths[plan][1] / "state.json").read_bytes(), data)
        manifest = json.loads((run_dir / "manifest.json").read_text())
        self.assertEqual([(page["kind"], page["child"]) for page in manifest["pages"]],
                         [("stranded-retry", job_id(21)), ("stranded-retry", job_id(31))])
        # Nothing is left to give back.
        code, summary, _ = self.retry_apply(expect="0")
        self.assertEqual(code, 0)
        self.assertIsNone(summary["run"])

    def test_a_page_the_plan_still_keeps_state_for_is_passed_over(self):
        path = self.paths[self.DRAINING][1] / "state.json"
        clean = json.loads(path.read_text())
        for key, entry, page in (("selected", page_key(20), 20), ("held_since", job_id(31), 30),
                                 ("dead_lettered", job_id(30), 30)):
            path.write_text(json.dumps(dict(clean, **{key: {entry: 1700000000}}), sort_keys=True) + "\n")
            kept = path.read_bytes()
            code, summary, _ = run(self.retry_argv())
            self.assertEqual(code, 0, summary)
            self.assertEqual(summary["found"], {"stranded-retry": 1})
            self.assertEqual({reason: item["first"] for reason, item in summary["skipped"].items()},
                             {"unclaimed_with_controller_state": [page_key(page)]})
            code, _, errors = run(self.retry_argv("--page", page_key(page)))
            self.assertEqual(code, 1)
            self.assertIn("not a reserved retry child outside", errors[-1]["error"])
            self.assertEqual(path.read_bytes(), kept)

    def test_anything_else_is_refused_or_passed_over(self):
        self.put_pair(22, 23)                   # its child reached BOINC
        self.bridge.write_text(self.bridge.read_text() + job_id(23) + "\n")
        self.put_pair(24, 25, stage="failed")   # a retry that ran and failed
        self.put_pair(26, 27)                   # its child came back with output
        self.container.put(f"spool/{job_id(27)}/usnm_{job_id(27)}__file_result.json", b"{}", time.time())
        record = journal(28, page_key(28), "reserved", plan=self.DRAINING)  # a root, not a retry
        self.container.put(f"dispatch/jobs/{job_id(28)}/record.json", json.dumps(record).encode(), time.time())
        before = self.snapshot()
        code, summary, _ = run(self.retry_argv())
        self.assertEqual(code, 0, summary)
        self.assertEqual(summary["found"], {"stranded-retry": 2})
        self.assertEqual({reason: item["first"] for reason, item in summary["skipped"].items()}, {
            "reserved_with_bridge_journal": [page_key(22)],
            "reserved_with_spool_output": [page_key(26)],
            "unclaimed_not_a_reserved_retry": [page_key(24), page_key(28)],
        })
        # What is passed over still stops the plan's tick, so nothing is applied until it is dealt with.
        self.assertFalse(summary["owned_records"]["after"][self.DRAINING]["ok"])
        cases = [
            (self.retry_apply(), "would still refuse its journals afterwards"),
            (run(self.retry_argv("--page", page_key(22))), "not a reserved retry child outside"),
            (run(self.retry_argv("--page", page_key(28))), "not a reserved retry child outside"),
            (run(self.retry_argv("--kind", "unsubmitted")), "is given alone"),
            (run(self.retry_argv(bridge=False)), "--bridge-jobs is needed"),
            (run(self.retry_argv("--apply", "--confirm-controller-paused", "--confirm-plan-draining")),
             "--expect-stranded-retry"),
            (self.retry_apply(expect="3"), "not the counts given"),
            (run(self.retry_argv("--apply", "--confirm-controller-paused", "--confirm-collision-only",
                                 "--page", page_key(20), "--expect-stranded-retry", "1")),
             "needs --confirm-plan-draining"),
        ]
        for (code, _, errors), message in cases:
            with self.subTest(message=message):
                self.assertEqual(code, 1)
                self.assertIn(message, errors[-1]["error"])
        self.assertEqual(before, self.snapshot())

    def test_a_retry_of_a_page_the_plan_holds_is_left(self):
        self.write_state(self.DRAINING, {page_key(20): claim(20)})
        code, summary, _ = run(self.retry_argv())
        self.assertEqual(code, 0, summary)
        self.assertEqual(summary["pages"], {"stranded-retry": [page_key(30)]})
        code, _, errors = run(self.retry_argv("--page", page_key(20)))
        self.assertEqual(code, 1)
        self.assertIn("holds a claim on", errors[-1]["error"])

    def test_a_child_whose_parent_is_not_in_the_live_hand_off_is_given_back_alone(self):
        for name in [name for name in self.container.blobs if f"dispatch/jobs/{job_id(30)}/" in name]:
            del self.container.blobs[name]
        code, summary, _ = run(self.retry_argv())
        self.assertEqual(code, 0, summary)
        self.assertEqual((summary["found"], summary["jobs"], summary["skipped"]), ({"stranded-retry": 2}, 3, {}))
        code, receipt, _ = self.retry_apply()
        self.assertEqual(code, 0, receipt)
        self.assertEqual(self.jobs_in_container(), {job_id(50)})

    def test_a_run_stopped_half_way_resumes_with_a_fresh_bridge_listing(self):
        self.container.fail_deletes_after = 1
        code, _, errors = self.retry_apply()
        self.assertEqual(code, 1)
        self.container.fail_deletes_after = None
        # The child reached BOINC meanwhile: the resume stops.
        listing = self.bridge.read_text()
        self.take_listing_again(listing + job_id(31) + "\n")
        code, _, errors = self.retry_apply()
        self.assertEqual(code, 1)
        self.assertIn("now have a bridge journal", errors[-1]["error"])
        self.take_listing_again(listing)
        # Nor does it go on once the plan holds a claim of one of the pages.
        self.write_state(self.DRAINING, {page_key(30): claim(30)})
        code, _, errors = self.retry_apply()
        self.assertEqual(code, 1)
        self.assertIn("now holds a claim on", errors[-1]["error"])
        self.write_state(self.DRAINING, {})
        # Nor once the plan keeps any other entry for a page or one of its jobs.
        path = self.paths[self.DRAINING][1] / "state.json"
        clean = json.loads(path.read_text())
        for key, entry in (("selected", page_key(20)), ("held_since", job_id(31)), ("dead_lettered", job_id(30))):
            path.write_text(json.dumps(dict(clean, **{key: {entry: 1700000000}}), sort_keys=True) + "\n")
            kept = path.read_bytes()
            code, _, errors = self.retry_apply()
            self.assertEqual(code, 1)
            self.assertIn("now keeps a selected, held_since or dead_lettered entry", errors[-1]["error"])
            self.assertEqual(path.read_bytes(), kept)
        self.write_state(self.DRAINING, {})
        code, receipt, _ = self.retry_apply()
        self.assertEqual(code, 0, receipt)
        self.assertEqual(self.jobs_in_container(), {job_id(50)})

    def leave_two(self):
        """Two pages the run leaves alone, each refused by a plan before it (#2339): a retry whose
        child reached BOINC, and a page of the live plan that a third plan's journal is for."""
        self.put_pair(22, 23)
        self.bridge.write_text(self.bridge.read_text() + job_id(23) + "\n")
        self.write_state(self.LIVE, {page_key(50): claim(50), page_key(60): claim(60)})
        record = journal(60, page_key(60), "published", plan="native-feed-8")
        self.container.put(f"dispatch/jobs/{job_id(60)}/record.json", json.dumps(record).encode(), time.time())

    def test_pages_the_run_leaves_alone_may_stay_refused_when_counted(self):
        self.leave_two()
        before = self.snapshot()
        code, summary, _ = run(self.retry_argv())
        self.assertEqual(code, 0, summary)
        self.assertEqual(summary["found"], {"stranded-retry": 2})
        self.assertEqual({plan: result["ok"] for plan, result in summary["owned_records"]["after"].items()},
                         {self.DRAINING: False, self.LIVE: False})
        left = summary["left_refusing"]
        self.assertEqual((left["count"], left["pages"]), (2, [page_key(22), page_key(60)]))
        self.assertTrue(all(result["ok"] for result in left["owned_records"].values()))
        # Without the count nothing is applied, as before; nor with a count that is not the dry run's.
        for (code, _, errors), message in (
                (self.retry_apply(), "accept them with --expect-left-refusing"),
                (self.retry_apply("--expect-left-refusing", "1"), "found 2 pages left refusing, not the 1 given")):
            self.assertEqual(code, 1)
            self.assertIn(message, errors[-1]["error"])
        self.assertEqual(before, self.snapshot())
        code, receipt, _ = self.retry_apply("--expect-left-refusing", "2")
        self.assertEqual(code, 0, receipt)
        self.assertTrue(receipt["complete"])
        self.assertEqual(self.jobs_in_container(), {job_id(n) for n in (22, 23, 50, 60)})
        # The receipt keeps the whole check, which still fails, beside the one the run is judged on.
        self.assertEqual({plan: result["ok"] for plan, result in receipt["owned_records"].items()},
                         {self.DRAINING: False, self.LIVE: False})
        self.assertEqual((receipt["left_refusing"]["count"], receipt["left_refusing"]["pages"]),
                         (2, [page_key(22), page_key(60)]))
        self.assertTrue(all(result["ok"] for result in receipt["left_refusing"]["owned_records"].values()))

    def test_a_refusal_that_is_not_of_a_page_left_alone_still_stops_the_run(self):
        self.leave_two()
        # The live plan has a journal of its own for a page it holds no claim of.
        record = journal(61, page_key(61), "reserved", plan=self.LIVE)
        self.container.put(f"dispatch/jobs/{job_id(61)}/record.json", json.dumps(record).encode(), time.time())
        before = self.snapshot()
        code, summary, _ = run(self.retry_argv())
        self.assertEqual(summary["left_refusing"]["count"], 2)
        self.assertFalse(summary["left_refusing"]["owned_records"][self.LIVE]["ok"])
        code, _, errors = self.retry_apply("--expect-left-refusing", "2")
        self.assertEqual(code, 1)
        self.assertIn("would still refuse its journals afterwards", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())

    def test_the_count_of_pages_left_refusing_is_for_this_kind_only(self):
        before = self.snapshot()
        code, _, errors = run(self.argv("--expect-left-refusing", "0"))
        self.assertEqual(code, 1)
        self.assertIn("--expect-left-refusing is for --kind stranded-retry only", errors[-1]["error"])
        self.assertEqual(before, self.snapshot())

    def test_a_stopped_run_that_left_pages_refusing_resumes_with_the_same_count(self):
        self.leave_two()
        self.container.fail_deletes_after = 1
        code, _, errors = self.retry_apply("--expect-left-refusing", "2")
        self.assertEqual(code, 1)
        self.container.fail_deletes_after = None
        self.take_listing_again()
        code, _, errors = self.retry_apply()
        self.assertEqual(code, 1)
        self.assertIn("resume it with --expect-left-refusing 2", errors[-1]["error"])
        code, receipt, _ = self.retry_apply("--expect-left-refusing", "2")
        self.assertEqual(code, 0, receipt)
        self.assertEqual(self.jobs_in_container(), {job_id(n) for n in (22, 23, 50, 60)})

    def test_a_dry_run_reports_each_first_attempt_for_a_later_request_of_the_page(self):
        # Page 30's first attempt is not in the hand-off; page 20's has a journal on the bridge.
        for name in [name for name in self.container.blobs if f"dispatch/jobs/{job_id(30)}/" in name]:
            del self.container.blobs[name]
        self.bridge.write_text(self.bridge.read_text() + job_id(20) + "\n")
        code, summary, _ = run(self.retry_argv())
        self.assertEqual(code, 0, summary)
        self.assertEqual(summary["first_attempts"], [
            {"page": page_key(20), "root": job_id(20), "image": IMAGE, "timeout_secs": None,
             "bridge_journal": True, "same_image": [self.LIVE]},
            {"page": page_key(30), "root": None, "first_parent": job_id(30)},
        ])


if __name__ == "__main__":
    unittest.main()
