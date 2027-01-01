import contextlib
import copy
import fcntl
import hashlib
import importlib.util
import io
import itertools
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import uuid
from pathlib import Path
from unittest import mock
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location("batch_scheduler", Path(__file__).with_name("batch_scheduler.py"))
batch = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(batch)
NOW = 1700000000


def config():
    return {
        "schema_version": 1, "env": "dev", "account": "exchange123", "plan": "batch-test",
        "batch": "test_batch", "manifest": "v1/manifest.parquet", "image": "sha256:" + "a" * 64,
        "push_command": ["ssh", "-o", "BatchMode=yes", "root@pve.example", "pct", "exec", "911",
                         "--", "/opt/usnm/scripts/ocr-node/push-boinc-scan.sh"],
        "scans_root": "/tank/ocr/scans", "manifests_root": "/tank/ocr/manifests",
        "batch_size": 2, "max_pending": 4, "pages_per_host": 2,
        "pages": [{"page": f"sn12345678/1900-01-01/ed-1/seq-{number}",
                   "scan": f"/tank/ocr/scans/keep/test_batch/sn12345678/1900-01-01/ed-1/seq-{number}.jp2"}
                  for number in range(1, 6)],
    }


def record(page, number, stage="reserved"):
    return {"stage": stage, "plan": "batch-test",
            "job": {"id": f"{number:064x}", "message": {"page": page, "batch": "test_batch", "language": "eng"},
                    "engine": {"image": "sha256:" + "a" * 64}}}


class Fake:
    lock_lost = None

    def __init__(self):
        self.rows = []
        self.jobs = {}
        self.actions = []
        self.hosts = 2
        self.other = 0
        # Whose the `other` workunits are, by the server's per-app count; None: an older server
        # image that doesn't report one.
        self.other_app = "usnm_qwen"
        self.assimilated = set()
        self.extra_pending = set()
        self.extra_existing = set()
        self.crash_export = False
        self.crash_submit = False
        self.hold = False
        self.terminal = False
        self.scope_held = False

    def inventory(self):
        pending = [job_id for job_id, job in self.jobs.items()
                   if job["stage"] == "submitted" and not job["spool"] and job_id not in self.assimilated]
        pending = sorted(set(pending) | self.extra_pending)
        snapshot = {"schema_version": 1, "nonce": "a" * 32, "created_at": NOW,
                    "active_hosts": self.hosts,
                    "pending_workunits": self.other + len(pending), "pending_jobs": pending,
                    "existing_jobs": sorted(set(pending) | self.extra_existing |
                                            {job_id for job_id, job in self.jobs.items()
                                             if job["stage"] == "submitted"}),
                    "jobs": copy.deepcopy(self.jobs)}
        snapshot["existing_workunits"] = len(snapshot["existing_jobs"])
        if self.other_app:
            by_app = snapshot["pending_workunits_by_app"] = {"usnm_ocr": len(pending)}
            by_app[self.other_app] = by_app.get(self.other_app, 0) + self.other
        return snapshot

    def records(self):
        return copy.deepcopy(self.rows)

    def export(self, pages, job_ids=()):
        self.actions.append(("export", [page["page"] for page in pages]))
        for page in pages:
            if not any(row["job"]["message"]["page"] == page["page"] for row in self.rows):
                self.rows.append(record(page["page"], len(self.rows) + 1))
        if self.crash_export:
            self.crash_export = False
            raise RuntimeError("interrupted export")

    def submit(self, job_id):
        self.actions.append(("submit", job_id))
        self.jobs[job_id] = {"stage": "submitted", "spool": None}
        if self.crash_submit:
            self.crash_submit = False
            self.jobs[job_id]["stage"] = "submitting"
            raise RuntimeError("uncertain create_work")

    def collect(self, job_id, spool):
        self.actions.append(("collect", job_id))
        if self.hold:
            raise RuntimeError("trust gate refused publication")
        row = next(row for row in self.rows if row["job"]["id"] == job_id)
        if self.scope_held:
            row["held"] = "scope deu/frak2021 is held from publication: not calibrated"
            return
        row["stage"] = "failed" if self.terminal else "published"


@contextlib.contextmanager
def skips_conflicts(pages=1):
    """The body goes on past `pages` claims of pages held under another message, and says so."""
    with patch.object(batch, "log_event", wraps=batch.log_event) as log, \
            contextlib.redirect_stderr(io.StringIO()):
        yield
    counted = [call.args[0]["pages"] for call in log.call_args_list
               if call.args[0].get("event") == "boinc_batch_claim_conflicts"]
    if counted != [pages]:
        raise AssertionError(f"claim conflicts logged: {counted}, not [{pages}]")


class LocalHandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.store = self.root / "handoff"
        (self.store / "dispatch/jobs").mkdir(parents=True)
        self.store.chmod(0o700)
        self.config = {**config(), "handoff_root": str(self.store),
                       "step_command": ["ssh", "root@boinc.example", "--"]}
        self.transport = self.make_transport()

    def tearDown(self):
        self.tmp.cleanup()

    def make_transport(self, **kwargs):
        return batch.Transport(self.config, self.root,
                               onprem_handoff=("claim", "collect", "export"), **kwargs)

    def test_inventory_and_journals_use_local_bytes_not_azure(self):
        (self.store / "scheduler").mkdir()
        (self.store / "scheduler/inventory.json").write_text(json.dumps({"nonce": "a" * 32}))
        row = record("sn12345678/1900-01-01/ed-1/seq-1", 1)
        job = self.store / "dispatch/jobs" / row["job"]["id"]
        job.mkdir()
        (job / "record.json").write_text(json.dumps(row))
        with patch.object(self.transport, "run", side_effect=AssertionError("network call")), \
                patch.object(self.transport, "step") as step, \
                patch.object(batch.uuid, "uuid4", return_value=uuid.UUID("a" * 32)):
            self.assertEqual(self.transport.inventory(), {"nonce": "a" * 32})
            step.assert_called_once_with("bridge", "batch-inventory", BATCH_NONCE="a" * 32,
                                         HANDOFF_URL="/handoff-state")
            self.assertEqual(self.transport.records(), [row])
            with self.assertRaisesRegex(ValueError, "forbidden"):
                self.transport.az("list")

    def test_deadline_retry_reads_the_local_store_and_rest_reads_are_refused(self):
        job_id, message = "1" * 64, "e" * 64
        with patch.object(self.transport, "run", side_effect=AssertionError("network call")):
            self.assertIsNone(self.transport.deadline_retry(job_id, message))
            retry = self.store / "dispatch/jobs" / job_id / "deadline-retry"
            retry.mkdir(parents=True)
            (retry / f"{message}.json").write_text(json.dumps({"timeout_secs": 3600}))
            self.assertEqual(self.transport.deadline_retry(job_id, message), {"timeout_secs": 3600})
            with self.assertRaisesRegex(ValueError, "forbidden"):
                self.transport.storage_get("?restype=container")

    def test_second_controller_is_rejected_and_exception_releases_lock(self):
        peer = self.make_transport()
        with self.assertRaisesRegex(RuntimeError, "synthetic failure"):
            with self.transport.lock():
                with self.assertRaises(BlockingIOError):
                    with peer.lock():
                        self.fail("overlapping controller acquired lock")
                raise RuntimeError("synthetic failure")
        with peer.lock():
            pass

    def test_missing_inventory_and_symlink_escape_fail_closed(self):
        (self.store / "dispatch/jobs").rmdir()
        with self.assertRaisesRegex(ValueError, "missing or unsafe"):
            self.transport.records()
        (self.root / "outside.json").write_text("{}")
        (self.store / "escape.json").symlink_to(self.root / "outside.json")
        for name in ("escape.json", "../outside.json", "/outside.json"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.transport.blob(name)

    def test_local_store_requires_all_steps_onprem(self):
        with self.assertRaisesRegex(ValueError, "every hand-off step"):
            batch.Transport(self.config, self.root, onprem_handoff=("claim",))
        self.store.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "mode 0700"):
            self.make_transport()

    def test_inventory_propagates_directory_permission_errors(self):
        with patch.object(Path, "iterdir", side_effect=PermissionError("unreadable journal directory")):
            with self.assertRaisesRegex(PermissionError, "unreadable journal directory"):
                self.transport.records()

    def test_inventory_rejects_dangling_journal_symlink(self):
        job = self.store / "dispatch/jobs" / ("a" * 64)
        job.mkdir()
        (job / "record.json").symlink_to("missing.json")
        with self.assertRaisesRegex(ValueError, "unsafe local journal"):
            self.transport.records()

    def test_handoff_steps_pin_expected_backend_at_the_runner(self):
        cloud = dict(self.config)
        del cloud["handoff_root"]
        for transport, expected in (
                (self.transport, "/handoff-state"),
                (batch.Transport(cloud, self.root, onprem_handoff=("claim", "collect", "export")),
                 "https://exchange123.blob.core.windows.net/boinc-handoff")):
            with patch.object(transport, "run") as run:
                transport.step("handoff", "claim", CLAIM_MAX="1")
                self.assertIn(f"EXPECTED_HANDOFF_URL={expected}", run.call_args.args[0])

    def test_changed_journal_fails_instead_of_using_inconsistent_snapshot(self):
        row = record("sn12345678/1900-01-01/ed-1/seq-1", 1)
        job = self.store / "dispatch/jobs" / row["job"]["id"]
        job.mkdir()
        path = job / "record.json"
        path.write_text(json.dumps(row))
        snapshot = self.transport.journal_inventory()
        row["stage"] = "published"
        path.write_text(json.dumps(row))
        with patch.object(self.transport, "journal_inventory", return_value=snapshot):
            with self.assertRaisesRegex(ValueError, "changed during inventory"):
                self.transport.records()


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.config = config()
        self.state = {}
        self.fake = Fake()
        self.saved = []

    def tick(self, *, drain=False):
        return batch.tick(self.config, self.state, self.fake,
                          lambda: self.saved.append(copy.deepcopy(self.state)), NOW, drain=drain)

    def test_a_deadline_retry_owns_the_page_only_as_the_controller_recorded_it(self):
        # #1417: a dead-lettered root, and the root an operator's deadline retry exported.
        page = self.config["pages"][0]["page"]
        self.config["pages"] = self.config["pages"][:1]
        failed = record(page, 1, "failed")
        failed["job"]["message"]["queued_at"] = "2026-10-25T15:52:00Z"
        failed["job"]["engine"]["timeout_secs"] = 600
        retried = record(page, 2)
        retried["job"]["message"]["queued_at"] = "2026-10-27T09:00:00Z"
        retried["job"]["engine"]["timeout_secs"] = 3600
        entry = {"page": page, "message": "e" * 64, "queued_at": "2026-10-27T09:00:00Z", "timeout_secs": 3600}
        retries = {failed["job"]["id"]: entry}
        for rows in ([failed, retried], [retried, failed]):
            self.assertEqual(batch.owned_records(self.config, rows, retries), {page: retried})
        self.assertEqual(batch.owned_records(self.config, [failed], retries), {page: failed})
        # A third job's failed retry, retried again: the chain goes on.
        again = record(page, 3)
        again["job"]["message"]["queued_at"] = "2026-10-29T09:00:00Z"
        again["job"]["engine"]["timeout_secs"] = 1800
        retried["stage"] = "failed"
        more = {**retries, retried["job"]["id"]: {**entry, "queued_at": "2026-10-29T09:00:00Z",
                                                   "timeout_secs": 1800}}
        self.assertEqual(batch.owned_records(self.config, [again, failed, retried], more), {page: again})
        # The retry of the failed retry was taken but not exported yet: that failed retry is the
        # page's, for the next tick to export again. A root no retry explains is still refused.
        self.assertEqual(batch.owned_records(self.config, [retried, failed], more), {page: retried})
        with self.assertRaisesRegex(ValueError, "multiple jobs"):
            batch.owned_records(self.config, [failed, retried, record(page, 7)], more)
        retried["stage"] = "reserved"
        other = record(page, 4)
        other["job"]["message"]["queued_at"] = "2026-10-27T09:00:00Z"
        other["job"]["engine"]["timeout_secs"] = 600
        stray = record(page, 5)
        child = record(page, 6)
        child["job"].update(v=2, attempt=1, retry_of=failed["job"]["id"])
        child["retry"] = {"previous_job": failed["job"]["id"], "previous_attempt": 0, "app_version_num": 27}
        refused = (
            ([failed, retried], None, "multiple jobs"),
            ([failed, retried], {}, "multiple jobs"),
            ([failed, retried], {failed["job"]["id"]: {**entry, "timeout_secs": 1800}}, "multiple jobs"),
            ([failed, retried], {failed["job"]["id"]: {**entry, "queued_at": "2026-10-28T00:00:00Z"}},
             "multiple jobs"),
            ([failed, retried], {failed["job"]["id"]: {**entry, "page": "sn1/1900-01-01/ed-1/seq-1"}},
             "multiple jobs"),
            # Two jobs for the recorded message; or one more job no retry explains.
            ([failed, retried, other], {failed["job"]["id"]: {**entry, "timeout_secs": 600}}, "multiple jobs"),
            ([failed, retried, stray], retries, "multiple jobs"),
            # A reviewed retry of the dead-lettered job too.
            ([failed, retried, child], retries, "branching"),
        )
        for rows, given, error in refused:
            with self.subTest(rows=[row["job"]["id"][-1] for row in rows], given=given):
                with self.assertRaisesRegex(ValueError, error):
                    batch.owned_records(self.config, rows, given)
        # Its job must not have finished well: only a failed one gives way.
        failed["stage"] = "published"
        with self.assertRaisesRegex(ValueError, "multiple jobs"):
            batch.owned_records(self.config, [failed, retried], retries)
        failed["stage"] = "failed"
        failed["job"]["engine"]["image"] = "sha256:" + "b" * 64
        with self.assertRaisesRegex(ValueError, "different allocation/image"):
            batch.owned_records(self.config, [failed, retried], retries)
        # Without a retry, a page's second root is reported first, as before #1417.
        with self.assertRaisesRegex(ValueError, "multiple jobs"):
            batch.owned_records(self.config, [failed, retried], None)

    def test_reviewed_retry_lineage_is_owned_but_never_automatically_submitted(self):
        page = self.config["pages"][0]["page"]
        self.config["pages"] = self.config["pages"][:1]
        parent = record(page, 1, "failed")
        child = record(page, 2)
        child["job"].update(v=2, attempt=1, retry_of=parent["job"]["id"])
        child["job"]["engine"]["image"] = "sha256:" + "b" * 64
        child["retry"] = {"previous_job": parent["job"]["id"], "previous_attempt": 0,
                          "app_version_num": 27}
        self.fake.rows = [child, parent]
        self.assertEqual(batch.owned_records(self.config, self.fake.rows), {page: child})
        self.tick()
        self.assertEqual(self.fake.actions, [])
        self.fake.jobs[child["job"]["id"]] = {
            "stage": "submitted", "spool": "/project/usnmocr/results/one"}
        child["stage"] = "submitted"
        self.tick()
        self.assertEqual(self.fake.actions, [("collect", child["job"]["id"])])
        self.assertEqual(parent["stage"], "failed")
        branch = copy.deepcopy(child)
        branch["job"]["id"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "branching"):
            batch.owned_records(self.config, [parent, child, branch])

    def test_a_retry_lineage_of_a_page_outside_the_allocation_is_refused(self):
        # #1981: on 14 Nov a drain plan with no claims was given twelve retry children (and
        # their parents, written back from an archive). The refusal is the allocation check,
        # whatever the child's image: a plan owns journals only of pages it holds.
        page = self.config["pages"][0]["page"]
        parent = record(page, 1, "failed")
        child = record(page, 2)
        child["job"].update(v=2, attempt=1, retry_of=parent["job"]["id"])
        child["retry"] = {"previous_job": parent["job"]["id"], "previous_attempt": 0,
                          "app_version_num": 27}
        self.config["pages"] = []  # what a queue-fed plan restores from no claims
        for image in (self.config["image"], "sha256:" + "b" * 64):
            child["job"]["engine"]["image"] = image
            for rows in ([parent, child], [child], [parent]):
                with self.assertRaisesRegex(ValueError, "different allocation/image"):
                    batch.owned_records(self.config, rows)

    def test_the_bridge_reported_existing_workunit_cap_applies(self):
        # Finished workunits stay in the database for delete_delay_hours, so the bridge reports
        # its own existing-workunit cap (#1483); the controller checks and warns against it.
        self.tick()
        extra = {format(n, "064x") for n in range(0x100, 0x108)}
        over = copy.deepcopy(self.fake)
        over.extra_existing = extra
        with patch.object(batch, "MAX_JOBS", 6), self.assertRaisesRegex(ValueError, "existing workunit"):
            batch.tick(self.config, copy.deepcopy(self.state), over, lambda: None, NOW)
        reported = copy.deepcopy(self.fake)
        reported.extra_existing = extra
        inventory = reported.inventory
        reported.inventory = lambda: {**inventory(), "existing_jobs_limit": 12}
        stderr = io.StringIO()
        with patch.object(batch, "MAX_JOBS", 6), contextlib.redirect_stderr(stderr):
            batch.tick(self.config, copy.deepcopy(self.state), reported, lambda: None, NOW)
        caps = {json.loads(line)["cap"]: json.loads(line)["limit"] for line in stderr.getvalue().splitlines()}
        self.assertEqual(caps.get("existing_workunits"), 12)
        for limit in (0, batch.MAX_EXISTING_WORKUNITS_CEILING + 1, "12"):
            bad = copy.deepcopy(self.fake)
            bad.inventory = (lambda value: lambda: {**inventory(), "existing_jobs_limit": value})(limit)
            with self.assertRaisesRegex(ValueError, "existing workunit limit"):
                batch.tick(self.config, copy.deepcopy(self.state), bad, lambda: None, NOW)

    def test_the_raw_workunit_count_warns_when_bundles_add_no_pages(self):
        # Bundles whose journals are gone are rows towards the cap with no pages (#1483).
        self.tick()
        rows = copy.deepcopy(self.fake)
        inventory = rows.inventory
        rows.inventory = lambda: {**inventory(), "existing_jobs_limit": 10, "existing_workunits": 9}
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            batch.tick(self.config, copy.deepcopy(self.state), rows, lambda: None, NOW)
        warned = [json.loads(line) for line in stderr.getvalue().splitlines()]
        self.assertIn(("existing_workunits", 9, 10),
                      [(w["cap"], w["count"], w["limit"]) for w in warned])
        for count in (-1, 11, "9"):
            bad = copy.deepcopy(self.fake)
            bad.inventory = (lambda value: lambda: {**inventory(), "existing_jobs_limit": 10,
                                                    "existing_workunits": value})(count)
            with self.assertRaisesRegex(ValueError, "existing workunit inventory"):
                batch.tick(self.config, copy.deepcopy(self.state), bad, lambda: None, NOW)

    def test_caps_past_eighty_percent_warn_without_changing_the_tick(self):
        self.tick()
        quiet, warned = copy.deepcopy(self.fake), copy.deepcopy(self.fake)
        quiet_state, warned_state = copy.deepcopy(self.state), copy.deepcopy(self.state)
        extra = {format(n, "064x") for n in range(0x100, 0x108)}
        quiet.extra_existing = warned.extra_existing = extra
        inventory = warned.inventory
        warned.inventory = lambda: {**inventory(), "spool_entries": 72001, "spool_entries_limit": 90000}

        def run(fake, state, limit):
            stderr = io.StringIO()
            with patch.object(batch, "MAX_JOBS", limit), contextlib.redirect_stderr(stderr):
                event = batch.tick(self.config, state, fake, lambda: None, NOW)
            return event, [json.loads(line) for line in stderr.getvalue().splitlines()]

        quiet_event, quiet_lines = run(quiet, quiet_state, 100)
        self.assertEqual(quiet_lines, [])
        warned_event, warned_lines = run(warned, warned_state, 12)
        # The soft cap's marks scale with MAX_JOBS; nothing else may differ.
        for event in (quiet_event, warned_event):
            del event["journal_high"], event["journal_low"]
        self.assertEqual((warned_event, warned.actions, warned_state), (quiet_event, quiet.actions, quiet_state))
        self.assertEqual({(line["event"], line["at"]) for line in warned_lines},
                         {("boinc_batch_cap_warning", int(NOW))})
        self.assertEqual(len(warned_lines), 2)
        self.assertEqual({line["cap"]: (line["count"], line["limit"]) for line in warned_lines},
                         {"existing_workunits": (10, 12), "spool_entries": (72001, 90000)})
        with contextlib.redirect_stderr(io.StringIO()) as stderr:
            batch.warn_near_cap("claims", 8000, 10000)
            batch.warn_near_cap("claims", 8001, 10000)
        self.assertEqual([json.loads(line)["count"] for line in stderr.getvalue().splitlines()], [8001])

    def test_drain_does_not_allocate_or_dispatch(self):
        event = self.tick(drain=True)
        self.assertTrue(event["draining"])
        self.assertTrue(event["backpressure"])
        self.assertEqual(event["selected"], 0)
        self.assertEqual(self.fake.actions, [])

    def test_drain_collects_and_can_resume_same_allocation(self):
        self.tick()
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        self.fake.actions.clear()
        event = self.tick(drain=True)
        self.assertEqual(event["published"], 2)
        self.assertEqual(event["selected"], 2)
        self.assertEqual([action[0] for action in self.fake.actions], ["collect", "collect"])
        self.assertFalse(self.tick()["draining"])
        self.assertEqual(len(self.state["selected"]), 4)

    def test_drain_preserves_unexported_and_reserved_allocations(self):
        self.state["selected"] = {self.config["pages"][0]["page"]: NOW}
        self.fake.rows = [record(self.config["pages"][1]["page"], 1)]
        self.tick(drain=True)
        self.assertEqual(len(self.state["selected"]), 2)
        self.assertEqual(self.fake.actions, [])
        self.assertEqual(self.fake.rows[0]["stage"], "reserved")

    def test_drain_still_reports_uncertain_submissions(self):
        self.fake.rows = [record(self.config["pages"][0]["page"], 1)]
        self.fake.jobs["0" * 63 + "1"] = {"stage": "submitting", "spool": None}
        with self.assertRaisesRegex(ValueError, "uncertain"):
            self.tick(drain=True)
        self.assertEqual(self.fake.actions, [])

    def test_drain_does_not_bypass_trust_failure(self):
        self.tick()
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        self.fake.hold = True
        with self.assertRaisesRegex(RuntimeError, "trust"):
            self.tick(drain=True)

    def test_collect_logs_the_pages_it_published_before_the_tick_ends(self):
        self.tick()
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            event = self.tick()
        lines = [json.loads(line) for line in err.getvalue().splitlines() if line.startswith("{")]
        collected = [line for line in lines if line["event"] == "boinc_batch_collected"]
        self.assertEqual([(line["pages"], line["plan"], line["at"], line["published"], line["previous"])
                          for line in collected],
                         [(event["newly_published"], self.config["plan"], event["at"], event["published"],
                           event["published"] - event["newly_published"])])
        quiet = io.StringIO()
        with contextlib.redirect_stderr(quiet):
            self.tick()
        self.assertNotIn("boinc_batch_collected", quiet.getvalue())

    def test_full_feed_collect_refill_and_replay(self):
        first = self.tick()
        self.assertEqual(first["selected"], 2)
        self.assertEqual(len(self.fake.jobs), 2)
        second = self.tick()
        self.assertEqual(second["selected"], 4)
        actions = len(self.fake.actions)
        self.assertTrue(self.tick()["backpressure"])
        self.assertEqual(len(self.fake.actions), actions)
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        third = self.tick()
        self.assertEqual(third["newly_published"], 2)
        self.assertEqual(third["selected"], 4)
        self.assertEqual(third["collection_backlog"], 2)
        fourth = self.tick()
        self.assertEqual(fourth["newly_published"], 2)
        self.assertEqual(self.tick()["published"], 4)
        self.assertEqual(len([action for action in self.fake.actions if action[0] == "submit"]), 5)

    def test_a_backlog_tick_refills_only_when_asked_and_nothing_is_unsent(self):
        # --backlog-refill-when-empty: results waiting to be collected stop the refill, and a
        # collect that leaves a tail on every tick kept the hosts idle for hours.
        self.tick()
        self.tick()
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        base_state, base_fake = copy.deepcopy(self.state), copy.deepcopy(self.fake)

        def run(unsent, **kwargs):
            self.state, self.fake = copy.deepcopy(base_state), copy.deepcopy(base_fake)
            return batch.tick(self.config, self.state, self.fake, lambda: None, NOW,
                              server_status=status_xml(ocr_unsent=unsent), **kwargs)

        for unsent, flag in ((0, False), (5, True)):
            event = run(unsent, backlog_refill_when_empty=flag)
            self.assertEqual((event["collection_backlog"], event["backpressure_reason"]),
                             (2, "collection_backlog"))
            self.assertEqual(len(self.fake.jobs), len(base_fake.jobs))  # nothing exported or submitted
        event = run(0, backlog_refill_when_empty=True)
        self.assertEqual(event["collection_backlog"], 2)
        self.assertNotEqual(event["backpressure_reason"], "collection_backlog")
        self.assertGreater(len(self.fake.jobs), len(base_fake.jobs))  # the refill exported and submitted more pages

    def test_a_backlog_tick_refills_under_the_tail_limit(self):
        # --backlog-refill-under: a plan with thousands of pages out has results arriving during
        # every collect, so it refilled only when BOINC had nothing unsent.
        self.tick()
        self.tick()
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        base_state, base_fake = copy.deepcopy(self.state), copy.deepcopy(self.fake)

        def run(**kwargs):
            self.state, self.fake = copy.deepcopy(base_state), copy.deepcopy(base_fake)
            return batch.tick(self.config, self.state, self.fake, lambda: None, NOW,
                              server_status=status_xml(ocr_unsent=5), **kwargs)

        event = run(backlog_refill_under=1)  # two wait: collection is behind
        self.assertEqual((event["collection_backlog"], event["backpressure_reason"]),
                         (2, "collection_backlog"))
        self.assertEqual(len(self.fake.jobs), len(base_fake.jobs))
        for limit in (2, 3):
            event = run(backlog_refill_under=limit)
            self.assertEqual(event["collection_backlog"], 2)
            self.assertNotEqual(event["backpressure_reason"], "collection_backlog")
            self.assertGreater(len(self.fake.jobs), len(base_fake.jobs))
        for bad in (0, -1, True, 2.0, batch.MAX_JOBS + 1):
            with self.assertRaisesRegex(ValueError, "--backlog-refill-under is 1 to"):
                run(backlog_refill_under=bad)
        # Either flag alone opens the refill. With both, the limit applies only while BOINC has
        # work to send: hosts with nothing unsent are fed however far collection is behind.
        event = run(backlog_refill_under=1, backlog_refill_when_empty=True)
        self.assertEqual(event["backpressure_reason"], "collection_backlog")
        self.state, self.fake = copy.deepcopy(base_state), copy.deepcopy(base_fake)
        event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW,
                           server_status=status_xml(ocr_unsent=0), backlog_refill_under=1,
                           backlog_refill_when_empty=True)
        self.assertNotEqual(event["backpressure_reason"], "collection_backlog")
        self.assertGreater(len(self.fake.jobs), len(base_fake.jobs))

    def waiting(self):
        """Two pages out with their results waiting, and `run`, which ticks a copy of that."""
        self.tick()
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        base = copy.deepcopy((self.state, self.fake))

        def run(unsent=5, fresh=True, prepare=lambda fake: None, **kwargs):
            if fresh:
                self.state, self.fake = copy.deepcopy(base)
            prepare(self.fake)
            self.fake.actions, self.saved = [], []
            if unsent is not None:
                kwargs["server_status"] = status_xml(ocr_unsent=unsent)
            return batch.tick(self.config, self.state, self.fake,
                              lambda: self.saved.append(copy.deepcopy(self.state)), NOW, **kwargs)

        return run

    def kinds(self):
        return [kind for kind, _ in itertools.groupby(action[0] for action in self.fake.actions)]

    def test_a_low_queue_is_refilled_before_the_collect_only_when_asked(self):
        run = self.waiting()
        waiting = sorted(self.fake.jobs)
        event = run()
        self.assertEqual(self.kinds()[0], "collect")
        self.assertNotIn("refill_first", event)
        event = run(refill_first_under=6)
        self.assertEqual(self.kinds(), ["export", "submit", "collect"])
        self.assertEqual(sorted(job for kind, job in self.fake.actions if kind == "collect"), waiting)
        self.assertIs(event["refill_first"], True)
        self.assertEqual((event["newly_published"], event["collection_backlog"]), (2, 0))
        self.assertNotIn("refill_first", self.state)
        # The limit is "fewer than": at it, and without a status that can say, collect goes first.
        for unsent in (5, None):
            event = run(unsent, refill_first_under=5)
            self.assertEqual(self.kinds()[0], "collect")
            self.assertIs(event["refill_first"], False)
        # A drain never refills, so there is nothing to put first.
        self.assertIs(run(0, refill_first_under=5, drain=True)["refill_first"], False)
        self.assertEqual(self.kinds(), ["collect"])

    def test_a_refill_that_fails_leaves_the_next_tick_to_collect_first(self):
        # Or a claim that fails on every tick would keep finished results uncollected for good.
        run = self.waiting()

        def crash(fake):
            fake.crash_export = True

        with self.assertRaisesRegex(RuntimeError, "interrupted export"):
            run(refill_first_under=6, prepare=crash)
        self.assertNotIn("collect", self.kinds())
        self.assertIs(self.saved[-1]["refill_first"], True)
        event = run(fresh=False, refill_first_under=6)
        self.assertEqual(self.kinds()[0], "collect")
        self.assertIs(event["refill_first"], False)
        self.assertNotIn("refill_first", self.saved[-1])

    def test_a_collect_that_fails_after_the_refill_keeps_the_refill(self):
        run = self.waiting()

        def hold(fake):
            fake.hold = True

        with self.assertRaisesRegex(RuntimeError, "trust gate"):
            run(refill_first_under=6, prepare=hold)
        self.assertEqual(self.kinds(), ["export", "submit", "collect"])
        # The refill was through, so the next tick may put it first again.
        self.assertNotIn("refill_first", self.saved[-1])

    def test_a_page_the_refill_submitted_again_is_not_collected_from_its_old_spool(self):
        # #1059: a bundle failure puts its pages back to reserved with the old spool still named.
        run = self.waiting()
        again, other = sorted(self.fake.jobs)[:2]

        def reserve(fake):
            fake.jobs[again]["stage"] = "reserved"
            next(row for row in fake.rows if row["job"]["id"] == again)["stage"] = "reserved"

        run(refill_first_under=6, prepare=reserve)
        self.assertIn(("submit", again), self.fake.actions)
        self.assertEqual([job for kind, job in self.fake.actions if kind == "collect"], [other])
        # Nor does that old spool count as a result held at collection.
        self.assertEqual(self.state["held_since"], {})

    def test_a_refill_first_tick_collects_the_marker_of_a_job_the_submit_only_settled(self):
        # #2600: submitting an exact-only job makes no workunit. Its journal stays reserved, and
        # only a collect of the terminal marker in its spool settles it.
        run = self.waiting()
        marked = sorted(self.fake.jobs)[0]

        def reserve(fake):
            fake.jobs[marked].update(stage="reserved", spool_failed=True)
            next(row for row in fake.rows if row["job"]["id"] == marked)["stage"] = "reserved"

            def submit(job_id):
                fake.actions.append(("submit", job_id))
                if job_id != marked:
                    fake.jobs[job_id] = {"stage": "submitted", "spool": None}
            fake.submit = submit

        run(refill_first_under=6, prepare=reserve)
        self.assertIn(("collect", marked), self.fake.actions)

    def test_a_job_whose_id_was_given_up_before_waits_for_the_archive(self):
        # The page was given back and reserved again under the same job id, and the server still
        # has the marker of the reservation that it gave up.
        for stamp, collected in (("s1", True), ("s2", False), (None, True)):
            with self.subTest(stamp=stamp):
                self.setUp()
                run = self.waiting()
                marked = sorted(self.fake.jobs)[0]

                def reserve(fake, marked=marked, stamp=stamp):
                    fake.jobs[marked].update(stage="reserved", spool_failed=True, refused_stamp="s1")
                    row = next(row for row in fake.rows if row["job"]["id"] == marked)
                    row["stage"] = "reserved"
                    if stamp:
                        row["stamp"] = stamp

                    def submit(job_id):
                        fake.actions.append(("submit", job_id))
                        if job_id != marked:
                            fake.jobs[job_id] = {"stage": "submitted", "spool": None}
                    fake.submit = submit

                run(refill_first_under=6, prepare=reserve)
                self.assertEqual(("collect", marked) in self.fake.actions, collected)
                if not collected:
                    self.assertNotIn(("submit", marked), self.fake.actions)

    def test_a_refill_first_tick_saves_refilling_from_after_its_collect(self):
        # The two waiting results fill the target of 2 until the collect publishes them. Saved
        # before it, `refilling` would be False with nothing left out.
        run = self.waiting()
        run(refill_first_under=6, high_watermark=2, low_watermark=2)
        self.assertEqual({row["stage"] for row in self.fake.rows}, {"published"})
        self.assertIs(self.state["refilling"], True)

    def test_a_refill_first_tick_at_its_high_mark_keeps_the_refilling_it_came_in_with(self):
        # One job running and one waiting reach the high mark of 2, so this tick refills nothing.
        # The collect leaves 1, between the marks, where the next tick goes by the saved state.
        run = self.waiting()
        for came_in in (True, False):
            def prepare(fake, came_in=came_in):
                fake.jobs[sorted(fake.jobs)[1]]["spool"] = None
                self.state["refilling"] = came_in
            with self.subTest(came_in=came_in):
                run(refill_first_under=6, low_watermark=0, high_watermark=2, prepare=prepare)
                self.assertEqual(self.kinds(), ["collect"])
                self.assertEqual([row["stage"] for row in self.fake.rows].count("published"), 1)
                self.assertIs(self.state["refilling"], came_in)

    def test_a_collect_that_fails_part_way_after_the_refill_keeps_the_refilling(self):
        # The same high mark, but the collect publishes one result and then fails. The next tick
        # finds itself between the marks, and a saved False would stop its refill there.
        run = self.waiting()
        for came_in in (True, False):
            def prepare(fake, came_in=came_in):
                self.state["refilling"] = came_in

                def collect_batch(pairs, budget_seconds=None):
                    if pairs:
                        fake.collect(*pairs[0])
                        raise RuntimeError("collect failed")
                fake.collect_batch = collect_batch
            with self.subTest(came_in=came_in):
                with self.assertRaisesRegex(RuntimeError, "collect failed"):
                    run(refill_first_under=6, low_watermark=0, high_watermark=2, prepare=prepare)
                self.assertEqual(self.kinds(), ["collect"])
                self.assertIs(self.saved[-1]["refilling"], came_in)

    def test_a_budgeted_collect_starts_after_the_last_job_tried(self):
        # Or a first group that fails on every tick keeps the ones after it uncollected.
        run = self.waiting()
        first, second = sorted(self.fake.jobs)[:2]
        tried = []

        def failing_first(fake):
            def collect_batch(pairs, budget_seconds=None):
                if not pairs:
                    return pairs
                tried.append(pairs[0][0])
                if pairs[0][0] == first:
                    error = RuntimeError("collect failed")
                    error.tried = pairs[:1]
                    raise error
                fake.collect(*pairs[0])
                return pairs[:1]
            fake.collect_batch = collect_batch

        with self.assertRaisesRegex(RuntimeError, "collect failed"):
            run(collect_budget_secs=60, prepare=failing_first)
        self.assertEqual(self.saved[-1]["collect_after"], first)
        run(fresh=False, collect_budget_secs=60)
        self.assertEqual(self.state["collect_after"], second)
        with self.assertRaisesRegex(RuntimeError, "collect failed"):
            run(fresh=False, collect_budget_secs=60)
        self.assertEqual(tried, [first, second, first])

    def test_a_tick_leaves_what_the_collect_budget_did_not_reach(self):
        run = self.waiting()
        budgets = []

        def one_only(fake):
            def collect_batch(pairs, budget_seconds=None):
                budgets.append(budget_seconds)
                if not pairs:
                    return pairs
                fake.collect(*pairs[0])
                return pairs[:1]
            fake.collect_batch = collect_batch

        event = run(collect_budget_secs=60, prepare=one_only)
        self.assertEqual((event["newly_published"], event["collection_backlog"]), (1, 1))
        self.assertEqual(budgets, [60])

    def test_refill_first_and_the_collect_budget_are_checked(self):
        run = self.waiting()
        for name, flag, most in (("refill_first_under", "--refill-first-under", batch.MAX_JOBS),
                                 ("collect_budget_secs", "--collect-budget-secs", batch.MAX_COLLECT_BUDGET_SECS)):
            for bad in (0, -1, True, 2.0, most + 1):
                with self.subTest(flag=flag, bad=bad), self.assertRaisesRegex(ValueError, f"{flag} is 1 to {most}"):
                    run(**{name: bad})
            for app in (batch.NATIVE_APP_NAME, batch.SURYA_APP_NAME):
                with self.subTest(flag=flag, app=app), \
                        self.assertRaisesRegex(ValueError, f"{flag} is for container OCR plans"):
                    batch.validate_refill_first({"app": app}, **{
                        "refill_first_under": None, "collect_budget_secs": None, name: 1})

    def test_interrupted_export_recovers_authoritative_records(self):
        self.fake.crash_export = True
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.tick()
        self.assertEqual(len(self.saved[-1]["selected"]), 2)
        self.tick()
        self.assertEqual(len(self.fake.jobs), 2)
        self.tick()
        self.assertEqual(len(self.fake.jobs), 4)
        self.assertEqual(len({row["job"]["id"] for row in self.fake.rows}), 4)

    def test_jobs_the_server_refused_are_submitted_last_and_the_oldest_refusal_first(self):
        # docs/boinc/server/job-gate.md: a refused job stays reserved. Four of them at the front of
        # the plan must not take every place of every tick.
        self.config["pages"] = self.config["pages"][:5]
        self.config.update(batch_size=1, max_pending=1)
        self.fake.rows = [record(page["page"], n) for n, page in enumerate(self.config["pages"], 1)]
        jobs = [row["job"]["id"] for row in self.fake.rows]
        clock = iter(range(10, 60))

        def submit(job_id):
            self.fake.actions.append(("submit", job_id))
            if job_id in jobs[:4]:
                self.fake.jobs[job_id] = {"stage": "reserved", "spool": None,
                                          "refused_at": f"2026-12-21T10:00:{next(clock)}+00:00"}
            else:
                self.fake.jobs[job_id] = {"stage": "published", "spool": None}
                self.fake.rows[4]["stage"] = "published"

        with patch.object(self.fake, "submit", submit):
            for _ in range(7):
                self.tick()
        sent = [job for action, job in self.fake.actions if action == "submit"]
        self.assertEqual(sent[:5], jobs)
        self.assertEqual(sent[5:], jobs[:2])

    def test_uncertain_submission_never_resubmits_or_allocates(self):
        self.fake.crash_submit = True
        with self.assertRaises(RuntimeError):
            self.tick()
        actions = len(self.fake.actions)
        with self.assertRaisesRegex(ValueError, "uncertain"):
            self.tick()
        self.assertEqual(len(self.fake.actions), actions)
        self.assertEqual(len(self.state["selected"]), 2)

    def other_plan_submitting(self):
        row = record("sibling-page", 900, "submitting")
        row["plan"] = "queue-feed-13"
        self.fake.rows.append(row)
        self.fake.jobs[row["job"]["id"]] = {"stage": "submitting", "spool": None}
        return row

    def test_another_plans_submit_in_flight_defers_allocation_without_failing(self):
        # 29 Nov: native-feed-7 read the inventory while queue-feed-13 was submitting, and failed
        # with "uncertain server submission". Another plan's submit isn't this plan's uncertainty:
        # the tick goes on and allocates nothing fresh, as the global cap's view is short.
        self.other_plan_submitting()
        event = self.tick()
        self.assertEqual([a for a in self.fake.actions if a[0] in ("export", "submit")], [])
        self.assertEqual(event["plan"], self.config["plan"])
        # Once it is submitted, the next tick allocates as usual.
        for job in self.fake.jobs.values():
            job["stage"] = "submitted"
        self.tick()
        self.assertTrue(any(a[0] == "export" for a in self.fake.actions))

    def test_the_admission_inventory_lets_allocation_go_on_once_the_other_submit_is_done(self):
        row = self.other_plan_submitting()
        fake = self.fake

        class Admitted:
            waited = 0.0

            def acquire(self):
                fake.jobs[row["job"]["id"]]["stage"] = "submitted"  # the other plan's submit finished
                row["stage"] = "submitted"
                return True

            def release(self):
                pass

        batch.tick(self.config, self.state, self.fake, lambda: None, NOW, admission=Admitted())
        self.assertTrue(any(a[0] == "export" for a in self.fake.actions))

    def test_preselected_pages_are_not_exported_while_another_plan_submits(self):
        # Review: pages selected on an earlier tick (an export that broke off) wait too.
        self.fake.crash_export = True
        with self.assertRaises(RuntimeError):
            self.tick()
        self.fake.crash_export = False
        self.assertEqual(len(self.state["selected"]), 2)
        self.other_plan_submitting()
        self.fake.actions.clear()
        self.tick()
        self.assertEqual([a for a in self.fake.actions if a[0] in ("claim", "export", "submit")], [])

    def test_a_submit_that_began_after_the_first_read_is_seen_under_the_admission_lock(self):
        # Review: the first inventory shows nothing in flight; the admission lock's fresh one does.
        for plan, raises in (("queue-feed-13", False), ("batch-test", True)):
            with self.subTest(plan=plan):
                self.setUp()
                fake, page = self.fake, self.config["pages"][0]["page"]

                class Admitted:
                    waited = 0.0

                    def acquire(self):
                        row = record("late-page" if plan != "batch-test" else page, 901, "submitting")
                        row["plan"] = plan
                        fake.rows.append(row)
                        fake.jobs[row["job"]["id"]] = {"stage": "submitting", "spool": None}
                        return True

                    def release(self):
                        pass

                if raises:
                    with self.assertRaisesRegex(ValueError, "uncertain server submission"):
                        batch.tick(self.config, self.state, fake, lambda: None, NOW, admission=Admitted())
                else:
                    batch.tick(self.config, self.state, fake, lambda: None, NOW, admission=Admitted())
                    self.assertEqual([a for a in fake.actions if a[0] in ("export", "submit")], [])

    def test_a_submitting_job_no_journal_names_is_still_uncertain(self):
        self.fake.jobs["0" * 63 + "9"] = {"stage": "submitting", "spool": None}
        with self.assertRaisesRegex(ValueError, "uncertain server submission"):
            self.tick()

    def test_interrupted_pull_reserved_server_record_can_resume(self):
        self.fake.rows = [record(self.config["pages"][0]["page"], 1)]
        self.fake.jobs["0" * 63 + "1"] = {"stage": "reserved", "spool": None}
        self.tick()
        self.assertIn(("submit", "0" * 63 + "1"), self.fake.actions)

    def test_recovered_reservations_cannot_bypass_new_global_backlog(self):
        self.fake.crash_export = True
        with self.assertRaises(RuntimeError):
            self.tick()
        self.fake.other = 4
        self.tick()
        self.assertEqual(self.fake.jobs, {})
        self.fake.other = 3
        self.tick()
        self.assertEqual(len(self.fake.jobs), 1)
        self.assertEqual(len(self.state["selected"]), 2)

    def test_other_apps_backpressure_and_no_hosts(self):
        self.fake.other = 4
        self.assertTrue(self.tick()["backpressure"])
        self.assertEqual(self.fake.actions, [])
        self.fake.other = 0
        self.fake.hosts = 0
        self.assertEqual(self.tick()["target_pending"], 0)
        self.assertEqual(self.fake.actions, [])

    def test_external_reserved_work_consumes_headroom(self):
        external = record("different/page", 9)
        external["plan"] = "external"
        self.fake.rows = [external]
        self.config["max_pending"] = 1
        self.tick()
        self.assertEqual(self.fake.actions, [])

    def test_assimilated_but_incomplete_output_still_consumes_capacity(self):
        self.tick()
        self.tick()
        self.fake.assimilated = set(self.fake.jobs)
        actions = len(self.fake.actions)
        event = self.tick()
        self.assertEqual(event["observed_pending"], 4)
        self.assertTrue(event["backpressure"])
        self.assertEqual(len(self.fake.actions), actions)
        self.assertEqual(len(self.state["selected"]), 4)

    def test_collection_continues_without_hosts(self):
        self.tick()
        self.fake.hosts = 0
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        event = self.tick()
        self.assertEqual(event["published"], 2)
        self.assertEqual(len(self.state["selected"]), 2)

    def test_trust_hold_and_terminal_failures_stop_feed(self):
        self.tick()
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        self.fake.hold = True
        with self.assertRaisesRegex(RuntimeError, "trust"):
            self.tick()
        self.assertEqual(len(self.state["selected"]), 2)
        self.fake.hold = False
        self.fake.terminal = True
        with self.assertRaisesRegex(ValueError, "terminal"):
            self.tick()
        self.assertEqual(len(self.state["selected"]), 2)

    def test_results_kept_by_a_held_scope_are_settled_and_the_feed_carries_on(self):
        self.tick()
        submitted = sorted(self.fake.jobs)
        self.assertEqual(len(submitted), 2)
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        self.fake.scope_held = True
        event = self.tick()
        self.assertEqual([a for a in self.fake.actions if a[0] == "collect"],
                         [("collect", job_id) for job_id in submitted])
        self.assertTrue(all(row["stage"] != "published" and row["held"] for row in self.fake.rows
                            if row["job"]["id"] in submitted))
        self.assertEqual((event["scope_held"], event["collection_backlog"], event["collection_held"],
                          event["published"]), (2, 0, 0, 0))
        # Settled: never collected again, and the feed refills past them.
        self.fake.actions.clear()
        event = self.tick()
        self.assertFalse(any(a[0] == "collect" for a in self.fake.actions))
        self.assertTrue(any(a[0] == "submit" for a in self.fake.actions))
        self.assertEqual((event["scope_held"], event["collection_backlog"]), (2, 0))
        self.assertGreater(len(self.state["selected"]), 2)
        # Collected again by hand once the hold is lifted: published, no longer held.
        for row in self.fake.rows:
            if row["job"]["id"] in submitted:
                row["stage"], row["held"] = "published", None
        event = self.tick()
        self.assertEqual((event["scope_held"], event["published"]), (0, 2))

    def test_allocation_or_pin_collision_is_operator_gate(self):
        self.fake.rows = [record(self.config["pages"][0]["page"], 1)]
        self.fake.rows[0]["job"]["engine"]["image"] = "sha256:" + "b" * 64
        with self.assertRaisesRegex(ValueError, "migration"):
            self.tick()
        self.assertEqual(self.fake.actions, [])

    def test_other_plan_same_page_cannot_overwrite_original_journal(self):
        original = record(self.config["pages"][0]["page"], 1, "submitted")
        original.update(plan="original-owner", stamp="original-timestamp")
        self.fake.rows = [copy.deepcopy(original)]
        # A fixed page list still refuses, naming the page and the other plan (#1685).
        with self.assertRaisesRegex(ValueError, r"page sn12345678/1900-01-01/ed-1/seq-1 is already "
                                                r"allocated to another plan \(original-owner\)"):
            self.tick()
        self.assertEqual(self.fake.rows, [original])
        self.assertEqual(self.fake.actions, [])
        self.assertNotIn("selected", self.state)

    def test_sql_workunit_with_missing_or_stale_bridge_journal_is_not_resubmitted(self):
        job_id = "0" * 63 + "1"
        self.fake.rows = [record(self.config["pages"][0]["page"], 1)]
        self.fake.extra_pending = {job_id}
        for remote in (None, {"stage": "reserved", "spool": None}):
            with self.subTest(remote=remote):
                self.fake.jobs = {} if remote is None else {job_id: remote}
                with self.assertRaisesRegex(ValueError, "SQL/journal mismatch"):
                    self.tick()
                self.assertEqual(self.fake.actions, [])
                self.assertNotIn("selected", self.state)

    def test_sql_orphan_discovered_after_export_is_not_submitted(self):
        self.fake.extra_pending = {"0" * 63 + "1"}
        with self.assertRaisesRegex(ValueError, "SQL/journal mismatch"):
            self.tick()
        self.assertEqual(self.fake.jobs, {})
        self.assertFalse(any(action[0] == "submit" for action in self.fake.actions))

    def test_completed_sql_work_with_missing_or_stale_journal_is_not_replayed(self):
        job_id = "0" * 63 + "1"
        self.fake.rows = [record(self.config["pages"][0]["page"], 1)]
        self.fake.extra_existing = {job_id}
        for remote in (None, {"stage": "reserved", "spool": None}):
            with self.subTest(remote=remote):
                self.fake.jobs = {} if remote is None else {job_id: remote}
                with self.assertRaisesRegex(ValueError, "SQL/journal mismatch"):
                    self.tick()
                self.assertEqual(self.fake.actions, [])
                self.assertNotIn("selected", self.state)

    def test_a_page_requested_again_under_the_job_id_of_its_failed_first_attempt_is_not_submitted(self):
        # #2339: a first attempt's id leaves out the plan and the queue time, so a page given back
        # and requested again can be exported under the id of the attempt that failed. BOINC still
        # has that workunit and the bridge its failed journal.
        job_id = "0" * 63 + "1"
        self.fake.rows = [record(self.config["pages"][0]["page"], 1)]
        self.fake.jobs = {job_id: {"stage": "failed", "spool": None}}
        self.fake.extra_existing = {job_id}
        with self.assertRaisesRegex(ValueError, f"SQL/journal mismatch for job {job_id}"):
            self.tick()
        self.assertEqual(self.fake.actions, [])
        # With the workunit row gone and the bridge journal kept, the tick runs and still does
        # not submit the job: the bridge's journal is past reservation.
        self.fake.extra_existing = set()
        self.tick()
        self.assertFalse(any(action[0] == "submit" and job_id in str(action) for action in self.fake.actions))
        self.assertEqual(self.fake.rows[0]["stage"], "reserved")

    def test_a_page_requested_again_under_the_job_id_of_an_archived_published_run_is_not_submitted(self):
        # The history archive takes a published page's journals and spools but leaves BOINC its
        # workunit. The same page queued again with the same batch, language, reason and score is
        # exported under the same first-attempt id, at reserved, with no bridge journal left.
        job_id = "0" * 63 + "1"
        page = self.config["pages"][0]["page"]
        self.fake.rows = [record(page, 1)]
        self.fake.extra_existing = {job_id}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        archive = Path(tmp.name)
        run = archive / "batches" / "0581"
        journal = run / "handoff" / "dispatch" / "jobs" / job_id / "record.json"
        journal.parent.mkdir(parents=True)
        (run / "receipts").mkdir()
        (run / "manifest.json").write_text(json.dumps({"plan": "batch-test", "pages": 1}))
        digest = hashlib.sha256((run / "manifest.json").read_bytes()).hexdigest()

        def write(stage="published", dispatch=True, bridge=True):
            journal.write_text(json.dumps(record(page, 1, stage)))
            for name, complete in (("dispatch.json", dispatch), ("bridge.json", bridge)):
                (run / "receipts" / name).write_text(json.dumps({"complete": complete, "manifest_sha256": digest}))

        def tick(archive_dir):
            return batch.tick(self.config, self.state, self.fake, lambda: None, NOW, archive_dir=archive_dir)

        # Without the archive's word, or with a batch it can't vouch for, the tick stops as before.
        write()
        for case, archive_dir, setup in (
                ("no --archive-dir", None, write),
                ("archive without the job", archive / "elsewhere", write),
                ("dispatch receipt incomplete", archive, lambda: write(dispatch=False)),
                ("bridge receipt incomplete", archive, lambda: write(bridge=False)),
                ("archived run not over", archive, lambda: write(stage="submitted")),
                ("workunit still pending", archive, write),
                ("bridge journal kept", archive, write)):
            with self.subTest(case=case):
                setup()
                self.fake.extra_pending = {job_id} if case == "workunit still pending" else set()
                self.fake.jobs = {job_id: {"stage": "reserved", "spool": None}} if case == "bridge journal kept" else {}
                with self.assertRaisesRegex(ValueError, f"SQL/journal mismatch for job {job_id}"):
                    tick(archive_dir)
                self.assertEqual(self.fake.actions, [])
        self.fake.extra_pending, self.fake.jobs = set(), {}
        self.assertIsNone(batch.archived_published_run(archive, "not-an-id"))
        write()
        self.assertEqual(batch.archived_published_run(archive, job_id), "0581")
        # With it, the job is settled: never submitted, its page not exported again, each tick.
        for _ in range(2):
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                tick(archive)
            events = [json.loads(line) for line in stderr.getvalue().splitlines() if line.startswith("{")]
            self.assertEqual([e["pages"] for e in events if e.get("event") == "boinc_batch_archived_run"],
                             [[{"page": page, "job": job_id, "batch": "0581"}]])
        self.assertFalse([a for a in self.fake.actions if a[0] == "submit" and a[1] == job_id], self.fake.actions)
        self.assertFalse([a for a in self.fake.actions if a[0] == "export" and page in a[1]], self.fake.actions)
        self.assertEqual(self.fake.rows[0]["stage"], "reserved")
        self.assertNotIn("archived_run", self.fake.rows[0])
        self.assertEqual(self.state["archived_runs"], {job_id: "0581"})
        # Once proven it stays settled when the finished workunit row is purged, and is dropped
        # from the state once its journal is no longer reserved.
        self.fake.extra_existing = set()
        with contextlib.redirect_stderr(io.StringIO()):
            tick(archive)
        self.assertFalse([a for a in self.fake.actions if a[0] == "submit" and a[1] == job_id], self.fake.actions)
        self.assertEqual(self.state["archived_runs"], {job_id: "0581"})
        self.fake.rows[0]["stage"] = "published"
        with contextlib.redirect_stderr(io.StringIO()):
            tick(archive)
        self.assertNotIn("archived_runs", self.state)
        self.fake.rows[0]["stage"] = "reserved"
        self.fake.extra_existing = {job_id}
        # Another plan's journal of the same kind is settled too: the global backlog counts every
        # plan's unsettled journals, and this one is no work.
        other = record("sn87654321/1900-01-01/ed-1/seq-1", 99)
        other["plan"] = "batch-other"
        other_id = other["job"]["id"]
        other_journal = run / "handoff" / "dispatch" / "jobs" / other_id / "record.json"
        other_journal.parent.mkdir(parents=True)
        base_fake, base_state = copy.deepcopy(self.fake), copy.deepcopy(self.state)
        base_fake.rows.append(other)
        base_fake.extra_existing = {job_id, other_id}
        pending = {}
        for archived in (False, True):
            if archived:
                other_journal.write_text(json.dumps({**other, "stage": "published"}))
            fake, state = copy.deepcopy(base_fake), copy.deepcopy(base_state)
            with contextlib.redirect_stderr(io.StringIO()):
                pending[archived] = batch.tick(self.config, state, fake, lambda: None, NOW,
                                               archive_dir=archive)["global_pending"]
        self.assertEqual(pending[False] - pending[True], 1, pending)
        # Settled, so its claim isn't renewed: a copy of its message back after the lease is
        # deleted by the claim step, not claimed again by another plan.
        self.assertEqual(batch.settled_messages([self.fake.rows[0]]), {})
        self.assertEqual(batch.settled_messages([{**self.fake.rows[0], "archived_run": "0581"}]),
                         {page.replace("/", "_"): {batch.queue_message_sha256(self.fake.rows[0]["job"]["message"])}})

    def test_a_page_requested_again_under_the_job_id_of_an_archived_failed_job_waits_for_an_operator(self):
        # #2725: the archive took a dead-lettered page's journals but left BOINC its workunit.
        job_id = "0" * 63 + "1"
        page = self.config["pages"][0]["page"]
        self.fake.rows = [record(page, 1)]
        self.fake.extra_existing = {job_id}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        archive = Path(tmp.name)

        def write(number, stage):
            run = archive / "batches" / number
            journal = run / "handoff" / "dispatch" / "jobs" / job_id / "record.json"
            journal.parent.mkdir(parents=True, exist_ok=True)
            (run / "receipts").mkdir(exist_ok=True)
            (run / "manifest.json").write_text(json.dumps({"plan": "batch-test", "pages": 1}))
            digest = hashlib.sha256((run / "manifest.json").read_bytes()).hexdigest()
            journal.write_text(json.dumps(record(page, 1, stage)))
            for name in ("dispatch.json", "bridge.json"):
                (run / "receipts" / name).write_text(json.dumps({"complete": True, "manifest_sha256": digest}))

        def tick():
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                batch.tick(self.config, self.state, self.fake, lambda: None, NOW, archive_dir=archive)
            return [json.loads(line) for line in stderr.getvalue().splitlines() if line.startswith("{")]

        def submitted():
            return [a for a in self.fake.actions if a[0] == "submit" and a[1] == job_id]

        write("0581", "failed")
        self.assertEqual(batch.archived_run_of(archive, job_id), ("0581", "failed"))
        self.assertIsNone(batch.archived_published_run(archive, job_id))
        for _ in range(2):  # the second tick reads it from the state
            events = tick()
            self.assertEqual([e["pages"] for e in events if e.get("event") == "boinc_batch_archived_failed_job"],
                             [[{"page": page, "job": job_id, "batch": "0581"}]])
            self.assertFalse([e for e in events if e.get("event") == "boinc_batch_archived_run"])
            self.assertEqual(self.state["archived_runs"], {job_id: "0581"})
            self.assertEqual(self.state["archived_failed_runs"], {job_id: "0581"})
        self.assertFalse(submitted())
        self.assertFalse([a for a in self.fake.actions if a[0] == "export" and page in a[1]], self.fake.actions)
        self.assertEqual(self.fake.rows[0]["stage"], "reserved")
        # Settled, but no reading: its queue message is never deleted as already read.
        marked = {**self.fake.rows[0], "archived_failed": "0581"}
        self.assertTrue(batch.settled(marked))
        self.assertEqual(batch.settled_messages([marked]), {})
        # Once BOINC has no workunit of that name any more, the job is new work.
        self.fake.extra_existing = set()
        self.fake.rows, self.fake.jobs = self.fake.rows[:1], {}  # room under max_pending
        tick()
        self.assertTrue(submitted(), self.fake.actions)
        self.assertNotIn("archived_failed_runs", self.state)
        self.assertNotIn("archived_runs", self.state)
        # The latest run of the same job counts, however an earlier one ended.
        write("0582", "published")
        self.assertEqual(batch.archived_run_of(archive, job_id), ("0582", "published"))
        self.assertEqual(batch.archived_published_run(archive, job_id), "0582")
        write("0583", "failed")
        self.assertEqual(batch.archived_run_of(archive, job_id), ("0583", "failed"))
        self.assertIsNone(batch.archived_published_run(archive, job_id))
        # Nothing is known while the latest batch isn't proven, whatever an earlier one holds.
        for name in ("bridge.json", "dispatch.json"):
            write("0584", "published")
            receipt = archive / "batches/0584/receipts" / name
            saved = json.loads(receipt.read_text())
            for text in (json.dumps({**saved, "complete": False}),
                         json.dumps({**saved, "manifest_sha256": "0" * 64}), None):
                with self.subTest(receipt=name, text=text):
                    receipt.unlink() if text is None else receipt.write_text(text)
                    self.assertIsNone(batch.archived_run_of(archive, job_id))
                    self.assertIsNone(batch.archived_published_run(archive, job_id))
        write("0584", "reserved")
        self.assertIsNone(batch.archived_run_of(archive, job_id))

    def test_a_retry_with_the_job_id_of_an_archived_failed_retry_does_not_stop_the_tick(self):
        # The page came back after the archive and failed again. Its retry gets the id of the
        # archived one, whose workunit BOINC still has.
        page = self.config["pages"][0]["page"]
        parent, child = record(page, 1, "failed"), record(page, 2)
        child["job"].update(v=2, attempt=1, retry_of=parent["job"]["id"])
        child["retry"] = {"previous_job": parent["job"]["id"], "previous_attempt": 0, "app_version_num": 27}
        job_id = child["job"]["id"]
        self.config["pages"] = self.config["pages"][:1]
        self.fake.rows, self.fake.extra_existing = [child, parent], {job_id}
        with tempfile.TemporaryDirectory() as tmp:
            run = Path(tmp) / "batches/0581"
            journal = run / "handoff/dispatch/jobs" / job_id / "record.json"
            journal.parent.mkdir(parents=True)
            (run / "receipts").mkdir()
            (run / "manifest.json").write_text("{}")
            digest = hashlib.sha256(b"{}").hexdigest()
            for name in ("dispatch.json", "bridge.json"):
                (run / "receipts" / name).write_text(json.dumps({"complete": True, "manifest_sha256": digest}))

            def tick():
                with contextlib.redirect_stderr(io.StringIO()):
                    batch.tick(self.config, self.state, self.fake, lambda: None, NOW, archive_dir=Path(tmp))

            # An archived retry that was published is no reason to go on.
            journal.write_text(json.dumps({**child, "stage": "published"}))
            with self.assertRaisesRegex((RuntimeError, ValueError), "SQL/journal mismatch"):
                tick()
            journal.write_text(json.dumps({**child, "stage": "failed"}))
            for _ in range(2):
                tick()
                self.assertEqual(self.state["archived_failed_runs"], {job_id: "0581"})
            self.assertEqual([a for a in self.fake.actions if a[0] in ("submit", "export")], [])
            self.fake.extra_existing = set()
            tick()
            self.assertNotIn("archived_failed_runs", self.state)

    def test_foreign_assimilated_backlog_blocks_recovered_submissions(self):
        own = [record(self.config["pages"][0]["page"], 1), record(self.config["pages"][1]["page"], 2)]
        foreign = [record("foreign/page-1", 10), record("foreign/page-2", 11)]
        for row in foreign:
            row["plan"] = "foreign-owner"
            self.fake.jobs[row["job"]["id"]] = {"stage": "submitted", "spool": None}
            self.fake.assimilated.add(row["job"]["id"])
        self.fake.rows = own + foreign
        self.fake.other = 2
        event = self.tick()
        self.assertTrue(event["backpressure"])
        self.assertEqual(self.fake.actions, [])
        self.assertFalse(any(job_id in self.fake.jobs for job_id in ("0" * 63 + "1", "0" * 63 + "2")))

    def test_journal_inventory_batches_metadata_and_discards_stale_cache(self):
        directory = Path(tempfile.mkdtemp(prefix="journal-test-"))
        try:
            transport = batch.Transport(self.config, directory)
            rows = [record("page-" + str(number), number) for number in range(1, 129)]
            names = [f'dispatch/jobs/{row["job"]["id"]}/record.json' for row in rows]
            listing = [{"name": name, "etag": '"version-1"'} for name in names]
            stale = directory / "journal-cache" / "stale.json"
            stale.parent.mkdir()
            stale.write_text("{}")

            def download(argv, label):
                self.assertIn("download-batch", argv)
                for name, row in zip(names, rows):
                    path = directory / "journal-cache" / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps(row))
                return ""

            def storage(*args):
                if args[0] == "list":
                    return json.dumps(listing)
                self.assertEqual(args[0], "download")
                self.assertFalse((directory / "journal-snapshot.json").exists())
                name = args[args.index("--name") + 1]
                path = Path(args[args.index("--file") + 1])
                path.write_text(json.dumps(rows[names.index(name)]))
                return ""

            with patch.object(transport, "az", side_effect=storage) as az, \
                    patch.object(transport, "run", side_effect=download) as run, \
                    patch.object(transport, "blob", side_effect=AssertionError("per-record CLI")):
                self.assertEqual(transport.records(), rows)
                returned = transport.records()
                returned[0]["stage"] = "must-not-poison-cache"
                self.assertEqual(transport.records(), rows)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(az.call_count, 4)
                self.assertFalse(stale.exists())
                listing[0]["etag"] = '"version-2"'
                rows[0]["stage"] = "published"
                self.assertEqual(transport.records(), rows)
                self.assertEqual(run.call_count, 1)
                self.assertEqual(sum(call.args[0] == "download" for call in az.call_args_list), 1)
                listing.pop()
                names.pop()
                rows.pop()
                self.assertEqual(transport.records(), rows)
                self.assertEqual(run.call_count, 1)
            listing[0]["etag"] = '"version-3"'
            (directory / "journal-snapshot.json").unlink()
            with patch.object(transport, "az", return_value=json.dumps(listing)), \
                    patch.object(transport, "run", return_value=""), \
                    self.assertRaisesRegex(ValueError, "changed during download"):
                transport.records()
            with patch.object(transport, "az", return_value=json.dumps(listing)), \
                    patch.object(transport, "run", side_effect=download) as run:
                self.assertEqual(transport.records(), rows)
                self.assertEqual(run.call_count, 1)
            restarted = batch.Transport(self.config, directory)
            with patch.object(restarted, "az", return_value=json.dumps(listing)) as az, \
                    patch.object(restarted, "run", side_effect=AssertionError("unchanged restart downloaded")):
                self.assertEqual(restarted.records(), rows)
                az.assert_called_once()
            for entry in listing[:33]:
                entry["etag"] = '"version-4"'
            for row in rows[:33]:
                row["stage"] = "published"
            broad = batch.Transport(self.config, directory)
            with patch.object(broad, "az", side_effect=storage) as az, \
                    patch.object(broad, "run", side_effect=download) as run:
                self.assertEqual(broad.records(), rows)
                run.assert_called_once()
                self.assertTrue(all(call.args[0] == "list" for call in az.call_args_list))
            foreign = batch.Transport({**self.config, "account": "otheraccount"}, directory)
            with patch.object(foreign, "az", return_value=json.dumps(listing)), \
                    patch.object(foreign, "run", side_effect=download) as run:
                self.assertEqual(foreign.records(), rows)
                run.assert_called_once()
            listing[0]["etag"] = None
            with patch.object(transport, "az", return_value=json.dumps(listing)), \
                    patch.object(transport, "run", side_effect=AssertionError("invalid inventory")), \
                    self.assertRaisesRegex(ValueError, "missing journal ETag"):
                transport.records()
        finally:
            import shutil
            shutil.rmtree(directory)

    def test_journal_download_race_never_persists_a_reusable_snapshot(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        transport = batch.Transport(self.config, directory)
        row = record("page-1", 1)
        name = f'dispatch/jobs/{row["job"]["id"]}/record.json'
        first = [{"name": name, "etag": '"version-1"'}]
        changed = [{"name": name, "etag": '"version-2"'}]

        def download(argv, label):
            path = directory / "journal-cache" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(row))
            return ""

        with patch.object(transport, "az", side_effect=[json.dumps(first), json.dumps(changed)]), \
                patch.object(transport, "run", side_effect=download):
            with self.assertRaisesRegex(ValueError, "ETags changed during download"):
                transport.records()
        self.assertFalse((directory / "journal-snapshot.json").exists())
        restarted = batch.Transport(self.config, directory)
        with patch.object(restarted, "az", return_value=json.dumps(changed)), \
                patch.object(restarted, "run", side_effect=download) as run:
            self.assertEqual(restarted.records(), [row])
            run.assert_called_once()
        changed[0]["etag"] = '"version-3"'

        def interrupted(*args):
            if args[0] == "download":
                raise RuntimeError("download interrupted")
            return json.dumps(changed)

        with patch.object(restarted, "az", side_effect=interrupted), \
                patch.object(restarted, "run", side_effect=AssertionError("unexpected batch")):
            with self.assertRaisesRegex(RuntimeError, "download interrupted"):
                restarted.records()
        self.assertFalse((directory / "journal-snapshot.json").exists())
        with patch.object(transport, "az", return_value=json.dumps(changed)), \
                patch.object(transport, "run", side_effect=download) as run:
            self.assertEqual(transport.records(), [row])
            run.assert_called_once()
        changed[0]["etag"] = '"version-4"'
        newer = [{"name": name, "etag": '"version-5"'}]
        inventories = iter((changed, newer))

        def racing_delta(*args):
            if args[0] == "list":
                return json.dumps(next(inventories))
            self.assertEqual(args[0], "download")
            self.assertFalse((directory / "journal-snapshot.json").exists())
            (directory / "journal-cache" / name).write_text(json.dumps(row))
            return ""

        restarted = batch.Transport(self.config, directory)
        with patch.object(restarted, "az", side_effect=racing_delta), \
                patch.object(restarted, "run", side_effect=AssertionError("unexpected batch")):
            with self.assertRaisesRegex(ValueError, "ETags changed during download"):
                restarted.records()
        self.assertFalse((directory / "journal-snapshot.json").exists())

    def rest_transport(self, directory, pages):
        """A Transport with --rest-journals whose storage GETs answer from `pages`, a function of
        (path and query) to bytes."""
        transport = batch.Transport(self.config, directory, rest_journals=True)
        transport.run = mock.Mock(return_value=json.dumps(
            {"token": "secret-token", "expires": int(time.time()) + 3600}))
        seen = []

        class Response(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

        def urlopen(request, timeout):
            self.assertEqual(request.get_header("Authorization"), "Bearer secret-token")
            target = request.full_url.split("/boinc-handoff", 1)[1]
            seen.append(target)
            return Response(pages(target))

        return transport, urlopen, seen

    def test_rest_journals_list_each_digit_and_follow_markers(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        first = "dispatch/jobs/a" + "1" * 63 + "/record.json"
        second = "dispatch/jobs/a" + "2" * 63 + "/record.json"

        def pages(target):
            query = urllib.parse.parse_qs(target[1:], keep_blank_values=True)
            self.assertEqual(query["delimiter"], ["t"])
            if query["prefix"] != ["dispatch/jobs/a"]:
                return b"<EnumerationResults><Blobs/><NextMarker/></EnumerationResults>"
            if not query["marker"][0]:
                # A job's accepted/ and request.json come back grouped, and are skipped.
                return (f"<EnumerationResults><Blobs><BlobPrefix><Name>{first[:-11]}accept</Name></BlobPrefix>"
                        f"<Blob><Name>{first}</Name><Properties><Etag>one</Etag></Properties></Blob>"
                        f"<BlobPrefix><Name>{first[:-11]}request</Name></BlobPrefix>"
                        "</Blobs><NextMarker>more</NextMarker></EnumerationResults>").encode()
            return (f"<EnumerationResults><Blobs><Blob><Name>{second}</Name><Properties><Etag>two</Etag>"
                    "</Properties></Blob></Blobs><NextMarker/></EnumerationResults>").encode()

        transport, urlopen, seen = self.rest_transport(directory, pages)
        with mock.patch.object(batch.urllib.request, "urlopen", urlopen):
            self.assertEqual(transport.journal_inventory(), {first: "one", second: "two"})
        self.assertEqual(len(seen), 17)  # one list a digit, and a's second page
        transport.run.assert_called_once()  # one token

    def test_journal_list_delimiter_never_groups_a_journal(self):
        # The delimiter's first match in a name after the prefix starts the grouped part, so
        # it must not occur in a job id or in "/record.json".
        name = "dispatch/jobs/" + "0123456789abcdef" * 4 + "/record.json"
        rest = name[len("dispatch/jobs/0"):]
        self.assertNotIn(batch.JOURNAL_LIST_DELIMITER, rest)
        for grouped in ("accepted/text.txt", "accepted/result.json", "accepted/layout.xml", "request.json"):
            self.assertIn(batch.JOURNAL_LIST_DELIMITER, grouped)

    def test_rest_journals_fetch_a_large_delta_without_a_batch_download(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        rows = [record("page-" + str(number), number) for number in range(1, 41)]
        names = [f'dispatch/jobs/{row["job"]["id"]}/record.json' for row in rows]
        cache = directory / "journal-cache"
        checksums = {}
        for name, row in zip(names, rows):
            path = cache / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(row))
            checksums[name] = hashlib.sha256(path.read_bytes()).hexdigest()
        batch.save(directory / "journal-snapshot.json", {
            "schema_version": 1, "account": self.config["account"], "container": "boinc-handoff",
            "entries": {name: "old" for name in names}, "files": checksums})
        by_path = {"/" + name: json.dumps({**row, "stage": "published"}).encode()
                   for name, row in zip(names, rows)}
        transport, urlopen, seen = self.rest_transport(directory, by_path.__getitem__)
        with mock.patch.object(transport, "journal_inventory", return_value={name: "new" for name in names}), \
                mock.patch.object(batch.urllib.request, "urlopen", urlopen):
            records = transport.records()
        self.assertEqual(sorted(seen), sorted(by_path))
        self.assertEqual({record_["stage"] for record_ in records}, {"published"})
        self.assertEqual(json.loads((cache / names[0]).read_text())["stage"], "published")
        self.assertFalse(any(path.name.endswith(".partial") for path in cache.rglob("*")))

    def test_a_failed_rest_read_retries_then_names_no_token(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        transport, _, _ = self.rest_transport(directory, lambda target: b"")
        urlopen = mock.Mock(side_effect=OSError("boom"))
        with mock.patch.object(batch.urllib.request, "urlopen", urlopen), \
                mock.patch.object(batch.time, "sleep"), \
                self.assertRaises(RuntimeError) as failure:
            transport.storage_get("/anything")
        self.assertEqual(urlopen.call_count, 3)
        self.assertNotIn("secret-token", str(failure.exception))

    def test_a_token_near_its_expiry_is_replaced(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        transport, _, _ = self.rest_transport(directory, lambda target: b"")
        self.assertEqual(transport.storage_token(), "secret-token")
        transport.storage_token()
        transport.run.assert_called_once()
        transport._storage_token = ("old", int(time.time()) + 60)
        self.assertEqual(transport.storage_token(), "secret-token")
        self.assertEqual(transport.run.call_count, 2)

    def test_small_journal_delta_after_restart_preserves_only_verified_files(self):
        for corruption in ("none", "bytes", "directory-symlink"):
            with self.subTest(corruption=corruption):
                directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
                cache = directory / "journal-cache"
                rows = [record("page-" + str(number), number) for number in range(1, 5)]
                names = [f'dispatch/jobs/{row["job"]["id"]}/record.json' for row in rows]
                checksums = {}
                for name, row in zip(names, rows):
                    path = cache / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps(row))
                    checksums[name] = hashlib.sha256(path.read_bytes()).hexdigest()
                manifest = directory / "journal-snapshot.json"
                batch.save(manifest, {
                    "schema_version": 1, "account": self.config["account"],
                    "container": "boinc-handoff", "entries": {name: "old" for name in names},
                    "files": checksums,
                })
                rows[0]["stage"] = "published"
                rows[-1] = record("page-5", 5)
                current = names[:-1] + [f'dispatch/jobs/{rows[-1]["job"]["id"]}/record.json']
                listing = [{"name": name, "etag": "new" if i in (0, 3) else "old"}
                           for i, name in enumerate(current)]
                if corruption == "bytes":
                    path = cache / names[1]
                    path.write_bytes(path.read_bytes() + b" ")
                elif corruption == "directory-symlink":
                    external = directory / "external"
                    external.mkdir()
                    (cache / "unused").symlink_to(external, target_is_directory=True)
                downloaded = []

                def storage(*args):
                    if args[0] == "list":
                        return json.dumps(listing)
                    self.assertEqual(args[0], "download")
                    self.assertFalse(manifest.exists())
                    name = args[args.index("--name") + 1]
                    Path(args[args.index("--file") + 1]).write_text(json.dumps(rows[current.index(name)]))
                    downloaded.append(name)
                    return ""

                restarted = batch.Transport(self.config, directory)
                with patch.object(restarted, "az", side_effect=storage), \
                        patch.object(restarted, "run", side_effect=AssertionError("unexpected batch")):
                    if corruption != "none":
                        error = "content digest mismatch" if corruption == "bytes" else "invalid journal cache path"
                        with self.assertRaisesRegex(ValueError, error):
                            restarted.records()
                        self.assertTrue(manifest.exists())
                        self.assertEqual(downloaded, [])
                        continue
                    self.assertEqual(restarted.records(), rows)
                self.assertEqual(downloaded, [current[0], current[-1]])
                self.assertFalse((cache / names[-1]).exists())
                self.assertFalse((cache / names[-1]).parent.exists())
                self.assertEqual(hashlib.sha256((cache / names[1]).read_bytes()).hexdigest(), checksums[names[1]])
                final = batch.Transport(self.config, directory)
                with patch.object(final, "az", return_value=json.dumps(listing)) as az, \
                        patch.object(final, "run", side_effect=AssertionError("unexpected download")):
                    self.assertEqual(final.records(), rows)
                    az.assert_called_once()

    def test_matching_journal_snapshot_with_changed_local_identity_fails_closed(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        row = record("page-1", 1)
        name = f'dispatch/jobs/{row["job"]["id"]}/record.json'
        snapshot = {name: '"version-1"'}
        path = directory / "journal-cache" / name
        path.parent.mkdir(parents=True)
        row["job"]["id"] = "f" * 64
        path.write_text(json.dumps(row))
        batch.save(directory / "journal-snapshot.json", {
            "schema_version": 1, "account": self.config["account"],
            "container": "boinc-handoff", "entries": snapshot,
            "files": {name: hashlib.sha256(path.read_bytes()).hexdigest()},
        })
        transport = batch.Transport(self.config, directory)
        with patch.object(transport, "az", return_value=json.dumps([
            {"name": name, "etag": snapshot[name]},
        ])), patch.object(transport, "run", side_effect=AssertionError("must fail closed")):
            with self.assertRaisesRegex(ValueError, "filename/identity mismatch"):
                transport.records()
        row["job"]["id"] = name.split("/")[2]
        path.write_text(json.dumps(row))
        with patch.object(transport, "az", return_value=json.dumps([
            {"name": name, "etag": snapshot[name]},
        ])), patch.object(transport, "run", side_effect=AssertionError("must fail closed")):
            with self.assertRaisesRegex(ValueError, "content digest mismatch"):
                transport.records()

    def test_stale_inventory(self):
        with self.assertRaisesRegex(ValueError, "fresh"):
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW + 4000)

    def test_validate_offline_and_config_immutability(self):
        # Project-local scratch, never a system temporary directory.
        directory = Path(tempfile.mkdtemp(prefix="batch-test-"))
        try:
            path = directory / "config.json"
            path.write_text(json.dumps(self.config))
            with patch.object(batch.subprocess, "run", side_effect=AssertionError("offline")), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(batch.main(["--config", str(path), "--state-dir", str(directory)]), 0)
            output = io.StringIO()
            with patch.object(batch.subprocess, "run", side_effect=AssertionError("offline")), \
                    contextlib.redirect_stdout(output):
                self.assertEqual(batch.main(["--config", str(path), "--state-dir", str(directory),
                                             "--drain"]), 0)
            self.assertTrue(json.loads(output.getvalue())["draining"])
            self.assertFalse((directory / "state.json").exists())
            with patch.object(batch.Transport, "lock", return_value=contextlib.nullcontext()), \
                    patch.object(batch, "tick", return_value={"draining": True}) as tick, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(batch.main(["--config", str(path), "--state-dir", str(directory),
                                             "--apply", "--drain"]), 0)
            self.assertTrue(tick.call_args.kwargs["drain"])
            batch.save(directory / "state.json", {"config_sha256": "wrong"})
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(batch.main(["--config", str(path), "--state-dir", str(directory),
                                             "--apply"]), 1)
            self.config["pages"][0]["scan"] = "/tank/ocr/scans/keep/../../escape.jp2"
            path.write_text(json.dumps(self.config))
            with self.assertRaises(ValueError):
                batch.load_config(path)
        finally:
            for file in directory.iterdir():
                file.unlink()
            directory.rmdir()

    def test_case_sensitive_loc_batch_names_are_preserved_through_export(self):
        directory = Path(tempfile.mkdtemp(prefix="case-test-"))
        try:
            path = directory / "config.json"
            for name in ("curiv_joshuaTree", "lu_Cypher"):
                with self.subTest(batch=name):
                    config = copy.deepcopy(self.config)
                    config["batch"] = name
                    for page in config["pages"]:
                        page["scan"] = page["scan"].replace("test_batch", name)
                    path.write_text(json.dumps(config))
                    loaded = batch.load_config(path)
                    self.assertEqual(loaded["batch"], name)
                    transport = batch.Transport(loaded, directory)
                    with patch.object(transport, "run", return_value="") as run:
                        transport.export(loaded["pages"][:1])
                    self.assertIn("HANDOFF_BATCH=" + name, run.call_args.args[0])
                    self.assertIn("/keep/" + name + "/", run.call_args_list[0].args[0][-1])
        finally:
            (directory / "config.json").unlink()
            directory.rmdir()

    def test_pages_per_host_ceiling_is_100_unless_the_config_raises_it(self):
        # #2029: the ceiling stays 100 by default; pages_per_host_max raises it, to at most
        # 1,000 and at most max_pending, and is not part of the allocation digest.
        directory = Path(tempfile.mkdtemp(prefix="pages-per-host-test-"))
        path = directory / "config.json"

        def load(**changes):
            path.write_text(json.dumps({**self.config, **changes}))
            return batch.load_config(path)

        try:
            self.assertEqual(load(pages_per_host=100, max_pending=100)["pages_per_host"], 100)
            raised = load(pages_per_host=240, max_pending=480, pages_per_host_max=240)
            self.assertEqual(raised["pages_per_host"], 240)
            self.assertEqual(load(pages_per_host=1000, max_pending=1000,
                                  pages_per_host_max=1000)["pages_per_host"], 1000)
            self.assertEqual(
                batch.digest(load(pages_per_host=50, max_pending=480)),
                batch.digest(load(pages_per_host=50, max_pending=480, pages_per_host_max=240)))
            cohorts = {"usnm_ocr:cpu": {"pages_per_host": 240}}
            self.assertEqual(load(max_pending=480, pages_per_host_max=240, cohorts=cohorts)
                             ["cohorts"], cohorts)
            for changes in (
                {"pages_per_host": 101},
                {"pages_per_host": 0},
                {"pages_per_host": 241, "max_pending": 480, "pages_per_host_max": 240},
                # The ceiling is at most max_pending and at most 1,000, and never below 100.
                {"max_pending": 200, "pages_per_host_max": 201},
                {"max_pending": 2000, "pages_per_host_max": 1001},
                {"max_pending": 480, "pages_per_host_max": 99},
                {"max_pending": 480, "pages_per_host_max": True},
                {"max_pending": 480, "pages_per_host_max": None},
                {"max_pending": 480, "cohorts": cohorts},
            ):
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    load(**changes)
        finally:
            path.unlink()
            directory.rmdir()

    def test_page_deadline_secs_is_1800_to_3600_and_not_allocation(self):
        # A plan may raise its pages' deadline from export's default to at most the cap; the
        # key is not part of the allocation digest, so setting it needs no migration.
        directory = Path(tempfile.mkdtemp(prefix="page-deadline-test-"))
        path = directory / "config.json"

        def load(**changes):
            path.write_text(json.dumps({**self.config, **changes}))
            return batch.load_config(path)

        try:
            self.assertNotIn("page_deadline_secs", load())
            for deadline in (1800, 2400, 3600):
                self.assertEqual(load(page_deadline_secs=deadline)["page_deadline_secs"], deadline)
            self.assertEqual(batch.digest(load()), batch.digest(load(page_deadline_secs=3600)))
            for deadline in (1799, 3601, 0, -1, 3600.0, "3600", True, None):
                with self.subTest(deadline=deadline), self.assertRaises(ValueError):
                    load(page_deadline_secs=deadline)
        finally:
            path.unlink()
            directory.rmdir()

    def test_batch_validation_matches_native_base_batch_shape_and_bound(self):
        directory = Path(tempfile.mkdtemp(prefix="batch-name-test-"))
        try:
            path = directory / "config.json"
            for name in ("LU_Cypher", "lu_Cypher_ver01", "missingawardee", "lu_" + "a" * 126):
                with self.subTest(batch=name):
                    config = {**self.config, "batch": name}
                    path.write_text(json.dumps(config))
                    with self.assertRaises(ValueError):
                        batch.load_config(path)
        finally:
            (directory / "config.json").unlink()
            directory.rmdir()

    def test_transport_uses_real_steps_and_waits(self):
        transport = batch.Transport(self.config, Path("."))
        with patch.object(transport, "run", return_value="") as run:
            transport.export(self.config["pages"][:2])
            self.assertIn("--scan", run.call_args_list[0].args[0])
            self.assertIn("--wait-mins", run.call_args_list[1].args[0])
            self.assertIn("HANDOFF_PLAN=batch-test", run.call_args_list[1].args[0])
            self.assertTrue(any(arg.startswith("HANDOFF_SCANS=keep/") for arg in
                                run.call_args_list[1].args[0]))
            transport.submit("a" * 64)
            self.assertIn("submit-remote", run.call_args.args[0])
            transport.collect("a" * 64, "/project/usnmocr/results/1")
            self.assertIn("spool-out", run.call_args_list[-2].args[0])
            self.assertIn("collect", run.call_args.args[0])

    def test_distributed_lock_lease_released_on_failure(self):
        transport = batch.Transport(self.config, Path("."))
        with patch.object(transport, "az", return_value="true") as az:
            with self.assertRaises(RuntimeError):
                with transport.lock():
                    raise RuntimeError("tick failure")
            self.assertEqual(az.call_args_list[1].args[:2], ("lease", "acquire"))
            self.assertEqual(az.call_args_list[-1].args[:2], ("lease", "release"))

    def test_the_lease_a_dead_tick_left_is_released_before_the_next_acquire(self):
        stale = "0f8fad5b-d9cb-469f-a165-70867728950e"
        with tempfile.TemporaryDirectory() as d:
            record = Path(d) / batch.OWN_LEASE_RECORD
            transport = batch.Transport(self.config, Path(d))
            name = transport.report_name("controller.lock")
            record.write_text(json.dumps({"schema_version": 1, "blob": name, "lease": stale}))
            err = io.StringIO()
            with patch.object(transport, "az", return_value="true") as az, contextlib.redirect_stderr(err):
                with transport.lock():
                    held = json.loads(record.read_text())
                    self.assertEqual(held["schema_version"], 2)
                    held["lease"] = held["requests"][-1]["lease"]
                # Released, and kept through the settle time: its acquire may still be retried.
                kept = json.loads(record.read_text())["requests"]
                self.assertEqual([row["lease"] for row in kept], [stale])
            calls = [call.args for call in az.call_args_list]
            self.assertEqual(calls[0], ("lease", "release", "--blob-name", name, "--lease-id", stale, "-o", "none"))
            self.assertEqual(calls[2][:2], ("lease", "acquire"))
            self.assertEqual((held["blob"], held["lease"]), (name, calls[2][calls[2].index("--proposed-lease-id") + 1]))
            self.assertEqual(calls[-1][:6], ("lease", "release", "--blob-name", name, "--lease-id", held["lease"]))
            event = json.loads(err.getvalue().splitlines()[0])
            self.assertEqual((event["event"], event["released"]), ("boinc_batch_stale_lease", True))
            self.assertEqual((event["requests_kept"], event["requests_tried"]), (1, 1))
            # Past the settle time the released request leaves the record.
            kept[0]["asked_at"] -= batch.OWN_LEASE_REQUEST_SETTLE_SECS
            record.write_text(json.dumps({"schema_version": 2, "blob": name, "requests": kept}))
            with patch.object(transport, "az", return_value="true"), contextlib.redirect_stderr(io.StringIO()):
                with transport.lock():
                    pass
            self.assertFalse(record.exists())

    def test_a_refused_stale_release_drops_the_record_only_when_the_lock_holds_no_lease(self):
        stale = "0f8fad5b-d9cb-469f-a165-70867728950e"
        with tempfile.TemporaryDirectory() as d:
            record = Path(d) / batch.OWN_LEASE_RECORD
            transport = batch.Transport(self.config, Path(d))
            name = transport.report_name("controller.lock")
            ours = json.dumps({"schema_version": 2, "blob": name, "requests": [
                {"lease": stale, "asked_at": int(time.time()) - batch.OWN_LEASE_REQUEST_SETTLE_SECS}]})

            def storage(state):
                def az(*args, **kwargs):
                    if args[:2] == ("lease", "release") and stale in args:
                        raise RuntimeError("hand-off storage failed")
                    if args[0] == "show":
                        if state is None:
                            raise RuntimeError("hand-off storage failed")
                        return state + "\n"
                    return "true"
                return az

            def ticked(text, state):
                record.write_text(text)
                failed = False
                with patch.object(transport, "az", side_effect=storage(state)) as az, \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    try:
                        with transport.lock():
                            pass
                    except RuntimeError:
                        failed = True
                calls = [call.args for call in az.call_args_list]
                return failed, calls, json.loads(err.getvalue().splitlines()[0])

            # No lease on the lock (released by hand, broken, never granted) and a request too old
            # to still arrive: the tick goes on.
            for state in ("available", "broken", "expired"):
                failed, calls, event = ticked(ours, state)
                self.assertFalse(failed)
                self.assertEqual(calls[0][:2] + (calls[0][calls[0].index("--lease-id") + 1],),
                                 ("lease", "release", stale))
                self.assertEqual(calls[1], ("show", "--name", name, "--query", "properties.lease.state", "-o", "tsv"))
                self.assertIn(("lease", "acquire"), [args[:2] for args in calls])
                self.assertEqual((event["released"], event["record_kept"]), (False, False))
                self.assertFalse(record.exists())

            # Still leased, or its state can't be read: the release may never have arrived, so the
            # recorded id stays for the next tick and this one stops before it asks for a lease.
            for state in ("leased", None):
                failed, calls, event = ticked(ours, state)
                self.assertTrue(failed)
                self.assertNotIn(("lease", "acquire"), [args[:2] for args in calls])
                self.assertEqual((event["released"], event["record_kept"]), (False, True))
                self.assertEqual([row["lease"] for row in json.loads(record.read_text())["requests"]], [stale])

            # A record that names nothing this tick could release is dropped without a request.
            for text in (json.dumps({"blob": "other/controller.lock", "lease": stale}),
                         json.dumps({"blob": name, "lease": "--account-name x"}),
                         "not json"):
                failed, calls, event = ticked(text, "leased")
                self.assertFalse(failed)
                self.assertEqual(calls[0][0], "exists")
                self.assertEqual((event["released"], event["record_kept"]), (False, False))
                self.assertFalse(record.exists())

    def test_a_request_that_may_still_arrive_stays_recorded_while_the_lock_shows_no_lease(self):
        # A tick killed outright can leave its az child running: the child takes the lease after
        # the next tick saw the blob unleased. The id is kept until it is released or too old.
        orphan = "0f8fad5b-d9cb-469f-a165-70867728950e"
        with tempfile.TemporaryDirectory() as d:
            record = Path(d) / batch.OWN_LEASE_RECORD
            transport = batch.Transport(self.config, Path(d))
            name = transport.report_name("controller.lock")
            # The first form of the record has no time: its request counts as just asked.
            record.write_text(json.dumps({"schema_version": 1, "blob": name, "lease": orphan}))
            held = set()
            arrives = {"at": None}
            asked = []

            def az(*args, **kwargs):
                if args[0] == "show":
                    return ("leased" if held else "available") + "\n"
                if args[:2] == ("lease", "release"):
                    lease = args[args.index("--lease-id") + 1]
                    if lease not in held:
                        raise RuntimeError("hand-off storage failed")
                    held.discard(lease)
                if args[0] == "exists" and arrives["at"] == "before the acquire":
                    held.add(orphan)
                if args[:2] == ("lease", "acquire"):
                    asked.append(args[args.index("--proposed-lease-id") + 1])
                    if held:
                        raise RuntimeError("hand-off storage failed")
                    held.add(asked[-1])
                return "true"

            def tick():
                failed = False
                with patch.object(transport, "az", side_effect=az), \
                        contextlib.redirect_stderr(io.StringIO()) as err:
                    try:
                        with transport.lock():
                            pass
                    except RuntimeError:
                        failed = True
                    if arrives["at"] == "after the tick":
                        held.add(orphan)
                kept = [row["lease"] for row in json.loads(record.read_text())["requests"]] if record.exists() else []
                return failed, kept, json.loads(err.getvalue().splitlines()[0]) if err.getvalue() else None

            # The orphan has not arrived: the tick runs, and the id is still there afterwards.
            failed, kept, event = tick()
            self.assertEqual((failed, kept), (False, [orphan]))
            self.assertEqual((event["released"], event["record_kept"], event["requests_kept"]), (False, False, 1))
            # It arrives once this tick's own lease is gone: the next tick gives it back.
            arrives["at"] = "after the tick"
            self.assertEqual(tick()[:2], (False, [orphan]))
            arrives["at"] = None
            failed, kept, event = tick()
            self.assertEqual((failed, kept, held), (False, [orphan], set()))
            self.assertEqual((event["released"], event["requests_kept"]), (True, 1))
            # The orphan retries its acquire after that release and takes the lease again: the id
            # is still recorded, so the next tick gives it back once more.
            arrives["at"] = "after the tick"
            self.assertEqual(tick()[:2], (False, [orphan]))
            self.assertEqual(held, {orphan})
            arrives["at"] = None
            failed, kept, event = tick()
            self.assertEqual((failed, kept, held), (False, [orphan], set()))
            self.assertEqual((event["released"], event["requests_kept"]), (True, 1))

            # It arrives between the lease-state read and this tick's acquire: the acquire fails,
            # both ids stay, and the next tick releases the orphan's and goes on.
            record.write_text(json.dumps({"schema_version": 1, "blob": name, "lease": orphan}))
            arrives["at"] = "before the acquire"
            failed, kept, event = tick()
            self.assertEqual((failed, kept, held), (True, [orphan, asked[-1]], {orphan}))
            arrives["at"] = None
            failed, kept, event = tick()
            self.assertEqual((failed, held), (False, set()))
            self.assertEqual(kept, [orphan, asked[-2]])
            self.assertEqual((event["released"], event["requests_kept"]), (True, 2))

            # With the lock unleased, a request older than the settle time is dropped.
            rows = json.loads(record.read_text())["requests"]
            rows[0]["asked_at"] -= batch.OWN_LEASE_REQUEST_SETTLE_SECS
            record.write_text(json.dumps({"schema_version": 2, "blob": name, "requests": rows}))
            younger = rows[1]["lease"]
            self.assertEqual(tick()[:2], (False, [younger]))

    def test_releasing_recorded_requests_is_bounded_in_time(self):
        # Each release used to inherit the 2,100-second step timeout: 100 requests against a
        # storage service that doesn't answer held the tick's locks for days.
        with tempfile.TemporaryDirectory() as d:
            record = Path(d) / batch.OWN_LEASE_RECORD
            transport = batch.Transport(self.config, Path(d))
            name = transport.report_name("controller.lock")
            old = int(time.time()) - 2 * batch.OWN_LEASE_REQUEST_SETTLE_SECS
            rows = [{"lease": str(uuid.UUID(int=n)), "asked_at": old} for n in range(5)]
            ids = [row["lease"] for row in rows]

            def ticked(state, **constants):
                constants = constants or {"OWN_LEASE_RECOVERY_SECS": batch.OWN_LEASE_RECOVERY_SECS}
                record.write_text(json.dumps({"schema_version": 2, "blob": name, "requests": rows}))

                def az(*args, **kwargs):
                    if args[:2] == ("lease", "release") and args[args.index("--lease-id") + 1] in ids:
                        try:
                            raise subprocess.TimeoutExpired("az", kwargs["timeout"])
                        except subprocess.TimeoutExpired as error:
                            raise RuntimeError("hand-off storage failed") from error
                    return state + "\n" if args[0] == "show" else "true"
                failed = False
                with patch.object(transport, "az", side_effect=az) as called, \
                        patch.multiple(batch, **constants), contextlib.redirect_stderr(io.StringIO()) as err:
                    try:
                        with transport.lock():
                            pass
                    except RuntimeError:
                        failed = True
                kept = [row["lease"] for row in json.loads(record.read_text())["requests"]]
                return failed, called.call_args_list, kept, json.loads(err.getvalue().splitlines()[0])

            # A release that gets no answer ends the releases: one call, the newest request's, with
            # its own short timeout. The lock is still leased, so the tick stops and every id stays.
            failed, calls, kept, event = ticked("leased")
            releases = [call for call in calls if call.args[:2] == ("lease", "release")]
            self.assertEqual([call.args[call.args.index("--lease-id") + 1] for call in releases], [ids[-1]])
            self.assertEqual(releases[0].kwargs, {"timeout": batch.OWN_LEASE_CALL_TIMEOUT_SECS})
            self.assertEqual(calls[1].kwargs, {"timeout": batch.OWN_LEASE_CALL_TIMEOUT_SECS})  # the lease state
            self.assertEqual((failed, kept), (True, ids))
            self.assertEqual((event["record_kept"], event["requests_kept"], event["requests_tried"]), (True, 5, 1))
            # With no lease on the lock the tick goes on. The requests it never tried stay whatever
            # their age; the one it tried is old enough to drop.
            failed, calls, kept, event = ticked("available")
            self.assertEqual((failed, kept), (False, ids[:-1]))
            self.assertEqual((event["record_kept"], event["requests_kept"], event["requests_tried"]), (False, 4, 1))
            # The time for all the releases is used up: no further release is sent, a call's timeout
            # is never longer than what is left, and nothing untried is dropped.
            failed, calls, kept, event = ticked("available", OWN_LEASE_RECOVERY_SECS=0)
            self.assertEqual((failed, kept, event["requests_tried"]), (False, ids, 0))
            self.assertEqual([call.args[:2] for call in calls if call.args[0] != "exists"],
                             [("lease", "acquire"), ("lease", "release")])
            failed, calls, kept, event = ticked("available", OWN_LEASE_RECOVERY_SECS=7)
            self.assertLessEqual(calls[0].kwargs["timeout"], 7)

    def test_requests_a_recovery_did_not_reach_come_first_in_the_next_one(self):
        # Newest first on every tick: newer requests took the whole time each tick and the older
        # request that held the lease was never reached.
        with tempfile.TemporaryDirectory() as d:
            record = Path(d) / batch.OWN_LEASE_RECORD
            transport = batch.Transport(self.config, Path(d))
            name = transport.report_name("controller.lock")
            asked = int(time.time()) - 2 * batch.OWN_LEASE_REQUEST_SETTLE_SECS
            rows = [{"lease": str(uuid.UUID(int=n)), "asked_at": asked + n} for n in range(5)]
            ids = [row["lease"] for row in rows]
            holder, clock, stopped_at = ids[0], [0.0], [None]

            def az(*args, **kwargs):
                if args[:2] == ("lease", "release") and args[args.index("--lease-id") + 1] in ids:
                    lease = args[args.index("--lease-id") + 1]
                    if lease == stopped_at[0]:
                        raise batch.Terminated()
                    clock[0] += 200  # a slow answer: two of them use up the 300 seconds
                    if lease != holder:
                        raise RuntimeError("hand-off storage failed")
                    return ""
                return "leased\n" if args[0] == "show" else "true"

            def tick():
                failed = False
                with patch.object(transport, "az", side_effect=az) as called, \
                        patch.object(batch.time, "monotonic", side_effect=lambda: clock[0]), \
                        contextlib.redirect_stderr(io.StringIO()):
                    try:
                        with transport.lock():
                            pass
                    except RuntimeError:
                        failed = True
                released = [call.args[call.args.index("--lease-id") + 1] for call in called.call_args_list
                            if call.args[:2] == ("lease", "release")]
                return failed, [ids.index(lease) for lease in released if lease in ids]

            def saved():
                return json.loads(record.read_text())["requests"]

            record.write_text(json.dumps({"schema_version": 2, "blob": name, "requests": rows}))
            self.assertEqual(tick(), (True, [4, 3]))
            # Every request stays, in its order and with its age; the two tried say so.
            self.assertEqual([(row["lease"], row["asked_at"]) for row in saved()],
                             [(row["lease"], row["asked_at"]) for row in rows])
            self.assertEqual(["tried_at" in row for row in saved()], [False, False, False, True, True])
            self.assertEqual(tick(), (True, [2, 1]))
            # The third tick reaches the holder first. Its release goes through, so the tick goes on.
            failed, released = tick()
            self.assertEqual((failed, released[0]), (False, 0))

            # Among requests already tried, the one tried longest ago comes first; the untried
            # come before them, newest first.
            holder = None
            for row, tried_at in zip(rows, (None, 100, 50, None, 200)):
                row.pop("tried_at", None)
                if tried_at is not None:
                    row["tried_at"] = tried_at
            record.write_text(json.dumps({"schema_version": 2, "blob": name, "requests": rows}))
            with patch.object(batch, "OWN_LEASE_RECOVERY_SECS", 10_000):
                self.assertEqual(tick(), (True, [3, 0, 2, 1, 4]))

            # A tick stopped by SIGTERM in the middle still writes what it tried.
            for row in rows:
                row.pop("tried_at", None)
            record.write_text(json.dumps({"schema_version": 2, "blob": name, "requests": rows}))
            stopped_at[0] = ids[3]
            with self.assertRaises(batch.Terminated):
                tick()
            self.assertEqual(["tried_at" in row for row in saved()], [False, False, False, True, True])
            stopped_at[0] = None
            self.assertEqual(tick(), (True, [2, 1]))

            # A tried_at that is not a time makes the record unreadable as one.
            rows[0]["tried_at"] = "soon"
            record.write_text(json.dumps({"schema_version": 2, "blob": name, "requests": rows}))
            self.assertIsNone(transport._own_lease_requests(record, name))

    def test_the_lease_record_holds_a_bounded_number_of_requests(self):
        with tempfile.TemporaryDirectory() as d:
            record = Path(d) / batch.OWN_LEASE_RECORD
            transport = batch.Transport(self.config, Path(d))
            name = transport.report_name("controller.lock")
            rows = [{"lease": str(uuid.UUID(int=n)), "asked_at": int(time.time())}
                    for n in range(batch.OWN_LEASE_REQUESTS_KEPT + 5)]
            record.write_text(json.dumps({"schema_version": 2, "blob": name, "requests": rows}))
            with patch.object(transport, "az", return_value="true"):
                lease = transport._acquire(name, record)
            kept = [row["lease"] for row in json.loads(record.read_text())["requests"]]
            self.assertEqual(len(kept), batch.OWN_LEASE_REQUESTS_KEPT)
            self.assertEqual(kept[-1], lease)
            self.assertEqual(kept[:-1], [row["lease"] for row in rows[-(batch.OWN_LEASE_REQUESTS_KEPT - 1):]])

    def test_the_lease_record_is_synced_to_disk_before_the_acquire_is_sent(self):
        with tempfile.TemporaryDirectory() as d:
            record = Path(d) / batch.OWN_LEASE_RECORD
            transport = batch.Transport(self.config, Path(d))
            order = []
            real_fsync = os.fsync

            def fsync(fd):
                order.append("fsync")
                return real_fsync(fd)

            def az(*args, **kwargs):
                if args[:2] == ("lease", "acquire"):
                    order.append("acquire")
                    self.assertEqual(json.loads(record.read_text())["requests"][-1]["lease"],
                                     args[args.index("--proposed-lease-id") + 1])
                return "true"

            with patch.object(transport, "az", side_effect=az), patch.object(batch.os, "fsync", side_effect=fsync):
                with transport.lock():
                    pass
            # The file, then its directory, then the request.
            self.assertEqual(order, ["fsync", "fsync", "acquire"])

            with patch.object(transport, "az", return_value="true"), \
                    patch.object(batch, "save", side_effect=OSError("read-only")), \
                    contextlib.redirect_stderr(io.StringIO()) as err:
                with transport.lock():
                    pass
            self.assertIn("lease record could not be written", err.getvalue())

    def test_the_lease_record_outlives_a_kill_a_failed_release_and_a_failed_acquire(self):
        class Killed(BaseException):
            pass

        with tempfile.TemporaryDirectory() as d:
            record = Path(d) / batch.OWN_LEASE_RECORD
            transport = batch.Transport(self.config, Path(d))

            def killed_in_acquire(*args, **kwargs):
                if args[:2] == ("lease", "acquire"):
                    raise Killed()
                return "true"

            with patch.object(transport, "az", side_effect=killed_in_acquire):
                with self.assertRaises(Killed):
                    with transport.lock():
                        self.fail("the lock was never held")
            self.assertTrue(record.exists())
            record.unlink()

            def release_fails(*args, **kwargs):
                if args[:2] == ("lease", "release"):
                    raise RuntimeError("no route to the storage service")
                return "true"

            with patch.object(transport, "az", side_effect=release_fails):
                with self.assertRaises(RuntimeError):
                    with transport.lock():
                        pass
            self.assertTrue(record.exists())
            record.unlink()

            # A failed acquire may have been granted before the failure reached this process, so
            # the id it asked for stays, and the next tick releases exactly that id.
            asked = []

            def acquire_fails(*args, **kwargs):
                if args[:2] == ("lease", "acquire"):
                    asked.append(args[args.index("--proposed-lease-id") + 1])
                    raise RuntimeError("the response never arrived")
                return "true"

            with patch.object(transport, "az", side_effect=acquire_fails):
                with self.assertRaises(RuntimeError):
                    with transport.lock():
                        self.fail("the lock was never held")
            self.assertEqual([row["lease"] for row in json.loads(record.read_text())["requests"]], asked)
            with patch.object(transport, "az", return_value="true") as az, \
                    contextlib.redirect_stderr(io.StringIO()):
                with transport.lock():
                    pass
            first = az.call_args_list[0].args
            self.assertEqual(first[:2] + (first[first.index("--lease-id") + 1],), ("lease", "release", asked[0]))
            # Released, and kept through the settle time.
            self.assertEqual([row["lease"] for row in json.loads(record.read_text())["requests"]], asked)

    def test_handoff_bounds_export_and_collect_to_exact_objects(self):
        directory = Path(tempfile.mkdtemp(prefix="handoff-test-"))
        try:
            executable = directory / "usnm-boinc"
            executable.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
with Path(os.environ["CALL_LOG"]).open("a") as out:
    out.write(json.dumps(args) + "\\n")
def value(flag):
    return args[args.index(flag) + 1]
if args[:2] == ["handoff", "get-file"]:
    path = Path(value("--to"))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")
elif args[:2] == ["handoff", "get-spool"]:
    Path(value("--trust-out")).write_text("{}")
    print("42")
elif args[0] == "export":
    path = Path(value("--root")) / "jobs" / ("a" * 64) / "record.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}")
""")
            executable.chmod(0o700)
            import os
            env = {**os.environ, "PATH": str(directory) + os.pathsep + os.environ["PATH"],
                   "TMPDIR": str(directory), "CALL_LOG": str(directory / "calls.jsonl"),
                   "HANDOFF_URL": "https://exchange123.blob.core.windows.net/boinc-handoff",
                   "COSMOS_ENDPOINT": "synthetic", "CURATED_URL": "synthetic",
                   "REFERENCE_URL": "synthetic", "OUT_URL": "synthetic"}
            script = batch.REPO / "boinc/images/bridge/handoff-job.sh"
            subprocess.run(["bash", str(script)], env={
                **env, "HANDOFF_STEP": "export", "HANDOFF_PAGES": self.config["pages"][0]["page"],
                "HANDOFF_PLAN": "batch-test", "HANDOFF_BATCH": "test_batch",
                "ENGINE_IMAGE": self.config["image"], "HANDOFF_MANIFEST": self.config["manifest"],
                "HANDOFF_SCANS": "keep/test_batch/selected.jp2", "HANDOFF_JOBS": "a" * 64,
            }, text=True, capture_output=True, check=True)
            calls = [json.loads(line) for line in (directory / "calls.jsonl").read_text().splitlines()]
            objects = [call[call.index("--path") + 1] for call in calls
                       if call[:2] == ["handoff", "get-file"]]
            self.assertEqual(objects, ["scans/keep/test_batch/selected.jp2",
                                       "scans/keep/test_batch/selected.jp2.json",
                                       "dispatch/jobs/" + "a" * 64 + "/record.json",
                                       "manifests/v1/manifest.parquet"])
            self.assertFalse(any(call[:2] == ["handoff", "get"] for call in calls))
            (directory / "calls.jsonl").write_text("")
            subprocess.run(["bash", str(script)], env={
                **env, "HANDOFF_STEP": "collect", "JOB_ID": "a" * 64,
            }, text=True, capture_output=True, check=True)
            calls = [json.loads(line) for line in (directory / "calls.jsonl").read_text().splitlines()]
            self.assertEqual(sum(call[:2] == ["handoff", "get-file"] for call in calls), 1)
            prefixes = [call[call.index("--prefix") + 1] for call in calls
                        if call[:2] == ["handoff", "get"]]
            self.assertEqual(prefixes, ["dispatch/jobs/" + "a" * 64 + "/accepted"])
            # A line job's sidecars (#1621) come as exactly its two objects, not a prefix.
            line_read = [call for call in calls if call[:2] == ["handoff", "get-line-read"]]
            self.assertEqual(len(line_read), 1)
            self.assertEqual(line_read[0][line_read[0].index("--job") + 1], "a" * 64)
            collect = next(call for call in calls if call[0] == "collect")
            self.assertIn("--trust", collect)
            self.assertEqual(collect[collect.index("--host-id") + 1], "42")
        finally:
            import shutil
            shutil.rmtree(directory)


GOLD = {"campaign": "v1-tess550", "language": "eng", "profile": "eng",
        "engine_base": "docker.io/tesseract@sha256:" + "c" * 64}


class GoldFake(Fake):
    """A feed whose trust gate holds results until gold-promote admits their host."""

    def __init__(self):
        super().__init__()
        self.now = NOW
        self.steps = []
        self.fail_steps = set()
        self.admits = True

    def inventory(self):
        return {**super().inventory(), "created_at": self.now}

    def step(self, target, step, **variables):
        # As bridge-job.sh: GOLD_MAX_HOSTS is 1 to 100.
        assert 1 <= int(variables["GOLD_MAX_HOSTS"]) <= 100, variables
        self.steps.append((target, step, variables))
        self.actions.append(("step", step))
        if step in self.fail_steps:
            raise RuntimeError(f"{target}/{step} failed; inspect the execution privately before retrying")
        if step == "gold-promote" and self.admits:
            self.hold = False


class GoldOnboardingTests(unittest.TestCase):
    """#901: calibrate new hosts before their results stall collection."""

    def setUp(self):
        self.config = {**config(), "gold_onboarding": [dict(GOLD)], "max_global_pending": 1000}
        self.state = {}
        self.fake = GoldFake()

    def tick(self, at=0, drain=False, **kwargs):
        self.fake.now = NOW + at
        # Per-app counts, as live: gold units then weigh on the global cap, not the OCR cohort.
        return batch.tick(self.config, self.state, self.fake, lambda: None, NOW + at, drain=drain,
                          server_status=status_xml(qwen_unsent=0, quality_unsent=0,
                                                   quality_in_progress=0, train_unsent=0), **kwargs)

    def ran(self):
        return [variables for _, _, variables in self.fake.steps]

    def test_steps_and_their_settings(self):
        event = self.tick()
        self.assertEqual([(t, s) for t, s, _ in self.fake.steps],
                         [("bridge", "gold-onboard"), ("bridge", "gold-promote")])
        self.assertEqual(self.fake.steps[0][2], {
            "GOLD_CAMPAIGN": "v1-tess550", "GOLD_LANGUAGE": "eng", "GOLD_PROFILE": "eng",
            "GOLD_ENGINE_IMAGE": self.config["image"], "GOLD_ENGINE_BASE": GOLD["engine_base"],
            "GOLD_ENGINE_VERSION": "5.5.0", "GOLD_MAX_HOSTS": 10})
        self.assertEqual(event["gold_onboarding"][0]["scope"], "v1-tess550/eng/eng")
        self.assertEqual(event["gold_onboarding"][0]["steps"],
                         {"gold-onboard": "ok", "gold-promote": "ok"})
        # Gold runs before any feed work in the tick.
        self.assertEqual(self.fake.actions[:2], [("step", "gold-onboard"), ("step", "gold-promote")])

    def test_a_malformed_stale_assignment_count_stops_the_tick_before_gold_submits(self):
        inventory = self.fake.inventory
        self.fake.inventory = lambda: {**inventory(), "assigned_no_result_by_app": {"usnm_ocr": -1}}
        with self.assertRaisesRegex(ValueError, "stale assignment"):
            self.tick()
        self.assertEqual(self.fake.steps, [])
        self.assertEqual(self.fake.actions, [])
        # The same tick with a well-formed count runs gold.
        self.fake.inventory = lambda: {**inventory(), "assigned_no_result_by_app": {"usnm_ocr": 1}}
        self.assertEqual(self.tick()["assigned_no_result"], {"usnm_ocr": 1})
        self.assertEqual(self.fake.actions[:1], [("step", "gold-onboard")])

    def test_its_steps_are_timed_as_the_gold_phase(self):
        self.fake.timings = batch.Timings()
        self.tick()
        self.assertEqual(self.fake.timings.summary()["phases"]["gold"]["count"], 2)

    def test_a_gold_tick_collects_but_does_not_refill(self):
        # A gold run takes minutes; with a refill on top the tick ran past controller_tick's
        # 15-minute limit. The next tick, gold not due, refills.
        event = self.tick()
        self.assertEqual((event["backpressure_reason"], len(self.fake.jobs)), ("gold_tick", 0))
        event = self.tick(at=5 * 60)
        self.assertEqual(len(self.fake.steps), 2)
        self.assertNotEqual(event["backpressure_reason"], "gold_tick")
        self.assertEqual(len(self.fake.jobs), 2)

    def test_a_gold_tick_refills_when_asked_and_nothing_is_unsent(self):
        # --gold-refill-when-empty: hosts shouldn't sit idle through a gold tick while BOINC
        # has none of the plan's work unsent.
        event = self.tick(gold_refill_when_empty=True)
        self.assertEqual(len(self.fake.steps), 2)  # gold still ran
        self.assertNotEqual(event["backpressure_reason"], "gold_tick")
        self.assertTrue(event["gold_refilled"])
        self.assertEqual(len(self.fake.jobs), 2)

    def test_a_gold_tick_still_skips_the_refill_while_work_is_unsent(self):
        self.fake.now = NOW
        event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW,
                           gold_refill_when_empty=True,
                           server_status=status_xml(ocr_unsent=5, qwen_unsent=0, quality_unsent=0,
                                                    quality_in_progress=0, train_unsent=0))
        self.assertEqual((event["backpressure_reason"], len(self.fake.jobs)), ("gold_tick", 0))
        self.assertFalse(event["gold_refilled"])

    def test_a_gold_tick_refills_under_the_refill_first_mark(self):
        # With --refill-first-under N too, a gold tick refills while fewer than N are unsent.
        def tick(unsent):
            self.fake.now = NOW
            return batch.tick(self.config, self.state, self.fake, lambda: None, NOW,
                              gold_refill_when_empty=True, refill_first_under=6,
                              low_watermark=100, high_watermark=200,
                              server_status=status_xml(ocr_unsent=unsent, qwen_unsent=0, quality_unsent=0,
                                                       quality_in_progress=0, train_unsent=0))
        state = copy.deepcopy(self.state)
        event = tick(6)  # at the mark: gold only
        self.assertEqual((event["backpressure_reason"], len(self.fake.jobs)), ("gold_tick", 0))
        self.state = state
        event = tick(5)
        self.assertTrue(event["gold_onboarding"])  # gold still ran
        self.assertNotEqual(event["backpressure_reason"], "gold_tick")
        self.assertTrue(event["gold_refilled"])
        self.assertEqual(len(self.fake.jobs), 2)

    def test_a_gold_tick_collects_at_most_one_step(self):
        self.tick()          # gold, no refill
        self.tick(at=60)     # refills: two jobs
        self.assertEqual(len(self.fake.jobs), 2)
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        self.fake.actions.clear()
        with patch.object(batch, "STEP_IDS", 1):
            self.tick(at=60 * 60)  # gold due again: one job collected, not both
        self.assertEqual(len([a for a in self.fake.actions if a[0] == "collect"]), 1)
        self.fake.actions.clear()
        self.tick(at=61 * 60)      # the next tick collects the other
        self.assertEqual(len([a for a in self.fake.actions if a[0] == "collect"]), 1)

    def test_a_short_interval_never_blocks_refill_for_good(self):
        # Copilot on #1697: at interval_minutes=10, with ticks over 10 minutes apart, gold is due
        # on every tick. The tick after a gold tick defers it and refills.
        self.config["gold_onboarding"] = [dict(GOLD, interval_minutes=10)]
        reasons = []
        for minute in range(0, 60, 15):
            reasons.append(self.tick(at=minute * 60)["backpressure_reason"])
        self.assertEqual(reasons[0::2], ["gold_tick", "gold_tick"])
        self.assertNotIn("gold_tick", reasons[1::2])
        self.assertEqual(len(self.fake.jobs), 4)  # both other ticks refilled
        self.assertEqual(len(self.fake.steps), 4)  # two gold runs in four ticks

    def test_a_failed_collect_after_a_gold_tick_does_not_keep_gold_deferred(self):
        # Copilot on #1697: each run reloads the saved state. If the tick after a gold tick
        # fails on a held result, its cleared marker must be saved, or gold never runs again.
        saved = []

        def run(at):
            self.fake.now = NOW + at
            try:
                return batch.tick(self.config, self.state, self.fake,
                                  lambda: saved.append(copy.deepcopy(self.state)), NOW + at,
                                  server_status=status_xml(qwen_unsent=0, quality_unsent=0,
                                                           quality_in_progress=0, train_unsent=0))
            finally:
                self.state = copy.deepcopy(saved[-1]) if saved else {}

        run(0)
        run(60)
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        self.fake.hold = True
        self.fake.admits = False
        for at in (60 * 60, 61 * 60):  # gold tick, then the deferring tick; both fail at collect
            with self.assertRaisesRegex(RuntimeError, "trust"):
                run(at)
        self.assertNotIn("gold_tick", self.state)
        self.assertEqual(len(self.fake.steps), 4)
        with self.assertRaisesRegex(RuntimeError, "trust"):
            run(120 * 60)  # gold due again, and it runs
        self.assertEqual(len(self.fake.steps), 6)

    def test_a_gold_run_skipped_at_the_cap_still_refills(self):
        # Only promotion ran (seconds), so the tick refills as usual.
        self.fake.other = 2000
        event = self.tick()
        self.assertEqual(event["gold_onboarding"][0]["steps"]["gold-onboard"], batch.GOLD_SKIPPED_AT_CAP)
        self.assertNotEqual(event["backpressure_reason"], "gold_tick")

    def test_a_scope_can_onboard_onto_another_worker_than_the_plans(self):
        # #1687: before a rotation, the live plan calibrates its hosts on the new worker while it
        # still feeds OCR on the old one; `image` defaults to the plan's.
        new = "sha256:" + "8" * 64
        self.config["gold_onboarding"] = [dict(GOLD, image=new, campaign="current8404-amd64")]
        self.tick()
        self.assertEqual({v["GOLD_ENGINE_IMAGE"] for v in self.ran()}, {new})
        self.assertNotEqual(self.config["image"], new)
        # Validated as a pinned digest, and outside the allocation digest like the rest of it.
        for bad in ("ghcr.io/tgoodyear/usnm-boinc-worker@" + new, "sha256:abc", 7, "latest"):
            with self.subTest(image=bad), self.assertRaisesRegex(ValueError, "invalid gold_onboarding image"):
                batch._validate_gold_onboarding([dict(GOLD, image=bad)])
        batch._validate_gold_onboarding([dict(GOLD, image=new)])
        self.assertEqual(batch.digest(self.config), batch.digest(dict(self.config, gold_onboarding=[dict(GOLD)])))

    def test_runs_on_its_interval_and_sooner_while_results_are_held(self):
        self.tick()
        self.tick(at=30 * 60)
        self.assertEqual(len(self.fake.steps), 2)
        self.tick(at=60 * 60)
        self.assertEqual(len(self.fake.steps), 4)
        # A held result never runs it more than hourly: a run takes minutes, and a host gold
        # can't calibrate keeps its results held for good.
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        self.fake.hold = True
        self.fake.admits = False
        for at in (65, 70, 110):
            with self.subTest(minute=at), self.assertRaisesRegex(RuntimeError, "trust"):
                self.tick(at=at * 60)
            self.assertEqual(len(self.fake.steps), 4)
        with self.assertRaisesRegex(RuntimeError, "trust"):
            self.tick(at=120 * 60)
        self.assertEqual(len(self.fake.steps), 6)
        self.assertTrue(self.state["gold_onboarding"]["v1-tess550/eng/eng"]["held"])

    def test_held_wait_never_exceeds_a_long_interval(self):
        self.config["gold_onboarding"] = [dict(GOLD, interval_minutes=1440)]
        self.tick()
        self.tick(at=60)  # the gold tick doesn't refill; this one does
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        self.fake.hold = True
        self.fake.admits = False
        with self.assertRaisesRegex(RuntimeError, "trust"):
            self.tick(at=59 * 60)
        self.assertEqual(len(self.fake.steps), 2)
        with self.assertRaisesRegex(RuntimeError, "trust"):
            self.tick(at=60 * 60)
        self.assertEqual(len(self.fake.steps), 4)

    def test_an_admitted_host_publishes_its_held_result_in_the_same_tick(self):
        self.tick()
        self.tick(at=60)  # the gold tick doesn't refill; this one does
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        self.fake.hold = True
        event = self.tick(at=60 * 60)
        self.assertEqual(event["newly_published"], 2)
        steps = [a for a in self.fake.actions if a[0] in ("step", "collect")]
        self.assertEqual(steps[-4:], [("step", "gold-onboard"), ("step", "gold-promote"),
                                      ("collect", self.fake.rows[0]["job"]["id"]),
                                      ("collect", self.fake.rows[1]["job"]["id"])])
        self.assertEqual(event["collection_held"], 0)

    def test_a_failed_step_is_reported_and_not_retried_every_tick(self):
        self.fake.fail_steps = {"gold-onboard"}
        event = self.tick()
        self.assertEqual(event["gold_onboarding"][0]["steps"]["gold-promote"], "ok")
        self.assertIn("bridge/gold-onboard failed", event["gold_onboarding"][0]["steps"]["gold-onboard"])
        self.assertIn({"code": "gold_onboarding_failed", "scope": "v1-tess550/eng/eng",
                       "step": "gold-onboard",
                       "error": event["gold_onboarding"][0]["steps"]["gold-onboard"]}, event["alerts"])
        # A gold tick doesn't refill, failed or not; the next one does, without retrying gold.
        self.assertEqual(len(self.fake.jobs), 0)
        self.tick(at=5 * 60)
        self.assertEqual(len(self.fake.jobs), 2)
        self.assertEqual(len(self.fake.steps), 2)

    def test_the_run_is_on_record_before_its_steps(self):
        saved = []
        self.fake.fail_steps = {"gold-onboard", "gold-promote"}
        batch.tick(self.config, self.state, self.fake,
                   lambda: saved.append(copy.deepcopy(self.state.get("gold_onboarding"))), NOW)
        first = next(s for s in saved if s)
        self.assertEqual(first["v1-tess550/eng/eng"],
                         {"at": NOW, "held": False, "max_hosts": 10, "steps": {}})

    def test_gold_units_count_against_the_global_cap(self):
        # 997 of 1000 in flight: three gold units at most, and the refill sees them.
        self.fake.other = 997
        event = self.tick()
        onboard = self.fake.steps[0][2]
        self.assertEqual(onboard["GOLD_MAX_HOSTS"], 3)
        self.assertEqual(event["gold_onboarding"][0]["max_hosts"], 3)
        self.assertEqual(event["global_pending"], 1000)
        self.assertEqual(len(self.fake.jobs), 0)
        # Two scopes share what is left.
        self.config["gold_onboarding"] = [dict(GOLD), {**GOLD, "language": "deu", "profile": "frak2021"}]
        self.state = {}
        self.fake.steps.clear()
        self.tick(at=60)
        self.assertEqual([v["GOLD_MAX_HOSTS"] for _, s, v in self.fake.steps if s == "gold-onboard"], [3])
        self.assertEqual([(s, v["GOLD_MAX_HOSTS"]) for _, s, v in self.fake.steps],
                         [("gold-onboard", 3), ("gold-promote", 10), ("gold-promote", 10)])

    def test_the_cap_is_the_status_aware_one_without_capacity_overrides(self):
        # No watermarks, cohorts or max_global_pending: with per-app status the cap is the
        # cohort-mode default (1000), not the OCR high target (4 here).
        del self.config["max_global_pending"]
        self.fake.other = 990
        event = self.tick()
        self.assertEqual(self.fake.steps[0][1], "gold-onboard")
        self.assertEqual(self.fake.steps[0][2]["GOLD_MAX_HOSTS"], 10)
        self.assertEqual(event["max_global_pending"], 1000)

    def test_under_an_other_app_budget_gold_units_count_in_full_in_their_tick(self):
        # #1474: other apps' 1,000 workunits fill the cap, but count only up to 995. Gold units
        # get the five left, and the refill in the same tick counts them in full: no OCR room.
        self.fake.other = 1000
        event = self.tick(other_app_budget=995)
        self.assertEqual(self.fake.steps[0][2]["GOLD_MAX_HOSTS"], 5)
        self.assertEqual((event["global_pending"], event["global_pending_counted"]), (1005, 1000))
        # A gold tick doesn't refill at all (gold_tick comes before the cap among the reasons).
        self.assertEqual(event["backpressure_reason"], "gold_tick")
        self.assertEqual(len(self.fake.jobs), 0)

    def other_plan(self, number, stage):
        row = record(f"sn87654321/1900-01-01/ed-1/seq-{number}", 1000 + number, stage)
        row["plan"] = "another-plan"
        self.fake.rows.append(row)

    def test_room_leaves_out_recovered_reservations_and_other_plans_uncollected_work(self):
        self.fake.other = 990
        for number in range(1, 4):
            self.other_plan(number, "reserved")  # recovered reservations, not on BOINC
        for number in range(4, 6):
            self.other_plan(number, "submitted")  # returned, not yet collected
        self.tick()
        self.assertEqual(self.fake.steps[0][2]["GOLD_MAX_HOSTS"], 5)
        # Five more: no room for gold units; promotion still runs, with its own limit.
        for number in range(6, 11):
            self.other_plan(number, "reserved")
        self.state = {}
        self.fake.steps.clear()
        event = self.tick(at=60)
        self.assertEqual([(s, v["GOLD_MAX_HOSTS"]) for _, s, v in self.fake.steps],
                         [("gold-promote", 10)])
        self.assertEqual(event["gold_onboarding"][0]["steps"]["gold-onboard"], batch.GOLD_SKIPPED_AT_CAP)

    def test_without_status_no_gold_units_are_issued(self):
        def broken():
            raise RuntimeError("server status fetch failed; inspect the endpoint privately")

        self.fake.now = NOW
        with self.assertRaisesRegex(RuntimeError, "server status"):
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW, server_status=broken)
        self.assertEqual([(s, v["GOLD_MAX_HOSTS"]) for _, s, v in self.fake.steps], [("gold-promote", 10)])

    def test_at_the_cap_only_promotion_runs(self):
        self.fake.other = 1000
        event = self.tick()
        self.assertEqual([s for _, s, _ in self.fake.steps], ["gold-promote"])
        # Promotion keeps the configured limit: the bridge refuses GOLD_MAX_HOSTS=0.
        self.assertEqual(self.fake.steps[0][2]["GOLD_MAX_HOSTS"], 10)
        self.assertEqual(event["gold_onboarding"][0]["steps"],
                         {"gold-onboard": batch.GOLD_SKIPPED_AT_CAP, "gold-promote": "ok"})
        self.assertFalse([a for a in event["alerts"] if a["code"] == "gold_onboarding_failed"])

    def test_another_plans_submit_in_flight_issues_no_gold_units(self):
        # Review: gold units are new workunits under the same cap the allocation deferral protects.
        # While another plan is submitting, gold-onboard issues none; promotion still runs, and
        # the cleanup pass's recount leaves no room either.
        row = record("sibling-page", 900, "submitting")
        row["plan"] = "queue-feed-13"
        self.fake.rows.append(row)
        self.fake.jobs[row["job"]["id"]] = {"stage": "submitting", "spool": None}
        passed = {}
        real = batch.gold_onboarding

        def spy(*args, **kwargs):
            passed.update(kwargs)
            return real(*args, **kwargs)

        with patch.object(batch, "gold_onboarding", side_effect=spy):
            event = self.tick()
        self.assertEqual(passed["room"], 0)
        self.assertEqual([s for _, s, _ in self.fake.steps], ["gold-promote"])
        self.assertEqual(event["gold_onboarding"][0]["steps"],
                         {"gold-onboard": batch.GOLD_SKIPPED_AT_CAP, "gold-promote": "ok"})
        self.assertEqual(passed["recount"](), 0)
        # Once that submit is done, the recount (and the next tick) has room again.
        self.fake.jobs[row["job"]["id"]]["stage"] = "submitted"
        self.assertGreater(passed["recount"](), 0)

    def test_drain_and_plans_without_it_run_no_gold_steps(self):
        self.tick(drain=True)
        self.assertEqual(self.fake.steps, [])
        self.config = config()
        event = self.tick()
        self.assertEqual((self.fake.steps, event["gold_onboarding"]), ([], []))

    def test_held_results_report_their_age(self):
        self.tick()
        self.tick(at=60)  # the gold tick doesn't refill; this one does
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        self.fake.hold = True
        self.fake.admits = False
        for at in (60 * 60, 75 * 60):
            with self.assertRaisesRegex(RuntimeError, "trust"):
                self.tick(at=at)
        self.assertEqual(batch.held_results(self.state, set(self.state["held_since"]), NOW + 80 * 60),
                         (2, 20 * 60))
        self.fake.hold = False
        event = self.tick(at=80 * 60)
        self.assertEqual((event["collection_held"], event["oldest_held_seconds"]), (0, 0))
        self.assertEqual(self.state["held_since"], {})

    def test_failure_line_carries_held_age_and_gold_runs(self):
        directory = Path(tempfile.mkdtemp())
        try:
            (directory / "state.json").write_text(json.dumps({
                "config_sha256": "x", "held_since": {"a" * 64: NOW - 600},
                "gold_onboarding": {"v1-tess550/eng/eng": {"at": NOW, "held": True, "steps": {}}}}))
            fake = GoldFake()
            fake.lock = lambda: contextlib.nullcontext()

            def fail(*a, **k):
                raise RuntimeError("handoff/collect failed; inspect the execution privately before retrying")

            fake.inventory = fail
            err = io.StringIO()
            with patch.object(batch, "load_config", return_value=self.config), \
                    patch.object(batch, "digest", return_value="x"), \
                    patch.object(batch, "Transport", return_value=fake), \
                    patch.object(batch.time, "time", return_value=NOW), \
                    contextlib.redirect_stderr(err):
                self.assertEqual(batch.main(["--config", "c.json", "--state-dir", str(directory),
                                             "--apply"]), 1)
            failure = json.loads(err.getvalue())
            self.assertEqual((failure["collection_held"], failure["oldest_held_seconds"]), (1, 600))
            self.assertTrue(failure["gold_onboarding"]["v1-tess550/eng/eng"]["held"])
        finally:
            import shutil
            shutil.rmtree(directory)

    def test_config_validation_and_digest(self):
        directory = Path(tempfile.mkdtemp())
        try:
            path = directory / "config.json"
            plain = config()
            path.write_text(json.dumps(plain))
            before = batch.digest(batch.load_config(path))
            full = {**GOLD, "engine_version": "5.5.0", "max_hosts": 5, "interval_minutes": 30}
            path.write_text(json.dumps({**plain, "gold_onboarding": [full]}))
            loaded = batch.load_config(path)
            # Turning gold onboarding on is not an allocation change.
            self.assertEqual(batch.digest(loaded), before)
            # The bare digest the gold reports and bridge-job use is accepted too.
            path.write_text(json.dumps({**plain, "gold_onboarding": [{**GOLD, "engine_base": "sha256:" + "e" * 64}]}))
            self.assertEqual(batch.load_config(path)["gold_onboarding"][0]["engine_base"], "sha256:" + "e" * 64)
            for bad in (
                [], {}, [dict(GOLD)] * 2, [dict(GOLD)] * 5,
                [{**GOLD, "campaign": "../x"}], [{**GOLD, "language": "en"}],
                [{**GOLD, "engine_base": "docker.io/tesseract:latest"}],
                [{**GOLD, "engine_base": "sha256:" + "c" * 63}],
                [{**GOLD, "engine_base": "sha256:" + "C" * 64}],
                [{**GOLD, "engine_version": "5.5.0;x"}],
                [{**GOLD, "interval_minutes": 5}], [{**GOLD, "max_hosts": 0}],
                [{**GOLD, "max_hosts": True}],
                [{**GOLD, "max_cer": 0.1}], [{**GOLD, "manifest_sha256": "a" * 64}],
                [{**GOLD, "target_host": 7}],
                [{key: value for key, value in GOLD.items() if key != "engine_base"}],
            ):
                with self.subTest(bad=bad):
                    path.write_text(json.dumps({**plain, "gold_onboarding": bad}))
                    with self.assertRaises(ValueError):
                        batch.load_config(path)
        finally:
            import shutil
            shutil.rmtree(directory)


def queue_config():
    value = config()
    del value["batch"]
    value.update(source="queue", claim_queues=["ocr-bulk"], lease_hours=96, pages=[])
    return value


def message(number, batch="test_batch"):
    page = f"sn12345678/1900-01-01/ed-1/seq-{number}"
    return {"page": page, "doc_id": page.replace("/", "_"), "batch": batch, "queue": "ocr-bulk",
            "scan": f"keep/{batch}/sn12345678/1900-01-01/1/{number}",
            "lease_until": "2026-10-21T00:00:00Z", "message_sha256": f"{number:064x}"}


class QueueFake(Fake):
    """The work queue behind the claim step: messages in line, and the scan server's cache."""

    def __init__(self, waiting):
        super().__init__()
        self.waiting = list(waiting)
        self.uncached = set()
        self.truncated = {}
        self.claimed = []
        self.release_claims = []
        self.released = []
        self.pushes = []

    def claim(self, count):
        self.actions.append(("claim", count))
        taken, self.waiting = self.waiting[:count], self.waiting[count:]
        self.claimed += [item["page"] for item in taken]
        return copy.deepcopy(taken)

    def push_pages(self, bases):
        self.pushes.append(list(bases))
        found = {base: f"{base}.jp2" for base in bases if base not in self.uncached | set(self.truncated)}
        return (found, [base for base in bases if base in self.uncached],
                {base: self.truncated[base] for base in bases if base in self.truncated})

    def release(self, claims):
        self.release_claims += claims
        doc_ids = [doc_id for doc_id, _, _ in claims]
        self.actions.append(("release", sorted(doc_ids)))
        self.released += doc_ids

    def dead_letter(self, doc_ids):
        self.actions.append(("dead-letter", sorted(doc_ids)))

    def dead_letter_truncated(self, claims):
        self.actions.append(("dead-letter-truncated", sorted(claims)))

    def export(self, pages, job_ids=()):
        by_batch = {}
        for page in pages:
            by_batch.setdefault(page["batch"], []).append(page)
        for name, group in sorted(by_batch.items()):
            self.actions.append(("export", name, [page["page"] for page in group]))
            for page in group:
                self.assertions.append(page["scan"])
                # This plan's own journal of the page; another plan's (#2146) is not its own.
                if not any(row["job"]["message"]["page"] == page["page"] and row["plan"] == "batch-test"
                           for row in self.rows):
                    row = record(page["page"], len(self.rows) + 1)
                    row["job"]["message"]["batch"] = name
                    if self.cut:
                        row["job"]["engine"]["column_cut"] = True
                    self.rows.append(row)

    assertions = []
    # Whether the bridge exports with the column cut (#2122), as a HANDOFF_COLUMN_CUT one does.
    cut = False


class DeadlineFake(QueueFake):
    """A hand-off container that holds operators' deadline retries (#1417), and an export that
    builds a retried page's job with the recorded message and deadline."""

    def __init__(self, waiting):
        super().__init__(waiting)
        self.retries = {}
        self.exported = []

    def deadline_retry(self, job_id, message_sha256):
        self.actions.append(("deadline-retry", job_id, message_sha256))
        return copy.deepcopy(self.retries.get((job_id, message_sha256)))

    def export(self, pages, job_ids=()):
        self.exported.append([dict(page) for page in pages])
        for page in pages:
            if not page.get("supersedes"):
                continue
            self.actions.append(("export-retry", page["page"], page["supersedes"]))
            found = next(retry for (job, _), retry in self.retries.items() if job == page["supersedes"])
            if not any(row["job"]["message"].get("queued_at") == found["queued_at"] for row in self.rows):
                row = record(page["page"], len(self.rows) + 1)
                row["job"]["message"].update(batch=page["batch"], queued_at=found["queued_at"])
                row["job"]["engine"]["timeout_secs"] = found["timeout_secs"]
                self.rows.append(row)
        super().export([page for page in pages if not page.get("supersedes")], job_ids)


def claim_of(saved, page):
    """The claim a page had in the last saved state that holds it."""
    return copy.deepcopy(next(state["claims"][page] for state in reversed(saved)
                              if page in state.get("claims", {})))


def native_config(hosts=(13,)):
    value = queue_config()
    value.update(app="usnm_ocr_native", native_hosts=list(hosts), claim_languages=["eng"],
                 batch_size=10, max_pending=40, pages_per_host=4)
    return value


class NativeFake(QueueFake):
    """The queue and BOINC behind a native OCR plan (#1780): an inventory with each active host's
    CPUs, and native submission, which the bridge refuses for a host trust doesn't admit."""

    def __init__(self, waiting, cpus):
        super().__init__(waiting)
        self.cpus = dict(cpus)
        self.refuse = set()

    def inventory(self):
        snapshot = super().inventory()
        if self.cpus is not None:
            snapshot["host_cpus"] = {str(host): n for host, n in self.cpus.items()}
        return snapshot

    def submit(self, job_id):
        raise AssertionError("a native plan never submits a container unit")

    def submit_native(self, units):
        self.actions.append(("submit-native", list(units)))
        for job_id, host in units:
            if host in self.refuse:
                raise RuntimeError(f"trust refuses host {host}")
            self.jobs[job_id] = {"stage": "submitted", "spool": None}


class NativePlanTests(unittest.TestCase):
    def setUp(self):
        self.config = native_config()
        self.state = {}
        self.fake = NativeFake([message(number) for number in range(1, 40)], {13: 24})
        self.fake.assertions = []

    def tick(self, acknowledge=True, **kwargs):
        event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, **kwargs)
        if acknowledge:
            # As main() does once the summary is out.
            batch.acknowledge_native_pause_clear(self.state, event, lambda: None)
        return event

    def native_submissions(self):
        return [unit for action in self.fake.actions if action[0] == "submit-native" for unit in action[1]]

    def results_in(self):
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/0"

    def test_a_native_job_exported_again_under_an_archived_published_runs_id_is_settled(self):
        # As in SchedulerTests, on a native plan: the tick goes on, sends the job to no host, and
        # the plan isn't paused for it.
        self.config["native_hosts"] = [13]
        self.tick()
        row = self.fake.rows[0]
        job_id, page = row["job"]["id"], row["job"]["message"]["page"]
        self.assertIn(job_id, [unit[0] for unit in self.native_submissions()])
        # Published, archived (journals and spools gone, BOINC's workunit kept), exported again.
        del self.fake.jobs[job_id]
        self.fake.extra_existing = {job_id}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        run = Path(tmp.name) / "batches" / "0001"
        journal = run / "handoff" / "dispatch" / "jobs" / job_id / "record.json"
        journal.parent.mkdir(parents=True)
        journal.write_text(json.dumps({**row, "stage": "published"}))
        (run / "receipts").mkdir()
        (run / "manifest.json").write_text("{}")
        digest = hashlib.sha256(b"{}").hexdigest()
        for name in ("dispatch.json", "bridge.json"):
            (run / "receipts" / name).write_text(json.dumps({"complete": True, "manifest_sha256": digest}))
        with self.assertRaisesRegex(ValueError, f"SQL/journal mismatch for job {job_id}"):
            self.tick()
        before = len(self.native_submissions())
        with contextlib.redirect_stderr(io.StringIO()):
            event = self.tick(archive_dir=Path(tmp.name))
        self.assertNotIn(job_id, [unit[0] for unit in self.native_submissions()[before:]])
        self.assertEqual(row["stage"], "reserved")
        self.assertFalse(self.state.get("native_paused"), self.state.get("native_paused"))
        self.assertIn("selected", event)

    def test_an_empty_host_list_sends_nothing(self):
        self.config["native_hosts"] = []
        event = self.tick()
        self.assertEqual(self.fake.actions, [])
        self.assertEqual((event["target_pending"], event["backpressure_reason"]), (0, "no_native_hosts"))
        self.assertEqual(event["native"]["hosts"], [])

    def test_cpu_fill_gives_each_host_its_cpus_up_to_pages_per_host(self):
        # Host 13 has 24 CPUs, capped at 4; host 5 has 2; host 9 hasn't been seen for a day.
        self.config["native_hosts"] = [13, 5, 9]
        self.fake.cpus = {13: 24, 5: 2, 3: 8}
        event = self.tick()
        self.assertEqual(event["target_pending"], 6)
        hosts = [host for _, host in self.native_submissions()]
        self.assertEqual(sorted(hosts), [5, 5, 13, 13, 13, 13])
        self.assertEqual(event["native"]["slots"], {"13": 4, "5": 2, "9": 0})
        self.assertEqual(event["native"]["outstanding"], {"13": 4, "5": 2, "9": 0})
        # Full: the next tick sends nothing more.
        self.fake.actions.clear()
        self.tick()
        self.assertEqual(self.native_submissions(), [])
        # A published result frees its host's slot, and only that host gets the next unit.
        done = next(job for job, host in self.state["native_targets"].items() if host == 5)
        self.fake.jobs[done]["spool"] = "/project/usnmocr/results/0"
        self.fake.actions.clear()
        self.tick()
        self.assertEqual([host for _, host in self.native_submissions()], [5])
        self.assertNotIn(done, self.state["native_targets"])

    def test_units_per_cpu_widens_a_hosts_room_up_to_pages_per_host(self):
        # Host 13 has 24 CPUs: 3 units each is 72, capped at pages_per_host; host 5 has 2 CPUs: 6.
        self.config.update(native_hosts=[13, 5], units_per_cpu=3, pages_per_host=50, max_pending=100)
        self.fake.cpus = {13: 24, 5: 2}
        event = self.tick()
        self.assertEqual(event["native"]["slots"], {"13": 50, "5": 6})
        self.assertEqual(event["target_pending"], 56)

    def test_max_pending_bounds_the_plan_below_its_hosts_cpus(self):
        self.config.update(pages_per_host=24, max_pending=5)
        event = self.tick()
        self.assertEqual(event["target_pending"], 5)
        self.assertEqual(len(self.native_submissions()), 5)

    def test_the_global_cap_bounds_the_plan_too(self):
        self.fake.other = 3
        event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, max_global_pending=5)
        self.assertEqual(len(self.native_submissions()), 2)
        self.assertEqual(event["max_global_pending"], 5)

    def test_other_apps_work_does_not_count_against_the_plans_own_bound(self):
        # 3000 container and GPU workunits pending: the native plan still fills its hosts, under
        # the global cap.
        self.fake.other = 3000
        event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, max_global_pending=5000)
        self.assertEqual(len(self.native_submissions()), 4)
        self.assertEqual(event["cohort_pending"], 0)
        # Its hosts are full, and at the global cap it would send nothing either way.
        self.fake.actions.clear()
        event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, max_global_pending=3002)
        self.assertEqual(self.native_submissions(), [])
        self.assertEqual(event["backpressure_reason"], "global_safety_cap")

    def test_every_unit_is_assigned_to_a_listed_host(self):
        self.config["native_hosts"] = [13, 14]
        self.fake.cpus = {13: 3, 14: 3}
        self.tick()
        units = self.native_submissions()
        self.assertEqual(len(units), 6)
        self.assertTrue(all(host in (13, 14) for _, host in units))
        self.assertEqual(dict(units), self.state["native_targets"])

    def test_an_inventory_without_host_cpus_sends_nothing(self):
        self.fake.cpus = None
        event = self.tick()
        self.assertEqual(self.native_submissions(), [])
        self.assertEqual(event["backpressure_reason"], "no_native_hosts")

    def test_a_held_native_result_pauses_the_plan_and_alerts_without_stopping_the_tick(self):
        self.tick()
        self.results_in()
        self.fake.hold = True
        self.fake.actions.clear()
        event = self.tick()
        self.assertEqual(event["backpressure_reason"], "native_paused")
        (alert,) = [a for a in event["alerts"] if a["code"] == "native_paused"]
        self.assertIn("unpublished", alert["reason"])
        self.assertEqual(alert["app"], "usnm_ocr_native")
        self.assertEqual(event["native"]["paused"]["jobs"], alert["jobs"])
        self.assertFalse([a for a in self.fake.actions if a[0] in ("claim", "export", "submit-native")])
        self.assertTrue(all(row["stage"] != "published" for row in self.fake.rows))
        self.assertEqual((alert["count"], alert["unpublished"], alert["kept"]), (4, 4, 0))
        # Still failing: still paused, since the first failure.
        event = self.tick()
        self.assertEqual(event["backpressure_reason"], "native_paused")
        self.assertFalse([a for a in event["alerts"] if a["code"] == "native_pause_cleared"])
        # The tick whose collect publishes them all clears the pause itself, with an alert
        # (#1961), and goes on to submit.
        self.fake.hold = False
        self.fake.actions.clear()
        event = self.tick()
        self.assertNotIn("native_paused", self.state)
        self.assertNotEqual(event["backpressure_reason"], "native_paused")
        self.assertFalse([a for a in event["alerts"] if a["code"] == "native_paused"])
        (cleared,) = [a for a in event["alerts"] if a["code"] == "native_pause_cleared"]
        self.assertEqual((cleared["count"], cleared["collected"], cleared["paused_at"]), (4, 4, NOW))
        self.assertEqual(event["native"]["pause_cleared"]["jobs"], alert["jobs"])
        self.assertEqual(len(self.state["native_pause_clears"]), 1)
        self.assertTrue(self.native_submissions())
        # Alerted once: the next tick has neither alert.
        event = self.tick()
        self.assertFalse([a for a in event["alerts"] if a["code"].startswith("native_pause")])
        self.assertIsNone(event["native"]["pause_cleared"])
        # Only a native plan can be resumed; a container plan still stops on a held result
        # (test_trust_hold_and_terminal_failures_stop_feed).
        with self.assertRaisesRegex(ValueError, "--resume-native"):
            batch.tick(queue_config(), {}, QueueFake([]), lambda: None, NOW, resume_native=True)

    def test_resuming_while_a_result_is_still_held_pauses_again(self):
        self.tick()
        self.results_in()
        self.fake.hold = True
        self.tick()
        self.fake.actions.clear()
        event = self.tick(resume_native=True)
        self.assertEqual(event["backpressure_reason"], "native_paused")
        self.assertEqual(self.native_submissions(), [])

    def test_results_past_batch_size_are_backlog_not_a_pause(self):
        # Ten results in, collected four a tick.
        self.config["pages_per_host"] = 24
        self.tick()
        self.config["batch_size"] = 4
        self.assertEqual(len(self.fake.jobs), 10)
        self.results_in()
        event = self.tick()
        self.assertNotIn("native_paused", self.state)
        self.assertEqual(event["backpressure_reason"], "collection_backlog")
        event = self.tick()
        self.assertNotIn("native_paused", self.state)
        self.assertEqual(self.state["native_unpublished"], [])

    def test_an_earlier_unpublished_result_keeps_the_plan_paused_after_resume(self):
        self.tick()
        self.results_in()
        self.fake.hold = True
        self.tick()
        held = list(self.state["native_unpublished"])
        self.assertTrue(held)
        # Resumed in a tick that collects nothing (no spool reported): still paused.
        for job in self.fake.jobs.values():
            job["spool"] = None
        self.fake.actions.clear()
        event = self.tick(resume_native=True)
        self.assertEqual(event["backpressure_reason"], "native_paused")
        self.assertEqual(self.native_submissions(), [])

    def test_a_native_result_kept_by_a_held_scope_pauses_the_plan(self):
        self.tick()
        self.results_in()
        self.fake.scope_held = True
        event = self.tick()
        self.assertEqual(event["backpressure_reason"], "native_paused")
        self.assertIn("held scope", self.state["native_paused"]["reason"])
        self.assertEqual((self.state["native_paused"]["kept"], self.state["native_paused"]["count"]), (4, 4))
        # Kept results are not collected again by a tick, and they keep the plan paused.
        self.fake.actions.clear()
        event = self.tick()
        self.assertFalse([a for a in self.fake.actions if a[0] in ("collect", "claim", "submit-native")])
        self.assertEqual(event["backpressure_reason"], "native_paused")
        # A resume collects each once more (#1993). Still held: kept again, paused again, nothing
        # claimed, and no clear.
        event = self.tick(resume_native=True)
        self.assertEqual(len([a for a in self.fake.actions if a[0] == "collect"]), 4)
        self.assertFalse([a for a in self.fake.actions if a[0] in ("claim", "submit-native")])
        self.assertEqual(event["backpressure_reason"], "native_paused")
        self.assertFalse([a for a in event["alerts"] if a["code"] == "native_pause_cleared"])
        self.assertNotIn("native_recollect", self.state)
        # Once only: the next tick collects none of them.
        self.fake.actions.clear()
        self.tick()
        self.assertFalse([a for a in self.fake.actions if a[0] == "collect"])

    def test_a_resume_publishes_kept_results_whose_hold_was_released(self):
        # 15 Nov 2026 (#1993): the hold was released, the records still said `held`, and the
        # pause came straight back after every resume.
        self.tick()
        self.results_in()
        self.fake.scope_held = True
        self.tick()
        self.fake.scope_held = False
        event = self.tick()
        self.assertEqual(event["backpressure_reason"], "native_paused")
        self.fake.actions.clear()
        event = self.tick(resume_native=True)
        self.assertEqual(len([a for a in self.fake.actions if a[0] == "collect"]), 4)
        self.assertTrue(all(row["stage"] == "published" for row in self.fake.rows[:4]))
        self.assertNotIn("native_paused", self.state)
        self.assertNotEqual(event["backpressure_reason"], "native_paused")
        self.assertTrue(self.native_submissions())

    def test_kept_results_are_collected_again_a_step_at_a_time_and_the_pause_shows_the_count(self):
        self.config["pages_per_host"] = 24
        self.tick()
        self.results_in()
        self.fake.scope_held = True
        event = self.tick()
        paused = event["native"]["paused"]
        self.assertEqual((len(paused["jobs"]), paused["count"], paused["kept"], paused["unpublished"]), (5, 10, 10, 0))
        self.fake.scope_held = False
        self.config["batch_size"] = 4
        for left, cleared in ((6, False), (2, False), (0, True)):
            self.fake.actions.clear()
            event = self.tick(resume_native=True) if left == 6 else self.tick()
            self.assertEqual(len(self.state.get("native_recollect", [])), left)
            self.assertEqual("native_paused" not in self.state, cleared)
            if not cleared:
                self.assertEqual(event["native"]["paused"]["count"], left)
                self.assertFalse(self.native_submissions())
        self.assertTrue([a for a in event["alerts"] if a["code"] == "native_pause_cleared"])

    def test_a_kept_result_whose_second_collect_fails_is_tried_once_and_stays_paused(self):
        self.tick()
        self.results_in()
        self.fake.scope_held = True
        self.tick()
        self.fake.scope_held = False
        self.fake.hold = True
        # This transport stops at the first failure: the three results after it were never
        # tried, so they stay on the list, and the one that was tried is off it.
        tried = []
        for left in (3, 2, 1, 0):
            self.fake.actions.clear()
            with self.assertRaisesRegex(RuntimeError, "trust gate refused"):
                self.tick(resume_native=True) if left == 3 else self.tick()
            tried += [a[1] for a in self.fake.actions if a[0] == "collect"]
            self.assertEqual(len(self.state.get("native_recollect", [])), left)
        self.assertEqual(len(tried), 4)
        self.assertEqual(len(set(tried)), 4)
        self.fake.actions.clear()
        event = self.tick()
        self.assertFalse([a for a in self.fake.actions if a[0] == "collect"])
        self.assertEqual(event["backpressure_reason"], "native_paused")

    def test_a_transport_that_tries_every_job_leaves_no_kept_result_on_the_list(self):
        self.tick()
        self.results_in()
        self.fake.scope_held = True
        self.tick()
        self.fake.scope_held = False
        self.fake.hold = True

        def collect_batch(pairs):
            errors = []
            for job_id, spool in pairs:
                try:
                    self.fake.collect(job_id, spool)
                except RuntimeError as error:
                    errors.append(error)
            if errors:
                raise errors[0]
        self.fake.collect_batch = collect_batch
        self.fake.actions.clear()
        with self.assertRaisesRegex(RuntimeError, "trust gate refused"):
            self.tick(resume_native=True)
        self.assertEqual(len([a for a in self.fake.actions if a[0] == "collect"]), 4)
        self.assertNotIn("native_recollect", self.state)

    def test_a_kept_result_left_for_want_of_the_trust_list_keeps_its_one_try(self):
        # #2738: nothing was tried on these, so they are not off the list, but the tick still fails.
        self.tick()
        self.results_in()
        self.fake.scope_held = True
        self.tick()
        self.fake.scope_held = False
        ids = sorted(self.state["native_paused"]["jobs"])
        for combined in (False, True):
            def collect_batch(pairs):
                error = RuntimeError("bridge/spool-out failed")
                error.uncollected = ids[:3]
                batch.raise_transport_errors([error, *([batch.FailureReceiptError("no receipt")] if combined else [])])
            self.fake.collect_batch = collect_batch
            with self.assertRaisesRegex(RuntimeError, "spool-out failed"):
                self.tick(resume_native=not combined)
            self.assertEqual(self.state["native_recollect"], ids[:3])
        del self.fake.collect_batch
        self.fake.actions.clear()
        self.tick()
        self.assertEqual(sorted(a[1] for a in self.fake.actions if a[0] == "collect"), ids[:3])
        self.assertNotIn("native_recollect", self.state)

    def test_a_failed_second_collect_fails_the_tick_even_beside_another_unpublished_result(self):
        # Two results kept under a hold, two more returned since. One collect step takes all four
        # and all four fail: the new ones stay unpublished, which used to let the tick end as a
        # success although the kept results' one more try had failed and was off the list.
        self.tick()
        jobs = list(self.fake.jobs.values())
        for job in jobs[:2]:
            job["spool"] = "/project/usnmocr/results/0"
        self.fake.scope_held = True
        self.tick()
        self.assertEqual(self.state["native_paused"]["kept"], 2)
        self.results_in()
        self.fake.scope_held = False
        self.fake.hold = True

        def collect_batch(pairs):
            errors = []
            for job_id, spool in pairs:
                try:
                    self.fake.collect(job_id, spool)
                except RuntimeError as error:
                    errors.append(error)
            if errors:
                raise errors[0]
        self.fake.collect_batch = collect_batch
        self.fake.actions.clear()
        with self.assertRaisesRegex(RuntimeError, "trust gate refused"):
            self.tick(resume_native=True)
        self.assertEqual(len([a for a in self.fake.actions if a[0] == "collect"]), 4)
        # Tried once, and the pause is on record before the tick fails.
        self.assertNotIn("native_recollect", self.state)
        paused = self.state["native_paused"]
        self.assertEqual((paused["cause"], paused["unpublished"], paused["kept"]), ("collect", 2, 2))
        # The next tick has no second try in its collect: it goes on, paused, as before.
        self.fake.actions.clear()
        event = self.tick()
        self.assertEqual(len([a for a in self.fake.actions if a[0] == "collect"]), 2)
        self.assertEqual(event["backpressure_reason"], "native_paused")

    def test_a_collect_never_turns_a_submission_pause_into_one_that_clears_itself(self):
        # A refused submission pauses the plan while an earlier unit's result is still out.
        self.tick()
        self.fake.refuse = {13}
        list(self.fake.jobs.values())[0]["spool"] = "/project/usnmocr/results/0"
        self.config["pages_per_host"] = 24
        event = self.tick()
        paused = dict(self.state["native_paused"])
        self.assertEqual(paused["cause"], "submit")
        self.assertIn("trust refuses host 13", paused["reason"])
        # That result comes back and is kept by a held scope: the pause is still the submission's.
        self.fake.refuse = set()
        self.results_in()
        self.fake.scope_held = True
        event = self.tick()
        now = self.state["native_paused"]
        self.assertEqual((now["cause"], now["reason"], now["jobs"], now["at"]),
                         ("submit", paused["reason"], paused["jobs"], paused["at"]))
        self.assertEqual(now["collect"]["cause"], "collect")
        self.assertGreater(now["collect"]["kept"], 0)
        self.assertEqual(event["backpressure_reason"], "native_paused")
        # The hold is released and the results collected by hand: a clean tick does not clear it.
        self.fake.scope_held = False
        for row in self.fake.rows:
            row["stage"] = "published"
            row.pop("held", None)
        for _ in range(2):
            event = self.tick()
            self.assertEqual(event["backpressure_reason"], "native_paused")
            self.assertFalse([a for a in event["alerts"] if a["code"] == "native_pause_cleared"])
        self.assertNotIn("collect", self.state["native_paused"])
        self.assertNotIn("native_pause_clears", self.state)
        self.tick(resume_native=True)
        self.assertNotIn("native_paused", self.state)

    def test_a_clear_is_still_alerted_when_the_tick_that_made_it_fails_later(self):
        self.tick()
        self.results_in()
        self.fake.hold = True
        self.tick()
        self.fake.hold = False
        claim = self.fake.claim

        def down(count):
            raise RuntimeError("queue down")
        self.fake.claim = down
        with self.assertRaisesRegex(RuntimeError, "queue down"):
            self.tick()
        # Cleared and on record, with the alert still owed.
        self.assertNotIn("native_paused", self.state)
        self.assertEqual(self.state["native_pause_clear_pending"], [self.state["native_pause_clears"][-1]])
        self.fake.claim = claim
        # A tick whose summary never got out (the lock release failed, say) leaves the alert owed:
        # the tick itself never drops the marker.
        for _ in range(2):
            event = self.tick(acknowledge=False)
            (cleared,) = [a for a in event["alerts"] if a["code"] == "native_pause_cleared"]
            self.assertEqual((cleared["count"], cleared["paused_at"]), (4, NOW))
            self.assertEqual(event["native"]["pause_cleared"], self.state["native_pause_clears"][-1])
            self.assertIn("native_pause_clear_pending", self.state)
        # A summary without the alert acknowledges nothing; one with it does, and is saved.
        saved = []
        batch.acknowledge_native_pause_clear(self.state, {"alerts": []}, lambda: saved.append(1))
        self.assertIn("native_pause_clear_pending", self.state)

        def unwritable():
            raise OSError("read-only")

        # The summary is out by then: a state file that can't be written is a warning, the
        # marker stays, and the next tick repeats the alert.
        with contextlib.redirect_stderr(io.StringIO()) as err:
            batch.acknowledge_native_pause_clear(self.state, event, unwritable)
        self.assertIn("native_pause_clear_pending", self.state)
        self.assertIn("could not be marked as sent", err.getvalue())
        batch.acknowledge_native_pause_clear(self.state, event, lambda: saved.append(1))
        self.assertNotIn("native_pause_clear_pending", self.state)
        self.assertEqual(saved, [1])
        event = self.tick()
        self.assertFalse([a for a in event["alerts"] if a["code"] == "native_pause_cleared"])

    def test_a_second_clear_never_replaces_an_alert_still_owed(self):
        # Pause A cleared, pause B set and cleared, and no summary got out in between: both
        # clears are owed, and each is dropped only by a summary that carried its alert.
        first = {"at": NOW - 600, "paused_at": NOW - 900, "reason": "collect left a native result unpublished",
                 "jobs": ["a" * 64], "count": 1, "collected": 1}
        self.tick()
        self.results_in()
        self.fake.hold = True
        self.tick()
        self.fake.hold = False
        # The marker's first form, one clear as an object, is the queue's first entry.
        self.state["native_pause_clear_pending"] = dict(first)
        claim = self.fake.claim

        def down(count):
            raise RuntimeError("queue down")
        self.fake.claim = down
        with self.assertRaisesRegex(RuntimeError, "queue down"):
            self.tick()
        self.fake.claim = claim
        second = self.state["native_pause_clears"][-1]
        self.assertEqual(self.state["native_pause_clear_pending"], [first, second])
        event = self.tick(acknowledge=False)
        alerts = [a for a in event["alerts"] if a["code"] == "native_pause_cleared"]
        self.assertEqual([(a["at"], a["paused_at"], a["count"]) for a in alerts],
                         [(first["at"], first["paused_at"], 1), (second["at"], second["paused_at"], 4)])
        self.assertEqual(event["native"]["pause_cleared"], second)
        # A summary that carried only the second clear's alert leaves the first owed.
        saved = []
        partial = {"alerts": [a for a in alerts if a["at"] == second["at"]]}
        batch.acknowledge_native_pause_clear(self.state, partial, lambda: saved.append(1))
        self.assertEqual((self.state["native_pause_clear_pending"], saved), ([first], [1]))
        event = self.tick(acknowledge=False)
        (alert,) = [a for a in event["alerts"] if a["code"] == "native_pause_cleared"]
        self.assertEqual(alert["at"], first["at"])
        batch.acknowledge_native_pause_clear(self.state, event, lambda: saved.append(1))
        self.assertNotIn("native_pause_clear_pending", self.state)

    def test_a_partial_collect_never_clears_the_pause(self):
        # Two results fail to collect and pause the plan; then all ten are in, collected four a
        # tick. Only the tick that takes the last of them clears it.
        self.config["pages_per_host"] = 24
        self.tick()
        for job in list(self.fake.jobs.values())[:2]:
            job["spool"] = "/project/usnmocr/results/0"
        self.fake.hold = True
        self.tick()
        self.assertEqual(self.state["native_paused"]["count"], 2)
        self.fake.hold = False
        self.results_in()
        self.config["batch_size"] = 4
        for cleared in (False, False, True):
            event = self.tick()
            self.assertEqual("native_paused" not in self.state, cleared)
            self.assertEqual(bool([a for a in event["alerts"] if a["code"] == "native_pause_cleared"]), cleared)
        self.assertEqual(sum(row["stage"] == "published" for row in self.fake.rows[:10]), 10)

    def test_a_collect_that_fails_part_way_never_clears_the_pause(self):
        self.tick()
        self.results_in()
        self.fake.hold = True
        self.tick()
        # The next collect publishes the first result and fails on the second.
        collect, seen = self.fake.collect, []

        def failing(job_id, spool):
            seen.append(job_id)
            self.fake.hold = len(seen) > 1
            collect(job_id, spool)
        self.fake.collect = failing
        event = self.tick()
        self.assertEqual(sum(row["stage"] == "published" for row in self.fake.rows), 1)
        self.assertEqual(event["backpressure_reason"], "native_paused")
        self.assertEqual(event["native"]["paused"]["count"], 3)
        self.assertFalse([a for a in event["alerts"] if a["code"] == "native_pause_cleared"])
        self.assertNotIn("native_pause_clears", self.state)

    def test_a_tick_with_nothing_to_collect_clears_the_pause_only_on_freshly_read_journals(self):
        self.tick()
        self.results_in()
        self.fake.hold = True
        self.tick()
        # Nothing to collect (no spool reported) and the results still unpublished: paused.
        spools = {job_id: job["spool"] for job_id, job in self.fake.jobs.items()}
        for job in self.fake.jobs.values():
            job["spool"] = None
        event = self.tick()
        self.assertEqual(event["backpressure_reason"], "native_paused")
        # Collected by hand since: the tick reads the journals again and clears it, alerting.
        for row in self.fake.rows:
            if row["job"]["id"] in spools:
                row["stage"] = "published"
        event = self.tick()
        self.assertNotIn("native_paused", self.state)
        (cleared,) = [a for a in event["alerts"] if a["code"] == "native_pause_cleared"]
        self.assertEqual(cleared["collected"], 0)

    def conflict_one_page(self):
        """Another plan's journal appears for a page this plan holds a journal of (#1685, #2326):
        the tick passes the page over. Returns this plan's journal of it."""
        own = self.fake.rows[0]
        other = record(own["job"]["message"]["page"], 900, "failed")
        other["plan"] = "queue-feed-10"
        self.fake.rows.append(other)
        return own

    def test_a_conflicted_journal_with_an_unpublished_result_keeps_the_pause(self):
        # #2326: the page's own journal is passed over, so it is not among the plan's owned
        # journals; its unpublished result must still hold the pause.
        self.tick()
        self.results_in()
        self.fake.hold = True
        self.tick()
        own = self.conflict_one_page()
        self.fake.hold = False
        with contextlib.redirect_stderr(io.StringIO()):
            event = self.tick()
        self.assertEqual(event["ownership_conflicts"], 1)
        self.assertNotEqual(own["stage"], "published")
        self.assertIn("native_paused", self.state)
        self.assertEqual(event["backpressure_reason"], "native_paused")
        self.assertFalse([a for a in event["alerts"] if a["code"] == "native_pause_cleared"])
        self.assertIn(own["job"]["id"], self.state["native_unpublished"])

    def test_a_conflicted_journal_kept_by_a_held_scope_keeps_the_pause(self):
        self.tick()
        self.results_in()
        self.fake.scope_held = True
        self.tick()
        own = self.conflict_one_page()
        self.assertTrue(own.get("held"))
        # The hold is released and the plan resumed: its other kept results are collected and
        # published, the conflicted one is not collected, so the pause stays.
        self.fake.scope_held = False
        with contextlib.redirect_stderr(io.StringIO()):
            event = self.tick(resume_native=True)
            event = self.tick()
        self.assertEqual(event["ownership_conflicts"], 1)
        self.assertEqual(sum(row["stage"] == "published" for row in self.fake.rows if row["plan"] == self.config["plan"]), 3)
        self.assertIn("native_paused", self.state)
        self.assertEqual(self.state["native_paused"]["count"], 1)
        self.assertEqual(event["backpressure_reason"], "native_paused")
        self.assertFalse([a for a in event["alerts"] if a["code"] == "native_pause_cleared"])

    def faulty_page(self, own):
        """A second first job appears for the page of `own`: the page names no single job (#1698)."""
        twin = copy.deepcopy(own)
        twin["job"]["id"], twin["stage"] = "e" * 64, "failed"
        twin.pop("held", None)
        self.fake.rows.append(twin)
        return twin

    def test_a_faulty_page_with_an_unpublished_result_keeps_the_pause(self):
        # #1698: a faulty page's journals are not owned either, so the pause used to end on them.
        self.tick()
        self.results_in()
        self.fake.hold = True
        self.tick()
        own = self.fake.rows[0]
        twin = self.faulty_page(own)
        self.fake.hold = False
        with contextlib.redirect_stderr(io.StringIO()):
            event = self.tick()
        self.assertEqual(event["ownership_conflicts"], 1)
        self.assertNotEqual(own["stage"], "published")
        self.assertEqual(event["backpressure_reason"], "native_paused")
        self.assertFalse([a for a in event["alerts"] if a["code"] == "native_pause_cleared"])
        self.assertEqual(self.state["native_unpublished"], [own["job"]["id"]])
        # Repaired, the page is collected and the pause ends by itself.
        self.fake.rows.remove(twin)
        event = self.tick()
        self.assertEqual(own["stage"], "published")
        self.assertNotIn("native_paused", self.state)
        self.assertEqual(len([a for a in event["alerts"] if a["code"] == "native_pause_cleared"]), 1)

    def test_a_faulty_page_with_a_result_kept_by_a_held_scope_keeps_the_pause(self):
        self.tick()
        self.results_in()
        self.fake.scope_held = True
        self.tick()
        own = self.fake.rows[0]
        self.assertTrue(own.get("held"))
        self.faulty_page(own)
        self.fake.scope_held = False
        with contextlib.redirect_stderr(io.StringIO()):
            self.tick(resume_native=True)
            event = self.tick()
        self.assertEqual(sum(row["stage"] == "published" for row in self.fake.rows), 3)
        self.assertEqual(self.state["native_paused"]["count"], 1)
        self.assertEqual(event["backpressure_reason"], "native_paused")
        self.assertFalse([a for a in event["alerts"] if a["code"] == "native_pause_cleared"])

    def test_a_pause_from_before_this_version_clears_by_its_reason_and_a_submit_pause_never_does(self):
        self.state["native_paused"] = {"at": NOW - 60, "jobs": [],
                                       "reason": "collect left a native result unpublished (boom)"}
        event = self.tick()
        self.assertNotIn("native_paused", self.state)
        (cleared,) = [a for a in event["alerts"] if a["code"] == "native_pause_cleared"]
        self.assertEqual(cleared["paused_at"], NOW - 60)
        self.state["native_paused"] = {"at": NOW - 60, "jobs": [], "reason": "trust refuses host 13"}
        event = self.tick()
        self.assertEqual(event["backpressure_reason"], "native_paused")
        self.tick(resume_native=True)
        self.assertNotIn("native_paused", self.state)

    def test_a_refused_submission_creates_nothing_and_pauses_the_plan(self):
        self.fake.refuse = {13}
        event = self.tick()
        self.assertEqual(self.fake.jobs, {})
        self.assertEqual(event["backpressure_reason"], "native_paused")
        self.assertIn("trust refuses host 13", self.state["native_paused"]["reason"])
        # Not the collect step's pause: no tick clears it (#1961), only --resume-native.
        self.fake.actions.clear()
        event = self.tick()
        self.assertEqual(self.native_submissions(), [])
        self.assertEqual(event["backpressure_reason"], "native_paused")

    def test_a_submit_pause_clears_once_every_job_it_names_is_gone(self):
        self.fake.refuse = {13}
        self.tick()
        paused = dict(self.state["native_paused"])
        named = set(paused["jobs"])
        self.assertTrue(named)
        self.assertEqual(self.fake.jobs, {})
        self.fake.refuse = set()
        # One named job still has its hand-off journal: the pause stays.
        rows = self.fake.rows
        kept = [row for row in rows if row["job"]["id"] in named][:1]
        self.assertTrue(kept)
        rows[:] = [row for row in rows if row["job"]["id"] not in named] + kept
        event = self.tick()
        self.assertEqual(event["backpressure_reason"], "native_paused")
        self.assertFalse([a for a in event["alerts"] if a["code"] == "native_pause_cleared"])
        # The last one leaves too: nothing is left to reconcile, so the pause clears itself.
        rows[:] = [row for row in rows if row["job"]["id"] not in named]
        event = self.tick()
        self.assertNotIn("native_paused", self.state)
        (cleared,) = [a for a in event["alerts"] if a["code"] == "native_pause_cleared"]
        self.assertEqual(cleared["paused_at"], paused["at"])
        self.assertIn("no job of the failed submission is left", cleared["message"])
        self.assertTrue(self.state["native_pause_clears"][-1]["gone"])
        self.assertNotIn("native_pause_submitted", self.state)

    def test_a_submit_pause_waits_for_the_jobs_past_the_five_it_names(self):
        self.config["pages_per_host"] = 24
        self.fake.refuse = {13}
        self.tick()
        paused = self.state["native_paused"]
        submitted = self.state["native_pause_submitted"]["jobs"]
        self.assertEqual(paused["jobs"], submitted[:5])
        self.assertEqual(paused["count"], len(submitted))
        self.assertGreater(len(submitted), 5)
        self.fake.refuse = set()
        # The five are gone, a sixth still has its journal.
        rows = self.fake.rows
        rows[:] = [row for row in rows if row["job"]["id"] not in submitted[:5]]
        event = self.tick()
        self.assertEqual(event["backpressure_reason"], "native_paused")
        # A pause recorded without the full list can't show that there was no sixth.
        full = self.state.pop("native_pause_submitted")
        rows[:] = [row for row in rows if row["job"]["id"] not in submitted]
        event = self.tick()
        self.assertEqual(event["backpressure_reason"], "native_paused")
        self.state["native_pause_submitted"] = full
        self.tick()
        self.assertNotIn("native_paused", self.state)

    def test_a_submit_pause_with_a_settled_collect_clears_in_the_same_tick(self):
        self.fake.refuse = {13}
        self.tick()
        named = set(self.state["native_pause_submitted"]["jobs"])
        self.fake.refuse = set()
        # An earlier tick recorded a kept result beside the pause; it has since been settled.
        self.state["native_paused"]["collect"] = {"at": 1, "cause": "collect", "jobs": ["x"]}
        self.fake.rows[:] = [row for row in self.fake.rows if row["job"]["id"] not in named]
        event = self.tick()
        self.assertNotIn("native_paused", self.state)
        self.assertEqual(len([a for a in event["alerts"] if a["code"] == "native_pause_cleared"]), 1)

    def test_a_submit_pause_stays_while_the_workunit_inventory_is_at_its_limit(self):
        self.fake.refuse = {13}
        self.tick()
        named = set(self.state["native_paused"]["jobs"])
        self.fake.refuse = set()
        self.fake.rows[:] = [row for row in self.fake.rows if row["job"]["id"] not in named]
        # Archived bundles with no journal fill the inventory: their ids are not listed, so the
        # named jobs could be among them.
        inventory = self.fake.inventory
        self.fake.inventory = lambda: {**inventory(), "existing_jobs_limit": 10, "existing_workunits": 10}
        event = self.tick()
        self.assertIn("native_paused", self.state)
        self.assertFalse([a for a in event["alerts"] if a["code"] == "native_pause_cleared"])
        self.fake.inventory = inventory
        self.tick()
        self.assertNotIn("native_paused", self.state)

    def test_a_submit_pause_stays_when_the_server_reports_no_workunit_count(self):
        self.failed_submission_with_its_journals_gone()
        inventory = self.fake.inventory
        self.fake.inventory = lambda: {k: v for k, v in inventory().items() if k != "existing_workunits"}
        self.tick()
        self.assertIn("native_paused", self.state)
        self.fake.inventory = lambda: {**inventory(), "existing_workunits": 0}
        self.tick()
        self.assertNotIn("native_paused", self.state)

    def test_a_page_whose_scan_is_gone_after_a_submit_pause_is_given_back(self):
        self.failed_submission_with_its_journals_gone()
        exported, gone, export = [], [], self.fake.export
        def without_one_scan(pages, job_ids=()):
            gone[:] = [page["page"] for page in pages if page.get("restage")][:1]
            self.fake.export_gone = set(gone)
            pages = [page for page in pages if page["page"] not in gone]
            exported.extend(page["page"] for page in pages)
            return export(pages, job_ids)
        self.fake.export = without_one_scan
        self.tick()
        self.assertEqual(len(gone), 1)
        # The others are exported in the same tick; this one's message goes back to the queue.
        self.assertTrue(exported)
        self.assertNotIn(gone[0], self.state["claims"])
        self.assertNotIn(gone[0], self.state["selected"])
        self.assertTrue([a for a in self.fake.actions if a[0] == "release"])

    def failed_submission_with_its_journals_gone(self):
        self.fake.refuse = {13}
        self.tick()
        self.fake.refuse = set()
        named = self.state["native_pause_submitted"]["jobs"]
        self.fake.rows[:] = [row for row in self.fake.rows if row["job"]["id"] not in named]
        return named

    def test_a_submit_pause_stays_while_the_server_holds_one_of_its_jobs(self):
        named = self.failed_submission_with_its_journals_gone()
        inventory = self.fake.inventory
        for what, held in (("workunit", {"existing_jobs": [named[0]], "existing_workunits": 1}),
                           ("bridge journal", {"jobs": {named[0]: {"stage": "reserved", "spool": None}}})):
            with self.subTest(what):
                self.fake.inventory = lambda held=held: {**inventory(), **held}
                self.tick()
                self.assertIn("native_paused", self.state)
        self.fake.inventory = inventory
        self.tick()
        self.assertNotIn("native_paused", self.state)

    def test_a_submit_pause_without_its_full_list_clears_only_if_it_names_fewer_than_five(self):
        named = self.failed_submission_with_its_journals_gone()
        paused = dict(self.state["native_paused"])
        # The list is missing, or is an earlier pause's.
        for submitted in (None, {"at": paused["at"] - 1, "jobs": named}):
            for count, clears in ((5, False), (4, True), (0, False)):
                with self.subTest(submitted=bool(submitted), count=count):
                    state = {"native_paused": {**paused, "jobs": [f"{n:x}" * 64 for n in range(10, 10 + count)]}}
                    if submitted:
                        state["native_pause_submitted"] = submitted
                    self.state = state
                    self.fake.rows.clear()
                    self.tick()
                    self.assertEqual("native_paused" not in self.state, clears)

    def test_a_submit_pause_rereads_the_journals_only_when_it_could_clear(self):
        self.fake.refuse = {13}
        self.tick()
        self.fake.refuse = set()
        reads, records = [], self.fake.records
        self.fake.records = lambda: reads.append(1) or records()
        self.tick()
        self.assertIn("native_paused", self.state)
        self.assertEqual(len(reads), 1)

    def test_pages_left_by_a_cleared_submit_pause_have_their_scans_pushed_again(self):
        self.failed_submission_with_its_journals_gone()
        exported, export = [], self.fake.export
        self.fake.export = lambda pages, job_ids=(): exported.extend(pages) or export(pages, job_ids)
        self.tick()
        self.assertNotIn("native_paused", self.state)
        self.assertTrue(exported)
        left = [page for page in exported if page.get("restage")]
        self.assertEqual(len(left), 4)

    def lock_timeout_on_submit(self, created=()):
        """The next submission fails as onprem-step.sh does when the lock stays held; `created`
        says what the failed step nevertheless left on the server."""
        def submit_native(units):
            self.fake.actions.append(("submit-native", list(units)))
            for job_id, _ in units:
                if job_id in created:
                    self.fake.jobs[job_id] = {"stage": "submitted", "spool": None}
            raise batch.StepLockTimeout("bridge/submit-remote failed: the BOINC host's step lock stayed held; nothing ran")
        self.fake.submit_native = submit_native

    def test_a_step_lock_timeout_that_created_nothing_is_retried_next_tick(self):
        self.lock_timeout_on_submit()
        event = self.tick()
        self.assertNotIn("native_paused", self.state)
        self.assertNotEqual(event["backpressure_reason"], "native_paused")
        self.assertEqual(self.fake.jobs, {})
        self.assertEqual(self.state["native_lock_retry"]["count"], 1)
        tried = [job for job, _ in self.native_submissions()]
        self.assertTrue(tried)
        # The jobs stay reserved: the next tick (lock free) submits the same ones, and clears the mark.
        del self.fake.submit_native
        self.fake.actions.clear()
        self.tick()
        self.assertEqual([job for job, _ in self.native_submissions()], tried)
        self.assertNotIn("native_lock_retry", self.state)
        self.assertNotIn("native_paused", self.state)

    def test_the_inventory_is_fresh_by_the_clock_after_a_long_lock_wait(self):
        # The failed submit waited 20 minutes for the lock: the new inventory is made then, and
        # is judged against that time, not against the tick's start.
        clock = [1000.0]
        original = self.fake.inventory

        def inventory():
            return {**original(), "created_at": NOW + (clock[0] - 1000.0)}

        def submit_native(units):
            self.fake.actions.append(("submit-native", list(units)))
            clock[0] += 1200
            raise batch.StepLockTimeout("lock held")
        self.fake.inventory = inventory
        self.fake.submit_native = submit_native
        with patch.object(batch.time, "monotonic", side_effect=lambda: clock[0]):
            event = self.tick()
        self.assertNotIn("native_paused", self.state)
        self.assertEqual(self.state["native_lock_retry"]["count"], 1)
        self.assertNotEqual(event["backpressure_reason"], "native_paused")

    def test_a_step_lock_timeout_pauses_if_any_workunit_or_journal_exists(self):
        for kind in ("journal", "workunit"):
            with self.subTest(kind=kind):
                self.setUp()
                first = {}
                original = self.fake.inventory

                def inventory(first=first, original=original, kind=kind):
                    snapshot = original()
                    if kind == "workunit":
                        # A workunit row without a bridge journal.
                        snapshot["existing_jobs"] = sorted(set(snapshot["existing_jobs"]) | set(self.fake.touched))
                    return snapshot
                self.fake.touched = set()
                self.fake.inventory = inventory
                real = self.fake.submit_native

                def submit_native(units, kind=kind):
                    self.fake.actions.append(("submit-native", list(units)))
                    self.fake.touched = {units[0][0]}
                    if kind == "journal":
                        self.fake.jobs[units[0][0]] = {"stage": "submitting", "spool": None}
                    raise batch.StepLockTimeout("lock held")
                self.fake.submit_native = submit_native
                event = self.tick()
                self.assertEqual(event["backpressure_reason"], "native_paused")
                self.assertIn("could not prove", self.state["native_paused"]["reason"])
                self.assertNotIn("native_lock_retry", self.state)

    def test_a_step_lock_timeout_pauses_when_the_inventory_cannot_prove_it(self):
        self.lock_timeout_on_submit()
        calls = []
        original = self.fake.inventory

        def inventory():
            calls.append(1)
            if len(calls) > 1:
                raise RuntimeError("inventory failed")
            return original()
        self.fake.inventory = inventory
        event = self.tick()
        self.assertEqual(event["backpressure_reason"], "native_paused")
        self.assertIn("could not prove", self.state["native_paused"]["reason"])

    def test_other_submit_failures_still_pause_even_with_nothing_created(self):
        def submit_native(units):
            raise RuntimeError("bridge/submit-remote failed; inspect the execution privately before retrying")
        self.fake.submit_native = submit_native
        event = self.tick()
        self.assertEqual(event["backpressure_reason"], "native_paused")
        self.assertNotIn("native_lock_retry", self.state)

    def test_repeated_step_lock_timeouts_pause_after_the_limit(self):
        self.lock_timeout_on_submit()
        for count in range(1, batch.NATIVE_LOCK_RETRY_LIMIT + 1):
            self.tick()
            self.assertNotIn("native_paused", self.state)
            self.assertEqual(self.state["native_lock_retry"]["count"], count)
        event = self.tick()
        self.assertEqual(event["backpressure_reason"], "native_paused")
        self.assertIn("step-lock timeouts in a row", self.state["native_paused"]["reason"])
        # --resume-native clears the count too.
        self.tick(resume_native=True)
        self.assertNotIn("native_paused", self.state)

    def test_reservations_a_refused_batch_left_take_no_hosts_room(self):
        # Host 5 refused: its batch's jobs stay reserved, assigned on record. With host 5 taken
        # off the list and the plan resumed, they all go to host 13, which has nothing out.
        self.config["native_hosts"] = [5, 13]
        self.fake.cpus = {5: 4, 13: 4}
        self.fake.refuse = {5}
        self.tick()
        self.assertEqual(self.fake.jobs, {})
        self.assertEqual(len(self.state["native_targets"]), 8)
        self.config["native_hosts"] = [13]
        self.config["batch_size"] = 2
        self.fake.refuse = set()
        self.fake.actions.clear()
        self.tick(resume_native=True)
        self.assertEqual([host for _, host in self.native_submissions()], [13, 13])

    def trusted(self, trusted, units=None):
        """An inventory with `native_trusted_hosts` (None: left out) and `native_host_units`."""
        inventory = self.fake.inventory

        def with_trust():
            snapshot = inventory()
            if trusted is not None:
                snapshot["native_trusted_hosts"] = trusted
            if units is not None:
                snapshot["native_host_units"] = units
            return snapshot
        self.fake.inventory = with_trust
        self.config["native_hosts"] = "trusted"

    def test_trusted_hosts_are_the_trust_lists_active_hosts_for_the_build_and_every_language(self):
        # #1780: host 9 is trusted but hasn't asked for work in a day; host 7 is trusted for
        # another build only; host 21 for English but not German, which the plan also claims.
        image, other = self.config["image"], "sha256:" + "7" * 64
        self.config["claim_languages"] = ["eng", "deu"]
        self.fake.cpus = {13: 24, 21: 8, 7: 8, 5: 2}
        self.trusted({image: {"eng": [13, 21, 9, 5], "deu": [13, 9, 5]}, other: {"eng": [7]}}, {})
        event = self.tick()
        self.assertEqual(event["native"]["hosts"], [5, 13])
        self.assertTrue(event["native"]["from_trust_list"])
        self.assertEqual(sorted({host for _, host in self.native_submissions()}), [5, 13])
        # The configuration on disk still says "trusted": the list is this tick's.
        self.assertEqual(self.config["native_hosts"], "trusted")

    def test_trusted_hosts_fail_closed_without_the_inventorys_trust_or_unit_count(self):
        for trusted, units in ((None, {}), ({self.config["image"]: {"eng": [13]}}, None)):
            with self.subTest(trusted=trusted, units=units):
                self.setUp()
                self.trusted(trusted, units)
                event = self.tick()
                self.assertEqual(self.native_submissions(), [])
                self.assertEqual(event["target_pending"], 0)
                self.assertEqual(event["backpressure_reason"], "no_native_hosts")
        # A listed plan with an inventory from before the count keeps its own count.
        self.setUp()
        self.tick()
        self.assertEqual(len(self.native_submissions()), 4)

    def test_trusted_hosts_leave_out_the_spot_checks_peers(self):
        peer = {"host": 21, "image": self.config["image"]}
        self.config[batch.NATIVE_SPOT_KEY] = {"peers": [peer], "canary_pages_per_host": 4}
        batch._validate_native_spot({**self.config, "native_hosts": "trusted"})
        self.fake.cpus = {13: 24, 21: 8}
        self.trusted({self.config["image"]: {"eng": [13, 21]}}, {})
        self.assertEqual(self.tick()["native"]["hosts"], [13])

    def test_a_native_plan_reports_its_own_platforms_results_in_progress(self):
        # #1971: the status page counts usnm_ocr_native across every platform. On 13 Nov a Linux
        # plan's alert showed 94 in progress, all on two silent Windows hosts.
        status = {"apps": {"usnm_ocr_native": {"unsent": 0, "in_progress": 97}}}
        counts = {"windows_x86_64": 94, "x86_64-pc-linux-gnu": 3}
        inventory = self.fake.inventory
        self.fake.inventory = lambda: {**inventory(), "native_in_progress_by_platform": counts}
        self.config["platform"] = "x86_64-pc-linux-gnu"
        batch._validate_native_plan(self.config)
        batch._validate_cohort_spec({"app": "usnm_ocr_native", "platform": "x86_64-pc-linux-gnu"})
        event = self.tick(server_status=status)
        self.assertEqual(event["cohort"]["platform"], "x86_64-pc-linux-gnu")
        self.assertEqual(event["cohort"]["in_progress"], 3)
        self.assertEqual(event["cohort"]["in_progress_by_platform"], counts)
        self.assertEqual(event["alerts"][0]["in_progress"], 3)
        self.assertEqual(event["alerts"][0]["in_progress_by_platform"], counts)
        # The other platform's units take none of this plan's room: admission counts its own.
        self.assertEqual(len(self.native_submissions()), 4)
        # A platform with nothing in progress has no row.
        self.setUp()
        self.fake.inventory = lambda: {**inventory(), "native_in_progress_by_platform": counts}
        self.config["platform"] = "arm64-apple-darwin"
        self.assertEqual(self.tick(server_status=status)["cohort"]["in_progress"], 0)
        # Without a platform, or from an inventory without the count, the app's count stands.
        self.setUp()
        self.fake.inventory = lambda: {**inventory(), "native_in_progress_by_platform": counts}
        event = self.tick(server_status=status)
        self.assertEqual((event["cohort"]["platform"], event["cohort"]["in_progress"]), ("all", 97))
        self.assertEqual(event["cohort"]["in_progress_by_platform"], counts)
        self.setUp()
        self.config["platform"] = "x86_64-pc-linux-gnu"
        event = self.tick(server_status=status)
        self.assertEqual(event["cohort"]["in_progress"], 97)
        self.assertIsNone(event["cohort"]["in_progress_by_platform"])
        for bad in ({"windows x86": 1}, {"windows_x86_64": -1}, {"windows_x86_64": "1"}, [1]):
            with self.subTest(bad=bad):
                self.setUp()
                self.fake.inventory = lambda: {**inventory(), "native_in_progress_by_platform": bad}
                with self.assertRaisesRegex(ValueError, "native platform inventory"):
                    self.tick()

    def test_a_hosts_room_is_shared_by_every_native_plan(self):
        # #1780: host 13's room is 4. Another plan has 3 units on it, and a spot replay one, so
        # this plan sends none; its own units in the count aren't counted twice.
        own = "f" * 64
        self.trusted({self.config["image"]: {"eng": [13, 5]}},
                     {"13": {"units": 4, "jobs": ["c" * 64, "d" * 64, "e" * 64]}, "5": {"units": 1, "jobs": [own]}})
        self.fake.cpus = {13: 24, 5: 3}
        self.state["native_targets"] = {own: 5}
        event = self.tick()
        self.assertEqual(event["native"]["other_units"], {"5": 0, "13": 4})
        self.assertEqual(event["native"]["slots"], {"5": 3, "13": 0})
        hosts = [host for _, host in self.native_submissions()]
        self.assertEqual(hosts, [5, 5, 5])
        # The same holds for a listed plan whose inventory has the count.
        self.setUp()
        self.config["native_hosts"] = [13]
        inventory = self.fake.inventory
        self.fake.inventory = lambda: {**inventory(), "native_host_units": {"13": {"units": 3, "jobs": []}}}
        self.assertEqual(self.tick()["native"]["slots"], {"13": 1})
        self.assertEqual(len(self.native_submissions()), 1)

    def test_each_job_goes_only_to_hosts_trusted_for_its_own_language(self):
        # #1780 review: a job reserved under another tick's --claim-language (here every job
        # is German, the plan now claims English) goes only to a host trusted for German.
        export = self.fake.export

        def german(pages, job_ids=()):
            export(pages, job_ids)
            for row in self.fake.rows:
                row["job"]["message"]["language"] = "deu"
        self.fake.export = german
        self.fake.cpus = {13: 24, 5: 24}
        self.trusted({self.config["image"]: {"eng": [13, 5], "deu": [5]}}, {})
        self.tick()
        self.assertEqual({host for _, host in self.native_submissions()}, {5})
        self.assertEqual(len(self.native_submissions()), 4)

    def test_jobs_no_host_is_admitted_for_never_hold_back_the_ones_after_them(self):
        # #1780 review: submit_limit bounds the jobs assigned, not the jobs looked at, so the
        # first reserved jobs being German (no host trusted for it) don't block the English ones.
        export = self.fake.export

        def mixed(pages, job_ids=()):
            export(pages, job_ids)
            for n, row in enumerate(self.fake.rows):
                row["job"]["message"]["language"] = "deu" if n < 6 else "eng"
        self.fake.export = mixed
        self.config.update(pages_per_host=10)
        self.fake.cpus = {13: 10}
        self.trusted({self.config["image"]: {"eng": [13]}}, {})
        self.tick()
        languages = {row["job"]["id"]: row["job"]["message"]["language"] for row in self.fake.rows}
        sent = self.native_submissions()
        self.assertEqual((len(sent), {languages[job_id] for job_id, _ in sent}), (4, {"eng"}))
        # The English results come in; the six German jobs stay reserved. With room for two
        # submissions, the two new English jobs go, past the German ones ahead of them.
        self.results_in()
        self.fake.actions.clear()
        self.tick(refill_cap=2)
        languages = {row["job"]["id"]: row["job"]["message"]["language"] for row in self.fake.rows}
        sent = self.native_submissions()
        self.assertEqual((len(sent), {languages[job_id] for job_id, _ in sent}), (2, {"eng"}))

    def test_assigning_passes_over_a_job_no_admitted_host_has_room_for(self):
        slots = {13: 2, 5: 1}
        admits = {"a": {5}, "b": {5}, "c": {13}, "d": set()}.get
        self.assertEqual(batch.assign_native_hosts(["a", "b", "c", "d"], slots, {}, admits),
                         [("a", 5), ("c", 13)])
        self.assertEqual(batch.assign_native_hosts(["a", "b", "c"], slots, {}), [("a", 13), ("b", 5), ("c", 13)])
        self.assertEqual(batch.assign_native_hosts(["a", "b", "c", "d"], slots, {}, admits, limit=1), [("a", 5)])

    def test_a_native_gold_pass_at_the_cap_retires_then_issues_what_a_fresh_count_allows(self):
        # #1780 review: superseded units could fill the cap for good, so at the cap a native plan
        # still runs a cleanup-only gold-onboard (GOLD_MAX_HOSTS=0), then counts the room again.
        steps = []
        self.fake.step = lambda target, step, **variables: steps.append((step, variables["GOLD_MAX_HOSTS"]))
        config = {**self.config, "gold_onboarding": [dict(GOLD, max_hosts=5)]}
        runs, reserved = batch.gold_onboarding(config, {}, self.fake, lambda: None, NOW, held=False, room=0,
                                               recount=lambda: 3)
        self.assertEqual(steps, [("gold-onboard", 0), ("gold-onboard", 3), ("gold-promote", 5)])
        self.assertEqual((runs[0]["steps"]["gold-retire"], runs[0]["max_hosts"], reserved), ("ok", 3, 3))
        steps.clear()
        runs, reserved = batch.gold_onboarding(config, {}, self.fake, lambda: None, NOW, held=False, room=0,
                                               recount=lambda: 0)
        self.assertEqual(steps, [("gold-onboard", 0), ("gold-promote", 5)])
        self.assertEqual(runs[0]["steps"]["gold-onboard"], batch.GOLD_SKIPPED_AT_CAP)
        # A container plan at the cap still skips gold-onboard altogether.
        steps.clear()
        batch.gold_onboarding({**config, "app": "usnm_ocr"}, {}, self.fake, lambda: None, NOW, held=False, room=0)
        self.assertEqual(steps, [("gold-promote", 5)])

    def test_a_native_plans_gold_onboarding_is_a_campaign_for_every_able_host(self):
        # #1780: no host is named; GOLD_NATIVE makes gold-onboard reach every host a live
        # usnm_gold_native version of the build could be sent to, and trust stays the gate.
        steps = []
        self.fake.step = lambda target, step, **variables: steps.append((step, variables))
        self.config["gold_onboarding"] = [dict(GOLD, engine_base="sha256:" + "2" * 64)]
        loaded = batch._validate_native_plan(self.config)
        self.assertIsNone(loaded)
        self.tick()
        self.assertEqual([step for step, _ in steps], ["gold-onboard", "gold-promote"])
        self.assertEqual(steps[0][1]["GOLD_NATIVE"], 1)
        self.assertEqual(steps[0][1]["GOLD_ENGINE_IMAGE"], self.config["image"])
        self.assertNotIn("GOLD_NATIVE_HOSTS", steps[0][1])
        onprem = (Path(batch.__file__).parent / "onprem-step.sh").read_text()
        self.assertIn(" GOLD_MAX_HOSTS GOLD_NATIVE ", onprem)
        self.assertNotIn("GOLD_NATIVE_HOSTS", onprem.split("SSH_GOLD_ONBOARD_VARS=", 1)[1].split("\n", 1)[0])

    def test_a_collect_failure_that_publishes_everything_still_stops_the_tick(self):
        self.tick()
        self.results_in()

        def collect(job_id, spool):
            # Every result is published, and the step still fails: nothing is held to pause on.
            for row in self.fake.rows:
                row["stage"] = "published"
            raise RuntimeError("late transport error")
        self.fake.collect = collect
        with self.assertRaisesRegex(RuntimeError, "late transport error"):
            self.tick()

    def test_config_validation_and_digest(self):
        path = Path(tempfile.mkdtemp()) / "native.json"
        self.addCleanup(shutil.rmtree, path.parent)

        def load(value):
            path.write_text(json.dumps({k: v for k, v in value.items()
                                        if k != "pages" or value.get("source") != "queue"}))
            return batch.load_config(path)

        loaded = load(self.config)
        self.assertEqual(loaded["native_hosts"], [13])
        self.assertEqual(load(native_config(hosts=()))["native_hosts"], [])
        self.assertEqual(load({**self.config, "native_hosts": "trusted"})["native_hosts"], "trusted")
        self.assertEqual(batch.digest(self.config), batch.digest({**self.config, "native_hosts": "trusted"}))
        self.assertIn("gold_onboarding", load({**self.config, "gold_onboarding": [dict(GOLD)]}))
        self.assertEqual(load({**self.config, "units_per_cpu": 4})["units_per_cpu"], 4)
        # A plan without it keeps its digest; one with it is a different allocation.
        self.assertNotEqual(batch.digest(self.config), batch.digest({**self.config, "units_per_cpu": 4}))
        # Widening the hosts one at a time needs no migration.
        self.assertEqual(batch.digest(native_config(hosts=(13,))), batch.digest(native_config(hosts=(13, 5))))
        bad = [
            {k: v for k, v in self.config.items() if k != "native_hosts"},
            {**self.config, "native_hosts": [13, 13]},
            {**self.config, "native_hosts": [0]},
            {**self.config, "native_hosts": ["13"]},
            {**self.config, "native_hosts": "all"},
            {**queue_config(), "native_hosts": "trusted"},
            {**self.config, "native_hosts": list(range(1, batch.MAX_NATIVE_HOSTS + 2))},
            {k: v for k, v in self.config.items() if k != "claim_languages"},
            {**self.config, "pages_per_unit": {"ocr-bulk": 4}, "bundle_app_version": 106},
            {**self.config, "bundle_app_version": 106},
            {**queue_config(), "native_hosts": [13]},
            {**self.config, "units_per_cpu": 0},
            {**self.config, "units_per_cpu": 17},
            {**self.config, "units_per_cpu": True},
            {**self.config, "units_per_cpu": "2"},
            {**queue_config(), "units_per_cpu": 2},
            {**queue_config(), "cohorts": {"native": {"app": "usnm_ocr_native"}}},
        ]
        for value in bad:
            with self.subTest(value={k: value[k] for k in value if k not in queue_config()}):
                with self.assertRaises(ValueError):
                    load(value)
        # Only a queue-fed plan can be native.
        pages = config()
        pages.update(app="usnm_ocr_native", native_hosts=[13])
        with self.assertRaises(ValueError):
            load(pages)

    def test_dry_run_shows_the_hosts_and_resume_is_passed_to_the_tick(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        path = directory / "native.json"
        path.write_text(json.dumps({k: v for k, v in self.config.items() if k != "pages"}))
        output = io.StringIO()
        with patch.object(batch.subprocess, "run", side_effect=AssertionError("offline")), \
                contextlib.redirect_stdout(output):
            self.assertEqual(batch.main(["--config", str(path), "--state-dir", str(directory / "s")]), 0)
        plan = json.loads(output.getvalue())
        self.assertEqual((plan["app"], plan["native_hosts"], plan["pages_per_host"]),
                         ("usnm_ocr_native", [13], 4))
        with patch.object(batch.Transport, "lock", return_value=contextlib.nullcontext()), \
                patch.object(batch, "tick", return_value={}) as tick, \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(batch.main(["--config", str(path), "--state-dir", str(directory / "s"),
                                         "--apply", "--resume-native"]), 0)
        self.assertTrue(tick.call_args.kwargs["resume_native"])
        container = directory / "container.json"
        container.write_text(json.dumps({k: v for k, v in queue_config().items() if k != "pages"}))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(batch.main(["--config", str(container), "--state-dir", str(directory / "c"),
                                         "--resume-native"]), 1)
        self.assertIn("--resume-native is for usnm_ocr_native plans", err.getvalue())

    def test_transport_sends_each_unit_with_its_host(self):
        transport = batch.Transport(self.config, Path("."))
        units = [(f"{n:064x}", 13) for n in range(1, 102)]
        with patch.object(transport, "step") as step:
            transport.submit_native(units)
        self.assertEqual([c.args[:2] for c in step.call_args_list], [("bridge", "submit-remote")] * 2)
        first = step.call_args_list[0].kwargs["NATIVE_UNITS"].split(",")
        self.assertEqual((len(first), first[0]), (100, f"{1:064x}=13"))
        self.assertEqual(step.call_args_list[1].kwargs["NATIVE_UNITS"], f"{101:064x}=13")

    def test_assign_native_hosts_never_passes_a_hosts_room(self):
        self.assertEqual(batch.assign_native_hosts(["a", "b", "c", "d"], {5: 2, 13: 1}, {13: 1}),
                         [("a", 5), ("b", 5)])
        self.assertEqual(batch.assign_native_hosts(["a"], {}, {}), [])


class QueueModeTests(unittest.TestCase):
    def setUp(self):
        self.config = queue_config()
        self.state = {}
        self.fake = QueueFake([message(number) for number in range(1, 8)])
        self.fake.assertions = []
        self.saved = []

    def tick(self):
        return batch.tick(self.config, self.state, self.fake,
                          lambda: self.saved.append(copy.deepcopy(self.state)), NOW)

    def test_a_selected_page_waiting_for_its_own_message_takes_no_submit_room(self):
        for blocked, submitted in ((True, 1), (False, 0)):
            with self.subTest(blocked=blocked):
                self.setUp()
                self.fake.waiting = []
                # Page 1's export was interrupted, then a newer message was claimed for it.
                ready, held = message(2), message(1)
                feed = batch.QueueFeed(self.config, self.state, self.fake, lambda: None)
                feed.record([ready, held], 2, now=NOW)
                for item in (ready, held):
                    self.state["claims"][item["page"]]["scan"] = f"{item['scan']}.jp2"
                if blocked:
                    with skips_conflicts():
                        feed.record([{**held, "message_sha256": "e" * 64}], 1, {}, now=NOW)
                self.state["selected"] = {held["page"]: NOW}
                self.fake.rows.append(record(ready["page"], 2))
                if not blocked:
                    # Its scan isn't pushed yet, so it waits for the export with its claim.
                    self.state["claims"][held["page"]]["scan"] = None
                batch.tick(self.config, self.state, self.fake, lambda: None, NOW, max_global_pending=1)
                self.assertEqual(len([a for a in self.fake.actions if a[0] == "submit"]), submitted)

    def test_a_page_that_failed_for_good_stops_the_tick_or_is_dead_lettered(self):
        # #1154: without --dead-letter-failed the tick stops and names the page.
        self.tick()
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        self.fake.terminal = True
        with self.assertRaisesRegex(ValueError, r"terminal BOINC failure: sn12345678/1900-01-01/ed-1/seq-1 .*--dead-letter-failed"):
            self.tick()
        self.assertFalse([a for a in self.fake.actions if a[0] == "dead-letter"])
        # With it, both failed pages go to ocr-deadletter once, and the feed goes on.
        self.fake.terminal = False
        before = len(self.fake.actions)
        event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
        # Not held: the feed claims and exports pages in their place.
        after = self.fake.actions[before:]
        self.assertTrue([a for a in after if a[0] == "claim"], after)
        self.assertTrue([a for a in after if a[0] == "export"], after)
        letters = [a for a in self.fake.actions if a[0] == "dead-letter"]
        failed_jobs = sorted(row["job"]["id"] for row in self.fake.rows if row["stage"] == "failed")
        self.assertEqual(len(failed_jobs), 2)
        self.assertEqual(letters, [("dead-letter", failed_jobs)])
        self.assertEqual(len(self.state["dead_lettered"]), 2)
        # The dead-lettered pages are not pending.
        self.assertNotIn("sn12345678/1900-01-01/ed-1/seq-1",
                         [page for page, record in batch.owned_records(self.config, self.fake.records()).items()
                          if record["stage"] not in ("published", "failed")])
        self.assertIn("selected", event)
        batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
        self.assertEqual(len([a for a in self.fake.actions if a[0] == "dead-letter"]), 1)

    def fail_dead_letters(self, broken):
        """Every dead-letter step that holds a job of `broken` fails, after settling nothing."""
        original = self.fake.dead_letter

        def dead_letter(doc_ids):
            original(doc_ids)
            if set(doc_ids) & broken:
                error = RuntimeError("handoff/dead-letter failed; inspect the execution privately before retrying")
                error.step_ended = True
                raise error

        self.fake.dead_letter = dead_letter
        self.receipts = []
        self.fake.keep_dead_letter_receipt = self.receipts.append

    def letters(self, since=0):
        return [a[1] for a in self.fake.actions[since:] if a[0] == "dead-letter"]

    def two_failed_pages(self):
        self.tick()
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        self.fake.terminal = True
        with self.assertRaisesRegex(ValueError, "terminal BOINC failure"):
            self.tick()
        self.fake.terminal = False
        failed = sorted(row["job"]["id"] for row in self.fake.rows if row["stage"] == "failed")
        self.assertEqual(len(failed), 2)
        return failed

    def test_a_dead_letter_that_fails_after_the_lock_is_lost_stops_the_tick_and_records_nothing(self):
        for pages in (2, 1):
            with self.subTest(pages=pages):
                self.setUp()
                failed = self.two_failed_pages()
                self.fail_dead_letters(set(failed))
                failing = self.fake.dead_letter

                def dead_letter(doc_ids):
                    self.fake.lock_lost = "the controller lock was taken or expired"
                    failing(doc_ids)

                self.fake.dead_letter = dead_letter
                before = len(self.fake.actions)
                with patch.object(batch, "STEP_IDS", pages), self.assertRaisesRegex(RuntimeError, "dead-letter failed"):
                    batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
                self.assertEqual(self.letters(before), [failed[:pages]])
                self.assertEqual((self.receipts, self.state.get("dead_letter_failures")), ([], {}))
                self.assertEqual(self.state["dead_lettered"], {})

    def test_one_job_whose_dead_letter_fails_does_not_stop_the_others_or_the_tick(self):
        bad, good = self.two_failed_pages()
        broken = {bad}
        self.fail_dead_letters(broken)
        before = len(self.fake.actions)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
        # The step is split until the job is found. The other is settled and the feed goes on.
        self.assertEqual(self.letters(before), [[bad, good], [bad], [good]])
        self.assertEqual(self.receipts, [bad])
        after = [a[0] for a in self.fake.actions[before:]]
        self.assertIn("claim", after)
        self.assertIn("export", after)
        # The archive reads `dead_lettered` as proof that the queue message ended.
        self.assertEqual(self.state["dead_lettered"], {good: int(NOW)})
        self.assertEqual(self.state["dead_letter_failures"],
                         {bad: {"first": int(NOW), "tries": 1, "retry_at": int(NOW) + batch.DEAD_LETTER_RETRY_SECS}})
        self.assertEqual(event["dead_letters_failed"], 1)
        alert, = [a for a in event["alerts"] if a["code"] == "dead_letter_failed"]
        self.assertEqual((alert["pages"], alert["first"][0]["job"]), (1, bad))
        logged, = [json.loads(line) for line in err.getvalue().splitlines() if "boinc_batch_dead_letter_failed" in line]
        self.assertEqual((logged["job"], logged["tries"]), (bad, 1))

        # Before its time it is left alone, and still reported. After it, the wait doubles.
        before = len(self.fake.actions)
        event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW + 60, dead_letter_failed=True)
        self.assertEqual((self.letters(before), event["dead_letters_failed"]), ([], 1))
        later = NOW + batch.DEAD_LETTER_RETRY_SECS
        with contextlib.redirect_stderr(io.StringIO()):
            batch.tick(self.config, self.state, self.fake, lambda: None, later, dead_letter_failed=True)
        self.assertEqual(self.letters(before), [[bad]])
        self.assertEqual(self.state["dead_letter_failures"][bad],
                         {"first": int(NOW), "tries": 2, "retry_at": int(later) + 2 * batch.DEAD_LETTER_RETRY_SECS})

        # Once the step works for it, it is settled and nothing is left to report.
        broken.clear()
        event = batch.tick(self.config, self.state, self.fake, lambda: None,
                           later + 2 * batch.DEAD_LETTER_RETRY_SECS, dead_letter_failed=True)
        self.assertEqual((set(self.state["dead_lettered"]), self.state["dead_letter_failures"]), ({bad, good}, {}))
        self.assertEqual(event["dead_letters_failed"], 0)
        # Both count as the last day's until 24 hours have gone, as does a scan that was cut short.
        self.assertEqual(event["dead_letters_last_day"], 2)
        end = later + 2 * batch.DEAD_LETTER_RETRY_SECS
        self.state["dead_lettered"][good] = end - 86400
        self.state["source_truncated"] = {"p": {"at": end - 86399}, "q": {"at": end - 86400}}
        event = batch.tick(self.config, self.state, self.fake, lambda: None, end, dead_letter_failed=True)
        self.assertEqual(event["dead_letters_last_day"], 2)  # `bad` and "p"
        self.assertFalse([a for a in event["alerts"] if a["code"] == "dead_letter_failed"])

    def test_the_wait_for_a_failing_dead_letter_has_a_maximum(self):
        bad, _ = self.two_failed_pages()
        self.fail_dead_letters({bad})
        self.state["dead_letter_failures"] = {bad: {"first": 1, "tries": 5000, "retry_at": 1}}
        with contextlib.redirect_stderr(io.StringIO()):
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
        self.assertEqual(self.state["dead_letter_failures"][bad]["retry_at"],
                         int(NOW) + batch.DEAD_LETTER_RETRY_MAX_SECS)

    def test_a_tick_stops_trying_dead_letters_after_its_limit_of_failed_steps(self):
        failed = self.two_failed_pages()
        self.fail_dead_letters(set(failed))
        before = len(self.fake.actions)
        with patch.object(batch, "DEAD_LETTER_FAILED_STEPS", 2), contextlib.redirect_stderr(io.StringIO()):
            event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
        self.assertEqual(self.letters(before), [failed, failed[:1]])
        # The one the tick didn't get to is reported too, and is tried by the next tick.
        self.assertEqual(event["dead_letters_failed"], 2)
        self.assertEqual(set(self.state["dead_letter_failures"]), {failed[0]})
        self.assertEqual(self.state["dead_lettered"], {})

    def test_slow_failures_end_a_ticks_dead_letters_and_the_next_tick_goes_on_from_the_split(self):
        bad, good = self.two_failed_pages()
        self.fail_dead_letters({bad})
        clock = [1000.0]
        step = self.fake.dead_letter

        def slow(doc_ids):
            clock[0] += batch.DEAD_LETTER_BUDGET_SECS
            step(doc_ids)

        self.fake.dead_letter = slow
        before = len(self.fake.actions)
        with patch.object(batch.time, "monotonic", side_effect=lambda: clock[0]), \
                contextlib.redirect_stderr(io.StringIO()):
            event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
            self.assertEqual(self.letters(before), [[bad, good]])
            self.assertEqual((event["dead_letters_failed"], self.state["dead_letter_split"]), (2, 1))
            # The refill was not held up.
            self.assertIn("export", [a[0] for a in self.fake.actions[before:]])
            before = len(self.fake.actions)
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW + 60, dead_letter_failed=True)
            self.assertEqual(self.letters(before), [[bad]])
            # The wait starts when the step failed, not when its tick began.
            self.assertEqual(self.state["dead_letter_failures"][bad]["retry_at"],
                             int(NOW) + 60 + batch.DEAD_LETTER_BUDGET_SECS + batch.DEAD_LETTER_RETRY_SECS)
            before = len(self.fake.actions)
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW + 120, dead_letter_failed=True)
        self.assertEqual(self.letters(before), [[good]])
        self.assertIn(good, self.state["dead_lettered"])
        self.assertNotIn("dead_letter_split", self.state)

    def test_a_job_due_for_another_try_gets_one_among_new_failures(self):
        new, due = self.two_failed_pages()
        self.fail_dead_letters({new, due})
        self.state["dead_letter_failures"] = {due: {"first": 1, "tries": 1, "retry_at": 1}}
        before = len(self.fake.actions)
        with patch.object(batch, "DEAD_LETTER_FAILED_STEPS", 2), \
                patch.object(batch, "chunks", side_effect=lambda items, size=None: [[i] for i in items] * 3), \
                contextlib.redirect_stderr(io.StringIO()):
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
        self.assertEqual(self.letters(before), [[new], [due]])

    def test_slow_new_failures_cannot_postpone_a_due_job_for_ever(self):
        new, due = self.two_failed_pages()
        broken = {new}
        self.fail_dead_letters(broken)
        self.state["dead_letter_failures"] = {due: {"first": 1, "tries": 1, "retry_at": 1}}
        clock = [1000.0]
        step = self.fake.dead_letter

        def slow(doc_ids):
            clock[0] += batch.DEAD_LETTER_BUDGET_SECS
            step(doc_ids)

        self.fake.dead_letter = slow
        before = len(self.fake.actions)
        with patch.object(batch.time, "monotonic", side_effect=lambda: clock[0]), \
                contextlib.redirect_stderr(io.StringIO()):
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
            self.assertEqual(self.letters(before), [[new]])
            # As if the job were a new failure again: the turn is still the due one's.
            del self.state["dead_letter_failures"][new]
            before = len(self.fake.actions)
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW + 60, dead_letter_failed=True)
        self.assertEqual(self.letters(before), [[due]])
        self.assertIn(due, self.state["dead_lettered"])

    def test_due_jobs_that_now_succeed_stop_at_the_time_limit_too(self):
        failed = self.two_failed_pages()
        self.fail_dead_letters(set())
        self.state["dead_letter_failures"] = {job: {"first": 1, "tries": 1, "retry_at": 1} for job in failed}
        clock = [1000.0]
        step = self.fake.dead_letter

        def slow(doc_ids):
            clock[0] += batch.DEAD_LETTER_BUDGET_SECS
            step(doc_ids)

        self.fake.dead_letter = slow
        before = len(self.fake.actions)
        with patch.object(batch.time, "monotonic", side_effect=lambda: clock[0]):
            event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
        self.assertEqual(self.letters(before), [failed[:1]])
        self.assertEqual(event["dead_letters_failed"], 1)

    def test_a_known_failed_dead_letter_stays_reported_when_another_plan_has_a_journal_of_its_page(self):
        bad, good = self.two_failed_pages()
        self.fail_dead_letters({bad})
        with contextlib.redirect_stderr(io.StringIO()):
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
        row, = [row for row in self.fake.rows if row["job"]["id"] == bad]
        other = copy.deepcopy(row)
        other.update(plan="plan-b", stage="submitted")
        other["job"]["id"] = "b" * 64
        self.fake.rows.append(other)
        before = len(self.fake.actions)
        with contextlib.redirect_stderr(io.StringIO()):
            event = batch.tick(self.config, self.state, self.fake, lambda: None,
                               NOW + batch.DEAD_LETTER_RETRY_SECS, dead_letter_failed=True)
        self.assertEqual(self.letters(before), [])
        self.assertEqual(event["dead_letters_failed"], 1)
        self.assertIn("ownership_conflict", [a["code"] for a in event["alerts"]])

    def test_a_failed_job_that_had_no_try_yet_stays_reported_when_another_plan_has_a_journal_of_its_page(self):
        bad, good = self.two_failed_pages()
        self.fail_dead_letters({bad})
        with patch.object(batch, "DEAD_LETTER_FAILED_STEPS", 1), contextlib.redirect_stderr(io.StringIO()):
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
            self.assertEqual((self.state["dead_letter_failures"], self.state["dead_letter_deferred"]),
                             ({}, sorted([bad, good])))
            row, = [row for row in self.fake.rows if row["job"]["id"] == good]
            other = copy.deepcopy(row)
            other.update(plan="plan-b", stage="submitted")
            other["job"]["id"] = "b" * 64
            self.fake.rows.append(other)
            for later in (60, 120):  # the other job's own step does not forget it
                event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW + later, dead_letter_failed=True)
                self.assertEqual(event["dead_letters_failed"], 2)
                self.assertEqual(self.state["dead_letter_deferred"], [good])
            # The page is this plan's alone again, so the job is tried and is no longer kept.
            self.fake.rows.remove(other)
            event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW + 180, dead_letter_failed=True)
        self.assertIn(good, self.state["dead_lettered"])
        self.assertEqual((event["dead_letters_failed"], self.state["dead_letter_deferred"]), (1, []))

    def test_a_failed_job_seen_first_with_another_plans_journal_of_its_page_is_reported(self):
        bad, good = self.two_failed_pages()
        self.fail_dead_letters(set())
        row, = [row for row in self.fake.rows if row["job"]["id"] == bad]
        other = copy.deepcopy(row)
        other.update(plan="plan-b", stage="submitted")
        other["job"]["id"] = "b" * 64
        self.fake.rows.append(other)
        for later in (0, 60):
            before = len(self.fake.actions)
            event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW + later, dead_letter_failed=True)
            self.assertNotIn(bad, [job for step in self.letters(before) for job in step])
            self.assertEqual(event["dead_letters_failed"], 1)
            alert, = [a for a in event["alerts"] if a["code"] == "dead_letter_failed"]
            self.assertEqual([entry["job"] for entry in alert["first"]], [bad])
        self.assertEqual(list(self.state["dead_lettered"]), [good])
        # The page is this plan's alone again: the job is tried, and the report ends.
        self.fake.rows.remove(other)
        event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW + 120, dead_letter_failed=True)
        self.assertIn(bad, self.state["dead_lettered"])
        self.assertEqual(event["dead_letters_failed"], 0)

    def test_a_dead_letter_that_went_while_the_lock_was_lost_is_not_recorded(self):
        failed = self.two_failed_pages()
        self.fail_dead_letters(set())
        step = self.fake.dead_letter

        def dead_letter(doc_ids):
            step(doc_ids)
            self.fake.lock_lost = "the controller lock was taken or expired"

        self.fake.dead_letter = dead_letter
        before = len(self.fake.actions)
        with self.assertRaisesRegex(RuntimeError, "controller lock lost: the controller lock was taken"):
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
        self.assertEqual(self.letters(before), [failed])
        self.assertFalse(self.state.get("dead_lettered"))
        self.assertFalse(self.state.get("dead_letter_failures"))

    def test_a_dead_letter_failure_that_says_nothing_of_its_jobs_still_stops_the_tick(self):
        # The step lock stayed held, the evidence was not kept, or the outcome isn't known (the
        # controller's lock lost, ssh gone, a timeout).
        self.two_failed_pages()
        for error in (batch.StepLockTimeout("lock held"), batch.FailureReceiptError("no receipt"),
                      RuntimeError("controller lock lost: x; the tick stops")):
            with self.subTest(type(error).__name__), \
                    patch.object(self.fake, "dead_letter", side_effect=error), \
                    self.assertRaises(type(error)):
                batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
            self.assertFalse(self.state.get("dead_lettered"))
            self.assertFalse(self.state.get("dead_letter_failures"))

    def test_a_run_with_a_failed_dead_letter_reports_its_tick_and_ends_as_failed(self):
        self.fake.lock = lambda: contextlib.nullcontext()
        event = {"event": "boinc_batch_tick", "dead_letters_failed": 1}
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "state.json").write_text(json.dumps({"config_sha256": "x"}))
            out, err = io.StringIO(), io.StringIO()
            with patch.object(batch, "load_config", return_value=self.config), \
                    patch.object(batch, "digest", return_value="x"), \
                    patch.object(batch, "Transport", return_value=self.fake), \
                    patch.object(batch, "tick", return_value=event), \
                    patch.object(batch.time, "time", return_value=NOW), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(batch.main(["--config", "c.json", "--state-dir", directory,
                                             "--apply", "--dead-letter-failed"]), 1)
        self.assertEqual(json.loads(out.getvalue().splitlines()[-1])["dead_letters_failed"], 1)
        failure, = [json.loads(line) for line in err.getvalue().splitlines() if "boinc_batch_failure" in line]
        self.assertIn("handoff/dead-letter failed for 1 page", failure["error"])
        self.assertIn("timings", json.loads(out.getvalue().splitlines()[-1]))
        self.assertNotIn("timings", failure)  # the readers of these lines add them up

    def test_a_terminal_only_collect_may_also_hold_or_pass_over_requeued_jobs(self):
        # One collect step takes a tick's jobs together. Beside the page that failed for good it
        # can keep a job under a held scope (#835) and end at a requeued page's marker (#1059):
        # neither is published and neither is a failure, so the tick still goes on.
        self.tick()
        terminal, other = sorted(self.fake.jobs)[:2]
        fresh = copy.deepcopy((self.state, self.fake.rows, self.fake.jobs))

        def tick(outcome, bridge_stage, said=None):
            self.state, self.fake.rows, self.fake.jobs = copy.deepcopy(fresh)
            for job_id in (terminal, other):
                self.fake.jobs[job_id]["spool"] = "/project/usnmocr/results/batch1"
            self.fake.jobs[other]["stage"] = bridge_stage

            def collect_batch(pairs):
                for job_id, _ in pairs:
                    self.fake.actions.append(("collect", job_id))
                    row = next(row for row in self.fake.rows if row["job"]["id"] == job_id)
                    if job_id == terminal:
                        row["stage"] = "failed"
                    elif outcome == "held":
                        row["held"] = "scope pol/pol is held from publication: not calibrated"
                error = RuntimeError("collect failed; inspect the execution privately before retrying")
                if said is not None:
                    error.collect_failed_lines = "".join(f"usnm-boinc-handoff: collect failed for {job_id}\n" for job_id in said[0]) + (
                        f"usnm-boinc-handoff: collect failed for {said[1]} of {len(pairs)} jobs\n")
                raise error

            self.fake.collect_batch = collect_batch
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
            self.assertIn("selected", event)
            events = [json.loads(line) for line in stderr.getvalue().splitlines() if line.startswith("{")]
            self.assertEqual([e["jobs"] for e in events if e.get("event") == "boinc_batch_collect_terminal_only"], [2])
            row = next(row for row in self.fake.rows if row["job"]["id"] == other)
            self.assertNotEqual(row["stage"], "published")

        # Its own result is in and its scope is held: the collect kept it.
        tick("held", "submitted")
        # The bridge put it back to reserved before this tick: the collect ends at the marker.
        # The collect's own output says it failed on the terminal page alone.
        tick("left", "reserved", ([terminal], 1))
        # A reserved journal alone doesn't prove the collect got to the marker: when the collect
        # failed on that job too (a transfer error, say), when its output names fewer jobs than
        # it counts, or when there is no output to read, the tick fails.
        for said in (([terminal, other], 2), ([terminal], 2), None):
            with self.assertRaisesRegex(RuntimeError, "collect failed"):
                tick("left", "reserved", said)
        # Left as it was with the bridge's journal at submitted, nothing explains it: the tick
        # fails, as it did before.
        with self.assertRaisesRegex(RuntimeError, "collect failed"):
            tick("left", "submitted", ([terminal], 1))

    def test_what_a_collect_budget_left_untried_is_no_part_of_its_failure(self):
        # The one page tried failed for good, and the other was not reached: the tick goes on.
        self.tick()
        terminal, other = sorted(self.fake.jobs)[:2]
        for job_id in (terminal, other):
            self.fake.jobs[job_id]["spool"] = "/project/usnmocr/results/batch1"
        fresh = copy.deepcopy((self.state, self.fake.rows, self.fake.jobs))

        def tick(say_tried):
            self.state, self.fake.rows, self.fake.jobs = copy.deepcopy(fresh)

            def collect_batch(pairs, budget_seconds):
                next(row for row in self.fake.rows if row["job"]["id"] == terminal)["stage"] = "failed"
                error = RuntimeError("collect failed; inspect the execution privately before retrying")
                if say_tried:
                    error.tried = [pair for pair in pairs if pair[0] == terminal]
                raise error

            self.fake.collect_batch = collect_batch
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True,
                           collect_budget_secs=60)
            return [json.loads(line) for line in stderr.getvalue().splitlines() if line.startswith("{")]

        self.assertEqual([e["jobs"] for e in tick(True)
                          if e.get("event") == "boinc_batch_collect_terminal_only"], [1])
        with self.assertRaisesRegex(RuntimeError, "collect failed"):
            tick(False)

    def test_a_collect_that_counts_a_failed_page_as_handled_needs_no_failure_to_settle_it(self):
        # #2518: the collect step now ends well when all it found was a page that failed for
        # good. The tick settles the page from its journal, as it does after a failed collect.
        self.tick()
        terminal = sorted(self.fake.jobs)[0]
        self.fake.jobs[terminal]["spool"] = "/project/usnmocr/results/batch1"
        fresh = copy.deepcopy((self.state, self.fake.rows, self.fake.jobs))

        def collect_batch(pairs):
            for job_id, _ in pairs:
                self.fake.actions.append(("collect", job_id))
                next(row for row in self.fake.rows if row["job"]["id"] == job_id)["stage"] = "failed"

        self.fake.collect_batch = collect_batch
        before = len(self.fake.actions)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
        self.assertIn("selected", event)
        self.assertEqual([a for a in self.fake.actions[before:] if a[0] in ("collect", "dead-letter")],
                         [("collect", terminal), ("dead-letter", [terminal])])
        self.assertNotIn("boinc_batch_collect_terminal_only", stderr.getvalue())
        # Without --dead-letter-failed the tick still stops and names the page.
        self.state, self.fake.rows, self.fake.jobs = copy.deepcopy(fresh)
        with self.assertRaisesRegex(ValueError, "terminal BOINC failure: .*--dead-letter-failed"):
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW)

    def test_a_collect_that_fails_only_on_terminal_failures_does_not_cost_the_tick(self):
        # On the server the collect step marks a failed-for-good page's journal failed and then
        # fails. With --dead-letter-failed that alone doesn't stop the tick: the page is
        # dead-lettered in the same tick, and the feed claims and exports in its place.
        self.tick()
        job_ids = sorted(self.fake.jobs)
        self.assertGreaterEqual(len(job_ids), 2)
        collect = self.fake.collect

        def terminal_collect(job_id, spool):
            self.fake.terminal = True
            try:
                collect(job_id, spool)
            finally:
                self.fake.terminal = False
            raise RuntimeError("collect failed; inspect the execution privately before retrying")

        self.fake.collect = terminal_collect
        # A job the failed collect never got to is left unpublished: the tick fails as before.
        for job_id in job_ids[:2]:
            self.fake.jobs[job_id]["spool"] = "/project/usnmocr/results/batch1"
        before = len(self.fake.actions)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "collect failed"):
                batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
        self.assertEqual([a[0] for a in self.fake.actions[before:] if a[0] in ("collect", "dead-letter", "export")],
                         ["collect"])
        failed = [row["job"]["id"] for row in self.fake.rows if row["stage"] == "failed"]
        self.assertEqual(len(failed), 1)
        # The next tick dead-letters that page first, as before. The other one's collect then
        # fails the same way, with nothing else left behind: the tick goes on.
        before = len(self.fake.actions)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
        after = self.fake.actions[before:]
        failed_now = sorted(row["job"]["id"] for row in self.fake.rows if row["stage"] == "failed")
        self.assertEqual(len(failed_now), 2)
        second = [job_id for job_id in failed_now if job_id not in failed]
        self.assertEqual([a for a in after if a[0] == "dead-letter"],
                         [("dead-letter", failed), ("dead-letter", second)])
        self.assertEqual([a for a in after if a[0] == "collect"], [("collect", second[0])])
        self.assertTrue([a for a in after if a[0] == "claim"], after)
        self.assertTrue([a for a in after if a[0] == "export"], after)
        self.assertIn("selected", event)
        events = [json.loads(line) for line in stderr.getvalue().splitlines() if line.startswith("{")]
        self.assertEqual([e["jobs"] for e in events if e.get("event") == "boinc_batch_collect_terminal_only"], [1])
        # Without the flag the same failure stops the tick at the collect, as it always did.
        third = next(job_id for job_id in sorted(self.fake.jobs)
                     if job_id not in failed_now and self.fake.jobs[job_id]["stage"] == "submitted")
        self.fake.jobs[third]["spool"] = "/project/usnmocr/results/batch1"
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "collect failed"):
                self.tick()

    def test_a_page_exported_again_under_a_failed_first_attempts_id_is_collected_as_failed(self):
        # #2340: a page given back and requested again has a new journal, at reserved, under the
        # job id of its first attempt. BOINC still has that workunit, the bridge its journal at
        # failed, and the server the spool with BOINC's terminal marker.
        self.tick()
        job_id, page = self.fake.rows[0]["job"]["id"], self.fake.rows[0]["job"]["message"]["page"]
        self.assertEqual(self.fake.rows[0]["stage"], "reserved")
        self.fake.extra_existing = {job_id}
        spool = "/project/usnmocr/results/first-attempt"
        # Without the inventory's word that the spool is a terminal failure's, the tick stops as
        # before: a journal can be at failed with a whole result in its spool (a rejected one).
        for remote in ({"stage": "failed", "spool": None}, {"stage": "failed", "spool": spool}):
            with self.subTest(remote=remote):
                self.fake.jobs[job_id] = remote
                before = len(self.fake.actions)
                with self.assertRaisesRegex(ValueError, f"SQL/journal mismatch for job {job_id}"):
                    self.tick()
                self.assertEqual(self.fake.actions[before:], [])
        self.fake.jobs[job_id] = {"stage": "failed", "spool": spool, "spool_failed": True}
        # Only a first attempt still at reserved: a retry's journal has its own id and rules.
        self.assertTrue(batch.rebuilt_failed_first_attempt(self.fake.rows[0], self.fake.jobs[job_id]))
        self.assertFalse(batch.rebuilt_failed_first_attempt(
            {**self.fake.rows[0], "retry": {"previous_job": "f" * 64}}, self.fake.jobs[job_id]))
        self.assertFalse(batch.rebuilt_failed_first_attempt(
            {**self.fake.rows[0], "stage": "submitted"}, self.fake.jobs[job_id]))
        self.assertFalse(batch.rebuilt_failed_first_attempt(self.fake.rows[0], None))
        # With it, the tick collects the job. As on the server, the collect step marks the journal
        # failed and then fails ("BOINC terminal failure"), which fails a container plan's tick.
        collect = self.fake.collect

        def terminal_collect(job_id, spool):
            self.fake.terminal = True
            try:
                collect(job_id, spool)
            finally:
                self.fake.terminal = False
            raise RuntimeError("collect failed; inspect the execution privately before retrying")

        self.fake.collect = terminal_collect
        before = len(self.fake.actions)
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            with self.assertRaisesRegex(RuntimeError, "collect failed"):
                self.tick()
        self.assertEqual([a for a in self.fake.actions[before:] if a[0] in ("collect", "submit", "dead-letter")],
                         [("collect", job_id)])
        self.assertEqual(self.fake.rows[0]["stage"], "failed")
        events = [json.loads(line) for line in stderr.getvalue().splitlines() if line.startswith("{")]
        rebuilt = [event for event in events if event.get("event") == "boinc_batch_rebuilt_failed_job"]
        self.assertEqual([event["pages"] for event in rebuilt], [[{"page": page, "job": job_id}]])
        # The next tick no longer stops on the mismatch. It names the page as a terminal failure,
        # before any collect, and says so each tick until the page is dead-lettered.
        for _ in range(2):
            ticked = len(self.fake.actions)
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                with self.assertRaisesRegex(ValueError, f"terminal BOINC failure: {page} .*--dead-letter-failed"):
                    self.tick()
            self.assertEqual([a for a in self.fake.actions[ticked:] if a[0] in ("collect", "submit", "dead-letter")], [])
            self.assertNotIn("boinc_batch_rebuilt_failed_job", stderr.getvalue())
        # Dead-lettered like any other terminal failure, once, and never submitted again.
        batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
        batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
        after = self.fake.actions[before:]
        self.assertEqual([a for a in after if a[0] == "dead-letter"], [("dead-letter", [job_id])])
        self.assertNotIn(("submit", job_id), after)
        self.assertEqual(self.fake.jobs[job_id]["stage"], "failed")

    def test_a_spool_failed_mark_must_be_true_and_name_a_spool(self):
        self.tick()
        job_id = self.fake.rows[0]["job"]["id"]
        for remote in ({"stage": "failed", "spool": None, "spool_failed": True},
                       {"stage": "failed", "spool": "/project/usnmocr/results/x", "spool_failed": False},
                       {"stage": "failed", "spool": "/project/usnmocr/results/x", "spool_failed": "yes"}):
            with self.subTest(remote=remote):
                self.fake.jobs[job_id] = remote
                with self.assertRaisesRegex(ValueError, "invalid server job record"):
                    self.tick()

    def test_refill_cap_shortens_the_refill_but_not_collection(self):
        # #1447: a smaller batch_size leaves results held, and a held result stops the refill.
        for batch_size, refill_cap, held, collects in ((1, None, 1, 1), (2, 1, 0, 2)):
            with self.subTest(batch_size=batch_size, refill_cap=refill_cap):
                # Two pages out, a page a tick; then both results come in.
                self.state, self.fake = {}, QueueFake([message(number) for number in range(1, 8)])
                self.config["batch_size"] = 1
                for _ in range(2):
                    batch.tick(self.config, self.state, self.fake, lambda: None, NOW)
                self.config["batch_size"] = batch_size
                for job in self.fake.jobs.values():
                    job["spool"] = "/project/usnmocr/results/batch1"
                self.fake.actions.clear()
                event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW,
                                   refill_cap=refill_cap)
                self.assertEqual(event["collection_backlog"], held)
                self.assertEqual(event["refill_cap"], 1)
                actions = [action[0] for action in self.fake.actions]
                self.assertEqual(actions.count("collect"), collects)
                if held:
                    self.assertEqual(event["backpressure_reason"], "collection_backlog")
                    self.assertNotIn("claim", actions)
                else:
                    # One page claimed, exported and submitted, not batch_size.
                    self.assertEqual(self.fake.actions[collects:],
                                     [("claim", 1), ("export", "test_batch", [message(3)["page"]]),
                                      ("submit", self.fake.rows[-1]["job"]["id"])])
        # Above batch_size too (29 Nov): batch_size is in the plan's allocation digest, so the
        # cap is how a running plan's ticks grow. The cohort's target still bounds the claim.
        self.state, self.fake = {}, QueueFake([message(number) for number in range(1, 8)])
        event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, refill_cap=50)
        self.assertEqual(event["refill_cap"], 50)
        claimed = self.fake.actions[0][1]
        self.assertGreater(claimed, self.config["batch_size"])
        # Its results all come in: the next tick collects them all, more than batch_size, so
        # nothing is left held to stop the refill, and it claims again.
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        self.fake.actions.clear()
        event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, refill_cap=50)
        actions = [action[0] for action in self.fake.actions]
        self.assertGreater(actions.count("collect"), self.config["batch_size"])
        self.assertEqual(event["collection_backlog"], 0)
        self.assertIn("claim", actions)

    def journal_soft_cap_setup(self):
        # Two pages out, each with a journal; then both results come in.
        self.state, self.fake = {}, QueueFake([message(number) for number in range(1, 8)])
        self.config["batch_size"] = 1
        for _ in range(2):
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW)
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        # Both results collected in one tick, so an uncapped tick refills (one page).
        self.config["batch_size"] = 2
        self.fake.actions.clear()

    def test_journal_soft_cap_stops_claims_and_exports_but_still_collects(self):
        # #2131: at the high mark nothing new is claimed or exported, so no journal is added,
        # but results are still collected and published, which the archive needs to drain.
        self.journal_soft_cap_setup()
        event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, refill_cap=1,
                           journal_high=2, journal_low=1)
        actions = [action[0] for action in self.fake.actions]
        self.assertGreaterEqual(actions.count("collect"), 1)
        self.assertNotIn("claim", actions)
        self.assertNotIn("export", actions)
        self.assertEqual(event["backpressure_reason"], "journal_soft_cap")
        self.assertEqual((event["journals"], event["journal_high"], event["journal_low"],
                          event["journal_soft_cap"]), (2, 2, 1, True))
        self.assertTrue(self.state["journal_soft_cap"])
        self.assertIs(type(self.state["journal_count"]), int)
        # Under the default marks (90% and 85% of MAX_JOBS) the same tick refills.
        self.journal_soft_cap_setup()
        event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, refill_cap=1)
        self.assertIn("claim", [action[0] for action in self.fake.actions])
        # The count for held-archive.sh has this tick's export; the event's is from before it.
        self.assertEqual(self.state["journal_count"], len(self.fake.rows))
        self.assertGreater(self.state["journal_count"], event["journals"])
        self.assertFalse(event["journal_soft_cap"])
        self.assertEqual((event["journal_high"], event["journal_low"]),
                         (batch.MAX_JOBS * 9 // 10, batch.MAX_JOBS * 85 // 100))

    def test_journal_soft_cap_holds_back_an_unexported_claim_until_it_clears(self):
        # A claimed page whose export was interrupted is exported by a later tick: not while
        # capped, and as soon as the cap clears.
        self.journal_soft_cap_setup()
        export = self.fake.export
        self.fake.export = mock.Mock(side_effect=RuntimeError("interrupted export"))
        with self.assertRaisesRegex(RuntimeError, "interrupted export"):
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW, refill_cap=1)
        self.fake.export = export
        waiting = [page for page in self.fake.claimed
                   if not any(row["job"]["message"]["page"] == page for row in self.fake.rows)]
        self.assertEqual(len(waiting), 1)
        self.fake.actions.clear()
        event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, refill_cap=1,
                           journal_high=2, journal_low=1)
        self.assertTrue(event["journal_soft_cap"])
        self.assertEqual([action for action in self.fake.actions if action[0] in ("claim", "export")], [])
        self.fake.actions.clear()
        event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, refill_cap=1,
                           journal_high=4, journal_low=3)
        self.assertFalse(event["journal_soft_cap"])
        exported = [page for action in self.fake.actions if action[0] == "export" for page in action[2]]
        self.assertIn(waiting[0], exported)

    def test_journal_soft_cap_counts_again_under_the_admission_lock(self):
        # Plans admitted one after another (#1836): one that waited for the lock while another
        # exported up to the high mark counts again and claims and exports nothing.
        self.journal_soft_cap_setup()
        fake = self.fake

        class SiblingExported:
            waited = 0.0

            def acquire(self):
                for number in (101, 102):
                    row = record(f"sibling-page-{number}", 1000 + number)
                    row["plan"] = "sibling-plan"
                    fake.rows.append(row)
                return True

            def release(self):
                pass

        event = batch.tick(self.config, self.state, fake, lambda: None, NOW, refill_cap=1,
                           journal_high=4, journal_low=3, admission=SiblingExported())
        actions = [action[0] for action in fake.actions]
        self.assertTrue(event["journal_soft_cap"])
        self.assertEqual(event["journals"], 4)
        self.assertNotIn("claim", actions)
        self.assertNotIn("export", actions)
        self.assertGreaterEqual(actions.count("collect"), 1)

    def test_a_tick_adds_no_more_journals_than_the_room_under_the_high_mark(self):
        # #2131: claims and exports are bounded by high mark - journals, so a tick never crosses
        # the mark, let alone MAX_JOBS, whatever its refill cap.
        for high, low, room in ((4, 3, 2), (3, 2, 1)):
            with self.subTest(high=high, room=room):
                self.journal_soft_cap_setup()
                self.config["batch_size"] = 5
                before = len(self.fake.rows)
                event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, refill_cap=5,
                                   journal_high=high, journal_low=low)
                claimed = sum(action[1] for action in self.fake.actions if action[0] == "claim")
                self.assertFalse(event["journal_soft_cap"])
                self.assertLessEqual(claimed, room)
                self.assertEqual(len(self.fake.rows) - before, room)
                self.assertLessEqual(len(self.fake.rows), high)

    def test_at_9950_journals_under_a_10000_mark_a_tick_adds_at_most_50(self):
        # A mark at 10,000 and one below it: the tick adds no more than the room under the mark
        # (30 under 9,980 is the soft cap's own bound; 50 under 10,000 is the most it may add).
        for high, room in ((10_000, 50), (9_980, 30)):
            with self.subTest(high=high):
                self.journal_soft_cap_setup()
                self.config["batch_size"] = 500
                for number in range(len(self.fake.rows), 9950):
                    row = record(f"sibling-page-{number}", 10**9 + number)
                    # Settled history another plan waits to archive: journals, no pending work.
                    row["plan"], row["stage"] = "sibling-plan", "published"
                    self.fake.rows.append(row)
                self.fake.waiting = [message(number) for number in range(10, 400)]
                before = len(self.fake.rows)
                event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, refill_cap=500,
                                   low_watermark=400, high_watermark=500, max_global_pending=1000,
                                   journal_high=high, journal_low=9_000)
                self.assertEqual(event["journals"], 9950)
                self.assertEqual(len(self.fake.rows) - before, room)
                self.assertLessEqual(len(self.fake.rows), high)

    def test_journal_soft_cap_has_hysteresis(self):
        # Between the marks the previous tick's answer holds; below the low mark it resumes.
        for capped_before, high, low, capped in ((True, 3, 2, True), (False, 3, 2, False),
                                                 (True, 4, 3, False)):
            with self.subTest(capped_before=capped_before, high=high, low=low):
                self.journal_soft_cap_setup()
                self.state["journal_soft_cap"] = capped_before
                event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, refill_cap=1,
                                   journal_high=high, journal_low=low)
                actions = [action[0] for action in self.fake.actions]
                self.assertEqual(event["journal_soft_cap"], capped)
                self.assertEqual(self.state["journal_soft_cap"], capped)
                self.assertEqual("claim" in actions, not capped)
                self.assertGreaterEqual(actions.count("collect"), 1)
        for high, low in ((2, 2), (2, 0), (batch.MAX_JOBS + 1, 1), (True, 1)):
            with self.subTest(high=high, low=low), self.assertRaisesRegex(ValueError, "soft cap"):
                batch.tick(self.config, {}, QueueFake([]), lambda: None, NOW,
                           journal_high=high, journal_low=low)

    def test_claims_only_what_it_can_start_then_pushes_exports_and_submits(self):
        first = self.tick()
        self.assertEqual(self.fake.actions[0], ("claim", 2))
        self.assertEqual(first["selected"], 2)
        self.assertEqual(len(self.fake.jobs), 2)
        # The claim is on disk before its scan is pushed or anything else is done for it.
        claimed = next(state for state in self.saved if state.get("claims"))["claims"]
        self.assertEqual(len(claimed), 2)
        self.assertTrue(all(c["scan"] is None for c in claimed.values()))
        # The scan path is the one the push reported, under the configured scans root.
        self.assertEqual(self.fake.assertions,
                         [f"/tank/ocr/scans/keep/test_batch/sn12345678/1900-01-01/1/{n}.jp2" for n in (1, 2)])
        self.tick()
        self.assertEqual(len(self.fake.jobs), 4)
        # At the cap (max_pending 4): no more claims, so no more messages are hidden.
        claims = [a for a in self.fake.actions if a[0] == "claim"]
        self.assertTrue(self.tick()["backpressure"])
        self.assertEqual([a for a in self.fake.actions if a[0] == "claim"], claims)
        self.assertEqual(len(self.fake.waiting), 3)

    def foreign(self, number, stage="reserved", plan="queue-feed-10"):
        row = record(message(number)["page"], 100 + number, stage)
        row["plan"] = plan
        return row

    def test_a_gold_tick_still_reports_a_conflict_found_before_its_refill(self):
        # A gold tick skips claim and fill (#1697), so only the check at its start sees the
        # conflict: it is still reported.
        with contextlib.redirect_stderr(io.StringIO()):
            self.tick()  # claims page 1 (and others) into this plan
        self.fake.rows.append(self.foreign(1))
        self.config["gold_onboarding"] = [dict(GOLD)]
        run = {"scope": "v1-tess550/eng/eng", "at": NOW, "held": False, "max_hosts": 10,
               "steps": {"gold-onboard": "ok", "gold-promote": "ok"}}
        self.fake.actions.clear()
        with patch.object(batch, "gold_onboarding", return_value=([run], 0)), \
                contextlib.redirect_stderr(io.StringIO()):
            event = self.tick()
        self.assertEqual(event["backpressure_reason"], "gold_tick")
        self.assertFalse([a for a in self.fake.actions if a[0] in ("claim", "export", "submit")])
        self.assertEqual(event["ownership_conflicts"], 1)
        self.assertIn("ownership_conflict", [alert["code"] for alert in event["alerts"]])

    def test_a_page_another_plan_has_a_journal_for_is_passed_over(self):
        # #1685: a draining plan's stranded journal for page 1; its message came back and this
        # plan claimed it. The tick exports and submits page 2 only, and says why.
        stranded = self.foreign(1)
        self.fake.rows = [copy.deepcopy(stranded)]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            event = self.tick()
        page = message(1)["page"]
        self.assertEqual([a for a in self.fake.actions if a[0] == "export"],
                         [("export", "test_batch", [message(2)["page"]])])
        submitted = [a[1] for a in self.fake.actions if a[0] == "submit"]
        self.assertEqual(submitted, [row["job"]["id"] for row in self.fake.rows
                                     if row["job"]["message"]["page"] == message(2)["page"]])
        self.assertEqual(self.fake.rows[0], stranded)
        self.assertIn(page, self.state["claims"])
        self.assertEqual(event["ownership_conflicts"], 1)
        self.assertIn({"code": "ownership_conflict", "pages": 1,
                       "first": [{"page": page, "other_plans": ["queue-feed-10"]}]}, event["alerts"])
        logged = [json.loads(line) for line in err.getvalue().splitlines()
                  if '"boinc_batch_ownership_conflict"' in line]
        self.assertEqual([entry["pages"] for entry in logged],
                         [[{"page": page, "other_plans": ["queue-feed-10"], "own_stage": None}]])
        # Still passed over next tick; once reconciled, exported like any page.
        self.fake.actions.clear()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.tick()["ownership_conflicts"], 1)
        self.assertFalse([a for a in self.fake.actions if a[0] == "export" and page in a[2]])
        self.fake.rows.remove(stranded)
        self.fake.hosts, self.config["max_pending"] = 4, 8
        event = self.tick()
        self.assertEqual(event["ownership_conflicts"], 0)
        self.assertTrue([a for a in self.fake.actions if a[0] == "export" and page in a[2]])

    def test_a_penn_state_journal_of_the_same_page_key_owns_nothing(self):
        # #1592: it reads another scan, and its held result doesn't settle LoC's page.
        for stage, held in (("reserved", None), ("submitted", "Penn State page is not ingested yet")):
            row = self.foreign(1)
            row["stage"] = stage
            row["job"]["message"]["batch"] = "psu_pst_test"
            if held:
                row["held"] = held
            self.assertEqual(batch.reread_past_jobs(self.config, [row]), {(row["plan"], row["job"]["id"])})
            # A plan of a Penn State batch does conflict with it.
            self.assertEqual(batch.reread_past_jobs({**self.config, "batch": "psu_pst_test"}, [row]), set())
        self.fake.rows = [copy.deepcopy(row)]
        event = self.tick()
        self.assertEqual(event["ownership_conflicts"], 0)
        self.assertTrue([a for a in self.fake.actions
                         if a[0] == "export" and message(1)["page"] in a[2]])

    def cut_tick(self, **kwargs):
        """A tick of a column-cut plan (#2122) whose loaded worker reads engine.column_cut."""
        self.config.update(column_cut=True, claim_languages=["eng"], column_cut_app_version=110)
        self.fake.cut = True
        inventory = self.fake.inventory

        def versioned():
            snapshot = inventory()
            snapshot["ocr_app_versions"] = {"min_version": 0, "versions": [
                {"platform": "x86_64-pc-linux-gnu", "plan_class": "docker", "version_num": 110}]}
            return snapshot
        with patch.object(self.fake, "inventory", side_effect=versioned):
            return batch.tick(self.config, self.state, self.fake,
                              lambda: self.saved.append(copy.deepcopy(self.state)), NOW, **kwargs)

    def test_a_listed_page_another_plan_read_whole_is_read_again_with_the_cut(self):
        # #2122: page 1 is on the plan's re-read list and another plan published it read whole:
        # this plan exports it. Page 2, not listed, is that plan's as before. Page 3, listed
        # but another plan's cut journal, stays that plan's, so two cut plans never read it twice.
        pages = [message(n)["page"] for n in (1, 2, 3)]
        self.config.update(reread_list_sha256="c" * 64, reread_pages=frozenset({pages[0], pages[2]}))
        whole = [self.foreign(1, "published"), self.foreign(2, "published")]
        cut = self.foreign(3, "published", plan="queue-feed-cut")
        cut["job"]["engine"]["column_cut"] = True
        self.fake.rows = [copy.deepcopy(row) for row in whole + [cut]]
        self.fake.hosts, self.config["max_pending"], self.config["batch_size"] = 4, 8, 4
        handed = []
        export = self.fake.export

        def spy(group, job_ids=()):
            handed.append(dict(job_ids))
            return export(group, job_ids)
        self.fake.export = spy
        with contextlib.redirect_stderr(io.StringIO()):
            event = self.cut_tick()
        exported = [p for a in self.fake.actions if a[0] == "export" for p in a[2]]
        self.assertIn(pages[0], exported)
        # The step isn't handed the other plan's whole reading it reads past.
        self.assertTrue(handed)
        self.assertNotIn(whole[0]["job"]["id"], {job for step in handed for job in step})
        self.assertNotIn(pages[1], exported)
        self.assertNotIn(pages[2], exported)
        self.assertEqual((event["ownership_conflicts"], event["settled_elsewhere"]), (0, 2))
        own = [row for row in self.fake.rows if row["plan"] == "batch-test"
               and row["job"]["message"]["page"] == pages[0]]
        self.assertEqual(len(own), 1)
        self.assertTrue(own[0]["job"]["engine"]["column_cut"])
        # The other plan's journal is untouched, and the next tick doesn't export it again.
        self.assertIn(whole[0], self.fake.rows)
        self.fake.actions.clear()
        with contextlib.redirect_stderr(io.StringIO()):
            self.cut_tick()
        self.assertFalse([a for a in self.fake.actions if a[0] == "export" and pages[0] in a[2]])
        self.assertEqual(len([row for row in self.fake.rows if row["plan"] == "batch-test"
                              and row["job"]["message"]["page"] == pages[0]]), 1)

    def test_owned_records_reads_past_every_whole_reading_of_a_listed_page(self):
        # #2122: published, held or archived, another plan's journal of a listed page without
        # the cut is neither a conflict nor settled elsewhere; one with the cut is, and so is a
        # whole-page journal still in flight: the old plan is drained before the re-read.
        page = message(1)["page"]
        cfg = {**queue_config(), "pages": [{"page": page, "batch": "test_batch"}],
               "reread_pages": frozenset({page})}
        held = self.foreign(1, "reserved", plan="queue-feed-11")
        held["held"] = "scope deu/frak2021 is held from publication (#835)"
        archived = self.foreign(1, "reserved", plan="native-feed-9")
        archived["archived_run"] = True
        whole = [self.foreign(1, "published"), held, archived]
        own = record(page, 50)
        own["job"]["engine"]["column_cut"] = True
        for others in ([], whole[:1], whole):
            with self.subTest(others=len(others)):
                conflicts = {}
                owned = batch.owned_records(cfg, others + [own], conflicts=conflicts)
                self.assertEqual((owned, conflicts), ({page: own}, {}))
                self.assertEqual(batch.owned_records(cfg, others, conflicts={}), {})
                if others:
                    # Without the list, the same journals refuse a fixed list's page.
                    with self.assertRaisesRegex(ValueError, "already allocated to another plan"):
                        batch.owned_records({**cfg, "reread_pages": frozenset()}, others + [own])
        cut = self.foreign(1, "published", plan="queue-feed-cut")
        cut["job"]["engine"]["column_cut"] = True
        conflicts = {}
        self.assertEqual(batch.owned_records(cfg, whole + [cut], conflicts=conflicts), {})
        self.assertEqual(conflicts[page]["plans"], ["queue-feed-cut"])
        self.assertTrue(conflicts[page]["settled_elsewhere"])
        for stage in ("reserved", "submitted", "failed"):
            with self.subTest(stage=stage):
                live = self.foreign(1, stage, plan="queue-feed-12")
                self.assertFalse(batch.rereads_past(cfg, live))
                conflicts = {}
                self.assertEqual(batch.owned_records(cfg, whole + [live, own], conflicts=conflicts), {})
                self.assertEqual(conflicts[page]["plans"], ["queue-feed-12"])
                self.assertFalse(conflicts[page]["settled_elsewhere"])

    def test_a_failed_whole_reading_is_judged_by_its_reviewed_retry(self):
        # #2122: another plan's failed whole-page journal whose reviewed retry (#1328) is
        # published is read past with it, in ownership and in the tick's export filter. While
        # the retry is in flight the lineage is live and stays a conflict.
        page = message(1)["page"]
        cfg = {**queue_config(), "pages": [{"page": page, "batch": "test_batch"}],
               "reread_pages": frozenset({page})}
        parent = self.foreign(1, "failed")
        parent["job"]["attempt"] = 0

        def retry(stage):
            child = self.foreign(1, stage)
            child["job"]["id"] = f"{300:064x}"
            child["job"].update({"v": 2, "retry_of": parent["job"]["id"], "attempt": 1})
            child["retry"] = {"previous_job": parent["job"]["id"], "previous_attempt": 0,
                              "app_version_num": 1}
            return child

        own = record(page, 50)
        own["job"]["engine"]["column_cut"] = True
        done = [parent, retry("published")]
        self.assertEqual(batch.reread_past_jobs(cfg, done),
                         {(record["plan"], record["job"]["id"]) for record in done})
        conflicts = {}
        self.assertEqual(batch.owned_records(cfg, done + [own], conflicts=conflicts), {page: own})
        self.assertEqual(conflicts, {})
        for others in ([parent], [parent, retry("submitted")]):
            with self.subTest(others=len(others)):
                self.assertEqual(batch.reread_past_jobs(cfg, others), set())
                conflicts = {}
                self.assertEqual(batch.owned_records(cfg, others + [own], conflicts=conflicts), {})
                self.assertEqual(conflicts[page]["plans"], ["queue-feed-10"])
        # A retry that doesn't name the parent as its job's retry_of isn't followed.
        stray = retry("published")
        stray["job"]["retry_of"] = f"{999:064x}"
        self.assertEqual(batch.reread_past_jobs(cfg, [parent, stray]),
                         {(stray["plan"], stray["job"]["id"])})
        # The tick exports the listed page with the cut once the retry is published, and
        # hands the step neither journal of the lineage it reads past.
        self.config.update(reread_list_sha256="c" * 64, reread_pages=frozenset({page}))
        self.fake.rows = [copy.deepcopy(row) for row in done]
        handed = []
        export = self.fake.export

        def spy(group, job_ids=()):
            handed.append(dict(job_ids))
            return export(group, job_ids)
        self.fake.export = spy
        with contextlib.redirect_stderr(io.StringIO()):
            self.cut_tick()
        exported = [p for a in self.fake.actions if a[0] == "export" for p in a[2]]
        self.assertIn(page, exported)
        self.assertFalse({job for step in handed for job in step}
                         & {row["job"]["id"] for row in done})

    def test_a_failed_whole_reading_is_judged_by_its_deadline_retry(self):
        # #2122: another plan's dead-lettered whole-page journal whose deadline retry (#1417) is
        # published is read past with it, by that plan's deadline_retries binding, in
        # ownership, the tick's export filter and archive_history's collisions. A retry taken
        # but not journaled yet, or still in flight, stays a conflict; so does one whose plan's
        # state wasn't read.
        page = message(1)["page"]
        cfg = {**queue_config(), "pages": [{"page": page, "batch": "test_batch"}],
               "reread_pages": frozenset({page})}
        parent = self.foreign(1, "failed")
        parent["job"]["message"]["queued_at"] = "2026-12-01T00:00:00Z"
        parent["job"]["engine"]["timeout_secs"] = 600
        binding = {"queue-feed-10": {parent["job"]["id"]: {
            "page": page, "message": "d" * 64, "queued_at": "2026-12-02T00:00:00Z", "timeout_secs": 1200}}}

        def retry(stage):
            child = self.foreign(1, stage)
            child["job"]["id"] = f"{300:064x}"
            child["job"]["message"]["queued_at"] = "2026-12-02T00:00:00Z"
            child["job"]["engine"]["timeout_secs"] = 1200
            return child

        own = record(page, 50)
        own["job"]["engine"]["column_cut"] = True
        done = [parent, retry("published")]
        self.assertEqual(batch.reread_past_jobs(cfg, done, binding),
                         {(row["plan"], row["job"]["id"]) for row in done})
        conflicts = {}
        self.assertEqual(batch.owned_records(cfg, done + [own], conflicts=conflicts,
                                             sibling_deadline_retries=binding), {page: own})
        self.assertEqual(conflicts, {})
        archived = dict(parent, archived_run="run-1")
        for name, others, bindings in (("not read", done, None),
                                       ("not journaled", [archived], binding),
                                       ("in flight", [archived, retry("submitted")], binding),
                                       ("two", [archived, retry("published"),
                                                dict(retry("published"), job={**retry("published")["job"],
                                                                              "id": f"{301:064x}"})], binding)):
            with self.subTest(name):
                self.assertFalse(batch.reread_past_jobs(cfg, others, bindings) & {
                    ("queue-feed-10", parent["job"]["id"])})
                conflicts = {}
                self.assertEqual(batch.owned_records(cfg, others + [own], conflicts=conflicts,
                                                     sibling_deadline_retries=bindings), {})
                self.assertEqual(conflicts[page]["plans"], ["queue-feed-10"])
        # The tick reads the binding off the other plan's state and exports the page.
        self.config.update(reread_list_sha256="c" * 64, reread_pages=frozenset({page}))
        self.fake.rows = [copy.deepcopy(row) for row in done]
        with contextlib.redirect_stderr(io.StringIO()):
            self.cut_tick(sibling_deadline_retries=binding)
        exported = [p for a in self.fake.actions if a[0] == "export" for p in a[2]]
        self.assertIn(page, exported)
        # Without the binding, the same journals keep the page off the export.
        self.setUp()
        self.config.update(reread_list_sha256="c" * 64, reread_pages=frozenset({page}))
        self.fake.rows = [copy.deepcopy(row) for row in done]
        with contextlib.redirect_stderr(io.StringIO()):
            self.cut_tick()
        self.assertNotIn(page, [p for a in self.fake.actions if a[0] == "export" for p in a[2]])

    def test_sibling_deadline_retries_reads_each_named_plans_bindings(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            entry = {"f" * 64: {"page": "sn1/1890-05-03/ed-1/seq-1", "message": "d" * 64,
                                "queued_at": "2026-12-02T00:00:00Z", "timeout_secs": 1200}}
            for name, state in (("own", {"plan": "mine"}), ("old", {"plan": "queue-feed-10",
                                                                   "deadline_retries": entry}),
                                ("anon", {"deadline_retries": entry}), ("none", {"plan": "queue-feed-11"})):
                (root / name).mkdir()
                (root / name / "state.json").write_text(json.dumps(state))
            self.assertEqual(batch.sibling_deadline_retries(root / "own", [root / "old", root / "anon", root / "none"]),
                             {"queue-feed-10": entry, "queue-feed-11": {}})
            with self.assertRaisesRegex(ValueError, "own state directory"):
                batch.sibling_deadline_retries(root / "own", [root / "own"])
            with self.assertRaisesRegex(ValueError, "give each plan's state once"):
                batch.sibling_deadline_retries(root / "own", [root / "old", root / "old"])

    def test_without_a_re_read_list_a_cut_plan_passes_over_a_page_read_whole(self):
        # #2122: no list, no change: another plan's published whole reading settles the page.
        self.fake.rows = [self.foreign(1, "published")]
        with contextlib.redirect_stderr(io.StringIO()):
            event = self.cut_tick()
        self.assertEqual(event["settled_elsewhere"], 1)
        self.assertFalse([a for a in self.fake.actions if a[0] == "export" and message(1)["page"] in a[2]])

    def test_a_page_another_plan_holds_or_published_is_passed_over_without_an_alert(self):
        # 10 Nov: queue-feed-11 kept page 1's result under a held scope; its queue message came
        # back after its lease and the live plan claimed it. That page's work is done there.
        page = message(1)["page"]
        for stage, held in (("reserved", True), ("published", False)):
            with self.subTest(stage=stage):
                self.setUp()
                other = self.foreign(1, stage, plan="queue-feed-11")
                if held:
                    other["held"] = "scope deu/frak2021 is held from publication (#835)"
                self.fake.rows = [other]
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    event = self.tick()
                self.assertEqual((event["ownership_conflicts"], event["settled_elsewhere"]), (0, 1))
                self.assertNotIn("ownership_conflict", [alert["code"] for alert in event["alerts"]])
                self.assertNotIn("boinc_batch_ownership_conflict", err.getvalue())
                self.assertFalse([a for a in self.fake.actions if a[0] == "export" and page in a[2]])
                self.assertIn(page, self.state["claims"])

    def test_another_plans_archived_run_is_settled_elsewhere_and_this_plans_claim_settled(self):
        # 13 Dec: native-feed-9's journal of page 1 is a reserved re-export of a run the history
        # archive holds published. Its message lapsed to this plan: settled elsewhere, not a
        # disputed conflict, once the tick reads the archive; and this plan's claim is settled.
        page = message(1)["page"]
        other = self.foreign(1, "reserved", plan="native-feed-9")
        other_id = other["job"]["id"]
        self.assertEqual(batch.owned_records(
            {**self.config, "pages": [{"page": page, "batch": "test_batch"}]},
            [{**other, "archived_run": "0581"}], conflicts=(found := {})), {})
        self.assertEqual((found[page]["settled_elsewhere"], found[page]["settled_by"]), (True, other_id))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        archive = Path(tmp.name)
        run = archive / "batches" / "0581"
        journal = run / "handoff" / "dispatch" / "jobs" / other_id / "record.json"
        journal.parent.mkdir(parents=True)
        (run / "receipts").mkdir()
        journal.write_text(json.dumps({**other, "stage": "published"}))
        (run / "manifest.json").write_text(json.dumps({"plan": "native-feed-9", "pages": 1}))
        digest = hashlib.sha256((run / "manifest.json").read_bytes()).hexdigest()
        for name in ("dispatch.json", "bridge.json"):
            (run / "receipts" / name).write_text(json.dumps({"complete": True, "manifest_sha256": digest}))
        for archive_dir in (None, archive):
            with self.subTest(archive_dir=archive_dir):
                self.setUp()
                self.fake = RetireFake([leased(1, NOW - 60, NOW + 3600)] +
                                       [message(number) for number in range(2, 8)])
                self.config["retire_settled"] = "confirm"
                self.fake.rows = [copy.deepcopy(other)]
                self.fake.extra_existing = {other_id}
                with contextlib.redirect_stderr(io.StringIO()):
                    event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW,
                                       archive_dir=archive_dir)
                if archive_dir is None:
                    # Without the archive's word it can't be told from an unsubmitted one.
                    self.assertEqual((event["ownership_conflicts"], event["settled_elsewhere"]), (1, 0))
                    self.assertEqual(self.fake.settled, [])
                    self.assertIn(page, self.state["claims"])
                    continue
                self.assertEqual((event["ownership_conflicts"], event["settled_elsewhere"]), (0, 1))
                # The page is claimed during the tick; the next tick settles that claim.
                with contextlib.redirect_stderr(io.StringIO()):
                    batch.tick(self.config, self.state, self.fake, lambda: None, NOW + 60,
                               archive_dir=archive_dir)
                self.assertEqual([entry[3] for entry in self.fake.settled[0]], [other_id])
                self.assertNotIn(page, self.state["claims"])
                self.assertFalse([a for a in self.fake.actions if a[0] == "export" and page in a[2]])

    def test_a_conflict_over_failed_or_unsettled_work_still_alerts(self):
        page = message(1)["page"]
        for stage in ("failed", "submitted"):
            with self.subTest(stage=stage):
                self.setUp()
                self.fake.rows = [self.foreign(1, stage, plan="queue-feed-11")]
                with contextlib.redirect_stderr(io.StringIO()):
                    event = self.tick()
                self.assertEqual((event["ownership_conflicts"], event["settled_elsewhere"]), (1, 0))
                self.assertIn("ownership_conflict", [alert["code"] for alert in event["alerts"]])
                self.assertFalse([a for a in self.fake.actions if a[0] == "export" and page in a[2]])

    def test_a_passed_over_page_keeps_its_own_job_unsubmitted_and_uncollected(self):
        # #1685, 10 Nov: this plan exported page 1, then another plan's journal for it showed up.
        self.fake.hosts = 0  # claim and export only
        self.tick()
        self.fake.hosts = 2
        with contextlib.redirect_stderr(io.StringIO()):
            self.tick()
        self.assertEqual(len(self.fake.jobs), 2)
        own = next(row for row in self.fake.rows if row["job"]["message"]["page"] == message(1)["page"])
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        self.fake.rows.append(self.foreign(1, "failed"))
        self.fake.actions.clear()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            event = self.tick()
        self.assertFalse([a for a in self.fake.actions if a[0] == "collect" and a[1] == own["job"]["id"]])
        self.assertTrue([a for a in self.fake.actions if a[0] == "collect"])
        self.assertEqual(event["ownership_conflicts"], 1)
        # Its held result doesn't hold up the refill either.
        self.assertEqual(event["collection_backlog"], 0)
        self.assertEqual(self.fake.jobs[own["job"]["id"]]["spool"], "/project/usnmocr/results/batch1")
        logged = [json.loads(line) for line in err.getvalue().splitlines()
                  if '"boinc_batch_ownership_conflict"' in line]
        self.assertEqual(logged[0]["pages"], [{"page": message(1)["page"], "other_plans": ["queue-feed-10"],
                                               "own_stage": "reserved"}])

    # #2146 part 2: another plan's lapsed reservation of a page this plan holds the message of.
    SHAS = {message(number)["page"]: f"{number:064x}" for number in range(1, 8)}

    def tick_live(self, sibling_live, **kwargs):
        # The fake's claims record f"{n:064x}" as page n's message sha: hash journals the same way.
        with patch.object(batch, "queue_message_sha256", lambda found: self.SHAS[found["page"]]):
            return batch.tick(self.config, self.state, self.fake,
                              lambda: self.saved.append(copy.deepcopy(self.state)), NOW,
                              sibling_live=sibling_live, **kwargs)

    def stale(self, number, stage="reserved"):
        # native-feed-8's journal, with its own engine image: another job id than this plan's.
        row = self.foreign(number, stage, plan="native-feed-8")
        row["job"]["engine"]["image"] = "sha256:" + "c" * 64
        return row

    def test_a_lapsed_reservation_that_never_reached_boinc_is_superseded(self):
        stale = self.stale(1)
        self.fake.rows = [copy.deepcopy(stale)]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            event = self.tick_live({"native-feed-8": {}})  # its claim of it is gone or lease_lost
        page = message(1)["page"]
        self.assertTrue([a for a in self.fake.actions if a[0] == "export" and page in a[2]])
        self.assertEqual((event["ownership_conflicts"], event["superseded_reservations"]), (0, 1))
        self.assertNotIn("ownership_conflict", [alert["code"] for alert in event["alerts"]])
        self.assertIn(stale, self.fake.rows)  # its journal is left as it is
        logged = [json.loads(line) for line in err.getvalue().splitlines()
                  if '"boinc_batch_superseded_reservation"' in line]
        self.assertEqual(logged[0]["pages"], [{"page": page, "superseded": [
            {"plan": "native-feed-8", "job": stale["job"]["id"]}]}])
        # Next tick its own journal is the page's, and the stale one is still superseded.
        with contextlib.redirect_stderr(io.StringIO()):
            event = self.tick_live({"native-feed-8": {}})
        self.assertEqual(event["ownership_conflicts"], 0)

    def test_an_archived_run_is_settled_elsewhere_never_superseded(self):
        stale = self.stale(1)
        stale["archived_run"] = True
        page = message(1)["page"]
        conflicts, superseded = {}, {}
        config = copy.deepcopy(self.config)
        config["pages"] = [{"page": page, "batch": stale["job"]["message"].get("batch") or "b"}]
        batch.owned_records(config, [stale], conflicts=conflicts,
                            abandoned=lambda record: True, superseded=superseded)
        self.assertEqual(superseded, {})
        self.assertTrue(conflicts[page]["settled_elsewhere"])
        self.assertEqual(conflicts[page]["settled_by"], stale["job"]["id"])

    def test_a_reservation_whose_owner_still_holds_or_wasnt_checked_is_left_alone(self):
        page = message(1)["page"]
        # Still live in its owner's state; only an unrelated plan's state read (the owner's
        # wasn't, so there is no evidence it let go); or no --check-state-dir at all.
        for live in ({"native-feed-8": {page: {self.SHAS[page]}}}, {"queue-feed-11": {}}, None):
            with self.subTest(live=live):
                self.setUp()
                self.fake.rows = [self.stale(1)]
                with contextlib.redirect_stderr(io.StringIO()):
                    event = self.tick_live(live)
                self.assertEqual((event["ownership_conflicts"], event["superseded_reservations"]), (1, 0))
                self.assertFalse([a for a in self.fake.actions if a[0] == "export" and page in a[2]])

    def test_a_reservation_that_reached_boinc_or_another_message_is_never_superseded(self):
        # The 25 Nov native-feed-8 shape: a reserved root with a bridge journal. Its workunit may
        # still report, so it stays a conflict; so does a journal of a different queue message.
        page = message(1)["page"]
        for case in ("bridge", "message"):
            with self.subTest(case=case):
                self.setUp()
                stale = self.stale(1)
                if case == "bridge":
                    self.fake.jobs[stale["job"]["id"]] = {"stage": "submitted", "spool": None}
                else:
                    stale["job"]["message"]["page"] = page
                    self.SHAS = {**self.SHAS}
                    other = dict(stale["job"]["message"], queued_at="2026-11-01T00:00:00Z")
                    stale["job"]["message"] = other
                with patch.object(batch, "queue_message_sha256",
                                  lambda found: "f" * 64 if found.get("queued_at") else self.SHAS[found["page"]]):
                    self.fake.rows = [stale]
                    with contextlib.redirect_stderr(io.StringIO()):
                        event = batch.tick(self.config, self.state, self.fake,
                                           lambda: self.saved.append(copy.deepcopy(self.state)), NOW,
                                           sibling_live={"native-feed-8": {}})
                self.assertEqual((event["ownership_conflicts"], event["superseded_reservations"]), (1, 0))
                self.assertIn("ownership_conflict", [alert["code"] for alert in event["alerts"]])
                self.assertFalse([a for a in self.fake.actions if a[0] == "export" and page in a[2]])

    def test_a_published_journal_elsewhere_is_never_discarded(self):
        page = message(1)["page"]
        done = self.stale(1, "published")
        self.fake.rows = [copy.deepcopy(done)]
        with contextlib.redirect_stderr(io.StringIO()):
            event = self.tick_live({"native-feed-8": {}})
        self.assertEqual((event["ownership_conflicts"], event["settled_elsewhere"],
                          event["superseded_reservations"]), (0, 1, 0))
        self.assertFalse([a for a in self.fake.actions if a[0] == "export" and page in a[2]])
        self.assertIn(done, self.fake.rows)

    def test_a_plan_whose_lease_was_lost_stands_down_before_submitting(self):
        # The loser's side: its renewal marked the claim lease_lost while its reservation still
        # waited to be submitted. It never submits it, and doesn't alert.
        with contextlib.redirect_stderr(io.StringIO()):
            self.tick()
        page = message(1)["page"]
        own = next(row for row in self.fake.rows if row["job"]["message"]["page"] == page)
        own["stage"] = "reserved"  # as if exported and not submitted yet
        self.fake.jobs.pop(own["job"]["id"], None)
        self.state["claims"][page]["lease_lost"] = {"at": int(NOW), "why": "lease_lost"}
        self.fake.hosts, self.config["max_pending"] = 4, 8
        self.fake.actions.clear()
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            event = self.tick()
        self.assertFalse([a for a in self.fake.actions if a[0] == "submit" and a[1] == own["job"]["id"]])
        self.assertTrue([a for a in self.fake.actions if a[0] == "submit"])
        self.assertEqual((event["ownership_conflicts"], event["stood_down"]), (0, 1))
        self.assertIn('"boinc_batch_stood_down"', err.getvalue())

    def test_a_reservation_with_this_plans_job_id_stays_a_conflict(self):
        # Same image, same message: this plan's export would build the same job id, which the
        # hand-off refuses as another plan's. Left conflicted for reconcile.
        page = message(1)["page"]
        self.fake.rows = [self.foreign(1, plan="native-feed-8")]  # this plan's image
        with contextlib.redirect_stderr(io.StringIO()):
            event = self.tick_live({"native-feed-8": {}})
        self.assertEqual((event["ownership_conflicts"], event["superseded_reservations"]), (1, 0))
        self.assertFalse([a for a in self.fake.actions if a[0] == "export" and page in a[2]])

    def test_a_stood_down_page_is_never_exported_again(self):
        # Its claim's lease was lost before it had any journal left of its own: nothing to
        # submit, and the page is not exported again either.
        with contextlib.redirect_stderr(io.StringIO()):
            self.tick()
        page = message(1)["page"]
        own = next(row for row in self.fake.rows if row["job"]["message"]["page"] == page)
        own["stage"] = "prepared"
        self.fake.jobs.pop(own["job"]["id"], None)
        self.state["claims"][page]["lease_lost"] = {"at": int(NOW), "why": "lease_lost"}
        own["stage"] = "reserved"
        self.fake.hosts, self.config["max_pending"] = 4, 8
        self.fake.actions.clear()
        with contextlib.redirect_stderr(io.StringIO()):
            self.tick()
            self.tick()
        self.assertFalse([a for a in self.fake.actions if a[0] == "export" and page in a[2]])
        self.assertFalse([a for a in self.fake.actions if a[0] == "submit" and a[1] == own["job"]["id"]])

    def test_the_loser_stands_down_once_the_winners_journal_shows_up(self):
        # After the winner exported the page, the loser's reservation is kept in its conflicts,
        # not owned: it still stands down there, without an alert.
        with contextlib.redirect_stderr(io.StringIO()):
            self.tick()
        page = message(1)["page"]
        own = next(row for row in self.fake.rows if row["job"]["message"]["page"] == page)
        own["stage"] = "reserved"
        self.fake.jobs.pop(own["job"]["id"], None)
        self.state["claims"][page]["lease_lost"] = {"at": int(NOW), "why": "lease_lost"}
        self.fake.rows.append(self.foreign(1, plan="native-feed-9"))  # the winner's export
        self.fake.hosts, self.config["max_pending"] = 4, 8
        self.fake.actions.clear()
        with contextlib.redirect_stderr(io.StringIO()):
            event = self.tick()
        self.assertEqual((event["ownership_conflicts"], event["stood_down"]), (0, 1))
        self.assertNotIn("ownership_conflict", [alert["code"] for alert in event["alerts"]])
        self.assertFalse([a for a in self.fake.actions if a[0] == "submit" and a[1] == own["job"]["id"]])

    def test_a_lease_lost_at_this_ticks_renewal_stands_down_before_submitting(self):
        self.fake = RenewFake([message(number) for number in range(1, 8)])
        self.fake.assertions = []
        with contextlib.redirect_stderr(io.StringIO()):
            self.tick()
        page = message(1)["page"]
        own = next(row for row in self.fake.rows if row["job"]["message"]["page"] == page)
        own["stage"] = "reserved"
        self.fake.jobs.pop(own["job"]["id"], None)
        claim = self.state["claims"][page]
        claim.update(lease_from=int(NOW) - 80 * 3600, lease_until=int(NOW) + 16 * 3600)  # past half
        self.fake.lost = {message(1)["doc_id"]: "lease_lost"}
        # No refill room and nothing to collect: no later ownership pass before the submit.
        self.config["max_pending"] = 2
        self.fake.actions.clear()
        with contextlib.redirect_stderr(io.StringIO()):
            event = self.tick()
        self.assertIn("lease_lost", self.state["claims"][page])
        self.assertFalse([a for a in self.fake.actions if a[0] == "submit" and a[1] == own["job"]["id"]])
        self.assertEqual(event["stood_down"], 1)

    def test_stale_reservations_still_hold_room_under_the_global_cap(self):
        # Three of native-feed-8's reservations whose claims it let go of (as superseded or
        # stood-down ones are), on pages this plan doesn't claim: they still count against a
        # global cap of 3 until reconcile gives them back, so nothing is submitted.
        self.fake.rows = [self.stale(number) for number in (5, 6, 7)]
        for row in self.fake.rows:
            row["job"]["message"]["page"] = f"sn99999999/1900-01-01/ed-1/seq-{row['job']['id'][-1]}"
        self.SHAS = {**self.SHAS, **{row["job"]["message"]["page"]: "d" * 64 for row in self.fake.rows}}
        with contextlib.redirect_stderr(io.StringIO()):
            self.tick_live({"native-feed-8": {}}, max_global_pending=3)
        self.assertFalse([a for a in self.fake.actions if a[0] == "submit"])
        # A superseded one too: page 1 taken over, and its stale journal is one more in the
        # global count than the same tick without it.
        counts = []
        for rows in ([self.stale(1)], []):
            self.setUp()
            self.fake.rows = rows
            with contextlib.redirect_stderr(io.StringIO()):
                event = self.tick_live({"native-feed-8": {}})
            counts.append((event["superseded_reservations"], event["global_pending"]))
        self.assertEqual(counts[0], (1, counts[1][1] + 1))

    def test_an_established_takeover_is_collected_after_its_claim_is_lost(self):
        # The winner took the page over and submitted its job; its claim is later marked
        # lease_lost. The supersession stands: its job is still its own, and collected.
        self.fake.rows = [self.stale(1)]
        with contextlib.redirect_stderr(io.StringIO()):
            self.tick_live({"native-feed-8": {}})
        page = message(1)["page"]
        own = next(row for row in self.fake.rows
                   if row["job"]["message"]["page"] == page and row["plan"] == self.config["plan"])
        self.assertIn(own["job"]["id"], self.fake.jobs)
        self.state["claims"][page]["lease_lost"] = {"at": int(NOW), "why": "lease_lost"}
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        self.fake.actions.clear()
        with contextlib.redirect_stderr(io.StringIO()):
            event = self.tick_live({"native-feed-8": {}})
        self.assertTrue([a for a in self.fake.actions if a[0] == "collect" and a[1] == own["job"]["id"]])
        self.assertEqual(event["ownership_conflicts"], 0)

    def test_two_check_state_dirs_naming_one_plan_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name, claims in (("old", {}), ("live", {"p": {"message": "e" * 64}}), ("own", {})):
                (root / name).mkdir()
                (root / name / "state.json").write_text(json.dumps({"plan": "native-feed-8", "claims": claims}))
            with self.assertRaisesRegex(ValueError, "two --check-state-dir states name plan native-feed-8"):
                batch.sibling_live_claims(root / "own", [root / "old", root / "live"])

    def test_fresh_claims_that_all_collide_are_reported(self):
        # Nothing can be exported this tick, but the conflicts are still logged and alerted.
        self.fake.rows = [self.foreign(1), self.foreign(2)]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            event = self.tick()
        self.assertEqual([a for a in self.fake.actions if a[0] in ("export", "submit")], [])
        self.assertEqual(event["ownership_conflicts"], 2)
        self.assertIn("ownership_conflict", [alert["code"] for alert in event["alerts"]])
        logged = [json.loads(line) for line in err.getvalue().splitlines()
                  if '"boinc_batch_ownership_conflict"' in line]
        self.assertEqual([[entry["page"] for entry in line["pages"]] for line in logged],
                         [[message(1)["page"], message(2)["page"]]])

    def test_a_passed_over_page_takes_no_pending_slot(self):
        # A target of one: page 1 is published here and failed in another plan, so neither job
        # needs work, and page 2 must still be claimed, exported and submitted.
        self.config.update(batch_size=1, pages_per_host=1)
        self.fake.hosts = 1
        self.tick()
        own = self.fake.rows[0]
        own["stage"] = "published"
        self.fake.jobs[own["job"]["id"]]["spool"] = None
        self.fake.assimilated.add(own["job"]["id"])
        self.fake.rows.append(self.foreign(1, "failed"))
        self.fake.actions.clear()
        with contextlib.redirect_stderr(io.StringIO()):
            event = self.tick()
        self.assertEqual(event["ownership_conflicts"], 1)
        self.assertEqual(event["published"], 1)
        self.assertEqual([a for a in self.fake.actions if a[0] == "export"],
                         [("export", "test_batch", [message(2)["page"]])])
        self.assertEqual(len([a for a in self.fake.actions if a[0] == "submit"]), 1)

    def test_a_passed_over_page_still_fails_on_its_own_integrity_errors(self):
        self.fake.rows = [self.foreign(1)]
        with contextlib.redirect_stderr(io.StringIO()):
            self.tick()
        own = next(row for row in self.fake.rows if row["plan"] == "batch-test"
                   and row["job"]["message"]["page"] == message(2)["page"])
        mine = copy.deepcopy(own)
        mine["job"]["id"] = "f" * 64
        mine["job"]["message"]["page"] = message(1)["page"]
        mine["job"]["engine"]["image"] = "sha256:" + "b" * 64
        self.fake.rows.append(mine)
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(ValueError, "migration"):
                self.tick()

    def two_first_jobs(self):
        """One tick with pages 1 and 2 on BOINC, then a second first job for page 1."""
        self.tick()
        mine, other = (next(row for row in self.fake.rows if row["job"]["message"]["page"] == message(n)["page"])
                       for n in (1, 2))
        twin = copy.deepcopy(mine)
        twin["job"]["id"], twin["stage"] = "e" * 64, "reserved"
        self.fake.rows.append(twin)
        self.fake.actions.clear()
        return mine, other, twin

    def quiet_tick(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            event = self.tick()
        return event, [json.loads(line) for line in err.getvalue().splitlines()
                       if '"boinc_batch_ownership_conflict"' in line]

    def test_a_page_with_two_first_jobs_is_passed_over_until_it_is_repaired(self):
        # #1698: it used to stop the whole plan, so no other page was collected either.
        page = message(1)["page"]
        mine, other, twin = self.two_first_jobs()
        for record in (mine, other):
            self.fake.jobs[record["job"]["id"]]["spool"] = "/project/usnmocr/results/batch1"
        event, logged = self.quiet_tick()
        self.assertEqual([a for a in self.fake.actions if a[0] == "collect"], [("collect", other["job"]["id"])])
        self.assertFalse([a for a in self.fake.actions if a[0] == "export" and page in a[2]])
        self.assertNotIn(("submit", twin["job"]["id"]), self.fake.actions)
        self.assertIn(page, self.state["claims"])
        self.assertEqual(event["ownership_conflicts"], 1)
        fault = "multiple jobs for one allocated page; reconcile before feeding"
        self.assertEqual([alert["first"] for alert in event["alerts"] if alert["code"] == "ownership_conflict"],
                         [[{"page": page, "other_plans": [], "fault": fault}]])
        self.assertEqual([line["pages"] for line in logged],
                         [[{"page": page, "other_plans": [], "own_stage": None, "fault": fault}]])
        self.fake.rows.remove(twin)
        self.fake.actions.clear()
        event, logged = self.quiet_tick()
        self.assertEqual((event["ownership_conflicts"], logged), (0, []))
        self.assertIn(("collect", mine["job"]["id"]), self.fake.actions)

    def test_another_plans_reading_or_a_lost_lease_does_not_hide_a_journal_fault(self):
        self.two_first_jobs()
        self.fake.rows.append(self.foreign(1, "published"))
        event, _ = self.quiet_tick()
        self.assertEqual((event["ownership_conflicts"], event["settled_elsewhere"]), (1, 0))
        self.state["claims"][message(1)["page"]]["lease_lost"] = {"at": NOW, "why": "not_held"}
        event, _ = self.quiet_tick()
        self.assertEqual((event["ownership_conflicts"], event["stood_down"]), (1, 0))

    def test_a_second_first_job_with_another_image_still_stops_the_plan(self):
        _, _, twin = self.two_first_jobs()
        twin["job"]["engine"]["image"] = "sha256:" + "b" * 64
        with self.assertRaisesRegex(ValueError, "migration"):
            self.quiet_tick()

    def test_a_journal_fault_is_refused_without_conflicts_and_a_broken_retry_chain_is_one(self):
        mine, _, twin = self.two_first_jobs()
        config = {**self.config, "pages": [mine["job"]["message"]]}
        child = copy.deepcopy(mine)
        child["job"]["id"] = "d" * 64
        child["retry"] = {"previous_job": mine["job"]["id"]}
        for rows, fault in (([mine, twin], "multiple jobs"), ([mine, child], "branching reviewed retry lineage"),
                            ([{**mine, "stage": "failed"}, child], "invalid reviewed retry lineage")):
            with self.subTest(fault):
                with self.assertRaisesRegex(ValueError, fault):
                    batch.owned_records(config, rows)
                conflicts = {}
                self.assertEqual(batch.owned_records(config, rows, None, conflicts), {})
                self.assertIn(fault, conflicts[mine["job"]["message"]["page"]]["fault"])

    def test_other_work_in_line_shrinks_the_claim(self):
        self.fake.other = 3
        self.tick()
        self.assertEqual(self.fake.actions[0], ("claim", 1))
        self.assertEqual(len(self.fake.claimed), 1)

    def test_no_hosts_claims_nothing(self):
        self.fake.hosts = 0
        self.tick()
        self.assertEqual(self.fake.actions, [])
        self.assertEqual(len(self.fake.waiting), 7)

    def test_a_page_with_no_cached_scan_goes_back_to_the_queue(self):
        self.fake.uncached = {"keep/test_batch/sn12345678/1900-01-01/1/1"}
        self.tick()
        self.assertEqual(self.fake.released, ["sn12345678_1900-01-01_ed-1_seq-1"])
        self.assertNotIn("sn12345678/1900-01-01/ed-1/seq-1", self.state["claims"])
        exported = [a for a in self.fake.actions if a[0] == "export"]
        self.assertEqual(exported, [("export", "test_batch", ["sn12345678/1900-01-01/ed-1/seq-2"])])

    def test_a_failed_release_is_retried_before_anything_else(self):
        self.fake.uncached = {"keep/test_batch/sn12345678/1900-01-01/1/1"}
        original = self.fake.release
        self.fake.release = lambda ids: (_ for _ in ()).throw(RuntimeError("release failed"))
        with self.assertRaisesRegex(RuntimeError, "release failed"):
            self.tick()
        self.assertTrue(self.state["claims"]["sn12345678/1900-01-01/ed-1/seq-1"]["release"])
        self.fake.release = original
        self.fake.uncached = set()
        claim = self.state["claims"]["sn12345678/1900-01-01/ed-1/seq-1"]
        claim["claimed_at"] = "2026-10-20T00:00:00Z"
        self.tick()
        self.assertEqual(self.fake.released, ["sn12345678_1900-01-01_ed-1_seq-1"])
        # Named by claim, so another plan's claim of the page since is left alone (#2667).
        self.assertEqual(self.fake.release_claims,
                         [("sn12345678_1900-01-01_ed-1_seq-1", f"{1:064x}", "2026-10-20T00:00:00Z")])
        self.assertNotIn("sn12345678/1900-01-01/ed-1/seq-1", self.state["claims"])

    def test_a_lost_claim_is_dropped_without_a_release(self):
        # #2667: it may carry the `claimed_at` of the plan that holds the page now.
        lost, kept = (f"sn12345678/1900-01-01/ed-1/seq-{n}" for n in (1, 2))
        self.fake.uncached = {f"keep/test_batch/sn12345678/1900-01-01/1/{n}" for n in (1, 2)}
        original = self.fake.release
        self.fake.release = lambda ids: (_ for _ in ()).throw(RuntimeError("release failed"))
        with self.assertRaisesRegex(RuntimeError, "release failed"):
            self.tick()
        self.fake.release = original
        self.fake.uncached = set()
        self.state["claims"][lost]["lease_lost"] = {"at": int(NOW), "why": "claimed_elsewhere"}
        self.tick()
        self.assertEqual(self.fake.released, [kept.replace("/", "_")])
        self.assertNotIn(lost, self.state["claims"])
        self.assertNotIn(kept, self.state["claims"])

    def test_a_page_whose_jp2_loc_holds_cut_short_is_dead_lettered_never_exported(self):
        # #1457: the push names it (--skip-truncated); it is listed for LoC and another page
        # takes its place.
        base = "keep/test_batch/sn12345678/1900-01-01/1/1"
        self.fake.truncated = {base: "the codestream ends without an EOC marker after 4 of 4 tiles"}
        self.tick()
        # Named with the message claimed, so a newer claim of the page isn't taken.
        self.assertIn(("dead-letter-truncated", [("sn12345678_1900-01-01_ed-1_seq-1", f"{1:064x}")]),
                      self.fake.actions)
        self.assertEqual(self.fake.released, [])
        self.assertNotIn("sn12345678/1900-01-01/ed-1/seq-1", self.state["claims"])
        self.assertEqual(self.state["source_truncated"], {"sn12345678/1900-01-01/ed-1/seq-1": {
            "doc_id": "sn12345678_1900-01-01_ed-1_seq-1", "batch": "test_batch", "scan": base,
            "reason": "the codestream ends without an EOC marker after 4 of 4 tiles", "at": int(NOW)}})
        exported = [page for a in self.fake.actions if a[0] == "export" for page in a[2]]
        self.assertNotIn("sn12345678/1900-01-01/ed-1/seq-1", exported)
        self.assertIn("sn12345678/1900-01-01/ed-1/seq-2", exported)
        self.assertEqual(len(self.fake.jobs), 1)
        # The next tick claims in its place; it is not dead-lettered again.
        self.tick()
        self.assertEqual(len([a for a in self.fake.actions if a[0] == "dead-letter-truncated"]), 1)
        self.assertEqual(len(self.fake.jobs), 3)
        self.assertEqual(self.fake.claimed[2:], ["sn12345678/1900-01-01/ed-1/seq-3", "sn12345678/1900-01-01/ed-1/seq-4"])

    def test_a_page_export_finds_cut_short_on_a_re_push_is_settled_like_a_first_push(self):
        # #1457: the first push passed it; export's re-push found it cut short.
        page = "sn12345678/1900-01-01/ed-1/seq-1"
        reason = "the codestream ends without an EOC marker after 1 of 4 tiles"
        original = self.fake.export

        def export(pages, job_ids=()):
            cut = {p["page"]: reason for p in pages if p["page"] == page}
            original([p for p in pages if p["page"] not in cut], job_ids)
            return cut
        self.fake.export = export
        self.tick()
        self.assertIn(("dead-letter-truncated", [("sn12345678_1900-01-01_ed-1_seq-1", f"{1:064x}")]),
                      self.fake.actions)
        self.assertEqual(self.fake.released, [])
        self.assertNotIn(page, self.state["claims"])
        self.assertNotIn(page, self.state["selected"])
        self.assertEqual(self.state["source_truncated"][page]["reason"], reason)
        self.assertEqual(len(self.fake.jobs), 1)

    def test_a_cut_short_page_with_a_journal_keeps_its_allocation(self):
        # The journal fails the ownership check if its page's allocation goes. A failed journal
        # (a deadline retry's) is settled work: the page stays claimed, is not exported, is not
        # dead-lettered, and later ticks pass it over. A live journal stops the tick for an
        # operator: it would count as backlog for good.
        page = "sn12345678/1900-01-01/ed-1/seq-1"
        self.tick()
        row = next(r for r in self.fake.rows if r["job"]["message"]["page"] == page)
        row["stage"] = "prepared"
        self.fake.export = lambda pages, job_ids=(): {page: "cut short"}
        with self.assertRaisesRegex(ValueError, "live journal"):
            self.tick()
        self.assertFalse([a for a in self.fake.actions if a[0] == "dead-letter-truncated"])
        self.assertIn(page, self.state["claims"])
        self.assertNotIn("source_truncated", self.state)
        row["stage"] = "failed"
        self.state.setdefault("dead_lettered", {})[row["job"]["id"]] = int(NOW)
        self.state["claims"][page]["supersedes"] = row["job"]["id"]
        calls = []
        self.fake.export = lambda pages, job_ids=(): calls.append([p["page"] for p in pages]) or {page: "cut short"}
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.tick()
        self.assertIn("boinc_batch_export_truncated_kept", err.getvalue())
        self.assertIn(page, self.state["claims"])
        self.assertNotIn("source_truncated", self.state)
        self.assertFalse([a for a in self.fake.actions if a[0] == "dead-letter-truncated"])
        # Later ticks don't offer it to export.
        self.fake.export = lambda pages, job_ids=(): self.assertNotIn(page, [p["page"] for p in pages])
        self.tick()

    def test_a_failed_truncated_dead_letter_is_retried_and_never_pushed_again(self):
        base = "keep/test_batch/sn12345678/1900-01-01/1/1"
        self.fake.truncated = {base: "the codestream ends inside its main header"}
        original = self.fake.dead_letter_truncated
        self.fake.dead_letter_truncated = lambda claims: (_ for _ in ()).throw(RuntimeError("dead letter failed"))
        with self.assertRaisesRegex(RuntimeError, "dead letter failed"):
            self.tick()
        claim = self.state["claims"]["sn12345678/1900-01-01/ed-1/seq-1"]
        self.assertEqual((claim["scan"], claim["source_truncated"]),
                         (None, "the codestream ends inside its main header"))
        self.fake.dead_letter_truncated = original
        pushes = len(self.fake.pushes)
        self.tick()
        self.assertEqual(self.fake.actions.count(
            ("dead-letter-truncated", [("sn12345678_1900-01-01_ed-1_seq-1", f"{1:064x}")])), 1)
        self.assertNotIn(base, [b for push in self.fake.pushes[pushes:] for b in push])
        self.assertIn("sn12345678/1900-01-01/ed-1/seq-1", self.state["source_truncated"])

    def test_a_failed_truncated_dead_letter_is_retried_by_a_tick_that_claims_nothing(self):
        # Retried before any refill, so a draining tick, or one with no room, still settles it
        # before the claim's lease runs out.
        base = "keep/test_batch/sn12345678/1900-01-01/1/1"
        page = "sn12345678/1900-01-01/ed-1/seq-1"
        self.fake.truncated = {base: "the codestream ends inside its main header"}
        original = self.fake.dead_letter_truncated
        self.fake.dead_letter_truncated = lambda claims: (_ for _ in ()).throw(RuntimeError("dead letter failed"))
        with self.assertRaisesRegex(RuntimeError, "dead letter failed"):
            self.tick()
        self.fake.dead_letter_truncated = original
        claimed = len(self.fake.claimed)
        batch.tick(self.config, self.state, self.fake, lambda: self.saved.append(copy.deepcopy(self.state)),
                   NOW, drain=True)
        self.assertEqual(len(self.fake.claimed), claimed)
        self.assertIn(("dead-letter-truncated", [("sn12345678_1900-01-01_ed-1_seq-1", f"{1:064x}")]),
                      self.fake.actions)
        self.assertNotIn(page, self.state["claims"])
        self.assertIn(page, self.state["source_truncated"])

    def test_a_truncated_claim_without_its_message_is_not_settled_blind(self):
        base = "keep/test_batch/sn12345678/1900-01-01/1/1"
        self.fake.truncated = {base: "the codestream ends inside its main header"}
        self.fake.waiting[0].pop("message_sha256")
        with self.assertRaisesRegex(ValueError, "no message sha256"):
            self.tick()
        self.assertFalse([a for a in self.fake.actions if a[0] == "dead-letter-truncated"])
        self.assertIn("sn12345678/1900-01-01/ed-1/seq-1", self.state["claims"])

    def test_restart_resumes_claimed_pages_without_claiming_again(self):
        # A crash between claiming and pushing: the claims are in the state, not yet pushed.
        self.fake.push_pages = lambda bases: (_ for _ in ()).throw(RuntimeError("push interrupted"))
        with self.assertRaisesRegex(RuntimeError, "push interrupted"):
            self.tick()
        self.assertEqual(len(self.state["claims"]), 2)
        del self.fake.push_pages
        self.tick()
        self.assertEqual(len(self.fake.claimed), 2)  # nothing more taken off the queue
        self.assertEqual(len(self.fake.jobs), 2)

    def test_pages_from_several_batches_export_one_batch_at_a_time(self):
        self.fake.waiting = [message(1, "aa_one"), message(2, "bb_two")]
        self.tick()
        exported = [a for a in self.fake.actions if a[0] == "export"]
        self.assertEqual(exported, [("export", "aa_one", ["sn12345678/1900-01-01/ed-1/seq-1"]),
                                    ("export", "bb_two", ["sn12345678/1900-01-01/ed-1/seq-2"])])
        self.tick()
        self.assertEqual(len(self.fake.jobs), 2)

    def test_a_journal_for_a_page_the_plan_never_claimed_stops_the_feed(self):
        stray = record("sn99999999/1900-01-01/ed-1/seq-1", 9)
        self.fake.rows = [stray]
        with self.assertRaisesRegex(ValueError, "different allocation"):
            self.tick()
        self.assertEqual(self.fake.actions, [])

    def test_a_journal_in_another_batch_than_the_claim_stops_the_feed(self):
        self.tick()
        self.fake.rows[0]["job"]["message"]["batch"] = "zz_other"
        with self.assertRaisesRegex(ValueError, "different allocation"):
            self.tick()

    def test_collection_goes_on_and_published_pages_stay_in_the_plan(self):
        self.tick()
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        event = self.tick()
        self.assertEqual(event["newly_published"], 2)
        # Published pages stay in the plan's state (their journals belong to it) beside the
        # pages claimed to refill the queue.
        self.assertEqual(len(self.state["claims"]), 4)
        self.assertEqual(sorted(self.state["claims"])[:2],
                         ["sn12345678/1900-01-01/ed-1/seq-1", "sn12345678/1900-01-01/ed-1/seq-2"])

    def test_a_claim_naming_another_pages_scan_is_refused(self):
        bad = message(1)
        bad["scan"] = "keep/test_batch/sn12345678/1900-01-01/1/2"
        self.fake.waiting = [bad]
        with self.assertRaisesRegex(ValueError, "different page"):
            self.tick()
        for field, value in (("batch", "Bad_Batch_ver01"), ("page", "../x"), ("doc_id", "other")):
            broken = message(1)
            broken[field] = value
            self.fake.waiting = [broken]
            with self.assertRaises(ValueError):
                self.tick()

    def test_the_same_message_again_after_its_lease_is_the_same_claim(self):
        self.tick()
        before = copy.deepcopy(self.state["claims"])
        jobs = len(self.fake.jobs)
        # The lease on page 1 ran out while its job was pending; the message came round again.
        self.fake.waiting = [message(1)] + self.fake.waiting
        self.fake.other = 0
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        self.tick()
        self.assertEqual(self.fake.claimed.count("sn12345678/1900-01-01/ed-1/seq-1"), 2)
        self.assertEqual(self.state["claims"]["sn12345678/1900-01-01/ed-1/seq-1"],
                         before["sn12345678/1900-01-01/ed-1/seq-1"])
        self.assertGreaterEqual(len(self.fake.jobs), jobs)
        self.assertEqual(len([row for row in self.fake.rows
                              if row["job"]["message"]["page"] == "sn12345678/1900-01-01/ed-1/seq-1"]), 1)

    def held_then_archived(self):
        """Pages 1 and 2 held at collection (#835), then page 1 archived as archive_history.py
        dispatch --include-held leaves it: no claim, selection, journal or bridge journal, and
        an archived_held entry naming its job and message."""
        self.tick()
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        self.fake.scope_held = True
        self.tick()
        page = message(1)["page"]
        row = next(row for row in self.fake.rows if row["job"]["message"]["page"] == page)
        self.assertTrue(row["held"])
        self.fake.rows.remove(row)
        del self.fake.jobs[row["job"]["id"]]
        claim = self.state["claims"].pop(page)
        del self.state["selected"][page]
        self.state["archived_held"] = {page: {"job": row["job"]["id"], "message": claim["message"],
                                              "held_at": NOW, "archived_at": NOW,
                                              "column_cut": row["job"]["engine"].get("column_cut") is True}}
        return page, row

    def test_a_held_page_archived_away_is_not_claimed_again_as_new_work(self):
        page, row = self.held_then_archived()
        # Its lease ran out and the same message came round again.
        self.fake.waiting = [message(1)] + self.fake.waiting
        self.fake.actions.clear()
        event = self.tick()
        self.assertIn(page, self.fake.claimed[-3:])
        self.assertNotIn(page, self.state["claims"])
        self.assertNotIn(page, self.state["selected"])
        self.assertFalse(any(r["job"]["message"]["page"] == page for r in self.fake.rows))
        self.assertFalse(any(a[0] == "export" and page in a[-1] for a in self.fake.actions), self.fake.actions)
        self.assertEqual((event["scope_held"], event["scope_held_archived"]), (1, 1))
        self.assertEqual(self.state["archived_held"][page]["job"], row["job"]["id"])

    def test_a_different_message_for_an_archived_held_page_is_passed_over(self):
        self.held_then_archived()
        other = message(1)
        other["message_sha256"] = "f" * 64
        self.fake.waiting = [other]
        with skips_conflicts():
            self.tick()

    def test_a_held_job_restored_without_its_bridge_journal_is_never_submitted(self):
        # restore-held puts the journal and claim back; the bridge journal stays archived and
        # BOINC may still have the workunit's row.
        page, row = self.held_then_archived()
        self.state["claims"][page] = {**claim_of(self.saved, page)}
        self.state["selected"][page] = NOW
        del self.state["archived_held"][page]
        self.fake.rows.insert(0, row)
        for existing in ({row["job"]["id"]}, set()):
            with self.subTest(row_still_in_boinc=bool(existing)):
                self.fake.extra_existing = existing
                self.fake.actions.clear()
                event = self.tick()
                self.assertNotIn(("submit", row["job"]["id"]), self.fake.actions)
                self.assertNotIn(("collect", row["job"]["id"]), self.fake.actions)
                self.assertEqual(event["scope_held"], 2)

    def sibling_tick(self, sibling):
        return batch.tick(self.config, self.state, self.fake,
                          lambda: self.saved.append(copy.deepcopy(self.state)), NOW, sibling_archived=sibling)

    def test_a_page_whose_claim_file_names_a_newer_message_is_not_exported(self):
        # The page is held with no journal yet when a newer message for it is claimed.
        held = batch.QueueFeed.checked(message(1))[1]
        page = held["page"]
        self.state["claims"] = {page: held}
        exported = lambda: any(a[0] == "export" and page in a[-1] for a in self.fake.actions)
        self.fake.waiting = [{**message(1), "message_sha256": "f" * 64}]
        with skips_conflicts():
            self.tick()
        self.fake.waiting = [message(2)]
        self.tick()
        self.assertFalse(exported(), self.fake.actions)
        self.assertTrue(any(a[0] == "export" and message(2)["page"] in a[-1] for a in self.fake.actions), self.fake.actions)
        self.assertEqual(self.state["claims"][page]["message"], message(1)["message_sha256"])
        self.fake.waiting = [message(1)]
        self.tick()
        self.assertTrue(exported(), self.fake.actions)

    def test_a_page_another_plan_archived_as_held_is_not_claimed_again(self):
        # Two plans with one worker export the same job id for a page (11 Nov 2026): the live
        # plan keeps the message hidden when another plan archived the page as held.
        page, row = self.held_then_archived()
        sibling = {p: [e] for p, e in self.state.pop("archived_held").items()}
        self.fake.waiting = [message(1)] + self.fake.waiting
        self.fake.actions.clear()
        self.sibling_tick(sibling)
        self.assertNotIn(page, self.state["claims"])
        self.assertNotIn(page, self.state.get("archived_held", {}))
        self.assertFalse(any(a[0] == "export" and page in a[-1] for a in self.fake.actions), self.fake.actions)
        other = message(1)
        other["message_sha256"] = "f" * 64
        self.fake.waiting = [other]
        with skips_conflicts():
            self.sibling_tick(sibling)

    def test_a_listed_page_another_plan_archived_as_held_is_claimed_for_the_re_read(self):
        # #2122: another plan's archived held page is its whole reading; queued again for a
        # re-read with the cut, its new message is this plan's work when the page is listed.
        # Only an archive that says it read the page whole is passed over: one read with the
        # cut, or an older entry with no `column_cut`, keeps the page, as without the list.
        for entry_cut in (False, True, None):
            with self.subTest(column_cut=entry_cut):
                self.setUp()
                page, row = self.held_then_archived()
                sibling = {p: [e] for p, e in self.state.pop("archived_held").items()}
                self.assertIs(sibling[page][0]["column_cut"], False)
                if entry_cut is None:
                    sibling[page][0].pop("column_cut")
                else:
                    sibling[page][0]["column_cut"] = entry_cut
                again = message(1)
                again["message_sha256"] = "f" * 64
                self.fake.waiting = [again]
                self.fake.actions.clear()
                self.config.update(reread_list_sha256="c" * 64, reread_pages=frozenset({page}))
                if entry_cut is not False:
                    with skips_conflicts():
                        with contextlib.redirect_stderr(io.StringIO()):
                            self.cut_tick(sibling_archived=sibling)
                    continue
                with contextlib.redirect_stderr(io.StringIO()):
                    self.cut_tick(sibling_archived=sibling)
                self.assertEqual(self.state["claims"][page]["message"], "f" * 64)
                self.assertTrue(any(a[0] == "export" and page in a[-1] for a in self.fake.actions),
                                self.fake.actions)

    def test_a_reserved_job_another_plan_archived_as_held_is_settled_not_submitted(self):
        # Claimed and exported before the plan knew of the other's archive: the same job id is
        # still a BOINC row, so it is settled as held rather than a SQL/journal mismatch.
        page, row = self.held_then_archived()
        # Another plan archived the page under a different job too: every archived job counts.
        sibling = {p: [{"job": "c" * 64, "message": "d" * 64}, e]
                   for p, e in self.state.pop("archived_held").items()}
        mine = copy.deepcopy(row)
        mine.pop("held", None)
        self.state["claims"][page] = {**claim_of(self.saved, page)}
        self.state["selected"][page] = NOW
        self.fake.rows.insert(0, mine)
        self.fake.extra_existing = {row["job"]["id"]}
        with self.assertRaisesRegex(ValueError, "SQL/journal mismatch"):
            self.tick()
        self.fake.rows[0].pop("held", None)
        self.fake.actions.clear()
        event = self.sibling_tick(sibling)
        self.assertNotIn(("submit", row["job"]["id"]), self.fake.actions)
        self.assertNotIn(("collect", row["job"]["id"]), self.fake.actions)
        self.assertEqual(event["scope_held_elsewhere"], 1)
        self.assertNotIn("held", self.fake.rows[0])
        # The same job under another message (a job id leaves out queued_at) is not settled.
        self.state["claims"][page]["message"] = "e" * 64
        self.fake.rows[0].pop("held", None)
        with self.assertRaisesRegex(ValueError, "SQL/journal mismatch"):
            self.sibling_tick(sibling)

    def test_check_state_dirs_merge_archived_held_and_refuse_the_own_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            own, other = Path(tmp) / "own", Path(tmp) / "other"
            own.mkdir()
            other.mkdir()
            entry = {"job": "a" * 64, "message": "b" * 64}
            (other / "state.json").write_text(json.dumps({"archived_held": {"p": entry}}))
            third = Path(tmp) / "third"
            third.mkdir()
            second = {"job": "c" * 64, "message": "d" * 64}
            (third / "state.json").write_text(json.dumps({"archived_held": {"p": second}}))
            self.assertEqual(batch.sibling_archived_held(own, [other, third]), {"p": [entry, second]})
            with self.assertRaisesRegex(ValueError, "own state directory"):
                batch.sibling_archived_held(own, [own])
            for bad in ({"job": "x", "message": "b" * 64}, {"job": "a" * 64}, {"job": "a" * 64, "message": "x"}):
                (other / "state.json").write_text(json.dumps({"archived_held": {"p": bad}}))
                with self.assertRaisesRegex(ValueError, "no valid archived_held"):
                    batch.sibling_archived_held(own, [other])

    def test_a_different_message_for_a_claimed_page_stops_the_feed(self):
        self.tick()
        other = message(1)
        other["message_sha256"] = "f" * 64
        self.fake.waiting = [other]
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        with skips_conflicts():
            self.tick()

    def test_a_different_message_for_a_held_page_leaves_the_others_to_go_out(self):
        self.tick()
        other = message(1)
        other["message_sha256"] = "f" * 64
        fresh = message(90)
        self.fake.waiting = [other, fresh]
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        with skips_conflicts():
            self.tick()
        self.assertIn(fresh["page"], self.state["claims"])
        self.assertEqual(self.state["claims"][fresh["page"]]["message"], fresh["message_sha256"])
        self.assertIn(fresh["page"], self.saved[-1]["claims"])
        self.assertNotEqual(self.state["claims"][other["page"]]["message"], "f" * 64)
        # The fresh page went out in this same tick; the held page got no second job.
        exported = [a[-1] for a in self.fake.actions if a[0] == "export"]
        self.assertTrue(any(fresh["page"] in pages for pages in exported), exported)
        self.assertEqual(sum(other["page"] in pages for pages in exported), 1, exported)

    def dead_lettered_page(self):
        """#1417: page 1's job ran out of time on every host (600 s) and was dead-lettered; the
        enqueuer queued its next attempt, and the claim step takes that newer message. Returns
        the failed journal and the newer claim."""
        self.fake = DeadlineFake([message(number) for number in range(1, 3)])
        self.tick()
        page = message(1)["page"]
        failed = next(row for row in self.fake.rows if row["job"]["message"]["page"] == page)
        failed["job"]["message"]["queued_at"] = "2026-10-25T15:52:00.000000Z"
        failed["job"]["engine"]["timeout_secs"] = 600
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        self.fake.terminal = True
        batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
        self.fake.terminal = False
        self.assertIn(failed["job"]["id"], self.state["dead_lettered"])
        newer = message(1)
        newer["message_sha256"] = "e" * 64
        self.fake.waiting = [newer]
        return next(row for row in self.fake.rows if row["job"]["id"] == failed["job"]["id"]), newer

    def retry_record(self, failed, newer, **changes):
        return {"v": 1, "failed_job": failed["job"]["id"], "doc_id": newer["doc_id"],
                "message_sha256": newer["message_sha256"], "queued_at": "2026-10-27T09:00:00.000000Z",
                "timeout_secs": 3600, **changes}

    def test_a_deadline_retry_takes_the_newer_claim_and_exports_it_with_its_deadline(self):
        failed, newer = self.dead_lettered_page()
        page, failed_id = newer["page"], failed["job"]["id"]
        # Without the operator's record it is the conflict it always was.
        with skips_conflicts():
            self.tick()
        self.assertIn(("deadline-retry", failed_id, "e" * 64), self.fake.actions)
        self.assertNotIn("deadline_retries", self.state)
        self.assertNotEqual(self.state["claims"][page]["message"], "e" * 64)
        # The operator recorded it, and the message is claimed again.
        self.fake.retries[(failed_id, "e" * 64)] = self.retry_record(failed, newer)
        self.fake.waiting = [newer]
        self.fake.actions.clear()
        self.tick()
        self.assertEqual(self.state["claims"][page]["message"], "e" * 64)
        self.assertEqual(self.state["claims"][page]["supersedes"], failed_id)
        self.assertEqual(self.state["deadline_retries"], {failed_id: {
            "page": page, "message": "e" * 64, "queued_at": "2026-10-27T09:00:00.000000Z",
            "timeout_secs": 3600}})
        self.assertIn(("export-retry", page, failed_id), self.fake.actions)
        retried = [row for row in self.fake.rows if row["job"]["message"]["page"] == page
                   and row["job"]["id"] != failed_id]
        self.assertEqual(len(retried), 1)
        self.assertEqual(retried[0]["job"]["engine"]["timeout_secs"], 3600)
        self.assertIn(("submit", retried[0]["job"]["id"]), self.fake.actions)
        self.assertEqual(batch.owned_records(self.config, self.fake.records(),
                                             self.state["deadline_retries"])[page]["job"]["id"],
                         retried[0]["job"]["id"])
        # Only with the controller's state: the page has two jobs otherwise.
        with self.assertRaisesRegex(ValueError, "multiple jobs"):
            batch.owned_records(self.config, self.fake.records())
        # The next ticks don't export it again; its result is collected like any other.
        self.fake.actions.clear()
        self.tick()
        self.assertFalse([a for a in self.fake.actions if a[0] == "export-retry"])
        self.fake.jobs[retried[0]["job"]["id"]]["spool"] = "/project/usnmocr/results/batch1"
        self.tick()
        self.assertIn(("collect", retried[0]["job"]["id"]), self.fake.actions)
        self.assertEqual(self.fake.rows[self.fake.rows.index(retried[0])]["stage"], "published")
        self.assertNotIn(retried[0]["job"]["id"], self.state["dead_lettered"])

    def test_a_deadline_retry_settles_the_pages_conflict(self):
        for together in (False, True):
            with self.subTest(together=together):
                self.setUp()
                failed, newer = self.dead_lettered_page()
                page = newer["page"]
                other = {**newer, "message_sha256": "d" * 64}
                if not together:
                    with skips_conflicts():
                        self.tick()
                    self.assertIn(page, self.state["claim_conflicts"])
                self.fake.retries[(failed["job"]["id"], "e" * 64)] = self.retry_record(failed, newer)
                feed = batch.QueueFeed(self.config, self.state, self.fake, lambda: None)
                owned = batch.owned_records(self.config, self.fake.records())
                # An unapproved message for the page can come first in the same pull.
                pull = [other, newer] if together else [newer]
                feed.record(pull, len(pull), owned, now=NOW)
                self.assertEqual(self.state["claims"][page]["message"], "e" * 64)
                self.assertNotIn("other_message", self.state["claims"][page])
                self.assertNotIn("claim_conflicts", self.state)

    def test_a_deadline_retry_of_a_page_kept_as_cut_short_is_exported_again_and_checked(self):
        # #1457: the old attempt's re-push found the scan cut short, and the page was kept. The
        # operator's retry takes the claim without that mark: whole now, it is exported; still
        # cut short, it is skipped and kept again.
        for whole in (True, False):
            with self.subTest(whole=whole):
                self.state = {}
                failed, newer = self.dead_lettered_page()
                page, failed_id = newer["page"], failed["job"]["id"]
                self.state["claims"][page]["export_truncated"] = "the codestream ends inside its main header"
                self.fake.retries[(failed_id, "e" * 64)] = self.retry_record(failed, newer)
                if not whole:
                    self.fake.export = lambda pages, job_ids=(): {page: "still cut short"}
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    self.tick()
                claim = self.state["claims"][page]
                self.assertEqual(claim["message"], "e" * 64)
                if whole:
                    self.assertNotIn("export_truncated", claim)
                    self.assertIn(("export-retry", page, failed_id), self.fake.actions)
                else:
                    self.assertIn("boinc_batch_export_truncated_kept", err.getvalue())
                    self.assertEqual(claim["export_truncated"], "still cut short")
                    self.assertNotIn("source_truncated", self.state)
                self.assertFalse([a for a in self.fake.actions if a[0] == "dead-letter-truncated"])

    def test_a_retried_job_that_fails_again_is_dead_lettered_as_usual(self):
        failed, newer = self.dead_lettered_page()
        failed_id = failed["job"]["id"]
        self.fake.retries[(failed_id, "e" * 64)] = self.retry_record(failed, newer)
        self.tick()
        retried = next(row for row in self.fake.rows if row["job"]["message"]["page"] == newer["page"]
                       and row["job"]["id"] != failed_id)
        self.fake.jobs[retried["job"]["id"]]["spool"] = "/project/usnmocr/results/batch1"
        self.fake.terminal = True
        self.fake.actions.clear()
        batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
        self.assertIn(("dead-letter", [retried["job"]["id"]]), self.fake.actions)
        self.assertFalse([a for a in self.fake.actions if a[0] == "export-retry"])

    def test_a_failed_retry_retried_again_is_exported_after_a_failed_export(self):
        failed, newer = self.dead_lettered_page()
        page, failed_id = newer["page"], failed["job"]["id"]
        self.fake.retries[(failed_id, "e" * 64)] = self.retry_record(failed, newer)
        self.tick()
        retried = next(row for row in self.fake.rows if row["job"]["message"]["page"] == page
                       and row["job"]["id"] != failed_id)
        self.fake.jobs[retried["job"]["id"]]["spool"] = "/project/usnmocr/results/batch1"
        self.fake.terminal = True
        batch.tick(self.config, self.state, self.fake, lambda: None, NOW, dead_letter_failed=True)
        self.fake.terminal = False
        self.assertIn(retried["job"]["id"], self.state["dead_lettered"])
        # The operator retries it again, and the export of that third job fails once.
        third = {**message(1), "message_sha256": "d" * 64}
        self.fake.waiting = [third]
        self.fake.retries[(retried["job"]["id"], "d" * 64)] = self.retry_record(
            retried, third, queued_at="2026-10-29T09:00:00.000000Z", timeout_secs=1800)
        export = self.fake.export

        def failing(pages, job_ids=()):
            raise RuntimeError("export failed")

        self.fake.export = failing
        with self.assertRaisesRegex(RuntimeError, "export failed"):
            self.tick()
        self.assertEqual(self.saved[-1]["claims"][page]["supersedes"], retried["job"]["id"])
        self.fake.export = export
        self.fake.actions.clear()
        self.tick()
        self.assertIn(("export-retry", page, retried["job"]["id"]), self.fake.actions)
        owned = batch.owned_records(self.config, self.fake.records(), self.state["deadline_retries"])
        self.assertEqual(owned[page]["job"]["engine"]["timeout_secs"], 1800)
        self.assertIn(("submit", owned[page]["job"]["id"]), self.fake.actions)

    def test_a_deadline_retry_record_must_name_the_job_message_and_another_deadline(self):
        for changes in ({"failed_job": "1" * 64}, {"doc_id": "sn1_x"}, {"message_sha256": "d" * 64},
                        {"timeout_secs": 600}, {"timeout_secs": 3601}, {"timeout_secs": "3600"},
                        {"queued_at": "2026-10-25T15:52:00.000000Z"}, {"v": 2}):
            with self.subTest(changes=changes):
                self.state = {}
                failed, newer = self.dead_lettered_page()
                self.fake.retries[(failed["job"]["id"], "e" * 64)] = self.retry_record(failed, newer, **changes)
                with self.assertRaisesRegex(ValueError, "invalid deadline retry record"):
                    self.tick()
                self.assertNotIn("deadline_retries", self.state)
                self.assertNotIn("supersedes", self.state["claims"][newer["page"]])

    def test_a_deadline_retry_that_cant_be_read_keeps_the_other_claims_first(self):
        def unreadable(job_id, message_sha256):
            raise RuntimeError("hand-off storage failed")

        for lookup, error in ((unreadable, "hand-off storage failed"), (None, "invalid deadline retry record")):
            with self.subTest(error=error):
                self.state = {}
                failed, newer = self.dead_lettered_page()
                if lookup:
                    self.fake.deadline_retry = lookup
                else:
                    self.fake.retries[(failed["job"]["id"], "e" * 64)] = self.retry_record(failed, newer, v=2)
                fresh = message(3)
                saved = []
                feed = batch.QueueFeed(self.config, self.state, self.fake,
                                       lambda: saved.append(copy.deepcopy(self.state)))
                owned = batch.owned_records(self.config, self.fake.records())
                # The page it failed for comes first: the claim after it is kept all the same,
                # since its message is hidden for the lease now.
                with self.assertRaisesRegex((RuntimeError, ValueError), error):
                    feed.record([newer, fresh], 2, owned)
                self.assertIn(fresh["page"], saved[-1]["claims"])
                self.assertNotEqual(saved[-1]["claims"][newer["page"]]["message"], "e" * 64)
                self.assertNotIn("deadline_retries", saved[-1])

    def test_a_deadline_retry_needs_the_job_dead_lettered(self):
        failed, newer = self.dead_lettered_page()
        failed_id = failed["job"]["id"]
        self.fake.retries[(failed_id, "e" * 64)] = self.retry_record(failed, newer)
        del self.state["dead_lettered"][failed_id]
        # Failed but not dead-lettered: the tick stops on it first. Even so, the feed doesn't
        # look for a retry of a job that wasn't dead-lettered.
        feed = batch.QueueFeed(self.config, self.state, self.fake, lambda: None)
        owned = batch.owned_records(self.config, self.fake.records())
        self.assertFalse(feed.deadline_retry(newer["page"], feed.checked(newer)[1], owned))
        self.assertFalse([a for a in self.fake.actions if a[0] == "deadline-retry"])

    def test_queue_message_sha256_matches_the_claim_steps(self):
        # A live queue-feed-11 journal's message and the sha256 `claim pull` recorded for the
        # same queue message (11 Nov 2026).
        message = {"v": 1, "page": "sn85055101/1940-04-13/ed-1/seq-4", "batch": "dlc_eastliberty",
                   "language": "srp", "reason": "bulk", "score": 0.3160919540229885,
                   "queued_at": "2026-11-08T01:06:34.682771Z"}
        self.assertEqual(batch.queue_message_sha256(message),
                         "c30f441fed818ac9684a0be2117747dc927cf07c7c2762c86399384791524023")

    def test_only_settled_journals_messages_are_listed(self):
        def record(n, stage, held=None, plan="queue-feed-11"):
            m = {"v": 1, "page": f"sn1/1900-01-01/ed-1/seq-{n}", "batch": "b_x", "language": "srp",
                 "reason": "bulk", "queued_at": "2026-11-08T01:06:34.682771Z"}
            return {"plan": plan, "stage": stage, "job": {"id": f"{n:064x}", "message": m},
                    **({"held": held} if held else {})}

        records = [record(1, "published"), record(2, "reserved", held="scope held"),
                   record(3, "reserved"), record(4, "submitted"), record(5, "failed"),
                   record(6, "failed", held="scope held"), record(7, "reserved", "held", plan="queue-feed-13")]
        found = batch.settled_messages(records)
        self.assertEqual(sorted(found), ["sn1_1900-01-01_ed-1_seq-1", "sn1_1900-01-01_ed-1_seq-2",
                                         "sn1_1900-01-01_ed-1_seq-7"])
        self.assertEqual(found["sn1_1900-01-01_ed-1_seq-2"],
                         {batch.queue_message_sha256(records[1]["job"]["message"])})
        feed = batch.QueueFeed(self.config, {}, self.fake, lambda: None)
        feed.settled_messages = found
        self.assertEqual(feed.held_pages()["sn1_1900-01-01_ed-1_seq-1"],
                         sorted(found["sn1_1900-01-01_ed-1_seq-1"]))

    def test_a_journal_message_a_float_ulp_off_is_settled_by_the_claims_sha(self):
        # 11 Nov 2026: the export parsed the queue message's score one ulp off for 13 % of the
        # held srp pages, so the journal's message hashed to nothing `claim pull` had recorded.
        sent = {"v": 1, "page": "sn85055101/1947-04-04/ed-1/seq-1", "batch": "dlc_friendship",
                "language": "srp", "reason": "bulk", "score": 0.23529411764705882,
                "queued_at": "2026-11-08T01:06:34.682771Z"}
        journaled = {**sent, "score": math.nextafter(sent["score"], -math.inf)}
        self.assertNotEqual(sent["score"], journaled["score"])
        record = {"plan": "queue-feed-11", "stage": "reserved", "held": "scope held",
                  "job": {"id": "a" * 64, "message": journaled}}
        doc = "sn85055101_1947-04-04_ed-1_seq-1"
        claimed = {sent["page"]: {batch.queue_message_sha256(sent)}}
        self.assertEqual(batch.settled_messages([record], claimed)[doc],
                         {batch.queue_message_sha256(journaled), batch.queue_message_sha256(sent)})
        # With no claim to confirm it, only the journal's own sha256 is listed.
        self.assertEqual(batch.settled_messages([record])[doc], {batch.queue_message_sha256(journaled)})
        # A claim of another message of the page (a later enqueue) stays new work.
        later = {**sent, "queued_at": "2026-11-20T01:06:34.682771Z"}
        self.assertEqual(batch.settled_messages([record], {sent["page"]: {batch.queue_message_sha256(later)}})[doc],
                         {batch.queue_message_sha256(journaled)})
        # The journal's own sha256 among the claims: an adjacent score's claim is another message.
        adjacent = {**sent, "score": math.nextafter(journaled["score"], -math.inf)}
        both = {sent["page"]: {batch.queue_message_sha256(journaled), batch.queue_message_sha256(adjacent)}}
        self.assertEqual(batch.settled_messages([record], both)[doc], {batch.queue_message_sha256(journaled)})
        # An exact match needs no neighbour; a claim without a float score matches as before.
        exact = {"plan": "queue-feed-11", "stage": "published", "job": {"id": "b" * 64, "message": sent}}
        self.assertEqual(batch.settled_messages([exact], claimed)[doc], {batch.queue_message_sha256(sent)})

    def test_claimed_messages_join_this_plans_claims_and_the_siblings(self):
        sha = lambda c: c * 64
        with tempfile.TemporaryDirectory() as tmp:
            own, other = Path(tmp) / "own", Path(tmp) / "other"
            other.mkdir()
            (other / "state.json").write_text(json.dumps({"claims": {
                "sn1/1900-01-01/ed-1/seq-1": {"message": sha("a")},
                "sn1/1900-01-01/ed-1/seq-2": {"message": None},
                "sn1/1900-01-01/ed-1/seq-3": {"message": "not a digest"}}}))
            sibling = batch.sibling_claim_messages(own, [other])
            self.assertEqual(sibling, {"sn1/1900-01-01/ed-1/seq-1": {sha("a")}})
            joined = batch.claimed_messages({"sn1/1900-01-01/ed-1/seq-1": {"message": sha("b")},
                                             "sn1/1900-01-01/ed-1/seq-4": {"message": sha("c")}}, sibling)
            self.assertEqual(joined, {"sn1/1900-01-01/ed-1/seq-1": {sha("a"), sha("b")},
                                      "sn1/1900-01-01/ed-1/seq-4": {sha("c")}})
            with self.assertRaises(ValueError):
                batch.sibling_claim_messages(other, [other])

    def test_the_held_pages_list_goes_out_before_the_claim(self):
        # #1751: archived held pages' messages, here and in a sibling plan, are named with their
        # job's message sha256, so the claim step deletes them instead of claiming them again.
        own = {"job": "a" * 64, "message": "b" * 64}
        sibling = {"job": "c" * 64, "message": "d" * 64}
        self.state = {"archived_held": {"sn1/1900-01-01/ed-1/seq-1": own}}
        published = []
        self.fake.publish_held = lambda pages: published.append((pages, list(self.fake.actions)))
        feed = batch.QueueFeed(self.config, self.state, self.fake, lambda: None,
                               sibling_archived={"sn1/1900-01-01/ed-1/seq-1": [sibling],
                                                 "sn2/1900-01-01/ed-1/seq-2": [sibling, {"job": "e"}]})
        self.assertEqual(feed.held_pages(), {"sn1_1900-01-01_ed-1_seq-1": ["b" * 64, "d" * 64],
                                             "sn2_1900-01-01_ed-1_seq-2": ["d" * 64]})
        feed.fill(1, set())
        self.assertEqual(len(published), 1)
        self.assertEqual(published[0][0], feed.held_pages())
        # Published before the claim step ran.
        self.assertFalse([a for a in published[0][1] if a[0] == "claim"])
        self.assertTrue([a for a in self.fake.actions if a[0] == "claim"])

    def test_the_held_pages_list_goes_out_on_a_tick_that_claims_nothing(self):
        # #1754: the seeder reads the list to stop counting and retrying settled pages, so a
        # draining tick (no claim) keeps it current too, and a failed upload doesn't stop the tick.
        self.state["archived_held"] = {"sn1/1900-01-01/ed-1/seq-1": {"job": "a" * 64, "message": "b" * 64}}
        published = []
        self.fake.publish_held = lambda pages: published.append(pages)
        event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, drain=True)
        self.assertEqual(published, [{"sn1_1900-01-01_ed-1_seq-1": ["b" * 64]}])
        self.assertFalse([a for a in self.fake.actions if a[0] == "claim"])
        self.assertIsInstance(event, dict)

        def failing(pages):
            raise RuntimeError("hand-off storage unavailable")

        self.fake.publish_held = failing
        batch.tick(self.config, self.state, self.fake, lambda: None, NOW, drain=True)

    def test_claims_made_before_a_failed_claim_step_are_kept(self):
        def failing(count):
            raise batch.ClaimFailed("claim step failed", [message(1)])

        self.fake.claim = failing
        with self.assertRaisesRegex(RuntimeError, "claim step failed"):
            self.tick()
        self.assertEqual(list(self.state["claims"]), ["sn12345678/1900-01-01/ed-1/seq-1"])
        self.assertEqual(self.saved[-1]["claims"], self.state["claims"])

    def test_claims_made_before_a_sigterm_are_kept(self):
        stopped = batch.Terminated()
        stopped.claims = [message(1)]
        self.fake.claim = lambda count: (_ for _ in ()).throw(stopped)
        with self.assertRaises(batch.Terminated):
            self.tick()
        self.assertEqual(list(self.state["claims"]), ["sn12345678/1900-01-01/ed-1/seq-1"])
        self.assertEqual(self.saved[-1]["claims"], self.state["claims"])

    def test_a_held_message_claimed_again_before_a_sigterm_takes_its_new_lease(self):
        self.tick()
        page = "sn12345678/1900-01-01/ed-1/seq-1"
        held = self.state["claims"][page]
        held["claimed_at"] = 1
        held["lease_lost"] = {"at": 1, "why": "claimed_elsewhere"}
        other = "sn12345678/1900-01-01/ed-1/seq-2"
        before = dict(self.state["claims"][other])
        claims = batch.QueueFeed(self.config, self.state, self.fake, lambda: None)
        newer = message(2)
        newer["message_sha256"] = "f" * 64
        claims.record_terminated([message(1), newer], 2, NOW)
        self.assertNotIn("lease_lost", self.state["claims"][page])
        self.assertNotEqual(self.state["claims"][page].get("claimed_at"), 1)
        # The other page's claim file names the newer message now, so nothing is built from it.
        self.assertEqual(self.state["claims"][other], {**before, "other_message": True})
        self.assertEqual(list(self.state["claim_conflicts"]), [other])

    def test_a_newer_message_claimed_before_a_sigterm_runs_no_step_on_the_host(self):
        self.tick()
        self.config["retire_settled"] = "confirm"
        page = "sn12345678/1900-01-01/ed-1/seq-1"
        called = []
        self.fake.retire_settled = lambda *args: called.append("retire")
        self.fake.deadline_retry = lambda *args: called.append("retry")
        newer = message(1)
        newer["message_sha256"] = "f" * 64
        saved = []
        batch.QueueFeed(self.config, self.state, self.fake, lambda: saved.append(1)).record_terminated(
            [newer], 1, NOW)
        self.assertEqual(called, [])
        self.assertTrue(self.state["claims"][page]["other_message"])
        self.assertTrue(saved)

    def test_a_claim_that_found_the_sync_lock_held_still_exports_the_claimed_pages(self):
        # The export does not take ocr-sync's lock (#2729), so claimed pages need not wait for it.
        claim = self.fake.claim

        def busy(count):
            self.fake.sync_lock_busy = True
            return claim(1)

        self.fake.claim = busy
        self.tick()
        page = "sn12345678/1900-01-01/ed-1/seq-1"
        self.assertEqual(list(self.state["claims"]), [page])
        self.assertIn(page, self.state["selected"])
        exported = [name for action in self.fake.actions if action[0] == "export" for name in action[2]]
        self.assertEqual(exported, [page])

    def test_a_claimed_page_the_export_skipped_as_answered_is_given_back(self):
        # `ocr-sync` answered it after the claim: the export makes no job for it and succeeds.
        export, skipped = self.fake.export, []

        def without_the_first(pages, job_ids=()):
            if not skipped:
                skipped.append(pages[0]["page"])
            return export([page for page in pages if page["page"] not in skipped], job_ids)

        self.fake.export = without_the_first
        with contextlib.redirect_stderr(io.StringIO()) as log:
            self.tick()
        self.assertNotIn(skipped[0], self.state["claims"])
        self.assertNotIn(skipped[0], self.state["selected"])
        self.assertEqual(len([a for a in self.fake.actions if a[0] == "release"]), 1)
        events = [json.loads(line) for line in log.getvalue().splitlines() if "boinc_batch_export_skipped" in line]
        self.assertEqual([event["pages"] for event in events], [skipped])
        # The rest are exported and submitted in the same tick, and keep their claims.
        exported = {row["job"]["message"]["page"] for row in self.fake.rows}
        self.assertTrue(exported)
        self.assertEqual(set(self.state["claims"]), exported)
        self.assertTrue([a for a in self.fake.actions if a[0] == "submit"])

    def looks_for_scans_again(self):
        """The export leaves out a page whose scan is gone, as Transport.export does."""
        export = self.fake.export

        def found_only(pages, job_ids=()):
            self.fake.looked = [dict(page) for page in pages]
            self.fake.export_gone = {page["page"] for page in pages if page["scan_base"] in self.fake.uncached}
            self.fake.scans_missing = {page["scan_base"] for page in pages
                                       if page["page"] in self.fake.export_gone}
            for row in self.fake.rows:  # exporting a prepared page again completes its journal
                if row["stage"] == "prepared" and row["job"]["message"]["page"] not in self.fake.export_gone:
                    row["stage"] = "reserved"
            return export([page for page in pages if page["page"] not in self.fake.export_gone], job_ids)

        self.fake.export = found_only

    def exported(self):
        return [page for action in self.fake.actions if action[0] == "export" for page in action[2]]

    def test_a_scan_gone_after_a_restart_sets_only_its_page_aside(self):
        # #1698: the first tick stops between its push and its export.
        export, self.fake.export = self.fake.export, mock.Mock(side_effect=RuntimeError("stopped"))
        with self.assertRaisesRegex(RuntimeError, "stopped"):
            self.tick()
        self.state = copy.deepcopy(self.saved[-1])
        claimed = list(self.state["claims"])
        self.assertGreater(len(claimed), 1)
        self.fake.export, lost = export, message(1)
        self.looks_for_scans_again()
        self.fake.uncached = {lost["scan"]}
        event = self.tick()
        self.assertEqual(self.exported(), claimed[1:])
        self.assertEqual(self.fake.released, [lost["doc_id"]])
        self.assertNotIn(lost["page"], {**self.state["claims"], **self.state["selected"]})
        self.assertEqual(event["scans_missing"], 1)
        self.assertIn({"code": "scan_missing", "pages": 1, "first": [lost["scan"]]}, event["alerts"])
        # Its message comes back. With its scan there again it goes out, and nothing goes out twice.
        self.fake.uncached = set()
        self.fake.waiting = [{**lost, "lease_until": "2026-10-22T00:00:00Z"}]
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        for _ in range(3):
            event = self.tick()
        self.assertEqual(self.exported().count(lost["page"]), 1)
        self.assertEqual(len(self.exported()), len(set(self.exported())))
        self.assertEqual(event["scans_missing"], 0)
        self.assertNotIn("scan_missing", [alert["code"] for alert in event["alerts"]])

    def test_a_prepared_page_whose_scan_is_gone_keeps_its_claim_until_it_is_back(self):
        self.tick()
        row = self.fake.rows[0]
        page = row["job"]["message"]["page"]
        row["stage"] = "prepared"
        self.fake.jobs.pop(row["job"]["id"], None)
        self.looks_for_scans_again()
        self.fake.uncached = {self.state["claims"][page]["scan_base"]}
        self.fake.actions.clear()
        for _ in range(2):
            event = self.tick()
            self.assertIn({"code": "scan_missing", "pages": 1, "first": sorted(self.fake.uncached)}, event["alerts"])
            self.assertIn(page, self.state["claims"])
            self.assertIn(page, self.state["selected"])
        others = self.exported()  # the free slots still filled
        self.assertTrue(others)
        self.assertNotIn(page, others)
        self.assertEqual(self.fake.released, [])
        self.fake.uncached = set()
        event = self.tick()
        self.assertEqual((self.exported().count(page), event["scans_missing"]), (1, 0))

    def test_a_deadline_retry_without_its_scan_is_held_past_its_lease(self):
        # #1698: the retry's only journal is the failed job's until an export builds the new one.
        failed, newer = self.dead_lettered_page()
        page, failed_id, hour = newer["page"], failed["job"]["id"], 3600
        self.fake.retries[(failed_id, "e" * 64)] = self.retry_record(failed, newer)
        self.looks_for_scans_again()
        push, renewals = self.fake.push_pages, []

        def found(*args, **kwargs):  # the scan goes after the push found it
            with patch.object(self.fake, "uncached", set()):
                return push(*args, **kwargs)

        def renew(claims, lock_wait_secs=None):
            renewals.append([(doc, sha) for doc, sha, _ in claims])
            return {"schema_version": 1, "nonce": "n", "lost": [], "failed": [],
                    "renewed": [{"doc_id": doc, "message_sha256": sha, "claimed_at": at or iso(NOW),
                                 "lease_until": iso(NOW + 96 * hour)} for doc, sha, at in claims]}

        self.fake.push_pages, self.fake.renew = found, renew
        self.fake.uncached = {newer["scan"]}
        self.tick()
        claim = self.state["claims"][page]
        self.assertEqual(claim["supersedes"], failed_id)
        self.assertFalse([a for a in self.fake.actions if a[0] == "export-retry" and a[1] == page])
        # Each time more than half its lease has gone, it is renewed.
        for _ in range(2):
            renewals.clear()
            claim.update(lease_from=int(NOW) - 80 * hour, lease_until=int(NOW) + 16 * hour)
            event = self.tick()
            self.assertEqual(event["scans_missing"], 1)
            self.assertIn((newer["doc_id"], "e" * 64), [one for step in renewals for one in step])
            claim = self.state["claims"][page]
            self.assertEqual(claim["lease_until"], int(NOW) + 96 * hour)
            self.assertNotIn("lease_lost", claim)
        # The scan is back: the retry goes out once.
        self.fake.uncached = set()
        for _ in range(2):
            self.tick()
        self.assertEqual([a for a in self.fake.actions if a[0] == "export-retry"],
                         [("export-retry", page, failed_id)])
        # Its own journal says from here on whether the claim is renewed.
        self.assertEqual(self.state["claims"][page]["supersedes"], failed_id)

    def test_a_prepared_page_is_exported_with_the_scan_it_was_made_from(self):
        # #1698: an export of other bytes would make a second job for the page.
        self.tick()
        row = self.fake.rows[0]
        page = row["job"]["message"]["page"]
        row["stage"], row["job"]["scan"] = "prepared", self.job_scan(b"scan")
        self.fake.jobs.pop(row["job"]["id"], None)
        self.looks_for_scans_again()
        self.tick()
        self.assertEqual({entry["page"]: entry.get("journaled_scan") for entry in self.fake.looked}[page],
                         batch.scan_digest(row["job"]["scan"]))
        self.assertEqual([entry["page"] for entry in self.fake.looked if "journaled_scan" in entry], [page])

    @staticmethod
    def job_scan(data):
        return {"url": "https://tile.example/1.jp2", "iiif_base": "https://tile.example/iiif/1",
                "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data), "md5": None}

    def test_a_prepared_page_whose_scan_changed_keeps_its_claim_and_is_reported(self):
        # #1698: the whole way through Transport.export and the real push script.
        self.tick()
        row = self.fake.rows[0]
        page = row["job"]["message"]["page"]
        row["stage"], row["job"]["scan"] = "prepared", self.job_scan(b"scan")
        self.fake.jobs.pop(row["job"]["id"], None)
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        scans, stage = directory / "scans", directory / "stage"
        stage.mkdir()

        def cache(base, data):
            path = scans / f"{base}.jpg"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            scan = self.job_scan(data)
            Path(f"{path}.json").write_text(json.dumps({**scan, "loc_url": scan["url"], "format": "jpeg"}))

        base = self.state["claims"][page]["scan_base"]
        for number in range(1, 30):
            cache(message(number)["scan"], b"scan")
        staged = stage / f"{base}.jpg"
        staged.parent.mkdir(parents=True)
        staged.write_bytes(b"scan")
        export = self.fake.export
        config = {**self.config, "scans_root": str(scans), "scan_stage": str(stage),
                  "manifests_root": str(directory), "step_command": ["true"], "push_command": [
                      str(batch.REPO / "scripts/ocr-node/push-boinc-scan.sh")]}
        (directory / config["manifest"]).parent.mkdir(parents=True, exist_ok=True)
        (directory / config["manifest"]).write_bytes(b"manifest")

        def real(pages, job_ids=()):
            transport = batch.Transport(config, directory, onprem_handoff=("export",))
            with patch.object(transport, "step") as step:
                transport.export(pages, [])
            sent = {name for call in step.call_args_list for name in call.kwargs["HANDOFF_PAGES"].split(",")}
            self.fake.export_gone = transport.export_gone
            self.fake.scans_changed, self.fake.scans_missing = transport.scans_changed, transport.scans_missing
            if page in sent:
                row["stage"] = "reserved"
            return export([entry for entry in pages if entry["page"] in sent], job_ids)

        self.fake.export = real
        cache(base, b"another scan")
        self.fake.actions.clear()
        with contextlib.redirect_stderr(io.StringIO()):
            event = self.tick()
        self.assertEqual(staged.read_bytes(), b"scan")
        self.assertIn({"code": "scan_changed", "pages": 1, "first": [base]}, event["alerts"])
        self.assertEqual((event["scans_changed"], event["scans_missing"]), (1, 0))
        others = self.exported()
        self.assertTrue(others)
        self.assertNotIn(page, others)
        self.assertTrue(page in self.state["claims"] and page in self.state["selected"])
        self.assertEqual(self.fake.released, [])
        # The job's own scan again: it goes out.
        cache(base, b"scan")
        event = self.tick()
        self.assertEqual((self.exported().count(page), event["scans_changed"]), (1, 0))

    def test_an_export_without_any_scan_gives_every_page_back(self):
        export, self.fake.export = self.fake.export, mock.Mock(side_effect=RuntimeError("stopped"))
        with self.assertRaisesRegex(RuntimeError, "stopped"):
            self.tick()
        claims = self.state["claims"].values()
        docs = sorted(claim["doc_id"] for claim in claims)
        self.fake.uncached = {claim["scan_base"] for claim in claims}
        self.fake.export, self.fake.waiting = export, []
        self.looks_for_scans_again()
        event = self.tick()
        self.assertEqual((sorted(self.fake.released), self.state["claims"], self.exported()), (docs, {}, []))
        self.assertEqual(event["scans_missing"], len(docs))
        self.assertFalse([a for a in self.fake.actions if a[0] == "submit" and a[1]])

    def test_a_prepared_page_the_export_passed_over_stops_the_tick(self):
        # Its journal would count as backlog for good, so an operator is told. It keeps its claim, and
        # a page passed over with no journal is given back first.
        self.tick()
        row = next(row for row in self.fake.rows if row["plan"] == self.config["plan"])
        page = row["job"]["message"]["page"]
        row["stage"] = "prepared"
        self.fake.jobs.pop(row["job"]["id"], None)
        self.fake.export = lambda pages, job_ids=(): {}
        self.assertFalse([a for a in self.fake.actions if a[0] == "release"])
        with contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaisesRegex(ValueError, f"passed over {page}.*prepared journal"):
            self.tick()
        self.assertIn(page, self.state["claims"])
        released = [a for a in self.fake.actions if a[0] == "release"]
        self.assertEqual(len(released), 1)
        self.assertNotIn(page, str(released))

    def test_a_refill_first_tick_that_met_the_sync_lock_collects_briefly(self):
        # BOINC is short of work and the claim got none, so the next claim should come soon.
        self.tick()
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"
        base = copy.deepcopy(self.state), copy.deepcopy(self.fake.jobs), copy.deepcopy(self.fake.rows)
        claim, budgets = self.fake.claim, []

        def collect_batch(pairs, budget_seconds=None):
            if pairs:  # the call before the refill has none
                budgets.append(budget_seconds)
            for job_id, spool in pairs:
                self.fake.collect(job_id, spool)
            return pairs

        self.fake.collect_batch = collect_batch
        short = batch.SYNC_BUSY_COLLECT_SECONDS
        for busy, asked, expected in ((True, 1800, short), (True, 60, 60), (True, None, None),
                                      (False, 1800, 1800)):
            with self.subTest(busy=busy, asked=asked):
                self.state, self.fake.jobs, self.fake.rows = copy.deepcopy(base)
                self.fake.sync_lock_busy = busy
                self.fake.claim = (lambda count: []) if busy else claim
                budgets.clear()
                event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW,
                                   server_status=status_xml(ocr_unsent=0), refill_first_under=6,
                                   collect_budget_secs=asked, backlog_refill_when_empty=True)
                self.assertIs(event["refill_first"], True)
                self.assertEqual(budgets, [expected])

    def test_more_claims_than_asked_for_is_refused(self):
        self.fake.claim = lambda count: [message(n) for n in range(1, 10)]
        with self.assertRaisesRegex(ValueError, "more pages than asked"):
            self.tick()

    def test_queue_config_validation(self):
        directory = Path(tempfile.mkdtemp(prefix="queue-config-"))
        try:
            path = directory / "config.json"
            good = queue_config()
            del good["pages"]
            path.write_text(json.dumps(good))
            loaded = batch.load_config(path)
            self.assertEqual((loaded["source"], loaded["pages"]), ("queue", []))
            for change in ({"claim_queues": ["ocr-deadletter"]}, {"claim_queues": []},
                           {"claim_queues": ["ocr-bulk", "ocr-bulk"]}, {"lease_hours": 169},
                           {"lease_hours": 0}, {"batch": "test_batch"}, {"pages": [message(1)]},
                           {"source": "other"}, {"claim_languages": []},
                           {"claim_languages": ["en"]}, {"claim_languages": ["eng", "eng"]},
                           {"claim_languages": "eng"}):
                with self.subTest(change=change):
                    path.write_text(json.dumps({**good, **change}))
                    with self.assertRaises((ValueError, KeyError)):
                        batch.load_config(path)
            path.write_text(json.dumps({**good, "claim_languages": ["eng"]}))
            self.assertEqual(batch.load_config(path)["claim_languages"], ["eng"])
            missing = {k: v for k, v in good.items() if k != "lease_hours"}
            path.write_text(json.dumps(missing))
            with self.assertRaises(ValueError):
                batch.load_config(path)
            # Offline: the plan names its source and takes nothing from the queue.
            path.write_text(json.dumps(good))
            out = io.StringIO()
            with patch.object(batch.subprocess, "run", side_effect=AssertionError("offline")), \
                    contextlib.redirect_stdout(out):
                self.assertEqual(batch.main(["--config", str(path), "--state-dir", str(directory)]), 0)
            event = json.loads(out.getvalue())
            self.assertEqual((event["source"], event["allocated_pages"]), ("queue", 0))
        finally:
            for file in directory.iterdir():
                file.unlink()
            directory.rmdir()


def iso(seconds):
    """Unix seconds as claim pull writes a time."""
    import datetime
    return datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def leased(number, claimed, until):
    """A claim summary entry whose lease ran from `claimed` to `until` (Unix seconds)."""
    return {**message(number), "claimed_at": iso(claimed), "lease_until": iso(until)}


class RenewFake(QueueFake):
    """The renew step (#2146): what it was asked, and its summary. `lost` names doc ids whose
    lease is gone; `fail` makes the step raise."""

    def __init__(self, waiting):
        super().__init__(waiting)
        self.renewals = []
        self.lock_waits = []
        self.lost = {}
        self.fail = None
        # What the step reports as claimed_at for a claim sent without one (a claim recorded
        # before claimed_at existed): the claim file's own.
        self.file_claimed_at = "2026-11-24T10:00:00.000000Z"

    def renew(self, claims, lock_wait_secs=None):
        self.lock_waits.append(lock_wait_secs)
        self.actions.append(("renew", len(claims)))
        self.renewals.append(list(claims))
        if self.fail:
            raise self.fail
        return {"schema_version": 1, "nonce": "n",
                "renewed": [{"doc_id": doc, "message_sha256": sha, "claimed_at": at or self.file_claimed_at,
                             "lease_until": iso(NOW + 36 * 3600)}
                            for doc, sha, at in claims if doc not in self.lost],
                "lost": [{"doc_id": doc, "message_sha256": sha, "why": self.lost[doc]}
                         for doc, sha, _ in claims if doc in self.lost],
                "failed": []}


class RetireFake(QueueFake):
    """The retire-settled step (stale-claim design, 13 Dec 2026): what it was asked, and its
    summary. `refuse` names doc ids the step refuses; `reread_refuse` names doc ids whose
    re-read it refuses (the claim is another one); `fail` makes the step raise."""

    def __init__(self, waiting):
        super().__init__(waiting)
        self.retirements = []
        self.rereads = []
        self.refuse = set()
        self.reread_refuse = set()
        self.why = None
        self.settled = []
        self.settle_refuse = set()
        self.fail = None
        self.lock_waits = []

    def retire_settled(self, claims, confirm, rereads=(), settled=(), lock_wait_secs=None):
        self.lock_waits.append(lock_wait_secs)
        self.actions.append(("retire-settled", len(claims), confirm))
        if claims:
            self.retirements.append((list(claims), confirm))
        if rereads:
            self.rereads.append(list(rereads))
        if settled:
            self.settled.append(list(settled))
        if self.fail:
            raise self.fail
        done = "retired" if confirm else "retirable"
        retired = {doc for doc, _, _ in claims if doc not in self.refuse} if confirm else set()
        return {"schema_version": 1, "nonce": "n", "confirm": confirm,
                "settled": [{"doc_id": doc, "message_sha256": sha, "job": job, "done": done}
                            for doc, sha, job in claims if doc not in self.refuse],
                "refused": [{"doc_id": doc, "message_sha256": sha, "job": job, "why": self.why or f"{doc} was queued again before its import: the newer "
                                                          "message may be another attempt"}
                            for doc, sha, job in claims if doc in self.refuse],
                "rereads": [{"doc_id": doc, "message_sha256": sha, "claimed_at": at, "job": job,
                             **({"done": "deleted"} if doc in retired and doc not in self.reread_refuse
                                and (doc, sha) not in self.reread_refuse
                                else {"why": self.why or f"the claim for {doc} is another claim"})}
                            for doc, sha, at, job in rereads],
                "settled_claims": [{"doc_id": doc, "message_sha256": sha, "claimed_at": at, "job": job,
                                    **({"why": "the ledger has no outcome"} if doc in self.settle_refuse
                                       else {"done": "deleted"})}
                                   for doc, sha, at, job in settled]}


class RetireSettledTests(unittest.TestCase):
    """Stale-claim design (13 Dec 2026): a published page's claim is retired once its import
    settled it, so the page's newer message is taken as new work, not a conflict."""

    def setUp(self):
        self.config = queue_config()
        self.state = {}
        self.fake = RetireFake([])
        self.page = message(1)["page"]
        self.journals = {self.page: record(self.page, 1, "published")}

    def feed(self, mode):
        if mode is not None:
            self.config["retire_settled"] = mode
        return batch.QueueFeed(self.config, self.state, self.fake, lambda: None)

    def newer(self):
        item = leased(1, NOW - 60, NOW + 3600)
        item["message_sha256"] = "e" * 64
        return item

    def test_a_claim_without_a_message_id_for_a_held_page_still_stops(self):
        # Nothing says whether it is the held attempt or another; the others are kept first.
        feed = self.feed(None)
        feed.record([message(1)], 1, now=NOW)
        unnamed = {**message(1), "message_sha256": None}
        with self.assertRaisesRegex(ValueError, "different message"):
            feed.record([unnamed, message(2)], 2, self.journals, now=NOW)
        self.assertIn(message(2)["page"], self.state["claims"])

    def test_a_held_claim_without_a_message_id_still_stops(self):
        feed = self.feed(None)
        feed.record([{**message(1), "message_sha256": None}], 1, now=NOW)
        with self.assertRaisesRegex(ValueError, "different message"):
            feed.record([self.newer(), message(2)], 2, self.journals, now=NOW)
        self.assertIn(message(2)["page"], self.state["claims"])

    def test_a_storage_error_is_reported_not_passed_over_as_a_refusal(self):
        for refuse in ("refuse", "reread_refuse"):
            with self.subTest(refuse):
                self.setUp()
                feed = self.feed("confirm")
                feed.record([message(1)], 1, now=NOW)
                setattr(self.fake, refuse, {message(1)["doc_id"]})
                self.fake.why = "error sending request"
                with self.assertRaisesRegex(RuntimeError, "retire-settled failed for 1 pages: error sending"), \
                        contextlib.redirect_stderr(io.StringIO()):
                    feed.record([self.newer(), message(2)], 2, self.journals, now=NOW)
                self.assertIn(message(2)["page"], self.state["claims"])

    def test_a_retired_claims_unreadable_receipt_is_reported(self):
        # The re-read's own refusal is a normal one: the error is in the claim's entry.
        feed = self.feed("confirm")
        feed.record([message(1)], 1, now=NOW)
        feed.retire_sweep(self.journals, NOW)
        real = self.fake.retire_settled

        def unreadable(*args, **kwargs):
            summary = real(*args, **kwargs)
            for entry in summary["settled"]:
                summary["refused"].append({**entry, "why": "error sending request"})
                del summary["refused"][-1]["done"]
            summary["settled"] = []
            for entry in summary["rereads"]:
                entry.pop("done", None)
                entry["why"] = "its page's claim isn't retired in this run"
            return summary

        self.fake.retire_settled = unreadable
        with self.assertRaisesRegex(RuntimeError, "error sending"), contextlib.redirect_stderr(io.StringIO()):
            feed.record([self.newer(), message(2)], 2, self.journals, now=NOW)
        self.assertIn(message(2)["page"], self.state["claims"])

    def test_every_normal_refusal_is_a_verdict_not_a_failure(self):
        doc = message(1)["doc_id"]
        for why in (f"the ledger's latest reservation for {doc} is not this message's",
                    f"the claim for {doc} has ended", "its page's claim isn't retired in this run"):
            with self.subTest(why):
                self.assertEqual(batch.retire_failures([{"why": why}]), [])
        self.assertEqual(len(batch.retire_failures([{"why": f"the claim for {doc} has an invalid queued_at"}])), 1)

    def test_a_page_waiting_for_its_own_message_is_not_staged_or_counted_as_backlog(self):
        feed = self.feed(None)
        feed.record([message(1)], 1, now=NOW)
        claim = self.state["claims"][self.page]
        claim["scan"] = None
        with skips_conflicts():
            feed.record([self.newer()], 1, {}, now=NOW)
        pushes = []
        self.fake.push_pages = lambda scans: pushes.append(scans) or ({}, [], {})
        feed.fill(0, {self.page: NOW}, {}, NOW)
        self.assertEqual(pushes, [])
        self.assertNotIn("release", claim)
        # Selected before its export was interrupted: it can't be exported, so it isn't missing work.
        self.assertEqual(batch.retained_backlog(self.config, [], {}, {self.page: NOW}, set()), (0, []))
        # One found cut short before the newer message came isn't dead-lettered by the old id.
        claim["source_truncated"] = "short"
        feed.retry_truncated(NOW)
        self.assertIn(self.page, self.state["claims"])

    def test_a_page_with_a_newer_claim_file_waits_for_its_own_message(self):
        feed = self.feed(None)
        feed.record([message(1)], 1, now=NOW)
        self.state["claims"][self.page]["scan"] = "/scans/keep/a.jp2"
        with skips_conflicts():
            feed.record([self.newer()], 1, {}, now=NOW)
        feed.restore()
        self.assertTrue(self.config["pages"][0]["other_message"])
        feed.record([message(1)], 1, {}, now=NOW)
        feed.restore()
        self.assertNotIn("other_message", self.config["pages"][0])

    def test_a_conflict_counts_for_health_once_it_has_lasted_a_day(self):
        feed = self.feed(None)
        feed.record([message(1)], 1, now=NOW)
        day = batch.CLAIM_CONFLICT_ALERT_SECS
        for at, count in ((NOW, 0), (NOW + day - 1, 0), (NOW + 4 * day, 1), (NOW + 8 * day, 1)):
            with skips_conflicts():
                feed.record([self.newer()], 1, self.journals, now=at)
            self.assertEqual(batch.lasting_claim_conflicts(self.state, at, 96), count)
        # The message is hidden for its 96-hour lease: still unsettled, so still counted.
        self.assertEqual(batch.lasting_claim_conflicts(self.state, NOW + 12 * day, 96), 1)
        self.assertEqual(batch.lasting_claim_conflicts(self.state, NOW + 13 * day, 96), 0)
        feed.record([message(2)], 1, now=NOW + 48 * day)
        self.assertNotIn("claim_conflicts", self.state)

    def test_off_by_default_a_newer_message_is_still_a_conflict(self):
        feed = self.feed(None)
        feed.record([message(1)], 1, now=NOW)
        with skips_conflicts():
            feed.record([self.newer()], 1, self.journals, now=NOW)
        feed.retire_sweep(self.journals, NOW)
        self.assertEqual(self.fake.retirements, [])

    def test_a_dry_run_asks_without_confirming_and_keeps_the_conflict(self):
        feed = self.feed("dry-run")
        feed.record([message(1)], 1, now=NOW)
        with skips_conflicts():
            feed.record([self.newer()], 1, self.journals, now=NOW)
        self.assertEqual(self.fake.retirements,
                         [([(message(1)["doc_id"], message(1)["message_sha256"], "1".zfill(64))], False)])
        self.assertEqual(self.state["claims"][self.page]["message"], message(1)["message_sha256"])
        self.assertNotIn("retired_claims", self.state)
        # The sweep doesn't ask again within a day.
        feed.retire_sweep(self.journals, NOW + 60)
        self.assertEqual(len(self.fake.retirements), 1)
        feed.retire_sweep(self.journals, NOW + batch.RETIRE_RECHECK_SECS)
        self.assertEqual(len(self.fake.retirements), 2)

    def assert_settled_reread(self):
        # The plan keeps its claim and journal; the step was asked to settle the newer message
        # as that very claim (sha256 and claimed_at), with the old claim it retires.
        self.assertEqual(self.state["claims"][self.page]["message"], message(1)["message_sha256"])
        self.assertEqual(self.fake.rereads[-1],
                         [(message(1)["doc_id"], "e" * 64, self.newer()["claimed_at"], "1".zfill(64))])
        self.assertEqual(self.fake.retirements[-1],
                         ([(message(1)["doc_id"], message(1)["message_sha256"], "1".zfill(64))], True))
        self.assertFalse([a for a in self.fake.actions if a[0] == "export"])

    def test_a_confirmed_retirement_settles_the_newer_message_as_done(self):
        feed = self.feed("confirm")
        feed.record([message(1)], 1, now=NOW)
        feed.record([self.newer()], 1, self.journals, now=NOW)
        self.assert_settled_reread()

    def test_the_sweep_retires_ahead_and_the_newer_message_is_still_checked_by_the_step(self):
        feed = self.feed("confirm")
        feed.record([message(1)], 1, now=NOW)
        feed.retire_sweep(self.journals, NOW)
        self.assertEqual(self.state["claims"][self.page]["retired"], "1".zfill(64))
        feed.retire_sweep(self.journals, NOW)
        self.assertEqual(len(self.fake.retirements), 1)
        feed.record([self.newer()], 1, self.journals, now=NOW)
        self.assertEqual(len(self.fake.retirements), 2)
        self.assert_settled_reread()

    def test_a_reread_the_step_refuses_stays_a_conflict(self):
        # Claimed again since (another claimed_at): the step neither records nor deletes it.
        feed = self.feed("confirm")
        feed.record([message(1)], 1, now=NOW)
        self.fake.reread_refuse = {message(1)["doc_id"]}
        with skips_conflicts():
            feed.record([self.newer()], 1, self.journals, now=NOW)
        self.assertEqual(len(self.fake.rereads), 1)

    def test_two_rereads_of_one_page_each_keep_their_own_result(self):
        # The step deletes one and refuses the other: the refused one is still a conflict.
        feed = self.feed("confirm")
        feed.record([message(1)], 1, now=NOW)
        first, second = self.newer(), leased(1, NOW - 30, NOW + 3600)
        second["message_sha256"] = "f" * 64
        self.fake.reread_refuse = {(message(1)["doc_id"], "e" * 64)}
        with skips_conflicts():
            feed.record([first, second], 2, self.journals, now=NOW)
        self.assertEqual(len(self.fake.rereads[-1]), 2)

    def test_a_settled_reread_ends_the_pages_conflict(self):
        feed = self.feed("confirm")
        feed.record([message(1)], 1, now=NOW)
        with skips_conflicts():
            feed.record([self.newer()], 1, {}, now=NOW)
        self.assertIn(self.page, self.state["claim_conflicts"])
        feed.record([self.newer()], 1, self.journals, now=NOW)
        self.assertNotIn("claim_conflicts", self.state)

    def test_a_reread_without_claimed_at_is_not_settled(self):
        feed = self.feed("confirm")
        feed.record([message(1)], 1, now=NOW)
        item = message(1)
        item["message_sha256"] = "e" * 64
        with skips_conflicts():
            feed.record([item], 1, self.journals, now=NOW)
        self.assertEqual(self.fake.rereads, [])

    def test_a_retired_claim_in_dry_run_mode_is_asked_again_and_stays_a_conflict(self):
        feed = self.feed("confirm")
        feed.record([message(1)], 1, now=NOW)
        feed.retire_sweep(self.journals, NOW)
        feed = self.feed("dry-run")
        with skips_conflicts():
            feed.record([self.newer()], 1, self.journals, now=NOW)
        self.assertEqual(self.fake.retirements[-1][1], False)
        self.assertEqual(self.fake.rereads, [])

    def test_a_refused_retirement_stays_a_conflict(self):
        feed = self.feed("confirm")
        feed.record([message(1)], 1, now=NOW)
        self.fake.refuse = {message(1)["doc_id"]}
        with skips_conflicts():
            feed.record([self.newer()], 1, self.journals, now=NOW)
        self.assertEqual(self.state["claims"][self.page]["message"], message(1)["message_sha256"])

    def test_an_unpublished_journal_is_not_asked_about(self):
        feed = self.feed("confirm")
        feed.record([message(1)], 1, now=NOW)
        feed.retire_sweep({self.page: record(self.page, 1, "submitted")}, NOW)
        self.assertEqual(self.fake.retirements, [])

    def test_a_failed_sweep_is_logged_and_does_not_fail_the_tick(self):
        feed = self.feed("confirm")
        feed.record([message(1)], 1, now=NOW)
        self.fake.fail = RuntimeError("step failed")
        feed.retire_sweep(self.journals, NOW)
        self.assertNotIn("retired", self.state["claims"][self.page])

    def archived(self):
        return {**record(self.page, 1, "reserved"), "archived_run": "0581"}

    def test_an_archived_runs_claim_has_its_message_deleted_not_left_to_lapse(self):
        # The source of the 13 Dec conflicts: an own journal settled as an archived run stops
        # renewing; its claim's message must be deleted, not left for another plan to claim.
        feed = self.feed("confirm")
        feed.record([leased(1, NOW - 60, NOW + 3600)], 1, now=NOW)
        journals = {self.page: self.archived()}
        feed.retire_sweep(journals, NOW)
        self.assertEqual(self.fake.retirements, [])  # not published: retire_sweep leaves it
        feed.settle_claims(journals, {}, NOW)
        self.assertEqual(self.fake.settled, [[(message(1)["doc_id"], message(1)["message_sha256"],
                                               iso(NOW - 60), "1".zfill(64))]])
        self.assertEqual(self.fake.lock_waits, [batch.CLEANUP_LOCK_WAIT_SECS])
        claim = self.state["claims"][self.page]
        self.assertEqual((claim["settled_claim"], claim["lease_lost"]["why"]), ("1".zfill(64), "settled_claim"))
        # Done: never asked again, and never renewed.
        feed.settle_claims(journals, {}, NOW + batch.RETIRE_RECHECK_SECS)
        self.assertEqual(len(self.fake.settled), 1)

    def test_a_claim_settled_elsewhere_has_its_message_deleted_and_is_dropped(self):
        feed = self.feed("confirm")
        feed.record([leased(1, NOW - 60, NOW + 3600)], 1, now=NOW)
        conflicts = {self.page: {"plans": ["native-feed-9"], "own": None, "settled_elsewhere": True,
                                 "settled_by": "9".zfill(64)}}
        selected = {self.page: NOW - 60, "other": NOW}
        feed.settle_claims({}, conflicts, NOW, selected)
        self.assertEqual(self.fake.settled[-1][0][3], "9".zfill(64))
        self.assertNotIn(self.page, self.state["claims"])
        self.assertEqual(selected, {"other": NOW})

    def test_settling_a_claim_needs_confirm_and_a_settled_journal(self):
        conflicts = {self.page: {"plans": ["x"], "own": None, "settled_elsewhere": True, "settled_by": "9" * 64}}
        for mode in (None, "dry-run"):
            with self.subTest(mode=mode):
                self.setUp()
                feed = self.feed(mode)
                feed.record([leased(1, NOW - 60, NOW + 3600)], 1, now=NOW)
                feed.settle_claims({self.page: self.archived()}, {}, NOW)
                feed.settle_claims({}, conflicts, NOW)
                self.assertEqual(self.fake.settled, [])
                self.assertNotIn("lease_lost", self.state["claims"][self.page])
        self.setUp()
        feed = self.feed("confirm")
        feed.record([leased(1, NOW - 60, NOW + 3600)], 1, now=NOW)
        # A disputed conflict, a stood-down page, or an own journal not archived: not asked.
        for journals, entry in (({}, {**conflicts[self.page], "settled_elsewhere": False}),
                                ({}, {**conflicts[self.page], "stood_down": True}),
                                ({self.page: record(self.page, 1, "reserved")}, None)):
            feed.settle_claims(journals, {self.page: entry} if entry else {}, NOW)
        self.assertEqual(self.fake.settled, [])
        # A claim recorded without claimed_at can't be checked as that claim: not asked.
        self.setUp()
        feed = self.feed("confirm")
        feed.record([message(1)], 1, now=NOW)
        feed.settle_claims({self.page: self.archived()}, {}, NOW)
        self.assertEqual(self.fake.settled, [])

    def test_a_refused_or_failed_settlement_keeps_the_claim_and_is_rechecked_later(self):
        feed = self.feed("confirm")
        feed.record([leased(1, NOW - 60, NOW + 3600)], 1, now=NOW)
        journals = {self.page: self.archived()}
        self.fake.settle_refuse = {message(1)["doc_id"]}
        feed.settle_claims(journals, {}, NOW)
        self.assertNotIn("lease_lost", self.state["claims"][self.page])
        feed.settle_claims(journals, {}, NOW + 60)
        self.assertEqual(len(self.fake.settled), 1)
        self.fake.settle_refuse, self.fake.fail = set(), RuntimeError("step failed")
        with contextlib.redirect_stderr(io.StringIO()):
            feed.settle_claims(journals, {}, NOW + batch.RETIRE_RECHECK_SECS)
        self.assertNotIn("lease_lost", self.state["claims"][self.page])
        self.fake.fail = None
        feed.settle_claims(journals, {}, NOW + batch.RETIRE_RECHECK_SECS)
        self.assertIn("lease_lost", self.state["claims"][self.page])

    def test_the_config_mode_is_checked(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            good = {k: v for k, v in self.config.items() if k != "pages"}
            for mode in ("off", "dry-run", "confirm"):
                path.write_text(json.dumps({**good, "retire_settled": mode}))
                self.assertEqual(batch.load_config(path)["retire_settled"], mode)
            path.write_text(json.dumps({**good, "retire_settled": "yes"}))
            with self.assertRaisesRegex(ValueError, "retire_settled"):
                batch.load_config(path)


class ClaimLeaseRenewalTests(unittest.TestCase):
    """#2146: a plan renews, each tick, the leases of the claims it still holds, so a held
    page never comes back to the queue for another plan to claim."""

    HOUR = 3600

    def setUp(self):
        self.config = queue_config()
        self.config["lease_hours"] = 36
        self.state = {}
        self.fake = RenewFake([])
        self.feed = batch.QueueFeed(self.config, self.state, self.fake, lambda: None)
        # A failed renewal's retry time is read from the clock.
        clock = patch.object(batch.time, "time", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def claim(self, items):
        self.feed.record(items, len(items), now=NOW)

    def doc(self, number):
        return message(number)["doc_id"]

    def page(self, number):
        return message(number)["page"]

    def test_the_claim_of_a_rebuilt_archived_failed_job_is_renewed(self):
        # #2725: settled, but its message has no outcome, so it must not come back every lease. The
        # claim of an archived published run lapses, and the message is then deleted.
        self.claim([leased(n, NOW - 20 * self.HOUR, NOW + 16 * self.HOUR) for n in (1, 2)])
        self.feed.renew_held({self.page(1): {**record(self.page(1), 1), "archived_failed": "0001"},
                              self.page(2): {**record(self.page(2), 2), "archived_run": "0001"}}, NOW)
        self.assertEqual([[doc for doc, _, _ in step] for step in self.fake.renewals], [[self.doc(1)]])

    def test_a_failed_jobs_claim_is_renewed_until_its_dead_letter_went(self):
        # #1698: a dead letter that failed is tried again later, and needs the claim still held.
        self.claim([leased(1, NOW - 35 * self.HOUR, NOW + self.HOUR)])
        failed = record(self.page(1), 1, "failed")
        self.state["dead_lettered"] = {failed["job"]["id"]: int(NOW)}
        self.feed.renew_held({self.page(1): failed}, NOW)
        self.assertEqual(self.fake.renewals, [])
        self.state["dead_lettered"] = {}
        self.feed.renew_held({self.page(1): failed}, NOW)
        self.assertEqual([[doc for doc, _, _ in step] for step in self.fake.renewals], [[self.doc(1)]])
        self.assertEqual(self.state["claims"][self.page(1)]["lease_until"], NOW + 36 * self.HOUR)

    def test_a_deadline_retrys_claim_is_renewed_until_its_job_is_exported(self):
        # #1698: its scan may be missing past the lease, and its journal is the dead-lettered one.
        self.claim([leased(1, NOW - 20 * self.HOUR, NOW + 16 * self.HOUR)])
        failed = record(self.page(1), 1, "failed")
        self.state["dead_lettered"] = {failed["job"]["id"]: int(NOW)}
        claim = self.state["claims"][self.page(1)]
        for changes, renewed in (({}, 0), ({"supersedes": "f" * 64}, 0),
                                 ({"supersedes": failed["job"]["id"], "export_truncated": "cut"}, 0),
                                 ({"supersedes": failed["job"]["id"]}, 1)):
            with self.subTest(changes):
                claim.pop("supersedes", None)
                claim.pop("export_truncated", None)
                claim.update(changes)
                self.feed.renew_held({self.page(1): failed}, NOW)
                self.assertEqual(len(self.fake.renewals), renewed)

    def test_a_held_unsettled_claim_past_half_its_lease_is_renewed_and_a_settled_one_is_not(self):
        hour = self.HOUR
        self.claim([
            leased(1, NOW - 20 * hour, NOW + 16 * hour),  # past half, exported: renewed
            leased(2, NOW - 20 * hour, NOW + 16 * hour),  # past half, published: settled
            leased(3, NOW - 1 * hour, NOW + 35 * hour),   # held, but its lease is young
            leased(4, NOW - 30 * hour, NOW + 6 * hour),   # past half, no journal yet (its scan)
            leased(5, NOW - 20 * hour, NOW + 16 * hour),  # failed for good, dead-lettered: settled
        ])
        claim = self.state["claims"][self.page(1)]
        self.assertEqual((claim["lease_from"], claim["lease_until"]), (NOW - 20 * hour, NOW + 16 * hour))
        self.assertEqual(claim["claimed_at"], iso(NOW - 20 * hour))
        journals = {self.page(1): record(self.page(1), 1, "submitted"),
                    self.page(2): record(self.page(2), 2, "published"),
                    self.page(3): record(self.page(3), 3, "reserved"),
                    self.page(5): record(self.page(5), 5, "failed")}
        self.state["dead_lettered"] = {journals[self.page(5)]["job"]["id"]: int(NOW)}
        self.feed.renew_held(journals, NOW)
        # The one whose lease ends first goes first; each names its claim by message and claimed_at.
        self.assertEqual(self.fake.renewals, [[
            (self.doc(4), message(4)["message_sha256"], iso(NOW - 30 * hour)),
            (self.doc(1), message(1)["message_sha256"], iso(NOW - 20 * hour)),
        ]])
        for number in (1, 4):
            claim = self.state["claims"][self.page(number)]
            self.assertEqual((claim["lease_from"], claim["lease_until"]), (NOW, NOW + 36 * hour))
        # Renewed, not due again until half the new lease has gone.
        self.feed.renew_held(journals, NOW + 16 * hour)
        self.assertEqual(len(self.fake.renewals), 1)
        self.feed.renew_held(journals, NOW + 19 * hour)
        self.assertEqual([doc for doc, _, _ in self.fake.renewals[-1]], [self.doc(3), self.doc(1), self.doc(4)])

    def test_a_claim_recorded_without_its_lease_is_due(self):
        # Claimed before the summary gave claimed_at (an older image): renewed by its message alone.
        self.claim([message(1)])
        claim = self.state["claims"][self.page(1)]
        self.assertNotIn("claimed_at", claim)
        claim.pop("lease_from")
        claim.pop("lease_until")
        self.feed.renew_held({}, NOW)
        self.assertEqual(self.fake.renewals, [[(self.doc(1), message(1)["message_sha256"], None)]])

    def held_due(self, count):
        self.claim([leased(n, NOW - 20 * self.HOUR, NOW + 16 * self.HOUR) for n in range(1, count + 1)])

    def test_a_renewal_gives_the_lock_up_soon_unless_a_lease_is_near_its_end(self):
        # 30 Dec 2026: a renewal waited 343 s at the gate, and the refill's steps behind it.
        hour, short = 3600, batch.RENEW_LOCK_WAIT_SECS
        quarter = int(self.config["lease_hours"]) * hour // 4
        for left, wait in ((quarter + 60, short), (quarter - 60, None), (-60, None)):
            with self.subTest(left=left):
                self.setUp()
                self.feed.record([leased(1, NOW + left - 4 * quarter, NOW + left)], 1, now=NOW)
                self.feed.renew_held({}, NOW)
                self.assertEqual(self.fake.lock_waits, [wait])
        # One claim near its end is enough for the whole step.
        self.setUp()
        self.feed.record([leased(1, NOW - 3 * quarter + 60, NOW + quarter + 60),
                          leased(2, NOW - 3 * quarter - 60, NOW + quarter - 60)], 2, now=NOW)
        self.feed.renew_held({}, NOW)
        self.assertEqual((len(self.fake.renewals[0]), self.fake.lock_waits), (2, [None]))
        # The clock counts, not the tick's start: earlier steps may have waited long.
        self.setUp()
        self.feed.record([leased(1, NOW + 60 - 3 * quarter, NOW + quarter + 60)], 1, now=NOW)
        with patch.object(batch.time, "time", return_value=NOW + 120):
            self.feed.renew_held({}, NOW)
        self.assertEqual(self.fake.lock_waits, [None])
        # A quarter of a one-hour lease doesn't cover the retry's delay and the next ticks.
        self.setUp()
        self.feed.config["lease_hours"] = 1
        self.feed.record([leased(1, NOW - 2640, NOW + 960)], 1, now=NOW)
        self.feed.renew_held({}, NOW)
        self.assertEqual(self.fake.lock_waits, [None])
        # Nor does a quarter of six hours for a plan that ticks every three.
        for since, wait in ((3 * hour, None), (1800, short)):
            self.setUp()
            self.feed.config["lease_hours"] = 6
            self.feed.record([leased(1, NOW - 12000, NOW + 9600)], 1, now=NOW)
            self.state["renew_tick_at"] = NOW - since
            self.feed.renew_held({}, NOW)
            self.assertEqual(self.fake.lock_waits, [wait])
        cfg = {**self.config, "step_command": ["ssh", "boinc.example", "--"]}
        transport = batch.Transport(cfg, Path("."), step_lock_wait_secs=1200, onprem_handoff=("claim",))
        sent = []
        with patch.object(transport, "run", side_effect=lambda argv, *_, **__: sent.append(argv)), \
                patch.object(transport, "blob", side_effect=ValueError("no summary")):
            for wait, asked in ((short, str(short)), (None, "1200")):
                with self.assertRaises(ValueError):
                    transport.renew([("a_b", "c" * 64, None)], lock_wait_secs=wait)
                self.assertEqual(sent[-1][sent[-1].index("--lock-wait-secs") + 1], asked)

    def test_a_tick_asks_no_further_renewals_that_can_wait_once_the_lock_stayed_held(self):
        size, quarter = batch.RENEW_BATCH, int(self.config["lease_hours"]) * 900
        for left, error, steps in ((quarter + 900, batch.StepLockTimeout("held"), 1),
                                   (quarter + 900, RuntimeError("renew failed"), 3),
                                   (quarter - 900, batch.StepLockTimeout("held"), 3)):
            with self.subTest(left=left, error=error), \
                    patch.object(batch, "log_event"):
                self.setUp()
                self.feed.record([leased(seq, NOW + left - 4 * quarter, NOW + left)
                                  for seq in range(1, 3 * size + 1)], 3 * size, now=NOW)
                asked = []

                def renew(claims, lock_wait_secs=None):
                    asked.append(len(claims))
                    raise error

                with patch.object(self.fake, "renew", renew), \
                        patch.object(self.feed, "renew_quota", return_value=3 * size):
                    self.feed.renew_held({}, NOW)
                self.assertEqual(asked, [size] * steps)
                # Those not asked aren't marked as failed: the next tick asks for them.
                marked = sum("renew_retry_at" in claim for claim in self.feed.claims.values())
                self.assertEqual(marked, size * steps)

    def test_a_tick_renews_enough_steps_for_all_held_claims_within_their_lease(self):
        # 13 Dec 2026: one step a tick renewed 100 of about 115,000 claims and half the leases
        # lapsed. 2,500 held on 36-hour leases, one tick an hour assumed: 9 ticks a quarter-lease,
        # so 3 steps of RENEW_BATCH a tick, each hand-off call at most STEP_IDS.
        self.held_due(2500)
        self.feed.renew_held({}, NOW)
        self.assertEqual([len(r) for r in self.fake.renewals], [batch.RENEW_BATCH] * 3)
        self.assertTrue(all(len(r) <= batch.STEP_IDS for r in self.fake.renewals))
        self.assertEqual(self.state["renew_tick_at"], NOW)

    def test_a_larger_renew_batch_makes_fewer_steps(self):
        self.held_due(2500)
        self.fake.renew_batch = 500
        self.feed.renew_held({}, NOW)
        self.assertEqual([len(r) for r in self.fake.renewals], [500])  # 9 ticks a quarter-lease cover 4,500
        self.assertEqual(self.feed.renew_quota(NOW + 9 * self.HOUR), 5 * 500)

    def test_a_renew_step_fits_the_line_podman_reads(self):
        # Podman refuses an env file with a line of 64 KiB, which 500 of the longest claims pass.
        self.held_due(2500)
        self.fake.renew_batch = 500
        for claim in self.feed.claims.values():
            claim["claimed_at"] = "2026-11-25T01:02:03.456789+00:00"
            claim["message"] = "a" * 100
        self.feed.renew_held({}, NOW)
        # One step, as the quota says: the claims that don't fit wait for the next tick.
        [step] = self.fake.renewals
        self.assertTrue(300 < len(step) < 500, len(step))
        line = "HANDOFF_RENEW=" + ",".join(batch.renew_entry(*claim) for claim in step)
        self.assertLess(len(line), 65_536)

    def test_the_transport_takes_a_renew_batch_the_step_accepts(self):
        for bad in (0, 99, 501):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                batch.Transport(self.config, Path("."), renew_batch=bad)
        claims = [("sn00000001_1900-01-01_ed-1_seq-1", "a" * 64, "2026-11-25T01:02:03.456789Z")] * 101
        with self.assertRaisesRegex(ValueError, "too many claims"):
            batch.Transport(self.config, Path(".")).renew(claims)

        def step(target, name, **variables):
            sent.update(variables)
        sent = {}
        transport = batch.Transport(self.config, Path("."), renew_batch=500)
        summary = lambda name: {"schema_version": 1, "nonce": sent["RENEW_NONCE"], "renewed": [], "lost": []}
        with patch.object(transport, "step", side_effect=step), patch.object(transport, "blob", side_effect=summary):
            transport.renew((claims * 5)[:500])
        self.assertLessEqual(len(sent["HANDOFF_RENEW"]), batch.RENEW_LIST_CHARS)
        with self.assertRaisesRegex(ValueError, "too long a list"):
            transport.renew([("a" * 40, "b" * 64, "c" * 32)] * 500)

    def test_the_quota_follows_the_measured_tick_interval(self):
        self.held_due(2500)
        self.assertEqual(self.feed.renew_quota(NOW), 3 * batch.RENEW_BATCH)
        # Ticks ten minutes apart: 54 a quarter-lease, one step each covers 5,400 claims.
        self.assertEqual(self.feed.renew_quota(NOW + 600), batch.RENEW_BATCH)
        # Ticks three hours apart: 3 a quarter-lease, 9 steps.
        self.assertEqual(self.feed.renew_quota(NOW + 600 + 3 * self.HOUR), 9 * batch.RENEW_BATCH)

    def test_the_quota_is_bounded(self):
        self.assertEqual(self.feed.renew_quota(NOW), batch.RENEW_BATCH)  # nothing held: one step
        self.held_due(30)
        self.state["renew_tick_at"] = NOW - 10 * 24 * self.HOUR  # a long pause counts as a quarter-lease
        self.assertEqual(self.feed.renew_quota(NOW), batch.RENEW_BATCH)
        self.state["claims"].update({f"x{n}": {"message": "m"} for n in range(2 * 10 ** 6)})
        with mock.patch.object(batch, "log_event") as logged:
            quota = self.feed.renew_quota(NOW + 600)
        # Sized by the held count, past any cap, and reported as large.
        self.assertEqual(quota, 371 * batch.RENEW_BATCH)
        self.assertEqual(logged.call_args[0][0]["event"], "boinc_batch_renew_quota_large")

    def test_a_large_plan_on_short_leases_renews_every_claim_in_time(self):
        # Copilot's case: 150,000 held, 1-hour leases, a tick every 5 minutes, all due at once.
        self.config["lease_hours"] = 1
        self.state["claims"].update({f"x{n}": {"message": "m"} for n in range(150000)})
        self.state["renew_tick_at"] = NOW - 300
        with mock.patch.object(batch, "log_event"):
            quota = self.feed.renew_quota(NOW)
        ticks = (3600 // 4) // 300  # within a quarter of the lease
        self.assertGreaterEqual(quota * ticks, 150000)

    def test_every_held_claim_is_renewed_before_its_lease_ends_over_many_ticks(self):
        # 3,000 claims all due at once on 36-hour leases, a tick every 20 minutes: each is
        # renewed before its lease ends.
        self.held_due(3000)
        renewed = set()
        for tick in range(0, 16 * self.HOUR, 20 * 60):
            self.feed.renew_held({}, NOW + tick)
            renewed.update(doc for r in self.fake.renewals for doc, _, _ in r)
            if len(renewed) == 3000:
                break
        self.assertEqual(len(renewed), 3000)
        self.assertLess(tick, 16 * self.HOUR)

    def test_a_failed_step_delays_only_its_own_claims(self):
        self.held_due(2500)
        renew = self.fake.renew

        def first_fails(claims, **_):
            if not self.fake.renewals:
                self.fake.renewals.append(list(claims))
                raise RuntimeError("renew step failed")
            return renew(claims)
        self.fake.renew = first_fails
        self.feed.renew_held({}, NOW)
        self.assertEqual(len(self.fake.renewals), 3)  # the later steps still ran
        failed = [c for c in self.state["claims"].values() if "renew_retry_at" in c]
        self.assertEqual(len(failed), batch.RENEW_BATCH)

    def test_the_retry_wait_starts_when_the_renewal_fails(self):
        # The step waited 1,200 s for the hand-off lock after the tick's start.
        self.held_due(1)

        def fails(claims, **_):
            raise RuntimeError("renew step failed")
        self.fake.renew = fails
        with patch.object(batch.time, "time", return_value=NOW + 1200):
            self.feed.renew_held({}, NOW)
        retries = [c["renew_retry_at"] for c in self.state["claims"].values() if "renew_retry_at" in c]
        self.assertEqual(retries, [NOW + 1200 + batch.RENEW_RETRY_SECS])

    def test_a_legacy_claim_learns_its_claimed_at_on_its_first_renewal(self):
        # Renewed once by its message alone, then as this claim only (#2146 review): another
        # plan's later claim of the same message can't be renewed in its place.
        self.claim([message(1)])
        claim = self.state["claims"][self.page(1)]
        claim.pop("lease_from")
        claim.pop("lease_until")
        self.feed.renew_held({}, NOW)
        self.assertEqual(claim["claimed_at"], self.fake.file_claimed_at)
        self.feed.renew_held({}, NOW + 30 * self.HOUR)
        self.assertEqual(self.fake.renewals[-1], [(self.doc(1), message(1)["message_sha256"], self.fake.file_claimed_at)])

    def test_a_legacy_claim_yields_when_another_plan_holds_the_renewed_claim(self):
        # 28 Nov: a claim recorded before claimed_at, whose lease had run out, was renewed by its
        # message alone and took on another plan's later claim of the same message, so two plans
        # renewed one claim and the page stayed an ownership conflict. It yields instead.
        self.claim([message(1), message(2), message(3)])
        for number in (1, 2, 3):
            claim = self.state["claims"][self.page(number)]
            claim.pop("lease_from")
            claim.pop("lease_until")
        held = self.fake.file_claimed_at
        self.feed.sibling_claimed = {
            "queue-feed-13": {self.page(1): {(message(1)["message_sha256"], held, False)},
                              # Another claim of page 3's message (an earlier claimed_at): not this file.
                              self.page(3): {(message(3)["message_sha256"], "2026-11-20T00:00:00.000000Z", False)}},
            self.config["plan"]: {self.page(2): {(message(2)["message_sha256"], held, False)}}}
        self.feed.renew_held({}, NOW)
        claims = self.state["claims"]
        yielded = claims[self.page(1)]
        self.assertEqual(yielded["lease_lost"], {"at": NOW, "why": "claimed_elsewhere"})
        self.assertNotIn("claimed_at", yielded)
        self.assertNotIn("lease_until", yielded)
        # Its own plan's name is no other plan, and another claim of the message is no match:
        # those claims learn their claimed_at.
        for number in (2, 3):
            self.assertNotIn("lease_lost", claims[self.page(number)])
            self.assertEqual(claims[self.page(number)]["claimed_at"], held)
        # A lost claim is never renewed again.
        self.feed.renew_held({}, NOW + 30 * self.HOUR)
        self.assertEqual(sorted(doc for doc, _, _ in self.fake.renewals[-1]), [self.doc(2), self.doc(3)])

    def test_two_legacy_holders_of_one_claim_never_both_yield(self):
        # A sibling that is legacy too names no claimed_at, so it is never matched: the first to
        # renew takes the claim, and the second, seeing it held by that claimed_at, yields.
        def plan(name):
            state = {}
            feed = batch.QueueFeed(dict(self.config, plan=name), state, self.fake, lambda: None)
            feed.record([message(1)], 1, now=NOW)
            for key in ("lease_from", "lease_until"):
                state["claims"][self.page(1)].pop(key)
            return feed, state

        first, first_state = plan("native-feed-8")
        second, second_state = plan("native-feed-9")
        with tempfile.TemporaryDirectory() as root:
            dirs = {}
            for name, state in (("native-feed-8", first_state), ("native-feed-9", second_state)):
                dirs[name] = Path(root, name)
                dirs[name].mkdir()

            def siblings(own):
                for name, state in (("native-feed-8", first_state), ("native-feed-9", second_state)):
                    (dirs[name] / "state.json").write_text(json.dumps({**state, "plan": name}))
                return batch.sibling_claim_times(dirs[own], [d for n, d in dirs.items() if n != own], NOW)

            first.sibling_claimed = siblings("native-feed-8")
            first.renew_held({}, NOW)
            second.sibling_claimed = siblings("native-feed-9")
            second.renew_held({}, NOW)
        self.assertNotIn("lease_lost", first_state["claims"][self.page(1)])
        self.assertEqual(first_state["claims"][self.page(1)]["claimed_at"], self.fake.file_claimed_at)
        self.assertEqual(second_state["claims"][self.page(1)]["lease_lost"]["why"], "claimed_elsewhere")

    def test_two_legacy_holders_that_read_each_other_first_settle_on_one(self):
        # Review: plan-scoped ticks can each read the other's state before either renews, so
        # both adopt the claim. Each records it as adopted; on the next renewal the one whose
        # plan name sorts later yields, whichever renews first.
        def plan(name):
            state = {}
            feed = batch.QueueFeed(dict(self.config, plan=name), state, self.fake, lambda: None)
            feed.record([message(1)], 1, now=NOW)
            for key in ("lease_from", "lease_until"):
                state["claims"][self.page(1)].pop(key)
            return feed, state

        for order in (("native-feed-8", "native-feed-9"), ("native-feed-9", "native-feed-8")):
            with self.subTest(order=order), tempfile.TemporaryDirectory() as root:
                plans = {name: plan(name) for name in order}
                dirs = {name: Path(root, name) for name in order}

                def siblings(own):
                    for name, (_, state) in plans.items():
                        dirs[name].mkdir(exist_ok=True)
                        (dirs[name] / "state.json").write_text(json.dumps({**state, "plan": name}))
                    return batch.sibling_claim_times(dirs[own], [d for n, d in dirs.items() if n != own], NOW)

                snapshots = {name: siblings(name) for name in order}  # both read before either renews
                for name in order:
                    plans[name][0].sibling_claimed = snapshots[name]
                    plans[name][0].renew_held({}, NOW)
                for name in order:
                    claim = plans[name][1]["claims"][self.page(1)]
                    self.assertEqual((claim["claimed_at_from"], "lease_lost" in claim), ("renew", False))
                later = NOW + 30 * self.HOUR
                for name in order:
                    plans[name][0].sibling_claimed = siblings(name)
                    plans[name][0].renew_held({}, later)
                kept = {name: "lease_lost" not in plans[name][1]["claims"][self.page(1)] for name in order}
                self.assertEqual(kept, {"native-feed-8": True, "native-feed-9": False})

    def test_sibling_claim_times_leave_out_let_go_expired_and_unnamed_claims(self):
        sha = message(1)["message_sha256"]
        claims = {"live": {"message": sha, "claimed_at": "a", "lease_until": NOW + 1},
                  "expired": {"message": sha, "claimed_at": "b", "lease_until": NOW},
                  "lost": {"message": sha, "claimed_at": "c", "lease_lost": {"at": 1, "why": "ended"}},
                  "legacy": {"message": sha}}
        with tempfile.TemporaryDirectory() as root:
            own, other = Path(root, "own"), Path(root, "other")
            own.mkdir()
            other.mkdir()
            (other / "state.json").write_text(json.dumps({"plan": "queue-feed-13", "claims": claims}))
            self.assertEqual(batch.sibling_claim_times(own, [other], NOW),
                             {"queue-feed-13": {"live": {(sha, "a", False)}}})

    def test_a_claim_with_its_claimed_at_is_renewed_whatever_other_plans_hold(self):
        # Named by claimed_at, the step renews only this plan's own claim file: no yielding.
        self.claim([leased(1, NOW - 20 * self.HOUR, NOW + 16 * self.HOUR)])
        self.feed.sibling_claimed = {"queue-feed-13": {self.page(1): {(message(1)["message_sha256"],
                                                                      iso(NOW - 20 * self.HOUR), False)}}}
        self.feed.renew_held({self.page(1): record(self.page(1), 1, "submitted")}, NOW)
        claim = self.state["claims"][self.page(1)]
        self.assertNotIn("lease_lost", claim)
        self.assertEqual(claim["lease_until"], NOW + 36 * self.HOUR)

    def test_failed_renewals_back_off_so_other_claims_get_their_turn(self):
        hour = self.HOUR
        self.claim([leased(number, NOW - 20 * hour, NOW + (10 + number) * hour) for number in range(1, 5)])
        with mock.patch.object(batch, "RENEW_BATCH", 2):
            self.fake.fail = RuntimeError("handoff/renew failed")
            with mock.patch("sys.stderr", io.StringIO()):
                self.feed.renew_held({}, NOW)
            self.assertEqual([doc for doc, _, _ in self.fake.renewals[-1]], [self.doc(1), self.doc(2)])
            self.fake.fail = None
            # The two that failed wait out the back-off; the next two are tried meanwhile.
            with mock.patch("sys.stderr", io.StringIO()):
                self.feed.renew_held({}, NOW + 60)
            self.assertEqual([doc for doc, _, _ in self.fake.renewals[-1]], [self.doc(3), self.doc(4)])
            with mock.patch("sys.stderr", io.StringIO()):
                self.feed.renew_held({}, NOW + batch.RENEW_RETRY_SECS + 61)
            self.assertEqual([doc for doc, _, _ in self.fake.renewals[-1]], [self.doc(1), self.doc(2)])
        self.assertNotIn("renew_retry_at", self.state["claims"][self.page(1)])

    def test_a_lost_lease_is_marked_and_logged_and_nothing_is_deleted(self):
        hour = self.HOUR
        self.claim([leased(1, NOW - 20 * hour, NOW + 16 * hour), leased(2, NOW - 20 * hour, NOW + 16 * hour)])
        self.fake.lost = {self.doc(1): "lease_lost"}
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.feed.renew_held({}, NOW)
        lost = self.state["claims"][self.page(1)]
        self.assertEqual(lost["lease_lost"], {"at": NOW, "why": "lease_lost"})
        self.assertEqual(lost["lease_until"], NOW + 16 * hour)
        self.assertEqual(sorted(self.state["claims"]), [self.page(1), self.page(2)])
        event = json.loads(stderr.getvalue().splitlines()[-1])
        self.assertEqual((event["event"], event["renewed"], event["lost"]),
                         ("boinc_batch_claim_renew", 1, [{"page": self.page(1), "why": "lease_lost"}]))
        self.assertFalse([a for a in self.fake.actions if a[0] in ("release", "dead-letter")])
        # Not asked again; the same message claimed again later is held again.
        self.feed.renew_held({}, NOW + 30 * hour)
        self.assertEqual([doc for doc, _, _ in self.fake.renewals[-1]], [self.doc(2)])
        self.claim([leased(1, NOW + 30 * hour, NOW + 66 * hour)])
        again = self.state["claims"][self.page(1)]
        self.assertNotIn("lease_lost", again)
        self.assertEqual((again["claimed_at"], again["lease_until"]), (iso(NOW + 30 * hour), NOW + 66 * hour))

    def test_a_renew_failure_is_logged_and_does_not_fail_the_tick(self):
        hour = self.HOUR
        self.fake = RenewFake([leased(number, NOW - 20 * hour, NOW + 16 * hour) for number in range(1, 8)])
        self.fake.fail = RuntimeError("handoff/renew failed; inspect the execution privately before retrying")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW)
            # The second tick holds the first one's claims, past half their lease.
            event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW)
        self.assertIn("selected", event)
        self.assertEqual([a for a in self.fake.actions if a[0] == "renew"], [("renew", 2)])
        failures = [json.loads(line) for line in stderr.getvalue().splitlines()
                    if "boinc_batch_claim_renew_failed" in line]
        self.assertEqual(len(failures), 1)
        self.assertIn("handoff/renew failed", failures[0]["error"])
        # The claims are as they were; the two that failed wait out the back-off, so the next
        # tick renews only the two the second tick claimed, and a later one tries the two again.
        self.assertFalse([c for c in self.state["claims"].values() if "lease_lost" in c])
        self.fake.fail = None
        with contextlib.redirect_stderr(io.StringIO()):
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW + 60)
        self.assertEqual([a for a in self.fake.actions if a[0] == "renew"], [("renew", 2), ("renew", 2)])
        with contextlib.redirect_stderr(io.StringIO()):
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW + batch.RENEW_RETRY_SECS + 61)
        self.assertEqual([a for a in self.fake.actions if a[0] == "renew"][-1], ("renew", 2))
        self.assertTrue(all(self.state["claims"][self.page(number)]["lease_until"] >= NOW + 36 * hour
                            for number in (1, 2, 3, 4)))

    def test_a_tick_renews_at_most_one_step_of_claims(self):
        hour = self.HOUR
        self.claim([leased(number, NOW - 20 * hour, NOW + 16 * hour) for number in range(1, 101)])
        self.feed.record([leased(number, NOW - 20 * hour, NOW + 15 * hour) for number in range(101, 151)], 50,
                         now=NOW)
        self.feed.renew_held({}, NOW)
        (asked,) = self.fake.renewals
        self.assertEqual(len(asked), batch.RENEW_BATCH)
        # The fifty whose leases end first are among them.
        self.assertEqual({doc for doc, _, _ in asked[:50]}, {self.doc(number) for number in range(101, 151)})

    def test_rfc3339_seconds(self):
        self.assertEqual(batch.rfc3339_seconds(iso(NOW)), NOW)
        self.assertEqual(batch.rfc3339_seconds("2023-11-14T22:13:20Z"), NOW)
        self.assertAlmostEqual(batch.rfc3339_seconds("2023-11-14T22:13:20.123456789+00:00"), NOW + 0.123456,
                               places=5)
        for bad in (None, 5, "", "yesterday", "2023-11-14 22:13:20Z", "2023-13-14T22:13:20Z"):
            self.assertIsNone(batch.rfc3339_seconds(bad), bad)

    def test_the_renew_step_names_each_claim_and_reads_its_plans_summary(self):
        sent = {}

        def step(target, name, **variables):
            sent.update(target=target, name=name, **variables)

        def blob(name):
            sent["read"] = name
            return {"schema_version": 1, "nonce": sent["RENEW_NONCE"], "renewed": [], "lost": []}

        for transport, read in (
                (batch.Transport(self.config, Path(".")), "scheduler/renew.json"),
                (batch.Transport(scoped_config(), Path("."), onprem_handoff=("claim", "collect", "export"),
                                 plan_scope=True),
                 "scheduler/plans/native-feed-9/renew.json")):
            with self.subTest(read=read), patch.object(transport, "step", side_effect=step), \
                    patch.object(transport, "blob", side_effect=blob):
                transport.renew([("a_b", "c" * 64, "2026-11-25T01:02:03.456789Z"), ("d_e", "f" * 64, None)])
                self.assertEqual((sent["target"], sent["name"], sent["read"]), ("handoff", "renew", read))
                self.assertEqual(sent["HANDOFF_RENEW"],
                                 f"a_b:{'c' * 64}:2026-11-25T01:02:03.456789Z,d_e:{'f' * 64}")
                self.assertEqual(sent["CLAIM_LEASE_HOURS"], transport.config["lease_hours"])
        transport = batch.Transport(self.config, Path("."))

        def failed_step(target, name, **variables):
            sent.update(variables)
            raise RuntimeError("handoff/renew failed")

        # A failed step whose summary was written: what it renewed still comes back.
        with patch.object(transport, "step", side_effect=failed_step), \
                patch.object(transport, "blob", side_effect=blob):
            summary = transport.renew([("a_b", "c" * 64, None)])
        self.assertEqual(summary["step_failed"], "handoff/renew failed")
        # One that got no further fails as the step did.
        with patch.object(transport, "step", side_effect=failed_step), \
                patch.object(transport, "blob", side_effect=RuntimeError("missing hand-off object")), \
                self.assertRaisesRegex(RuntimeError, "handoff/renew failed"):
            transport.renew([("a_b", "c" * 64, None)])
        with patch.object(transport, "step"), \
                patch.object(transport, "blob", return_value={"schema_version": 1, "nonce": "other"}), \
                self.assertRaisesRegex(ValueError, "stale/concurrent"):
            transport.renew([("a_b", "c" * 64, None)])
        with self.assertRaises(ValueError):
            transport.renew([("a_b", "c" * 64, None)] * (batch.STEP_IDS + 1))


class BundleTests(unittest.TestCase):
    """#1059: several pages of one queue in one usnm_ocr workunit, when a plan asks for it."""

    def ids(self, n):
        return [f"{i:064x}" for i in range(1, n + 1)]

    def records(self, reasons):
        out = []
        for i, reason in enumerate(reasons, 1):
            r = record(f"sn12345678/1900-01-01/ed-1/seq-{i}", i)
            r["job"]["message"]["reason"] = reason
            out.append(r)
        return out

    def test_config_knob_is_optional_bounded_and_needs_an_app_version(self):
        directory = Path(tempfile.mkdtemp())
        try:
            path = directory / "config.json"
            base = queue_config()
            del base["pages"]
            path.write_text(json.dumps(base))
            plain = batch.load_config(path)
            self.assertNotIn("pages_per_unit", plain)
            good = dict(base, pages_per_unit={"ocr-bulk": 10, "ocr-priority": 1},
                        bundle_app_version=106)
            path.write_text(json.dumps(good))
            loaded = batch.load_config(path)
            self.assertNotEqual(batch.digest(loaded), batch.digest(plain))
            for bad in ({"ocr-bulk": 33}, {"ocr-bulk": 0}, {"elsewhere": 2}, {}, [10]):
                path.write_text(json.dumps(dict(good, pages_per_unit=bad)))
                with self.assertRaises(ValueError):
                    batch.load_config(path)
            missing = dict(good)
            del missing["bundle_app_version"]
            path.write_text(json.dumps(missing))
            with self.assertRaisesRegex(ValueError, "bundle_app_version"):
                batch.load_config(path)
            # All ones: nothing is bundled, so no app version is needed.
            path.write_text(json.dumps(dict(base, pages_per_unit={"ocr-bulk": 1})))
            batch.load_config(path)
        finally:
            import shutil
            shutil.rmtree(directory)

    def test_unit_pages_now_resizes_new_units_without_a_new_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            base = queue_config()
            del base["pages"]
            planned = dict(base, pages_per_unit={"ocr-bulk": 10, "ocr-priority": 1},
                           bundle_app_version=106)
            path.write_text(json.dumps(planned))
            before = batch.digest(batch.load_config(path))
            path.write_text(json.dumps(dict(planned, unit_pages_now={"ocr-bulk": 32})))
            loaded = batch.load_config(path)
            self.assertEqual(batch.digest(loaded), before)
            records = self.records(["bulk"] * 33 + ["user"])
            self.assertEqual([len(unit) for unit in batch.units_of(loaded, records)], [32, 1, 1])
            # Only a queue the plan already bundles: its app version is pinned and checked.
            for bad in ({"ocr-bulk": 33}, {"ocr-bulk": 0}, {"ocr-bulk": True}, {"ocr-priority": 2},
                        {"elsewhere": 2}, {}, [32]):
                path.write_text(json.dumps(dict(planned, unit_pages_now=bad)))
                with self.assertRaisesRegex(ValueError, "unit_pages_now"):
                    batch.load_config(path)
            path.write_text(json.dumps(dict(base, unit_pages_now={"ocr-bulk": 32})))
            with self.assertRaisesRegex(ValueError, "unit_pages_now"):
                batch.load_config(path)

    def rotated(self, **extra):
        """A bundling plan that began with the worker `record` has, 106, and now has 114."""
        before = dict(queue_config(), pages_per_unit={"ocr-bulk": 2}, bundle_app_version=106,
                      batch_size=4, max_pending=12, pages_per_host=12)
        old = {"image": before["image"], "bundle_app_version": 106}
        return before, {**before, "image": "sha256:" + "b" * 64, "bundle_app_version": 114,
                        "earlier_workers": [old], **extra}

    def test_a_changed_worker_keeps_the_plans_digest(self):
        before, after = self.rotated()
        new = {"image": after["image"], "bundle_app_version": 114}
        old = after["earlier_workers"][0]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"

            def load(value):
                path.write_text(json.dumps({k: v for k, v in value.items() if k != "pages"}))
                return batch.load_config(path)

            digest = batch.digest(load(before))
            back = {**before, "earlier_workers": [old, new]}
            for config in (after, back):
                self.assertEqual(batch.digest(load(config)), digest)
                self.assertEqual(batch.worker_pins(config), {old["image"]: 106, new["image"]: 114})
            # The same change without the list is another plan.
            self.assertNotEqual(batch.digest(load({**before, **new})), digest)

            def many(count):
                return [{"image": f"sha256:{n:064x}", "bundle_app_version": n} for n in range(1, count + 1)]

            # Eight workers with the present one, so that the list for going back holds them all.
            load({**after, "earlier_workers": many(7)})
            for bad in ([], {}, [old, old], [{"image": old["image"]}], [{**old, "bundle_app_version": True}],
                        [{**old, "image": "x"}], [{**new, "bundle_app_version": 113}], [{**old, "more": 1}], None,
                        [{**old, "bundle_app_version": 114}], [{**old, "bundle_app_version": 1000000000}],
                        [old, {"image": "sha256:" + "c" * 64, "bundle_app_version": 106}],
                        many(8)):
                with self.assertRaisesRegex(ValueError, "earlier_workers|earlier worker"):
                    load({**after, "earlier_workers": bad})
            unpinned = {k: v for k, v in after.items() if k not in ("bundle_app_version", "pages_per_unit")}
            alone = {k: v for k, v in after.items() if k != "pages_per_unit"}
            for bad in (unpinned, alone, {**after, "pages_per_unit": {"ocr-bulk": 1}}):
                with self.assertRaisesRegex(ValueError, "earlier_workers"):
                    load(bad)

    def test_a_plan_with_a_new_worker_goes_on_with_the_earlier_ones_jobs(self):
        _, cfg = self.rotated()
        served = [{"platform": "x86_64-pc-linux-gnu", "plan_class": "docker", "version_num": n}
                  for n in (106, 114)]

        class Rotating(QueueFake):
            minimum = 106
            plan_image = cfg["image"]

            def __init__(self, waiting):
                super().__init__(waiting)
                self.sent, self.exported = [], []

            def inventory(self):
                return {**super().inventory(),
                        "ocr_app_versions": {"min_version": self.minimum, "versions": served}}

            def export(self, pages, job_ids=(), image=None):
                self.exported.append((image, sorted(page["page"][-1] for page in pages)))
                before = len(self.rows)
                super().export(pages, job_ids)
                for row in self.rows:
                    if row["stage"] == "prepared" and row["job"]["message"]["page"] in {p["page"] for p in pages}:
                        row["stage"] = "reserved"
                for row in self.rows[before:]:
                    row["job"]["engine"]["image"] = image or self.plan_image

            def submit_batch(self, job_ids, units=None, pin=None):
                images = {row["job"]["engine"]["image"] for row in self.rows if row["job"]["id"] in job_ids}
                self.sent.append((pin, len(job_ids), images))
                for job_id in job_ids:
                    self.submit(job_id)

        old, new = cfg["earlier_workers"][0]["image"], cfg["image"]

        def start(minimum=106):
            fake = Rotating([message(n) for n in range(1, 9)])
            fake.assertions = []
            fake.plan_image = old
            state = {}
            before = {k: v for k, v in cfg.items() if k != "earlier_workers"}
            before.update(image=old, bundle_app_version=106)
            fake.submit_batch = lambda *a, **k: None  # Reserved, and never sent.
            with patch.object(Rotating, "inventory", QueueFake.inventory), \
                    contextlib.redirect_stderr(io.StringIO()):
                batch.tick(before, state, fake, lambda: None, NOW)
            del fake.submit_batch
            fake.plan_image = new
            fake.rows[0]["stage"] = "prepared"
            fake.minimum, fake.exported = minimum, []
            return fake, state

        fake, state = start()
        self.assertEqual(len(fake.rows), 4)
        for _ in range(3):
            batch.tick(cfg, state, fake, lambda: None, NOW)
        self.assertEqual({pin for pin, _, images in fake.sent if images == {old}}, {106})
        self.assertEqual(sum(n for _, n, images in fake.sent if images == {old}), 4)
        self.assertEqual({pin for pin, _, images in fake.sent if images == {new}} - {None}, set())
        self.assertGreater(sum(n for _, n, images in fake.sent if images == {new}), 0)
        self.assertNotIn({old, new}, [images for _, _, images in fake.sent])
        self.assertIn((old, ["1"]), fake.exported)
        # Once BOINC no longer sends the earlier version, nothing of it is submitted.
        fake, state = start(minimum=114)
        with self.assertRaisesRegex(ValueError, "106 is below usnm_ocr's min_version 114"):
            batch.tick(cfg, state, fake, lambda: None, NOW)
        self.assertEqual(fake.sent, [])
        # An image the plan never had is still another allocation.
        fake, state = start()
        fake.rows[1]["job"]["engine"]["image"] = "sha256:" + "c" * 64
        with self.assertRaisesRegex(ValueError, "migration"):
            batch.tick(cfg, state, fake, lambda: None, NOW)

    def test_a_submission_is_pinned_to_the_version_it_is_given(self):
        _, cfg = self.rotated()
        a, b, c = self.ids(3)
        for units in ([[a, b], [c]], [[a], [b], [c]]):
            for pin, expected in ((None, 114), (106, 106)):
                t = batch.Transport(cfg, Path("."), batch_submit=True)
                sent = []
                with patch.object(t, "step", side_effect=lambda tg, n, **v: sent.append(v)):
                    t.submit_batch([a, b, c], units, pin=pin)
                self.assertEqual({v["BUNDLE_APP_VERSION"] for v in sent}, {expected})

    def test_units_split_by_queue_into_groups_of_at_most_the_size(self):
        records = self.records(["bulk", "user", "bulk", "bulk", "user", "bulk"])
        ids = [r["job"]["id"] for r in records]
        units = batch.units_of({"pages_per_unit": {"ocr-bulk": 3}}, records)
        self.assertEqual(units, [[ids[0], ids[2], ids[3]], [ids[5]], [ids[1]], [ids[4]]])
        self.assertEqual(batch.units_of({}, records), [[i] for i in [ids[0], ids[2], ids[3], ids[5], ids[1], ids[4]]])

    def test_units_keep_one_page_deadline_each(self):
        # #1159: resumed 600 s jobs and new 1800 s jobs never share a bundle.
        records = self.records(["bulk", "bulk", "bulk", "bulk"])
        for record, deadline in zip(records, (600, 1800, 600, 1800)):
            record["job"].setdefault("engine", {})["timeout_secs"] = deadline
        ids = [r["job"]["id"] for r in records]
        units = batch.units_of({"pages_per_unit": {"ocr-bulk": 10}}, records)
        self.assertEqual(units, [[ids[0], ids[2]], [ids[1], ids[3]]])

    def test_bundled_units_go_as_job_units(self):
        cfg = dict(queue_config(), pages_per_unit={"ocr-bulk": 2}, bundle_app_version=106)
        a, b, c = self.ids(3)
        for flag, expected in ((False, [f"{a}+{b}", c]), (True, [f"{a}+{b},{c}"])):
            t = batch.Transport(cfg, Path("."), batch_submit=flag)
            sent = []
            with patch.object(t, "step", side_effect=lambda tg, n, **v: sent.append((tg, n, v))):
                t.submit_batch([a, b, c], [[a, b], [c]])
            self.assertEqual([x[2]["JOB_UNITS"] for x in sent], expected)
            self.assertTrue(all(x[:2] == ("bridge", "submit-remote") and
                                x[2]["BUNDLE_APP_VERSION"] == 106 and "JOB_IDS" not in x[2]
                                for x in sent))
        # Units of one page each are pinned too, so a newer released worker never gets them.
        t = batch.Transport(cfg, Path("."))
        sent = []
        with patch.object(t, "step", side_effect=lambda tg, n, **v: sent.append(v)):
            t.submit_batch([a, b], [[a], [b]])
        self.assertEqual([(v["JOB_ID"], v["BUNDLE_APP_VERSION"]) for v in sent],
                         [(a, 106), (b, 106)])
        t = batch.Transport(cfg, Path("."), batch_submit=True)
        sent = []
        with patch.object(t, "step", side_effect=lambda tg, n, **v: sent.append(v)):
            t.submit_batch([a, b], [[a], [b]])
            t.submit_batch([a, b])
        self.assertEqual([(v["JOB_IDS"], v.get("BUNDLE_APP_VERSION")) for v in sent],
                         [(f"{a},{b}", 106), (f"{a},{b}", None)])

    def test_a_tick_hands_its_submissions_over_as_units(self):
        class Bundling(QueueFake):
            def submit_batch(self, job_ids, units=None):
                self.units = units
                for job_id in job_ids:
                    self.submit(job_id)

        cfg = dict(queue_config(), pages_per_unit={"ocr-bulk": 2}, bundle_app_version=106,
                   batch_size=4, max_pending=8, pages_per_host=4)
        fake = Bundling([message(n) for n in range(1, 8)])
        fake.assertions = []
        batch.tick(cfg, {}, fake, lambda: None, NOW)
        self.assertEqual([len(u) for u in fake.units], [2, 2])
        self.assertEqual(len(fake.jobs), 4)
        # Without the knob the transport gets no units.
        plain = Bundling([message(n) for n in range(1, 4)])
        plain.assertions = []
        plain.units = "unset"
        batch.tick(queue_config(), {}, plain, lambda: None, NOW)
        self.assertEqual(plain.units, None)

    @patch.object(batch, "WIDE_STEP_IDS", 3)
    def test_each_export_group_is_submitted_before_the_next_is_exported(self):
        class Grouped(QueueFake):
            batch_submit = True
            read_error = RuntimeError("read-journals timed out")
            read_fails = ()
            reads = 0

            def records(self):
                self.reads += 1
                if len([a for a in self.actions if a[0] == "export"]) in self.read_fails:
                    self.read_fails = ()
                    raise self.read_error
                return super().records()

            def submit_batch(self, job_ids, units=None):
                self.actions.append(("units", [len(unit) for unit in units]))
                for job_id in job_ids:
                    self.jobs[job_id] = {"stage": "submitted", "spool": None}

        cfg = dict(queue_config(), pages_per_unit={"ocr-bulk": 2}, bundle_app_version=106,
                   batch_size=8, max_pending=8, pages_per_host=8)

        def run(cfg=cfg, **extra):
            fake = Grouped([message(n) for n in range(1, 12)])
            fake.assertions = []
            for name, value in extra.items():
                setattr(fake, name, value)
            state = {}
            with contextlib.redirect_stderr(io.StringIO()) as err:
                batch.tick(cfg, state, fake, lambda: None, NOW)
            steps = [(action[0], len(action[-1]) if action[0] == "export" else action[1])
                     for action in fake.actions if action[0] in ("export", "units")]
            return fake, state, steps, err.getvalue()

        # Groups of 3, 3 and 2 pages: only whole units go before the last export, each job once,
        # and the page left over from a group fills a unit of the next one.
        fake, _, steps, _ = run()
        self.assertEqual(steps, [("export", 3), ("units", [2]), ("export", 3), ("units", [2, 2]),
                                 ("export", 2), ("units", [2])])
        self.assertEqual(len(fake.jobs), 8)
        # A read that fails between two groups skips that submission alone.
        for error in (RuntimeError("timed out"), ValueError("journal changed"), OSError("read failed")):
            with self.subTest(error=error):
                fake, _, steps, err = run(read_fails=(1,), read_error=error)
                self.assertEqual(steps, [("export", 3), ("export", 3), ("units", [2, 2, 2]),
                                         ("export", 2), ("units", [2])])
                self.assertIn("boinc_batch_group_submit_skipped", err)
                self.assertEqual(len(fake.jobs), 8)
        # Without --batch-submit everything is submitted after the last export, as before.
        _, _, steps, _ = run(batch_submit=False)
        self.assertEqual(steps, [("export", 3), ("export", 3), ("export", 2), ("units", [2, 2, 2, 2])])
        # A unit is full at its own queue's size, not at the largest queue's.
        _, _, steps, _ = run(cfg=dict(cfg, pages_per_unit={"ocr-bulk": 2, "ocr-priority": 3}))
        self.assertEqual(steps[1], ("units", [2]))

    @patch.object(batch, "WIDE_STEP_IDS", 3)
    def test_a_failed_group_submit_stops_the_exports_after_it(self):
        class Failing(QueueFake):
            batch_submit = True

            def submit_batch(self, job_ids, units=None):
                raise RuntimeError("uncertain create_work")

        cfg = dict(queue_config(), pages_per_unit={"ocr-bulk": 2}, bundle_app_version=106,
                   batch_size=8, max_pending=8, pages_per_host=8)
        fake = Failing([message(n) for n in range(1, 12)])
        fake.assertions = []
        with self.assertRaisesRegex(RuntimeError, "uncertain create_work"):
            batch.tick(cfg, {}, fake, lambda: None, NOW)
        self.assertEqual([len(action[-1]) for action in fake.actions if action[0] == "export"], [3])

    def test_bundles_refuse_a_pin_the_scheduler_will_not_send(self):
        # #1687: on 9 Nov usnm_ocr 107 made the feeder drop 106, and units pinned to 106 went unsent.
        class Versioned(QueueFake):
            versions = None

            def inventory(self):
                snapshot = super().inventory()
                if self.versions is not None:
                    snapshot["ocr_app_versions"] = self.versions
                return snapshot

            def submit_batch(self, job_ids, units=None):
                self.units = units
                for job_id in job_ids:
                    self.submit(job_id)

        def version(n, platform="x86_64-pc-linux-gnu"):
            return {"platform": platform, "plan_class": "docker", "version_num": n}

        cfg = dict(queue_config(), pages_per_unit={"ocr-bulk": 2}, bundle_app_version=106,
                   batch_size=4, max_pending=8, pages_per_host=4)
        cases = (
            ({"min_version": 0, "versions": [version(106), version(106, "arm64-apple-darwin")]}, None),
            ({"min_version": 0, "versions": [version(106), version(107)]}, "107 on x86_64-pc-linux-gnu \\(docker\\) outranks it"),
            # Outranked on one platform only still strands that platform's hosts.
            ({"min_version": 0, "versions": [version(106), version(106, "arm64-apple-darwin"),
                                             version(107, "arm64-apple-darwin")]}, "107 on arm64-apple-darwin"),
            # A min_version keeps every version at or above it loaded.
            ({"min_version": 106, "versions": [version(106), version(107)]}, None),
            ({"min_version": 0, "versions": [version(107)]}, "isn't published, or it is held"),
            ({"min_version": 107, "versions": [version(106), version(107)]}, "below usnm_ocr's min_version 107"),
            # Every Linux version below the minimum: Linux loads nothing, which used to raise
            # max() of an empty list instead of naming the pin and the platform.
            ({"min_version": 107, "versions": [version(106), version(107, "arm64-apple-darwin")]},
             r"below usnm_ocr's min_version 107, so the feeder loads it nowhere \(published on "
             r"x86_64-pc-linux-gnu \(docker\)\).*Lower min_version to 106"),
        )
        for versions, refusal in cases:
            with self.subTest(versions=versions):
                fake = Versioned([message(n) for n in range(1, 8)])
                fake.assertions = []
                fake.versions = versions
                state = {}
                if refusal:
                    with self.assertRaisesRegex(ValueError, refusal):
                        batch.tick(cfg, state, fake, lambda: None, NOW)
                    self.assertFalse(any(j["stage"] == "submitted" for j in fake.jobs.values()))
                else:
                    batch.tick(cfg, state, fake, lambda: None, NOW)
                    self.assertEqual([len(u) for u in fake.units], [2, 2])
        # An inventory from before the check: submitted, with a warning naming the pin.
        fake = Versioned([message(n) for n in range(1, 8)])
        fake.assertions = []
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            batch.tick(cfg, {}, fake, lambda: None, NOW)
        self.assertEqual([len(u) for u in fake.units], [2, 2])
        self.assertIn('"event": "boinc_batch_pin_unchecked"', err.getvalue())
        # Single-page units are pinned too, so they are checked the same way.
        fake = Versioned([message(n) for n in range(1, 2)])
        fake.assertions = []
        fake.versions = {"min_version": 0, "versions": [version(107)]}
        with self.assertRaisesRegex(ValueError, "isn't published, or it is held"):
            batch.tick(cfg, {}, fake, lambda: None, NOW)
        self.assertFalse(any(j["stage"] == "submitted" for j in fake.jobs.values()))
        with self.assertRaisesRegex(ValueError, "invalid app version inventory"):
            batch.served_versions({"min_version": -1, "versions": []})
        with self.assertRaisesRegex(ValueError, "invalid app version inventory"):
            batch.served_versions({"min_version": 0, "versions": [dict(version(106), version_num="106")]})


class BatchedStepsTests(unittest.TestCase):
    """#932: a tick's submissions, spool-outs and collects in one execution each, when on."""

    J1, J2 = "a" * 64, "b" * 64
    S1, S2 = "/project/usnmocr/results/1", "/project/usnmocr/results/2"

    def steps(self, transport, call):
        sent = []
        with patch.object(transport, "step", side_effect=lambda t, n, **v: sent.append((t, n, v))):
            call()
        return sent

    def test_off_by_default_one_execution_per_job(self):
        t = batch.Transport(queue_config(), Path("."))
        sent = self.steps(t, lambda: t.submit_batch([self.J1, self.J2]))
        self.assertEqual([(x[0], x[1], x[2]["JOB_ID"]) for x in sent],
                         [("bridge", "submit-remote", self.J1), ("bridge", "submit-remote", self.J2)])
        sent = self.steps(t, lambda: t.collect_batch([(self.J1, self.S1), (self.J2, self.S2)]))
        # Off: the per-job flow, spool-out then collect for each job in turn.
        self.assertEqual([(x[0], x[1], x[2].get("JOB_ID") or x[2]["HANDOFF_SPOOLS"]) for x in sent], [
            ("bridge", "spool-out", f"{self.J1}={self.S1}"), ("handoff", "collect", self.J1),
            ("bridge", "spool-out", f"{self.J2}={self.S2}"), ("handoff", "collect", self.J2)])

    def test_off_a_failure_says_which_jobs_it_got_to(self):
        t = batch.Transport(queue_config(), Path("."))

        def step(target, name, **v):
            if (name, v.get("JOB_ID")) == ("collect", self.J1):
                raise RuntimeError("handoff/collect failed")

        with patch.object(t, "step", side_effect=step), self.assertRaises(RuntimeError) as raised:
            t.collect_batch(pair for pair in [(self.J1, self.S1), (self.J2, self.S2)])
        self.assertEqual(raised.exception.attempted, [self.J1])

    def test_off_a_failure_stops_the_per_job_flow_as_before(self):
        t = batch.Transport(queue_config(), Path("."))
        sent = []

        def step(target, name, **v):
            sent.append((target, name, v.get("JOB_ID") or v["HANDOFF_SPOOLS"]))
            if (name, v.get("JOB_ID") or v["HANDOFF_SPOOLS"]) == ("spool-out", f"{self.J1}={self.S1}"):
                raise RuntimeError("bridge/spool-out failed")

        with patch.object(t, "step", side_effect=step), self.assertRaises(RuntimeError):
            t.collect_batch([(self.J1, self.S1), (self.J2, self.S2)])
        self.assertEqual(sent, [("bridge", "spool-out", f"{self.J1}={self.S1}")])

    @staticmethod
    def spool_out_failure(nonce=None):
        error = RuntimeError("bridge/spool-out failed")
        error.trust_current = [nonce] if nonce else []
        return error

    def test_batched_spool_out_failure_still_collects_every_job_then_fails(self):
        # A failed batch spool-out (B's) must not keep A unpublished: collection runs for all,
        # and the spool-out error is raised afterwards. The step says the trust list went up.
        for collect_flag in (True, False):
            with self.subTest(batch_collect=collect_flag):
                t = batch.Transport(queue_config(), Path("."), batch_spool_out=True,
                                    batch_collect=collect_flag)
                sent = []

                def step(target, name, **v):
                    sent.append((target, name, v.get("JOB_ID") or v.get("JOB_IDS")))
                    if name == "spool-out":
                        self.assertRegex(v["BATCH_NONCE"], r"\A[0-9a-f]{32}\Z")
                        raise self.spool_out_failure(v["BATCH_NONCE"])

                with patch.object(t, "step", side_effect=step), \
                        self.assertRaisesRegex(RuntimeError, "spool-out"):
                    t.collect_batch([(self.J1, self.S1), (self.J2, self.S2)])
                collects = [x for x in sent if x[1] == "collect"]
                if collect_flag:
                    self.assertEqual(collects, [("handoff", "collect", f"{self.J1},{self.J2}")])
                else:
                    self.assertEqual(collects, [("handoff", "collect", self.J1), ("handoff", "collect", self.J2)])

    def test_without_a_new_trust_list_nothing_of_the_group_is_collected(self):
        # #2738: a complete result of an earlier attempt could be there, and the list from before a hold.
        for nonce in (None, "0" * 32):
            for flags in ({"batch_collect": True}, {}):
                with self.subTest(nonce=nonce, **flags):
                    t = batch.Transport(queue_config(), Path("."), batch_spool_out=True, **flags)
                    sent = []

                    def step(target, name, **v):
                        sent.append((name, v.get("HANDOFF_SPOOLS") or v.get("JOB_ID") or v.get("JOB_IDS")))
                        if name == "spool-out" and self.J1 in v["HANDOFF_SPOOLS"]:
                            raise self.spool_out_failure(nonce)

                    with patch.object(batch, "STEP_IDS", 1), patch.object(t, "step", side_effect=step), \
                            self.assertRaisesRegex(RuntimeError, "spool-out"):
                        t.collect_batch([(self.J1, self.S1), (self.J2, self.S2)])
                    self.assertEqual([x for x in sent if x[0] == "collect"], [("collect", self.J2)])

    def test_a_job_whose_own_spool_out_failed_is_left_out_of_a_batched_collect(self):
        t = batch.Transport(queue_config(), Path("."), batch_collect=True)
        sent = []

        def step(target, name, **v):
            sent.append((name, v.get("HANDOFF_SPOOLS") or v.get("JOB_IDS")))
            if sent[-1] == ("spool-out", f"{self.J1}={self.S1}"):
                raise RuntimeError("bridge/spool-out failed")

        with patch.object(t, "step", side_effect=step), self.assertRaisesRegex(RuntimeError, "spool-out"):
            t.collect_batch([(self.J1, self.S1), (self.J2, self.S2)])
        self.assertEqual([x for x in sent if x[0] == "collect"], [("collect", self.J2)])

    def test_a_failed_collect_names_the_jobs_nothing_was_tried_on(self):
        # The tick gives a kept native result among them its one try later (#2738).
        def said(nonce):
            return self.spool_out_failure(nonce)

        both = {"batch_spool_out": True, "batch_collect": True}
        cases = (("spool-out", lambda v: said(None), True),  # whatever the reason: no line, no try
                 ("spool-out", lambda v: said("0" * 32), True),
                 ("spool-out", lambda v: batch.StepLockTimeout("spool-out: nothing ran"), True),
                 ("spool-out", lambda v: said(v["BATCH_NONCE"]), False),  # the job's own failure
                 ("collect", lambda v: batch.StepLockTimeout("collect: nothing ran"), True),
                 ("collect", lambda v: RuntimeError("collect failed"), False))
        for flags, budget in (({}, None), ({"batch_collect": True}, None), ({"batch_spool_out": True}, None),
                              (both, None), (both, 100)):
            for number, (failing, failure, left) in enumerate(cases):
                with self.subTest(case=number, budget=budget, **flags):
                    t = batch.Transport(queue_config(), Path("."), **flags)

                    def step(target, name, **v):
                        if name == failing and self.J1 in (v.get("HANDOFF_SPOOLS") or v.get("JOB_IDS") or v["JOB_ID"]):
                            raise failure(v)

                    with patch.object(batch, "STEP_IDS", 1), patch.object(t, "step", side_effect=step), \
                            self.assertRaisesRegex(RuntimeError, failing) as raised:
                        t.collect_batch([(self.J1, self.S1), (self.J2, self.S2)], budget_seconds=budget)
                    self.assertEqual(list(getattr(raised.exception, "uncollected", [])), [self.J1] if left else [])

    def test_a_failed_step_says_which_trust_list_went_up(self):
        state = tempfile.TemporaryDirectory()
        self.addCleanup(state.cleanup)
        t = batch.Transport(queue_config(), Path(state.name))
        nonce = "ab" * 16
        for line, expected in ((f"usnm-boinc: trust list current {nonce}", [nonce]),
                               (f"trust list current {nonce}", [nonce]),
                               (f"trust list current {nonce}0", []), ("the trust list did not go up", [])):
            with self.subTest(line=line), self.assertRaises(RuntimeError) as raised:
                t.run(["sh", "-c", 'printf "%s\\nspool-out failed for 1 of 3 jobs\\n" "$1" >&2; exit 1', "sh", line],
                      "bridge/spool-out")
            self.assertEqual(raised.exception.trust_current, expected)

    def test_per_job_collect_goes_on_past_a_failure_when_spool_out_is_batched(self):
        t = batch.Transport(queue_config(), Path("."), batch_spool_out=True)
        sent = []

        def step(target, name, **v):
            sent.append((name, v.get("JOB_ID")))
            if (name, v.get("JOB_ID")) == ("collect", self.J1):
                raise RuntimeError("handoff/collect failed")

        with patch.object(t, "step", side_effect=step), self.assertRaisesRegex(RuntimeError, "collect"):
            t.collect_batch([(self.J1, self.S1), (self.J2, self.S2)])
        self.assertEqual([x for x in sent if x[0] == "collect"], [("collect", self.J1), ("collect", self.J2)])

    def test_batched_one_execution_per_step(self):
        t = batch.Transport(queue_config(), Path("."), batch_submit=True, batch_spool_out=True,
                            batch_collect=True)
        [(target, name, v)] = self.steps(t, lambda: t.submit_batch([self.J1, self.J2]))
        self.assertEqual((target, name, v["JOB_IDS"]), ("bridge", "submit-remote", f"{self.J1},{self.J2}"))
        self.assertNotIn("JOB_ID", v)
        sent = self.steps(t, lambda: t.collect_batch([(self.J1, self.S1), (self.J2, self.S2)]))
        self.assertEqual([(x[0], x[1]) for x in sent], [("bridge", "spool-out"), ("handoff", "collect")])
        self.assertEqual(sent[0][2]["HANDOFF_SPOOLS"], f"{self.J1}={self.S1},{self.J2}={self.S2}")
        self.assertEqual(sent[1][2]["JOB_IDS"], f"{self.J1},{self.J2}")

    def test_spool_out_and_collect_switch_separately(self):
        # The bridge and hand-off images deploy on different stacks: either can go first.
        t = batch.Transport(queue_config(), Path("."), batch_spool_out=True)
        sent = self.steps(t, lambda: t.collect_batch([(self.J1, self.S1), (self.J2, self.S2)]))
        self.assertEqual([(x[0], x[1]) for x in sent],
                         [("bridge", "spool-out"), ("handoff", "collect"), ("handoff", "collect")])

    def test_a_collect_budget_stops_between_groups_and_says_what_it_tried(self):
        t = batch.Transport(queue_config(), Path("."), batch_spool_out=True, batch_collect=True)
        pairs = [(self.J1, self.S1), (self.J2, self.S2), ("3" * 64, self.S1)]

        def collect(step_seconds, budget, fail=()):
            clock, sent = [0.0], []

            def step(target, name, **v):
                sent.append(name)
                clock[0] += step_seconds
                if len(sent) in fail:
                    raise RuntimeError(f"{name} failed")

            with patch.object(batch, "STEP_IDS", 1), patch.object(t, "step", side_effect=step), \
                    patch.object(batch.time, "monotonic", side_effect=lambda: clock[0]):
                try:
                    return sent, t.collect_batch(pairs, budget_seconds=budget), None
                except RuntimeError as error:
                    return sent, error.tried, error

        group = ["spool-out", "collect"]
        self.assertEqual(collect(1, 100), (group * 3, pairs, None))
        self.assertEqual(collect(10, 30), (group * 2, pairs[:2], None))
        # The first group runs however short the budget is.
        self.assertEqual(collect(10, 1), (group, pairs[:1], None))
        # A failed group doesn't stop the next one, and the failure says which pairs were tried.
        sent, tried, error = collect(10, 30, fail=(1,))
        # Its trust list did not go up, so it is not collected.
        self.assertEqual((sent, tried, str(error)), (["spool-out"] + group, pairs[:2], "spool-out failed"))
        for flags in ({}, {"batch_spool_out": True}, {"batch_collect": True}):
            with self.assertRaisesRegex(ValueError, "--collect-budget-secs needs"):
                batch.Transport(queue_config(), Path("."), **flags).collect_batch(pairs, budget_seconds=5)

    def test_empty_batches_start_nothing(self):
        t = batch.Transport(queue_config(), Path("."), batch_submit=True, batch_spool_out=True,
                            batch_collect=True)
        self.assertEqual(self.steps(t, lambda: (t.submit_batch([]), t.collect_batch([]))), [])

    def test_batched_collect_runs_jobs_at_once_only_when_asked(self):
        # #1447: COLLECT_PARALLEL goes to the batched collect only above one.
        pairs = [(self.J1, self.S1), (self.J2, self.S2)]
        for parallel, extra in ((1, {}), (4, {"COLLECT_PARALLEL": "4"})):
            with self.subTest(parallel=parallel):
                t = batch.Transport(queue_config(), Path("."), batch_collect=True, collect_parallel=parallel)
                sent = self.steps(t, lambda: t.collect_batch(pairs))
                self.assertEqual([v for _, name, v in sent if name == "collect"],
                                 [{"JOB_IDS": f"{self.J1},{self.J2}", **extra}])
        for bad in ({"collect_parallel": 2}, {"batch_collect": True, "collect_parallel": 0},
                    {"batch_collect": True, "collect_parallel": 9}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "collect_parallel"):
                batch.Transport(queue_config(), Path("."), **bad)

    def test_batched_collect_sets_its_group_size_only_when_asked(self):
        # COLLECT_GROUP_JOBS goes to the batched collect only when set, with COLLECT_PARALLEL.
        pairs = [(self.J1, self.S1), (self.J2, self.S2)]
        for group, parallel, extra in ((None, 1, {}), (100, 1, {"COLLECT_GROUP_JOBS": "100"}),
                                       (50, 8, {"COLLECT_PARALLEL": "8", "COLLECT_GROUP_JOBS": "50"})):
            with self.subTest(group=group, parallel=parallel):
                t = batch.Transport(queue_config(), Path("."), batch_collect=True, collect_parallel=parallel,
                                    collect_group_jobs=group)
                sent = self.steps(t, lambda: t.collect_batch(pairs))
                self.assertEqual([v for _, name, v in sent if name == "collect"],
                                 [{"JOB_IDS": f"{self.J1},{self.J2}", **extra}])
        for bad in ({"collect_group_jobs": 50}, {"batch_collect": True, "collect_group_jobs": 0},
                    {"batch_collect": True, "collect_group_jobs": 101}):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "collect_group_jobs"):
                batch.Transport(queue_config(), Path("."), **bad)

    def test_flags_reach_the_transport(self):
        seen = {}

        def capture(*a, **k):
            seen.update(k)
            raise SystemExit(0)

        with patch.object(batch, "load_config", return_value=queue_config()), \
                patch.object(batch, "Transport", side_effect=capture), \
                patch.object(batch, "digest", return_value="x"), \
                tempfile.TemporaryDirectory() as d:
            (Path(d) / "state.json").write_text(json.dumps({"config_sha256": "x"}))
            with self.assertRaises(SystemExit):
                batch.main(["--config", "c.json", "--state-dir", d, "--apply",
                            "--batch-submit", "--batch-collect", "--collect-parallel", "3"])
            self.assertEqual((seen["batch_submit"], seen["batch_spool_out"], seen["batch_collect"],
                              seen["collect_parallel"], seen["skip_truncated"]), (True, False, True, 3, False))
            self.assertIsNone(seen["collect_group_jobs"])
            with self.assertRaises(SystemExit):
                batch.main(["--config", "c.json", "--state-dir", d, "--apply",
                            "--batch-collect", "--collect-group-jobs", "100"])
            self.assertEqual(seen["collect_group_jobs"], 100)
            with self.assertRaises(SystemExit):
                batch.main(["--config", "c.json", "--state-dir", d, "--apply", "--skip-truncated-scans"])
            self.assertTrue(seen["skip_truncated"])
            for bad, message in ((["--batch-collect", "--collect-parallel", "9"], "invalid --collect-parallel"),
                                 (["--collect-parallel", "2"], "needs --batch-collect"),
                                 (["--batch-collect", "--collect-group-jobs", "101"], "invalid --collect-group-jobs"),
                                 (["--renew-batch", "501"], "invalid --renew-batch"),
                                 (["--collect-group-jobs", "50"], "--collect-group-jobs needs --batch-collect")):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(batch.main(["--config", "c.json", "--state-dir", d, "--apply", *bad]), 1)
                self.assertIn(message, err.getvalue())

    def test_export_sends_each_execution_only_its_pages_journals(self):
        # 29 Nov: with a {job: page} map, each execution reads its own pages' journals, and a
        # multi-batch one names each journal's page so each base batch's run reads only its own.
        pages = [{"page": "sn1/1890-05-03/ed-1/seq-1", "batch": "dlc_bbb", "scan": "/tank/ocr/scans/keep/dlc_bbb/sn1/1890-05-03/1/1.jp2"},
                 {"page": "sn2/1890-05-03/ed-1/seq-1", "batch": "dlc_aaa", "scan": "/tank/ocr/scans/keep/dlc_aaa/sn2/1890-05-03/1/1.jp2"}]
        journals = {"a" * 64: pages[0]["page"], "b" * 64: pages[1]["page"]}
        cfg = queue_config()
        cfg["scans_root"] = "/tank/ocr/scans"
        t = batch.Transport(cfg, Path("."), batch_export=False)
        with patch.object(t, "step") as step:
            t.export(pages, journals)
        self.assertEqual({c.kwargs["HANDOFF_BATCH"]: c.kwargs["HANDOFF_JOBS"] for c in step.call_args_list},
                         {"dlc_aaa": "b" * 64, "dlc_bbb": "a" * 64})
        self.assertFalse(any("HANDOFF_JOB_PAGES" in c.kwargs for c in step.call_args_list))
        t = batch.Transport(cfg, Path("."), batch_export=True)
        with patch.object(t, "step") as step:
            t.export(pages, journals)
        sent = step.call_args.kwargs
        self.assertEqual(sent["HANDOFF_JOBS"].split(","), ["a" * 64, "b" * 64])
        self.assertEqual(sent["HANDOFF_JOB_PAGES"].split(","), [pages[0]["page"], pages[1]["page"]])

    def test_batch_export_sends_every_batch_in_one_execution(self):
        pages = [{"page": "sn1/1890-05-03/ed-1/seq-1", "batch": "dlc_bbb", "scan": "/tank/ocr/scans/keep/dlc_bbb/sn1/1890-05-03/1/1.jp2"},
                 {"page": "sn2/1890-05-03/ed-1/seq-1", "batch": "dlc_aaa", "scan": "/tank/ocr/scans/keep/dlc_aaa/sn2/1890-05-03/1/1.jp2"},
                 {"page": "sn1/1890-05-03/ed-1/seq-2", "batch": "dlc_bbb", "scan": "/tank/ocr/scans/keep/dlc_bbb/sn1/1890-05-03/1/2.jp2"}]
        for flag, calls in ((False, 2), (True, 1)):
            with self.subTest(batch_export=flag):
                cfg = queue_config()
                cfg["scans_root"] = "/tank/ocr/scans"
                t = batch.Transport(cfg, Path("."), batch_export=flag)
                with patch.object(t, "step") as step:
                    t.export(pages, ["a" * 64])
                self.assertEqual(step.call_count, calls)
                if flag:
                    sent = step.call_args.kwargs
                    self.assertNotIn("HANDOFF_BATCH", sent)
                    self.assertEqual(sent["HANDOFF_BATCHES"], "dlc_aaa,dlc_bbb,dlc_bbb")
                    self.assertEqual(sent["HANDOFF_PAGES"].split(",")[0], "sn2/1890-05-03/ed-1/seq-1")
                    self.assertEqual(sent["HANDOFF_SCANS"].split(",")[0], "keep/dlc_aaa/sn2/1890-05-03/1/1.jp2")
                    self.assertEqual(sent["HANDOFF_CLAIMS"], "1")
                else:
                    self.assertEqual([c.kwargs["HANDOFF_BATCH"] for c in step.call_args_list], ["dlc_aaa", "dlc_bbb"])
        # More batches than one execution takes go in several.
        many = [{"page": f"sn1/1890-05-03/ed-1/seq-{i}", "batch": f"dlc_b{i:03d}",
                 "scan": f"/tank/ocr/scans/keep/dlc_b{i:03d}/sn1/1890-05-03/1/{i}.jp2"}
                for i in range(1, batch.EXPORT_BATCHES * 2 + 2)]
        cfg = queue_config()
        cfg["scans_root"] = "/tank/ocr/scans"
        t = batch.Transport(cfg, Path("."), batch_export=True)
        with patch.object(t, "step") as step:
            t.export(many, [])
        self.assertEqual(step.call_count, 3)
        self.assertEqual(sum(len(c.kwargs["HANDOFF_BATCHES"].split(",")) for c in step.call_args_list), len(many))
        # One batch needs no HANDOFF_BATCHES, so an older hand-off image still takes it.
        t = batch.Transport(queue_config(), Path("."), batch_export=True)
        with patch.object(t, "step") as step:
            t.export(pages[:1], [])
        self.assertEqual(step.call_args.kwargs["HANDOFF_BATCH"], "dlc_bbb")

    def test_export_together_sends_one_run_for_up_to_300_batches(self):
        # #2387: one export run for an execution's batches, so far more batches go in each.
        def page(i):
            return {"page": f"sn1/1890-05-03/ed-1/seq-{i}", "batch": f"dlc_b{i:03d}",
                    "scan": f"/tank/ocr/scans/keep/dlc_b{i:03d}/sn1/1890-05-03/1/{i}.jp2"}
        cfg = queue_config()
        cfg["scans_root"] = "/tank/ocr/scans"
        t = batch.Transport(cfg, Path("."), batch_export=True, export_together=True)
        many = [page(i) for i in range(1, batch.EXPORT_TOGETHER_BATCHES + 2)]
        with patch.object(t, "step") as step:
            t.export(many, [])
        self.assertEqual([len(c.kwargs["HANDOFF_BATCHES"].split(",")) for c in step.call_args_list],
                         [batch.EXPORT_TOGETHER_BATCHES, 1])
        first, last = (c.kwargs for c in step.call_args_list)
        self.assertEqual((first["EXPORT_TOGETHER"], first["HANDOFF_CLAIMS"]), ("1", "1"))
        self.assertEqual((last["EXPORT_TOGETHER"], last["HANDOFF_BATCHES"]), ("1", many[-1]["batch"]))
        # Long names and a re-export's job ids split a group before the command gets too long.
        long = [dict(page(i), batch=f"dlc_b{i:03d}" + "x" * 200) for i in range(290)]
        with patch.object(t, "step") as step:
            t.export(long, {f"{i:064x}": p["page"] for i, p in enumerate(long)})
        self.assertGreater(step.call_count, 1)
        lists = ("HANDOFF_PAGES", "HANDOFF_SCANS", "HANDOFF_BATCHES", "HANDOFF_JOBS", "HANDOFF_JOB_PAGES")
        for call in step.call_args_list:
            self.assertLessEqual(sum(len(call.kwargs[name]) for name in lists), batch.EXPORT_LIST_CHARS)
        self.assertEqual([p for c in step.call_args_list for p in c.kwargs["HANDOFF_PAGES"].split(",")],
                         [p["page"] for p in long])
        # One batch too large for an execution goes in parts.
        one = [dict(p, batch=long[0]["batch"]) for p in long]
        with patch.object(t, "step") as step:
            t.export(one, {f"{i:064x}": p["page"] for i, p in enumerate(one)})
        self.assertGreater(step.call_count, 1)
        for call in step.call_args_list:
            self.assertEqual(call.kwargs["HANDOFF_BATCH"], long[0]["batch"])
            self.assertLessEqual(sum(len(call.kwargs[name]) for name in ("HANDOFF_PAGES", "HANDOFF_SCANS", "HANDOFF_JOBS")),
                                 batch.EXPORT_LIST_CHARS)
        self.assertEqual([p for c in step.call_args_list for p in c.kwargs["HANDOFF_PAGES"].split(",")],
                         [p["page"] for p in one])
        # A tick whose pages share one batch still goes as HANDOFF_BATCH, with nothing to take together.
        with patch.object(t, "step") as step:
            t.export(many[:1], [])
        self.assertNotIn("EXPORT_TOGETHER", step.call_args.kwargs)
        self.assertEqual(step.call_args.kwargs["HANDOFF_BATCH"], many[0]["batch"])
        # Without the flag nothing changes: EXPORT_BATCHES an execution, no EXPORT_TOGETHER.
        t = batch.Transport(cfg, Path("."), batch_export=True)
        with patch.object(t, "step") as step:
            t.export(many[:batch.EXPORT_BATCHES + 1], [])
        self.assertEqual(step.call_count, 2)
        self.assertFalse(any("EXPORT_TOGETHER" in c.kwargs for c in step.call_args_list))
        # Only with batch_export, and only a queue plan.
        for config, flags in ((cfg, dict(batch_export=False)), (dict(cfg, source="manifest"), dict(batch_export=True))):
            with self.subTest(flags=flags, source=config.get("source")):
                with self.assertRaisesRegex(ValueError, "export_together needs batch_export and a queue plan"):
                    batch.Transport(config, Path("."), export_together=True, **flags)


class Ticker:
    """A clock and a CPU counter for Timings that move only when told to."""

    def __init__(self):
        self.now = 0.0
        self.used = 0.0

    def clock(self):
        return self.now

    def cpu(self):
        return self.used

    def timings(self, report=None):
        return batch.Timings(report=report, clock=self.clock, cpu=self.cpu)


class TimingsTests(unittest.TestCase):
    """#902: a tick's line says where its wall time and CPU went."""

    J1, J2 = "a" * 64, "b" * 64
    S1, S2 = "/project/usnmocr/results/1", "/project/usnmocr/results/2"

    def test_execution_routes_follow_actual_launcher_and_retain_failures(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = queue_config()
        cfg["step_command"] = ["ssh", "boinc.example"]
        transport = batch.Transport(cfg, directory, onprem_handoff=("claim", "export"))
        with patch.object(batch.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 0, "", "")):
            transport.step("handoff", "claim")
            transport.step("handoff", "collect")
            transport.step("bridge", "batch-inventory")
        with patch.object(batch.subprocess, "run", side_effect=OSError("cannot start")), \
                self.assertRaises(RuntimeError):
            transport.step("handoff", "export")
        routes = transport.timings.summary()["execution_routes"]
        self.assertEqual(set(routes), {
            "onprem/handoff/claim", "azure/handoff/collect",
            "onprem/bridge/batch-inventory", "onprem/handoff/export",
        })
        self.assertEqual(routes["onprem/handoff/export"]["failed"], 1)
        routes["onprem/handoff/claim"]["count"] = 99
        self.assertEqual(transport.timings.summary()["execution_routes"]
                         ["onprem/handoff/claim"]["count"], 1)
        # A bridge without a custom launcher still uses Azure.
        del cfg["step_command"]
        transport = batch.Transport(cfg, directory)
        with patch.object(batch.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 0, "", "")):
            transport.step("bridge", "batch-inventory")
        self.assertIn("azure/bridge/batch-inventory",
                      transport.timings.summary()["execution_routes"])

    LOCK_LINE = "error: another bridge step still holds the lock after 300s\n"

    def failing_step(self, stderr, returncode=1, **options):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = queue_config()
        cfg["step_command"] = ["ssh", "boinc.example", "--"]
        transport = batch.Transport(cfg, directory, **options)
        done = subprocess.CompletedProcess([], returncode, "", stderr)
        calls = []

        def fake(argv, **kwargs):
            calls.append((argv, kwargs))
            return done
        with patch.object(batch.subprocess, "run", side_effect=fake):
            try:
                transport.step("bridge", "submit-remote", JOB_IDS="a")
                error = None
            except RuntimeError as failure:
                error = failure
        return error, calls

    def test_only_a_lone_lock_refusal_is_a_step_lock_timeout(self):
        error, _ = self.failing_step(self.LOCK_LINE)
        self.assertIsInstance(error, batch.StepLockTimeout)
        error, _ = self.failing_step("Warning: Permanently added host\n" + self.LOCK_LINE + "Connection to host closed.\n")
        self.assertIsInstance(error, batch.StepLockTimeout)
        # As onprem-step.sh prints them, with the holders.
        holders = " (usnm-boinc-handoff.lock held by spool-out as usnm-boinc-step-x (pid 7); usnm-boinc-step.lock holder unknown)\n"
        for line in ("error: another bridge step is running on this host - wait for it to end first",
                     self.LOCK_LINE.rstrip()):
            for end in ("\n", holders):
                with self.subTest(line=line, end=end):
                    error, _ = self.failing_step(line + end)
                    self.assertIsInstance(error, batch.StepLockTimeout)
        error, _ = self.failing_step(self.LOCK_LINE.rstrip() + " and more\n")
        self.assertNotIsInstance(error, batch.StepLockTimeout)
        for stderr, code in (
            (self.LOCK_LINE + "running submit-remote as usnm-boinc-step-x for up to 100 seconds\n", 1),
            ("running submit-remote as x for up to 9 seconds\n" + self.LOCK_LINE, 1),
            (self.LOCK_LINE + self.LOCK_LINE, 1),
            (self.LOCK_LINE, 255),
            ("flock: 9: No locks available\n" + self.LOCK_LINE, 1),
            (self.LOCK_LINE + "some other error\n", 1),
            ("error: step deadline expired while waiting for the bridge lock\n", 1),
            ("trust refuses host 13\n", 1),
            ("", 1),
        ):
            with self.subTest(stderr=stderr, code=code):
                error, _ = self.failing_step(stderr, returncode=code)
                self.assertNotIsInstance(error, batch.StepLockTimeout)
                self.assertIsNotNone(error)

    def test_a_longer_lock_wait_is_asked_of_long_lock_steps_only(self):
        _, ((argv, kwargs),) = self.failing_step("", returncode=0, step_lock_wait_secs=1200)
        self.assertEqual(argv[argv.index("--wait-mins") + 1], "50")
        self.assertEqual(argv[argv.index("--lock-wait-secs") + 1], "1200")
        self.assertEqual(kwargs["timeout"], 2100 + 1260)
        _, ((argv, kwargs),) = self.failing_step("", returncode=0)
        self.assertNotIn("--lock-wait-secs", argv)
        self.assertEqual((argv[argv.index("--wait-mins") + 1], kwargs["timeout"]), ("30", 2100))
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = queue_config()
        cfg["step_command"] = ["ssh", "boinc.example", "--"]
        transport = batch.Transport(cfg, directory, step_lock_wait_secs=1200)
        with patch.object(batch.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
            for step in ("gold-onboard", "gold-promote", "collect", "spool-out", "batch-inventory"):
                transport.step("bridge", step)
        asked = {call.args[0][call.args[0].index("--step") + 1]: "--lock-wait-secs" in call.args[0]
                 for call in run.call_args_list}
        self.assertEqual(asked, {"gold-onboard": True, "gold-promote": True, "collect": False,
                                 "spool-out": True, "batch-inventory": True})
        with self.assertRaises(ValueError):
            batch.Transport(cfg, directory, step_lock_wait_secs=1201)

    def test_write_held_pages_waits_out_another_plans_collect(self):
        # 26-27 Nov 2026: the host's 100 s default failed native ticks whenever main's collect held
        # the hand-off lock shared, so write-held-pages waits as long as submit-remote does.
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = queue_config()
        cfg["step_command"] = ["ssh", "boinc.example", "--"]
        transport = batch.Transport(cfg, directory, step_lock_wait_secs=1200)
        argv, timeout, _ = transport._step_argv("handoff", "write-held-pages", {"HELD_PLAN": "main"})
        self.assertEqual(argv[argv.index("--lock-wait-secs") + 1], "1200")
        # Its own 2 minutes, plus the 20 of the wait.
        self.assertEqual(argv[argv.index("--wait-mins") + 1], "22")
        argv, timeout, _ = transport._step_argv("handoff", "read-journals", {})
        self.assertNotIn("--lock-wait-secs", argv)
        # 17-18 Dec 2026: with over 100,000 journals the read passed the old 120 s on a busy host.
        self.assertEqual((argv[argv.index("--wait-mins") + 1], timeout), ("10", 600))
        argv, timeout, _ = transport._step_argv("handoff", "read-object", {})
        self.assertEqual((argv[argv.index("--wait-mins") + 1], timeout), ("2", 120))

    def test_hand_off_collect_waits_out_a_slow_collect_ahead_of_it(self):
        # 19 Dec 2026: a collect step held the hand-off lock for 876 s on slow storage, and the
        # next collect failed its tick after the host's 100 s default.
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = queue_config()
        cfg["step_command"] = ["ssh", "boinc.example", "--"]
        transport = batch.Transport(cfg, directory, step_lock_wait_secs=1200, onprem_handoff=("collect",))
        argv, timeout, _ = transport._step_argv("handoff", "collect", {})
        self.assertEqual(argv[:3], ["ssh", "boinc.example", "--"])
        self.assertEqual(argv[argv.index("--lock-wait-secs") + 1], "1200")
        # Its own 30 minutes, plus the 20 of the wait.
        self.assertEqual((argv[argv.index("--wait-mins") + 1], timeout), ("50", 2100 + 1260))
        # Without the flag it keeps the host's own wait.
        argv, timeout, _ = batch.Transport(cfg, directory, onprem_handoff=("collect",))._step_argv(
            "handoff", "collect", {})
        self.assertNotIn("--lock-wait-secs", argv)
        self.assertEqual((argv[argv.index("--wait-mins") + 1], timeout), ("30", 2100))
        # On the cloud launcher the step takes no host lock, so nothing is asked.
        argv, _, _ = batch.Transport(cfg, directory, step_lock_wait_secs=1200)._step_argv("handoff", "collect", {})
        self.assertNotIn("--lock-wait-secs", argv)

    def test_every_hand_off_step_that_writes_waits_out_a_held_lock(self):
        # 27 Dec 2026: two holders in turn kept the hand-off lock past the host's 100 s default, so
        # export failed the round after its claim and push, with nothing submitted.
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = queue_config()
        cfg["step_command"] = ["ssh", "boinc.example", "--"]
        steps = ("claim", "renew", "export", "release", "retire-settled", "dead-letter")
        transport = batch.Transport(cfg, directory, step_lock_wait_secs=1200,
                                    onprem_handoff=tuple(batch.ONPREM_HANDOFF))
        for step in steps:
            with self.subTest(step=step):
                argv, timeout, _ = transport._step_argv("handoff", step, {})
                self.assertEqual(argv[:3], ["ssh", "boinc.example", "--"])
                self.assertEqual(argv[argv.index("--lock-wait-secs") + 1], "1200")
                self.assertEqual((argv[argv.index("--wait-mins") + 1], timeout), ("50", 2100 + 1260))
        for step in ("lock-acquire", "lock-renew", "lock-release", "lock-status", "read-journals", "read-object"):
            with self.subTest(step=step):
                argv, _, _ = transport._step_argv("handoff", step, {})
                self.assertNotIn("--lock-wait-secs", argv)

    def test_a_rounds_own_cleanup_waits_briefly_for_the_lock(self):
        # 27 Dec 2026: the round's cleanup waited 682 s for the hand-off lock, and its claims after it.
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = queue_config()
        cfg["step_command"] = ["ssh", "boinc.example", "--"]
        for host_wait, asked, wait in ((1200, batch.CLEANUP_LOCK_WAIT_SECS, "60"), (30, 60, "30"), (1200, None, "1200")):
            with self.subTest(host_wait=host_wait, asked=asked):
                transport = batch.Transport(cfg, directory, step_lock_wait_secs=host_wait,
                                            onprem_handoff=tuple(batch.ONPREM_HANDOFF))
                argv, timeout, _ = transport._step_argv("handoff", "retire-settled", {}, asked)
                self.assertEqual(argv[argv.index("--lock-wait-secs") + 1], wait)
                self.assertEqual(timeout, 2100 + int(wait) + 60)
        # Without --step-lock-wait-secs the host's own setting stands.
        transport = batch.Transport(cfg, directory, onprem_handoff=tuple(batch.ONPREM_HANDOFF))
        self.assertNotIn("--lock-wait-secs", transport._step_argv("handoff", "retire-settled", {}, 60)[0])

    def test_scan_route_records_the_actual_queue_destination(self):
        for choices, route in (((), "azure/scans"), (("export",), "onprem/scans")):
            with self.subTest(choices=choices):
                cfg = queue_config()
                cfg["step_command"] = ["ssh", "boinc.example"]
                transport = batch.Transport(cfg, Path("."), onprem_handoff=choices)
                base = "keep/batch/sn1/1900-01-01/1/1"
                done = subprocess.CompletedProcess([], 0, f"pushed {base}.jpg\n", "")
                with patch.object(batch.subprocess, "run", return_value=done):
                    self.assertEqual(transport.push_pages([base]), ({base: base + ".jpg"}, [], {}))
                self.assertEqual(set(transport.timings.summary()["execution_routes"]), {route})
                self.assertEqual(transport.timings.summary()["execution_routes"][route]["count"], 1)
                self.assertEqual(transport.timings.summary()["scan_pages"][route.split("/")[0]],
                                 {"pushed": 1, "missing": 0})

    def test_missing_only_push_is_not_counted_as_a_transferred_page(self):
        cfg = queue_config()
        cfg["step_command"] = ["ssh", "boinc.example"]
        transport = batch.Transport(cfg, Path("."), onprem_handoff=("export",))
        base = "keep/batch/sn1/1900-01-01/1/1"
        done = subprocess.CompletedProcess([], 3, f"missing {base.removeprefix('keep/')}\n", "")
        with patch.object(batch.subprocess, "run", return_value=done):
            self.assertEqual(transport.push_pages([base]), ({}, [base], {}))
        summary = transport.timings.summary()
        self.assertEqual(summary["execution_routes"]["onprem/scans"]["failed"], 0)
        self.assertEqual(summary["scan_pages"]["onprem"], {"pushed": 0, "missing": 1})

    def test_skip_truncated_asks_the_push_to_check_and_reads_what_it_names(self):
        # #1457: off by default, so the live push command line is unchanged.
        cfg = queue_config()
        bases = ["keep/batch/sn1/1900-01-01/1/1", "keep/batch/sn1/1900-01-01/1/2"]
        out = ("pushed keep/batch/sn1/1900-01-01/1/1.jp2\n"
               "truncated batch/sn1/1900-01-01/1/2 the 'jp2c' box declares 9 bytes past the end of the file\n")
        self.assertNotIn("--skip-truncated", batch.Transport(cfg, Path(".")).push_args())
        transport = batch.Transport(cfg, Path("."), skip_truncated=True)
        with patch.object(batch.subprocess, "run", return_value=subprocess.CompletedProcess([], 3, out, "")) as run:
            self.assertEqual(transport.push_pages(bases), (
                {bases[0]: bases[0] + ".jp2"}, [],
                {bases[1]: "the 'jp2c' box declares 9 bytes past the end of the file"}))
        self.assertIn("--skip-truncated", run.call_args.args[0])
        self.assertEqual(transport.timings.summary()["scan_pages"]["azure"],
                         {"pushed": 1, "missing": 0, "source_truncated": 1})
        self.assertNotIn("--skip-truncated", transport.push_args(skip_truncated=False))
        # The dead letter names the pages.
        with patch.object(transport, "step") as step:
            transport.dead_letter_truncated([("sn1_1900-01-01_ed-1_seq-2", "d" * 64), ("sn1_1900-01-01_ed-1_seq-3", "e" * 64)])
        step.assert_called_once_with("handoff", "dead-letter", SOURCE_TRUNCATED_DOCS=(
            "sn1_1900-01-01_ed-1_seq-2:" + "d" * 64 + ",sn1_1900-01-01_ed-1_seq-3:" + "e" * 64))
        # Timed apart from dead letters for failed jobs.
        self.assertIn("dead-letter-truncated", transport.timings.phases)
        self.assertNotIn("dead-letter", transport.timings.phases)

    def test_phases_add_up_and_report_as_they_end(self):
        ticker, lines = Ticker(), []
        timings = ticker.timings(report=lines.append)
        for seconds in (30, 40):
            with timings.phase("collect"):
                ticker.now += seconds
                ticker.used += 2
                timings.command("handoff/collect", seconds, 2, True)
        with self.assertRaises(RuntimeError), timings.phase("export"):
            ticker.now += 5
            timings.command("handoff/export", 5, 1, False)
            raise RuntimeError("handoff/export failed")
        summary = timings.summary()
        self.assertEqual(summary["tick_seconds"], 75)
        self.assertEqual(summary["cpu_seconds"], 4)
        self.assertEqual(summary["phases"]["collect"],
                         {"count": 2, "failed": 0, "seconds": 70, "cpu_seconds": 4})
        self.assertEqual(summary["phases"]["export"]["failed"], 1)
        self.assertEqual(summary["commands"]["handoff/collect"]["count"], 2)
        self.assertEqual(summary["commands"]["handoff/export"]["failed"], 1)
        self.assertEqual([(line["event"], line["phase"], line["ok"], line["seconds"], line["commands"])
                          for line in lines],
                         [("boinc_batch_phase", "collect", True, 30, 1),
                          ("boinc_batch_phase", "collect", True, 40, 1),
                          ("boinc_batch_phase", "export", False, 5, 1)])
        # The summary is a copy: a later phase doesn't change a line already printed.
        summary["phases"]["collect"]["count"] = 99
        self.assertEqual(timings.summary()["phases"]["collect"]["count"], 2)

    def test_time_outside_every_phase_is_reported(self):
        ticker = Ticker()
        timings = ticker.timings()
        ticker.now += 12
        with timings.phase("collect"):
            ticker.now += 30
        ticker.now += 8
        with timings.phase("admission_wait"):
            ticker.now += 50
        summary = timings.summary()
        self.assertEqual(summary["tick_seconds"], 100)
        self.assertEqual(summary["unphased_seconds"], 20)
        self.assertEqual(summary["phases"]["admission_wait"]["seconds"], 50)

        ticker = Ticker()
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        t = batch.Transport(queue_config(), directory, timings=ticker.timings())
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            ticker.now += 70
            ticker.used += 3
            failed = "handoff" in argv and f"JOB_ID={self.J2}" in argv
            return subprocess.CompletedProcess(argv, 1 if failed else 0, "", "")

        with patch.object(batch.subprocess, "run", side_effect=run), \
                self.assertRaisesRegex(RuntimeError, "handoff/collect"):
            t.collect_batch([(self.J1, self.S1), (self.J2, self.S2)])
        summary = t.timings.summary()
        # Off: spool-out then collect per job, stopping at J2's failed collect. The nested
        # per-job collect() calls belong to the one collect phase.
        self.assertEqual(summary["phases"], {"collect": {"count": 1, "failed": 1, "seconds": 280,
                                                         "cpu_seconds": 12}})
        self.assertEqual(summary["commands"], {
            "bridge/spool-out": {"count": 2, "failed": 0, "seconds": 140, "cpu_seconds": 6},
            "handoff/collect": {"count": 2, "failed": 1, "seconds": 140, "cpu_seconds": 6},
        })

    def test_storage_calls_go_by_their_az_verb(self):
        ticker = Ticker()
        t = batch.Transport(queue_config(), Path("."), timings=ticker.timings())
        with patch.object(batch.subprocess, "run",
                          side_effect=lambda argv, **k: subprocess.CompletedProcess(argv, 0, "true", "")):
            with t.lock():
                pass
        summary = t.timings.summary()
        self.assertEqual({kind: entry["count"] for kind, entry in summary["commands"].items()},
                         {"storage exists": 1, "storage lease": 2})
        self.assertEqual(set(summary["phases"]), {"lock", "unlock"})

    def test_a_command_that_cannot_start_is_counted_as_failed(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        t = batch.Transport(queue_config(), directory, timings=Ticker().timings())
        with patch.object(batch.subprocess, "run", side_effect=OSError("no az")), \
                self.assertRaisesRegex(RuntimeError, "hand-off storage"):
            t.az("exists", "--name", "x")
        self.assertEqual(t.timings.summary()["commands"]["storage exists"]["failed"], 1)

    def test_command_failure_receipt_is_private_bounded_and_not_in_public_error(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        t = batch.Transport(queue_config(), directory)
        secret = "private-command-output"
        failed = subprocess.CompletedProcess(["secret-argv"], 17, "x" * 20000, secret)
        with patch.object(batch.subprocess, "run", return_value=failed), \
                self.assertRaises(RuntimeError) as caught:
            t.run(["secret-argv"], "handoff/collect")
        path = directory / "last-command-failure.json"
        receipt = json.loads(path.read_text())
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(receipt["returncode"], 17)
        self.assertEqual(receipt["stderr_tail"], secret)
        self.assertEqual(len(receipt["stdout_tail"]), batch.MAX_FAILURE_OUTPUT_CHARS)
        self.assertNotIn(secret, str(caught.exception))
        self.assertNotIn("secret-argv", path.read_text())
        with patch.object(batch.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "ok", "")):
            self.assertEqual(t.run([], "success"), "ok")
        self.assertEqual(json.loads(path.read_text()), receipt)

    def test_only_a_container_that_ran_and_ended_with_an_error_marks_its_step_as_ended(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        t = batch.Transport(queue_config(), directory)
        line = "error: usnm-boinc-dead-letter-1 ended with status {}; its log is in journalctl -t usnm-boinc-step\n"
        cases = [(1, "running dead-letter\n" + line.format(1), True), (1, line.format(125), False),
                 (1, line.format(137), False), (255, "Connection to host closed.\n", False),
                 (1, "error: the controller lock is not this controller's; dead-letter not run\n", False)]
        for returncode, stderr, ended in cases:
            with self.subTest(stderr=stderr), self.assertRaises(RuntimeError) as caught, \
                    patch.object(batch.subprocess, "run",
                                 return_value=subprocess.CompletedProcess([], returncode, "", stderr)):
                t.run([], "handoff/dead-letter")
            self.assertIs(caught.exception.step_ended, ended)

    def test_each_failed_dead_letter_keeps_its_own_private_receipt(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        t = batch.Transport(queue_config(), directory)
        jobs = [digit * 64 for digit in "abc"]
        with patch.object(batch, "DEAD_LETTER_RECEIPTS_KEPT", 2):
            for job in jobs:
                t.retain_failure("handoff/dead-letter", returncode=1, stderr=job)
                t.keep_dead_letter_receipt(job)
                t.keep_dead_letter_receipt(job)
        kept = directory / batch.DEAD_LETTER_RECEIPTS
        self.assertEqual(sorted(path.name for path in kept.iterdir()), [f"{job}.json" for job in jobs[1:]])
        for job in jobs[1:]:
            path = kept / f"{job}.json"
            self.assertEqual(json.loads(path.read_text())["stderr_tail"], job)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(kept.stat().st_mode & 0o777, 0o700)

    def test_a_passed_step_logs_what_the_job_checks_said(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        t = batch.Transport(queue_config(), directory)
        reason = "CI runs no page-cut job on worker 106"
        lines = [f"job {digit * 64} would be refused (preview): {reason}" for digit in "ab"]
        lines += ["usnm_b_1 would be refused (preview): pairing x is stopped: y", "another line",
                  f"job {'c' * 64} refused, no workunit made and still reserved: {reason} (build z)"]
        for stderr, expected in (("\n".join(lines) + "\n", 4), ("another line\n", None), ("", None)):
            out = io.StringIO()
            with self.subTest(stderr=stderr), contextlib.redirect_stderr(out), \
                    patch.object(batch.subprocess, "run",
                                 return_value=subprocess.CompletedProcess([], 0, "out", stderr)):
                self.assertEqual(t.run(["private-argv"], "bridge/submit-remote"), "out")
            events = [json.loads(line) for line in out.getvalue().splitlines()]
            self.assertEqual([e["total"] for e in events], [expected] if expected else [])
            if events:
                self.assertEqual(events[0]["event"], "boinc_batch_job_gate")
                self.assertEqual(events[0]["step"], "bridge/submit-remote")
                self.assertEqual(events[0]["reasons"], [
                    {"verdict": "preview", "reason": reason, "count": 2},
                    {"verdict": "preview", "reason": "pairing x is stopped: y", "count": 1},
                    {"verdict": "refused", "reason": reason + " (build z)", "count": 1},
                ])

    def test_timeout_keeps_partial_bytes_and_atomically_replaces_previous_receipt(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = directory / "last-command-failure.json"
        path.write_text("previous")
        path.chmod(0o644)
        t = batch.Transport(queue_config(), directory)
        failure = subprocess.TimeoutExpired(["private-argv"], 30, output=b"partial", stderr=b"timeout\xff")
        with patch.object(batch.subprocess, "run", side_effect=failure), \
                self.assertRaisesRegex(RuntimeError, "bridge/batch-inventory failed"):
            t.run(["private-argv"], "bridge/batch-inventory")
        receipt = json.loads(path.read_text())
        self.assertEqual(receipt["exception"], "TimeoutExpired")
        self.assertEqual(receipt["stdout_tail"], "partial")
        self.assertEqual(receipt["stderr_tail"], "timeout\ufffd")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(directory.glob(".command-failure-*")), [])

    def test_nonzero_child_with_invalid_utf8_retains_output(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        t = batch.Transport(queue_config(), directory)
        with self.assertRaisesRegex(RuntimeError, "handoff/collect failed"):
            t.run([sys.executable, "-c",
                   "import os; os.write(1,b'out\\xff'); os.write(2,b'err\\xfe'); raise SystemExit(7)"],
                  "handoff/collect")
        receipt = json.loads((directory / "last-command-failure.json").read_text())
        self.assertEqual(receipt["returncode"], 7)
        self.assertEqual(receipt["stdout_tail"], "out\ufffd")
        self.assertEqual(receipt["stderr_tail"], "err\ufffd")

    @staticmethod
    def failed_output(argv):
        """Of a step that failed for some jobs only: a spool-out says its trust list went up."""
        nonce = re.search(r"BATCH_NONCE=([0-9a-f]{32})", " ".join(argv))
        return "private-output" + (f"\nusnm-boinc: trust list current {nonce[1]}\n" if nonce else "")

    def test_batch_keeps_collecting_and_reports_later_receipt_write_failure(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        t = batch.Transport(queue_config(), directory, batch_spool_out=True)
        calls = []

        def run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 1, "", self.failed_output(argv))

        replace = batch.os.replace
        replacements = []

        def replace_receipt(source, target):
            replacements.append(target)
            if len(replacements) > 1:
                raise OSError("private-path")
            return replace(source, target)

        with patch.object(batch.subprocess, "run", side_effect=run), \
                patch.object(batch.os, "replace", side_effect=replace_receipt), \
                self.assertRaises(batch.FailureReceiptError) as caught:
            t.collect_batch([(self.J1, self.S1), (self.J2, self.S2)])
        self.assertEqual(len(calls), 3)
        self.assertIn("bridge/spool-out failed", str(caught.exception))
        self.assertIn("handoff/collect failed; private command failure receipt could not be saved",
                      str(caught.exception))
        self.assertNotIn("private-output", str(caught.exception))
        receipt = json.loads((directory / "last-command-failure.json").read_text())
        self.assertEqual(receipt["label"], "bridge/spool-out")
        self.assertEqual(list(directory.glob(".command-failure-*")), [])

    def test_receipt_write_failure_is_explicit_and_does_not_expose_output(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        t = batch.Transport(queue_config(), directory)
        failed = subprocess.CompletedProcess([], 1, "", "private-output")
        with patch.object(batch.subprocess, "run", return_value=failed), \
                patch.object(batch.os, "replace", side_effect=OSError("private-path")), \
                self.assertRaisesRegex(RuntimeError, "receipt could not be saved") as caught:
            t.run([], "handoff/collect")
        self.assertNotIn("private", str(caught.exception).replace("private command", ""))
        self.assertEqual(list(directory.glob(".command-failure-*")), [])

    def test_receipt_cleanup_failure_still_allows_remaining_batch_collection(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        t = batch.Transport(queue_config(), directory, batch_spool_out=True)
        unlink = Path.unlink
        leftover = []

        def refuse_cleanup(path, **kwargs):
            leftover.append(path)
            raise OSError("private-path")

        def fail(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, "", self.failed_output(argv))

        with patch.object(batch.subprocess, "run", side_effect=fail) as run, \
                patch.object(batch.os, "replace", side_effect=OSError("private-path")), \
                patch.object(Path, "unlink", refuse_cleanup), \
                self.assertRaises(batch.FailureReceiptError) as caught:
            t.collect_batch([(self.J1, self.S1), (self.J2, self.S2)])
        self.assertEqual(run.call_count, 3)
        self.assertIn("receipt cleanup failed", str(caught.exception))
        self.assertNotIn("private-path", str(caught.exception))
        self.assertNotIn("private-output", str(caught.exception))
        for path in leftover:
            unlink(path)

    def test_failed_lease_release_preserves_collection_receipt_loss_warning(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        t = batch.Transport(queue_config(), directory)
        replacements = []
        replace = batch.os.replace

        def replace_receipt(source, target):
            replacements.append(target)
            if len(replacements) == 1:
                raise OSError("private-path")
            return replace(source, target)

        with patch.object(t, "_acquire", return_value="lease"), \
                patch.object(batch.subprocess, "run",
                             return_value=subprocess.CompletedProcess([], 1, "", "private-output")) as run, \
                patch.object(batch.os, "replace", side_effect=replace_receipt), \
                self.assertRaises(batch.FailureReceiptError) as caught:
            with t.lock():
                t.run([], "handoff/collect")
        self.assertEqual(run.call_count, 2)
        self.assertIn("handoff/collect failed; private command failure receipt could not be saved",
                      str(caught.exception))
        self.assertIn("hand-off storage failed", str(caught.exception))
        self.assertNotIn("private-output", str(caught.exception))
        receipt = json.loads((directory / "last-command-failure.json").read_text())
        self.assertEqual(receipt["label"], "hand-off storage")

    def test_the_tick_line_carries_the_timings(self):
        fake = Fake()
        self.assertNotIn("timings", batch.tick(config(), {}, fake, lambda: None, NOW))
        fake = Fake()
        fake.timings = Ticker().timings()
        fake.timings.command("handoff/export", 50, 1, True)
        event = batch.tick(config(), {}, fake, lambda: None, NOW)
        self.assertEqual(event["timings"]["commands"]["handoff/export"]["count"], 1)

    def test_a_broken_log_stream_never_strands_the_lease(self):
        def broken(line):
            raise BrokenPipeError()

        t = batch.Transport(queue_config(), Path("."), timings=Ticker().timings(report=broken))
        with patch.object(t, "az", return_value="true") as az:
            with t.lock():
                pass
        self.assertEqual(az.call_args.args[:2], ("lease", "release"))
        # A failing tick still releases.
        with patch.object(t, "_acquire", return_value="lease-id"), \
                patch.object(t, "az", return_value="") as az, self.assertRaises(RuntimeError):
            with t.lock():
                raise RuntimeError("tick failed")
        self.assertEqual(az.call_args.args[:2], ("lease", "release"))

    def test_a_successful_line_counts_the_lease_release(self):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(batch, "load_config", return_value=queue_config()), \
                patch.object(batch, "digest", return_value="x"), \
                patch.object(batch.Transport, "az", return_value="true"), \
                patch.object(batch, "tick", return_value={"event": "boinc_batch_tick"}), \
                tempfile.TemporaryDirectory() as d:
            (Path(d) / "state.json").write_text(json.dumps({"config_sha256": "x"}))
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(batch.main(["--config", "c.json", "--state-dir", d, "--apply"]), 0)
        timings = json.loads(out.getvalue())["timings"]
        self.assertEqual(set(timings["phases"]), {"lock", "unlock"})
        phases = [json.loads(line)["phase"] for line in err.getvalue().splitlines()]
        self.assertEqual(phases, ["lock", "unlock"])

    def test_sigterm_stops_the_tick_with_the_lease_released_and_a_failure_line(self):
        def terminated(*args, **kwargs):
            os.kill(os.getpid(), signal.SIGTERM)
            # A second one while the first unwinds is ignored.
            os.kill(os.getpid(), signal.SIGTERM)
            self.fail("the tick went on after SIGTERM")

        def step_that_swallows_errors(*args, **kwargs):
            try:
                terminated()
            except Exception:
                self.fail("SIGTERM was taken for a step failure")

        earlier = signal.getsignal(signal.SIGTERM)
        for tick in (terminated, step_that_swallows_errors):
            out, err = io.StringIO(), io.StringIO()
            with patch.object(batch, "load_config", return_value=queue_config()), \
                    patch.object(batch, "digest", return_value="x"), \
                    patch.object(batch.Transport, "az", return_value="true") as az, \
                    patch.object(batch, "tick", side_effect=tick), \
                    tempfile.TemporaryDirectory() as d:
                (Path(d) / "state.json").write_text(json.dumps({"config_sha256": "x"}))
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(batch.main(["--config", "c.json", "--state-dir", d, "--apply"]), 143)
                self.assertFalse((Path(d) / batch.OWN_LEASE_RECORD).exists())
            self.assertEqual(az.call_args_list[-1].args[:2], ("lease", "release"))
            self.assertEqual(out.getvalue(), "")
            failure = json.loads(err.getvalue().splitlines()[-1])
            self.assertEqual((failure["event"], failure["error"]), ("boinc_batch_failure", "terminated by SIGTERM"))
            self.assertIs(signal.getsignal(signal.SIGTERM), earlier)

    def test_a_sigterm_during_the_lease_release_waits_for_the_release(self):
        # Raised in the middle of the release, it left the infinite lease held with nothing to try
        # again. The release ends first, then the tick ends as terminated.
        earlier = signal.getsignal(signal.SIGTERM)
        for release_fails in (False, True):
            done = []

            def az(*args, **kwargs):
                if args[:2] == ("lease", "release"):
                    os.kill(os.getpid(), signal.SIGTERM)
                    os.kill(os.getpid(), signal.SIGTERM)
                    done.append("release")
                    if release_fails:
                        raise RuntimeError("hand-off storage failed")
                return "true"

            out, err = io.StringIO(), io.StringIO()
            with self.subTest(release_fails=release_fails), \
                    patch.object(batch, "load_config", return_value=queue_config()), \
                    patch.object(batch, "digest", return_value="x"), \
                    patch.object(batch.Transport, "az", side_effect=az), \
                    patch.object(batch, "tick", return_value={}), \
                    tempfile.TemporaryDirectory() as d:
                (Path(d) / "state.json").write_text(json.dumps({"config_sha256": "x"}))
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(batch.main(["--config", "c.json", "--state-dir", d, "--apply"]), 143)
                self.assertEqual(done, ["release"])
                # The record goes only when the release went through.
                self.assertEqual((Path(d) / batch.OWN_LEASE_RECORD).exists(), release_fails)
                failure = json.loads(err.getvalue().splitlines()[-1])
                self.assertEqual((failure["event"], failure["error"]),
                                 ("boinc_batch_failure", "terminated by SIGTERM"))
                self.assertIs(signal.getsignal(signal.SIGTERM), earlier)
                self.assertEqual(batch.SIGTERM_STATE, {"deferred": 0, "pending": False, "received": False})

    def test_a_sigterm_between_the_tick_and_the_deferral_still_releases_the_lease(self):
        # After the tick's work and before the release's deferral began, Terminated was raised
        # with nothing released. The release now runs once, whole, before the tick ends.
        deferred = batch.sigterm_deferred
        for release_fails in (False, True):
            entered, released = [], []

            @contextlib.contextmanager
            def signalled_first():
                entered.append(1)
                if len(entered) == 1:
                    os.kill(os.getpid(), signal.SIGTERM)
                    self.fail("SIGTERM did not arrive before the deferral")
                with deferred():
                    yield

            def az(*args, **kwargs):
                if args[:2] == ("lease", "release"):
                    released.append(1)
                    if release_fails:
                        raise RuntimeError("hand-off storage failed")
                return "true"

            err = io.StringIO()
            with self.subTest(release_fails=release_fails), \
                    patch.object(batch, "load_config", return_value=queue_config()), \
                    patch.object(batch, "digest", return_value="x"), \
                    patch.object(batch, "sigterm_deferred", signalled_first), \
                    patch.object(batch.Transport, "az", side_effect=az), \
                    patch.object(batch, "tick", return_value={}), \
                    tempfile.TemporaryDirectory() as d:
                (Path(d) / "state.json").write_text(json.dumps({"config_sha256": "x"}))
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    self.assertEqual(batch.main(["--config", "c.json", "--state-dir", d, "--apply"]), 143)
                self.assertEqual((len(entered), len(released)), (2, 1))
                self.assertEqual((Path(d) / batch.OWN_LEASE_RECORD).exists(), release_fails)
                self.assertEqual(json.loads(err.getvalue().splitlines()[-1])["error"], "terminated by SIGTERM")

    def test_a_release_that_fails_after_a_sigterm_in_the_tick_still_ends_as_terminated(self):
        # The release's error took the place of Terminated and the tick exited 1 with no
        # termination line. Both lines are written now, the error's first, and the exit is 143.
        def az(*args, **kwargs):
            if args[:2] == ("lease", "release"):
                raise RuntimeError("hand-off storage failed")
            return "true"

        def terminated(*args, **kwargs):
            os.kill(os.getpid(), signal.SIGTERM)
            self.fail("the tick went on after SIGTERM")

        err = io.StringIO()
        with patch.object(batch, "load_config", return_value=queue_config()), \
                patch.object(batch, "digest", return_value="x"), \
                patch.object(batch.Transport, "az", side_effect=az), \
                patch.object(batch, "tick", side_effect=terminated), \
                tempfile.TemporaryDirectory() as d:
            (Path(d) / "state.json").write_text(json.dumps({"config_sha256": "x"}))
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                self.assertEqual(batch.main(["--config", "c.json", "--state-dir", d, "--apply"]), 143)
            self.assertTrue((Path(d) / batch.OWN_LEASE_RECORD).exists())
        lines = [json.loads(line) for line in err.getvalue().splitlines()]
        self.assertEqual([line["event"] for line in lines[-2:]], ["boinc_batch_failure"] * 2)
        self.assertEqual([line["error"] for line in lines[-2:]],
                         ["hand-off storage failed", "terminated by SIGTERM"])
        self.assertEqual(batch.SIGTERM_STATE, {"deferred": 0, "pending": False, "received": False})

    def test_a_sigterm_before_the_summary_still_says_which_pauses_were_cleared(self):
        # The termination line was built apart from the failure line and left out what the state
        # still owes: the cleared pause, the held results.
        pending = {"at": 1700000000, "paused_at": 1699990000, "reason": "collect left a native result unpublished",
                   "count": 4}

        def clears_then_terminated(config, state, transport, persist, **kwargs):
            state["native_pause_clear_pending"] = [pending]
            state["held_since"] = {"job": time.time() - 60}
            persist()
            os.kill(os.getpid(), signal.SIGTERM)
            self.fail("the tick went on after SIGTERM")

        out, err = io.StringIO(), io.StringIO()
        with patch.object(batch, "load_config", return_value=queue_config()), \
                patch.object(batch, "digest", return_value="x"), \
                patch.object(batch.Transport, "az", return_value="true"), \
                patch.object(batch, "tick", side_effect=clears_then_terminated), \
                tempfile.TemporaryDirectory() as d:
            (Path(d) / "state.json").write_text(json.dumps({"config_sha256": "x"}))
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(batch.main(["--config", "c.json", "--state-dir", d, "--apply"]), 143)
            state = json.loads((Path(d) / "state.json").read_text())
        failure = json.loads(err.getvalue().splitlines()[-1])
        self.assertEqual((out.getvalue(), failure["error"]), ("", "terminated by SIGTERM"))
        self.assertEqual(failure["native_pause_cleared"], [pending])
        self.assertEqual(failure["collection_held"], 1)
        self.assertIn("unlock", failure["timings"]["phases"])
        # Still owed on disk: the next tick that finishes alerts it.
        self.assertEqual(state["native_pause_clear_pending"], [pending])

    def test_main_drops_the_owed_pause_clear_alert_only_after_the_lock_is_released_and_the_summary_is_out(self):
        pending = {"at": 1700000000, "paused_at": 1699990000, "reason": "collect left a native result unpublished",
                   "count": 4}
        cleared = {"event": "boinc_batch_tick", "alerts": [{"code": "native_pause_cleared", **pending}]}

        class Releasing:
            release_fails = False

            def __init__(self, timings):
                self.timings = timings

            @contextlib.contextmanager
            def lock(self):
                yield
                if self.release_fails:
                    raise RuntimeError("hand-off storage failed; inspect the execution privately before retrying")

        class Closed(io.StringIO):
            def flush(self):
                raise OSError("stdout is gone")

        def run(out):
            err = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = batch.main(["--config", "c.json", "--state-dir", d, "--apply"])
            state = json.loads((Path(d) / "state.json").read_text())
            return code, state, [json.loads(line) for line in err.getvalue().splitlines()]

        with patch.object(batch, "load_config", return_value=queue_config()), \
                patch.object(batch, "Transport", side_effect=lambda *a, **k: Releasing(k["timings"])), \
                patch.object(batch, "digest", return_value="x"), \
                patch.object(batch, "tick", return_value=dict(cleared)), \
                tempfile.TemporaryDirectory() as d:
            (Path(d) / "state.json").write_text(json.dumps(
                {"config_sha256": "x", "native_pause_clear_pending": pending}))
            # The lease release fails after the tick: no summary, so the marker stays and the
            # failure line says the pause was cleared.
            Releasing.release_fails = True
            out = io.StringIO()
            code, state, lines = run(out)
            self.assertEqual((code, out.getvalue()), (1, ""))
            self.assertEqual(state["native_pause_clear_pending"], pending)
            self.assertEqual(lines[-1]["native_pause_cleared"], [pending])
            # The summary can't be written out: the same.
            Releasing.release_fails = False
            code, state, lines = run(Closed())
            self.assertEqual(code, 1)
            self.assertEqual(state["native_pause_clear_pending"], pending)
            self.assertEqual(lines[-1]["native_pause_cleared"], [pending])
            # Released and written: acknowledged, on disk.
            out = io.StringIO()
            code, state, lines = run(out)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out.getvalue())["alerts"][0]["code"], "native_pause_cleared")
            self.assertNotIn("native_pause_clear_pending", state)

    def test_main_prints_phases_and_a_failed_tick_says_how_far_it_got(self):
        class Failing:
            def __init__(self, timings):
                self.timings = timings

            @contextlib.contextmanager
            def lock(self):
                with self.timings.phase("collect"):
                    self.timings.command("handoff/collect", 70, 3, False)
                    raise RuntimeError("handoff/collect failed; inspect the execution privately before retrying")
                yield

        with patch.object(batch, "load_config", return_value=queue_config()), \
                patch.object(batch, "Transport", side_effect=lambda *a, **k: Failing(k["timings"])), \
                patch.object(batch, "digest", return_value="x"), \
                tempfile.TemporaryDirectory() as d:
            (Path(d) / "state.json").write_text(json.dumps({"config_sha256": "x"}))
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(batch.main(["--config", "c.json", "--state-dir", d, "--apply"]), 1)
        phase, failure = [json.loads(line) for line in err.getvalue().splitlines()]
        self.assertEqual((phase["event"], phase["phase"], phase["ok"], phase["commands"]),
                         ("boinc_batch_phase", "collect", False, 1))
        self.assertEqual(failure["event"], "boinc_batch_failure")
        self.assertIn("handoff/collect failed", failure["error"])
        self.assertEqual(failure["timings"]["commands"]["handoff/collect"]["failed"], 1)


class QueueTransportTests(unittest.TestCase):
    def setUp(self):
        self.config = queue_config()
        self.transport = batch.Transport(self.config, Path("."))

    def test_claim_step_variables_and_nonce(self):
        sent = {}

        def step(target, name, **variables):
            sent.update(target=target, name=name, **variables)

        summary = {"schema_version": 1, "nonce": None, "claims": [message(1)]}

        def blob(name):
            self.assertEqual(name, "scheduler/claims.json")
            return {**summary, "nonce": sent["CLAIM_NONCE"]}

        with patch.object(self.transport, "step", side_effect=step), \
                patch.object(self.transport, "blob", side_effect=blob):
            self.assertEqual(self.transport.claim(3), [message(1)])
        self.assertEqual((sent["target"], sent["name"]), ("handoff", "claim"))
        self.assertEqual((sent["CLAIM_MAX"], sent["CLAIM_QUEUES"], sent["CLAIM_LEASE_HOURS"]),
                         (3, "ocr-bulk", 96))
        self.assertEqual(sent["HANDOFF_MANIFEST"], "v1/manifest.parquet")
        self.assertNotIn("CLAIM_LANGUAGES", sent)
        with patch.object(self.transport, "step"), \
                patch.object(self.transport, "blob", return_value={**summary, "nonce": "other"}), \
                self.assertRaisesRegex(ValueError, "stale/concurrent"):
            self.transport.claim(1)

    def claim_past_sync_lock(self, busy_steps, count, step_seconds=40):
        """claim(count) where the steps numbered in busy_steps (from 1) find ocr-sync's lock held:
        the claims, the steps' CLAIM_MAX, the pauses and the events' sync_lock_busy."""
        sent, steps, pauses, clock = {}, [], [], [0.0]
        full = [message(i) for i in range(batch.WIDE_STEP_IDS)]

        def step(target, name, **variables):
            sent.update(variables)
            steps.append(variables["CLAIM_MAX"])
            clock[0] += step_seconds(len(steps)) if callable(step_seconds) else step_seconds

        def sleep(seconds):
            pauses.append(seconds)
            clock[0] += seconds

        def blob(name):
            busy = len(steps) in busy_steps
            return {"schema_version": 1, "nonce": sent["CLAIM_NONCE"], "received": 0 if busy else 500,
                    "budget_spent": False, "sync_lock_busy": busy, "claims": [] if busy else full}

        err = io.StringIO()
        with patch.object(self.transport, "step", side_effect=step), \
                patch.object(self.transport, "blob", side_effect=blob), \
                patch.object(batch.time, "sleep", side_effect=sleep), \
                patch.object(batch.time, "monotonic", side_effect=lambda: clock[0]), \
                contextlib.redirect_stderr(err):
            claims = self.transport.claim(count)
        events = [json.loads(line)["sync_lock_busy"] for line in err.getvalue().splitlines()
                  if '"boinc_batch_claim_step"' in line]
        return claims, steps, pauses, events

    def retire_past_sync_lock(self, busy_steps, step_seconds=100, **asked):
        """retire_settled(**asked) where the steps numbered in busy_steps (from 1) find ocr-sync's
        lock held: its summary, or the error it raised; the steps' nonces; and the pauses."""
        nonces, pauses, clock = [], [], [0.0]

        def step(target, name, **variables):
            nonces.append(variables["RETIRE_NONCE"])
            clock[0] += step_seconds

        def sleep(seconds):
            pauses.append(seconds)
            clock[0] += seconds

        def blob(name):
            return {"schema_version": 1, "nonce": nonces[-1], "confirm": True, "settled": [], "refused": [],
                    **({"sync_lock_busy": True} if len(nonces) in busy_steps else {})}

        with patch.object(self.transport, "step", side_effect=step), \
                patch.object(self.transport, "blob", side_effect=blob), \
                patch.object(batch.time, "sleep", side_effect=sleep), \
                patch.object(batch.time, "monotonic", side_effect=lambda: clock[0]):
            try:
                result = self.transport.retire_settled(confirm=True, **asked)
            except RuntimeError as error:
                result = error
        return result, nonces, pauses

    def test_rereads_wait_for_the_sync_lock_between_steps(self):
        asked = {"claims": [("doc", "a" * 64, "b" * 64)], "rereads": [("doc", "c" * 64, "at", "b" * 64)]}
        summary, nonces, pauses = self.retire_past_sync_lock({1, 2}, **asked)
        self.assertNotIn("sync_lock_busy", summary)
        self.assertEqual(len(set(nonces)), 3)
        self.assertEqual(pauses, [batch.SYNC_LOCK_PAUSE_SECONDS] * 2)
        # A lock that stays held ends in an error, as a failed step does.
        error, nonces, pauses = self.retire_past_sync_lock(range(1, 1000), **asked)
        self.assertRegex(str(error), "holds the ocr-sync lock")
        self.assertLess(len(pauses) * (100 + batch.SYNC_LOCK_PAUSE_SECONDS), batch.SYNC_LOCK_WAIT_SECONDS)

    def test_a_hand_off_lock_wait_is_not_counted_against_a_reread(self):
        # 900 s for the hand-off lock, then 30 s of the sync: asked again, not failed.
        asked = {"claims": [("doc", "a" * 64, "b" * 64)], "rereads": [("doc", "c" * 64, "at", "b" * 64)]}
        summary, nonces, pauses = self.retire_past_sync_lock({1}, step_seconds=930, **asked)
        self.assertNotIn("sync_lock_busy", summary)
        self.assertEqual((len(nonces), pauses), (2, [batch.SYNC_LOCK_PAUSE_SECONDS]))
        # Long waits for both locks at every step still end.
        error, nonces, pauses = self.retire_past_sync_lock(range(1, 1000), step_seconds=930, **asked)
        self.assertRegex(str(error), "holds the ocr-sync lock")

    def test_settled_claims_do_not_wait_for_the_sync_lock(self):
        error, nonces, pauses = self.retire_past_sync_lock(
            {1}, claims=[], settled=[("doc", "a" * 64, "at", "b" * 64)])
        self.assertRegex(str(error), "holds the ocr-sync lock")
        self.assertEqual((len(nonces), pauses), (1, []))

    def test_a_claim_step_that_found_the_sync_lock_held_is_asked_again(self):
        claims, steps, pauses, events = self.claim_past_sync_lock({1, 2}, batch.WIDE_STEP_IDS * 2)
        self.assertEqual(len(claims), batch.WIDE_STEP_IDS * 2)
        self.assertEqual(steps, [batch.WIDE_STEP_IDS] * 4)
        self.assertEqual(pauses, [batch.SYNC_LOCK_PAUSE_SECONDS] * 2)
        self.assertEqual(events, [True, True, False, False])
        # The export may go on: the lock was free at the last step.
        self.assertFalse(self.transport.sync_lock_busy)

    def test_a_hand_off_lock_wait_is_not_counted_as_waiting_for_the_sync(self):
        # 900 s for the hand-off lock, then 30 s of the sync: asked again, and the export goes on.
        claims, steps, pauses, events = self.claim_past_sync_lock(
            {1}, batch.WIDE_STEP_IDS, step_seconds=lambda n: 930 if n == 1 else 40)
        self.assertEqual(len(claims), batch.WIDE_STEP_IDS)
        self.assertEqual(events, [True, False])
        self.assertFalse(self.transport.sync_lock_busy)
        # Long waits for both locks at every step still end the claim.
        claims, steps, pauses, events = self.claim_past_sync_lock(
            range(1, 1000), batch.WIDE_STEP_IDS, step_seconds=930)
        self.assertEqual((claims, len(steps)), ([], 2))
        self.assertTrue(self.transport.sync_lock_busy)

    def test_a_claim_that_holds_pages_does_not_wait_for_the_sync_lock(self):
        # The lock is free again at step 4, but the pages in hand go out first.
        claims, steps, pauses, events = self.claim_past_sync_lock({3}, batch.WIDE_STEP_IDS * 4)
        self.assertEqual(len(claims), batch.WIDE_STEP_IDS * 2)
        self.assertEqual((len(steps), pauses, events), (3, [], [False, False, True]))
        # The tick keeps its collect short, so the next claim comes soon.
        self.assertTrue(self.transport.sync_lock_busy)

    def test_a_claim_gives_up_on_a_sync_lock_that_stays_held(self):
        # Not a failure, and the event says why.
        claims, steps, pauses, events = self.claim_past_sync_lock(range(1, 1000), batch.WIDE_STEP_IDS * 3)
        self.assertEqual(claims, [])
        self.assertTrue(self.transport.sync_lock_busy)
        self.assertEqual(events, [True] * len(steps))
        # The busy steps count, the last one too, and none starts once the time is spent.
        pause = batch.SYNC_LOCK_PAUSE_SECONDS
        self.assertEqual(len(pauses), len(steps) - 1)
        self.assertLess(len(pauses) * (40 + pause), batch.SYNC_LOCK_WAIT_SECONDS)
        self.assertGreaterEqual(len(pauses) * (40 + pause) + 40 + pause, batch.SYNC_LOCK_WAIT_SECONDS)

    def test_a_sigterm_in_a_later_claim_step_carries_the_claims_out(self):
        full = [message(i) for i in range(batch.WIDE_STEP_IDS)]
        with patch.object(self.transport, "claim_step", side_effect=[full, batch.Terminated()]), \
                self.assertRaises(batch.Terminated) as caught:
            self.transport.claim(batch.WIDE_STEP_IDS * 2)
        self.assertEqual(caught.exception.claims, full)

    def test_waiting_on_the_sync_lock_is_not_claiming_time(self):
        # Three waits of 280 s, then four steps of 250 s: past CLAIM_SECONDS only with the waits.
        claims, steps, _, _ = self.claim_past_sync_lock(set(range(1, 4)), batch.WIDE_STEP_IDS * 4,
                                                        step_seconds=250)
        self.assertEqual(len(claims), batch.WIDE_STEP_IDS * 4)
        self.assertEqual(len(steps), 7)

    def test_claim_recovery_preserves_later_receipt_write_warning(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        transport = batch.Transport(self.config, directory)
        failed = subprocess.CompletedProcess([], 1, "", "private-output")
        replace = batch.os.replace
        replacements = []

        def replace_receipt(source, target):
            replacements.append(target)
            if len(replacements) > 1:
                raise OSError("private-path")
            return replace(source, target)

        with patch.object(batch.subprocess, "run", return_value=failed) as run, \
                patch.object(batch.os, "replace", side_effect=replace_receipt), \
                self.assertRaises(batch.FailureReceiptError) as caught:
            transport.claim(1)
        self.assertEqual(run.call_count, 2)
        self.assertIn("handoff/claim failed", str(caught.exception))
        self.assertIn("receipt could not be saved", str(caught.exception))
        self.assertNotIn("private-output", str(caught.exception))
        receipt = json.loads((directory / "last-command-failure.json").read_text())
        self.assertEqual(receipt["label"], "handoff/claim")

    def test_claim_languages_reach_the_claim_step(self):
        sent = {}
        self.transport.config["claim_languages"] = ["eng", "fra"]

        def step(target, name, **variables):
            sent.update(variables)

        def blob(name):
            return {"schema_version": 1, "nonce": sent["CLAIM_NONCE"], "claims": []}

        with patch.object(self.transport, "step", side_effect=step), \
                patch.object(self.transport, "blob", side_effect=blob):
            self.assertEqual(self.transport.claim(2), [])
        self.assertEqual(sent["CLAIM_LANGUAGES"], "eng,fra")

    def test_claim_language_flag_widens_claim_languages_without_changing_the_digest(self):
        cfg = queue_config()
        del cfg["pages"]
        cfg["claim_languages"] = ["eng", "deu"]
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f, \
                tempfile.TemporaryDirectory() as state:
            json.dump(cfg, f); f.flush()
            shown = []
            for flags in ([], ["--claim-language", "srp"]):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(batch.main(["--config", f.name, "--state-dir", state, *flags]), 0)
                shown.append(json.loads(out.getvalue()))
            self.assertEqual(shown[0]["claim_languages"], ["eng", "deu"])
            self.assertEqual(shown[1]["claim_languages"], ["eng", "deu", "srp"])
            self.assertEqual(shown[0]["config_sha256"], shown[1]["config_sha256"])
            for bad in (["--claim-language", "deu"], ["--claim-language", "sr"],
                        ["--claim-language", "srp", "--claim-language", "srp"]):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(batch.main(["--config", f.name, "--state-dir", state, *bad]), 1)
                self.assertIn("--claim-language", err.getvalue())
            seen = {}
            fake = Fake()
            fake.lock = contextlib.nullcontext
            with patch.object(batch, "Transport", return_value=fake) as transport, \
                    patch.object(batch, "tick", side_effect=lambda *a, **k: {}), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(batch.main(["--config", f.name, "--state-dir", state, "--apply",
                                             "--claim-language", "srp"]), 0)
            self.assertEqual(transport.call_args.kwargs["extra_claim_languages"], ("srp",))
        # A plan without claim_languages already takes every language: the flag can't narrow it.
        del cfg["claim_languages"]
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f, \
                tempfile.TemporaryDirectory() as state:
            json.dump(cfg, f); f.flush()
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(batch.main(["--config", f.name, "--state-dir", state,
                                             "--claim-language", "srp"]), 1)
            self.assertIn("needs a queue plan with claim_languages", err.getvalue())

    def test_extra_claim_languages_reach_the_claim_step(self):
        sent = {}
        self.config["claim_languages"] = ["eng", "deu"]
        transport = batch.Transport(self.config, Path("."), extra_claim_languages=("srp",))

        def step(target, name, **variables):
            sent.update(variables)

        def blob(name):
            return {"schema_version": 1, "nonce": sent["CLAIM_NONCE"], "claims": []}

        with patch.object(transport, "step", side_effect=step), \
                patch.object(transport, "blob", side_effect=blob):
            self.assertEqual(transport.claim(2), [])
        self.assertEqual(sent["CLAIM_LANGUAGES"], "eng,deu,srp")
        self.assertEqual(self.config["claim_languages"], ["eng", "deu"])
        for bad in (("deu",), ("srp", "srp"), ("SRP",)):
            with self.assertRaisesRegex(ValueError, "--claim-language"):
                batch.Transport(self.config, Path("."), extra_claim_languages=bad)
        del self.config["claim_languages"]
        with self.assertRaisesRegex(ValueError, "--claim-language"):
            batch.Transport(self.config, Path("."), extra_claim_languages=("srp",))

    def test_skip_claim_language_narrows_the_claim_step(self):
        sent = {}
        self.config["claim_languages"] = ["eng", "deu"]
        transport = batch.Transport(self.config, Path("."), extra_claim_languages=("srp",),
                                    skip_claim_languages=("deu",))

        def step(target, name, **variables):
            sent.update(variables)

        def blob(name):
            return {"schema_version": 1, "nonce": sent["CLAIM_NONCE"], "claims": []}

        with patch.object(transport, "step", side_effect=step), \
                patch.object(transport, "blob", side_effect=blob):
            self.assertEqual(transport.claim(2), [])
        self.assertEqual(sent["CLAIM_LANGUAGES"], "eng,srp")
        self.assertEqual(self.config["claim_languages"], ["eng", "deu"])
        # Only languages the claim takes, at most once, and never all of them.
        for bad in (("fra",), ("deu", "deu"), ("eng", "deu", "srp")):
            with self.assertRaisesRegex(ValueError, "--skip-claim-language"):
                batch.Transport(self.config, Path("."), extra_claim_languages=("srp",), skip_claim_languages=bad)
        del self.config["claim_languages"]
        with self.assertRaisesRegex(ValueError, "--skip-claim-language"):
            batch.Transport(self.config, Path("."), skip_claim_languages=("deu",))

    def test_skip_claim_language_flag_keeps_the_digest(self):
        cfg = queue_config()
        del cfg["pages"]
        cfg["claim_languages"] = ["eng", "deu"]
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f, \
                tempfile.TemporaryDirectory() as state:
            json.dump(cfg, f); f.flush()
            shown = []
            for flags in ([], ["--skip-claim-language", "deu"]):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(batch.main(["--config", f.name, "--state-dir", state, *flags]), 0)
                shown.append(json.loads(out.getvalue()))
            self.assertEqual(shown[1]["claim_languages"], ["eng"])
            self.assertEqual(shown[1]["skip_claim_languages"], ["deu"])
            self.assertEqual(shown[0]["config_sha256"], shown[1]["config_sha256"])
            for bad in (["--skip-claim-language", "fra"],
                        ["--skip-claim-language", "eng", "--skip-claim-language", "deu"],
                        ["--skip-claim-language", "deu", "--skip-claim-language", "deu"]):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(batch.main(["--config", f.name, "--state-dir", state, *bad]), 1)
                self.assertIn("--skip-claim-language", err.getvalue())
            fake = Fake()
            fake.lock = contextlib.nullcontext
            with patch.object(batch, "Transport", return_value=fake) as transport, \
                    patch.object(batch, "tick", side_effect=lambda *a, **k: {}), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(batch.main(["--config", f.name, "--state-dir", state, "--apply",
                                             "--skip-claim-language", "deu"]), 0)
            self.assertEqual(transport.call_args.kwargs["skip_claim_languages"], ("deu",))

    def test_a_failed_claim_step_still_returns_the_claims_it_made(self):
        def step(*args, **kwargs):
            raise RuntimeError("handoff/claim failed")

        def blob(name):
            return {"schema_version": 1, "nonce": nonce["value"], "claims": [message(1)]}

        nonce = {}
        original = batch.uuid.uuid4
        with patch.object(self.transport, "step", side_effect=step), \
                patch.object(self.transport, "blob", side_effect=blob):
            with patch.object(batch.uuid, "uuid4") as make:
                make.return_value = original()
                nonce["value"] = make.return_value.hex
                with self.assertRaises(batch.ClaimFailed) as caught:
                    self.transport.claim(2)
        self.assertEqual(caught.exception.claims, [message(1)])
        # No summary: the plain failure, nothing to keep.
        with patch.object(self.transport, "step", side_effect=step), \
                patch.object(self.transport, "blob", side_effect=RuntimeError("no blob")), \
                self.assertRaisesRegex(RuntimeError, "claim failed"):
            self.transport.claim(2)

    def test_push_pages_reads_what_the_script_reports(self):
        base = "keep/test_batch/sn12345678/1900-01-01/1/"
        # The script takes a page without "keep/", prints the pushed path with it, and names a
        # missing page without it.
        output = f"pushed {base}1.jp2\nmissing {base[5:]}2\n"
        with patch.object(self.transport, "run", return_value=output) as run:
            found, missing, truncated = self.transport.push_pages([base + "1", base + "2"])
        self.assertEqual((found, missing, truncated), ({base + "1": base + "1.jp2"}, [base + "2"], {}))
        argv = run.call_args.args[0]
        pages = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--keep-page"]
        self.assertEqual(pages, [base[5:] + "1", base[5:] + "2"])
        self.assertEqual(run.call_args.kwargs["ok"], (0, 3))
        # A page the script said nothing about is an error, not a quiet skip.
        with patch.object(self.transport, "run", return_value=f"pushed {base}1.jp2\n"), \
                self.assertRaisesRegex(ValueError, "account for every"):
            self.transport.push_pages([base + "1", base + "2"])

    def test_push_pages_against_the_real_push_script(self):
        directory = Path(tempfile.mkdtemp(prefix="push-test-"))
        try:
            scans, manifests = directory / "scans", directory / "manifests"
            vectors = {v["name"]: v for v in json.loads(
                (batch.REPO / "fixtures/jp2-truncation-vectors.json").read_text())}
            cut = vectors["encoded one tile: last 9 bytes cut"]
            for number, ext, data in ((1, "jp2", bytes.fromhex(vectors["encoded one tile: complete"]["hex"])),
                                      (3, "jpg", b"scan"), (4, "jp2", bytes.fromhex(cut["hex"]))):
                scan = scans / "keep/test_batch/sn12345678/1900-01-01/1" / f"{number}.{ext}"
                scan.parent.mkdir(parents=True, exist_ok=True)
                scan.write_bytes(data)
                # As the fetcher records it: only a scan that matches is judged.
                Path(f"{scan}.json").write_text(json.dumps({
                    "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                    **({"format": "jp2", "md5": hashlib.md5(data, usedforsecurity=False).hexdigest()} if ext == "jp2" else {})}))
            (manifests / "v1").mkdir(parents=True)
            (manifests / "v1/manifest.parquet").write_bytes(b"manifest")
            bin_dir = directory / "bin"
            bin_dir.mkdir()
            az = bin_dir / "az"
            az.write_text('#!/usr/bin/env bash\n[ "$3" = show ] && exit 1\nexit 0\n')
            az.chmod(0o755)
            config = {**self.config, "scans_root": str(scans), "manifests_root": str(manifests),
                      "push_command": [str(batch.REPO / "scripts/ocr-node/push-boinc-scan.sh")]}
            transport = batch.Transport(config, directory)
            base = "keep/test_batch/sn12345678/1900-01-01/1/"
            pages = [base + "1", base + "2", base + "3", base + "4"]
            with patch.dict(batch.os.environ, {"PATH": f"{bin_dir}:{batch.os.environ['PATH']}"}):
                found, missing, truncated = transport.push_pages(pages)
                self.assertEqual(found, {base + "1": base + "1.jp2", base + "3": base + "3.jpg",
                                         base + "4": base + "4.jp2"})
                self.assertEqual((missing, truncated), ([base + "2"], {}))
                # #1457: checked, the JP2 LoC holds cut short is named and not pushed.
                transport = batch.Transport(config, directory, skip_truncated=True)
                found, missing, truncated = transport.push_pages(pages)
            self.assertEqual(found, {base + "1": base + "1.jp2", base + "3": base + "3.jpg"})
            self.assertEqual((missing, truncated), ([base + "2"], {base + "4": cut["reason"]}))
        finally:
            import shutil
            shutil.rmtree(directory)

    def test_queue_export_passes_claims_and_one_batch_per_step(self):
        pages = [{"page": "sn12345678/1900-01-01/ed-1/seq-1", "batch": "aa_one",
                  "scan": "/tank/ocr/scans/keep/aa_one/sn12345678/1900-01-01/1/1.jp2"},
                 {"page": "sn12345678/1900-01-01/ed-1/seq-2", "batch": "bb_two",
                  "scan": "/tank/ocr/scans/keep/bb_two/sn12345678/1900-01-01/1/2.jp2"}]
        with patch.object(self.transport, "run", return_value="") as run:
            self.transport.export(pages, ["a" * 64])
        argvs = [call.args[0] for call in run.call_args_list]
        self.assertEqual(len(argvs), 2)  # no --scan push here: the scans went up when claimed
        self.assertTrue(all("HANDOFF_CLAIMS=1" in argv for argv in argvs))
        self.assertIn("HANDOFF_BATCH=aa_one", argvs[0])
        self.assertIn("HANDOFF_BATCH=bb_two", argvs[1])
        self.assertTrue(all("--scan" not in argv for argv in argvs))

    def test_steps_use_the_azure_launcher_by_default(self):
        with patch.object(self.transport, "run", return_value="") as run:
            self.transport.step("bridge", "submit", JOB_ID="a" * 64)
        argv = run.call_args.args[0]
        self.assertEqual(argv[:2], ["bash", str(batch.REPO / "boinc/scripts/start-boinc-bridge.sh")])
        self.assertEqual(argv[2:], ["--env", "dev", "--target", "bridge", "--step", "submit",
                                    "--wait-mins", "30", "--var", "JOB_ID=" + "a" * 64])

    def test_step_command_replaces_the_launcher(self):
        cfg = copy.deepcopy(self.config)
        cfg["step_command"] = ["ssh", "-o", "BatchMode=yes", "usnm-boinc-step@boinc.example"]
        transport = batch.Transport(cfg, Path("."))
        with patch.object(transport, "run", return_value="") as run:
            transport.step("bridge", "submit", JOB_ID="a" * 64)
        argv = run.call_args.args[0]
        self.assertEqual(argv[:4], cfg["step_command"])
        self.assertEqual(argv[4:8], ["--env", "dev", "--target", "bridge"])

    def test_handoff_steps_keep_the_azure_launcher_with_step_command(self):
        cfg = copy.deepcopy(self.config)
        cfg["step_command"] = ["ssh", "-o", "BatchMode=yes", "usnm-boinc-step@boinc.example"]
        transport = batch.Transport(cfg, Path("."))
        with patch.object(transport, "run", return_value="") as run:
            transport.step("handoff", "collect", JOB_IDS="a" * 64)
            transport.release([("a_b", None, None)])
        for call in run.call_args_list:
            argv = call.args[0]
            self.assertEqual(argv[:2], ["bash", str(batch.REPO / "boinc/scripts/start-boinc-bridge.sh")])
            self.assertIn("handoff", argv)

    def test_onprem_handoff_sends_the_chosen_steps_through_step_command(self):
        cfg = copy.deepcopy(self.config)
        cfg["step_command"] = ["ssh", "-o", "BatchMode=yes", "usnm-boinc-step@boinc.example"]
        launcher = ["bash", str(batch.REPO / "boinc/scripts/start-boinc-bridge.sh")]
        for choice, onprem in (((), set()), (("claim",), {"claim", "release"}), (("collect",), {"collect"}),
                               (("claim", "collect"), {"claim", "release", "collect"}),
                               (("export",), {"export"}),
                               (("claim", "collect", "export"), {"claim", "release", "collect", "export"})):
            with self.subTest(choice=choice):
                transport = batch.Transport(cfg, Path("."), onprem_handoff=choice)
                with patch.object(transport, "run", return_value="") as run:
                    for step in ("claim", "release", "collect", "export"):
                        transport.step("handoff", step, JOB_ID="a" * 64)
                for call, step in zip(run.call_args_list, ("claim", "release", "collect", "export")):
                    argv = call.args[0]
                    expected = cfg["step_command"] if step in onprem else launcher
                    self.assertEqual(argv[:len(expected)], expected)
                    self.assertEqual(argv[len(expected):len(expected) + 6],
                                     ["--env", "dev", "--target", "handoff", "--step", step])

    def test_onprem_export_pushes_scans_to_the_boinc_host(self):
        cfg = queue_config()
        cfg["step_command"] = ["ssh", "-i", "/root/.ssh/k", "root@boinc.example", "--"]
        plain = batch.Transport(cfg, Path("."), onprem_handoff=("claim", "collect")).push_args()
        self.assertNotIn("--to-onprem", plain)
        argv = batch.Transport(cfg, Path("."), onprem_handoff=("claim", "collect", "export")).push_args()
        self.assertEqual(argv[:len(plain)], plain)
        rest = argv[len(plain):]
        self.assertEqual(rest[:3], ["--to-onprem", "--onprem-env", cfg["env"]])
        self.assertEqual(rest[3::2], ["--onprem-step-arg"] * len(cfg["step_command"]))
        self.assertEqual(rest[4::2], cfg["step_command"])

    def test_scan_stage_copies_scans_on_the_controller_instead_of_the_step_command(self):
        cfg = queue_config()
        cfg["step_command"] = ["ssh", "-i", "/root/.ssh/k", "root@boinc.example", "--"]
        sent = batch.Transport(cfg, Path("."), onprem_handoff=("claim", "collect", "export"))
        cfg = {**cfg, "scan_stage": "/srv/usnm-handoff-scans"}
        staged = batch.Transport(cfg, Path("."), onprem_handoff=("claim", "collect", "export"))
        self.assertEqual(staged.push_destination, sent.push_destination)
        argv = staged.push_args(skip_truncated=True)
        self.assertNotIn("--onprem-step-arg", argv)
        head = sent.push_args()[:sent.push_args().index("--to-onprem")]
        self.assertEqual(argv[len(head):], ["--to-onprem", "--onprem-env", cfg["env"],
                                            "--onprem-stage", "/srv/usnm-handoff-scans", "--skip-truncated"])
        # Export in the hand-off container takes its scans from the container, as before.
        self.assertNotIn("--onprem-stage", batch.Transport(cfg, Path("."), onprem_handoff=("claim",)).push_args())

    def test_scan_in_place_leaves_scans_in_the_directories_it_names(self):
        # #2653: the push gets the directories and the export says that it reads them.
        cfg = {**queue_config(), "scan_stage": "/srv/stage", "step_command": ["ssh", "root@boinc.example", "--"]}
        cfg["scans_root"] = "/tank/ocr/scans"
        on = {**cfg, "scan_in_place": ["/tank/ocr/scans", "/cold/scans"]}
        staging = batch.Transport(cfg, Path("."), onprem_handoff=("export",))
        reading = batch.Transport(on, Path("."), onprem_handoff=("export",))
        self.assertEqual(reading.push_args(), staging.push_args() +
                         ["--in-place", "/tank/ocr/scans", "--in-place", "/cold/scans"])
        base = "keep/dlc_aaa/sn1/1890-05-03/1/1"

        def export(t, pushed_to):
            page = {"page": "sn1/1890-05-03/ed-1/seq-1", "batch": "dlc_aaa", "pushed_to": pushed_to,
                    "scan_base": base, "scan": f"/tank/ocr/scans/{base}.jp2"}
            t.pushed_now = {base}  # by this tick
            with patch.object(t, "push_pages", return_value=({base: f"{base}.jp2"}, [], {})) as push, \
                    patch.object(t, "step") as step:
                t.export([page], [])
            return push.call_count, step.call_args.kwargs.get("HANDOFF_SCANS_IN_PLACE")

        # Turning it on pushes nothing again; turning it off stages what was left in place, and a
        # page left in other directories than these is pushed again.
        here = reading.push_destination
        self.assertRegex(here, "^in-place:[0-9a-f]{8}$")
        moved = batch.Transport({**on, "scan_in_place": ["/tank/ocr/scans"]}, Path("."), onprem_handoff=("export",))
        self.assertEqual(export(reading, here), (0, "1"))
        self.assertEqual(export(moved, here), (1, "1"))
        self.assertEqual(export(reading, "onprem"), (0, "1"))
        self.assertEqual(export(reading, "container"), (1, "1"))
        self.assertEqual(export(staging, here), (1, None))
        self.assertEqual(export(staging, "onprem"), (0, None))
        # The hand-off container has no scan directories.
        away = batch.Transport(on, Path("."), onprem_handoff=("claim",))
        self.assertEqual(away.push_destination, "container")
        self.assertNotIn("--in-place", away.push_args())
        # The refill worker's entry says which it was; one from an older worker was staged.
        for entry, where in (({"scan": "s"}, "onprem"), ({"scan": "s", "pushed_to": here}, here)):
            claim = {}
            batch.refill_worker_scan(claim, entry)
            self.assertEqual(claim, {"scan": "s", "pushed_to": where})

    def test_scan_in_place_is_a_list_of_directories_beside_scan_stage_and_not_allocation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "config.json")

            def load(**changes):
                base = queue_config()
                del base["pages"]
                path.write_text(json.dumps({**base, **changes}))
                return batch.load_config(path)

            on = load(scan_stage="/srv/stage", scan_in_place=["/a/scans", "/b/scans"])
            self.assertEqual(batch.digest(on), batch.digest(load()))
            for roots in ([], "/a", None, ["a"], ["/"], ["/a/../b"], ["/a b"], [7], ["/a"] * 9):
                with self.subTest(roots=roots), self.assertRaises(ValueError):
                    load(scan_stage="/srv/stage", scan_in_place=roots)
            with self.assertRaises(ValueError):
                load(scan_in_place=["/a/scans"])

    def test_scan_stage_is_an_absolute_directory_of_a_queue_plan_and_not_allocation(self):
        directory = Path(tempfile.mkdtemp(prefix="scan-stage-test-"))
        path = directory / "config.json"

        def load(base, **changes):
            path.write_text(json.dumps({**base, **changes}))
            return batch.load_config(path)

        try:
            queue = queue_config()
            del queue["pages"]
            self.assertEqual(load(queue, scan_stage="/srv/usnm-handoff-scans")["scan_stage"], "/srv/usnm-handoff-scans")
            self.assertEqual(batch.digest(load(queue)), batch.digest(load(queue, scan_stage="/srv/usnm-handoff-scans")))
            for stage in ("stage", "/", "/srv/../etc", "/srv/a b", "", None, 7, ["/srv/stage"]):
                with self.subTest(stage=stage), self.assertRaises(ValueError):
                    load(queue, scan_stage=stage)
            with self.assertRaises(ValueError):
                load(config(), scan_stage="/srv/usnm-handoff-scans")
            load(config())
        finally:
            path.unlink()
            directory.rmdir()

    def test_export_restages_scans_pushed_to_another_destination(self):
        # A page pushed to the container before export moved on-prem is pushed again first.
        cfg = queue_config()
        cfg["step_command"] = ["ssh", "root@boinc.example", "--"]
        cfg["scans_root"] = "/tank/ocr/scans"
        t = batch.Transport(cfg, Path("."), onprem_handoff=("export",))
        pages = [{"page": "sn1/1890-05-03/ed-1/seq-1", "batch": "dlc_aaa", "pushed_to": "container",
                  "scan_base": "keep/dlc_aaa/sn1/1890-05-03/1/1",
                  "scan": "/tank/ocr/scans/keep/dlc_aaa/sn1/1890-05-03/1/1.jp2"},
                 {"page": "sn1/1890-05-03/ed-1/seq-2", "batch": "dlc_aaa", "pushed_to": "onprem",
                  "scan_base": "keep/dlc_aaa/sn1/1890-05-03/1/2",
                  "scan": "/tank/ocr/scans/keep/dlc_aaa/sn1/1890-05-03/1/2.jp2"}]
        found = {pages[0]["scan_base"]: pages[0]["scan_base"] + ".jpg", pages[1]["scan_base"]: pages[1]["scan_base"] + ".jp2"}
        with patch.object(t, "push_pages", return_value=(found, [], {})) as push, patch.object(t, "step") as step:
            t.export(pages, [])
        # Checked as a first push is (#1457): whatever the Transport was set to. The other page,
        # pushed by an earlier tick, is looked for again too (#1698).
        push.assert_called_once_with([page["scan_base"] for page in pages])
        # The export asks for the format the push found now.
        self.assertEqual(step.call_args.kwargs["HANDOFF_SCANS"],
                         "keep/dlc_aaa/sn1/1890-05-03/1/1.jpg,keep/dlc_aaa/sn1/1890-05-03/1/2.jp2")
        # One whose scan is gone is left out, and the other goes on.
        found.pop(pages[0]["scan_base"])
        with patch.object(t, "push_pages", return_value=(found, [pages[0]["scan_base"]], {})), \
                patch.object(t, "step") as step:
            t.export(pages, [])
        self.assertEqual(t.export_gone, {pages[0]["page"]})
        self.assertEqual(step.call_args.kwargs["HANDOFF_SCANS"], "keep/dlc_aaa/sn1/1890-05-03/1/2.jp2")

    def test_export_restages_a_page_left_by_a_cleared_submit_pause(self):
        cfg = queue_config()
        cfg["step_command"] = ["ssh", "root@boinc.example", "--"]
        cfg["scans_root"] = "/tank/ocr/scans"
        t = batch.Transport(cfg, Path("."), onprem_handoff=("export",))
        base = "keep/dlc_aaa/sn1/1890-05-03/1/1"
        page = {"page": "sn1/1890-05-03/ed-1/seq-1", "batch": "dlc_aaa", "pushed_to": "onprem",
                "scan_base": base, "scan": f"/tank/ocr/scans/{base}.jp2", "restage": True}
        with patch.object(t, "push_pages", return_value=({base: f"{base}.jp2"}, [], {})) as push, \
                patch.object(t, "step"):
            t.export([page], [])
        push.assert_called_once_with([base])
        # Its scan is gone: it is left out for the caller to give back, and the rest is exported.
        other = {**page, "page": "sn1/1890-05-03/ed-1/seq-2", "scan_base": base[:-1] + "2",
                 "scan": f"/tank/ocr/scans/{base[:-1]}2.jp2"}
        del other["restage"]
        with patch.object(t, "push_pages", return_value=({}, [base], {})), patch.object(t, "step") as step:
            t.export([page, other], [])
            self.assertEqual(t.export_gone, {page["page"]})
            self.assertEqual(step.call_args.kwargs["HANDOFF_SCANS"], f"{base[:-1]}2.jp2")
            # So is one with a job on record, which keeps its claim (settle_export_gone).
            t.export([{**page, "supersedes": "a" * 64}, other], [])
            self.assertEqual(t.export_gone, {page["page"]})

    def queue_transport(self):
        cfg = queue_config()
        cfg.update(step_command=["ssh", "root@boinc.example", "--"], scans_root="/scans")
        t = batch.Transport(cfg, Path("."), onprem_handoff=("export",))
        pages = [{"page": f"sn1/1890-05-03/ed-1/seq-{n}", "batch": "dlc_aaa", "pushed_to": "onprem",
                  "scan_base": f"keep/dlc_aaa/sn1/1890-05-03/1/{n}",
                  "scan": f"/scans/keep/dlc_aaa/sn1/1890-05-03/1/{n}.jp2"} for n in (1, 2)]
        return t, pages

    def test_export_looks_again_only_for_scans_an_earlier_tick_pushed(self):
        t, pages = self.queue_transport()
        out = "".join(f"pushed {page['scan_base']}.jp2\n" for page in pages)
        with patch.object(batch.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 0, out, "")) as run, patch.object(t, "step"):
            t.push_pages([page["scan_base"] for page in pages])
            t.export(pages, [])
            self.assertEqual(run.call_count, 1)
            # A tick has a Transport of its own, as one after a restart has.
            t, _ = self.queue_transport()
            with patch.object(t, "step"):
                t.export(pages, [])
            self.assertEqual(run.call_count, 2)
        self.assertEqual(t.scans_missing, set())

    def test_export_leaves_out_a_page_whose_scan_is_not_its_jobs(self):
        t, pages = self.queue_transport()
        pages[0]["journaled_scan"] = "d" * 64
        names = [page["scan_base"][len("keep/"):] for page in pages]
        out = f"pushed {pages[1]['scan_base']}.jp2\nchanged {names[0]}\n"
        with patch.object(batch.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 3, out, "")) as run, \
                patch.object(t, "step") as step, contextlib.redirect_stderr(io.StringIO()) as err:
            t.export(pages, [])
        self.assertEqual(run.call_args.args[0][-2:], ["--journaled-scan", f"{names[0]}={'d' * 64}"])
        self.assertEqual(step.call_args.kwargs["HANDOFF_PAGES"], pages[1]["page"])
        self.assertEqual((t.export_gone, t.scans_missing, t.scans_changed),
                         ({pages[0]["page"]}, set(), {pages[0]["scan_base"]}))
        event, = [json.loads(line) for line in err.getvalue().splitlines() if "boinc_batch_scans_changed" in line]
        self.assertEqual((event["pages"], event["first"]), (1, [pages[0]["scan_base"]]))

    def test_export_names_the_scans_it_did_not_find(self):
        t, pages = self.queue_transport()
        out = f"pushed {pages[1]['scan_base']}.jp2\nmissing {pages[0]['scan_base'][len('keep/'):]}\n"
        with patch.object(batch.subprocess, "run", return_value=subprocess.CompletedProcess([], 3, out, "")), \
                patch.object(t, "step") as step, contextlib.redirect_stderr(io.StringIO()) as err:
            t.export(pages, [])
        self.assertEqual(step.call_args.kwargs["HANDOFF_PAGES"], pages[1]["page"])
        self.assertEqual((t.export_gone, t.scans_missing), ({pages[0]["page"]}, {pages[0]["scan_base"]}))
        event, = [json.loads(line) for line in err.getvalue().splitlines() if "boinc_batch_scans_missing" in line]
        self.assertEqual((event["pages"], event["first"]), (1, [pages[0]["scan_base"]]))

    def test_a_scan_store_that_is_not_there_stops_the_export(self):
        t, pages = self.queue_transport()
        t.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))  # it gets a failure receipt
        refused = subprocess.CompletedProcess([], 1, "", "error: the scan store holds no scans: is it mounted?")
        with patch.object(batch.subprocess, "run", return_value=refused), patch.object(t, "step") as step:
            with self.assertRaises(RuntimeError):
                t.export(pages, [])
            step.assert_not_called()
        self.assertEqual((t.export_gone, t.scans_missing), (set(), set()))

    def stale_export_fixture(self, skip_truncated):
        cfg = queue_config()
        cfg["step_command"] = ["ssh", "root@boinc.example", "--"]
        cfg["scans_root"] = "/tank/ocr/scans"
        t = batch.Transport(cfg, Path("."), onprem_handoff=("export",), skip_truncated=skip_truncated)
        base = "keep/dlc_aaa/sn1/1890-05-03/1/%d"
        pages = [{"page": f"sn1/1890-05-03/ed-1/seq-{n}", "batch": "dlc_aaa", "pushed_to": "container",
                  "scan_base": base % n, "scan": f"/tank/ocr/scans/{base % n}.jp2"} for n in (1, 2)]
        return t, pages, base

    def test_a_stale_re_push_of_a_good_scan_exports_it(self):
        t, pages, base = self.stale_export_fixture(True)
        out = f"pushed {base % 1}.jp2\n"
        with patch.object(batch.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, out, "")) as run, \
                patch.object(t, "step") as step:
            self.assertEqual(t.export(pages[:1], []), {})
        # The re-push checks the JP2 as the first push does.
        self.assertIn("--skip-truncated", run.call_args.args[0])
        self.assertEqual(step.call_args.kwargs["HANDOFF_SCANS"], base % 1 + ".jp2")

    def test_a_stale_re_push_without_the_flag_checks_nothing_as_before(self):
        t, pages, base = self.stale_export_fixture(False)
        out = f"pushed {base % 1}.jp2\n"
        with patch.object(batch.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, out, "")) as run, \
                patch.object(t, "step") as step:
            self.assertEqual(t.export(pages[:1], []), {})
        self.assertNotIn("--skip-truncated", run.call_args.args[0])
        step.assert_called_once()

    def test_a_stale_re_push_of_a_truncated_scan_is_skipped_and_named(self):
        t, pages, base = self.stale_export_fixture(True)
        out = f"truncated {(base % 1)[5:]} the codestream ends inside its main header\npushed {base % 2}.jp2\n"
        with patch.object(batch.subprocess, "run", return_value=subprocess.CompletedProcess([], 3, out, "")), \
                patch.object(t, "step") as step:
            truncated = t.export(pages, [])
        self.assertEqual(truncated, {pages[0]["page"]: "the codestream ends inside its main header"})
        # Only the good page is exported.
        self.assertEqual(step.call_args.kwargs["HANDOFF_PAGES"], pages[1]["page"])
        self.assertEqual(step.call_args.kwargs["HANDOFF_SCANS"], base % 2 + ".jp2")
        self.assertEqual(t.timings.summary()["scan_pages"]["onprem"]["source_truncated"], 1)
        # Nothing is exported when every page is cut short.
        with patch.object(batch.subprocess, "run", return_value=subprocess.CompletedProcess([], 3, out.splitlines()[0] + "\n", "")), \
                patch.object(t, "step") as step:
            self.assertEqual(t.export(pages[:1], []), truncated)
        step.assert_not_called()

    def test_a_scan_truncated_after_its_first_push_is_not_sent_again(self):
        # A deadline retry's page was pushed, and passed, for its failed job: its copy on the
        # scan server is cut short now.
        t, pages, base = self.stale_export_fixture(True)
        page = dict(pages[0], pushed_to="onprem", supersedes="c" * 64)
        out = f"truncated {(base % 1)[5:]} the 'jp2c' box declares 9 bytes past the end of the file\n"
        with patch.object(batch.subprocess, "run", return_value=subprocess.CompletedProcess([], 3, out, "")), \
                patch.object(t, "step") as step:
            self.assertEqual(t.export([page], []),
                             {page["page"]: "the 'jp2c' box declares 9 bytes past the end of the file"})
        step.assert_not_called()

    def test_a_deadline_retry_pushes_its_scan_again_and_names_its_failed_job(self):
        # #1417: the retried page's scan was pushed for its failed job, days ago.
        cfg = queue_config()
        cfg["step_command"] = ["ssh", "root@boinc.example", "--"]
        cfg["scans_root"] = "/tank/ocr/scans"
        t = batch.Transport(cfg, Path("."), onprem_handoff=("export",))
        retried = {"page": "sn1/1890-05-03/ed-1/seq-1", "batch": "dlc_aaa", "pushed_to": "onprem",
                   "scan_base": "keep/dlc_aaa/sn1/1890-05-03/1/1", "supersedes": "c" * 64,
                   "scan": "/tank/ocr/scans/keep/dlc_aaa/sn1/1890-05-03/1/1.jp2"}
        plain = {"page": "sn1/1890-05-03/ed-1/seq-2", "batch": "dlc_bbb", "pushed_to": "onprem",
                 "scan_base": "keep/dlc_bbb/sn1/1890-05-03/1/2",
                 "scan": "/tank/ocr/scans/keep/dlc_bbb/sn1/1890-05-03/1/2.jp2"}
        found = {"keep/dlc_aaa/sn1/1890-05-03/1/1": "keep/dlc_aaa/sn1/1890-05-03/1/1.jp2"}
        t.pushed_now = {retried["scan_base"], plain["scan_base"]}  # by this tick
        with patch.object(t, "push_pages", return_value=(found, [], {})) as push, patch.object(t, "step") as step:
            t.export([retried, plain], [])
        push.assert_called_once_with(["keep/dlc_aaa/sn1/1890-05-03/1/1"])
        sent = {call.kwargs["HANDOFF_BATCH"]: call.kwargs for call in step.call_args_list}
        self.assertEqual(sent["dlc_aaa"]["HANDOFF_DEADLINE_RETRIES"], "c" * 64)
        self.assertNotIn("HANDOFF_DEADLINE_RETRIES", sent["dlc_bbb"])
        # Without one, nothing changes: no push, and no variable.
        with patch.object(t, "push_pages") as push, patch.object(t, "step") as step:
            t.export([plain], [])
        push.assert_not_called()
        self.assertNotIn("HANDOFF_DEADLINE_RETRIES", step.call_args.kwargs)

    def test_export_passes_the_plans_page_deadline(self):
        # page_deadline_secs goes to every export execution as HANDOFF_TIMEOUT_SECS; a plan
        # without it sends no deadline, and export keeps its default.
        pages = [{"page": f"sn1/1890-05-03/ed-1/seq-{n}", "batch": batch_name, "pushed_to": "onprem",
                  "scan_base": f"keep/{batch_name}/sn1/1890-05-03/1/{n}",
                  "scan": f"/tank/ocr/scans/keep/{batch_name}/sn1/1890-05-03/1/{n}.jp2"}
                 for n, batch_name in ((1, "dlc_aaa"), (2, "dlc_bbb"))]
        for deadline in (3600, None):
            with self.subTest(deadline=deadline):
                cfg = queue_config()
                cfg["step_command"] = ["ssh", "root@boinc.example", "--"]
                cfg["scans_root"] = "/tank/ocr/scans"
                if deadline:
                    cfg["page_deadline_secs"] = deadline
                t = batch.Transport(cfg, Path("."), onprem_handoff=("export",))
                t.pushed_now = {page["scan_base"] for page in pages}  # by this tick
                with patch.object(t, "push_pages") as push, patch.object(t, "step") as step:
                    t.export(pages, [])
                push.assert_not_called()
                self.assertEqual(step.call_count, 2)
                for call in step.call_args_list:
                    self.assertEqual(call.kwargs.get("HANDOFF_TIMEOUT_SECS"), "3600" if deadline else None)

    def test_export_passes_the_plans_column_cut(self):
        # column_cut goes to every export execution as HANDOFF_COLUMN_CUT=1; a plan without it
        # sends nothing, and its jobs read the page whole.
        pages = [{"page": f"sn1/1890-05-03/ed-1/seq-{n}", "batch": batch_name, "pushed_to": "onprem",
                  "scan_base": f"keep/{batch_name}/sn1/1890-05-03/1/{n}",
                  "scan": f"/tank/ocr/scans/keep/{batch_name}/sn1/1890-05-03/1/{n}.jp2"}
                 for n, batch_name in ((1, "dlc_aaa"), (2, "dlc_bbb"))]
        for cut in (True, False):
            with self.subTest(cut=cut):
                cfg = queue_config()
                cfg["step_command"] = ["ssh", "root@boinc.example", "--"]
                cfg["scans_root"] = "/tank/ocr/scans"
                if cut:
                    cfg.update(column_cut=True, claim_languages=["eng"], column_cut_app_version=110)
                t = batch.Transport(cfg, Path("."), onprem_handoff=("export",))
                t.pushed_now = {page["scan_base"] for page in pages}  # by this tick
                with patch.object(t, "push_pages"), patch.object(t, "step") as step:
                    t.export(pages, [])
                self.assertEqual(step.call_count, 2)
                for call in step.call_args_list:
                    self.assertEqual(call.kwargs.get("HANDOFF_COLUMN_CUT"), "1" if cut else None)

    def test_column_cut_is_allocation_and_true_only(self):
        path = Path(tempfile.mkdtemp()) / "plan.json"
        self.addCleanup(shutil.rmtree, path.parent)

        def load(value):
            path.write_text(json.dumps(value))
            return batch.load_config(path)

        plain = {**queue_config(), "claim_languages": ["eng"]}
        del plain["pages"]
        cut = {**plain, "column_cut": True, "column_cut_app_version": 110}
        self.assertTrue(load(cut)["column_cut"])
        self.assertNotIn("column_cut", load(plain))
        # A plan that turns it on is a different allocation; one without it keeps its digest.
        self.assertNotEqual(batch.digest(plain), batch.digest(cut))
        self.assertEqual(batch.digest(plain), batch.digest(dict(plain)))
        explicit = config()
        explicit.update(column_cut=True, column_cut_app_version=110)
        self.assertTrue(load(explicit)["column_cut"])
        for bad in ({**cut, "column_cut": False}, {**cut, "column_cut": 1},
                    {**cut, "column_cut": "true"},
                    {k: v for k, v in cut.items() if k != "claim_languages"},
                    {**cut, "claim_languages": None}, {**cut, "claim_languages": []},
                    {k: v for k, v in cut.items() if k != "column_cut_app_version"},
                    {**cut, "column_cut_app_version": 0}, {**cut, "column_cut_app_version": True},
                    {**cut, "column_cut_app_version": "110"},
                    {**plain, "column_cut_app_version": 110},
                    {**cut, "app": batch.NATIVE_APP_NAME}):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    load(bad)

    def test_a_re_read_list_is_pinned_and_for_a_queue_fed_column_cut_plan(self):
        # #2122: the list's file is checked against its sha256 at load; the sha256 is
        # allocation, where the file is kept is not.
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        path = tmp / "plan.json"

        def load(value):
            path.write_text(json.dumps(value))
            return batch.load_config(path)

        def listed(name, body):
            (tmp / name).write_bytes(body)
            return {"reread_list": str(tmp / name), "reread_list_sha256": hashlib.sha256(body).hexdigest()}

        body = b"sn1/1890-05-03/ed-1/seq-1\nsn2/1890-05-03/ed-1/seq-2\n"
        cut = {**queue_config(), "claim_languages": ["eng"], "column_cut": True, "column_cut_app_version": 110}
        del cut["pages"]
        plan = {**cut, **listed("list.txt", body)}
        loaded = load(plan)
        self.assertEqual(loaded["reread_pages"], {"sn1/1890-05-03/ed-1/seq-1", "sn2/1890-05-03/ed-1/seq-2"})
        moved = {**plan, **listed("moved.txt", body)}
        self.assertEqual(batch.digest(load(moved)), batch.digest(loaded))
        self.assertNotEqual(batch.digest(load(cut)), batch.digest(loaded))
        edge = load({**cut, **listed("edge.txt", b"s" * 16 + b"/1892-02-29/ed-65535/seq-65535\n")})
        self.assertEqual(edge["reread_pages"], {"s" * 16 + "/1892-02-29/ed-65535/seq-65535"})
        other = load({**cut, **listed("other.txt", b"sn1/1890-05-03/ed-1/seq-1\n")})
        self.assertNotEqual(batch.digest(other), batch.digest(loaded))
        # No list: nothing changes.
        self.assertNotIn("reread_pages", load(cut))
        fixed = config()
        fixed.update(column_cut=True, column_cut_app_version=110, **listed("fixed.txt", body))
        plain = {k: v for k, v in plan.items() if k not in ("column_cut", "column_cut_app_version")}
        for bad, error in (
                (plain, "for a column_cut plan"),
                (fixed, "for a queue-fed plan"),
                ({**plan, "reread_list_sha256": "0" * 64}, "does not hash"),
                ({**plan, "reread_list_sha256": "A" * 64}, "64 lowercase hex"),
                ({k: v for k, v in plan.items() if k != "reread_list_sha256"}, "64 lowercase hex"),
                ({k: v for k, v in plan.items() if k != "reread_list"}, "absolute path"),
                ({**plan, "reread_list": "list.txt"}, "absolute path"),
                ({**plan, "reread_list": str(tmp / "missing.txt")}, "can't read"),
                ({**plan, "reread_pages": ["sn1/1890-05-03/ed-1/seq-1"]}, "invalid config fields"),
                ({**cut, **listed("doc.txt", b"sn1_1890-05-03_ed-1_seq-1\n")}, "one page key a line"),
                ({**cut, **listed("blank.txt", b"sn1/1890-05-03/ed-1/seq-1\n\n")}, "one page key a line"),
                ({**cut, **listed("twice.txt", body + b"sn1/1890-05-03/ed-1/seq-1\n")}, "a page twice"),
                ({**cut, **listed("ed.txt", b"sn1/1890-05-03/ed-01/seq-1\n")}, "no zero-padded ed or seq"),
                ({**cut, **listed("seq.txt", b"sn1/1890-05-03/ed-1/seq-007\n")}, "no zero-padded ed or seq"),
                ({**cut, **listed("upper.txt", b"SN1/1890-05-03/ed-1/seq-1\n")}, "page keys the export reads"),
                ({**cut, **listed("under.txt", b"sn_1/1890-05-03/ed-1/seq-1\n")}, "page keys the export reads"),
                ({**cut, **listed("long.txt", b"s" * 17 + b"/1890-05-03/ed-1/seq-1\n")}, "page keys the export reads"),
                ({**cut, **listed("date.txt", b"sn1/1890-02-30/ed-1/seq-1\n")}, "page keys the export reads"),
                ({**cut, **listed("month.txt", b"sn1/1890-13-01/ed-1/seq-1\n")}, "page keys the export reads"),
                ({**cut, **listed("ed0.txt", b"sn1/1890-05-03/ed-0/seq-1\n")}, "page keys the export reads"),
                ({**cut, **listed("seq0.txt", b"sn1/1890-05-03/ed-1/seq-0\n")}, "page keys the export reads"),
                ({**cut, **listed("big.txt", b"sn1/1890-05-03/ed-1/seq-65536\n")}, "page keys the export reads"),
                ({**cut, **listed("arabic.txt", "sn1/1890-05-03/ed-1/seq-1\u0662\n".encode())}, "one page key a line"),
                ({**cut, **listed("year.txt", "sn1/189\u0660-05-03/ed-1/seq-1\n".encode())}, "one page key a line"),
                ({**cut, **listed("empty.txt", b"")}, "is empty")):
            with self.subTest(error=error):
                with self.assertRaisesRegex(ValueError, error):
                    load(bad)

    def test_export_passes_each_groups_re_read_pages(self):
        # #2122: each export execution names the list's sha256 and the pages of its own group on
        # the re-read list; a group with none of them still names the list.
        pages = [{"page": f"sn1/1890-05-03/ed-1/seq-{n}", "batch": batch_name, "pushed_to": "onprem",
                  "scan_base": f"keep/{batch_name}/sn1/1890-05-03/1/{n}",
                  "scan": f"/tank/ocr/scans/keep/{batch_name}/sn1/1890-05-03/1/{n}.jp2"}
                 for n, batch_name in ((1, "dlc_aaa"), (2, "dlc_bbb"), (3, "dlc_bbb"))]
        cfg = queue_config()
        cfg["step_command"] = ["ssh", "root@boinc.example", "--"]
        cfg["scans_root"] = "/tank/ocr/scans"
        cfg.update(column_cut=True, claim_languages=["eng"], column_cut_app_version=110,
                   reread_list_sha256="c" * 64, reread_pages=frozenset({pages[2]["page"], "sn9/1890-05-03/ed-1/seq-1"}))
        t = batch.Transport(cfg, Path("."), onprem_handoff=("export",))
        t.pushed_now = {page["scan_base"] for page in pages}  # by this tick
        with patch.object(t, "push_pages"), patch.object(t, "step") as step:
            t.export(pages, [])
        got = {call.kwargs["HANDOFF_BATCH"]: (call.kwargs.get("HANDOFF_REREAD_PAGES"),
                                              call.kwargs.get("HANDOFF_REREAD_LIST_SHA256"))
               for call in step.call_args_list}
        self.assertEqual(got, {"dlc_aaa": (None, "c" * 64), "dlc_bbb": (pages[2]["page"], "c" * 64)})
        # A plan without a list names none.
        plain = {k: v for k, v in cfg.items() if k not in ("reread_list_sha256", "reread_pages")}
        t = batch.Transport(plain, Path("."), onprem_handoff=("export",))
        t.pushed_now = {page["scan_base"] for page in pages}  # by this tick
        with patch.object(t, "push_pages"), patch.object(t, "step") as step:
            t.export(pages, [])
        self.assertFalse([c for c in step.call_args_list
                          if {"HANDOFF_REREAD_PAGES", "HANDOFF_REREAD_LIST_SHA256"} & set(c.kwargs)])

    def test_column_cut_refuses_an_older_loaded_worker(self):
        # A single-page unit is sent with any loaded usnm_ocr version, so every page version the
        # feeder loads must read engine.column_cut; line versions don't count.
        def versions(minimum, *rows):
            return {"ocr_app_versions": {"min_version": minimum, "versions": [
                {"platform": "x86_64-pc-linux-gnu", "plan_class": plan, "version_num": n}
                for n, plan in rows]}}

        problem = batch.column_cut_version_problem
        self.assertIn("ocr_app_versions", problem({}, 110))
        # Without a min_version the feeder loads only the newest, so an older one isn't sent.
        self.assertIsNone(problem(versions(0, (109, "docker"), (110, "docker")), 110))
        self.assertIsNone(problem(versions(110, (109, "docker"), (110, "docker")), 110))
        self.assertIsNone(problem(versions(90, (110, "docker"), (90, "docker_lines")), 110))
        self.assertIn("109", problem(versions(109, (109, "docker"), (110, "docker")), 110))
        self.assertIn("109", problem(versions(0, (109, ""), (110, "docker")), 110))

    def test_a_column_cut_tick_submits_nothing_while_an_older_worker_is_loaded(self):
        class Versioned(QueueFake):
            versions = None

            def inventory(self):
                snapshot = super().inventory()
                snapshot["ocr_app_versions"] = {"min_version": 0, "versions": [
                    {"platform": "x86_64-pc-linux-gnu", "plan_class": "docker", "version_num": self.versions}]}
                return snapshot

        cfg = queue_config()
        cfg.update(column_cut=True, claim_languages=["eng"], column_cut_app_version=110)
        old = Versioned([message(1)])
        old.versions = 109
        with self.assertRaisesRegex(ValueError, "older than column_cut_app_version"):
            batch.tick(cfg, {}, old, lambda: None, NOW)
        self.assertNotIn("submit", [a[0] for a in old.actions])
        new = Versioned([message(1)])
        new.versions, new.cut = 110, True
        batch.tick(cfg, {}, new, lambda: None, NOW)
        self.assertEqual([a[0] for a in new.actions].count("submit"), 1)

    def test_a_column_cut_plan_submits_no_job_exported_whole(self):
        # A bridge older than HANDOFF_COLUMN_CUT exports the page whole: the plan refuses to
        # submit it, so it can't run or be bundled with the plan's cut jobs.
        class Versioned(QueueFake):
            def inventory(self):
                snapshot = super().inventory()
                snapshot["ocr_app_versions"] = {"min_version": 0, "versions": [
                    {"platform": "x86_64-pc-linux-gnu", "plan_class": "docker", "version_num": 110}]}
                return snapshot

        cfg = queue_config()
        cfg.update(column_cut=True, claim_languages=["eng"], column_cut_app_version=110)
        old = Versioned([message(1), message(2)])
        with self.assertRaisesRegex(ValueError, "without engine.column_cut"):
            batch.tick(cfg, {}, old, lambda: None, NOW)
        self.assertNotIn("submit", [a[0] for a in old.actions])

    def test_deadline_retry_reads_the_record_only_when_it_exists(self):
        cfg = queue_config()
        t = batch.Transport(cfg, Path("."))
        name = f"dispatch/jobs/{'c' * 64}/deadline-retry/{'e' * 64}.json"
        with patch.object(t, "az", return_value="false\n") as az, patch.object(t, "blob") as blob:
            self.assertIsNone(t.deadline_retry("c" * 64, "e" * 64))
        self.assertEqual(az.call_args.args[:3], ("exists", "--name", name))
        blob.assert_not_called()
        with patch.object(t, "az", return_value="true\n"), patch.object(t, "blob", return_value={"v": 1}) as blob:
            self.assertEqual(t.deadline_retry("c" * 64, "e" * 64), {"v": 1})
        blob.assert_called_once_with(name)
        with self.assertRaisesRegex(ValueError, "invalid deadline retry lookup"):
            t.deadline_retry("c" * 64, "../x")

    def test_onprem_handoff_needs_step_command_and_known_steps(self):
        with self.assertRaisesRegex(ValueError, "step_command"):
            batch.Transport(copy.deepcopy(self.config), Path("."), onprem_handoff=("claim",))
        cfg = copy.deepcopy(self.config)
        cfg["step_command"] = ["ssh", "usnm-boinc-step@boinc.example"]
        with self.assertRaisesRegex(ValueError, "claim, collect and/or export"):
            batch.Transport(cfg, Path("."), onprem_handoff=("texts-export",))

    def test_main_onprem_handoff_is_off_by_default_and_checked(self):
        cfg = config()
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f, \
                tempfile.TemporaryDirectory() as state:
            json.dump(cfg, f); f.flush()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(batch.main(["--config", f.name, "--state-dir", state]), 0)
            self.assertEqual(json.loads(out.getvalue())["onprem_handoff"], [])
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(batch.main(["--config", f.name, "--state-dir", state,
                                             "--onprem-handoff", "claim"]), 1)
            self.assertIn("step_command", err.getvalue())
        cfg["step_command"] = ["ssh", "usnm-boinc-step@boinc.example"]
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f, \
                tempfile.TemporaryDirectory() as state:
            json.dump(cfg, f); f.flush()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(batch.main(["--config", f.name, "--state-dir", state,
                                             "--onprem-handoff", "collect", "--onprem-handoff", "claim"]), 0)
            self.assertEqual(json.loads(out.getvalue())["onprem_handoff"], ["claim", "collect"])

    def test_main_refill_cap_is_checked_shown_and_reaches_the_tick(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f, \
                tempfile.TemporaryDirectory() as state:
            json.dump(config(), f); f.flush()
            for flags, shown in (([], 2), (["--refill-cap", "1"], 1), (["--refill-cap", "9"], 9)):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(batch.main(["--config", f.name, "--state-dir", state, *flags]), 0)
                self.assertEqual(json.loads(out.getvalue())["refill_cap"], shown)
            for bad in ("0", str(batch.MAX_TICK_PAGES + 1)):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(batch.main(["--config", f.name, "--state-dir", state,
                                                 "--refill-cap", bad]), 1)
                self.assertIn("--refill-cap", err.getvalue())
            # A refill above MARGIN_TICK_PAGES needs as many journals above the high mark: the default
            # marks leave a tenth of the cap, which is enough at the ceiling, and a high mark can take
            # them away again.
            over = str(batch.MARGIN_TICK_PAGES + 1)
            most = batch.MAX_JOURNALS_CEILING
            for flags, code in (([], 1), (["--max-journals", str(most)], 0),
                                (["--max-journals", str(most), "--journal-high-mark",
                                  str(most - batch.MARGIN_TICK_PAGES)], 1)):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    self.assertEqual(batch.main(["--config", f.name, "--state-dir", state,
                                                 "--refill-cap", over, *flags]), code)
                if code:
                    self.assertIn("refill above", err.getvalue())
                else:
                    self.assertEqual(json.loads(out.getvalue())["refill_cap"], int(over))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(batch.main(["--config", f.name, "--state-dir", state, "--refill-cap",
                                             str(batch.MARGIN_TICK_PAGES), "--journal-high-mark", "9500"]), 0)
            self.assertEqual(json.loads(out.getvalue())["refill_cap"], batch.MARGIN_TICK_PAGES)
            seen = {}
            fake = Fake()
            fake.lock = contextlib.nullcontext
            with patch.object(batch, "Transport", return_value=fake), \
                    patch.object(batch, "tick", side_effect=lambda *a, **k: seen.update(k) or {}), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(batch.main(["--config", f.name, "--state-dir", state, "--apply",
                                             "--refill-cap", "1"]), 0)
            self.assertEqual(seen["refill_cap"], 1)
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f, \
                tempfile.TemporaryDirectory() as state:
            json.dump(surya_config(), f); f.flush()
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(batch.main(["--config", f.name, "--state-dir", state,
                                             "--refill-cap", "1"]), 1)
            self.assertIn("OCR plans", err.getvalue())

    def test_journal_marks_are_checked_and_reach_the_tick(self):
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f, \
                tempfile.TemporaryDirectory() as state:
            json.dump(config(), f); f.flush()
            for bad in (["--journal-high-mark", "9000", "--journal-low-mark", "9000"],
                        ["--journal-high-mark", str(batch.MAX_JOBS + 1)],
                        ["--journal-low-mark", "0"]):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(batch.main(["--config", f.name, "--state-dir", state, *bad]), 1)
                self.assertIn("--journal-", err.getvalue())
            seen = {}
            fake = Fake()
            fake.lock = contextlib.nullcontext
            with patch.object(batch, "Transport", return_value=fake), \
                    patch.object(batch, "tick", side_effect=lambda *a, **k: seen.update(k) or {}), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(batch.main(["--config", f.name, "--state-dir", state, "--apply",
                                             "--journal-high-mark", "9500", "--journal-low-mark", "9000"]), 0)
            self.assertEqual((seen["journal_high"], seen["journal_low"]), (9500, 9000))

    def test_max_journals_raises_every_journal_cap_for_one_run(self):
        self.assertEqual(batch.MAX_JOBS, batch.DEFAULT_MAX_JOBS)
        self.assertEqual(batch.max_journals({}), 10000)
        self.assertEqual(batch.max_journals({"USNM_MAX_JOURNALS": " 110000 "}), 110000)
        for bad in ("0", "1", "2", "x", "-1", str(batch.MAX_JOURNALS_CEILING + 1)):
            with self.assertRaisesRegex(ValueError, "USNM_MAX_JOURNALS"):
                batch.max_journals({"USNM_MAX_JOURNALS": bad})
        self.assertEqual(batch.max_journals({"USNM_MAX_JOURNALS": "3"}), 3)
        with patch.object(batch, "MAX_JOBS", batch.MIN_MAX_JOURNALS):
            self.assertEqual(batch.journal_marks(), (2, 1))
        self.assertEqual(batch.handoff_object_limit(), 16 * 1024 * 1024)
        with patch.object(batch, "MAX_JOBS", 110000):
            self.assertEqual(batch.handoff_object_limit(), 11 * 16 * 1024 * 1024)
        with tempfile.NamedTemporaryFile("w", suffix=".json") as f, \
                tempfile.TemporaryDirectory() as state:
            cfg = config()
            cfg["max_pending"] = 12000
            json.dump(cfg, f); f.flush()
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(batch.main(["--config", f.name, "--state-dir", state]), 1)
            self.assertIn("invalid max_pending", err.getvalue())
            for bad in ("0", "2", str(batch.MAX_JOURNALS_CEILING + 1)):
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    self.assertEqual(batch.main(["--config", f.name, "--state-dir", state,
                                                 "--max-journals", bad]), 1)
                self.assertIn("--max-journals", err.getvalue())
            seen = {}
            fake = Fake()
            fake.lock = contextlib.nullcontext

            def tick(*args, **kwargs):
                seen.update(max_jobs=batch.MAX_JOBS, marks=batch.journal_marks())
                return {}

            with patch.object(batch, "Transport", return_value=fake), patch.object(batch, "tick", side_effect=tick), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(batch.main(["--config", f.name, "--state-dir", state, "--apply",
                                             "--max-journals", "110000"]), 0)
            # The soft cap's default marks follow the raised cap, and the cap is back after the run.
            self.assertEqual((seen["max_jobs"], seen["marks"]), (110000, (99000, 93500)))
            self.assertEqual(batch.MAX_JOBS, batch.DEFAULT_MAX_JOBS)

    def test_step_command_must_be_literal(self):
        for bad in ([], "ssh host", ["ssh", "host; rm -rf /"], ["ssh", "$(id)"]):
            cfg = config()
            cfg["step_command"] = bad
            with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
                json.dump(cfg, f); f.flush()
                with self.assertRaisesRegex(ValueError, "step_command"):
                    batch.load_config(Path(f.name))

    def test_release_step(self):
        with patch.object(self.transport, "run", return_value="") as run:
            # A claim recorded without its message, or without `claimed_at`, is still released.
            self.transport.release([("a_b", None, "2026-12-25T01:02:03Z"), ("c_d", "d" * 64, None),
                                    ("e_f", "e" * 64, "2026-12-25T01:02:03Z")])
        argv = run.call_args.args[0]
        self.assertIn("release", argv)
        self.assertIn(f"HANDOFF_DOCS=a_b,c_d:{'d' * 64},e_f:{'e' * 64}:2026-12-25T01:02:03Z", argv)


def status_xml(ocr_unsent=0, ocr_in_progress=0, qwen_unsent=456, quality_unsent=24,
               quality_in_progress=31, train_unsent=2, zero_work=None):
    ready = ocr_unsent + qwen_unsent + quality_unsent + train_unsent
    in_prog = ocr_in_progress + quality_in_progress
    extra = f"<zero_work_requests>{zero_work}</zero_work_requests>" if zero_work is not None else ""
    return f"""<server_status>
  <database_file_states>
    <results_ready_to_send>{ready}</results_ready_to_send>
    <results_in_progress>{in_prog}</results_in_progress>
    {extra}
    <tasks_by_app>
      <app><name>usnm_iris</name><unsent>0</unsent><in_progress>0</in_progress></app>
      <app><name>usnm_ocr</name><unsent>{ocr_unsent}</unsent><in_progress>{ocr_in_progress}</in_progress></app>
      <app><name>usnm_assess</name><unsent>0</unsent><in_progress>0</in_progress></app>
      <app><name>usnm_surya</name><unsent>0</unsent><in_progress>0</in_progress></app>
      <app><name>usnm_ndlocr</name><unsent>0</unsent><in_progress>0</in_progress></app>
      <app><name>usnm_qwen</name><unsent>{qwen_unsent}</unsent><in_progress>0</in_progress></app>
      <app><name>usnm_quality</name><unsent>{quality_unsent}</unsent><in_progress>{quality_in_progress}</in_progress></app>
      <app><name>usnm_qwen_train</name><unsent>{train_unsent}</unsent><in_progress>0</in_progress></app>
    </tasks_by_app>
  </database_file_states>
</server_status>"""


class CohortWatermarksAndStarvationTests(unittest.TestCase):
    def setUp(self):
        self.config = config()
        self.config["pages"] = [
            {
                "page": f"sn12345678/1900-01-01/ed-1/seq-{number}",
                "scan": f"/tank/ocr/scans/keep/test_batch/sn12345678/1900-01-01/ed-1/seq-{number}.jp2",
            }
            for number in range(1, 9)
        ]
        self.state = {}
        self.fake = Fake()
        self.saved = []

    def tick(self, **kwargs):
        return batch.tick(
            self.config, self.state, self.fake,
            lambda: self.saved.append(copy.deepcopy(self.state)), NOW, **kwargs,
        )

    def test_bundled_pages_count_as_pages_for_ocr_and_as_workunits_globally(self):
        # #1059: four 10-page bundles and 20 other-app workunits are 24 workunits on the
        # server (under a global cap of 30) and 40 OCR pages in flight.
        self.fake.other = 20
        self.fake.extra_pending = {f"{n:064x}" for n in range(1000, 1040)}
        base = self.fake.inventory

        def inventory():
            snap = base()
            snap["pending_workunits"] = 24
            snap["pending_ocr_workunits"] = 4
            return snap

        self.fake.inventory = inventory
        xml = status_xml(ocr_unsent=4, qwen_unsent=20, quality_unsent=0,
                         quality_in_progress=0, train_unsent=0)
        event = self.tick(low_watermark=1, high_watermark=100, max_global_pending=30,
                          server_status=xml)
        self.assertEqual(event["global_pending"], 24)
        self.assertEqual(event["other_app_pending"], 20)
        self.assertEqual(event["cohort_pending"], 40)
        self.assertNotEqual(event["backpressure_reason"], "global_safety_cap")
        # An inventory from before bundles (no pending_ocr_workunits) counts as before.
        self.fake.inventory = base
        self.fake.extra_pending = set()
        self.assertEqual(batch.ocr_workunit_counts({}, {"a", "b"}), (2, 0))
        with self.assertRaises(ValueError):
            batch.ocr_workunit_counts({"pending_ocr_workunits": 3}, {"a", "b"})

    def test_456_unsent_qwen_tasks_do_not_block_ocr_refill_below_low_watermark(self):
        # Reproduce the 2026-10-17 live starvation state: 456 unsent usnm_qwen tasks (plus
        # quality/training) in aggregate pending_workunits, while usnm_ocr has 0 unsent / 0 in_progress.
        self.fake.other = 513
        xml = status_xml(ocr_unsent=0, ocr_in_progress=0, qwen_unsent=456)
        event = self.tick(low_watermark=1, high_watermark=4, max_global_pending=1000,
                          server_status=xml)
        self.assertFalse(event["backpressure"])
        self.assertIsNone(event["backpressure_reason"])
        self.assertEqual(event["cohort_pending"], 0)
        self.assertEqual(event["other_app_pending"], 513)
        self.assertEqual(event["global_pending"], 513)
        self.assertEqual(event["max_global_pending"], 1000)
        self.assertEqual(event["selected"], 2)
        self.assertEqual(len(self.fake.jobs), 2)
        self.assertEqual(
            [action[0] for action in self.fake.actions],
            ["export", "submit", "submit"],
        )

    def test_456_unsent_qwen_tasks_do_not_block_queue_fed_ocr_claim_and_refill(self):
        qcfg = queue_config()
        qfake = QueueFake([message(number) for number in range(1, 6)])
        qfake.assertions = []
        qfake.other = 456
        state = {}
        xml = status_xml(ocr_unsent=0, ocr_in_progress=0, qwen_unsent=456,
                         quality_unsent=0, quality_in_progress=0, train_unsent=0)
        event = batch.tick(qcfg, state, qfake, lambda: None, NOW,
                           low_watermark=1, high_watermark=4, max_global_pending=1000,
                           server_status=xml)
        self.assertFalse(event["backpressure"])
        self.assertEqual(qfake.actions[0], ("claim", 2))
        self.assertEqual(len(qfake.jobs), 2)

    def test_a_backlog_in_another_app_past_the_global_cap_is_backpressure_not_a_failure(self):
        # #1698: status counters were bounded by MAX_GLOBAL_PENDING (then 100,000), so a larger
        # backlog in another app failed every OCR tick with "out-of-range BOINC status".
        big = batch.MAX_GLOBAL_PENDING + 50_000
        self.fake.other = big
        xml = status_xml(ocr_unsent=0, ocr_in_progress=0, qwen_unsent=big,
                         quality_unsent=0, quality_in_progress=0, train_unsent=0)
        self.assertEqual(batch.parse_server_status(xml.encode())["apps"]["usnm_qwen"]["unsent"], big)
        blocked = self.tick(low_watermark=1, high_watermark=4, max_global_pending=3000, server_status=xml)
        self.assertEqual(blocked["backpressure_reason"], "global_safety_cap")
        self.assertEqual(self.fake.actions, [])

    def test_status_counters_are_bounded_by_the_status_ceiling(self):
        top = batch.MAX_STATUS_COUNT
        self.assertGreater(top, batch.MAX_GLOBAL_PENDING)
        app = "<app><name>usnm_qwen</name><unsent>{0}</unsent><in_progress>0</in_progress></app>"
        xml = ("<server_status><database_file_states><results_ready_to_send>{0}</results_ready_to_send>"
               "<zero_work_requests>{0}</zero_work_requests><tasks_by_app>" + app +
               "</tasks_by_app></database_file_states></server_status>")
        parsed = batch.parse_server_status(xml.format(top).encode())
        self.assertEqual((parsed["apps"]["usnm_qwen"]["unsent"], parsed["results_ready_to_send"],
                          parsed["zero_work_requests"]), (top, top, top))
        good = (
            {"tasks_by_app": [{"name": "usnm_qwen", "unsent": top, "in_progress": top}]},
            {"apps": {"usnm_qwen": {"unsent": top, "in_progress": 0}}, "results_ready_to_send": top,
             "results_in_progress": top, "zero_work_requests": top},
        )
        for status in good:
            with self.subTest(status=status):
                self.assertEqual(batch.parse_server_status(status)["apps"]["usnm_qwen"]["unsent"], top)
        bad = (
            xml.format(top + 1).encode(),
            {"tasks_by_app": [{"name": "usnm_qwen", "unsent": top + 1, "in_progress": 0}]},
            {"apps": {"usnm_qwen": {"unsent": 0, "in_progress": top + 1}}},
            {"apps": {"usnm_qwen": {"unsent": 0, "in_progress": 0}}, "results_ready_to_send": top + 1},
            {"apps": {"usnm_qwen": {"unsent": 0, "in_progress": 0}}, "results_in_progress": top + 1},
            {"apps": {"usnm_qwen": {"unsent": 0, "in_progress": 0}}, "zero_work_requests": top + 1},
        )
        for status in bad:
            with self.subTest(status=status), self.assertRaises(ValueError):
                batch.parse_server_status(status)

    def test_global_safety_cap_halts_refill_with_explicit_diagnostic_reason(self):
        # 456 unsent usnm_qwen tasks exceed max_global_pending=400 even though usnm_ocr is 0/0.
        self.fake.other = 456
        xml = status_xml(ocr_unsent=0, ocr_in_progress=0, qwen_unsent=456,
                         quality_unsent=0, quality_in_progress=0, train_unsent=0)
        blocked = self.tick(low_watermark=1, high_watermark=4, max_global_pending=400,
                            server_status=xml)
        self.assertTrue(blocked["backpressure"])
        self.assertEqual(blocked["backpressure_reason"], "global_safety_cap")
        self.assertEqual(blocked["selected"], 0)
        self.assertEqual(self.fake.actions, [])
        self.assertTrue(blocked["starvation_alert"])
        self.assertEqual(blocked["alerts"][0]["blocked_by"], "global_safety_cap")
        self.assertEqual(blocked["alerts"][0]["refilled"], 0)

        # Raising max_global_pending above 456 allows usnm_ocr to refill up to its cohort high watermark,
        # after which backpressure_reason explicitly reports cohort_high_watermark rather than global_safety_cap.
        first = self.tick(low_watermark=1, high_watermark=4, max_global_pending=600,
                          server_status=xml)
        self.assertFalse(first["backpressure"])
        self.assertIsNone(first["backpressure_reason"])
        second = self.tick(low_watermark=1, high_watermark=4, max_global_pending=600,
                           server_status=xml)
        self.assertFalse(second["backpressure"])
        self.assertEqual(len(self.fake.jobs), 4)
        at_high = self.tick(low_watermark=1, high_watermark=4, max_global_pending=600,
                            server_status=xml)
        self.assertTrue(at_high["backpressure"])
        self.assertEqual(at_high["backpressure_reason"], "cohort_high_watermark")
        self.assertNotEqual(at_high["backpressure_reason"], blocked["backpressure_reason"])

    def test_low_high_watermark_hysteresis_works_cleanly_across_ticks(self):
        self.fake.other = 456
        xml = status_xml(ocr_unsent=0, ocr_in_progress=0, qwen_unsent=456,
                         quality_unsent=0, quality_in_progress=0, train_unsent=0)
        # Tick 1: at 0 (<= low_watermark 1), enters refill mode and dispatches batch_size=2.
        t1 = self.tick(low_watermark=1, high_watermark=4, max_global_pending=1000,
                       server_status=xml)
        self.assertFalse(t1["backpressure"])
        self.assertTrue(t1["cohort"]["refilling"])
        self.assertEqual(len(self.fake.jobs), 2)

        # Tick 2: at 2 (> low_watermark 1, < high_watermark 4), continues in-progress refill wave up to 4.
        t2 = self.tick(low_watermark=1, high_watermark=4, max_global_pending=1000,
                       server_status=xml)
        self.assertFalse(t2["backpressure"])
        self.assertFalse(t2["cohort"]["refilling"])
        self.assertEqual(len(self.fake.jobs), 4)

        # Tick 3: at high_watermark (4), stops refilling with cohort_high_watermark.
        t3 = self.tick(low_watermark=1, high_watermark=4, max_global_pending=1000,
                       server_status=xml)
        self.assertTrue(t3["backpressure"])
        self.assertEqual(t3["backpressure_reason"], "cohort_high_watermark")
        self.assertEqual(t3["selected"], 4)

        # Tick 4: 2 of the 4 jobs finish and are collected; 2 remain in flight (> low_watermark 1).
        # Hysteresis holds back refill while draining between high_watermark (4) and low_watermark (1).
        job_ids = sorted(self.fake.jobs)
        for job_id in job_ids[:2]:
            self.fake.jobs[job_id]["spool"] = "/project/usnmocr/results/batch1"
        t4 = self.tick(low_watermark=1, high_watermark=4, max_global_pending=1000,
                       server_status=xml)
        self.assertEqual(t4["newly_published"], 2)
        self.assertEqual(t4["cohort_pending"], 2)
        self.assertTrue(t4["backpressure"])
        self.assertEqual(t4["backpressure_reason"], "cohort_hysteresis")
        self.assertEqual(t4["selected"], 4)
        self.assertEqual(len(self.fake.jobs), 4)

        # Tick 5: 1 more job finishes and is collected; now only 1 job remains in flight (<= low_watermark 1).
        # Hysteresis triggers refill back toward high_watermark (4).
        self.fake.jobs[job_ids[2]]["spool"] = "/project/usnmocr/results/batch1"
        t5 = self.tick(low_watermark=1, high_watermark=4, max_global_pending=1000,
                       server_status=xml)
        self.assertEqual(t5["newly_published"], 1)
        self.assertEqual(t5["cohort_pending"], 1)
        self.assertFalse(t5["backpressure"])
        self.assertIsNone(t5["backpressure_reason"])
        self.assertEqual(t5["selected"], 6)
        self.assertEqual(len(self.fake.jobs), 6)

        # Tick 6: completes the refill wave from 3 up to high_watermark (4).
        t6 = self.tick(low_watermark=1, high_watermark=4, max_global_pending=1000,
                       server_status=xml)
        self.assertFalse(t6["backpressure"])
        self.assertEqual(t6["selected"], 7)
        self.assertEqual(len(self.fake.jobs), 7)
        self.assertFalse(t6["cohort"]["refilling"])

    def test_starvation_alert_triggers_when_active_ocr_hosts_face_zero_unsent_work(self):
        self.fake.other = 456
        xml_starved = status_xml(ocr_unsent=0, ocr_in_progress=0, qwen_unsent=456)
        event = self.tick(low_watermark=1, high_watermark=4, max_global_pending=1000,
                          server_status=xml_starved)
        self.assertTrue(event["starvation_alert"])
        self.assertEqual(len(event["alerts"]), 1)
        alert = event["alerts"][0]
        self.assertEqual(alert["code"], "cohort_starvation")
        self.assertEqual(alert["app"], "usnm_ocr")
        self.assertEqual(alert["active_hosts"], 2)
        self.assertEqual(alert["unsent"], 0)
        self.assertEqual(alert["other_app_pending"], 456)
        self.assertEqual(alert["other_app_pending_results"], 513)
        self.assertEqual(alert["refilled"], 2)

        # Once usnm_ocr has > low_watermark runnable work and > 0 unsent work, starvation alert clears.
        xml_healthy = status_xml(ocr_unsent=3, ocr_in_progress=1, qwen_unsent=456)
        healthy = self.tick(low_watermark=1, high_watermark=4, max_global_pending=1000,
                            server_status=xml_healthy)
        self.assertFalse(healthy["starvation_alert"])
        self.assertEqual(healthy["alerts"], [])

        # Repeated zero-work ('No tasks sent') scheduler replies trigger zero_work_starvation.
        self.fake.scheduler_log = (
            "2026-10-17 19:09:01 [PID=12] Sending reply to [HOST#8]: 0 results\n"
            "2026-10-17 19:09:01 [PID=12] No tasks sent\n"
            "2026-10-17 19:09:15 [PID=14] Got 0 new tasks\n"
        )
        zero_reply = self.tick(low_watermark=1, high_watermark=4, max_global_pending=1000,
                               server_status=status_xml(ocr_unsent=0, ocr_in_progress=1, qwen_unsent=456))
        self.assertTrue(zero_reply["starvation_alert"])
        self.assertEqual(zero_reply["zero_work_requests"], 3)
        self.assertEqual(zero_reply["alerts"][0]["code"], "zero_work_starvation")

        # With 0 active hosts and 0 zero-work requests, no starvation alert is emitted.
        self.fake.hosts = 0
        self.fake.scheduler_log = None
        idle = self.tick(low_watermark=1, high_watermark=4, max_global_pending=1000,
                         server_status=xml_starved)
        self.assertFalse(idle["starvation_alert"])
        self.assertEqual(idle["alerts"], [])

    def test_parse_server_status_and_config_cohort_validation(self):
        parsed = batch.parse_server_status(status_xml(ocr_unsent=2, ocr_in_progress=3, qwen_unsent=456).encode())
        self.assertEqual(parsed["apps"]["usnm_ocr"], {"unsent": 2, "in_progress": 3, "runnable": 5})
        self.assertEqual(parsed["apps"]["usnm_qwen"], {"unsent": 456, "in_progress": 0, "runnable": 456})

        from_dict = batch.parse_server_status({
            "tasks_by_app": [{"name": "usnm_ocr", "unsent": 1, "in_progress": 2}],
            "zero_work_hosts": ["host8", "host9"],
        })
        self.assertEqual(from_dict["apps"]["usnm_ocr"]["runnable"], 3)
        self.assertEqual(from_dict["zero_work_requests"], 2)

        for bad in (
            b"<!DOCTYPE html><server_status/>",
            b"<server_status><database_file_states><tasks_by_app><app><name>usnm_ocr</name><unsent>-1</unsent><in_progress>0</in_progress></app></tasks_by_app></database_file_states></server_status>",
            b"<not_status/>",
            b"x" * (batch.MAX_STATUS_BYTES + 1),
        ):
            with self.subTest(bad=bad[:24]), self.assertRaises(ValueError):
                batch.parse_server_status(bad)

        directory = Path(tempfile.mkdtemp(prefix="watermark-config-"))
        try:
            cfg = {
                **self.config,
                "low_watermark": 1,
                "high_watermark": 4,
                "max_global_pending": 1000,
                "cohorts": {
                    "usnm_ocr:cpu": {
                        "app": "usnm_ocr", "platform": "all", "resource": "cpu",
                        "low_watermark": 1, "high_watermark": 4, "pages_per_host": 2,
                    }
                },
            }
            cfg_path = directory / "config.json"
            cfg_path.write_text(json.dumps(cfg))
            loaded = batch.load_config(cfg_path)
            self.assertEqual(loaded["max_global_pending"], 1000)

            status_path = directory / "server_status.xml"
            status_path.write_text(status_xml(ocr_unsent=0, ocr_in_progress=0, qwen_unsent=456))
            out = io.StringIO()
            with patch.object(batch.subprocess, "run", side_effect=AssertionError("offline")), \
                    contextlib.redirect_stdout(out):
                self.assertEqual(batch.main([
                    "--config", str(cfg_path), "--state-dir", str(directory),
                    "--low-watermark", "1", "--high-watermark", "4", "--max-global-pending", "800",
                    "--other-app-budget", "500",
                ]), 0)
            plan = json.loads(out.getvalue())
            self.assertEqual((plan["low_watermark"], plan["high_watermark"], plan["max_global_pending"],
                              plan["other_app_budget"]), (1, 4, 800, 500))
            # A dry run already refuses a budget that leaves the cohort none of the cap, or one
            # without a cap set.
            uncapped = directory / "uncapped.json"
            uncapped.write_text(json.dumps({k: v for k, v in cfg.items() if k != "max_global_pending"}))
            for flags in (["--max-global-pending", "800", "--other-app-budget", "800"],
                          ["--other-app-budget", "500"]):
                err = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    self.assertEqual(batch.main([
                        "--config", str(uncapped), "--state-dir", str(directory), *flags]), 1)
                self.assertEqual(json.loads(err.getvalue())["error"], "invalid other_app_budget")

            with patch.object(batch.Transport, "lock", return_value=contextlib.nullcontext()), \
                    patch.object(batch, "tick", return_value={"event": "boinc_batch_tick"}) as mock_tick, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(batch.main([
                    "--config", str(cfg_path), "--state-dir", str(directory), "--apply",
                    "--low-watermark", "1", "--high-watermark", "4", "--max-global-pending", "800",
                    "--other-app-budget", "500", "--server-status-file", str(status_path),
                ]), 0)
            self.assertEqual(mock_tick.call_args.kwargs["max_global_pending"], 800)
            self.assertEqual(mock_tick.call_args.kwargs["other_app_budget"], 500)
            self.assertNotIn("global_hard_cap", mock_tick.call_args.kwargs)

            # --global-hard-cap (the bound under a budget) shows in a dry run, reaches the tick, and
            # is refused without a budget or outside its range.
            out = io.StringIO()
            hard = ["--low-watermark", "1", "--high-watermark", "4", "--max-global-pending", "9000",
                    "--other-app-budget", "4500", "--global-hard-cap", "12000"]
            with patch.object(batch.subprocess, "run", side_effect=AssertionError("offline")), \
                    contextlib.redirect_stdout(out):
                self.assertEqual(batch.main(["--config", str(cfg_path), "--state-dir", str(directory), *hard]), 0)
            self.assertEqual(json.loads(out.getvalue())["global_hard_cap"], 12000)
            with patch.object(batch.Transport, "lock", return_value=contextlib.nullcontext()), \
                    patch.object(batch, "tick", return_value={"event": "boinc_batch_tick"}) as mock_tick, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(batch.main([
                    "--config", str(cfg_path), "--state-dir", str(directory), "--apply", *hard,
                    "--server-status-file", str(status_path)]), 0)
            self.assertEqual(mock_tick.call_args.kwargs["global_hard_cap"], 12000)
            for flags, error in (
                    (["--max-global-pending", "9000", "--global-hard-cap", "12000"],
                     "--global-hard-cap needs --other-app-budget"),
                    (["--max-global-pending", "800", "--other-app-budget", "500", "--global-hard-cap", "4095"],
                     f"--global-hard-cap is {batch.FEEDER_SHMEM_SLOTS} to {batch.MAX_GLOBAL_PENDING}"),
                    (["--max-global-pending", "9000", "--other-app-budget", "4500", "--global-hard-cap",
                      str(batch.MAX_GLOBAL_PENDING + 1)],
                     f"--global-hard-cap is {batch.FEEDER_SHMEM_SLOTS} to {batch.MAX_GLOBAL_PENDING}"),
                    (["--max-global-pending", "9000", "--other-app-budget", "4500"],
                     "invalid other_app_budget"),
                    # A dry run refuses a bad tail limit too: it returns before the tick's check.
                    (["--backlog-refill-under", "0"], f"--backlog-refill-under is 1 to {batch.MAX_JOBS}"),
                    (["--backlog-refill-under", str(batch.MAX_JOBS + 1)],
                     f"--backlog-refill-under is 1 to {batch.MAX_JOBS}"),
                    (["--refill-first-under", "0"], f"--refill-first-under is 1 to {batch.MAX_JOBS}"),
                    (["--collect-budget-secs", "0"],
                     f"--collect-budget-secs is 1 to {batch.MAX_COLLECT_BUDGET_SECS}"),
                    (["--collect-budget-secs", "60"], batch.COLLECT_BUDGET_NEEDS)):
                err = io.StringIO()
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
                    self.assertEqual(batch.main([
                        "--config", str(cfg_path), "--state-dir", str(directory), *flags]), 1)
                self.assertEqual(json.loads(err.getvalue())["error"], error)
            with patch.object(batch.Transport, "lock", return_value=contextlib.nullcontext()), \
                    patch.object(batch, "tick", return_value={"event": "boinc_batch_tick"}) as mock_tick, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(batch.main([
                    "--config", str(cfg_path), "--state-dir", str(directory), "--apply", *hard,
                    "--backlog-refill-under", "2000", "--refill-first-under", "3000",
                    "--collect-budget-secs", "1200", "--batch-spool-out", "--batch-collect",
                    "--server-status-file", str(status_path)]), 0)
            self.assertEqual(mock_tick.call_args.kwargs["backlog_refill_under"], 2000)
            self.assertEqual(mock_tick.call_args.kwargs["refill_first_under"], 3000)
            self.assertEqual(mock_tick.call_args.kwargs["collect_budget_secs"], 1200)
            transport_arg = mock_tick.call_args.args[2]
            with contextlib.redirect_stderr(io.StringIO()):  # its timings report the status phase
                self.assertEqual(transport_arg.server_status()["apps"]["usnm_qwen"]["unsent"], 456)
        finally:
            for item in directory.iterdir():
                item.unlink()
            directory.rmdir()

    def test_interrupted_export_recovers_at_global_safety_cap(self):
        # Regression for comment 4308880789: with batch_size=2, high_watermark=2, and
        # max_global_pending=2, an interruption after persisting two selections leaves
        # global_pending=2 (via missing) and global_free=0 on retry; existing allocations
        # must still export and submit so work reaches BOINC.
        xml = status_xml(ocr_unsent=0, ocr_in_progress=0, qwen_unsent=0,
                         quality_unsent=0, quality_in_progress=0, train_unsent=0)
        self.fake.crash_export = True
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.tick(low_watermark=1, high_watermark=2, max_global_pending=2, server_status=xml)
        self.assertEqual(len(self.state["selected"]), 2)
        self.assertNotIn("refilling", self.state)
        self.assertEqual(self.fake.jobs, {})

        recovered = self.tick(low_watermark=1, high_watermark=2, max_global_pending=2,
                              server_status=xml)
        self.assertEqual(recovered["selected"], 2)
        self.assertEqual(len(self.fake.jobs), 2)
        self.assertEqual(
            [action[0] for action in self.fake.actions],
            ["export", "submit", "submit"],
        )

    def test_interrupted_first_refill_resumes_under_hysteresis(self):
        # Regression for comment 4308880809: with low=1, high=4 and batch_size=2, interruption
        # after persisting selections but before completing export leaves two allocated pages
        # and no saved refilling flag; retry enters hysteresis (pending=2) for fresh allocation
        # but must still export and submit the recovered reservations.
        xml = status_xml(ocr_unsent=0, ocr_in_progress=0, qwen_unsent=0,
                         quality_unsent=0, quality_in_progress=0, train_unsent=0)
        self.fake.crash_export = True
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.tick(low_watermark=1, high_watermark=4, max_global_pending=10, server_status=xml)
        self.assertEqual(len(self.state["selected"]), 2)
        self.assertNotIn("refilling", self.state)
        self.assertEqual(self.fake.jobs, {})

        recovered = self.tick(low_watermark=1, high_watermark=4, max_global_pending=10,
                              server_status=xml)
        self.assertEqual(recovered["selected"], 2)
        self.assertEqual(len(self.fake.jobs), 2)
        self.assertEqual(
            [action[0] for action in self.fake.actions],
            ["export", "submit", "submit"],
        )

    def test_non_canonical_ocr_workunits_are_not_double_counted_in_global_pending(self):
        # Regression for comment 4308880830: batch-inventory counts all unassimilated workunits
        # in pending_workunits, but pending_jobs only lists usnm_[0-9a-f]{64}. Three OCR workunits
        # with other names (pending_workunits=3, pending_jobs=[], ocr_unsent=3) must report
        # global_pending=3 (not 6) and allow 1 page to refill under a cap of 4.
        self.fake.other = 3
        xml = status_xml(ocr_unsent=3, ocr_in_progress=0, qwen_unsent=0,
                         quality_unsent=0, quality_in_progress=0, train_unsent=0)
        event = self.tick(low_watermark=3, high_watermark=4, max_global_pending=4,
                          server_status=xml)
        self.assertEqual(event["cohort_pending"], 3)
        self.assertEqual(event["other_app_pending"], 0)
        self.assertEqual(event["global_pending"], 3)
        self.assertFalse(event["backpressure"])
        self.assertEqual(event["selected"], 1)
        self.assertEqual(len(self.fake.jobs), 1)

    def test_228_qwen_workunits_with_456_unsent_replicas_do_not_block_cap_of_400(self):
        # Regression for comment 4308954039: Qwen creates 2 result replicas per workunit,
        # so 228 Qwen workunits in SQL (pending_workunits=228) have 456 unsent replicas in
        # server_status. Workunit-level global_pending must be 228 (not 456) and must not
        # block an empty usnm_ocr cohort under max_global_pending=400, while retaining
        # replica counts separately for diagnostics.
        self.fake.other = 228
        xml = status_xml(ocr_unsent=0, ocr_in_progress=0, qwen_unsent=456,
                         quality_unsent=0, quality_in_progress=0, train_unsent=0)
        event = self.tick(low_watermark=1, high_watermark=4, max_global_pending=400,
                          server_status=xml)
        self.assertFalse(event["backpressure"])
        self.assertIsNone(event["backpressure_reason"])
        self.assertEqual(event["cohort_pending"], 0)
        self.assertEqual(event["other_app_pending"], 228)
        self.assertEqual(event["global_pending"], 228)
        self.assertEqual(event["cohort_pending_results"], 0)
        self.assertEqual(event["other_app_pending_results"], 456)
        self.assertEqual(event["global_pending_results"], 456)
        self.assertEqual(event["selected"], 2)
        self.assertEqual(len(self.fake.jobs), 2)

    def test_other_app_budget_keeps_a_stalled_backlog_from_starving_ocr(self):
        # #1474: 2,000 Qwen workunits whose unsent partner replicas no eligible host can take
        # fill a cap of 2,000 while usnm_ocr is empty and its hosts ask for work.
        self.fake.other = 2000
        xml = status_xml(ocr_unsent=0, ocr_in_progress=0, qwen_unsent=1865,
                         quality_unsent=0, quality_in_progress=0, train_unsent=0)
        caps = {"low_watermark": 1, "high_watermark": 4, "max_global_pending": 2000, "server_status": xml}
        blocked = self.tick(**caps)
        self.assertEqual(blocked["alerts"][0]["blocked_by"], "global_safety_cap")
        self.assertEqual(self.fake.jobs, {})
        # Counted only up to a budget of 1,500, the backlog leaves the cohort 500 of the cap.
        event = self.tick(**caps, other_app_budget=1500)
        self.assertIsNone(event["backpressure_reason"])
        self.assertEqual((event["global_pending"], event["global_pending_counted"]), (2000, 1500))
        self.assertEqual((event["other_app_budget"], event["global_hard_cap"]), (1500, 4096))
        self.assertIsNone(event["alerts"][0]["blocked_by"])
        self.assertEqual(event["alerts"][0]["refilled"], 2)
        self.assertEqual(len(self.fake.jobs), 2)
        # A budget as large as the cap would leave the cohort nothing, and one needs a cap set
        # explicitly, as a dry run checks it.
        with self.assertRaisesRegex(ValueError, "other_app_budget"):
            self.tick(**caps, other_app_budget=2000)
        with self.assertRaisesRegex(ValueError, "other_app_budget"):
            self.tick(server_status=xml, other_app_budget=500)

    def test_under_a_budget_the_feeder_bound_still_holds(self):
        # Every app's work, counted in full, never passes the feeder's 4,096 slots.
        self.fake.other = batch.FEEDER_SHMEM_SLOTS - 1
        xml = status_xml(ocr_unsent=0, ocr_in_progress=0, qwen_unsent=self.fake.other,
                         quality_unsent=0, quality_in_progress=0, train_unsent=0)
        caps = {"low_watermark": 1, "high_watermark": 4, "other_app_budget": 1000, "server_status": xml}
        first = self.tick(**caps, max_global_pending=3000)
        self.assertEqual(first["global_pending_counted"], 1000)
        self.assertEqual(len(self.fake.jobs), 1)
        for cap in (3000, batch.MAX_GLOBAL_PENDING):  # a larger safety cap doesn't lift it
            at_bound = self.tick(**caps, max_global_pending=cap)
            self.assertEqual(at_bound["global_pending"], batch.FEEDER_SHMEM_SLOTS)
            self.assertEqual(at_bound["backpressure_reason"], "global_hard_cap")
            self.assertEqual(at_bound["alerts"][0]["blocked_by"], "global_hard_cap")
            self.assertEqual(len(self.fake.jobs), 1)

    def test_global_hard_cap_raises_the_feeder_bound_under_a_budget(self):
        # --global-hard-cap: all apps' work may pass the feeder's slots, up to the operator's bound.
        self.fake.other = batch.FEEDER_SHMEM_SLOTS + 500
        xml = status_xml(ocr_unsent=0, ocr_in_progress=0, qwen_unsent=self.fake.other,
                         quality_unsent=0, quality_in_progress=0, train_unsent=0)
        caps = {"low_watermark": 1, "high_watermark": 4, "other_app_budget": 1000,
                "max_global_pending": 3000, "server_status": xml}
        held = self.tick(**caps)
        self.assertEqual((held["global_hard_cap"], held["backpressure_reason"]),
                         (batch.FEEDER_SHMEM_SLOTS, "global_hard_cap"))
        self.assertEqual(len(self.fake.jobs), 0)
        raised = self.tick(**caps, global_hard_cap=batch.FEEDER_SHMEM_SLOTS + 501)
        self.assertEqual(raised["global_hard_cap"], batch.FEEDER_SHMEM_SLOTS + 501)
        self.assertEqual(len(self.fake.jobs), 1)  # one unit of room under the raised bound
        at_bound = self.tick(**caps, global_hard_cap=batch.FEEDER_SHMEM_SLOTS + 501)
        self.assertEqual(at_bound["backpressure_reason"], "global_hard_cap")
        self.assertEqual(len(self.fake.jobs), 1)
        # Only with a budget, never below the slots, never above the largest cap.
        for bad in (batch.FEEDER_SHMEM_SLOTS - 1, batch.MAX_GLOBAL_PENDING + 1, True, "5000"):
            with self.assertRaisesRegex(ValueError, "--global-hard-cap is"):
                self.tick(**caps, global_hard_cap=bad)
        with self.assertRaisesRegex(ValueError, "needs --other-app-budget"):
            self.tick(low_watermark=1, high_watermark=4, max_global_pending=3000, server_status=xml,
                      global_hard_cap=5000)
        # A budget is checked against the raised bound and the cap, whichever is lower.
        with self.assertRaisesRegex(ValueError, "other_app_budget"):
            self.tick(**{**caps, "other_app_budget": 5000, "max_global_pending": 9000},
                      global_hard_cap=5000)
        self.tick(**{**caps, "other_app_budget": 4999, "max_global_pending": 9000}, global_hard_cap=5000)

    def test_under_a_budget_the_budgeted_share_and_ocr_work_still_fill_the_cap(self):
        self.fake.other = 1800
        xml = status_xml(ocr_unsent=0, ocr_in_progress=0, qwen_unsent=1800,
                         quality_unsent=0, quality_in_progress=0, train_unsent=0)
        caps = {"low_watermark": 1, "high_watermark": 4, "other_app_budget": 1500, "server_status": xml}
        self.tick(**caps, max_global_pending=1501)
        self.assertEqual(len(self.fake.jobs), 1)
        at_cap = self.tick(**caps, max_global_pending=1501)
        self.assertEqual(at_cap["global_pending_counted"], 1501)
        self.assertEqual(at_cap["backpressure_reason"], "global_safety_cap")
        self.assertEqual(len(self.fake.jobs), 1)

    def test_a_budget_discounts_only_work_the_server_counts_as_other_apps(self):
        # Returned OCR workunits the inventory doesn't list by name, which per-app status
        # doesn't show either, are the cohort's own work and count in full.
        self.fake.other, self.fake.other_app = 1000, "usnm_ocr"
        xml = status_xml(ocr_unsent=0, ocr_in_progress=0, qwen_unsent=0,
                         quality_unsent=0, quality_in_progress=0, train_unsent=0)
        caps = {"low_watermark": 1, "high_watermark": 4, "max_global_pending": 1000,
                "other_app_budget": 0, "server_status": xml}
        event = self.tick(**caps)
        self.assertEqual((event["other_app_pending"], event["other_app_workunits"]), (1000, 0))
        self.assertEqual(event["global_pending_counted"], 1000)
        self.assertEqual(event["backpressure_reason"], "global_safety_cap")
        # A server image without per-app counts: nothing is discounted.
        self.fake.other_app = None
        event = self.tick(**caps)
        self.assertIsNone(event["other_app_workunits"])
        self.assertEqual(event["global_pending_counted"], 1000)
        self.assertEqual(self.fake.jobs, {})

    def test_a_tick_reports_the_units_assigned_to_a_host_with_no_result_after_their_deadline(self):
        # #1944: the server's count by app, passed through; None from an image without it.
        caps = {"low_watermark": 1, "high_watermark": 4}
        self.assertIsNone(self.tick(**caps)["assigned_no_result"])
        inventory = self.fake.inventory
        stale = {"usnm_ocr_native": 2, "usnm_ocr": 190}
        self.fake.inventory = lambda: {**inventory(), "assigned_no_result_by_app": stale}
        self.assertEqual(self.tick(**caps)["assigned_no_result"], {"usnm_ocr": 190, "usnm_ocr_native": 2})
        for bad in ({"usnm_ocr": -1}, {"usnm_ocr": "3"}, ["usnm_ocr"]):
            stale = bad
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "stale assignment"):
                self.tick(**caps)

    def test_non_ocr_cohort_app_selectors_are_rejected(self):
        # Regression for comment 4308954020 and Round-4 selector validation:
        # Transport.submit() and BOINC status/inventory accounting only support
        # application-wide CPU usnm_ocr workunits (app="usnm_ocr", platform="all", resource="cpu").
        for bad_app in ("usnm_qwen", "usnm_surya", "usnm_quality", "other"):
            with self.subTest(app=bad_app):
                with self.assertRaisesRegex(batch.ConfigError, "only dispatches usnm_ocr"):
                    batch.normalize_cohort_apps(bad_app)
                with self.assertRaisesRegex(batch.ConfigError, "only dispatches usnm_ocr"):
                    batch._validate_cohort_spec({"app": bad_app})
                with self.assertRaisesRegex(batch.ConfigError, "only dispatches usnm_ocr"):
                    batch.resolve_watermarks({**self.config, "app": bad_app},
                                             self.fake.inventory())
        # A platform is for a native plan only (#1971), and only one a native build can be bound on.
        for bad_platform in ("x86_64-pc-linux-gnu", "arm64-apple-darwin", "linux"):
            with self.subTest(platform=bad_platform):
                with self.assertRaisesRegex(batch.ConfigError, "application-scoped across all platforms"):
                    batch.normalize_cohort_platform(bad_platform, "usnm_ocr")
                with self.assertRaisesRegex(batch.ConfigError, "application-scoped across all platforms"):
                    batch._validate_native_plan({**self.config, "platform": bad_platform})
                with self.assertRaisesRegex(batch.ConfigError, "application-scoped across all platforms"):
                    batch._validate_native_plan({**self.config, "cohorts": {"c": {"platform": bad_platform}}})
                with self.assertRaisesRegex(batch.ConfigError, "application-scoped across all platforms"):
                    batch.resolve_watermarks({**self.config, "platform": bad_platform},
                                             self.fake.inventory())
        for unknown in ("linux", "aarch64-unknown-linux-gnu", 7):
            with self.subTest(platform=unknown):
                with self.assertRaisesRegex(batch.ConfigError, "application-scoped across all platforms"):
                    batch.normalize_cohort_platform(unknown)
                with self.assertRaisesRegex(batch.ConfigError, "application-scoped across all platforms"):
                    batch._validate_cohort_spec({"platform": unknown})
                with self.assertRaisesRegex(batch.ConfigError, "application-scoped across all platforms"):
                    batch.normalize_cohort_platform(unknown, "usnm_ocr_native")
        for bad_resource in ("gpu", "cuda", "mps"):
            with self.subTest(resource=bad_resource):
                with self.assertRaisesRegex(batch.ConfigError, "CPU-only"):
                    batch.normalize_cohort_resource(bad_resource)
                with self.assertRaisesRegex(batch.ConfigError, "CPU-only"):
                    batch._validate_cohort_spec({"resource": bad_resource})
                with self.assertRaisesRegex(batch.ConfigError, "CPU-only"):
                    batch.resolve_watermarks({**self.config, "resource": bad_resource},
                                             self.fake.inventory())

    def test_empty_matched_cohort_retains_inherited_defaults(self):
        # An explicitly matched empty cohort entry ("small": {}) must retain inherited
        # defaults rather than falling through to another cohort ("large": {"high_watermark": 100}).
        cfg = {
            **self.config,
            "cohort": "small",
            "cohorts": {
                "large": {"high_watermark": 100},
                "small": {},
            },
        }
        resolved = batch.resolve_watermarks(cfg, self.fake.inventory())
        self.assertEqual(resolved["cohort"], "small")
        self.assertEqual(resolved["high_watermark"], 4)
        self.assertEqual(resolved["low_watermark"], 2)

    def test_incomplete_structured_status_counters_are_rejected(self):
        # Structured status entries must provide both unsent and in_progress counters
        # rather than defaulting missing counters to 0 and bypassing the SQL fallback.
        for bad_status in (
            {"apps": {"usnm_ocr": {}}},
            {"apps": {"usnm_ocr": {"unsent": 0}}},
            {"apps": {"usnm_ocr": {"in_progress": 0}}},
            {"tasks_by_app": [{"name": "usnm_ocr"}]},
            {"tasks_by_app": [{"name": "usnm_ocr", "unsent": 1}]},
        ):
            with self.subTest(status=bad_status):
                with self.assertRaisesRegex(ValueError, "missing BOINC app queue counters"):
                    batch.parse_server_status(bad_status)
                with self.assertRaisesRegex(ValueError, "missing BOINC app queue counters"):
                    self.tick(low_watermark=1, high_watermark=4, max_global_pending=10,
                              server_status=bad_status)

    def test_refill_calculation_includes_existing_uncollected_backlog(self):
        # With low=1, high=4, batch_size=3, and 1 foreign reservation in backlog,
        # refilling 3 jobs reaches 4 total pending workunits and must clear refilling=False.
        self.config["batch_size"] = 3
        foreign = record("sn99999999/1900-01-01/ed-1/seq-1", 99)
        foreign["plan"] = "other-plan"
        self.fake.rows.append(foreign)
        xml = status_xml(ocr_unsent=0, ocr_in_progress=0, qwen_unsent=0,
                         quality_unsent=0, quality_in_progress=0, train_unsent=0)
        event = self.tick(low_watermark=1, high_watermark=4, max_global_pending=10,
                          server_status=xml)
        self.assertEqual(event["selected"], 3)
        self.assertEqual(len(self.fake.jobs), 3)
        self.assertFalse(event["cohort"]["refilling"])
        self.assertFalse(self.state["refilling"])

    def test_missing_or_aggregate_only_status_conservatively_uses_sql_backlog(self):
        # Regression for comment 4309021102: when explicit watermarks enable cohort_mode without
        # per-app status (or with aggregate-only status / status omitting usnm_ocr), unattributed
        # SQL workunits in pending_workunits must be counted conservatively toward cohort_pending.
        aggregate_only_xml = (
            "<server_status><database_file_states>"
            "<results_ready_to_send>3</results_ready_to_send>"
            "<results_in_progress>0</results_in_progress>"
            "</database_file_states></server_status>"
        )
        omitting_ocr_xml = (
            "<server_status><database_file_states>"
            "<results_ready_to_send>3</results_ready_to_send>"
            "<results_in_progress>0</results_in_progress>"
            "<tasks_by_app><app><name>usnm_qwen</name><unsent>0</unsent><in_progress>0</in_progress></app></tasks_by_app>"
            "</database_file_states></server_status>"
        )
        for label, status_input in (
            ("missing_status", None),
            ("aggregate_only_xml", aggregate_only_xml),
            ("omitting_ocr_xml", omitting_ocr_xml),
        ):
            with self.subTest(case=label):
                self.setUp()
                self.fake.other = 3
                # With low=1, high=4 and 3 unattributed workunits in SQL, cohort_pending=3 enters
                # hysteresis and admits 0 pages (not 2).
                held_by_hysteresis = self.tick(
                    low_watermark=1, high_watermark=4, max_global_pending=10,
                    server_status=status_input,
                )
                self.assertEqual(held_by_hysteresis["cohort_pending"], 3)
                self.assertEqual(held_by_hysteresis["other_app_pending"], 0)
                self.assertEqual(held_by_hysteresis["selected"], 0)
                self.assertEqual(len(self.fake.jobs), 0)

                # With low=3, high=4 and 3 unattributed workunits in SQL, cohort_pending=3 admits
                # only 1 page (not batch_size=2) to reach high=4.
                refilled_one = self.tick(
                    low_watermark=3, high_watermark=4, max_global_pending=10,
                    server_status=status_input,
                )
                self.assertEqual(refilled_one["cohort_pending"], 3)
                self.assertEqual(refilled_one["selected"], 1)
                self.assertEqual(len(self.fake.jobs), 1)

    def test_healthy_ocr_queue_with_zero_work_replies_does_not_alert(self):
        # Regression for comment 4309021122: when usnm_ocr has a healthy queue (unsent=3,
        # in_progress=1, low_watermark=1), zero-work scheduler replies (e.g. from earlier or
        # another app/incompatible host) must not trigger zero_work_starvation.
        self.fake.other = 228
        self.fake.scheduler_log = (
            "2026-10-17 19:09:01 [PID=12] Sending reply to [HOST#8]: 0 results\n"
            "2026-10-17 19:09:01 [PID=12] No tasks sent\n"
            "2026-10-17 19:09:15 [PID=14] Got 0 new tasks\n"
        )
        healthy_xml = status_xml(ocr_unsent=3, ocr_in_progress=1, qwen_unsent=456)
        event = self.tick(low_watermark=1, high_watermark=4, max_global_pending=1000,
                          server_status=healthy_xml)
        self.assertEqual(event["zero_work_requests"], 3)
        self.assertFalse(event["starvation_alert"])
        self.assertEqual(event["alerts"], [])

    def test_status_failure_does_not_prevent_drain_collection(self):
        # Regression for comment 4309021131: --apply --drain with an unavailable or malformed
        # server status file/endpoint must still collect available results and succeed.
        self.tick(low_watermark=1, high_watermark=4, max_global_pending=10)
        for job in self.fake.jobs.values():
            job["spool"] = "/project/usnmocr/results/batch1"

        directory = Path(tempfile.mkdtemp(prefix="drain-status-"))
        try:
            cfg_path = directory / "config.json"
            cfg_path.write_text(json.dumps(self.config))
            bad_status = directory / "corrupt_status.xml"
            bad_status.write_text("<!DOCTYPE html><broken")
            batch.save(directory / "state.json", {
                "config_sha256": batch.digest(self.config),
                **self.state,
            })

            real_transport = batch.Transport

            def fake_transport(cfg, state_dir, *, status_url=None, status_file=None, **batching):
                self.fake.lock = lambda: contextlib.nullcontext()
                self.fake.server_status = lambda: real_transport(
                    cfg, state_dir, status_url=status_url, status_file=status_file,
                ).server_status()
                return self.fake

            out = io.StringIO()
            with patch.object(batch, "Transport", side_effect=fake_transport), \
                    patch.object(batch.time, "time", return_value=NOW), \
                    contextlib.redirect_stdout(out):
                rc = batch.main([
                    "--config", str(cfg_path), "--state-dir", str(directory),
                    "--apply", "--drain", "--server-status-file", str(bad_status),
                ])
            self.assertEqual(rc, 0)
            drained = json.loads(out.getvalue())
            self.assertTrue(drained["draining"])
            self.assertEqual(drained["published"], 2)
            self.assertEqual(drained["newly_published"], 2)
        finally:
            for item in directory.iterdir():
                item.unlink()
            directory.rmdir()


def surya_config():
    return {
        "schema_version": 1, "env": "dev", "plan": "surya-wave", "app": "usnm_surya",
        "low_watermark": 100, "high_watermark": 400,
        "step_command": ["ssh", "-o", "BatchMode=yes", "usnm-boinc-step@boinc.example"],
        "surya": {"campaign": "surya-wave1", "quality_campaign": "quality-2026",
                  "engine_image": "sha256:" + "1" * 64, "engine_llama": "sha256:" + "2" * 64,
                  "engine_weights": "sha256:" + "3" * 64},
    }


def surya_status(unsent):
    return status_xml().replace("<app><name>usnm_surya</name><unsent>0</unsent>",
                                f"<app><name>usnm_surya</name><unsent>{unsent}</unsent>")


class SuryaFake:
    """Records the bridge steps a Surya tick runs; no inventory, journal or hand-off exists."""

    def __init__(self):
        self.steps = []
        self.fail = None

    def step(self, target, step, **variables):
        self.steps.append((target, step, variables))
        if step == self.fail:
            raise RuntimeError(f"{target}/{step} failed; inspect the execution privately before retrying")


class SuryaPlanTests(unittest.TestCase):
    def setUp(self):
        self.config = surya_config()
        self.state = {}
        self.fake = SuryaFake()
        self.saved = []

    def tick(self, unsent, **kwargs):
        return batch.tick(self.config, self.state, self.fake,
                          lambda: self.saved.append(copy.deepcopy(self.state)), NOW,
                          server_status=surya_status(unsent), **kwargs)

    def load(self, value):
        directory = Path(tempfile.mkdtemp(prefix="surya-config-"))
        try:
            path = directory / "config.json"
            path.write_text(json.dumps(value))
            return batch.load_config(path)
        finally:
            for file in directory.iterdir():
                file.unlink()
            directory.rmdir()

    def test_other_app_budget_is_for_ocr_plans(self):
        # Surya's tick doesn't use the global cap, so a budget there would be silently ignored.
        with self.assertRaisesRegex(ValueError, "OCR plans"):
            self.tick(0, max_global_pending=2000, other_app_budget=500)
        with self.assertRaisesRegex(ValueError, "--global-hard-cap is for OCR plans"):
            self.tick(0, max_global_pending=2000, global_hard_cap=5000)
        directory = Path(tempfile.mkdtemp(prefix="surya-config-"))
        try:
            path = directory / "config.json"
            path.write_text(json.dumps(self.config))
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(batch.main(["--config", str(path), "--state-dir", str(directory),
                                             "--max-global-pending", "2000",
                                             "--other-app-budget", "500"]), 1)
            self.assertIn("OCR plans", err.getvalue())
        finally:
            shutil.rmtree(directory)

    def test_config_validation(self):
        loaded = self.load(self.config)
        self.assertEqual(loaded["surya"]["campaign"], "surya-wave1")
        full = copy.deepcopy(self.config)
        full["surya"].update(timeout_secs=14400, stage_pages=500, submit_units=2000)
        full["server_status_url"] = "https://boinc.example/server_status.php?xml=1"
        self.load(full)
        for label, change in (
            ("no surya", lambda c: c.pop("surya")),
            ("no low", lambda c: c.pop("low_watermark")),
            ("no high", lambda c: c.pop("high_watermark")),
            ("low over high", lambda c: c.update(low_watermark=401)),
            ("zero high", lambda c: c.update(low_watermark=0, high_watermark=0)),
            ("pages config field", lambda c: c.update(pages=[])),
            ("manifest field", lambda c: c.update(manifest="v1/manifest.parquet")),
            ("account field", lambda c: c.update(account="exchange123")),
            ("schema", lambda c: c.update(schema_version=2)),
            ("bad env", lambda c: c.update(env="Dev")),
            ("bad step_command", lambda c: c.update(step_command=["ssh", "a b"])),
            ("http status url", lambda c: c.update(server_status_url="http://boinc.example/s")),
            ("surya not object", lambda c: c.update(surya=[])),
            ("unknown surya key", lambda c: c["surya"].update(extra=1)),
            ("no campaign", lambda c: c["surya"].pop("campaign")),
            ("no quality campaign", lambda c: c["surya"].pop("quality_campaign")),
            ("upper campaign", lambda c: c["surya"].update(campaign="Surya")),
            ("slash campaign", lambda c: c["surya"].update(quality_campaign="a/b")),
            ("long campaign", lambda c: c["surya"].update(campaign="a" * 42)),
            ("tag image", lambda c: c["surya"].update(engine_image="latest")),
            ("short llama", lambda c: c["surya"].update(engine_llama="sha256:" + "2" * 63)),
            ("upper weights", lambda c: c["surya"].update(engine_weights="sha256:" + "A" * 64)),
            ("timeout low", lambda c: c["surya"].update(timeout_secs=59)),
            ("timeout high", lambda c: c["surya"].update(timeout_secs=14401)),
            ("timeout bool", lambda c: c["surya"].update(timeout_secs=True)),
            ("stage zero", lambda c: c["surya"].update(stage_pages=0)),
            ("stage high", lambda c: c["surya"].update(stage_pages=501)),
            ("submit zero", lambda c: c["surya"].update(submit_units=0)),
            ("submit high", lambda c: c["surya"].update(submit_units=2001)),
            ("submit string", lambda c: c["surya"].update(submit_units="200")),
        ):
            with self.subTest(label):
                bad = copy.deepcopy(self.config)
                change(bad)
                with self.assertRaises(ValueError):
                    self.load(bad)

    def test_existing_ocr_configs_stay_valid_and_surya_cannot_ride_an_ocr_plan(self):
        self.assertEqual(self.load(config())["batch"], "test_batch")
        queued = queue_config()
        del queued["pages"]
        self.assertEqual(self.load(queued)["source"], "queue")
        # An OCR plan still names no other app than usnm_ocr.
        with self.assertRaises(ValueError):
            self.load({**config(), "app": "usnm_surya"})

    def test_below_the_low_watermark_stages_crops_then_submits_up_to_the_high_one(self):
        event = self.tick(40)
        crops, submit = self.fake.steps
        self.assertEqual(crops, ("bridge", "surya-stage-crops", {
            "SURYA_CAMPAIGN": "surya-wave1", "QUALITY_CAMPAIGN": "quality-2026",
            "SURYA_ENGINE_IMAGE": "sha256:" + "1" * 64, "SURYA_ENGINE_LLAMA": "sha256:" + "2" * 64,
            "SURYA_ENGINE_WEIGHTS": "sha256:" + "3" * 64, "SURYA_MAX": 50, "SURYA_TIMEOUT_SECS": 600}))
        # 400 - 40 = 360 results of room, two results per unit: 180 units, under the default 200.
        self.assertEqual(submit, ("bridge", "surya-submit", {"SURYA_CAMPAIGN": "surya-wave1", "SURYA_MAX": 180}))
        self.assertEqual((event["ran"], event["unsent"], event["skipped"]),
                         (["surya-stage-crops", "surya-submit"], 40, None))
        self.assertEqual(self.state["surya"]["last_run"]["at"], NOW)
        self.assertEqual([step["step"] for step in self.state["surya"]["last_run"]["steps"]], event["ran"])
        self.assertEqual(self.state["surya"]["unsent"], 40)

    def test_submit_is_capped_by_half_the_room_below_the_high_watermark(self):
        self.tick(100)  # at the low mark counts as low: 300 results of room, 150 units
        self.assertEqual(self.fake.steps[1][2]["SURYA_MAX"], 150)
        self.fake.steps.clear()
        self.config["high_watermark"] = 150
        self.tick(100)
        self.assertEqual(self.fake.steps[1][2]["SURYA_MAX"], 25)
        # Odd headroom rounds down: 51 results of room is 25 units, never 26.
        self.fake.steps.clear()
        self.config["high_watermark"] = 151
        self.tick(100)
        self.assertEqual(self.fake.steps[1][2]["SURYA_MAX"], 25)
        self.fake.steps.clear()
        self.config["surya"]["submit_units"] = 10
        self.tick(100)
        self.assertEqual(self.fake.steps[1][2]["SURYA_MAX"], 10)

    def test_configured_caps_reach_the_steps(self):
        self.config["surya"].update(timeout_secs=1200, stage_pages=7, submit_units=9)
        self.tick(0)
        self.assertEqual(self.fake.steps[0][2]["SURYA_MAX"], 7)
        self.assertEqual(self.fake.steps[0][2]["SURYA_TIMEOUT_SECS"], 1200)
        self.assertEqual(self.fake.steps[1][2]["SURYA_MAX"], 9)

    def test_above_the_low_watermark_runs_nothing(self):
        for unsent in (101, 250, 400, 900):
            with self.subTest(unsent=unsent):
                event = self.tick(unsent)
                self.assertEqual((self.fake.steps, event["ran"], event["skipped"]),
                                 ([], [], "above_low_watermark"))
        self.assertNotIn("last_run", self.state["surya"])
        self.assertEqual(self.state["surya"]["unsent"], 900)

    def test_a_queue_with_room_for_less_than_one_unit_runs_nothing(self):
        for high in (100, 101):
            with self.subTest(high=high):
                self.config.update(low_watermark=100, high_watermark=high)
                self.assertEqual(self.tick(100)["skipped"], "no_room")
                self.assertEqual(self.fake.steps, [])
        self.config.update(high_watermark=102)
        self.assertEqual(self.tick(100)["skipped"], None)
        self.assertEqual(self.fake.steps[1][2]["SURYA_MAX"], 1)

    def test_engine_pins_are_held_to_the_campaign(self):
        self.tick(300)  # a quiet tick still records the campaign's pins
        self.assertEqual(self.state["surya"]["engine"]["SURYA_ENGINE_WEIGHTS"], "sha256:" + "3" * 64)
        self.config["surya"]["engine_weights"] = "sha256:" + "4" * 64
        with self.assertRaisesRegex(ValueError, "engine pins changed for campaign surya-wave1"):
            self.tick(0)
        self.assertEqual(self.fake.steps, [])
        self.assertEqual(self.state["surya"]["engine"]["SURYA_ENGINE_WEIGHTS"], "sha256:" + "3" * 64)
        # The same change under a new campaign name starts a fresh record.
        self.config["surya"]["campaign"] = "surya-wave2"
        self.tick(0)
        self.assertEqual([step[1] for step in self.fake.steps], ["surya-stage-crops", "surya-submit"])
        self.assertEqual(self.fake.steps[0][2]["SURYA_ENGINE_WEIGHTS"], "sha256:" + "4" * 64)
        self.assertEqual(self.state["surya"]["campaign"], "surya-wave2")
        self.assertEqual(self.state["surya"]["engine"]["SURYA_ENGINE_WEIGHTS"], "sha256:" + "4" * 64)
        # Watermarks and caps may still change within the campaign.
        self.fake.steps.clear()
        self.config.update(high_watermark=300)
        self.config["surya"]["submit_units"] = 20
        self.tick(0)
        self.assertEqual(self.fake.steps[1][2]["SURYA_MAX"], 20)

    def test_a_previous_run_stays_on_record_through_a_quiet_tick(self):
        self.tick(0)
        self.tick(300)
        self.assertEqual(self.state["surya"]["last_run"]["unsent"], 0)
        self.assertEqual(self.state["surya"]["unsent"], 300)

    def test_interrupted_first_stage_keeps_engine_pins_across_restart(self):
        for previous_campaign in (False, True):
            with self.subTest(previous_campaign=previous_campaign):
                self.setUp()
                if previous_campaign:
                    self.tick(300)
                    self.config["surya"]["campaign"] = "surya-wave2"
                self.fake.fail = "surya-stage-crops"
                with self.assertRaises(RuntimeError):
                    self.tick(0)
                # A failed step may already have written units with the original pins.
                self.state = copy.deepcopy(self.saved[-1]) if self.saved else {}
                self.config["surya"]["engine_weights"] = "sha256:" + "4" * 64
                self.fake.fail = None
                self.fake.steps.clear()
                with self.assertRaisesRegex(ValueError, "engine pins changed"):
                    self.tick(0)
                self.assertEqual(self.fake.steps, [])

    def test_a_failed_stage_stops_before_submit_and_a_failed_submit_keeps_the_stage_on_record(self):
        self.fake.fail = "surya-stage-crops"
        with self.assertRaises(RuntimeError):
            self.tick(0)
        self.assertEqual([step[1] for step in self.fake.steps], ["surya-stage-crops"])
        self.assertNotIn("last_run", self.state["surya"])
        self.fake.steps.clear()
        self.fake.fail = "surya-submit"
        with self.assertRaises(RuntimeError):
            self.tick(0)
        self.assertEqual([step["step"] for step in self.state["surya"]["last_run"]["steps"]],
                         ["surya-stage-crops"])

    def test_missing_status_or_app_counts_run_nothing(self):
        with self.assertRaises(ValueError):
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW,
                       server_status=surya_status(0).replace("usnm_surya", "usnm_other"))
        with self.assertRaises(ValueError):
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW)
        self.assertEqual(self.fake.steps, [])

    def test_drain_runs_nothing_and_needs_no_status(self):
        event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, drain=True)
        self.assertEqual((self.fake.steps, event["skipped"]), ([], "draining"))

    def test_watermark_flags_override_the_config(self):
        self.tick(150, low_watermark=200, high_watermark=300)
        self.assertEqual(self.fake.steps[1][2]["SURYA_MAX"], 75)

    def test_steps_go_through_step_command_with_the_vars_in_order(self):
        transport = batch.Transport(self.config, Path("."))
        with patch.object(transport, "run", return_value="") as run:
            batch.tick(self.config, self.state, transport, lambda: None, NOW,
                       server_status=surya_status(10))
        crops = run.call_args_list[0].args[0]
        self.assertIn("surya-stage-crops", crops)
        self.assertEqual(sum(arg == "--var" for arg in crops), 7)
        submit = run.call_args_list[1].args[0]
        self.assertEqual(submit, self.config["step_command"] + [
            "--env", "dev", "--target", "bridge", "--step", "surya-submit", "--wait-mins", "30",
            "--var", "SURYA_CAMPAIGN=surya-wave1", "--var", "SURYA_MAX=195"])

    def test_main_what_if_prints_the_steps_and_runs_nothing(self):
        directory = Path(tempfile.mkdtemp(prefix="surya-main-"))
        try:
            path = directory / "config.json"
            path.write_text(json.dumps(self.config))
            out = io.StringIO()
            with patch.object(batch.subprocess, "run", side_effect=AssertionError("offline")), \
                    patch.object(batch.urllib.request, "urlopen", side_effect=AssertionError("offline")), \
                    contextlib.redirect_stdout(out):
                self.assertEqual(batch.main(["--config", str(path), "--state-dir", str(directory / "state")]), 0)
            event = json.loads(out.getvalue())
            self.assertFalse(event["apply"])
            steps = event["steps_if_at_or_below_low_watermark"]
            self.assertEqual([step["step"] for step in steps], ["surya-stage-crops", "surya-submit"])
            self.assertEqual(steps[1]["vars"]["SURYA_MAX"], 200)
            self.assertFalse((directory / "state").exists())
        finally:
            for file in directory.iterdir():
                file.unlink()
            directory.rmdir()

    def test_main_apply_ticks_under_the_host_lock_and_may_change_the_config_later(self):
        directory = Path(tempfile.mkdtemp(prefix="surya-apply-"))
        try:
            path = directory / "config.json"
            status = directory / "status.xml"
            status.write_text(surya_status(0))
            fake = SuryaFake()
            fake.lock = lambda: contextlib.nullcontext()
            fake.server_status = lambda: batch.parse_server_status(status.read_bytes())
            for high in (400, 300):
                path.write_text(json.dumps({**self.config, "high_watermark": high}))
                fake.steps.clear()
                out = io.StringIO()
                with patch.object(batch, "Transport", return_value=fake), \
                        contextlib.redirect_stdout(out):
                    self.assertEqual(batch.main(["--config", str(path), "--state-dir", str(directory),
                                                 "--apply"]), 0)
                self.assertEqual(json.loads(out.getvalue())["ran"], ["surya-stage-crops", "surya-submit"])
                self.assertEqual(fake.steps[1][2]["SURYA_MAX"], min(200, high // 2))
            saved = json.loads((directory / "state.json").read_text())
            self.assertEqual(saved["surya"]["last_run"]["steps"][1]["vars"]["SURYA_MAX"], 150)
            self.assertEqual(saved["surya"]["engine"]["SURYA_ENGINE_LLAMA"], "sha256:" + "2" * 64)
        finally:
            for file in directory.iterdir():
                file.unlink()
            directory.rmdir()

    def test_an_ocr_config_still_ticks_as_before(self):
        fake = Fake()
        event = batch.tick(config(), {}, fake, lambda: None, NOW)
        self.assertEqual(event["event"], "boinc_batch_tick")
        self.assertEqual([action[0] for action in fake.actions], ["export", "submit", "submit"])


class StepChunkingTests(unittest.TestCase):
    """A tick may handle up to MAX_TICK_PAGES pages; each step still takes at most STEP_IDS."""

    def ids(self, n):
        return [f"{i:064x}" for i in range(1, n + 1)]

    def steps(self, transport, call):
        sent = []
        with patch.object(transport, "step", side_effect=lambda t, n, **v: sent.append((t, n, v))):
            call()
        return sent

    def test_batch_size_goes_up_to_max_tick_pages(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = directory / "plan.json"
        top = batch.MAX_TICK_PAGES
        path.write_text(json.dumps(dict(config(), batch_size=top)))
        self.assertEqual(batch.load_config(path)["batch_size"], top)
        path.write_text(json.dumps(dict(config(), batch_size=top + 1)))
        with self.assertRaisesRegex((ValueError, RuntimeError), "batch_size"):
            batch.load_config(path)

    def test_submit_and_collect_split_into_steps_of_100(self):
        jobs = self.ids(250)
        t = batch.Transport(queue_config(), Path("."), batch_submit=True, batch_spool_out=True,
                            batch_collect=True)
        sent = self.steps(t, lambda: t.submit_batch(jobs))
        self.assertEqual([len(v["JOB_IDS"].split(",")) for _, _, v in sent], [100, 100, 50])
        self.assertEqual(",".join(v["JOB_IDS"] for _, _, v in sent), ",".join(jobs))
        pairs = [(j, f"/project/usnmocr/results/{i}") for i, j in enumerate(jobs)]
        sent = self.steps(t, lambda: t.collect_batch(pairs))
        self.assertEqual([(n, len((v.get("HANDOFF_SPOOLS") or v["JOB_IDS"]).split(","))) for _, n, v in sent],
                         [("spool-out", 100), ("spool-out", 100), ("spool-out", 50),
                          ("collect", 100), ("collect", 100), ("collect", 50)])

    def test_a_failed_chunk_still_tries_the_rest_then_raises(self):
        jobs = self.ids(150)
        pairs = [(j, f"/project/usnmocr/results/{i}") for i, j in enumerate(jobs)]
        t = batch.Transport(queue_config(), Path("."), batch_spool_out=True, batch_collect=True)
        sent = []

        def step(target, name, **v):
            sent.append(name)
            if name == "spool-out" and not sent.count("spool-out") - 1:
                raise BatchedStepsTests.spool_out_failure(v["BATCH_NONCE"])

        with patch.object(t, "step", side_effect=step), self.assertRaisesRegex(RuntimeError, "spool-out"):
            t.collect_batch(pairs)
        self.assertEqual(sent, ["spool-out", "spool-out", "collect", "collect"])

    def test_bundles_are_never_split_across_submit_steps(self):
        ids = self.ids(300)
        units = [ids[i:i + 10] for i in range(0, 300, 10)]
        cfg = dict(queue_config(), pages_per_unit={"ocr-bulk": 10}, bundle_app_version=106)
        t = batch.Transport(cfg, Path("."), batch_submit=True)
        sent = self.steps(t, lambda: t.submit_batch(ids, units))
        groups = [v["JOB_UNITS"].split(",") for _, _, v in sent]
        self.assertEqual([len(g) for g in groups], [25, 5])
        self.assertTrue(all(len(u.split("+")) == 10 for g in groups for u in g))
        self.assertEqual(batch.unit_steps([ids[:200], ids[200:290], ids[290:]]),
                         [[ids[:200]], [ids[200:290], ids[290:]]])
        full = [ids[i:i + 32] for i in range(0, 256, 32)]
        self.assertEqual(batch.unit_steps(full), [full])

    def test_claim_and_export_steps_take_up_to_wide_step_ids(self):
        # 29 Nov: each step's ssh, podman and start-up cost 15-20 s whatever it took, so claim and
        # export take WIDE_STEP_IDS (500) a step; the other steps keep STEP_IDS.
        self.assertEqual((batch.WIDE_STEP_IDS, batch.STEP_IDS), (500, 100))
        t = batch.Transport(queue_config(), Path("."))
        asked = []

        def step_claim(count):
            asked.append(count)
            return [message(len(asked) * 1000 + i) for i in range(count)]

        with patch.object(t, "claim_step", side_effect=step_claim):
            self.assertEqual(len(t.claim(1200)), 1200)
        self.assertEqual(asked, [500, 500, 200])
        script = (batch.REPO / "boinc/images/bridge/handoff-job.sh").read_text()
        for limit in ('[ "$max" -le 500 ]', '[ "${#all_pages[@]}" -le 500 ]', '[ "${#jobs[@]}" -le 500 ]',
                      '[ "${#scans[@]}" -le 500 ]', 'HANDOFF_PAGES is at most 500 queue-fed pages'):
            self.assertIn(limit, script)

    @patch.object(batch, "WIDE_STEP_IDS", 100)
    def test_claim_takes_up_to_100_a_step_and_stops_when_the_queue_runs_dry(self):
        t = batch.Transport(queue_config(), Path("."))
        asked = []

        def step_claim(count):
            asked.append(count)
            return [message(len(asked) * 1000 + i) for i in range(count if len(asked) < 3 else 7)]

        with patch.object(t, "claim_step", side_effect=step_claim):
            got = t.claim(350)
        self.assertEqual(asked, [100, 100, 100])
        self.assertEqual(len(got), 207)
        asked.clear()
        with patch.object(t, "claim_step", side_effect=step_claim):
            self.assertEqual(len(t.claim(30)), 30)
        self.assertEqual(asked, [30])

    @patch.object(batch, "WIDE_STEP_IDS", 100)
    def test_claim_goes_on_past_a_step_that_spent_its_receive_budget(self):
        # #1751: a step that reads past settled held or unusable messages to its budget takes
        # fewer pages than asked for while the queue still holds usable ones further back.
        t = batch.Transport(queue_config(), Path("."))
        steps = [(0, True), (40, True), (5, False), (100, False)]
        asked = []

        def step_claim(count):
            got, spent = steps[len(asked)]
            asked.append(count)
            t.last_claim_summary = {"budget_spent": spent}
            return [message(len(asked) * 1000 + i) for i in range(got)]

        with patch.object(t, "claim_step", side_effect=step_claim):
            got = t.claim(150)
        self.assertEqual(asked, [100, 100, 100])
        self.assertEqual(len(got), 45)
        # Out of time: no new step however the last one ended, even a full one; its claims stay.
        for first in ((0, True), (100, False)):
            with self.subTest(first=first):
                asked.clear()
                steps[0] = first
                clock = iter([0, batch.CLAIM_SECONDS + 1])
                with patch.object(t, "claim_step", side_effect=step_claim), \
                        patch.object(batch.time, "monotonic", side_effect=lambda: next(clock)):
                    self.assertEqual(len(t.claim(150)), first[0])
                self.assertEqual(asked, [100])

    def test_held_pages_list_is_put_once_per_change(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        t = batch.Transport(queue_config(), directory)
        plan = queue_config()["plan"]
        calls, bodies = [], {}
        listed = []

        def az(*args):
            calls.append(args)
            if args[0] == "upload":
                bodies[args[2]] = json.loads((directory / "held-pages.json").read_text())
                listed.append(args[2]) if args[2] not in listed else None
            elif args[0] == "list":
                return json.dumps(listed + [f"scheduler/held-pages/{plan}0.0000.json"])
            elif args[0] == "delete":
                listed.remove(args[2])
            return ""

        with patch.object(t, "az", side_effect=az), patch.object(batch, "HELD_PAGES_PER_PART", 2):
            self.assertTrue(t.publish_held({"d": ["a" * 64]}))
            self.assertFalse(t.publish_held({"d": ["a" * 64]}))
            self.assertTrue(t.publish_held({"d": ["a" * 64], "e": ["b" * 64], "f": ["c" * 64]}))
            self.assertEqual(sorted(listed), [f"scheduler/held-pages/{plan}.0000.json",
                                              f"scheduler/held-pages/{plan}.0001.json"])
            self.assertEqual(bodies[f"scheduler/held-pages/{plan}.0001.json"],
                             {"schema_version": 1, "pages": {"f": ["c" * 64]}})
            # A shorter list takes the plan's surplus part away, and only the plan's own.
            self.assertTrue(t.publish_held({"d": ["a" * 64]}))
        self.assertEqual(listed, [f"scheduler/held-pages/{plan}.0000.json"])
        deleted = [c[2] for c in calls if c[0] == "delete"]
        self.assertEqual(deleted, [f"scheduler/held-pages/{plan}.0001.json"])

    def test_held_pages_parts_in_a_local_handoff(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        root.chmod(0o700)
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        t = batch.Transport(queue_config(), state)
        t.handoff_root = root
        plan = queue_config()["plan"]
        with patch.object(batch, "HELD_PAGES_PER_PART", 1):
            t.publish_held({"d": ["a" * 64], "e": ["b" * 64]})
            t.publish_held({"d": ["a" * 64]})
        self.assertEqual(sorted(p.name for p in (root / "scheduler/held-pages").glob("*.json")),
                         [f"{plan}.0000.json"])

    @patch.object(batch, "WIDE_STEP_IDS", 100)
    def test_a_later_claim_failure_keeps_every_earlier_claim(self):
        t = batch.Transport(queue_config(), Path("."))
        first = [message(i) for i in range(1, 101)]
        for error in (batch.ClaimFailed("handoff/claim failed", [message(500)]),
                      RuntimeError("handoff/claim failed"), OSError("/private/path unreadable")):
            with self.subTest(error=type(error).__name__), \
                    patch.object(t, "claim_step", side_effect=[first, error]), \
                    self.assertRaises(batch.ClaimFailed) as caught:
                t.claim(200)
            extra = [message(500)] if isinstance(error, batch.ClaimFailed) else []
            self.assertEqual(caught.exception.claims, first + extra)
            self.assertNotIn("/private/path", str(caught.exception))

    def test_release_and_push_split_into_steps_of_100(self):
        t = batch.Transport(queue_config(), Path("."))
        sent = self.steps(t, lambda: t.release([(f"doc{i}", "a" * 64, None) for i in range(230)]))
        self.assertEqual([len(v["HANDOFF_DOCS"].split(",")) for _, _, v in sent], [100, 100, 30])
        bases = [f"keep/b/sn{i:08d}/1900-01-01/1/{i}" for i in range(210)]
        calls = []

        def push(group, skip, journaled):
            calls.append(len(group))
            return {b: b + ".jp2" for b in group[:-1]}, [group[-1]], {}, []

        with patch.object(t, "push_page_step", side_effect=push):
            found, missing, truncated = t.push_pages(bases)
        self.assertEqual(calls, [100, 100, 10])
        self.assertEqual((len(found), len(missing), truncated), (207, 3, {}))



def scoped_config(plan="native-feed-9"):
    value = queue_config()
    value.update(plan=plan, step_command=["ssh", "root@boinc.example", "--"])
    return value


class PlanScopeTransportTests(unittest.TestCase):
    """--plan-scope (#1836): the plan's own lease and reports, and PLAN_SCOPE on its host steps."""

    def transport(self, config=None, **kwargs):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        return batch.Transport(config or scoped_config(), directory,
                               onprem_handoff=("claim", "collect", "export"), plan_scope=True, **kwargs)

    def test_scoped_steps_carry_the_plan_and_others_do_not(self):
        transport = self.transport()
        for target, step in sorted(batch.SCOPED_STEPS):
            argv, _, route = transport._step_argv(target, step, {})
            self.assertTrue(route.startswith("onprem/"), (target, step))
            self.assertIn("PLAN_SCOPE=native-feed-9", argv, (target, step))
        for target, step in (("bridge", "gold-onboard"), ("bridge", "gold-promote"), ("bridge", "wu-terminal"),
                             ("handoff", "deadline-retry")):
            argv, _, _ = transport._step_argv(target, step, {})
            self.assertFalse([a for a in argv if a.startswith("PLAN_SCOPE=")], (target, step))
        unscoped = batch.Transport(scoped_config(), transport.directory,
                                   onprem_handoff=("claim", "collect", "export"))
        argv, _, _ = unscoped._step_argv("handoff", "collect", {})
        self.assertFalse([a for a in argv if a.startswith("PLAN_SCOPE=")])
        self.assertEqual(unscoped.report_name("inventory.json"), "scheduler/inventory.json")

    def test_reports_and_lease_are_the_plans_own(self):
        transport = self.transport()
        self.assertEqual(transport.report_name("inventory.json"), "scheduler/plans/native-feed-9/inventory.json")
        read = []

        def blob(name):
            read.append(name)
            return {"nonce": nonce[0], "schema_version": 1}

        nonce = [None]

        def step(target, name, **variables):
            nonce[0] = variables["BATCH_NONCE"]
            return ""

        with patch.object(transport, "step", side_effect=step), patch.object(transport, "blob", side_effect=blob):
            transport.inventory()
            transport.native_spot("x", "")
            transport.container_spot("x", "", None, 60)
        self.assertEqual(read, ["scheduler/plans/native-feed-9/inventory.json",
                                "scheduler/plans/native-feed-9/native-spot.json",
                                "scheduler/plans/native-feed-9/container-spot.json"])
        calls = []

        def az(*args):
            calls.append(args)
            return "true" if args[0] == "exists" else ""

        with patch.object(transport, "az", side_effect=az):
            with transport.lock():
                pass
        names = {args[args.index("--blob-name") + 1] for args in calls if args[0] == "lease"}
        self.assertEqual(names, {"scheduler/plans/native-feed-9/controller.lock"})
        self.assertEqual([args[1] for args in calls if args[0] == "lease"], ["acquire", "release"])

    def test_a_renewal_still_running_when_the_lock_is_given_up_ends_quietly(self):
        # 29 Nov: a lock-renew outlasted the tick's join; the tick then gave the lock up, and the
        # renewal's failure read the cleared deadline: a TypeError in the heartbeat thread.
        transport = self.transport(local_lock=True, ssh_reads=True)
        renewing, finish = threading.Event(), threading.Event()
        errors = []

        def run(argv, label, **kwargs):
            return json.dumps({"generation": 4}) if label == "handoff/lock-acquire" else ""

        def slow_renew(argv, **kwargs):
            renewing.set()
            finish.wait(5)
            return subprocess.CompletedProcess(argv, 1, "", "renew timed out")

        hook = threading.excepthook
        threading.excepthook = lambda args: errors.append(args.exc_value)
        try:
            with patch.object(transport, "run", side_effect=run), \
                    patch.object(batch, "LOCK_HEARTBEAT_SECS", 0.01), \
                    patch.object(batch, "LOCK_HEARTBEAT_JOIN_SECS", 0.05), \
                    patch.object(batch.subprocess, "run", side_effect=slow_renew):
                with transport.lock():
                    renewing.wait(5)
                threads = [t for t in threading.enumerate() if t.name == "lock-heartbeat"]
                finish.set()
                for thread in threads:
                    thread.join(5)
        finally:
            threading.excepthook = hook
        self.assertTrue(threads)
        self.assertEqual(errors, [])
        self.assertIsNone(transport.lock_deadline)

    def test_local_lock_and_ssh_reads_keep_each_plans_own_lock_record(self):
        transport = self.transport(local_lock=True, ssh_reads=True)
        self.assertTrue(transport.plan_scope and transport.local_lock and transport.ssh_reads)
        calls = []

        def run(argv, label, **kwargs):
            calls.append(argv)
            return json.dumps({"generation": 4}) if label == "handoff/lock-acquire" else ""

        with patch.object(transport, "run", side_effect=run), patch.object(batch, "LOCK_HEARTBEAT_SECS", 3600):
            with transport.lock():
                transport.step("handoff", "collect", JOB_ID="1" * 64)
                transport.step("bridge", "batch-inventory", BATCH_NONCE="n" * 32, HANDOFF_URL="/handoff-state")
                transport.step("handoff", "write-held-pages", HELD_PLAN="p", _stdin="{}")
                transport.step("handoff", "lock-status")
                transport.step("bridge", "native-spot", BATCH_NONCE="n" * 32)
        steps = [a[a.index("--step") + 1] for a in calls]
        self.assertEqual(steps, ["lock-acquire", "collect", "batch-inventory", "write-held-pages",
                                 "lock-status", "native-spot", "lock-release"])
        for argv, step in zip(calls, steps):
            self.assertEqual("LOCK_PLAN=native-feed-9" in argv, step != "native-spot", step)
            self.assertEqual("PLAN_SCOPE=native-feed-9" in argv,
                             ("handoff" if step in ("collect",) else "bridge", step) in batch.SCOPED_STEPS, step)
        # The plan's reports are read from its own directory on the host, over ssh.
        self.assertEqual(transport.report_name("inventory.json"), "scheduler/plans/native-feed-9/inventory.json")

    def test_without_the_local_lock_no_lock_plan_is_sent(self):
        transport = self.transport()
        argv, _, _ = transport._step_argv("handoff", "collect", {})
        self.assertFalse([a for a in argv if a.startswith("LOCK_")])

    def test_refusals(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        for config, kwargs in (
                (scoped_config("Native_9"), {}),
                (scoped_config("../x"), {}),
                ({**scoped_config(), "step_command": None}, {}),
                (scoped_config(), {"onprem_handoff": ("claim", "collect")}),
                ({**scoped_config(), "handoff_root": "/tmp/x"}, {}),
                (scoped_config(), {"local_lock": True}),
                (scoped_config(), {"ssh_reads": True})):
            with self.subTest(plan=config["plan"], kwargs=kwargs):
                options = {"onprem_handoff": ("claim", "collect", "export"), **kwargs}
                with self.assertRaisesRegex(ValueError, "--plan-scope needs|--local-lock|--ssh-reads"):
                    batch.Transport(config, directory, plan_scope=True, **options)


class AdmissionPriorityTests(unittest.TestCase):
    def test_a_waiting_priority_plan_goes_before_other_waiters(self):
        import tempfile, threading, time as _time
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "admission.lock"
            holder = batch.Admission(path, 0)
            self.assertTrue(holder.acquire())
            main = batch.Admission(path, 5, poll_secs=0.01, priority=True)
            result = {}
            thread = threading.Thread(target=lambda: result.update(main=main.acquire()))
            thread.start()
            _time.sleep(0.2)  # main is waiting, marker held shared
            native = batch.Admission(path, 0.3, poll_secs=0.01)
            holder.release()
            # The lock is free, but the waiting priority plan has it first: native yields.
            thread.join(5)
            self.assertTrue(result["main"])
            self.assertFalse(native.acquire())
            main.release()
            self.assertTrue(native.acquire())
            native.release()

    def test_a_non_priority_plan_yields_while_a_priority_plan_waits(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "admission.lock"
            marker = batch.Admission(path, 0).marker_path.open("a")
            fcntl.flock(marker, fcntl.LOCK_SH)
            try:
                self.assertFalse(batch.Admission(path, 0.2, poll_secs=0.01).acquire())
                priority = batch.Admission(path, 0.2, poll_secs=0.01, priority=True)
                self.assertTrue(priority.acquire())
                priority.release()
            finally:
                marker.close()
            self.assertTrue(batch.Admission(path, 0.2, poll_secs=0.01).acquire())

    def test_the_marker_stays_held_through_a_non_priority_admission_attempt(self):
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "admission.lock"
            plan = batch.Admission(path, 0)
            probe = plan.marker_path.open("a")
            self.addCleanup(probe.close)
            real, seen = fcntl.flock, []

            def flock(handle, operation):
                if operation == fcntl.LOCK_EX | fcntl.LOCK_NB and getattr(handle, "name", "") == str(path):
                    # The instant of admission: a priority plan marking itself waiting must not get in.
                    try:
                        real(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        real(probe, fcntl.LOCK_UN)
                        seen.append("marker free")
                    except BlockingIOError:
                        seen.append("marker held")
                return real(handle, operation)

            with mock.patch.object(batch.fcntl, "flock", flock):
                self.assertTrue(plan.acquire())
            self.assertEqual(seen, ["marker held"])
            plan.release()
            # Released after the attempt: a priority plan can mark itself waiting again.
            real(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
            real(probe, fcntl.LOCK_UN)

    def test_a_priority_plans_timeout_drops_its_marker(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "admission.lock"
            holder = batch.Admission(path, 0)
            self.assertTrue(holder.acquire())
            self.assertFalse(batch.Admission(path, 0.1, poll_secs=0.01, priority=True).acquire())
            holder.release()
            self.assertTrue(batch.Admission(path, 0.1, poll_secs=0.01).acquire())


class AdmissionLockTests(unittest.TestCase):
    def test_one_holder_at_a_time_and_a_bounded_wait(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        path = directory / "admission.lock"
        first = batch.Admission(path, 0)
        second = batch.Admission(path, 0.3, poll_secs=0.05)
        self.assertTrue(first.acquire())
        started = time.monotonic()
        self.assertFalse(second.acquire())
        self.assertGreaterEqual(time.monotonic() - started, 0.3)
        self.assertFalse(second.held)
        first.release()
        self.assertTrue(second.acquire())
        self.assertTrue(second.held)
        with self.assertRaisesRegex(ValueError, "already held"):
            second.acquire()
        second.release()
        second.release()  # releasing twice is harmless
        with self.assertRaisesRegex(ValueError, "admission-wait-secs"):
            batch.Admission(path, batch.MAX_ADMISSION_WAIT_SECS + 1)


class World:
    """One hand-off container, queue and BOINC server that two plans' ticks share (#1836)."""

    def __init__(self, waiting):
        self.mutex = threading.Lock()
        self.rows = []
        self.jobs = {}
        self.waiting = list(waiting)
        self.exports = []
        self.next_job = 1
        # Other apps' pending workunits, by the server's per-app count.
        self.other = 0


class PlanView(QueueFake):
    """One plan's transport onto a World: every plan's journals, one queue, one server. Claims and
    exports take a while, as the real steps do, so two ticks without the admission lock overlap."""

    def __init__(self, world, plan, *, claim_barrier=None):
        super().__init__([])
        self.world = world
        self.plan = plan
        self.rows = world.rows
        self.jobs = world.jobs
        self.claim_barrier = claim_barrier

    def records(self):
        with self.world.mutex:
            return copy.deepcopy(self.world.rows)

    def inventory(self):
        with self.world.mutex:
            self.other = self.world.other
            return super().inventory()

    def claim(self, count):
        if self.claim_barrier is not None:
            with contextlib.suppress(threading.BrokenBarrierError):
                self.claim_barrier.wait(timeout=2)
        time.sleep(0.05)
        with self.world.mutex:
            taken, self.world.waiting = self.world.waiting[:count], self.world.waiting[count:]
        self.actions.append(("claim", count))
        return copy.deepcopy(taken)

    def export(self, pages, job_ids=()):
        time.sleep(0.05)
        with self.world.mutex:
            for page in pages:
                job_id = f"{self.world.next_job:064x}"
                self.world.next_job += 1
                self.world.exports.append((self.plan, page["page"]))
                self.world.rows.append({
                    "stage": "reserved", "plan": self.plan,
                    "job": {"id": job_id, "message": {"page": page["page"], "batch": page["batch"]},
                            "engine": {"image": "sha256:" + "a" * 64}}})

    def submit(self, job_id):
        time.sleep(0.02)
        with self.world.mutex:
            self.actions.append(("submit", job_id))
            self.world.jobs[job_id] = {"stage": "submitted", "spool": None}


def duplicate(number):
    """Another queue message for the same page: one re-queued after its lease, say."""
    value = message(number)
    value["message_sha256"] = f"{number + 1000:064x}"
    return value


class SideBySidePlanTests(unittest.TestCase):
    """Two plans' ticks at the same moment (#1836): with the admission lock, no page is exported by
    both, no journal is lost or duplicated, and the global cap holds across them."""

    def run_pair(self, world, *, admission=True, barrier=False, **tick_kwargs):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        gate = threading.Barrier(2) if barrier else None
        plans = {}
        for plan in ("plan-a", "plan-b"):
            config = queue_config()
            config["plan"] = plan
            plans[plan] = (config, {}, PlanView(world, plan, claim_barrier=gate))
        events, errors = {}, []

        def run(plan):
            config, state, view = plans[plan]
            lock = batch.Admission(directory / "admission.lock", 30, poll_secs=0.01) if admission else None
            try:
                events[plan] = batch.tick(config, state, view, lambda: None, NOW, admission=lock,
                                          refresh_sibling_claims=(lambda: {}) if admission else None,
                                          **tick_kwargs)
            except Exception as error:  # reported below, in the test's thread
                errors.append((plan, error))
            finally:
                if lock is not None:
                    lock.release()

        threads = [threading.Thread(target=run, args=(plan,)) for plan in plans]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        self.assertEqual(errors, [])
        return plans, events

    def exported_by(self, world):
        by_page = {}
        for plan, page in world.exports:
            by_page.setdefault(page, set()).add(plan)
        return by_page

    def test_a_page_with_two_messages_is_exported_by_one_plan_only(self):
        for round_ in range(5):
            with self.subTest(round=round_):
                world = World([message(1), duplicate(1), message(2), duplicate(2)])
                plans, events = self.run_pair(world, barrier=True, refill_cap=1)
                twice = {page: owners for page, owners in self.exported_by(world).items() if len(owners) > 1}
                self.assertEqual(twice, {})
                # Every journal once, with its own job id, and nothing submitted for a passed-over page.
                ids = [row["job"]["id"] for row in world.rows]
                self.assertEqual(len(ids), len(set(ids)))
                submitted_pages = [row["job"]["message"]["page"] for row in world.rows
                                   if row["job"]["id"] in world.jobs]
                self.assertEqual(len(submitted_pages), len(set(submitted_pages)))
                for event in events.values():
                    self.assertTrue(event["admission"]["held"])

    def test_without_the_lock_the_same_ticks_export_a_page_twice(self):
        # The race the admission lock closes: both claim at once, and each exports its message.
        world = World([message(1), duplicate(1)])
        self.run_pair(world, admission=False, barrier=True, refill_cap=1)
        self.assertIn({"plan-a", "plan-b"}, self.exported_by(world).values())

    def test_the_global_cap_holds_across_plans(self):
        # Each plan alone has room for two; together the cap leaves room for three.
        world = World([message(number) for number in range(1, 9)])
        _, events = self.run_pair(world, max_global_pending=3)
        self.assertLessEqual(len(world.jobs), 3)
        self.assertEqual(sum(1 for row in world.rows if row["job"]["id"] in world.jobs), len(world.jobs))

    def test_a_busy_lock_skips_claims_exports_and_submits_but_not_the_tick(self):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        world = World([message(number) for number in range(1, 5)])
        config = queue_config()
        config["plan"] = "plan-a"
        view = PlanView(world, "plan-a")
        view.timings = batch.Timings()
        holder = batch.Admission(directory / "admission.lock", 0)
        self.assertTrue(holder.acquire())
        try:
            lock = batch.Admission(directory / "admission.lock", 0.2, poll_secs=0.05)
            event = batch.tick(config, {}, view, lambda: None, NOW, admission=lock)
        finally:
            holder.release()
        self.assertEqual(event["admission"]["held"], False)
        self.assertFalse(lock.held)
        self.assertEqual([a for a in view.actions if a[0] in ("claim", "export", "submit")], [])
        self.assertEqual(world.rows, [])
        # The wait is a phase of the tick: one acquire that lasted as long as the wait allowed.
        waited = event["timings"]["phases"]["admission_wait"]
        self.assertEqual((waited["count"], waited["failed"]), (1, 0))
        self.assertGreaterEqual(waited["seconds"], 0.2)
        # The next tick, with the lock free, claims as before.
        view.timings = batch.Timings()
        event = batch.tick(config, {}, view, lambda: None, NOW, admission=lock)
        self.assertEqual(event["timings"]["phases"]["admission_wait"]["count"], 1)
        self.assertTrue(event["admission"]["held"])
        self.assertTrue([a for a in view.actions if a[0] == "claim"])
        self.assertFalse(lock.held)

    def test_workunits_made_meanwhile_count_against_the_cap(self):
        # Another plan's units, created after this tick's inventory and before its admission,
        # leave no room for this one's submits.
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        world = World([message(number) for number in range(1, 5)])
        config = queue_config()
        config["plan"] = "plan-a"
        view = PlanView(world, "plan-a")
        lock = batch.Admission(directory / "admission.lock", 5)
        real_acquire = lock.acquire

        def acquire():
            with world.mutex:
                for number in range(3):
                    world.jobs[f"{0xb000 + number:064x}"] = {"stage": "submitted", "spool": None}
            return real_acquire()

        lock.acquire = acquire
        event = batch.tick(config, {}, view, lambda: None, NOW, admission=lock, max_global_pending=3)
        self.assertEqual(event["admission"]["extra_workunits"], 3)
        self.assertEqual([a for a in view.actions if a[0] == "submit"], [])


    def admitted_after(self, change, before=None, **tick_kwargs):
        """One plan-a tick whose admission lock is taken just after `change(world)` runs: another
        plan's work landing while this tick waits for the lock."""
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        world = World([message(number) for number in range(1, 5)])
        if before is not None:
            before(world)
        config = queue_config()
        config["plan"] = "plan-a"
        view = PlanView(world, "plan-a")
        lock = batch.Admission(directory / "admission.lock", 5)
        real_acquire = lock.acquire

        def acquire():
            with world.mutex:
                change(world)
            return real_acquire()

        lock.acquire = acquire
        event = batch.tick(config, {}, view, lambda: None, NOW, admission=lock, **tick_kwargs)
        return event, view

    @staticmethod
    def sibling_journal(world, number, stage="reserved"):
        job_id = f"{0xc000 + number:064x}"
        world.rows.append({"stage": stage, "plan": "plan-b",
                           "job": {"id": job_id, "message": {"page": f"sn87654321/1900-01-01/ed-1/seq-{number}",
                                                             "batch": "test_batch"},
                                   "engine": {"image": "sha256:" + "a" * 64}}})
        return job_id

    def test_another_plans_unsubmitted_exports_count_against_the_cap(self):
        # Reservations another plan exported and left unsubmitted take room though no workunit
        # exists yet.
        def change(world):
            for number in range(3):
                self.sibling_journal(world, number)

        event, view = self.admitted_after(change, max_global_pending=3)
        self.assertEqual(event["admission"]["extra_workunits"], 3)
        self.assertEqual([a for a in view.actions if a[0] in ("export", "submit")], [])

    def test_another_plans_submit_counts_once(self):
        # Cap two, one sibling unit submitted meanwhile (a journal and a pending workunit): one
        # submit's room is left, not none.
        def change(world):
            job_id = self.sibling_journal(world, 1, stage="submitted")
            world.jobs[job_id] = {"stage": "submitted", "spool": None}

        event, view = self.admitted_after(change, max_global_pending=2)
        self.assertEqual(event["admission"]["extra_workunits"], 1)
        self.assertEqual(len([a for a in view.actions if a[0] == "submit"]), 1)

    def test_the_other_apps_share_is_counted_from_the_same_inventory(self):
        # Budget 0 and cap 2: two other-app units count for nothing. While this tick waits, they
        # finish and another plan submits two OCR units: the cap is full, though the total of
        # pending workunits is the same.
        def before(world):
            world.other = 2

        def change(world):
            world.other = 0
            for number in range(2):
                job_id = self.sibling_journal(world, number, stage="submitted")
                world.jobs[job_id] = {"stage": "submitted", "spool": None}

        event, view = self.admitted_after(change, before, max_global_pending=2, other_app_budget=0)
        self.assertEqual([a for a in view.actions if a[0] in ("export", "submit")], [])



class RefillWorkerTests(unittest.TestCase):
    """--refill-worker: usnm-controller claims, exports and submits for the plan, and the tick does
    the rest."""

    class Admitted:
        waited = 0.0

        def acquire(self):
            return True

        def release(self):
            pass

    def setUp(self):
        self.config = queue_config()
        self.state = {"plan": "batch-test"}
        self.saved = []
        self.fake = QueueFake([message(number) for number in range(5, 8)])
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        self.directory = directory
        self.file = directory / "batch-test.json"
        self.entries = []

    def add(self, **entry):
        self.entries.append({"seq": len(self.entries) + 1, "entry": {
            "message": None, "item": None, "scan": None, "release": False, "source_truncated": None, **entry}})
        self.write()

    def write(self, **changed):
        self.file.write_text(json.dumps({"schema_version": 1, "plan": "batch-test", "entries": self.entries,
                                         **changed}))

    def claim(self, item, **scan):
        self.add(page=item["page"], message=item["message_sha256"], item=item)
        if scan:
            self.add(page=item["page"], message=item["message_sha256"], **scan)

    def worker_job(self, number, stage="submitted"):
        """The worker claims a page, exports it and has got as far as `stage` with its submit."""
        item = message(number)
        self.claim(item, scan=f"/tank/ocr/scans/{item['scan']}.jp2")
        self.fake.rows.append(record(item["page"], number))
        if stage is not None:
            self.fake.jobs[f"{number:064x}"] = {"stage": stage, "spool": None}
        return item["page"]

    def tick(self, worker=True, **kwargs):
        return batch.tick(self.config, self.state, self.fake,
                          lambda: self.saved.append(copy.deepcopy(self.state)), NOW, admission=self.Admitted(),
                          **({"refill_worker": self.file} if worker else {}), **kwargs)

    def did(self, *names):
        return [action for action in self.fake.actions if action[0] in names]

    def test_the_tick_takes_the_claims_over_and_refills_nothing(self):
        page = self.worker_job(1)
        waiting = message(2)
        self.claim(waiting)
        self.tick()
        self.assertEqual(self.did("claim", "export", "submit"), [])
        self.assertEqual(sorted(self.state["claims"]), sorted([page, waiting["page"]]))
        claim = self.state["claims"][page]
        self.assertEqual((claim["scan"], claim["message"]),
                         (f"/tank/ocr/scans/{message(1)['scan']}.jp2", message(1)["message_sha256"]))
        self.assertIsNone(self.state["claims"][waiting["page"]].get("scan"))
        self.assertEqual((self.state["refill_worker_seq"], self.state["refill_worker_file"]), (3, str(self.file)))
        # The rest stays the tick's.
        self.fake.jobs[f"{1:064x}"]["spool"] = "/project/usnmocr/results/batch1"
        self.tick()
        self.assertTrue(self.did("collect"))

    def test_no_file_yet_and_a_dry_queue_are_an_empty_hand_over(self):
        self.tick()
        self.assertEqual(self.did("claim", "export", "submit"), [])
        self.assertEqual(self.state["refill_worker_seq"], 0)

    def test_the_scans_the_worker_did_not_get_are_settled(self):
        gone, short = message(1), message(2)
        self.claim(gone, release=True)
        self.claim(short, source_truncated="ends early")
        self.tick()
        self.assertEqual(self.fake.released, [gone["doc_id"]])
        self.assertTrue(self.did("dead-letter-truncated"))
        self.assertEqual(self.state["claims"], {})
        self.assertIn(short["page"], self.state["source_truncated"])
        # The entries stay in the file until the worker sees the number: they are not taken again.
        self.tick()
        self.assertEqual((self.state["claims"], len(self.fake.released)), ({}, 1))

    def test_what_the_worker_gives_up_is_no_longer_selected(self):
        # The tick selected them before the plan got its worker, which then found no job to make.
        gone, short, kept = message(1), message(2), message(3)
        for item in (gone, short, kept):
            self.claim(item)
        self.tick()
        self.state["selected"] = {item["page"]: NOW for item in (gone, short, kept)}
        self.add(page=gone["page"], message=gone["message_sha256"], release=True)
        self.add(page=short["page"], message=short["message_sha256"], source_truncated="ends early")
        self.add(page=kept["page"], message=f"{99:064x}", release=True)
        self.tick()
        self.assertEqual(list(self.state["selected"]), [kept["page"]])
        self.assertEqual(list(self.state["claims"]), [kept["page"]])
        self.assertEqual(self.fake.released, [gone["doc_id"]])

    def test_a_journal_the_worker_deleted_since_it_was_read_keeps_no_page_selected(self):
        for selected in (True, False):
            with self.subTest(selected=selected):
                self.setUp()
                self.deleted_since_read(selected)

    def deleted_since_read(self, selected):
        gone, kept = self.worker_job(1), self.worker_job(2)
        self.tick()
        # Selected before, or first selected by the stale reading itself.
        self.state["selected"] = {gone: NOW, kept: NOW} if selected else {kept: NOW}
        self.state["refill_worker_given_up"] = [kept]
        self.add(page=gone, message=message(1)["message_sha256"], release=True)
        stale, reads = self.fake.records(), []
        self.fake.rows = [row for row in self.fake.rows if row["job"]["message"]["page"] != gone]
        fresh = self.fake.records

        def records():
            # The tick's first reading is from just before the worker's export deleted the journal.
            reads.append(1)
            return copy.deepcopy(stale) if len(reads) == 1 else fresh()

        self.fake.records = records
        self.tick()
        self.assertIn([gone], [state.get("refill_worker_given_up") for state in self.saved])
        self.tick()
        self.assertNotIn("refill_worker_given_up", self.state)
        # The page whose journal is still there stays selected.
        self.assertEqual(self.state["selected"], {kept: NOW})

    def test_a_tick_killed_before_it_saved_the_number_takes_the_same_entries_again(self):
        page = self.worker_job(1)
        self.tick()
        before = copy.deepcopy(self.state)
        self.state["refill_worker_seq"] = 0
        self.tick()
        self.assertEqual(self.state["claims"], before["claims"])
        self.assertEqual(list(self.state["claims"]), [page])

    def test_another_message_for_a_claimed_page_is_passed_over_and_loses_nothing(self):
        page = self.worker_job(1)
        self.tick()
        self.claim({**message(1), "message_sha256": f"{99:064x}"})
        other = self.worker_job(2)
        with skips_conflicts():
            self.tick()
        self.assertEqual(self.saved[-1]["refill_worker_seq"], len(self.entries))
        self.assertEqual(self.state["claims"][page]["message"], message(1)["message_sha256"])
        self.assertTrue(self.state["claims"][other]["scan"])
        self.tick()

    def test_the_workers_submit_in_flight_is_no_uncertainty_of_the_tick(self):
        self.worker_job(1, "submitting")
        self.tick()
        self.assertEqual(self.did("submit"), [])
        with self.assertRaisesRegex(ValueError, "uncertain"):
            self.tick(worker=False)

    def test_the_tick_goes_on_with_gold_onboarding(self):
        class Feed(GoldFake, QueueFake):
            def __init__(self, waiting):
                QueueFake.__init__(self, waiting)
                self.steps, self.fail_steps, self.admits = [], set(), True

        self.fake = Feed([message(number) for number in range(5, 8)])
        self.config = {**queue_config(), "gold_onboarding": [dict(GOLD)], "max_global_pending": 1000}
        self.worker_job(1)
        self.fake.jobs[f"{1:064x}"]["spool"] = "/project/usnmocr/results/batch1"
        # The host of the worker's result waits for gold-promote.
        self.fake.hold = True
        self.worker_job(2, "submitting")

        def tick(minutes):
            self.fake.now = NOW + minutes * 60
            return batch.tick(self.config, self.state, self.fake, lambda: None, self.fake.now,
                              admission=self.Admitted(), refill_worker=self.file, gold_refill_when_empty=True,
                              server_status=status_xml(qwen_unsent=0, quality_unsent=0, quality_in_progress=0,
                                                       train_unsent=0))

        # The worker's submit that is under way leaves no room for gold, and stops nothing else.
        event = tick(0)
        self.assertEqual(event["gold_onboarding"][0]["steps"],
                         {"gold-onboard": batch.GOLD_SKIPPED_AT_CAP, "gold-promote": "ok"})
        self.assertEqual(self.did("step"), [("step", "gold-promote")])
        self.assertTrue(self.did("collect"))
        self.fake.jobs[f"{2:064x}"]["stage"] = "submitted"
        event = tick(120)
        self.assertEqual(event["gold_onboarding"][0]["steps"], {"gold-onboard": "ok", "gold-promote": "ok"})
        # Neither the gold tick nor the next one refills, though BOINC is empty.
        tick(125)
        self.assertEqual(self.did("claim", "export", "submit"), [])

    def test_the_refill_goes_back_to_the_tick_and_to_the_worker_again(self):
        page = self.worker_job(1)
        self.tick()
        late = self.worker_job(2)
        # The worker is stopped and the flag gone: this tick takes the last claims and refills.
        self.tick(worker=False)
        self.assertLessEqual({page, late}, set(self.state["claims"]))
        self.assertNotIn("refill_worker_file", self.state)
        self.assertTrue(self.did("claim"))
        self.assertEqual(self.state["refill_worker_seq"], len(self.entries))
        # The file is as the worker left it. Its old claims are not taken in a second time.
        claims = set(self.state["claims"])
        del self.state["claims"][late]
        self.fake.rows = [row for row in self.fake.rows if row["job"]["message"]["page"] != late]
        self.fake.jobs.pop(f"{2:064x}")
        self.tick()
        self.assertEqual(set(self.state["claims"]), claims - {late})

    def test_a_file_that_is_not_the_plans_is_refused(self):
        self.worker_job(1)
        for changed in ({"plan": "other"}, {"schema_version": 2},
                        {"entries": [self.entries[1], self.entries[0]]}):
            with self.subTest(changed=changed):
                self.write(**changed)
                with self.assertRaises(ValueError):
                    self.tick()
        self.file.write_text("{")
        with self.assertRaises(ValueError):
            self.tick()
        self.assertFalse(self.state.get("claims"))

    def test_a_claim_handed_over_while_it_is_read_is_seen(self):
        self.tick()
        page = self.worker_job(1)
        path = self.directory / "state.json"
        path.write_text(json.dumps(self.state))
        sha, own = message(1)["message_sha256"], self.directory / "own"
        real, reads = batch.with_refill_worker, []

        def hand_over(state):
            # The plan's tick saves the claim, and the worker drops it, between the two reads.
            reads.append(state)
            if len(reads) == 1:
                saved = path.with_name("state.new")
                saved.write_text(json.dumps({**self.state, "claims": {page: {"message": sha}},
                                             "refill_worker_file": None}))
                saved.replace(path)
                return {**state, "claims": {}}
            return real(state)

        with mock.patch.object(batch, "with_refill_worker", hand_over):
            self.assertEqual(batch.sibling_claim_messages(own, [self.directory]), {page: {sha}})
        self.assertEqual(len(reads), 2)

    def test_a_state_replaced_at_every_read_is_refused(self):
        path = self.directory / "state.json"
        path.write_text("{}")

        def replace(state):
            saved = path.with_name("state.new")
            saved.write_text("{}")
            saved.replace(path)
            return state

        with mock.patch.object(batch, "with_refill_worker", replace), self.assertRaises(RuntimeError):
            batch.sibling_claim_messages(self.directory / "own", [self.directory])

    def test_other_plans_and_the_archive_see_the_claims_at_once(self):
        self.tick()
        page = self.worker_job(1)
        (self.directory / "state.json").write_text(json.dumps(self.state))
        own = self.directory / "own"
        sha = message(1)["message_sha256"]
        self.assertEqual(batch.sibling_claim_messages(own, [self.directory]), {page: {sha}})
        merged = batch.with_refill_worker(self.state)
        self.assertEqual(self.state["claims"], {})
        self.assertTrue(merged["claims"][page]["scan"])
        # The state has the claim already, and the scan is news to it.
        self.tick()
        self.state["claims"][page].pop("scan")
        self.state["refill_worker_seq"] = 1
        self.assertTrue(batch.with_refill_worker(self.state)["claims"][page]["scan"])
        self.assertNotIn("scan", self.state["claims"][page])
        plain = {"claims": {}}
        self.assertIs(batch.with_refill_worker(plain), plain)

    def test_others_see_the_lease_of_a_message_claimed_again(self):
        self.tick()
        page = self.worker_job(1)
        self.tick()
        self.state["claims"][page].update(lease_until=5, lease_lost=True)
        self.claim({**message(1), "claimed_at": "2026-12-25T00:00:00Z", "lease_until": "2026-12-27T00:00:00Z"})
        claim = batch.with_refill_worker(self.state)["claims"][page]
        self.assertEqual(claim["lease_until"], int(batch.rfc3339_seconds("2026-12-27T00:00:00Z")))
        self.assertNotIn("lease_lost", claim)
        self.assertTrue(claim["scan"])
        self.assertTrue(self.state["claims"][page]["lease_lost"])

    def test_the_tick_leaves_the_admission_lock_to_the_worker(self):
        class Lock(self.Admitted):
            taken = 0

            def acquire(self):
                self.taken += 1
                return True

        lock, published, reads = Lock(), [], []
        inventory = self.fake.inventory
        self.fake.inventory = lambda: reads.append(1) or inventory()
        self.fake.publish_held = published.append

        def tick(**options):
            published.clear()
            reads.clear()
            return batch.tick(self.config, self.state, self.fake, lambda: None, NOW, admission=lock, **options)

        self.write()
        event = tick(refill_worker=self.file)
        self.assertFalse(event["admission"]["held"])
        self.assertEqual((lock.taken, len(published), len(reads)), (0, 1, 1))
        # Without the worker it refills for itself, under the lock and on a second read.
        self.fake.waiting = []
        event = tick()
        self.assertTrue(event["admission"]["held"])
        self.assertEqual((lock.taken, len(reads)), (1, 2))
        self.assertTrue(published)

    def test_the_tick_counts_the_journals_the_collect_read(self):
        self.worker_job(1)
        self.fake.jobs[f"{1:064x}"].update(stage="submitted", spool="/project/usnmocr/results/batch1")
        self.write()
        records, reads = self.fake.records, []

        def read():
            reads.append(1)
            if len(reads) == 2:
                self.worker_job(2)  # the worker exports a page during the collect
            return records()

        self.fake.records = read
        event = batch.tick(self.config, self.state, self.fake, lambda: None, NOW, admission=self.Admitted(),
                           refill_worker=self.file, journal_high=2, journal_low=1)
        self.assertFalse(event["admission"]["held"])
        self.assertEqual((event["journals"], self.state["journal_count"]), (2, 2))
        self.assertTrue(self.state["journal_soft_cap"])

    def test_the_tick_reads_the_other_plans_claims_after_the_journals(self):
        self.write()
        records, order = self.fake.records, []
        self.fake.records = lambda: order.append("journals") or records()
        batch.tick(self.config, self.state, self.fake, lambda: None, NOW, admission=self.Admitted(),
                   refill_worker=self.file, refresh_sibling_claims=lambda: order.append("claims") or {})
        self.assertEqual(order[-1], "claims")
        self.assertIn("journals", order)

    def test_when_the_refill_part_needs_the_admission_lock(self):
        needs = batch.refill_needs_admission
        self.assertFalse(needs({}, self.file))
        self.assertTrue(needs({}, None))
        self.assertTrue(needs({batch.NATIVE_SPOT_KEY: {}}, self.file))
        self.assertTrue(needs({batch.CONTAINER_SPOT_KEY: {}}, self.file))

    def test_where_it_is_refused(self):
        with self.assertRaisesRegex(ValueError, "refill.worker"):
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW, refill_worker=self.file)
        path = self.directory / "config.json"
        path.write_text(json.dumps({key: value for key, value in self.config.items() if key != "pages"}))
        for extra in (["--refill-worker", str(self.file)],
                      ["--plan-scope", "--admission-lock", str(self.directory / "admission.lock"),
                       "--refill-worker", "batch-test.json"]):
            errors = io.StringIO()
            with self.subTest(extra=extra), contextlib.redirect_stderr(errors), \
                    contextlib.redirect_stdout(errors):
                self.assertEqual(batch.main(["--config", str(path), "--state-dir", str(self.directory), *extra]), 1)
            self.assertIn("--refill-worker", errors.getvalue())

    def test_the_host_reads_the_journals_while_the_worker_writes_them(self):
        for worker, scope in ((True, "native-feed-9-refill"), (False, "native-feed-9")):
            transport = batch.Transport(scoped_config(), self.directory, plan_scope=True, refill_worker=worker,
                                        onprem_handoff=("claim", "collect", "export"))
            for step, expected in (("read-journals", scope), ("collect", "native-feed-9")):
                argv = transport._step_argv("handoff", step, {})[0]
                self.assertIn(f"PLAN_SCOPE={expected}", argv)


class CollectWorkerTests(unittest.TestCase):
    """--collect-worker: usnm-controller publishes the plan's results, and the tick does the rest."""

    def setUp(self):
        self.config = queue_config()
        self.state = {"plan": "batch-test"}
        self.fake = QueueFake([message(number) for number in range(5, 8)])
        self.directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.directory)
        page = message(1)["page"]
        self.state["claims"] = {page: {**message(1), "scan_base": message(1)["scan"],
                                       "message": message(1)["message_sha256"]}}
        self.fake.rows.append(record(page, 1))
        self.fake.jobs[f"{1:064x}"] = {"stage": "submitted", "spool": "/project/usnmocr/results/batch1"}

    def tick(self, **kwargs):
        return batch.tick(self.config, self.state, self.fake, lambda: None, NOW,
                          admission=RefillWorkerTests.Admitted(), **kwargs)

    def did(self, name):
        return [action for action in self.fake.actions if action[0] == name]

    def test_the_tick_leaves_the_results_and_refills(self):
        report = self.tick(collect_worker=True)
        self.assertEqual(self.did("collect"), [])
        self.assertIs(self.state["collect_worker"], True)
        # They still count as waiting, which holds the refill back as it does without the worker.
        self.assertEqual(report["collection_backlog"], 1)
        # Taken back.
        self.tick()
        self.assertTrue(self.did("collect"))
        self.assertNotIn("collect_worker", self.state)

    def test_a_short_queue_is_refilled_however_many_results_wait(self):
        for unsent, reason in ((4, None), (5, "collection_backlog")):
            with self.subTest(unsent=unsent):
                state, fake = copy.deepcopy((self.state, self.fake))
                report = batch.tick(self.config, state, fake, lambda: None, NOW, collect_worker=True,
                                    refill_first_under=5, server_status=status_xml(ocr_unsent=unsent),
                                    admission=RefillWorkerTests.Admitted())
                self.assertEqual(report["collection_backlog"], 1)
                self.assertEqual(any(action[0] == "submit" for action in fake.actions), reason is None)
                (self.assertEqual if reason else self.assertNotEqual)(
                    report["backpressure_reason"], "collection_backlog")

    def test_the_worker_is_told_which_reservations_are_superseded(self):
        # Another plan's reservation of the page, whose message this plan holds now.
        row = record(message(1)["page"], 9)
        row["plan"] = "other-plan"
        row["job"]["engine"]["image"] = "sha256:" + "e" * 64
        self.fake.rows.append(row)
        held = batch.queue_message_sha256(row["job"]["message"])
        self.state["claims"][message(1)["page"]]["message"] = held
        self.tick(collect_worker=True, sibling_live={"other-plan": {}})
        self.assertEqual(self.state["superseded_reservations"],
                         {message(1)["page"]: [{"plan": "other-plan", "job": f"{9:064x}"}]})
        # Only while that plan has let go of it.
        self.tick(collect_worker=True, sibling_live={"other-plan": {message(1)["page"]: {held}}})
        self.assertEqual(self.state["superseded_reservations"], {})
        self.tick(sibling_live={"other-plan": {}})
        self.assertNotIn("superseded_reservations", self.state)

    def test_the_tick_goes_on_from_what_the_worker_published(self):
        self.fake.rows[0]["stage"] = "published"
        report = self.tick(collect_worker=True)
        self.assertEqual((self.did("collect"), report["collection_backlog"]), ([], 0))
        self.assertTrue(self.did("submit"))

    def test_where_it_is_refused(self):
        with self.assertRaisesRegex(ValueError, "collect-worker"):
            batch.tick(self.config, self.state, self.fake, lambda: None, NOW, collect_worker=True)
        for key in batch.COLLECT_WORKER_REFUSES:
            self.config[key] = {}
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "--collect-worker"):
                self.tick(collect_worker=True)
            del self.config[key]
        path = self.directory / "config.json"
        path.write_text(json.dumps({key: value for key, value in self.config.items() if key != "pages"}))
        scope = ["--plan-scope", "--admission-lock", str(self.directory / "admission.lock")]
        for extra in (["--batch-spool-out", "--batch-collect"], [*scope, "--batch-spool-out"],
                      [*scope, "--batch-collect"], [*scope, "--batch-spool-out", "--batch-collect"]):
            errors = io.StringIO()
            with self.subTest(extra=extra), contextlib.redirect_stderr(errors), \
                    contextlib.redirect_stdout(errors):
                self.assertEqual(batch.main(["--config", str(path), "--state-dir", str(self.directory),
                                             "--collect-worker", *extra]), 1)
            self.assertIn("--collect-worker", errors.getvalue())

    def test_what_the_worker_could_not_follow_is_refused_before_the_handover(self):
        config = {key: value for key, value in scoped_config().items() if key != "pages"}
        path = self.directory / "config.json"
        arguments = ["--config", str(path), "--state-dir", str(self.directory), "--collect-worker",
                     "--plan-scope", "--admission-lock", str(self.directory / "admission.lock"),
                     "--batch-spool-out", "--batch-collect", "--ssh-reads", "--local-lock"]
        for step in batch.ONPREM_HANDOFF:
            arguments += ["--onprem-handoff", step]

        def refusal(plan, cap, *extra):
            path.write_text(json.dumps({**config, "plan": plan}))
            errors = io.StringIO()
            with contextlib.redirect_stderr(errors), contextlib.redirect_stdout(errors), \
                    patch.object(batch, "MAX_JOBS", cap):
                batch.main([*arguments, *extra])
            return errors.getvalue()

        normal = batch.DEFAULT_MAX_JOBS
        taken = refusal("a" * 55, normal)
        self.assertNotIn("error", taken)
        self.assertIn("at most 55 characters", refusal("a" * 56, normal))
        # USNM_MAX_JOURNALS, which only the tick has.
        self.assertIn("--max-journals in the plan's flags", refusal("a", 20000))
        self.assertNotIn("error", refusal("a", 20000, "--max-journals", "20000"))
        # The worker would not know a shortened flag, and nobody would collect.
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors), self.assertRaises(SystemExit):
            batch.main([*arguments, "--dr"])
        self.assertIn("unrecognized arguments: --dr", errors.getvalue())
        self.assertNotIn("error", refusal("a", normal, "--drain"))

    def test_a_plan_is_not_named_as_a_workers_lock(self):
        for suffix in batch.WORKER_SCOPES:
            with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, "does not end in"):
                batch.Transport(scoped_config("feed" + suffix), self.directory, plan_scope=True,
                                onprem_handoff=("claim", "collect", "export"))

    def test_the_host_reads_the_journals_while_the_worker_writes_them(self):
        transport = batch.Transport(scoped_config(), self.directory, plan_scope=True, collect_worker=True,
                                    onprem_handoff=("claim", "collect", "export"))
        for step, expected in (("read-journals", "native-feed-9-collect"), ("claim", "native-feed-9")):
            self.assertIn(f"PLAN_SCOPE={expected}", transport._step_argv("handoff", step, {})[0])


class JournalSettleTests(unittest.TestCase):
    """#1836: journals another plan changes while a scoped plan downloads them are fetched again."""

    def transport(self, scoped):
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory)
        config = scoped_config()
        return batch.Transport(config, directory, onprem_handoff=("claim", "collect", "export"),
                               plan_scope=scoped), directory

    def run_records(self, scoped):
        transport, directory = self.transport(scoped)
        rows = {number: record(f"page-{number}", number) for number in (1, 2, 3)}
        name = lambda number: f'dispatch/jobs/{rows[number]["job"]["id"]}/record.json'
        first = {name(1): '"a"', name(2): '"a"'}
        # During the download plan-b's collect publishes 2 and its export adds 3.
        second = {name(1): '"a"', name(2): '"b"', name(3): '"a"'}
        listings = [first, second, second]
        fetched = []

        def write(number, stage="reserved"):
            path = directory / "journal-cache" / name(number)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({**rows[number], "stage": stage}))

        def run(argv, label):
            self.assertIn("download-batch", argv)
            write(1)
            write(2)
            write(3)  # created after the listing, downloaded all the same
            return ""

        def download(cache, names):
            fetched.append(sorted(names))
            for job_name in names:
                number = next(n for n in rows if name(n) == job_name)
                write(number, "published" if number == 2 else "reserved")

        with patch.object(transport, "journal_inventory", side_effect=lambda: dict(listings.pop(0))), \
                patch.object(transport, "run", side_effect=run), \
                patch.object(transport, "download_journals", side_effect=download):
            return transport.records(), fetched

    def test_a_scoped_plan_fetches_what_changed_and_lists_again(self):
        found, fetched = self.run_records(True)
        stages = {row["job"]["message"]["page"]: row["stage"] for row in found}
        self.assertEqual(stages, {"page-1": "reserved", "page-2": "published", "page-3": "reserved"})
        self.assertEqual(len(fetched), 1)
        self.assertEqual(len(fetched[0]), 2)

    def test_a_plan_alone_still_fails_at_once(self):
        with self.assertRaisesRegex(ValueError, "changed during download"):
            self.run_records(False)

    def churning(self, plan):
        """A transport whose one journal, plan `plan`'s, has a new ETag at every listing."""
        transport, directory = self.transport(True)
        row = {**record("page-1", 1), "plan": plan}
        name = f'dispatch/jobs/{row["job"]["id"]}/record.json'
        etags = iter(f'"{n}"' for n in range(100))
        listings = []

        def run(argv, label):
            path = directory / "journal-cache" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(row))
            return ""

        def inventory():
            listings.append(1)
            return {name: next(etags)}

        return transport, directory, row, inventory, run, listings

    def test_other_plans_churn_that_never_settles_is_read_after_the_last_round(self):
        # #2051: native-feed-9 and -10 failed ticks at 17-22 UTC on 18 Nov, six listings in a row
        # each differing from the one before, every moved journal another plan's.
        transport, directory, row, inventory, run, listings = self.churning("native-feed-4")
        with patch.object(transport, "journal_inventory", side_effect=inventory), \
                patch.object(transport, "run", side_effect=run), \
                patch.object(transport, "download_journals", side_effect=lambda cache, names: None), \
                contextlib.redirect_stderr(io.StringIO()) as log:
            self.assertEqual(transport.records(), [row])
        # Seven listings, as the failed ticks' timings show; the sixth fetch round is not listed again.
        self.assertEqual(len(listings), batch.JOURNAL_SETTLE_TRIES + 2)
        self.assertIn("boinc_journal_settle_tolerated", log.getvalue())

    def test_an_own_journal_that_never_settles_fails_the_tick(self):
        transport, directory, row, inventory, run, listings = self.churning("native-feed-9")
        with patch.object(transport, "journal_inventory", side_effect=inventory), \
                patch.object(transport, "run", side_effect=run), \
                patch.object(transport, "download_journals", side_effect=lambda cache, names: None):
            with self.assertRaisesRegex(ValueError, "changed during download"):
                transport.records()

    def test_journals_that_never_settle_fail_the_tick(self):
        transport, directory = self.transport(True)
        row = {**record("page-1", 1), "plan": "native-feed-9"}
        name = f'dispatch/jobs/{row["job"]["id"]}/record.json'
        etags = iter(f'"{n}"' for n in range(100))

        def run(argv, label):
            path = directory / "journal-cache" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(row))
            return ""

        with patch.object(transport, "journal_inventory", side_effect=lambda: {name: next(etags)}), \
                patch.object(transport, "run", side_effect=run), \
                patch.object(transport, "download_journals", side_effect=lambda cache, names: None):
            with self.assertRaisesRegex(ValueError, "changed during download"):
                transport.records()


if __name__ == "__main__":
    unittest.main()
