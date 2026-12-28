"""python3 -m unittest -v boinc/scripts/test_handoff_read.py

The ssh read steps over the hand-off root (#1367): the host helper, onprem-step.sh's routing, and
the controller's --ssh-reads mode.
"""

import contextlib
import hashlib
import io
import json
import shutil
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import importlib.util


def load(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


batch = load("batch_scheduler")
read = load("handoff_read")

SCRIPT = Path(__file__).resolve().parent / "onprem-step.sh"
JOB = "a" * 64


def journal(root, job=JOB, body=None):
    directory = root / "dispatch/jobs" / job
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "record.json").write_text(json.dumps(body or {"job": {"id": job}}))


def rewrite(root, job, body):
    """A write as LocalStore makes one: a new file renamed into place."""
    path = root / "dispatch/jobs" / job / "record.json"
    partial = path.with_name("record.json.tmp")
    partial.write_text(json.dumps(body))
    os.replace(partial, path)


class SinceTests(unittest.TestCase):
    """read-journals --changed-within. A ctime can't be set, so the tests move the start instead."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.old, self.new = "a" * 64, "b" * 64
        journal(self.root, self.old)
        time.sleep(0.05)
        self.since = (self.path(self.old).stat().st_ctime + time.time()) / 2
        journal(self.root, self.new)

    def path(self, job):
        return self.root / "dispatch/jobs" / job / "record.json"

    def names(self, **kwargs):
        out = json.loads(read.read_journals(self.root, since=self.since, **kwargs))
        return [name.split("/")[2] for name in out["journals"]]

    def test_an_older_journal_is_left_out_and_never_opened(self):
        opened = []
        real = read.read_journal
        with patch.object(read, "read_journal", lambda root, name: opened.append(name) or real(root, name)):
            self.assertEqual(self.names(), [self.new])
        self.assertEqual(len(opened), 1)

    def test_an_old_mtime_does_not_hide_a_new_write(self):
        os.utime(self.path(self.new), (1, 1))
        rewrite(self.root, self.old, {"job": {"id": self.old}})
        os.utime(self.path(self.old), (1, 1))
        self.assertEqual(self.names(), [self.old, self.new])

    def test_an_older_journal_rewritten_during_the_read_is_in_it(self):
        real, calls = read.read_journal, []

        def reading(root, name):
            if not calls:
                rewrite(self.root, self.old, {"job": {"id": self.old}, "stage": "now"})
            calls.append(name)
            return real(root, name)

        with patch.object(read, "read_journal", reading):
            self.assertEqual(self.names(sleep=lambda _: None), [self.old, self.new])

    def test_the_limit_counts_the_older_ones_too(self):
        with patch.object(read, "MAX_JOBS", 1), self.assertRaisesRegex(read.ReadError, "limit"):
            self.names()

    def main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = read.main(["--root", str(self.root), "read-journals", *argv])
        return code, out.getvalue(), err.getvalue()

    def test_the_command_counts_back_from_the_clock(self):
        with patch.object(read.time, "time", lambda: self.since + 600):
            for argv, jobs in ((["--changed-within", "600"], [self.new]), ([], [self.old, self.new])):
                code, out, err = self.main(*argv)
                self.assertEqual(code, 0, err)
                self.assertEqual([name.split("/")[2] for name in json.loads(out)["journals"]], jobs)

    def test_the_command_refuses_a_time_below_a_second(self):
        for secs in ("0", "-1"):
            code, out, err = self.main(f"--changed-within={secs}")
            self.assertEqual((code, out), (1, ""), secs)
            self.assertIn("at least 1 second", err)

    def test_an_unsafe_job_directory_is_refused(self):
        (self.root / "dispatch/jobs" / ("c" * 64)).symlink_to(self.root)
        with self.assertRaisesRegex(read.ReadError, "unsafe job directory"):
            self.names()


class HelperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()

    def tearDown(self):
        self.tmp.cleanup()

    def test_read_object_returns_json_and_refuses_unsafe_paths(self):
        (self.root / "scheduler").mkdir()
        (self.root / "scheduler/inventory.json").write_text('{"nonce": "n"}')
        self.assertEqual(json.loads(read.read_object(self.root, "scheduler/inventory.json")), {"nonce": "n"})
        for name in ("../x", "/etc/passwd", "a/../b", "scheduler//inventory.json", ".hidden"):
            with self.subTest(name=name), self.assertRaises(read.ReadError):
                read.read_object(self.root, name)
        outside = self.root.parent / (self.root.name + "-out.json")
        outside.write_text("{}")
        self.addCleanup(outside.unlink)
        (self.root / "escape.json").symlink_to(outside)
        with self.assertRaises(read.ReadError):
            read.read_object(self.root, "escape.json")

    def test_missing_object_is_null_only_when_optional(self):
        self.assertEqual(read.read_object(self.root, "nope.json", optional=True), "null")
        with self.assertRaises(read.ReadError):
            read.read_object(self.root, "nope.json")

    def test_read_journals_carries_digests_and_checks_identity(self):
        journal(self.root)
        journal(self.root, "b" * 64)
        out = json.loads(read.read_journals(self.root))["journals"]
        name = f"dispatch/jobs/{JOB}/record.json"
        self.assertEqual(out[name]["sha256"], hashlib.sha256((self.root / name).read_bytes()).hexdigest())
        self.assertEqual(sorted(out), sorted([name, f"dispatch/jobs/{'b' * 64}/record.json"]))
        journal(self.root, "c" * 64, {"job": {"id": "d" * 64}})
        with self.assertRaisesRegex(read.ReadError, "identity mismatch"):
            read.read_journals(self.root)

    def test_read_journals_reads_again_only_what_changed_then_gives_up(self):
        jobs = [c * 64 for c in "abc"]
        for job in jobs:
            journal(self.root, job)
        name = f"dispatch/jobs/{JOB}/record.json"
        real, reads = read.read_with_stat, []

        def flaky(path, limit):
            found = real(path, limit)
            reads.append(path.parent.name)
            if path.parent.name == JOB and reads.count(JOB) < 3:
                rewrite(self.root, JOB, {"job": {"id": JOB}, "n": reads.count(JOB)})
            return found

        sleeps = []
        with patch.object(read, "read_with_stat", flaky):
            out = json.loads(read.read_journals(self.root, sleep=sleeps.append))["journals"]
        self.assertEqual(out[name]["record"]["n"], 2)
        self.assertEqual(out[name]["sha256"], hashlib.sha256((self.root / name).read_bytes()).hexdigest())
        self.assertEqual(len(sleeps), 2)
        # Each of the other journals was read once; only the one that moved was read again.
        self.assertEqual(sorted(reads), sorted(jobs + [JOB, JOB]))

        def never_settles(path, limit):
            found = real(path, limit)
            rewrite(self.root, path.parent.name, {"job": {"id": path.parent.name}, "n": len(sleeps)})
            return found

        sleeps.clear()
        with patch.object(read, "read_with_stat", never_settles), \
                self.assertRaisesRegex(read.ReadError, "changed during read"):
            read.read_journals(self.root, attempts=3, sleep=sleeps.append)
        self.assertEqual(len(sleeps), 2)

    def test_a_writer_that_keeps_moving_a_few_journals_settles_within_the_budget(self):
        # Other plans' collects rewrite a few journals in each of more rounds than the old fixed
        # six; the read goes on round after round, reading again only those, until one round
        # finds every journal still the file it read.
        jobs = [f"{n:064x}" for n in range(20)]
        for job in jobs:
            journal(self.root, job)
        hot = jobs[:3]
        real_round, real_read = read.snapshot_round, read.read_with_stat
        rounds, reads, now, sleeps = [], [], [0.0], []

        def moving_round(root, held, *args):
            rounds.append(1)
            return real_round(root, held, *args)

        def moving_read(path, limit):
            found = real_read(path, limit)
            reads.append(path.parent.name)
            if len(rounds) <= 10 and path.parent.name in hot:
                # A collect rewrites this one after it was read, before the round's check.
                rewrite(self.root, path.parent.name, {"job": {"id": path.parent.name}, "round": len(rounds)})
            return found

        def sleep(secs):
            sleeps.append(secs)
            now[0] += secs

        with patch.object(read, "snapshot_round", moving_round), \
                patch.object(read, "read_with_stat", moving_read):
            out = json.loads(read.read_journals(self.root, sleep=sleep, clock=lambda: now[0]))["journals"]
        self.assertEqual(len(rounds), 11)
        self.assertEqual(len(sleeps), 10)
        self.assertLessEqual(max(sleeps), read.SNAPSHOT_PAUSE_MAX)
        self.assertLess(sum(sleeps), read.SNAPSHOT_BUDGET)
        # Every journal returned is the file on disk now, and the inventory is all of them.
        self.assertEqual(sorted(out), sorted(f"dispatch/jobs/{job}/record.json" for job in jobs))
        for name, item in out.items():
            data = (self.root / name).read_bytes()
            self.assertEqual(item["sha256"], hashlib.sha256(data).hexdigest())
            self.assertEqual(item["record"], json.loads(data))
        # The quiet journals were read once; only the ones that moved were read again.
        for job in jobs[3:]:
            self.assertEqual(reads.count(job), 1)
        self.assertEqual(len(reads), len(jobs) + len(hot) * 10)

    def test_a_writer_that_never_stops_is_refused_once_the_budget_is_spent(self):
        for job in ("a" * 64, "b" * 64):
            journal(self.root, job)
        real, rounds, now, sleeps = read.read_with_stat, [], [0.0], []

        def never_settles(path, limit):
            found = real(path, limit)
            rounds.append(1)
            rewrite(self.root, path.parent.name, {"job": {"id": path.parent.name}, "n": len(rounds)})
            now[0] += 0.5  # a slow round: the clock moves while journals are read, not only in pauses
            return found

        def sleep(secs):
            sleeps.append(secs)
            now[0] += secs

        with patch.object(read, "read_with_stat", never_settles), \
                self.assertRaisesRegex(read.ChangedError, "changed during read"):
            read.read_journals(self.root, budget=20, sleep=sleep, clock=lambda: now[0])
        self.assertGreaterEqual(len(sleeps), read.SNAPSHOT_ATTEMPTS)
        self.assertLessEqual(max(sleeps), read.SNAPSHOT_PAUSE_MAX)
        # The last pause stops at the deadline, and the round after it is the last.
        self.assertGreaterEqual(now[0], 20)
        self.assertLess(now[0], 20 + read.SNAPSHOT_PAUSE_MAX + 2 * 0.5)

        # A budget spent before the first round ends still gets the minimum rounds.
        sleeps.clear()
        now[0] = 0.0
        with patch.object(read, "read_with_stat", never_settles), \
                self.assertRaisesRegex(read.ChangedError, "changed during read"):
            read.read_journals(self.root, budget=0, sleep=sleep, clock=lambda: now[0])
        self.assertEqual(sleeps, [0.0] * (read.SNAPSHOT_ATTEMPTS - 1))

        # A slow first round that spends the budget cuts the pauses after it to nothing too.
        sleeps.clear()
        now[0] = 0.0
        with patch.object(read, "read_with_stat", never_settles), \
                self.assertRaisesRegex(read.ChangedError, "changed during read"):
            read.read_journals(self.root, budget=0.75, sleep=sleep, clock=lambda: now[0])
        self.assertEqual(sleeps[0], 0.0)
        self.assertEqual(sleeps, [0.0] * (read.SNAPSHOT_ATTEMPTS - 1))

    def busy_collect(self, own, others, moving_plan, rounds_moving=None, add=None):
        """Journals of `own` and `others` (None: no plan); a collect of `moving_plan` rewrites
        its journals after each is read, in every round (or the first `rounds_moving`), and `add`
        creates a journal of that plan during the reads of the first round that tolerates."""
        jobs = {}
        for plan, count in ((own, 3), *((other, 3) for other in others)):
            for _ in range(count):
                job = f"{len(jobs):064x}"
                jobs[job] = plan
                journal(self.root, job, {"job": {"id": job}, "plan": plan})
        real_round, real_read = read.snapshot_round, read.read_with_stat
        rounds, now, sleeps = [], [0.0], []

        def counted(root, held, *args):
            rounds.append(1)
            return real_round(root, held, *args)

        def collecting(path, limit):
            found = real_read(path, limit)
            job = path.parent.name
            if jobs.get(job) == moving_plan and (rounds_moving is None or len(rounds) <= rounds_moving):
                rewrite(self.root, job, {"job": {"id": job}, "plan": moving_plan, "round": len(rounds)})
            if add and len(rounds) == read.TOLERATE_FROM and not (self.root / f"dispatch/jobs/{add}").exists():
                journal(self.root, add, {"job": {"id": add}, "plan": moving_plan})
            return found

        def sleep(secs):
            sleeps.append(secs)
            now[0] += secs

        patches = (patch.object(read, "snapshot_round", counted), patch.object(read, "read_with_stat", collecting))
        return jobs, rounds, sleeps, patches, sleep, (lambda: now[0])

    def test_a_plans_read_takes_another_plans_busy_collect_as_read(self):
        # Another plan's collect rewrites its journals in every round for longer than the budget
        # (12 Dec 2026: 2,666 s). A plan's read settles after the minimum rounds, each journal
        # whole and the file read; without --plan it still fails.
        late = "f" * 64
        jobs, rounds, sleeps, patches, sleep, clock = self.busy_collect("native-feed-6", ["main"], "main", add=late)
        with patches[0], patches[1], self.assertRaisesRegex(read.ChangedError, "changed during read"):
            read.read_journals(self.root, budget=10, sleep=sleep, clock=clock)
        self.assertGreater(sum(sleeps), 9)
        shutil.rmtree(self.root / f"dispatch/jobs/{late}")
        rounds.clear()
        sleeps.clear()
        with patches[0], patches[1]:
            out = json.loads(read.read_journals(self.root, budget=10, sleep=sleep, clock=clock,
                                                plan="native-feed-6"))
        self.assertEqual(len(rounds), read.TOLERATE_FROM)
        self.assertLess(sum(sleeps), 10)
        self.assertEqual(sorted(out["journals"]),
                         sorted(f"dispatch/jobs/{job}/record.json" for job in [*jobs, late]))
        self.assertEqual(out["tolerated"], 4)
        for name, item in out["journals"].items():
            record = item["record"]
            self.assertEqual(record["job"]["id"], name.split("/")[2])
            self.assertEqual(item["sha256"], hashlib.sha256(json.dumps(record).encode()).hexdigest())
            if record["plan"] == "native-feed-6":
                # The reading plan's journals are the files on disk now.
                self.assertEqual(item["sha256"], hashlib.sha256((self.root / name).read_bytes()).hexdigest())

    def test_a_plans_own_moving_journal_or_one_with_no_plan_still_fails_the_read(self):
        for moving in ("native-feed-6", None):
            with self.subTest(moving=moving):
                shutil.rmtree(self.root / "dispatch", ignore_errors=True)
                _, _, sleeps, patches, sleep, clock = self.busy_collect("native-feed-6", ["main", None], moving)
                with patches[0], patches[1], self.assertRaisesRegex(read.ChangedError, "changed during read"):
                    read.read_journals(self.root, budget=10, sleep=sleep, clock=clock, plan="native-feed-6")
                self.assertGreater(sum(sleeps), 9)

    def test_a_journal_gone_when_read_but_back_after_is_never_left_out(self):
        # In a tolerating round, a journal added after the first listing is gone when read and
        # back before the check: its plan is unknown, so the round fails rather than omit it.
        own = "e" * 64
        journal(self.root, JOB, {"job": {"id": JOB}, "plan": "native-feed-6"})
        real_listing, real_read, listings = read.listing, read.read_journal, []

        def listing(root, since=None):
            names = real_listing(root, since)
            listings.append(1)
            if len(listings) == 1:
                journal(self.root, own, {"job": {"id": own}, "plan": "native-feed-6"})
            return names

        def blinks(root, name):
            path = root / name
            if path.parent.name != own:
                return real_read(root, name)
            aside = path.with_name("aside")
            os.replace(path, aside)
            try:
                return real_read(root, name)
            finally:
                os.replace(aside, path)

        with patch.object(read, "listing", listing), patch.object(read, "read_journal", blinks), \
                self.assertRaisesRegex(read.ChangedError, "changed during read"):
            read.snapshot_round(self.root, {}, "native-feed-6", True)
        out = json.loads(read.read_journals(self.root, plan="native-feed-6"))
        self.assertEqual(sorted(out["journals"]), sorted(f"dispatch/jobs/{job}/record.json" for job in (JOB, own)))

    def test_a_snapshot_that_settles_reports_nothing_tolerated(self):
        _, rounds, _, patches, sleep, clock = self.busy_collect("native-feed-6", ["main"], "main", rounds_moving=2)
        with patches[0], patches[1]:
            out = json.loads(read.read_journals(self.root, sleep=sleep, clock=clock, plan="native-feed-6"))
        self.assertEqual(len(rounds), 3)
        self.assertNotIn("tolerated", out)

    def test_plan_is_checked_and_reaches_the_read(self):
        journal(self.root)
        self.root.chmod(0o700)
        plans = []
        real = read.read_journals

        def spy(root, **kwargs):
            plans.append(kwargs.get("plan"))
            return real(root, **kwargs)

        with patch.object(read, "read_journals", spy), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(read.main(["--root", str(self.root), "read-journals"]), 0)
            self.assertEqual(read.main(["--root", str(self.root), "--plan", "native-feed-6", "read-journals"]), 0)
        self.assertEqual(plans, [None, "native-feed-6"])
        for bad in ("", "Native_6", "../x", "-a", "a" * 64):
            with self.subTest(bad=bad), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(read.main(["--root", str(self.root), f"--plan={bad}", "read-journals"]), 1)

    def test_settle_secs_is_bounded_and_reaches_the_read(self):
        journal(self.root)
        self.root.chmod(0o700)
        budgets = []
        real = read.read_journals

        def spy(root, budget=read.SNAPSHOT_BUDGET, **kwargs):
            budgets.append(budget)
            return real(root, budget=budget, **kwargs)

        with patch.object(read, "read_journals", spy), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(read.main(["--root", str(self.root), "read-journals"]), 0)
            self.assertEqual(read.main(["--root", str(self.root), "--settle-secs", "5", "read-journals"]), 0)
        self.assertEqual(budgets, [read.SNAPSHOT_BUDGET, 5.0])
        for bad in ("-1", "nan", str(read.SNAPSHOT_BUDGET_CEILING + 1)):
            with self.subTest(bad=bad), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(read.main(["--root", str(self.root), "--settle-secs", bad, "read-journals"]), 1)

    def test_journals_that_come_and_go_between_rounds_settle(self):
        journal(self.root)
        gone, late = "b" * 64, "c" * 64
        journal(self.root, gone)
        real, rounds = read.listing, []

        def moving(root, since=None):
            names = real(root, since)
            rounds.append(1)
            if len(rounds) == 1:
                journal(self.root, late)
                (self.root / f"dispatch/jobs/{gone}/record.json").unlink()
            return names

        sleeps = []
        with patch.object(read, "listing", moving):
            out = json.loads(read.read_journals(self.root, sleep=sleeps.append))["journals"]
        self.assertEqual(sorted(out), [f"dispatch/jobs/{job}/record.json" for job in (JOB, late)])
        self.assertEqual(len(sleeps), 1)

    def test_a_job_directory_removed_while_listing_is_left_out_without_a_retry(self):
        journal(self.root)
        gone = "d" * 64
        journal(self.root, gone)
        real, calls = os.scandir, []

        @contextlib.contextmanager
        def removing(path):
            with real(path) as found:
                entries = list(found)
            calls.append(1)
            if len(calls) == 1:
                # The archive removes an emptied job directory after the listing saw it.
                real_rmtree(self.root / f"dispatch/jobs/{gone}")
            yield iter(entries)

        def real_rmtree(path):
            (path / "record.json").unlink()
            path.rmdir()

        sleeps = []
        with patch.object(read.os, "scandir", removing):
            out = json.loads(read.read_journals(self.root, sleep=sleeps.append))["journals"]
        self.assertEqual(sorted(out), [f"dispatch/jobs/{JOB}/record.json"])
        self.assertEqual(len(sleeps), 0)

    def test_failures_in_a_later_round_other_than_a_vanished_journal_are_not_retried(self):
        journal(self.root)
        journal(self.root, "b" * 64)
        name = f"dispatch/jobs/{JOB}/record.json"
        real, seen = read.read_with_stat, []

        def grows(path, limit):
            seen.append(path.parent.name)
            if seen.count(JOB) == 1:
                found = real(path, limit)
                if path.parent.name == JOB:
                    rewrite(self.root, JOB, {"job": {"id": JOB}, "pad": "x" * 64})
                return found
            raise read.ReadError("object exceeds limit")

        sleeps = []
        with patch.object(read, "read_with_stat", grows), \
                self.assertRaisesRegex(read.ReadError, "invalid/oversized"):
            read.read_journals(self.root, sleep=sleeps.append)
        self.assertEqual(len(sleeps), 1)

        seen.clear()
        sleeps.clear()

        def vanishes(path, limit):
            found = real(path, limit)
            if path.parent.name == JOB:
                (self.root / name).unlink(missing_ok=True)
            return found

        # A journal removed while it is read is left out in the same round: removal is final.
        with patch.object(read, "read_with_stat", vanishes):
            out = json.loads(read.read_journals(self.root, attempts=1, sleep=sleeps.append))["journals"]
        self.assertEqual(sorted(out), [f"dispatch/jobs/{'b' * 64}/record.json"])
        self.assertEqual(sleeps, [])

    def test_a_long_run_of_removals_settles_while_a_rewrite_still_retries(self):
        jobs = [c * 64 for c in "abcdef"]
        for job in jobs:
            journal(self.root, job)
        real, reads = read.read_with_stat, []

        def archiving(path, limit):
            # The archive removes the next job directory during every read, as it did for the
            # whole of a 107,000-journal run.
            found = real(path, limit)
            reads.append(path.parent.name)
            for job in jobs[len(reads):]:
                if (self.root / f"dispatch/jobs/{job}").exists():
                    shutil.rmtree(self.root / f"dispatch/jobs/{job}")
                    break
            return found

        sleeps = []
        with patch.object(read, "read_with_stat", archiving):
            out = json.loads(read.read_journals(self.root, attempts=1, sleep=sleeps.append))["journals"]
        self.assertTrue(out)
        for name in out:
            self.assertTrue((self.root / name).exists())
        self.assertEqual(sleeps, [])

        def rewriting(path, limit):
            found = real(path, limit)
            rewrite(self.root, path.parent.name, {"job": {"id": path.parent.name}, "n": len(reads)})
            reads.append(path.parent.name)
            return found

        with patch.object(read, "read_with_stat", rewriting), \
                self.assertRaisesRegex(read.ReadError, "changed during read"):
            read.read_journals(self.root, attempts=2, sleep=sleeps.append)

    def test_inventory_past_the_cap_is_refused_on_every_round(self):
        for job in ("a" * 64, "b" * 64, "c" * 64):
            journal(self.root, job)
        with patch.object(read, "MAX_JOBS", 2), \
                self.assertRaisesRegex(read.ReadError, "inventory limit"):
            read.read_journals(self.root, sleep=lambda _: self.fail("a cap is not retried"))
        real, rounds = read.listing, []

        def grows(root, since=None):
            rounds.append(1)
            if len(rounds) == 2:
                journal(self.root, "d" * 64)
            return real(root, since)

        # A journal that takes the inventory past the cap while it is read fails the round's
        # check listing at once, never a change to read again.
        sleeps = []
        with patch.object(read, "MAX_JOBS", 3), patch.object(read, "listing", grows), \
                self.assertRaisesRegex(read.ReadError, "inventory limit"):
            read.read_journals(self.root, sleep=sleeps.append)
        self.assertEqual((len(rounds), sleeps), (2, []))

    def test_max_journals_raises_the_cap_for_one_run(self):
        for job in ("a" * 64, "b" * 64, "c" * 64):
            journal(self.root, job)
        self.root.chmod(0o700)
        out = io.StringIO()
        with patch.object(read, "MAX_JOBS", 2), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(read.main(["--root", str(self.root), "read-journals"]), 1)
            self.assertEqual(read.main(["--root", str(self.root), "--max-journals", "3", "read-journals"]), 0)
            # Only for that run: the module's cap is as it was.
            self.assertEqual(read.MAX_JOBS, 2)
        self.assertEqual(len(json.loads(out.getvalue())["journals"]), 3)
        for bad in ("0", str(read.MAX_JOURNALS_CEILING + 1)):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(read.main(["--root", str(self.root), "--max-journals", bad, "read-journals"]), 1)

    def test_object_limit_follows_the_journal_cap(self):
        self.assertEqual(read.object_limit(), read.MAX_OBJECT)
        step, most = read.MAX_JOBS, read.MAX_JOURNALS_CEILING
        for journals, parts in ((1, 1), (step, 1), (step + 1, 2), (10 * step, 10), (most, most // step)):
            with patch.object(read, "MAX_JOBS", journals):
                self.assertEqual(read.object_limit(), read.MAX_OBJECT * parts)

    def test_read_journals_does_not_retry_other_failures(self):
        journal(self.root, "c" * 64, {"job": {"id": "d" * 64}})
        sleeps = []
        with self.assertRaisesRegex(read.ReadError, "identity mismatch"):
            read.read_journals(self.root, sleep=sleeps.append)
        self.assertEqual(sleeps, [])

    def test_root_must_be_runner_owned_and_mode_0700(self):
        self.root.chmod(0o700)
        read.check_root(self.root)
        self.root.chmod(0o770)
        with self.assertRaisesRegex(read.ReadError, "mode 0700"):
            read.check_root(self.root)
        self.assertEqual(read.main(["--root", str(self.root), "read-journals"]), 1)
        self.root.chmod(0o700)

    def test_reads_are_bounded_by_what_they_read_not_by_a_size_check(self):
        big = self.root / "big.json"
        big.write_bytes(b"x" * 20)
        with self.assertRaisesRegex(read.ReadError, "exceeds limit"):
            read.read_bounded(big, 19)
        self.assertEqual(read.read_bounded(big, 20), b"x" * 20)
        (self.root / "link").symlink_to(big)
        with self.assertRaises(read.ReadError):
            read.read_bounded(self.root / "link", 100)

    def test_missing_jobs_directory_fails_closed(self):
        with self.assertRaisesRegex(read.ReadError, "missing or unsafe"):
            read.read_journals(self.root)


class StepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        (self.root / "server.env").write_text("SERVER_IMAGE=localhost/x:abc\n")
        (self.root / "bridge.env").write_text("KEY_VAULT_NAME=kv\n")

    def tearDown(self):
        self.tmp.cleanup()

    def step(self, step, *variables):
        env = {"PATH": os.environ["PATH"], "USNM_BOINC_CONF": str(self.root),
               "USNM_BOINC_STEP_RUN": str(self.root), "USNM_BOINC_HANDOFF_ROOT": str(self.state)}
        argv = ["bash", str(SCRIPT), "--env", "prod", "--target", "handoff", "--step", step, "--wait-mins", "1"]
        for variable in variables:
            argv += ["--var", variable]
        return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30)

    def test_read_steps_run_on_the_host_without_a_container(self):
        (self.state / "scheduler").mkdir()
        (self.state / "scheduler/inventory.json").write_text('{"nonce": "n"}')
        done = self.step("read-object", "OBJECT=scheduler/inventory.json")
        self.assertEqual((done.returncode, json.loads(done.stdout)), (0, {"nonce": "n"}), done.stderr)
        absent = self.step("read-object", "OBJECT=nope.json", "OBJECT_OPTIONAL=1")
        self.assertEqual(absent.stdout.strip(), "null")
        journal(self.state)
        self.assertEqual(len(json.loads(self.step("read-journals").stdout)["journals"]), 1)

    def test_read_steps_take_no_other_variable(self):
        done = self.step("read-journals", "JOB_ID=" + "a" * 64)
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("takes only", done.stderr)
        self.assertNotEqual(self.step("read-object", "OBJECT=../x").returncode, 0)


    def test_read_journals_takes_the_plans_scope_and_read_object_does_not(self):
        journal(self.state)
        done = self.step("read-journals", "PLAN_SCOPE=native-feed-6")
        self.assertEqual((done.returncode, len(json.loads(done.stdout)["journals"])), (0, 1), done.stderr)
        env = {"PATH": os.environ["PATH"], "USNM_BOINC_CONF": str(self.root),
               "USNM_BOINC_STEP_RUN": str(self.root), "USNM_BOINC_HANDOFF_ROOT": str(self.state)}
        shown = subprocess.run(["bash", str(SCRIPT), "--env", "prod", "--target", "handoff", "--step", "read-journals",
                                "--wait-mins", "1", "--what-if", "--var", "PLAN_SCOPE=native-feed-6"],
                               env=env, capture_output=True, text=True, timeout=30)
        self.assertIn("for plan native-feed-6", shown.stdout, shown.stderr)
        done = self.step("read-object", "OBJECT=x.json", "PLAN_SCOPE=native-feed-6")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("takes no PLAN_SCOPE", done.stderr)
        self.assertNotEqual(self.step("read-journals", "PLAN_SCOPE=Native_6").returncode, 0)

    def test_a_read_ends_when_its_caller_stops_waiting(self):
        # A reader left behind by a caller that gave up slows the caller's next read. The stub
        # shortens the minute so that the real timeout ends a reader that never finishes.
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        asked = self.root / "asked"
        real = shutil.which("timeout")
        for name, body in (("timeout", f'echo "$*" > {asked}\nexec {real} --verbose --signal=TERM 1s "${{@:5}}"\n'),
                           ("python3", "exec sleep 20\n")):
            (bin_dir / name).write_text("#!/usr/bin/env bash\n" + body)
            (bin_dir / name).chmod(0o755)
        with patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}):
            done = self.step("read-journals")
        self.assertEqual(done.returncode, 124, done.stderr)
        self.assertIn("sending signal TERM", done.stderr)
        self.assertTrue(asked.read_text().startswith("--verbose --signal=TERM --kill-after=10 1m python3 "))

    def test_read_steps_take_the_controllers_journal_cap(self):
        for job in ("a" * 64, "b" * 64):
            journal(self.state, job)
        done = self.step("read-journals", "MAX_JOURNALS=2")
        self.assertEqual((done.returncode, len(json.loads(done.stdout)["journals"])), (0, 2), done.stderr)
        self.assertNotEqual(self.step("read-journals", "MAX_JOURNALS=1").returncode, 0)
        for bad in ("0", "x", "1234567", "-1"):
            done = self.step("read-journals", f"MAX_JOURNALS={bad}")
            self.assertNotEqual(done.returncode, 0, bad)

    def test_read_journals_takes_only_those_changed_within_the_time_asked(self):
        for job in ("a" * 64, "b" * 64):
            journal(self.state, job)
        done = self.step("read-journals", "CHANGED_WITHIN=600")
        self.assertEqual((done.returncode, len(json.loads(done.stdout)["journals"])), (0, 2), done.stderr)
        for bad in ("0", "x", "-1", "1234567"):
            self.assertNotEqual(self.step("read-journals", f"CHANGED_WITHIN={bad}").returncode, 0, bad)
        self.assertNotEqual(self.step("read-object", "OBJECT=x.json", "CHANGED_WITHIN=60").returncode, 0)
        # The step passes the time on: SinceTests covers what the reader does with it.
        bin_dir, asked = self.root / "bin", self.root / "asked"
        bin_dir.mkdir()
        (bin_dir / "python3").write_text(f'#!/usr/bin/env bash\necho "$*" > {asked}\n')
        (bin_dir / "python3").chmod(0o755)
        with patch.dict(os.environ, {"PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}):
            done = self.step("read-journals", "CHANGED_WITHIN=600")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn(" read-journals --changed-within 600", asked.read_text())


class ControllerTests(unittest.TestCase):
    def transport(self, **kwargs):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config = {"env": "prod", "account": "exchange123", "plan": "q",
                  "step_command": ["ssh", "root@boinc.example", "--"]}
        return batch.Transport(config, Path(tmp.name), onprem_handoff=("claim", "collect", "export"),
                               local_lock=True, ssh_reads=True, **kwargs)

    def test_ssh_reads_needs_the_rest_of_the_on_prem_mode(self):
        config = {"env": "prod", "account": "a", "step_command": ["ssh", "h", "--"]}
        with self.assertRaisesRegex(ValueError, "ssh-reads needs"):
            batch.Transport(config, Path("."), ssh_reads=True)
        with self.assertRaisesRegex(ValueError, "every hand-off step"):
            batch.Transport(config, Path("."), ssh_reads=True, local_lock=True,
                            onprem_handoff=("claim",))

    def test_a_raised_journal_cap_goes_to_the_read_steps_only(self):
        transport = self.transport()
        argv, _, _ = transport._step_argv("handoff", "read-journals", {})
        self.assertFalse(any(v.startswith("MAX_JOURNALS=") for v in argv))
        with patch.object(batch, "MAX_JOBS", 110000):
            for step, variables in (("read-journals", {}), ("read-object", {"OBJECT": "x.json"})):
                argv, _, _ = transport._step_argv("handoff", step, variables)
                self.assertIn("MAX_JOURNALS=110000", argv)
            argv, _, _ = transport._step_argv("handoff", "collect", {})
            self.assertFalse(any(v.startswith("MAX_JOURNALS=") for v in argv))

    def test_reads_go_over_the_runner_and_never_to_azure(self):
        transport = self.transport()
        name = f"dispatch/jobs/{JOB}/record.json"
        record = {"job": {"id": JOB}}
        calls = []

        def run(argv, label, **kwargs):
            calls.append(argv)
            step = argv[argv.index("--step") + 1]
            if step == "read-journals":
                return json.dumps({"journals": {name: {"sha256": "f" * 64, "record": record}}})
            return json.dumps({"nonce": "n"}) if "OBJECT=scheduler/inventory.json" in argv else "null"

        with patch.object(transport, "run", side_effect=run):
            self.assertEqual(transport.blob("scheduler/inventory.json"), {"nonce": "n"})
            self.assertEqual(transport.records(), [record])
            self.assertIsNone(transport.deadline_retry(JOB, "e" * 64))
            with self.assertRaisesRegex(ValueError, "forbidden"):
                transport.az("list")
            with self.assertRaises(ValueError):
                transport.blob("../escape")
        self.assertTrue(all(argv[:3] == ["ssh", "root@boinc.example", "--"] for argv in calls))
        self.assertIn("OBJECT_OPTIONAL=1", calls[-1])
        self.assertFalse(any(v.startswith("EXPECTED_HANDOFF_URL") for argv in calls for v in argv))
        self.assertEqual(transport.handoff_url, "/handoff-state")

    def test_a_plans_read_sends_its_scope_and_logs_what_the_host_tolerated(self):
        transport = self.transport(plan_scope=True)
        argv, _, _ = transport._step_argv("handoff", "read-journals", {})
        self.assertIn("PLAN_SCOPE=q", argv)
        argv, _, _ = transport._step_argv("handoff", "read-object", {"OBJECT": "x.json"})
        self.assertFalse(any(v.startswith("PLAN_SCOPE=") for v in argv))
        name = f"dispatch/jobs/{JOB}/record.json"
        record = {"job": {"id": JOB}, "plan": "other"}
        for tolerated, logged in ((2, True), (None, False)):
            out = {"journals": {name: {"sha256": "f" * 64, "record": record}}}
            if tolerated:
                out["tolerated"] = tolerated
            err = io.StringIO()
            with patch.object(transport, "run", return_value=json.dumps(out)), contextlib.redirect_stderr(err):
                self.assertEqual(transport.records(), [record])
            events = [json.loads(line) for line in err.getvalue().splitlines() if line.startswith("{")]
            self.assertEqual(events, [{"event": "boinc_journal_settle_tolerated", "plan": "q", "moved": 2,
                                       "source": "host"}] if logged else [])


if __name__ == "__main__":
    unittest.main()
